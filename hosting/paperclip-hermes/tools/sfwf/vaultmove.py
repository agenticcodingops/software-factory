"""ph-vault-move: per-target writer fence, barrier-check probe, switch re-list, state check and config push, verify.

ADR 0001 "Moving the vault". Data copies happen only in bootstrap (sf-bootstrap.sh vault-move); this module never
copies, deletes or overwrites a source object. Destination writes are create-only (WORM).
https://learn.microsoft.com/en-us/rest/api/storageservices/get-user-delegation-key
https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-list
https://docs.github.com/en/rest/repos/contents#get-repository-content
"""

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import urllib.error
import urllib.parse

from . import alerts, azure, config, context, deploy, envelope, ops, receipts, restore, runcmd, selfref, timeguard
from . import push as pushmod

WORKFLOW = "ph-vault-move.yml"
MIGRATED = r"backups/migrated/[0-9a-f]{64}\.age"
RECEIPT_PATH = "config/receipts/vault-move.json"
MAP_PATH = receipts.MAP_PATH
SWITCH_BRANCH = "sf/vault-switch"
RETENTION = timedelta(days=30)  # the backups container's retention period (ADR "Backups and key custody")
RECOVERY = ("sf-bootstrap.sh vault-move --phase barrier --apply", "sf-bootstrap.sh vault-move --phase backups --apply",
            "dispatch ph-vault-move phase=switch target={target}")
VERIFY_KEYS = frozenset(("target", "blob", "destination_account", "verified_at", "run_id", "attempt", "workflow_sha"))
NAME = r"[a-z0-9][a-z0-9-]{0,30}"
GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def now():
    return datetime.now(timezone.utc)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def invalid(reason="vault-move-receipt-invalid"):
    return deploy.refused(reason, "commit valid " + RECEIPT_PATH + " and " + MAP_PATH + " from sf-bootstrap.sh vault-move")


def recovery_lines(target):
    return [line.format(target=target) for line in RECOVERY]


# ---------------------------------------------------------------- inputs and configuration

def boolean(key):
    value = ops.event_input(key)
    if value is None or value is False or value == "false":
        return False
    if value is True or value == "true":
        return True
    raise deploy.refused("invalid-input", key)


def read_inputs(target, phase, *, blob=False, drill=True):
    """Dispatch inputs reach Python only through ops.event_input (the event file of workflow_dispatch)."""
    if ops.event_input("phase") != phase:
        raise deploy.refused("invalid-input", "phase")
    value = ops.event_input("blob")
    if not blob and value not in (None, ""):
        raise deploy.refused("invalid-input", "blob")
    if drill and boolean("drill") != config.is_drill(target):
        raise deploy.refused("invalid-input", "drill")
    return value


def block_in(state):
    block = config.vault_move()
    if block is None or block["state"] != state:
        raise deploy.refused("vault-move-not-" + {"fencing": "fencing", "switched": "switched"}[state],
                             "vault_move.state must be " + state)
    return block


def workflow_sha():
    """The job's validated workflow SHA (the canonical self step persists SF_JOB_CONTEXT; no token request)."""
    value = json.loads(os.environ["SF_JOB_CONTEXT"])["workflow_sha"]
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise context.WorkflowError("invalid-state", "workflow context unverified")
    return value


def _time(value):
    if not isinstance(value, str):
        raise ValueError("time required")
    return timeguard.instant(value)


def load_move():
    try:
        return config.load(RECEIPT_PATH), config.load(MAP_PATH)
    except config.ConfigError:
        raise invalid() from None


