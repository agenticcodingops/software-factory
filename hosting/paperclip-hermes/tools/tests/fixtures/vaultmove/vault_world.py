"""Offline worlds for the vault-move tests (test_vault_selector.py, test_ph_vault_move.py).

VaultWorld subclasses the restore fixture's RestoreWorld (itself fixtures/deploy/world.py's DeployWorld, neither
edited) and adds the vault_move block, committed configuration files (fence and verify manifests, the migration
receipt and map), a source listing with server times and ETags, a destination inventory, and the storage account on
every SAS, write and listing in the call log. Identifiers are placeholders built at import time; nothing leaves the
process.
"""

import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.error
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
sys.path.insert(0, str(HERE.parent / "deploy"))
sys.path.insert(0, str(HERE.parent / "restore"))

import azure_cli  # noqa: E402
from sfwf import config, context  # noqa: E402
import restore_world as rw  # noqa: E402
import world as w  # noqa: E402

TARGET, NOW = w.TARGET, w.NOW
SOURCE_ACCOUNT, SOURCE_STAGING = w.ACCOUNT, "examplestaging"
DESTINATION, DESTINATION_STAGING = "destinationbackups", "destinationstaging"
BARRIER_AT = "2026-11-29T12:00:00+00:00"
ARCHIVE = "backups/paperclip-hermes-20261129T100000Z-" + "2" * 32 + ".tar.age"
MIGRATED = "backups/migrated/" + "3" * 64 + ".age"
RECEIPT = "receipts/" + TARGET + "/backup-50-1-" + "2" * 32 + ".json"
# The migrated archive's bytes are the restore world's ciphertext; the receipt records their sha256 (6.8 step 2).
CIPHERTEXT_SHA256 = hashlib.sha256(rw.CIPHERTEXT).hexdigest()
KIT_CONTROL = "/contents/hosting/paperclip-hermes/kit/kit-control.py?ref="


def guid(n):
    return str(uuid.UUID(int=n))


VAULT_TENANT = guid(21)
DESTINATION_CLIENTS = {key: guid(n) for key, n in (("plan", 22), ("ops", 23), ("deploy", 24), ("restore", 25), ("mint", 26))}
SOURCE_CLIENTS = rw.CLIENT_IDS["vault"]


def block(state="fencing", **extra):
    destination = dict(subscription_id=guid(20), tenant_id=VAULT_TENANT, account=DESTINATION, container="backups",
                       state_account_name="destinationstate", staging_account=DESTINATION_STAGING, client_ids=dict(DESTINATION_CLIENTS))
    return dict(state=state, destination=destination, barrier_probe_limit_hours=24, **extra)


def fence_manifest(target=TARGET, **changes):
    value = dict(target=target, destination_account=DESTINATION, blob="receipts/" + target + "/vault-fence-7-1.json",
                 fenced_at="2026-11-29T10:00:00+00:00", run_id="7", attempt="1", workflow_sha="b" * 40, vm_id=w.vm_id())
    value.update(changes)
    return value


def verify_manifest(target=TARGET, **changes):
    value = dict(target=target, blob=MIGRATED, destination_account=DESTINATION, verified_at="2026-11-30T09:00:00+00:00",
                 run_id="9", attempt="1", workflow_sha="b" * 40)
    value.update(changes)
    return value


def backend(key, account="destinationstate", subscription=None):
    """A host backend has the subscription of its target, as bootstrap trust writes it, not the subscription of the vault."""
    return {"storage_account_name": account, "resource_group_name": "rg-destination",
            "subscription_id": w.SUBSCRIPTION if key.startswith("host") else subscription or guid(20),
            "tenant_id": VAULT_TENANT, "key": key + ".tfstate"}


# The published bootstrap.json (plan.init and deploy._init read backends there) before the switch: the source state.
SOURCE_BACKENDS = {key: backend(key, "examplestate", guid(30)) for key in ("trust", "host-" + TARGET, "tailnet")}


