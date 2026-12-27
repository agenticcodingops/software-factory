"""ph-restore: the rebuild phase (production) and the restore phase (restore) (WF-ph-restore).

Two separately dispatched and separately approved runs (ADR 0001 Workflows table,
ph-restore). Nothing time-bounds the gap between the two runs. op.lock exists only
during an upgrade, backup or restore, maintenance expires after at most 2 h, and
approval of the restore run has no deadline. The rebuilt host has no kit checkout
on its new OS disk and no post-timeCreated backup, so sfwf.ops.host_state
classifies it as uninitialized. The ph-ops, ph-power, ph-cost-guard, ph-deploy,
ph-rotate-age, ph-selftest, ph-vault-move fence and ph-move fence jobs refuse
credential, backup and test duties on such a host.

phase=rebuild (job rebuild, environment production, identity deploy) creates a VM
only when none exists (lost, or parked by ph-teardown mode=park) or resumes a VM
its own interrupted run created: the merged plan-guard refuses a VM replacement
even with --override-replace (P-B). It holds no mint, so it writes no render
record, pin receipt or other receipt. It fetches its own verified workflow SHA
through the host agent (P-H) before any sfctl call, then rejoins the tailnet.

phase=restore (job restore, environment restore, identities deploy and restore)
reads the backup's metadata, sets maintenance, starts a deallocated VM, checks
the pin, checks out the backup's kit commit, generates an ephemeral key, stages
the re-encrypted backup (operator or vault custody), encrypts a 1 h read SAS to
the pinned recipient and runs restore.sh --fenced. It never runs an upgrade, a
canary or a backup afterwards (gap 1); the upgrade is deferred to ph-deploy.
A repeated dispatch for the backup this host already restored runs only the steps
after the import; another backup is refused before anything on the host changes.

deploy.restore_power writes stop and backup records with mint, so neither phase
lets deploy.cleanup reach it: job.power is cleared right after deploy.prepare.

Interfaces and live assumptions:
https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command-managed
https://learn.microsoft.com/en-us/rest/api/storageservices/create-user-delegation-sas
https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-show
https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-list (metadata only with --include m)
https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-download (version-id)
https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-upload
https://learn.microsoft.com/en-us/cli/azure/keyvault/secret#az-keyvault-secret-show
https://age-encryption.org/v1 (recipient and identity formats)
https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands (job summary)
https://docs.python.org/3/library/signal.html
https://docs.python.org/3/library/subprocess.html (pass_fds)
"""

from datetime import timedelta
import functools
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import time

from . import config, context, deploy, envelope, ops, receipts, runcmd, selfref, terraform, timeguard

WORKFLOW = "ph-restore.yml"
PHASES = ("rebuild", "restore")
BOOLEANS = ("unfence", "accept_runner_exposure")
SHA = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"
BACKUP_ID = r"[0-9a-f]{32}"
# kit/backup-restore.py data_backup and publish_backup: 'backups/' + 'paperclip-hermes-<UTC>-<uuid4 hex>.tar.age'.
BLOB = r"backups/paperclip-hermes-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.tar\.age"
# Azure blob version IDs are UTC timestamps with up to seven fractional digits.
VERSION = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?Z"
ACCOUNT = r"[a-z0-9]{3,24}"
# An age identity (https://age-encryption.org/v1), spelled in two parts so no secret-key prefix literal is committed.
IDENTITY = "AGE-SECRET" + r"-KEY-1[02-9AC-HJ-NP-Z]{58}"
# P-G: the kit README "Restore on a prepared fresh host" form.
RESTORE_KEY = "/run/paperclip-hermes/restore.key"
RESTORE_TARGET = "/opt/software-factory/restored"
RESTORE_WORK_DIR = "/data"
STAGING_CONTAINER = "restore-staging"
READINESS_POLLS, READINESS_INTERVAL = 20, 30
STAGING_POLLS, STAGING_INTERVAL = 60, 60
REFRESH_BELOW = timedelta(minutes=30)
# Issue 58: a host command ends this long before the maintenance lease does (its az calls add up to 24 minutes), and a
# command that could need more than RENEW_BELOW gets a renewed lease when less is left.
LEASE_MARGIN = timedelta(minutes=25)
RENEW_BELOW = timedelta(minutes=90)
SAS_LIFETIME = timedelta(hours=1)
# Issue 83 P-S: reviewed module constant, False in this release. True reverses "the read SAS never reaches the host": the
# host fetches the staged blob itself with a 1 h read SAS for that one blob. Flip it only after the live probes (Q-E).
STAGED_FETCH = False
STAGED_DIR = "/data/restore-staged"
STAGED_BLOB = r"restore/([a-z0-9][a-z0-9-]{0,30}-[0-9]{1,20}-[0-9]{1,6})"
VERSIONED_KIT = "/opt/software-factory/kit-{sha}/hosting/paperclip-hermes/kit"
# Existing kinds keep their meaning; every other named failure of this module is restore-failed.
ALERTS = {"recipient-mismatch": "recipient-mismatch", "recipient-unproven": "recipient-unproven",
          "agent-unavailable": "agent-unavailable", "host-uninitialized": "host-uninitialized"}
FINISHED = "no rebuild needed; the host is installed; to replace a damaged VM, run ph-teardown target={t} mode=park confirm={rg}, then ph-restore phase=rebuild target={t}"
CANDIDATE = ("Re-run failed jobs of the interrupted rebuild run at its original SHA, or run ph-teardown target={t} mode=park "
             "confirm={rg} and then a new ph-restore phase=rebuild target={t}")
PENDING = ("ph-restore restored {t} from its backup. The host is fenced from messaging unless the run unfenced it, and it "
           "carries no sf-approved-sha: ph-ops will only deallocate it and ph-deploy refuses it until a re-authorization "
           "path for a restored VM lands (P-T, operator follow-up).")