def validate_move(block, receipt, mapping):
    """6.7 step 2: the committed receipt and map from bootstrap. Returns (barrier_at, entries, source_etags)."""
    try:
        states = receipt["states"]
        if not isinstance(states, dict) or not states or any(not isinstance(v, dict) or v.get("status") != "verified" for v in states.values()):
            raise ValueError("states")
        targets = config.instance().get("targets")  # the backends bootstrap vault-move --phase state migrates
        if not ({"trust", "tailnet"} <= states.keys() and any(k == "host" or k.startswith("host-") for k in states)
                and (len(targets) <= 1 or {"host-" + t for t in targets} <= states.keys())):
            raise ValueError("state backends")
        if config.instance().get("custody") == "vault" and not (isinstance(receipt.get("keys"), dict) and receipt["keys"]):
            raise ValueError("keys")
        barrier = receipt["barrier"]
        barrier_at = _time(barrier["barrier_at"])
        if not isinstance(barrier.get("evidence"), list) or not barrier["evidence"]:
            raise ValueError("evidence")
        backups = receipt["backups"]
        if backups.get("complete") is not True or not _time(backups["completed_at"]) > barrier_at:
            raise ValueError("backups")
        entries, etags = mapping["entries"], mapping["source_etags"]
        if mapping["barrier_at"] != barrier["barrier_at"] or not isinstance(entries, dict) or not entries or not isinstance(etags, dict):
            raise ValueError("map")
        for name, destination in entries.items():
            receipts.resolve(name)
            if not isinstance(destination, str) or receipts.resolve(destination) != destination:
                raise ValueError("entry")
            if name.startswith("backups/"):
                if not re.fullmatch(MIGRATED, destination):
                    raise ValueError("archive entry")
            elif not (destination == name and re.fullmatch(r"receipts/" + NAME + r"/[A-Za-z0-9_.-]+", name)):
                raise ValueError("receipt entry")
            if not isinstance(etags.get(name), str) or not etags[name]:
                raise ValueError("etag")
        post = backups.get("post_barrier", [])
        if not isinstance(post, list) or any(not isinstance(item, dict) or item.get("name") not in entries for item in post):
            raise ValueError("post_barrier")
        absent = barrier.get("writer_absent", [])
        if not isinstance(absent, list):
            raise ValueError("writer_absent")
        names = config.instance().get("targets")
        if not isinstance(names, dict):
            raise ValueError("targets")
        for name in sorted(names):
            if not re.fullmatch(NAME, name):
                raise ValueError("target name")
            if config.target(name).get("status") == "decommissioned":
                continue
            if name not in absent and not config.fence_manifest(name, block["destination"]["account"]):
                raise ValueError("fence")
        return barrier_at, entries, etags
    except context.WorkflowError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, config.ConfigError):
        raise invalid() from None


# ---------------------------------------------------------------- probe line (6.6 step 4; 6.9)

def probe_line(target, identity):
    """Call azure.delegation_key_probe() exactly once and print one SF_BARRIER_PROBE record; never the key body."""
    entry = azure._login_entry(target, identity, "vault")
    client = config.guid(entry["client_id"])
    account = os.environ.get("SF_RECEIPT_ACCOUNT", "")
    if not re.fullmatch(config.ACCOUNT, account):
        raise context.WorkflowError("invalid-state", "receipt-account-mismatch")
    result = azure.delegation_key_probe()
    if result not in ("denied", "allowed"):
        raise context.WorkflowError("probe-unavailable")
    run, attempt, _ = context.stamp()
    record = {"account": account, "at": now().isoformat(), "attempt": attempt, "client_id": client, "identity": identity,
              "result": result, "run_id": run, "target": target, "workflow_sha": workflow_sha()}
    line = "SF_BARRIER_PROBE=" + canonical(record)
    print(line)
    return record


def barrier_check():
    """Job barrier-check (production, mint): one delegation-key probe on the source account."""
    t = os.environ.get("SF_TARGET", "")
    config.target(t)
    read_inputs(t, "barrier-check", drill=False)
    vault = config.vault_for(t, purpose="backups")
    if vault["side"] != "source" or os.environ.get("SF_RECEIPT_ACCOUNT") != vault["account"]:
        raise context.WorkflowError("invalid-state", "receipt-account-mismatch", "set SF_RECEIPT_ACCOUNT to " + vault["account"])
    return probe_line(t, "mint")


# ---------------------------------------------------------------- fence (6.5)

class FenceJob(deploy.Job):
    def __init__(self, target):
        super().__init__(target, WORKFLOW)
        self.alert_key = "vault-fence"

    def fail(self, exc):
        name = deploy.reason_of(exc)
        kind = deploy.ALERTS.get(name, "deploy-failed")
        if kind == "recipient-unproven":
            kind = "deploy-failed"
        self.alert(kind, WORKFLOW + " phase=fence stopped with " + name + "; see the run's job summary.")
        self.line("refused: " + str(exc))


def _identity(vm):
    return (vm.get("id"), vm.get("vmId"), (vm.get("tags") or {}).get("sf-delivery-recipient"))


def _forget_replaced_vm(job):
    """True when the target has no longer the VM that this run prepared: another one, or none.

    The clean-up finds the VM by the target, so it would stop the new VM. Then it must not act at all.
    """
    if job.vm is None:
        return False
    try:
        live = azure.vm_show(job.target)
    except Exception:
        return False  # not known: every step of the clean-up reads the VM itself and reports what it could not do
    if live is not None and live.get("vmId") == job.vm["vmId"]:
        return False
    job.vm, job.power, job.maintenance = None, None, False
    job.line("the VM of this run was replaced or removed" + ("" if live is None else
             "; the clean-up does not touch the VM that is there now; " + deploy.later_stop(job.target)))
    return True


def _fence(job):
    try:
        _fence_steps(job)
    except Exception:
        # Not for a cancelled run: it has only seconds, and its clean-up does not stop a VM.
        _forget_replaced_vm(job)
        raise