DESTINATION_VAULT_ID = "/subscriptions/" + guid(20) + "/resourceGroups/rg-destination-vault/providers/Microsoft.KeyVault/vaults/kv-destination"


def migration_destination():
    """migration.json's destination as bootstrap vault-move records it in the receipt (receipt.update(destination=dst))."""
    scope = "/subscriptions/" + guid(20) + "/resourceGroups/rg-destination-vault/providers/Microsoft.Storage/storageAccounts/"
    return {"prefix": "destination", "subscription": guid(20), "state_account": "destinationstate", "backup_account": DESTINATION,
            "state_scope": scope + "destinationstate/blobServices/default/containers/tfstate",
            "backups_scope": scope + DESTINATION + "/blobServices/default/containers/backups",
            "key_vault_id": DESTINATION_VAULT_ID, "key_vault_name": "kv-destination",
            "backends": {key: backend(key) for key in ("trust", "host", "tailnet")}}


def move_receipt():
    states = {key: {"status": "verified", "lineage": "fixture", "serial": 1, "backend": backend(key)} for key in ("trust", "host", "tailnet")}
    return {"states": states, "keys": {}, "destination": migration_destination(), "blobs": {json.dumps([ARCHIVE, "archive-version"]): {"name": MIGRATED, "version": rw.VERSION_ID,
                                                                                                "sha256": CIPHERTEXT_SHA256}},
            "barrier": {"stage": "complete", "barrier_at": BARRIER_AT, "writer_absent": [],
                        "evidence": [{"round": 2, "kind": "probe-after-revoke", "verdict": "denied", "runs": []}]},
            "backups": {"complete": True, "completed_at": "2026-11-29T14:00:00+00:00", "objects": 2, "post_barrier": []}}


def migration_map():
    return {"barrier_at": BARRIER_AT, "entries": {ARCHIVE: MIGRATED, RECEIPT: RECEIPT},
            "source_etags": {ARCHIVE: '"0x1"', RECEIPT: '"0x2"'}}


def listed(name, created, etag, modified=None):
    properties = {"creationTime": created, "etag": etag}
    if modified:
        properties["lastModified"] = modified
    return {"name": name, "properties": properties}