# ph-ops only deallocates a VM without sf-approved-sha, so it takes no backup there and is not the next step.
DEFERRED = ("upgrade deferred: {t} restored at {kit}; in this release no workflow takes the first data backup of a restored host "
            "or upgrades it (P-T, operator follow-up)")
# Issue 83 P-T, only while deploy.REAUTHORIZE_RESTORED is True and only for ph-restore's own restore (not ph-move's).
PENDING_REAUTHORIZE = ("ph-restore restored {t} from its backup. The host is fenced from messaging unless the run unfenced it, "
                       "and it carries no sf-approved-sha: ph-ops will only deallocate it until an approved ph-deploy target={t} "
                       "at the release main's ops caller entries name takes its first data backup and re-authorizes it.")
DEFERRED_REAUTHORIZE = "upgrade deferred: {t} restored at {kit}; the re-authorizing ph-deploy run upgrades it"
# PR15 (issue 99): the operator action when the backup's kit records no restore evidence; nothing was restored.
EVIDENCE_UNSUPPORTED = ("the backup's kit records no restore evidence: the source must run a release whose kit writes "
                        "last-restore.json (PR15) before its fence backup; abort, upgrade the source and fence again; "
                        "nothing was restored")


# Issue 127: without --activate, sfctl would restart the restored project with the secrets of the prepared kit.
ACTIVATE_UNSUPPORTED = ("the backup's kit cannot activate a restore (restore.sh --activate): choose a backup made by a later "
                        "release, or restore by hand with the kit README; nothing was restored")


# A repeated dispatch: the host's records name what it restored (kit last-op.json and last-restore.json).
RESTORED = ("the host already holds a restored backup, and its record does not name this backup on this VM, activated in the "
            "installed kit; nothing was changed. Dispatch the restore again with the backup the host holds if ph-restore "
            "restored it, or clear the host first, sfctl restore-clear included (kit README, Clear a restore)")
RESTORED_GONE = ("the host's record names this backup, but the host did not confirm that the restored volumes still exist; "
                 "nothing was started. If they were deleted, finish with sfctl restore-clear on the host (kit README, Clear a "
                 "restore) and dispatch the restore again. If another operation was running, wait for it and dispatch again")
UNRESOLVED = ("a backup or restore on the host is still running or was interrupted, and sfctl recover did not settle it; wait for "
              "it, or see sfctl status and run sfctl recover on the host, then dispatch the restore again")
FETCH_UNAVAILABLE = "follow-up: a kit command and runcmd entry that fetch the staged blob with an encrypted read SAS (P-S)"
LEFTOVERS = "the one-use restore key and staged archive may remain on the host; the next restore removes them first"
# Issue 90: kit/bootstrap.sh --prepare-only set the old state aside, and its output does not reach this run.
RETAINED = ("old Docker state: if this host was rebuilt on a kept data disk, the old state is in /data/retained-<UTC time>. After "
            "the first successful data backup of the restored host, remove it by hand (kit README, A data disk kept from the "
            "old host)")
INTERRUPTED = ("an earlier restore was cut off during its import; it is now fenced and its volumes are kept. Clear them (kit README, "
               "Clear a restore), then dispatch the restore again")


def now():
    return deploy.datetime.now(deploy.timezone.utc)


def sleep(seconds):
    time.sleep(seconds)


def evidence_capable(status):
    """True when the kit's sfctl status names the last-restore key (null or set): the kit records restore evidence."""
    return isinstance(status, dict) and "last-restore" in status