def _fence_steps(job):
    t = job.target
    context.require_host(t)
    read_inputs(t, "fence")
    # Step 2: configuration before any Azure call.
    block = config.vault_move()
    if block is None or block["state"] != "fencing" or config.vault_for(t, purpose="backups")["side"] != "destination":
        raise deploy.refused("vault-move-not-fencing", "merge vault_move.state=fencing first")
    deploy.check_receipt_account()
    destination = block["destination"]["account"]
    job.sha = selfref.verify()["workflow_sha"]
    # Step 3.
    vm = azure.vm_show(t)
    if vm is None:
        raise context.WorkflowError("invalid-state", "vm-absent")
    # Step 4.
    deploy.prepare(job, vm)
    initial = job.power
    # Step 5 (amendment 4): readiness, then host state; an uninitialized host gets no receipt or record of any kind.
    runcmd.require_agent(t, None)
    try:
        deploy.host_guard(job, vm)
    except context.WorkflowError as exc:
        if (deploy.reason_of(exc) == "host-uninitialized" and job.proof is None and initial in ("deallocated", "stopped")
                and not _forget_replaced_vm(job)):
            job.power = None  # deploy.restore_power would write a stop record with mint
            azure.deallocate(t)
            if azure.power_state(t) != "deallocated":
                job.line("power restore failed; " + deploy.later_stop(t))
        raise
    # Step 6 (rule 18): the VM identity and the recipient tag again, immediately before delivery.
    live = azure.vm_show(t)
    if live is None or _identity(live) != _identity(vm):
        raise deploy.refused("vm-identity-changed", "re-run the approved ph-vault-move phase=fence")
    # Steps 7-8: the destination mint SAS, recipient re-check, envelope, canary; the SAS receipt (all on the selector).
    facts = deploy.deliver(job, vm, canary=True)
    deploy.sas_receipt(job, vm, facts)
    # Step 9: exactly one power restore.
    restored = False
    if initial in ("deallocated", "stopped"):
        if _forget_replaced_vm(job):
            raise deploy.refused("vm-identity-changed", "re-run the approved ph-vault-move phase=fence")
        try:
            deploy.restore_power(job)
        except Exception:
            job.power = None
            job.alert("stop-outstanding", WORKFLOW + " could not restore the deallocated state.")
            raise deploy.refused("deploy-failed", "power restore failed; " + deploy.later_stop(t)) from None
        job.power = None
        restored = True
    # Step 10: the fence receipt blob, create-only, in the destination.
    run, attempt = job.stamp()
    fenced_at = now().isoformat()
    name = receipts.naming(t, "vault-fence", run + "-" + attempt)
    azure.blob_write(t, destination, "backups", name, dict(
        target=t, vm_id=vm["id"], vm_guid=vm["vmId"], destination_account=destination,
        recipient_fp=envelope.fingerprint(facts["recipient"]), sas_expires_at=facts["expires"].isoformat(),
        fenced_at=fenced_at, run_id=run, attempt=attempt, workflow_sha=job.sha, power_restored=restored), identity="mint")
    # Step 11: the manifest the operator commits through review (P-C).
    manifest = dict(target=t, destination_account=destination, blob=name, fenced_at=fenced_at, run_id=run, attempt=attempt,
                    workflow_sha=job.sha, vm_id=vm["id"])
    if not config.fence_manifest_valid(t, manifest, destination):
        raise context.WorkflowError("invalid-state", "fence manifest malformed")
    job.line("FENCE MANIFEST config/receipts/vault-fence-" + t + ".json")
    job.line(canonical(manifest))
    job.line("NEXT commit config/receipts/vault-fence-" + t + ".json with exactly this content through review")


def fence():
    deploy.install_signal_handler()
    job = FenceJob(os.environ.get("SF_TARGET", ""))
    restore.guarded(job, _fence)
    return job


# ---------------------------------------------------------------- switch (6.7)

def _server_time(item):
    props = item.get("properties") if isinstance(item, dict) else None
    if not isinstance(props, dict):
        raise ValueError("properties")
    times = [_time(props[key]) for key in ("creationTime", "lastModified") if props.get(key) is not None]
    if not times or not isinstance(props.get("etag"), str) or not props["etag"]:
        raise ValueError("server time or etag")
    return max(times), props["etag"]


def source_listing(target, account):
    objects = []
    for prefix in ("backups/", "receipts/"):
        try:
            items = azure.blob_list(target, account, "backups", prefix, identity="mint")
            if not isinstance(items, list):
                raise ValueError()
        except context.WorkflowError:
            raise deploy.refused("source-listing-unavailable", "re-run ph-vault-move phase=switch") from None
        except Exception:
            raise deploy.refused("source-listing-unavailable", "re-run ph-vault-move phase=switch") from None
        for item in items:
            try:
                name = item["name"]
                receipts.resolve(name)
                if not name.startswith(prefix):
                    raise ValueError()
                when, etag = _server_time(item)
            except (KeyError, TypeError, ValueError):
                raise deploy.refused("source-listing-unavailable", "re-run ph-vault-move phase=switch") from None
            objects.append((name, when, etag))
    return objects