class VaultWorld(rw.RestoreWorld):
    """Mixin for unittest.TestCase subclasses: call setup_world() in setUp, then use_phase(<job>)."""

    workflow = "ph-vault-move.yml"
    job_id = "fence"

    def setup_world(self):
        self.files = {}
        self.statuses = {}
        super().setup_world()
        self.values.update(vault_subscription_id=guid(30), vault_tenant_id=VAULT_TENANT, vault_move=block(),
                           targets={TARGET: {"resource_group_name": "rg-example"}})
        self.source = [listed(ARCHIVE, "2026-11-29T10:00:00+00:00", '"0x1"'), listed(RECEIPT, "2026-11-29T10:00:00+00:00", '"0x2"')]
        self.destination_names = [MIGRATED, RECEIPT]
        self.target_tenant = None  # the deploy world's target tenant differs from the vault's unless a test sets one
        # The source Terraform states as the verified copy recorded them (move_receipt: lineage fixture, serial 1).
        self.tfstates = {b["storage_account_name"] + "/" + b["key"]: {"lineage": "fixture", "serial": 1, "resources": []}
                         for b in SOURCE_BACKENDS.values()}
        # The kit at each commit that the switch asks GitHub for: this one, unless a test names another text or None (404).
        self.kits = {w.OLD: (HERE.parents[3] / "kit" / "kit-control.py").read_text()}
        config.SELECTIONS.clear()
        self.addCleanup(config.SELECTIONS.clear)

    def github(self, path, *args, **kwargs):
        if KIT_CONTROL not in path:
            return super().github(path, *args, **kwargs)
        self.log.append(("github", path))
        if "kit-control" in self.failing:
            raise urllib.error.HTTPError(path, 500, "fixture", {}, None)
        text = self.kits.get(path.split(KIT_CONTROL, 1)[1])
        if text is None:
            raise urllib.error.HTTPError(path, 404, "fixture", {}, None)
        return {"content": base64.encodebytes(text.encode()).decode()}

    def use_phase(self, phase):
        self.job_id = phase
        self.environment = "restore" if phase == "verify" else "production"
        identities = {"fence": "deploy mint", "barrier-check": "mint", "switch": "mint deploy", "push": "", "verify": "deploy restore",
                      "rebuild": "deploy", "restore": "deploy restore"}[phase]
        os.environ.update(GITHUB_JOB=phase, SF_IDENTITIES=identities, SF_WORKFLOW=self.workflow)
        self.inputs = {"target": TARGET, "phase": "switch" if phase == "push" else phase}
        if phase == "verify":
            self.inputs["blob"] = MIGRATED
        if phase == "restore":
            self.inputs["blob"] = rw.BLOB
        config.SELECTIONS.clear()

    def commit(self, path, value):
        self.files[path] = copy.deepcopy(value)
        config.SELECTIONS.clear()

    def fenced(self, target=TARGET):
        self.commit("config/receipts/vault-fence-" + target + ".json", fence_manifest(target))

    def moved(self):
        self.commit("config/receipts/vault-move.json", move_receipt())
        self.commit("config/migration/map.json", migration_map())
        self.commit("bootstrap.json", {"operator_login": "example-operator", "backends": copy.deepcopy(SOURCE_BACKENDS)})

    def config_load(self, path):
        if path in self.files:
            return copy.deepcopy(self.files[path])
        return super().config_load(path)

    def config_target(self, name=None):
        value = super().config_target(name)
        if self.target_tenant:
            value["tenant"] = self.target_tenant
        if name not in (None, TARGET):
            if name not in self.statuses:
                raise config.ConfigError("missing target")
            value["status"] = self.statuses[name]
        return value

    def blob_write(self, target, account, container, name, data, *, identity=None):
        short = name.split("/", 2)[2]
        if short in self.records:
            raise context.WorkflowError("azure-failed", "blob exists")
        self.log.append(("write", short, identity, account, container))
        self.records[short] = copy.deepcopy(data)

    def blob_list(self, target, account, container, prefix="", *, identity=None):
        if container == "backups" and prefix in ("backups/", "receipts/"):
            self.log.append(("source-list", identity, account, prefix))
            if "source-list" in self.failing:
                raise context.WorkflowError("azure-failed", "list")
            return [copy.deepcopy(item) for item in self.source if item.get("name", "").startswith(prefix)]
        if container == "backups" and prefix == "":
            self.log.append(("inventory", identity, account))
            return [{"name": name} for name in self.destination_names]
        self.log.append(("list-account", identity, account, container))
        return super().blob_list(target, account, container, prefix, identity=identity)

    def az(self, *args, target=None, identity=None, side="target", timeout=None):
        azure_cli.check(args)
        a = list(args)
        if a[:3] == ["storage", "blob", "download"] and rw.option(a, "--container-name") == "tfstate":
            account, name = rw.option(a, "--account-name"), rw.option(a, "--name")
            self.log.append(("state-download", identity, side, account, name))
            if "state-download" in self.failing or account + "/" + name not in self.tfstates:
                raise context.WorkflowError("azure-failed", "state download")
            Path(rw.option(a, "--file")).write_text(json.dumps(self.tfstates[account + "/" + name]))
            return None
        if a[:3] in (["storage", "blob", "show"], ["storage", "blob", "download"]):
            self.log.append(("account", a[2], rw.option(a, "--account-name"), rw.option(a, "--container-name"), rw.option(a, "--name")))
        return super().az(*args, target=target, identity=identity, side=side, timeout=timeout)

    def accounts(self):
        """Every storage account a SAS, write, listing or blob call named."""
        positions = {"sas": 3, "write": 3, "source-list": 2, "inventory": 2, "account": 2, "list-account": 2, "state-download": 3}
        return [entry[positions[entry[0]]] for entry in self.log if entry[0] in positions]