def evidence_matches(record, backup_id, blob, vm):
    """The kit's last-restore record names this backup ID, blob and VM, and completed after the VM's creation.

    The backup ID and blob are the restore job's claim, relayed and recorded by the host (kit last-restore.json)."""
    try:
        return (isinstance(record, dict) and isinstance(backup_id, str) and record.get("backup_id") == backup_id
                and isinstance(blob, str) and record.get("blob") == blob and isinstance(record.get("vm_id"), str)
                and isinstance(vm.get("id"), str) and record["vm_id"].lower() == vm["id"].lower()
                and timeguard.instant(record.get("completed_at")) >= timeguard.instant(vm["timeCreated"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def holds_restore(record, vm):
    """The kit's last-restore record names any restore on this VM since its creation."""
    return isinstance(record, dict) and evidence_matches(record, record.get("backup_id"), record.get("blob"), vm)


def resumable(status, backup_id, blob, vm):
    """The installed kit runs the restore of this backup: only restore.sh --activate leaves it so, and records it."""
    record = (status or {}).get("last-restore")
    return ((status or {}).get("restore-activate") is True and evidence_matches(record, backup_id, blob, vm)
            and record.get("activated") is True)


def restored_volumes_exist(target):
    """sfctl restore-check: the project still has exactly the volumes that its restore recorded."""
    return (runcmd.json_line(deploy._run(target, "sf-restore-check", ["sfctl", "restore-check"])) or {}).get("restored") is True


def staged_delivery(target):
    """P-S seam, pure (move.py checks it before any Azure call): fetch_staged only while STAGED_FETCH is True, else None."""
    return fetch_staged if STAGED_FETCH is True else None


def fetch_staged(target, ciphertext, staging_blob, digest, *, sha, account):
    """Issue 83 P-S: the host fetches the staged blob with the encrypted read SAS; returns the archive's host path.

    _restore has activated the backup's kit commit, which may predate fetch-staged, so the command runs from the
    agent-verified checkout of this workflow's SHA (sf-host-agent fetch without --prepare-only, never activated).
    """
    match = re.fullmatch(STAGED_BLOB, staging_blob) if isinstance(staging_blob, str) else None
    if match is None or not re.fullmatch(SHA, sha) or not re.fullmatch(DIGEST, digest) or not re.fullmatch(ACCOUNT, account):
        raise deploy.refused("restore-fetch-failed", "staged fetch arguments")
    kit = VERSIONED_KIT.format(sha=sha)
    try:
        fetched = runcmd.agent(target, "fetch", sha)
    except context.WorkflowError as exc:
        if deploy.reason_of(exc) == "source-mismatch":
            raise
        raise deploy.refused("restore-fetch-failed", "the agent did not verify the workflow's kit checkout") from None
    if fetched.get("fetched") != sha or fetched.get("path") != kit:
        raise deploy.refused("restore-fetch-failed", "the agent did not verify the workflow's kit checkout")
    name = match.group(1)
    result = deploy._run(target, "sf-fetch-staged", [kit + "/sfctl", "fetch-staged", "--account", account, "--name", name,
                                                     "--sha256", digest], protected=ciphertext)
    value = runcmd.json_line(result)
    if (value is None or set(value) != {"path", "sha256", "size"} or value["path"] != STAGED_DIR + "/" + name + ".tar.age"
            or value["sha256"] != digest or type(value["size"]) is not int or value["size"] <= 0):
        raise deploy.refused("restore-fetch-failed", "fetch-staged did not place the staged archive")
    return value["path"]


class RestoreJob(deploy.Job):
    def __init__(self, target, phase):
        super().__init__(target, WORKFLOW)
        self.phase = phase
        self.alert_key = phase
        self.until = None

    def fail(self, exc):
        name = deploy.reason_of(exc)
        kind = ALERTS.get(name, "restore-failed")
        if kind == "recipient-unproven":
            self.alert(kind, "Recipient pinning could not prove the host; nothing was delivered.", reason=exc.reason or name)
        else:
            self.alert(kind, "ph-restore phase=" + self.phase + " stopped with " + name + "; see the run's job summary.")
        self.line("refused: " + str(exc))


def guarded(job, body):
    """deploy.run_job, with any unexpected exception turned into a fixed named refusal."""
    def run(job):
        try:
            body(job)
        except (context.WorkflowError, runcmd.RunCommandTransportError, KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            # Arbitrary exceptions may carry request data; print a fixed reason.
            raise deploy.refused("unexpected-failure", "see the run log") from None
    deploy.run_job(job, run)


def boolean(key):
    value = ops.event_input(key)
    if value is None or value is False or value == "false":
        return False
    if value is True or value == "true":
        return True
    raise deploy.refused("invalid-input", key)


def read_inputs(phase, *, dispatch_phase=None, blob_pattern=BLOB):
    """Dispatch inputs reach Python only through ops.event_input (6.2).

    ph-vault-move's verify runs this protocol with dispatch_phase "verify" and its migrated-archive pattern.
    """
    if ops.event_input("phase") != (dispatch_phase or phase) or phase not in PHASES:
        raise deploy.refused("invalid-input", "phase")
    values = {key: boolean(key) for key in BOOLEANS}
    blob = ops.event_input("blob")
    if phase == "rebuild" and blob in (None, ""):
        blob = None
    elif not isinstance(blob, str) or not re.fullmatch(blob_pattern, blob):
        raise deploy.refused("invalid-input", "blob")
    values["blob"] = blob
    return values


def prepare(job, vm):
    """deploy.prepare, then clear job.power at once so cleanup never runs restore_power (mint)."""
    # Taken before the tag is written, here and below, so that it is never later than the deadline in the tag.
    until = now() + timeguard.MAINTENANCE_CAP
    try:
        deploy.prepare(job, vm)
    finally:
        initial, job.power = job.power, None
    job.until = until
    return initial


def set_maintenance(job):
    azure_set = deploy.azure.set_maintenance
    until = now() + timeguard.MAINTENANCE_CAP
    job.maintenance = True  # before the write, as in deploy.prepare
    azure_set(job.target, now() + timeguard.MAINTENANCE_CAP, now=now())
    job.until = until


def refresh(job):
    """Issue 58: renew the 2 h maintenance deadline before each long command."""
    until = now() + timeguard.MAINTENANCE_CAP
    deploy.refresh_maintenance(job)
    job.until = until


def command_seconds(job, wanted):
    """Issue 58: the seconds a host command may run so that it ends inside the maintenance lease, renewed first when short."""
    if not job.maintenance:
        return wanted
    if job.until is None or job.until - now() - LEASE_MARGIN < min(timedelta(seconds=wanted), RENEW_BELOW):
        refresh(job)
    return min(wanted, int((job.until - now() - LEASE_MARGIN).total_seconds()))


def leased(body):
    """No host command of body outlives the maintenance lease."""
    @functools.wraps(body)
    def run(job, *args, **kwargs):
        with runcmd.limited(lambda wanted: command_seconds(job, wanted)):
            return body(job, *args, **kwargs)
    return run


def wait_ready(target, pause, guidance):
    """Poll agent status until cloud-init is done (6.4 step 3); retry-later after the last poll refuses."""
    for attempt in range(READINESS_POLLS):
        try:
            status, _ = runcmd.agent(target, "status")
            runcmd.readiness(status)
            return status
        except context.WorkflowError as exc:
            if exc.outcome != "retry-later":
                raise
        if attempt < READINESS_POLLS - 1:
            pause(READINESS_INTERVAL)
    raise deploy.refused("retry-later", guidance)


def resource_group(target):
    return config.host(target)["resource_group_name"]


def rebuild_finished(vm, status, sha, target):
    """azure._unfinished's rebuild rule with the P-H SHA: True means no rebuild is needed.

    Only called with a CURRENT tag. current null: unfinished, and no sfctl call.
    current set: finished unless it equals this run's fetch SHA and the kit is
    uninitialized for this VM (runcmd.host_initialized None).
    """
    current = status.get("current")
    if current is None:
        return False
    if current != sha:
        return True
    return runcmd.host_initialized(runcmd.kit_status(target), vm["id"], vm["timeCreated"]) is not None


def check_pin(target, vm, recipient):
    """Carry-forward: the live VM identity and its CURRENT tag must match the agent recipient."""
    live = deploy.azure.vm_show(target) or {}
    if live.get("id") != vm["id"] or live.get("vmId") != vm["vmId"]:
        raise context.WorkflowError("invalid-state", "VM identity changed")
    try:
        envelope.check_recipient(live.get("tags", {}).get("sf-delivery-recipient"), vm["vmId"], recipient)
    except envelope.RecipientMismatch:
        raise deploy.refused("recipient-mismatch", "approved rebuild required") from None
    return live


# ---------------------------------------------------------------- phase=rebuild (6.3)

def rebuild():
    deploy.install_signal_handler()
    job = RestoreJob(os.environ.get("SF_TARGET", ""), "rebuild")
    guarded(job, _rebuild)


@leased
def _rebuild(job):
    t = job.target
    context.require_host(t)
    opts = read_inputs("rebuild")
    job.sha = selfref.verify()["workflow_sha"]
    deploy.policy_lint(job)
    job.line("policy-lint: enforcing passed")
    rg = resource_group(t)
    variables = deploy.keep_daily_stop(job, config.load_host_variables(t))
    if variables.get("parked", False) is not False:
        raise context.WorkflowError("invalid-state", "parked configuration")
    # Step 2: a CURRENT tag decides "no rebuild needed" before maintenance, any apply, fetch or join key.
    vm = deploy.azure.vm_show(t)
    if vm is not None and envelope.tag_state(vm["tags"].get("sf-delivery-recipient"), vm["vmId"]) == envelope.CURRENT:
        if deploy.azure.power_state(t) in ("deallocated", "stopped"):
            # A deallocated VM cannot answer a run command: start it under maintenance first (recorded deviation).
            prepare(job, vm)
            wait_ready(t, sleep, "re-run the approved rebuild")
            job.line("power left as is after a refusal; " + deploy.later_stop(t))
        status, _ = runcmd.agent(t, "status")
        if rebuild_finished(vm, status, job.sha, t):
            raise deploy.refused("phase-finished", FINISHED.format(t=t, rg=rg))
    variables = deploy.sized(variables, vm)
    # Step 3.
    if vm is not None and not job.maintenance:
        prepare(job, vm)
    # Step 4.
    deploy.apply_tailnet(job, first_install=True)
    # Step 5.
    with deploy.host_stack(t) as directory:
        try:
            result = terraform.host_apply(t, receipt_custom_data=None, render_records=lambda: [], holds_mint=False,
                                          override_replace=False, working_dir=directory, variables=variables,
                                          restore_mode=True, kit_commit=job.sha)
        except context.WorkflowError as exc:
            name = deploy.reason_of(exc)
            if name == "orphan-vm":
                raise
            if name == "no accepted custom_data candidate":
                raise context.WorkflowError(exc.outcome, exc.reason, CANDIDATE.format(t=t, rg=rg)) from None
            raise deploy.refused("deploy-failed", "host apply: " + deploy.cause_of(exc)) from None
    job.line("host applied (restore mode, " + result.custom_data_source + ")")
    # Step 6.
    vm = deploy.azure.vm_show(t)
    if vm is None or vm["vmId"] != result.apply_vm_id:
        raise context.WorkflowError("invalid-state", "post-apply VM identity mismatch")
    job.vm = vm
    if not job.maintenance:
        # Maintenance needs an existing VM: for an absent VM it follows the create (recorded deviation).
        set_maintenance(job)
    job.line("VM " + vm["id"] + " vmId " + vm["vmId"] + " timeCreated " + timeguard.instant(vm["timeCreated"]).isoformat())
    # Step 7.
    digest = result.rendered_agent_sha256 if result.custom_data_source == "fresh-render" else result.derived_agent_sha256
    outcome = deploy.pin(job, result, digest)
    job.line("recipient pin: " + outcome["outcome"])
    # Step 8: the agent fetch precedes every sfctl call (gap 0).
    status, _ = runcmd.agent(t, "status")
    if status.get("current") == job.sha:
        job.line("kit already prepared at this SHA")
    else:
        fetched = runcmd.agent(t, "fetch", job.sha, "--prepare-only")
        if fetched.get("prepared") is not True:
            raise deploy.refused("deploy-failed", "fetch --prepare-only did not prepare")
        job.line("kit prepared at the job SHA")
    # Step 9: carry-forward, before any join-key envelope.
    recipient = runcmd.agent(t, "recipient")
    check_pin(t, vm, recipient)
    # Step 10 (P-F): checked before the key is minted, so no unusable preauthorized key is left in state.
    path = deploy.join_receipt(job)
    if path is None:
        raise deploy.refused("tailnet-join-receipt-unavailable", "the host receipt writer failed; the rebuild is resumable")
    # Step 11.
    key = deploy.join_key(job, recipient)
    check_pin(t, vm, recipient)  # rule 18: re-checked immediately before the delivery
    joined = deploy._run(t, "sf-join-tailnet", ["sfctl", "join-tailnet", "--policy-receipt", path], protected=key)
    if joined.exit_code:
        raise deploy.refused("deploy-failed", "join-tailnet failed")
    job.line("tailnet joined")
    # Issue 128: this job has no mint identity (ph-restore.yml rebuild); ph-deploy records the node (record_rebuilt_node).
    job.line("tailnet node: not recorded yet (ph-deploy records it when it re-authorizes the restored host)")
    # Step 12.
    job.line("rebuild complete: " + t + " vmId " + vm["vmId"] + "; next: dispatch ph-restore phase=restore target=" + t
             + " blob=" + (opts["blob"] or "<blob>") + " and approve it in the restore environment")


# ---------------------------------------------------------------- phase=restore (6.4)

def restore():
    deploy.install_signal_handler()
    job = RestoreJob(os.environ.get("SF_TARGET", ""), "restore")
    guarded(job, _restore)


def metadata(target, blob, *, source_target=None):
    """6.4 step 4: the backup blob's metadata, read with the restore identity.

    source_target (ph-move restore only): the blob is the source target's backup restored onto this target.
    """
    try:
        value = deploy.azure.blob_properties(target, ops.account(), "backups", blob, identity="restore")
        meta = value["metadata"]
        version, length = value["versionId"], value["properties"]["contentLength"]
        checks = ((meta.get("kit_commit"), SHA), (meta.get("recipient_fp"), DIGEST), (meta.get("backup_id"), BACKUP_ID),
                  (version, VERSION))
        if (any(not isinstance(item, str) or not re.fullmatch(pattern, item) for item, pattern in checks)
                or meta.get("target") != (source_target or target) or type(length) is not int or length <= 0):
            raise ValueError()
        return {"kit_commit": meta["kit_commit"], "recipient_fp": meta["recipient_fp"], "backup_id": meta["backup_id"],
                "version": version, "size": length}
    except context.WorkflowError as exc:
        if exc.outcome in ("invalid-request",):
            raise
        raise deploy.refused("blob-metadata-invalid", "the backup blob's metadata is unreadable or malformed") from None
    except (KeyError, TypeError, ValueError, AttributeError):
        raise deploy.refused("blob-metadata-invalid", "the backup blob's metadata is unreadable or malformed") from None


def staging_account():
    """The staging account of the vault this job selects (config.vault_for purpose backups; <prefix>staging by default)."""
    try:
        account = config.vault_for(os.environ.get("SF_TARGET", ""), purpose="backups")["staging_account"]
    except config.ConfigError as exc:
        if str(exc) != "instance prefix required":
            raise
        account = ""
    if not isinstance(account, str) or not re.fullmatch(ACCOUNT, account):
        raise context.WorkflowError("instance-setting-missing", "prefix")
    return account


def staged_entry(target, account, name, fingerprint):
    """The exact staging blob with matching metadata, else None (the list carries no metadata)."""
    items = deploy.azure.blob_list(target, account, STAGING_CONTAINER, name, identity="restore")
    if not isinstance(items, list):
        raise deploy.refused("staging-unreadable", "restore-staging listing")
    if not any(isinstance(item, dict) and item.get("name") == name for item in items):
        return None
    value = deploy.azure.blob_properties(target, account, STAGING_CONTAINER, name, identity="restore")
    meta = value.get("metadata") if isinstance(value, dict) else None
    if (not isinstance(meta, dict) or meta.get("source_recipient_fp") != fingerprint
            or not isinstance(meta.get("sha256"), str) or not re.fullmatch(DIGEST, meta["sha256"])):
        return None
    return meta["sha256"]


def operator_custody(job, account, blob, meta, recipient, staging_blob):
    t = job.target
    job.line("sf restore-assist --backup-account " + ops.account() + " --staging-account " + account + " --blob " + blob
             + " --version " + meta["version"] + " --staging-blob " + staging_blob + " --ephemeral-recipient " + recipient
             + " --key-cmd EXECUTABLE --apply")
    job.line("waiting up to 60 minutes for the staged blob " + staging_blob)
    for attempt in range(STAGING_POLLS):
        if attempt:
            sleep(STAGING_INTERVAL)
        if job.until is None or job.until - now() < REFRESH_BELOW:
            refresh(job)
        digest = staged_entry(t, account, staging_blob, meta["recipient_fp"])
        if digest is not None:
            job.line("staged blob found")
            return digest
    raise deploy.refused("staging-timeout", "dispatch the restore again and run sf restore-assist for its new key within 60 minutes")


def _age(binary, *args, **kwargs):
    return subprocess.run([binary, *args], capture_output=True, timeout=600, **kwargs)


def _identity_pipe(key):
    read, write = os.pipe()
    try:
        os.write(write, key)  # an age identity is far below PIPE_BUF
    finally:
        os.close(write)
    return read


def _proves(binary, key, recipient):
    """The vault key decrypts a fresh challenge encrypted to the entry's recipient (no age-keygen on the runner)."""
    challenge = secrets.token_bytes(32)
    sealed = _age(binary, "-r", recipient, input=challenge)
    if sealed.returncode or not sealed.stdout:
        return False
    descriptor = _identity_pipe(key)
    try:
        opened = _age(binary, "-d", "-i", "/dev/fd/" + str(descriptor), input=sealed.stdout, pass_fds=(descriptor,))
    finally:
        os.close(descriptor)
    return opened.returncode == 0 and opened.stdout == challenge


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1048576), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _head(path):
    with Path(path).open("rb") as stream:
        return stream.read(22)


def reencrypt_on_runner(target, *, blob, version, entry, ephemeral, account, staging_blob, fingerprint, lease=lambda: None):
    """Vault custody: decrypt with the vault key and re-encrypt to the ephemeral recipient through a kernel pipe.

    The key is read into memory only and reaches age on an inherited pipe
    descriptor (the bootstrap restore_assist/reencrypt pattern); plaintext flows
    only from one age process to the other and never touches disk, argv or env.
    """
    binary = deploy.age_binary()
    directory = tempfile.mkdtemp(prefix="sf-restore-", dir=os.environ["RUNNER_TEMP"])
    try:
        version_check = _age(binary, "--version", text=True)
        if version_check.returncode or version_check.stdout.strip() not in ("1.2.1", "v1.2.1"):
            raise ValueError()
        secret = deploy.azure.az("keyvault", "secret", "show", "--id", entry["version_uri"], target=target, side="vault", identity="restore")
        value = secret.get("value") if isinstance(secret, dict) else None
        if not isinstance(value, str) or not value.isascii() or not re.search(r"^" + IDENTITY + r"$", value, re.M):
            raise ValueError()
        key = value.encode("ascii")
        del secret, value
        if not _proves(binary, key, entry["recipient"]):
            raise ValueError()
        source, staged = Path(directory) / "source.age", Path(directory) / "staged.age"
        lease()  # each step below can take long; the maintenance lease lasts 2 h
        deploy.azure.az("storage", "blob", "download", "--account-name", ops.account(), "--container-name", "backups", "--name", blob,
                        "--version-id", version, "--file", str(source), "--auth-mode", "login",
                        target=target, side="vault", identity="restore", timeout=3600)
        lease()
        descriptor, children = _identity_pipe(key), []
        try:
            with source.open("rb") as stdin, staged.open("xb") as stdout:
                decrypt = subprocess.Popen([binary, "-d", "-i", "/dev/fd/" + str(descriptor)], pass_fds=(descriptor,),
                                           stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                children.append(decrypt)
                os.close(descriptor)
                descriptor = None
                encrypt = subprocess.Popen([binary, "-r", ephemeral], stdin=decrypt.stdout, stdout=stdout, stderr=subprocess.DEVNULL)
                children.append(encrypt)
                decrypt.stdout.close()
                encrypted, decrypted = encrypt.wait(timeout=5400), decrypt.wait(timeout=60)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            for child in children:  # both have ended after a normal exit
                if child.poll() is None:
                    child.kill()
                child.wait()
        del key
        if encrypted or decrypted or _head(staged) != b"age-encryption.org/v1\n":
            raise ValueError()
        digest = _file_sha256(staged)
        lease()
        deploy.azure.az("storage", "blob", "upload", "--account-name", account, "--container-name", STAGING_CONTAINER,
                        "--name", staging_blob, "--file", str(staged), "--metadata", "source_recipient_fp=" + fingerprint,
                        "sha256=" + digest, "--overwrite", "false", "--auth-mode", "login",
                        target=target, side="vault", identity="restore", timeout=3600)
        lease()
        back = Path(directory) / "readback.age"
        deploy.azure.az("storage", "blob", "download", "--account-name", account, "--container-name", STAGING_CONTAINER,
                        "--name", staging_blob, "--file", str(back), "--auth-mode", "login",
                        target=target, side="vault", identity="restore", timeout=3600)
        if _file_sha256(back) != digest:
            raise ValueError()
        return digest
    except Exception:
        raise deploy.refused("reencrypt-failed", "re-encryption on the runner failed") from None
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def vault_custody(job, opts, account, blob, meta, recipient, staging_blob):
    t = job.target
    if not opts["accept_runner_exposure"]:
        raise deploy.refused("runner-exposure-not-accepted", "vault custody re-encrypts on the runner: dispatch with accept_runner_exposure=true")
    try:
        keys = config.load("config/age-keys.json")
        entry = keys[meta["recipient_fp"]]
        if (not isinstance(entry, dict) or entry.get("enabled") is not True or not isinstance(entry.get("version_uri"), str)
                or not re.fullmatch(r"https://[a-z0-9-]{3,24}\.vault\.azure\.net/secrets/[A-Za-z0-9-]{1,127}/[0-9a-f]{32}", entry["version_uri"])
                or envelope.fingerprint(entry.get("recipient")) != meta["recipient_fp"]):
            raise ValueError()
    except (config.ConfigError, KeyError, TypeError, ValueError):
        raise deploy.refused("custody-key-unknown", "config/age-keys.json has no enabled entry for the backup's recipient") from None
    digest = reencrypt_on_runner(t, blob=blob, version=meta["version"], entry=entry, ephemeral=recipient, account=account,
                                 staging_blob=staging_blob, fingerprint=meta["recipient_fp"], lease=lambda: refresh(job))
    job.line("re-encrypted on the runner and staged")
    return digest


@leased
def _restore(job, *, dispatch_phase="restore", blob_pattern=BLOB, source_target=None, next_step=None, expected_version=None):
    """ph-restore's restore flow; ph-vault-move verify and ph-move restore reuse it.

    next_step (ph-move only) is a mapping with "prepare", "pending" and "deferred" texts that replace the ph-restore and
    ph-deploy wording of the rebuild-required and rebuild-incomplete guidance, the restore-pending text and the deferred
    upgrade line. The defaults leave ph-restore and ph-vault-move unchanged.
    expected_version is the blob version that the caller has already checked; another current version refuses.
    """
    t = job.target
    context.require_host(t)
    opts = read_inputs("restore", dispatch_phase=dispatch_phase, blob_pattern=blob_pattern)
    job.sha = selfref.verify()["workflow_sha"]
    # After a vault switch the vault holds an older archive under its migrated name. name is only for reads from the vault:
    # the evidence keeps the dispatched blob, which a repeated dispatch and ph-move authorize compare.
    blob = opts["blob"]
    name = receipts.resolve(blob, receipts.migration_map(t))
    # Step 1.
    vm = deploy.azure.vm_show(t)
    if vm is None:
        raise deploy.refused("rebuild-required", next_step["prepare"] if next_step else "dispatch ph-restore phase=rebuild target=" + t + " first")
    deliver = staged_delivery(t)
    # Issue 90: never start a VM for a restore that cannot finish. A running host is asked first (below), because it may
    # already hold this backup and then needs no delivery.
    if deliver is None and deploy.azure.power_state(t) in ("deallocated", "stopped"):
        raise deploy.refused("restore-fetch-unavailable", FETCH_UNAVAILABLE)
    # Step 4 comes before the first change, so an archive that cannot be used leaves the VM and its maintenance as they are.
    meta = metadata(t, name, source_target=source_target)
    if expected_version is not None and meta["version"] != expected_version:
        raise deploy.refused("blob-metadata-invalid", "the backup blob's current version is not the version that was checked")
    if name != blob:
        job.line("the vault move stored this backup as " + name)
    job.line("backup " + meta["backup_id"] + " at kit " + meta["kit_commit"])
    # Step 2.
    set_maintenance(job)
    # Step 3: the unbounded gap may leave the rebuilt host deallocated (gap 20).
    if deploy.azure.power_state(t) in ("deallocated", "stopped"):
        deploy.azure.start(t)
        wait_ready(t, sleep, "re-run the approved restore")
        job.line("VM started for the restore")
    # Step 5.
    recipient = runcmd.agent(t, "recipient")
    check_pin(t, vm, recipient)
    status, _ = runcmd.agent(t, "status")
    if status.get("current") is None:
        raise deploy.refused("rebuild-incomplete", next_step["prepare"] if next_step else "complete ph-restore phase=rebuild first")
    held = runcmd.kit_status(t)
    if runcmd.host_initialized(held, vm["id"], vm["timeCreated"]) == "backup":
        raise deploy.refused("host-initialized", "a restore never runs over a host with a backup taken since its creation")
    # Before the kit moves to another commit: only the kit that an interrupted restore ran from can settle it.
    held = settle(job, held)
    kit, record = meta["kit_commit"], (held or {}).get("last-restore")
    if resumable(held, meta["backup_id"], blob, vm) and status["current"] == kit:
        if not restored_volumes_exist(t):
            raise deploy.refused("host-restored", RESTORED_GONE)
        job.line("this backup is already restored on this VM; only the steps after the import run")
        discard(job)
        return _after_import(job, opts, vm, kit, next_step)
    if runcmd.host_initialized(held, vm["id"], vm["timeCreated"]) == "restore" or holds_restore(record, vm):
        raise deploy.refused("host-restored", RESTORED)
    if deliver is None:
        raise deploy.refused("restore-fetch-unavailable", FETCH_UNAVAILABLE)
    # Step 6.
    if status["current"] != kit:
        fetched = runcmd.agent(t, "fetch", kit, "--prepare-only")
        if fetched.get("prepared") is not True:
            raise deploy.refused("kit-checkout-failed", "fetch --prepare-only did not prepare")
        again, _ = runcmd.agent(t, "status")
        if again.get("current") != kit:
            raise deploy.refused("kit-checkout-failed", "the agent did not move to the backup's kit commit")
    job.line("kit checked out at the backup's kit commit")
    # PR15 (issue 99): the host records which backup it restored (kit last-restore.json), so a repeated dispatch can tell.
    # Only a kit whose sfctl status has the last-restore key writes it, and the restore runs the backup's kit. ph-move
    # needs the record later, so its fence backup must come from such a kit.
    prepared = runcmd.kit_status(t) or {}
    evidence = evidence_capable(prepared)
    if source_target is not None and not evidence:
        raise deploy.refused("restore-evidence-unsupported", EVIDENCE_UNSUPPORTED)
    if prepared.get("restore-activate") is not True:
        raise deploy.refused("restore-activate-unsupported", ACTIVATE_UNSUPPORTED)
    hostname = destination_name(t)
    # Issue 123: this job owns the one-use key and the staged archive. An earlier run may have died before its cleanup.
    if not discard(job):
        raise deploy.refused("restore-failed", "the leftovers of an earlier restore could not be removed")
    try:
        _restore_staged(job, opts, vm, meta, deliver, evidence, blob, name, hostname)
    except (KeyboardInterrupt, SystemExit):
        # A cancelled runner has seconds, and cleanup must still lapse the maintenance and open host-run-cancelled.
        job.line("NOTICE the run was cancelled: " + LEFTOVERS)
        raise
    except BaseException:
        # Also when restore.sh failed or its outcome is unknown. A restore that still runs holds the operation lock, so
        # restore-abort then changes nothing.
        discard(job)
        raise
    _after_import(job, opts, vm, kit, next_step)


def settle(job, status):
    """The kit's status with no unresolved operation. An interrupted restore is fenced with sfctl recover first."""
    t, operation = job.target, (status or {}).get("service-op")
    if not isinstance(operation, dict) or operation.get("phase") == "complete":
        return status
    if operation.get("operation") != "restore" or deploy._run(t, "sf-recover", ["sfctl", "recover"]).exit_code:
        raise deploy.refused("restore-unresolved", UNRESOLVED)
    job.line("an interrupted restore was fenced on the host")
    if operation.get("step") != "prepare":
        discard(job)
        raise deploy.refused("restore-unresolved", INTERRUPTED)
    return runcmd.kit_status(t)


def destination_name(target):
    """This host's own MagicDNS name (sfctl tailnet-node): the archive holds the source host's."""
    name = (runcmd.json_line(deploy._run(target, "sf-tailnet-node", ["sfctl", "tailnet-node"])) or {}).get("dns_name")
    if not isinstance(name, str) or not re.fullmatch(deploy.TAILNET_DNS_NAME, name):
        raise deploy.refused("restore-hostname-unknown", "the host does not report its tailnet name; check that it joined the "
                             "tailnet (tailscale status on the host), then dispatch the restore again; nothing was restored")
    return name


def discard(job):
    """sfctl restore-abort: delete the one-use restore key and the staged archives; never raises."""
    try:
        done = deploy._run(job.target, "sf-restore-abort", ["sfctl", "restore-abort"]).exit_code == 0
    except Exception:
        done = False
    if not done:
        job.line("NOTICE the host is busy or did not answer: " + LEFTOVERS)
    return done


def _restore_staged(job, opts, vm, meta, deliver, evidence, blob, name, hostname):
    """name is the archive's blob name in the vault; blob is the dispatched name, for the evidence."""
    t = job.target
    # Step 7.
    result = deploy._run(t, "sf-restore-key", ["sfctl", "restore-key-ephemeral"])
    line = result.stdout.removesuffix("\n")
    if result.exit_code or not re.fullmatch(envelope.RECIPIENT, line):
        raise deploy.refused("restore-failed", "ephemeral key")
    ephemeral = line
    job.line("ephemeral key generated")
    # Step 8.
    custody = config.instance().get("custody")
    if custody not in ("operator", "vault"):
        raise context.WorkflowError("instance-setting-missing", "custody")
    account = staging_account()
    run, attempt = job.stamp()
    staging_blob = "restore/" + t + "-" + run + "-" + attempt
    if custody == "operator":
        digest = operator_custody(job, account, name, meta, ephemeral, staging_blob)
    else:
        digest = vault_custody(job, opts, account, name, meta, ephemeral, staging_blob)
    # Step 9: a 1 h read SAS for the staging container (for the staged blob alone with P-S), encrypted only to the pinned
    # recipient.
    if STAGED_FETCH is True:
        sas = deploy.azure.blob_read_sas(t, account, staging_blob, expires=now() + SAS_LIFETIME, now=now(), identity="restore")
    else:
        sas = deploy.azure.user_delegation_sas(t, account, STAGING_CONTAINER, expires=now() + SAS_LIFETIME, now=now(),
                                               permissions="r", identity="restore")
    if not isinstance(sas, str) or not sas or any(character.isspace() for character in sas):
        raise deploy.refused("restore-failed", "read SAS")
    recipient = runcmd.agent(t, "recipient")
    check_pin(t, vm, recipient)
    url = "https://" + account + ".blob.core.windows.net/" + STAGING_CONTAINER + "/" + staging_blob + "?" + sas
    ciphertext = envelope.encrypt(url.encode("ascii"), recipient, binary=deploy.age_binary())
    del sas, url
    # Step 10.
    if STAGED_FETCH is True:
        refresh(job)
        path = deliver(t, ciphertext, staging_blob, digest, sha=job.sha, account=account)
    else:
        path = deliver(t, ciphertext, staging_blob, digest)
    if not isinstance(path, str) or not re.fullmatch(runcmd.SAFE_PATH, path):
        raise deploy.refused("restore-fetch-unavailable", "the staged archive path is malformed")
    # Step 11.
    refresh(job)
    argv = ["restore.sh", "--fenced", "--archive", path, "--identity", RESTORE_KEY, "--staged", "--target", RESTORE_TARGET,
            "--hostname", hostname, "--work-dir", RESTORE_WORK_DIR, "--activate"]
    if evidence:
        # The restore job's claim, relayed to the host: the archive itself does not carry the backup ID or blob.
        argv += ["--backup-id", meta["backup_id"], "--blob", blob, "--vm-id", vm["id"]]
    restored = deploy._run(t, "sf-restore", argv)
    if restored.exit_code:
        raise deploy.refused("restore-failed", "restore.sh failed; applications stay stopped")
    # Step 12.
    recorded = runcmd.kit_status(t)
    if runcmd.host_initialized(recorded, vm["id"], vm["timeCreated"]) != "restore":
        raise deploy.refused("restore-failed", "restore not recorded")
    if evidence and not evidence_matches((recorded or {}).get("last-restore"), meta["backup_id"], blob, vm):
        raise deploy.refused("restore-failed", "restore evidence not recorded")
    job.line("restore.sh --fenced complete; --staged removed the ephemeral key and the staged archive")


def _after_import(job, opts, vm, kit, next_step):
    """Steps 13 and 14, safe to repeat."""
    t = job.target
    # Step 13.
    if deploy._run(t, "sf-messaging-off", ["sfctl", "messaging", "off"]).exit_code:
        raise deploy.refused("restore-failed", "messaging off failed")
    health = runcmd.health(t)
    healthy = isinstance(health, dict) and health.get("healthy") is True
    if not healthy:
        raise deploy.refused("restore-failed", "health failed after restore")
    job.line("health: healthy with messaging off")
    if opts["unfence"]:
        if deploy._run(t, "sf-messaging-on", ["sfctl", "messaging", "on"]).exit_code:
            raise deploy.refused("restore-failed", "messaging on failed")
        job.line("messaging on (unfenced)")
    else:
        job.line("messaging stays off (unfence requires unfence=true and a healthy host)")
    # Step 14: gap 1 defers the upgrade; P-T re-authorizes only while deploy.REAUTHORIZE_RESTORED is True, and then the
    # key is the one ph-deploy resolves.
    reauthorize = deploy.REAUTHORIZE_RESTORED is True and next_step is None
    pending, later = (PENDING_REAUTHORIZE, DEFERRED_REAUTHORIZE) if reauthorize else (PENDING, DEFERRED)
    text = next_step["pending"] if next_step else pending.format(t=t)
    if kit != job.sha:
        deferred = next_step["deferred"] if next_step else later.format(t=t, kit=kit)
        job.line(deferred)
        text += " " + deferred[0].upper() + deferred[1:] + "."
    # Keyed by VM for ph-restore, so a re-authorization that is enabled later still resolves it (issue 123).
    job.alert("restore-pending", text, key="restore-" + vm["vmId"] if next_step is None else "-".join(job.stamp()))
    if next_step is None:  # a move restores onto a new data disk
        job.line(RETAINED)
    job.line("restore complete: " + t + "; restore-pending raised")