def _leak(target, lines, reason):
    run, attempt, _ = context.stamp()
    for line in lines:
        print(line)
    for line in recovery_lines(target):
        print(line)
    try:
        alerts.open_or_update("barrier-leak", "all", run + "-" + attempt, "barrier-leak: all",
                              "ph-vault-move switch found source objects the barrier does not cover:\n" + "\n".join(lines)
                              + "\nRecovery:\n" + "\n".join(recovery_lines(target)))
    except Exception:
        print("alert barrier-leak: notification write failed")
    raise deploy.refused(reason, "rerun the barrier, then backups, then dispatch switch")


STATE_RECOVERY = ("a source Terraform state changed after the verified copy: keep ph-deploy, ph-restore, ph-teardown and "
                  "ph-tailnet-import paused, rerun sf-bootstrap.sh vault-move --phase state --apply, commit "
                  + RECEIPT_PATH + ", then dispatch ph-vault-move phase=switch again")


def source_state(target, backend, side):
    """(lineage, serial) of one source Terraform state, read with the deploy identity on the side deploy._init uses
    for that backend. The state body stays in a private temporary directory and is never printed.
    https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-download
    """
    directory = tempfile.mkdtemp(prefix="sf-state-", dir=os.environ.get("RUNNER_TEMP"))
    try:
        path = Path(directory) / "state.json"
        azure.az("storage", "blob", "download", "--account-name", backend["storage_account_name"], "--container-name", "tfstate",
                 "--name", backend["key"], "--file", str(path), "--auth-mode", "login", target=target, side=side, identity="deploy")
        state = json.loads(path.read_bytes())
        lineage, serial = state["lineage"], state["serial"]
        if not isinstance(lineage, str) or not lineage or isinstance(serial, bool) or not isinstance(serial, int):
            raise ValueError("lineage or serial")
        return lineage, serial
    except (context.WorkflowError, OSError, KeyError, TypeError, ValueError):
        raise deploy.refused("source-state-unavailable", "re-run ph-vault-move phase=switch") from None
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def source_state_changes(target, receipt):
    """The switch-time state check: every source backend a workflow writes (each host-<t>, and tailnet) still holds the
    lineage and serial the verified copy recorded in the receipt. bootstrap's state phase runs before the barrier, so
    a ph-deploy, ph-restore, ph-teardown or ph-tailnet-import apply afterwards would otherwise leave the destination
    snapshot the switch publishes stale. trust is written only by sf-bootstrap.sh trust (the barrier applies it on
    purpose), so it is not compared. Returns one STATE CHANGED line per changed backend."""
    try:
        backends = config.load("bootstrap.json")["backends"]
        names = sorted(config.instance().get("targets") or {})
        changed = []
        for key in sorted(receipt["states"]):
            if key == "trust":
                continue
            record = receipt["states"][key]
            for name in (["host-" + n for n in names] if key == "host" else [key]):
                if name.startswith("host-") and config.target(name[len("host-"):]).get("status") == "decommissioned":
                    continue
                backend = backends[name]
                if (not isinstance(backend, dict) or any(not isinstance(backend.get(k), str) or not backend[k] for k in BACKEND_KEYS)
                        or backend.get("container_name", "tfstate") != "tfstate"):
                    raise ValueError("backend")
                lineage, serial = source_state(target, backend, "vault" if name == "tailnet" else "target")
                if lineage != record.get("lineage") or serial != record.get("serial"):
                    changed.append("STATE CHANGED " + name + " serial=" + str(serial) + " copied=" + str(record.get("serial")))
        return changed
    except (config.ConfigError, KeyError, TypeError, AttributeError, ValueError):
        raise invalid() from None


KIT_CONTROL = "hosting/paperclip-hermes/kit/kit-control.py"
NO_RESTORABLE = ("no copied backup with data comes from a kit that can activate a restore (restore-activate, v0.10.0 or later), so "
                 "phase=verify could never finish; nothing was pushed (README Vault migration, step 7)")


def activates(source, sha):
    """True when the kit at this commit reports restore-activate, which restore._restore requires; 404 is an unknown commit.
    https://docs.github.com/en/rest/repos/contents#get-repository-content
    """
    try:
        value = context.github("/repos/" + source + "/contents/" + KIT_CONTROL + "?" + urllib.parse.urlencode({"ref": sha}))
        return b"restore-activate" in base64.b64decode(value["content"])
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def require_restorable(target, account, archives):
    """phase=verify needs one copied archive that a restore accepts, and after the switch it is too late to make one."""
    known = {}
    try:
        source = selfref.verify()["workflow_repository"]
        for name in archives:
            meta = azure.blob_properties(target, account, "backups", name, identity="mint")["metadata"] or {}
            if meta.get("reason") == "canary":
                continue  # it proves the credential and holds no data
            sha = meta.get("kit_commit")
            if not isinstance(sha, str) or not re.fullmatch(restore.SHA, sha):
                continue  # the kit writes "unknown" when it does not know its commit
            if sha not in known:
                known[sha] = activates(source, sha)
            if known[sha]:
                return
    except Exception:
        raise deploy.refused("archive-kit-unavailable", "re-run ph-vault-move phase=switch") from None
    raise deploy.refused("vault-move-no-restorable-archive", NO_RESTORABLE)


def switch():
    """Job switch (production, mint and deploy, source selection): validate, re-list the source, compare the source
    Terraform states with the verified copy, require an archive that verify can restore, push nothing itself."""
    t = os.environ.get("SF_TARGET", "")
    config.target(t)
    read_inputs(t, "switch", drill=False)
    block = block_in("fencing")
    receipt, mapping = load_move()
    barrier_at, entries, etags = validate_move(block, receipt, mapping)
    vault = config.vault_for(t, purpose="backups")
    if vault["side"] != "source":
        raise deploy.refused("vault-move-receipt-invalid", "switch reads the source")
    objects = source_listing(t, vault["account"])
    leaked = ["POST-BARRIER " + name + " " + when.isoformat() for name, when, etag in objects
              if when > barrier_at or (name in etags and etags[name] != etag)]
    if leaked:
        _leak(t, leaked, "post-barrier-write")
    uncopied = ["UNCOPIED " + name + " " + when.isoformat() for name, when, _ in objects if name not in entries]
    if uncopied:
        _leak(t, uncopied, "source-uncopied")
    changed = source_state_changes(t, receipt)
    if changed:
        for line in changed:
            print(line)
        raise deploy.refused("vault-move-state-changed", STATE_RECOVERY)
    newest = sorted(objects, key=lambda item: item[1], reverse=True)
    require_restorable(t, vault["account"], [name for name, _, _ in newest if name.startswith("backups/")])
    print("SWITCH VALIDATED barrier_at=" + barrier_at.isoformat() + " objects=" + str(len(objects)))
    return len(objects)


BACKEND_KEYS = frozenset(("storage_account_name", "resource_group_name", "subscription_id", "tenant_id", "key"))
KEY_URI = r"https://[a-z0-9-]{3,24}\.vault\.azure\.net/secrets/age-%s/[0-9a-f]{32}"


def destination_backends(block, receipt, names):
    """bootstrap.json `backends` with every migrated backend replaced by the verified destination from the receipt.
    plan.init and deploy._init read their backends there; the instance file alone would leave them on the source."""
    destination = block["destination"]
    published = config.load("bootstrap.json")
    if not isinstance(published, dict) or not isinstance(published.get("backends"), dict):
        raise invalid()
    backends = dict(published["backends"])
    # "host" (one target) first, so a named host-<t> state wins over it.
    for key in sorted(receipt["states"], key=lambda k: k != "host"):
        backend = receipt["states"][key].get("backend")
        if (not isinstance(backend, dict) or set(backend) - BACKEND_KEYS - {"container_name"}
                or any(not isinstance(backend.get(k), str) or not backend[k] for k in BACKEND_KEYS)
                or backend.get("container_name", "tfstate") != "tfstate"):
            raise invalid()
        if not key.startswith("host") and (backend["storage_account_name"] != destination["state_account_name"]
                                           or config.guid(backend["subscription_id"]) != config.guid(destination["subscription_id"])
                                           or config.guid(backend["tenant_id"]) != config.guid(destination["tenant_id"])):
            raise invalid()
        for name in (["host-" + n for n in names] if key == "host" else [key]):
            backends[name] = dict(backend)
    published["backends"] = backends
    return published


KEY_VAULT_ID = r"/subscriptions/([^/]+)/resourceGroups/[^/]+/providers/Microsoft\.KeyVault/vaults/([a-z0-9-]{3,24})"


def destination_vault(block, receipt):
    """bootstrap.json's vault coordinates (trust records them; bootstrap age-key and restore staging read them) for the
    destination: migration.json's destination as the committed receipt recorded it, cross-checked against
    vault_move.destination and shaped as bootstrap's validate_vault requires. migration.json keeps the source for cleanup."""
    destination, recorded = block["destination"], receipt["destination"]
    vault_id = re.fullmatch(KEY_VAULT_ID, recorded["key_vault_id"])
    subscription = config.guid(recorded["subscription"])
    if (not vault_id or vault_id[1] != recorded["subscription"] or vault_id[2] != recorded["key_vault_name"]
            or subscription != config.guid(destination["subscription_id"]) or recorded["backup_account"] != destination["account"]
            or recorded["state_account"] != destination["state_account_name"]
            or any(not str(record.get("destination_version_uri")).startswith("https://" + recorded["key_vault_name"] + ".vault.azure.net/")
                   for record in receipt["keys"].values())):
        raise invalid()
    return {"vault_subscription": recorded["subscription"], "subscription": recorded["subscription"],
            "backup_account": destination["account"], "staging_account": destination["staging_account"],
            "key_vault_name": recorded["key_vault_name"], "key_vault_id": recorded["key_vault_id"]}


def destination_keys(receipt):
    """config/age-keys.json with each version_uri replaced by the receipt's verified destination version; the receipt
    keeps source_version_uri for rollback. After the switch the restore identity reads only the destination vault."""
    keys = config.load("config/age-keys.json")
    if not isinstance(keys, dict) or not keys:
        raise invalid()
    moved = {}
    for fp, entry in keys.items():
        record = receipt["keys"].get(fp)
        if (not isinstance(entry, dict) or not isinstance(record, dict) or record.get("source_version_uri") != entry.get("version_uri")
                or record.get("recipient") != entry.get("recipient") or not isinstance(record.get("destination_version_uri"), str)
                or not re.fullmatch(KEY_URI % re.escape(fp), record["destination_version_uri"])
                or record["destination_version_uri"] == entry["version_uri"]):
            raise invalid()
        moved[fp] = dict(entry, version_uri=record["destination_version_uri"])
    return moved


TRUST_ROLES_PATH = "config/receipts/trust-deallocator-roles.json"
ROLE_ID = r"/subscriptions/[0-9a-fA-F-]{36}/providers/Microsoft\.Authorization/roleDefinitions/[0-9a-fA-F-]{36}"


def destination_trust_roles(destination):
    """The destination trust's entry in the receipt bootstrap trust --apply writes (keyed by state account): its own
    deallocator role and the roles its deploy condition accepts. An absent or malformed entry accepts nothing."""
    try:
        entry = config.load(TRUST_ROLES_PATH).get(destination["state_account_name"])
        accepted = entry["accepted_role_ids"]
        if (config.guid(entry["vault_subscription_id"]) == config.guid(destination["subscription_id"])
                and isinstance(entry["deallocator_role_id"], str) and re.fullmatch(ROLE_ID, entry["deallocator_role_id"])
                and isinstance(accepted, list) and all(isinstance(r, str) and re.fullmatch(ROLE_ID, r) for r in accepted)
                and entry["deallocator_role_id"] in accepted):
            return {"deallocator_role_id": entry["deallocator_role_id"], "accepted_role_ids": accepted}
    except (config.ConfigError, KeyError, TypeError, AttributeError):
        pass
    return {"deallocator_role_id": None, "accepted_role_ids": []}


def host_deallocator_role(name):
    """The host's recorded deallocator_role_id, or None when its host inputs are absent (no guardrail assignment
    exists). Any other read failure raises ConfigError: a transient error must not pass as "no assignment"."""
    try:
        role = config.load("config/host-" + name + ".tfvars.json").get("deallocator_role_id")
    except config.ConfigMissing:
        return None
    return role if role is None else str(role)


def switch_files(block, receipt):
    instance = config.instance()
    destination = block["destination"]
    instance["vault_subscription_id"] = destination["subscription_id"]
    instance["vault_tenant_id"] = destination["tenant_id"]
    instance["state_account_name"] = destination["state_account_name"]
    instance["vault_move"] = dict(instance["vault_move"], state="switched")
    # The barrier's backup_writers_enabled=false belongs to the source trust; the destination trust keeps its writers.
    instance.pop("backup_writers_enabled", None)
    files = {"config/instance.tfvars.json": json.dumps(instance, indent=2) + "\n"}
    names = sorted(instance.get("targets") or {})
    try:
        # The vault coordinates move too: age-key --rotate after the switch must write to the destination Key Vault.
        published = dict(destination_backends(block, receipt, names), **destination_vault(block, receipt))
        files["bootstrap.json"] = json.dumps(published, indent=2) + "\n"
        if instance.get("custody") == "vault":
            files["config/age-keys.json"] = json.dumps(destination_keys(receipt), indent=2) + "\n"
    except (config.ConfigError, KeyError, TypeError, AttributeError):
        raise invalid() from None
    for name in names:
        if not re.fullmatch(NAME, name):
            raise invalid()
        value = config.target(name)
        if value.get("status") == "decommissioned":
            continue
        if not isinstance(value.get("client_ids"), dict):
            raise invalid()
        # The host's guardrail assignment keeps the source trust's deallocator role; after the switch the destination
        # deploy identity deletes it (teardown, or the repoint before old-trust-destroy), which its RBAC Administrator
        # condition allows only for the roles the destination trust apply accepted. The source instance file's
        # host_deallocator_role_ids is the source trust's list, so only the destination trust's receipt entry counts.
        try:
            role = host_deallocator_role(name)
        except config.ConfigError:
            raise deploy.refused("vault-move-deallocator-role", "target " + name + "'s host inputs could not be read; "
                                 "run the switch again") from None
        if role is not None and role.lower() not in [r.lower() for r in destination_trust_roles(destination)["accepted_role_ids"]]:
            raise deploy.refused("vault-move-deallocator-role", "target " + name + "'s deallocator_role_id is not accepted "
                                 "by the destination trust; apply the destination trust again (README Vault migration, "
                                 "step 1) and merge its " + TRUST_ROLES_PATH)
        value["client_ids"]["vault"] = dict(destination["client_ids"])
        # In the vault's tenant, bootstrap trust records the source trust's vault identities as client_ids.target too,
        # so the old trust destroy would delete the target-side logins: move them to the destination's. A target in
        # another tenant logs in with source-trust twins of which the destination has no record (a follow-up).
        try:
            same_tenant = config.guid(value.get("tenant")) == config.guid(destination["tenant_id"])
        except config.ConfigError:
            same_tenant = False
        if not same_tenant:
            raise deploy.refused("vault-move-target-tenant", "target " + name + " is outside the vault's tenant; "
                                 "moving its target-side identities is a follow-up")
        value["client_ids"]["target"] = {k: c for k, c in destination["client_ids"].items() if k != "mint"}
        # plan.backend_settings accepts the state of a host only with the subscription and the tenant of its target. The
        # subscription of the destination vault here would stop every ph-plan and ph-deploy after the merge.
        backend = published["backends"].get("host-" + name)
        try:
            same_place = (config.guid(backend["subscription_id"]) == config.host(name)["subscription_id"]
                          and config.guid(backend["tenant_id"]) == config.guid(value.get("tenant")))
        except (config.ConfigError, KeyError, TypeError):
            same_place = False
        if not same_place:
            raise deploy.refused("vault-move-host-backend", "the backend of host " + name + " in " + RECEIPT_PATH + " must have the "
                                 "subscription_id and the tenant_id of config/targets/" + name + ".json, not those of the vault; "
                                 "correct both in the receipt and in migration.json (README Vault migration)")
        files["config/targets/" + name + ".json"] = json.dumps(value, indent=2) + "\n"
    return files


def _branch_content(path):
    base = context.repo_path()
    return context.github(base + "/contents/" + path + "?" + urllib.parse.urlencode({"ref": SWITCH_BRANCH}), raw=True)


def switch_push():
    """Job push (no Azure, no environment): recompute from configuration and push sf/vault-switch (config only)."""
    t = os.environ.get("SF_TARGET", "")
    config.target(t)
    read_inputs(t, "switch", drill=False)
    block = block_in("fencing")
    receipt, mapping = load_move()
    validate_move(block, receipt, mapping)
    files = switch_files(block, receipt)
    refs = context.github(context.repo_path() + "/git/matching-refs/heads/" + SWITCH_BRANCH)
    exists = any(isinstance(ref, dict) and ref.get("ref") == "refs/heads/" + SWITCH_BRANCH for ref in refs)
    if exists:
        try:
            same = all(json.loads(content) == _branch_content(path) for path, content in files.items())
        except Exception:
            same = False
        if not same:
            raise deploy.refused("vault-switch-branch-differs", "review the existing sf/vault-switch branch first")
    pushmod.push_branch(SWITCH_BRANCH, files, refresh=exists)
    print("NEXT review and merge " + SWITCH_BRANCH + "; then set SF_RECEIPT_ACCOUNT to " + block["destination"]["account"])
    return files


# ---------------------------------------------------------------- verify (6.8)

class VerifyJob(restore.RestoreJob):
    def __init__(self, target):
        super().__init__(target, "restore")
        self.workflow = WORKFLOW
        self.alert_key = "vault-verify"
        self.stage = "inventory"

    def fail(self, exc):
        if self.stage == "restore":
            return super().fail(exc)
        name = deploy.reason_of(exc)
        self.alert("deploy-failed", WORKFLOW + " phase=verify stopped with " + name + "; see the run's job summary.")
        self.line("refused: " + str(exc))


def destination_sha256(target, account, blob, version):
    """The sha256 of the destination object at the receipt's version, downloaded with the restore identity (6.8 step 2).
    https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-download (version-id)
    """
    directory = tempfile.mkdtemp(prefix="sf-verify-", dir=os.environ["RUNNER_TEMP"])
    try:
        path = Path(directory) / "archive.age"
        azure.az("storage", "blob", "download", "--account-name", account, "--container-name", "backups", "--name", blob,
                 "--version-id", version, "--file", str(path), "--auth-mode", "login",
                 target=target, side="vault", identity="restore", timeout=3600)
        return restore._file_sha256(path)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def check_inventory(target, blob, block, receipt, mapping):
    """6.8 step 2 with the restore identity: the blob is a map destination of this target, present at the receipt's
    version with the receipt's sha256, and every map destination of this target is in the destination listing.
    Returns that version."""
    account = block["destination"]["account"]
    try:
        entries = mapping["entries"]
        sources = [name for name, value in entries.items() if value == blob]
        record = [value for value in receipt["blobs"].values() if isinstance(value, dict) and value.get("name") == blob]
        if len(sources) != 1 or len(record) != 1:
            raise ValueError("blob not mapped")
        value = azure.blob_properties(target, account, "backups", blob, identity="restore")
        version, digest = record[0].get("version"), record[0].get("sha256")
        if not isinstance(version, str) or not version or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("receipt record")
        if not isinstance(value, dict) or value.get("versionId") != version or (value.get("metadata") or {}).get("target") != target:
            raise ValueError("version")
        if destination_sha256(target, account, blob, version) != digest:
            raise ValueError("sha256")
        listed = azure.blob_list(target, account, "backups", "", identity="restore")
        names = {item.get("name") for item in listed if isinstance(item, dict)}
        own = [value for name, value in entries.items() if name.startswith("receipts/" + target + "/")] + [blob]
        if any(value not in names for value in own):
            raise ValueError("inventory")
        return version
    except context.WorkflowError as exc:
        if exc.outcome == "invalid-request":
            raise
        raise invalid() from None
    except (KeyError, TypeError, ValueError, AttributeError, OSError):
        raise invalid() from None


def _verify(job):
    t = job.target
    context.require_host(t)
    blob = read_inputs(t, "verify", blob=True)
    if not isinstance(blob, str) or not re.fullmatch(MIGRATED, blob):
        raise deploy.refused("invalid-input", "blob")
    block = block_in("switched")
    receipt, mapping = load_move()
    version = check_inventory(t, blob, block, receipt, mapping)
    job.stage = "restore"
    restore._restore(job, dispatch_phase="verify", blob_pattern=MIGRATED, expected_version=version)
    run, attempt = job.stamp()
    manifest = dict(target=t, blob=blob, destination_account=block["destination"]["account"], verified_at=now().isoformat(),
                    run_id=run, attempt=attempt, workflow_sha=job.sha)
    job.line("VERIFY MANIFEST config/receipts/vault-move-verify-" + t + ".json")
    job.line(canonical(manifest))
    job.line("NEXT commit config/receipts/vault-move-verify-" + t + ".json with exactly this content through review")


def verify():
    deploy.install_signal_handler()
    job = VerifyJob(os.environ.get("SF_TARGET", ""))
    restore.guarded(job, _verify)
    return job


# ---------------------------------------------------------------- old trust (6.10)

def verify_manifest_valid(name, manifest, destination_account, entries):
    try:
        return (isinstance(manifest, dict) and set(manifest) == VERIFY_KEYS and manifest["target"] == name
                and manifest["destination_account"] == destination_account and manifest["blob"] in entries.values()
                and isinstance(manifest["blob"], str) and re.fullmatch(MIGRATED, manifest["blob"]) is not None
                and all(isinstance(manifest[key], str) for key in VERIFY_KEYS)
                and re.fullmatch(r"[1-9][0-9]{0,19}", manifest["run_id"]) is not None
                and re.fullmatch(r"[1-9][0-9]{0,19}", manifest["attempt"]) is not None
                and re.fullmatch(r"[0-9a-f]{40}", manifest["workflow_sha"]) is not None
                and _time(manifest["verified_at"]) is not None)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def old_trust_status(block, current):
    """None when old-trust-destroy is due, else the fixed status line (6.10)."""
    try:
        receipt, mapping = config.load(RECEIPT_PATH), config.load(MAP_PATH)
        barrier_at = _time(receipt["barrier"]["barrier_at"])
        entries = mapping["entries"]
        if not isinstance(entries, dict):
            raise ValueError()
    except (config.ConfigError, KeyError, TypeError, ValueError):
        return "old trust retained: restore verification pending"
    destination = block["destination"]["account"]
    verified = False
    for name in sorted(config.instance().get("targets") or {}):
        if not re.fullmatch(NAME, name):
            continue
        try:
            manifest = config.load("config/receipts/vault-move-verify-" + name + ".json")
        except config.ConfigError:
            continue
        verified |= verify_manifest_valid(name, manifest, destination, entries)
    if not verified:
        return "old trust retained: restore verification pending"
    # The old trust destroy deletes the source trust's SF VM Deallocator role, which Azure refuses while a host's
    # guardrail assignment uses it, and a later rebuild would name a deleted role: every host must first use the
    # destination trust's own role (README "Vault migration", step 10).
    own = destination_trust_roles(block["destination"])["deallocator_role_id"]
    for name in sorted(config.instance().get("targets") or {}):
        if not re.fullmatch(NAME, name):
            continue
        # Status first, as in the switch: a decommissioned host has no assignment, so its host inputs never block.
        try:
            if config.target(name).get("status") == "decommissioned":
                continue
        except config.ConfigError:
            pass
        try:
            role = host_deallocator_role(name)
        except config.ConfigError:
            return "old trust retained: host " + name + " inputs unavailable"
        if role is None or (own is not None and role.lower() == own.lower()):
            continue
        return "old trust retained: host " + name + " deallocator_role_id is not the destination trust's role"
    if timeguard.instant(current) < barrier_at + RETENTION:
        return "old trust retained: retention until " + (barrier_at + RETENTION).isoformat()
    return None
