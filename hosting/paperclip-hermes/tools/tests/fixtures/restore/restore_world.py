"""Offline worlds for ph-restore and ph-teardown tests (brief 7.A and 7.B).

RestoreWorld and TeardownWorld subclass fixtures/deploy/world.py's DeployWorld
(never edited) and add: per-job identities and environments, client IDs, the
real azure.pin_recipient over a stubbed Activity Log (A.6-A.12), the restore
and teardown host commands, the backup and staging storage, a Key Vault secret,
a fake age binary under RUNNER_TEMP, the real runcmd.RunCommand over a managed
run-command fake (A.14), and Terraform state that holds the protected data
disk. Identifiers and keys are placeholders built at import time; nothing
leaves the process.
"""

import base64
import copy
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import uuid
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parent / "deploy"))

import azure_cli  # noqa: E402
from sfwf import alerts, azure, context, deploy, envelope, restore, runcmd, teardown, terraform  # noqa: E402
import world as w  # noqa: E402

TARGET, RUN, ATTEMPT, NOW = w.TARGET, w.RUN, w.ATTEMPT, w.NOW
RG = "rg-example"


def guid(n):
    return str(uuid.UUID(int=n))


CLIENT_IDS = {"target": {key: guid(n) for key, n in (("plan", 3), ("ops", 4), ("deploy", 5), ("restore", 6))},
              "vault": {key: guid(n) for key, n in (("plan", 3), ("ops", 4), ("deploy", 5), ("restore", 6), ("mint", 7))}}
DEPLOY_ID = CLIENT_IDS["target"]["deploy"]
CONTRACT_CUSTOM = base64.b64encode((HERE.parent / "host-cloud-init.yaml").read_bytes()).decode()
REAL_PIN = azure.pin_recipient
REAL_RUN_COMMAND = runcmd.RunCommand
REAL_GUARD = terraform._guard
REAL_JOIN_RECEIPT = deploy.join_receipt
STAGING = restore.STAGING_CONTAINER
STAGING_BLOB = "restore/" + TARGET + "-" + RUN + "-" + ATTEMPT
BACKUP_ID = "1" * 32
BLOB = "backups/paperclip-hermes-20261130T100000Z-" + BACKUP_ID + ".tar.age"
VERSION_ID = "2026-11-30T10:00:00.1234567Z"
# Rule 1: identities are concatenated, never a literal; the fake age derives a recipient from one.
IDENTITY = "AGE-SECRET" + "-KEY-1" + "Z" * 58
OTHER_IDENTITY = "AGE-SECRET" + "-KEY-1" + "X" * 58
BACKUP_RECIPIENT = "age1" + "z" * 58
BACKUP_FP = envelope.fingerprint(BACKUP_RECIPIENT)
EPHEMERAL = "age1" + "e" * 58
NODE = {"tailnet_node_id": "nodeExample", "dns_name": "example.example.ts.net"}
VERSION_URI = "https://examplevault.vault.azure.net/secrets/age-" + BACKUP_FP + "/" + "f" * 32
HEADER = b"age-encryption.org/v1\n"
PLAINTEXT = b"fixture backup archive\n"
CIPHERTEXT = HEADER + b"-> " + BACKUP_RECIPIENT.encode() + b"\n" + base64.b64encode(PLAINTEXT) + b"\n"
DELIVERED = "/run/paperclip-hermes/restore.tar.age"
JOIN_RECEIPT = "/run/paperclip-hermes/join-policy.json"
# Issue 83 P-S: the agent's verified checkout of a SHA (sf-host-agent fetch without --prepare-only).
VERSIONED = "/opt/software-factory/kit-{}/hosting/paperclip-hermes/kit"
VM_TYPE = w.host_state.VM_TYPE
NIC = 'module.host.module.vm[0].azapi_resource.virtualmachine_network_interfaces["host"]'
NSG = "module.host.module.nsg[0].azapi_resource.this"
VNET = "module.host.module.network[0].azapi_resource.vnet"
PIP = "module.host.module.public_ip[0].azapi_resource.this"
INVARIANTS = w.host_state.INVARIANTS
TIME = "module.host.time_static.created"
DISK_ID = "/subscriptions/" + w.SUBSCRIPTION + "/resourceGroups/" + RG + "/providers/Microsoft.Compute/disks/example-data"
OS_DISK_ID = "/subscriptions/" + w.SUBSCRIPTION + "/resourceGroups/" + RG + "/providers/Microsoft.Compute/disks/example-osdisk"
NETWORK_TYPES = {NIC: "Microsoft.Network/networkInterfaces@2024-05-01", NSG: "Microsoft.Network/networkSecurityGroups@2024-05-01",
                 VNET: "Microsoft.Network/virtualNetworks@2024-05-01", PIP: "Microsoft.Network/publicIPAddresses@2024-05-01"}

FAKE_AGE = '''import base64
import json
import os
import sys

args = sys.argv[1:]
with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "age-calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": args, "env": dict(os.environ)}) + "\\n")
header = b"age-encryption.org/v1\\n"
if args == ["--version"]:
    print("v1.2.1")
    raise SystemExit(0)
if len(args) == 2 and args[0] == "-r":
    data = sys.stdin.buffer.read()
    sys.stdout.buffer.write(header + b"-> " + args[1].encode() + b"\\n" + base64.b64encode(data) + b"\\n")
    raise SystemExit(0)
if len(args) == 3 and args[:2] == ["-d", "-i"]:
    with open(args[2]) as stream:
        identity = stream.read().strip()
    lines = sys.stdin.buffer.read().split(b"\\n")
    if len(lines) < 3 or lines[0] + b"\\n" != header or lines[1][3:].decode() != "age1" + identity[16:].lower():
        raise SystemExit(1)
    sys.stdout.buffer.write(base64.b64decode(lines[2]))
    raise SystemExit(0)
raise SystemExit(2)
'''


def backup_version(completed):
    return completed.strftime("%Y-%m-%dT%H:%M:%S") + ".1234567Z"


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


class RestoreWorld(w.DeployWorld):
    """Mixin for unittest.TestCase subclasses: call setup_world() in setUp."""

    workflow = "ph-restore.yml"
    job_id = "rebuild"

    def setup_world(self):
        self.environment = "production"
        super().setup_world()
        self.values.update(custody="operator")
        self.fresh_render = self.resume_render = CONTRACT_CUSTOM
        self.creating_event, self.extra_events = True, []
        self.late_events, self.stop_lag = [], 0
        # Issue 83 P-F: join_path stands in for deploy.join_receipt; real_join runs the real writer against the fakes.
        self.join_path, self.real_join = None, False
        self.staged, self.stage_after, self.stage_fp, self.polls, self.decoys = {}, None, BACKUP_FP, 0, {}
        self.ephemeral_exit, self.ephemeral_out, self.restore_exit = 0, EPHEMERAL + "\n", 0
        self.recover_exit, self.node_stdout = 0, json.dumps(NODE) + "\n"
        self.messaging, self.runs = None, {}
        self.blob_props = {"metadata": {"kit_commit": w.OLD, "recipient_fp": BACKUP_FP, "target": TARGET, "backup_id": BACKUP_ID},
                           "versionId": VERSION_ID, "properties": {"contentLength": len(CIPHERTEXT)}}
        self.ciphertext = CIPHERTEXT
        self.vault_value = IDENTITY
        self.abort_exit = 0
        self.check_exit, self.volumes_exist = 0, True  # sfctl restore-check
        self.age_keys = {BACKUP_FP: {"recipient": BACKUP_RECIPIENT, "version_uri": VERSION_URI, "enabled": True, "operation": "init"}}
        self.deliveries = []
        self.deliver_path = DELIVERED
        # Issue 83 P-S knobs (use_staged_fetch): edits to the agent's verify-fetch result and the fetch-staged line.
        self.verify_edit, self.staged_mode, self.staged_edit = None, None, None
        # PR15 (issue 99): an edit to the kit's last-restore record after restore.sh (kits without the key ignore it).
        self.evidence_edit = None
        old = copy.deepcopy(azure.LOGINS)
        self.addCleanup(lambda: (azure.LOGINS.clear(), azure.LOGINS.update(old)))
        azure.LOGINS[(TARGET, "deploy", "target")] = {"client_id": DEPLOY_ID, "directory": str(self.directory)}
        age = self.directory / "sf-bin" / "age"
        age.write_text("#!" + sys.executable + "\n" + FAKE_AGE)
        age.chmod(0o755)
        patches = [
            (context, "job", lambda: (self.workflow, self.job_id, self.environment)),
            (azure, "pin_recipient", self.real_pin), (azure, "activity_log", self.activity_log),
            (restore, "now", lambda: self.now), (restore, "sleep", self.sleep),
            (teardown, "now", lambda: self.now), (teardown, "sleep", self.sleep),
            (teardown.RENDER, "_utcnow", lambda: self.now),
            (deploy, "join_receipt", self.join_receipt), (deploy, "_init", self.init),
            (terraform, "_guard", self.guard),
        ]
        for owner, name, value in patches:
            self.patch(mock.patch.object(owner, name, value))
        self.use_phase(self.job_id)

    # ------------------------------------------------------------ phases and states

    def use_phase(self, phase):
        self.job_id = phase
        self.environment = "production" if phase == "rebuild" else "restore"
        identities = "deploy" if phase == "rebuild" else "deploy restore"
        os.environ.update(GITHUB_JOB=phase, SF_IDENTITIES=identities, SF_WORKFLOW=self.workflow)
        self.inputs = {"target": TARGET, "phase": phase}
        if phase == "restore":
            self.inputs["blob"] = BLOB

    def absent(self):
        """The VM is lost or parked: only the data disk remains."""
        self.vm_present, self.in_state, self.tags, self.power = False, False, {}, None
        self.kit = {"last-op": None, "last-backup": None, "service-op": None, "restore-activate": True}
        self.agent_current, self.data_disk = None, "formatted"

    def interrupted(self, tag):
        """A VM the interrupted rebuild created: same resource ID, new vmId, recent timeCreated."""
        self.vm = {"id": w.vm_id(), "vmId": w.NEW_GUID, "timeCreated": (NOW - timedelta(hours=1)).isoformat(), "name": "example",
                   "location": "uksouth"}
        self.vm_custom_data = CONTRACT_CUSTOM
        self.kit = {"last-op": None, "last-backup": None, "service-op": None, "restore-activate": True}
        self.agent_current, self.data_disk = None, "mounted-existing"
        self.tags = {"ABSENT": {}, "STALE": {"sf-delivery-recipient": w.OTHER_RECIPIENT + ";vm=" + w.GUID},
                     "CURRENT": {"sf-delivery-recipient": w.RECIPIENT + ";vm=" + w.NEW_GUID}}[tag]

    def rebuilt(self):
        """The state a finished rebuild leaves: pinned, kit prepared at the job SHA, uninitialized."""
        self.interrupted("CURRENT")
        self.agent_current = self.sha

    # ------------------------------------------------------------ fakes

    def init(self, directory, backend, target, side):
        self.log.append(("init", "rendered" if "sf-destroy-" in str(directory) else "stack", backend))
        self.hook("init")

    def join_receipt(self, job):
        return REAL_JOIN_RECEIPT(job) if self.real_join else self.join_path

    def guard(self, plan, override_replace=False):
        try:
            REAL_GUARD(plan, override_replace)
        except context.WorkflowError:
            self.log.append(("plan-guard", override_replace, "refused"))
            raise
        self.log.append(("plan-guard", override_replace, "passed"))

    def config_target(self, name=None):
        value = super().config_target(name)
        value["client_ids"] = copy.deepcopy(CLIENT_IDS)
        return value

    def config_load(self, path):
        if path == "config/age-keys.json":
            self.log.append(("config", path))
            return copy.deepcopy(self.age_keys)
        return super().config_load(path)

    def real_pin(self, target, result, *, now):
        self.log.append(("pin", result.apply_vm_id))
        value = REAL_PIN(target, result, now=now)
        self.log.append(("pin-outcome", value["outcome"]))
        return value

    def event(self, operation, *, resource=None, timestamp=None, caller=DEPLOY_ID):
        return {"operationName": {"value": "Microsoft.Compute/virtualMachines/" + operation}, "status": {"value": "Succeeded"},
                "category": {"value": "Administrative"}, "resourceId": resource or self.vm["id"],
                "eventTimestamp": (timestamp or datetime.fromisoformat(self.vm["timeCreated"]) + timedelta(minutes=4)).isoformat(),
                "claims": {"appid": caller}}

    def activity_log(self, subscription, rg, start, end):
        self.log.append(("activity",))
        events = [self.event("write")] if self.creating_event else []
        for entry in self.log:
            if entry[0] == "command" and re.fullmatch(r"sf-agent-(?:recipient|status)-[0-9a-f]{32}", entry[2]["name"]):
                events.append(self.event("runCommands/write", resource=self.vm["id"] + "/runCommands/" + entry[2]["name"], timestamp=self.now))
        if ("deallocate",) in self.log:
            # Azure publishes late: the stop, and whatever came before it, shows only after stop_lag more reads.
            if self.log[self.log.index(("deallocate",)):].count(("activity",)) > self.stop_lag:
                events += [self.event("deallocate/action", timestamp=self.now), *self.late_events]
        return [event for event in events + self.extra_events if datetime.fromisoformat(event["eventTimestamp"]) >= start]

    def agent_status(self):
        value = super().agent_status()
        value.update(checkouts=[] if self.agent_current is None else [self.agent_current], truncated=False, last=None)
        return value

    def host_command(self, argv, protected):
        if argv[:2] == ["sf-host-agent", "fetch"] and len(argv) == 3:
            # The agent verifies a checkout without activating it.
            self.hook("agent-verify")
            if not self.agent_present:
                return self.result(127)
            value = {"fetched": argv[2], "path": VERSIONED.format(argv[2])}
            if self.verify_edit:
                self.verify_edit(value)
            return self.result(0, json.dumps(value))
        if argv[1:2] == ["fetch-staged"]:
            self.hook("fetch-staged")
            if self.staged_mode == "exit":
                return self.result(1, "", "error: fixture fetch refused\n")
            line = {"path": restore.STAGED_DIR + "/" + option(argv, "--name") + ".tar.age", "sha256": option(argv, "--sha256"),
                    "size": len(self.staged[STAGING_BLOB]["data"])}
            if self.staged_edit:
                return self.result(0, self.staged_edit(line))
            return self.result(0, json.dumps(line) + "\n")
        if argv == ["sfctl", "recover"]:
            self.hook("recover")
            if not self.recover_exit:
                self.kit["service-op"] = dict(self.kit["service-op"], phase="complete")
                self.kit["last-op"], self.kit["last-restore"] = {"operation": "restore", "phase": "failed"}, None
            return self.result(self.recover_exit)
        if argv == ["sfctl", "restore-abort"]:
            self.hook("restore-abort")
            return self.result(self.abort_exit)
        if argv == ["sfctl", "restore-check"]:
            return self.result(self.check_exit, json.dumps({"restored": self.volumes_exist}) + "\n")
        if argv[:2] == ["sfctl", "restore-key-ephemeral"]:
            self.hook("ephemeral")
            return self.result(self.ephemeral_exit, self.ephemeral_out)
        if argv[0] == "restore.sh":
            self.hook("restore")
            if self.restore_exit:
                return self.result(self.restore_exit)
            self.kit["last-op"] = {"protocol": 1, "operation": "restore", "phase": "complete", "completed_at": self.now.isoformat()}
            # PR15 (issue 99): a kit whose status has the last-restore key records the evidence flags it was given.
            if "--backup-id" in argv and "last-restore" in self.kit:
                self.kit["last-restore"] = {"protocol": 1, "backup_id": option(argv, "--backup-id"), "blob": option(argv, "--blob"),
                                            "vm_id": option(argv, "--vm-id"), "activated": "--activate" in argv,
                                            "completed_at": self.now.isoformat()}
                if self.evidence_edit:
                    self.evidence_edit(self.kit["last-restore"])
            return self.result(0)
        if argv[:2] == ["sfctl", "messaging"]:
            self.messaging = argv[2]
            self.messaging_off, self.services_stopped = argv[2] == "off", False
            return self.result(0)
        return super().host_command(argv, protected)

    def sas(self, target, account, container, *, expires, now, permissions="acw", identity=None):
        self.hook("sas")
        self.log.append(("sas", permissions, identity, account, container, (expires - now).total_seconds()))
        return w.sas_text(expires)

    def read_sas(self, target, account, blob, *, expires, now, identity):
        self.hook("read-sas")
        self.log.append(("read-sas", identity, account, blob, (expires - now).total_seconds()))
        return w.SAS_SECRET

    def encrypt(self, plaintext, recipient, *, binary):
        if plaintext.startswith(b"https://"):
            self.hook("encrypt")
            self.log.append(("encrypt", "url", recipient))
            self.plaintexts.append(plaintext)
            return envelope.Ciphertext(b"age-encryption.org/v1\nfixture-url")
        return super().encrypt(plaintext, recipient, binary=binary)

    def deliver(self, target, ciphertext, staging_blob, digest):
        self.log.append(("deliver", staging_blob, digest))
        self.deliveries.append(ciphertext)
        return self.deliver_path

    def blob_list(self, target, account, container, prefix="", *, identity=None):
        if container != STAGING:
            return super().blob_list(target, account, container, prefix, identity=identity)
        self.polls += 1
        self.log.append(("staging-list", identity, account, prefix))
        self.hook("staging-poll")
        if self.stage_after is not None and self.polls >= self.stage_after and STAGING_BLOB not in self.staged:
            self.staged[STAGING_BLOB] = {"data": b"staged", "metadata": {"source_recipient_fp": self.stage_fp, "sha256": "c" * 64}}
        names = sorted(set(self.staged) | set(self.decoys))
        return [{"name": name} for name in names if name.startswith(prefix)]

    def staged_metadata(self, name):
        entry = self.staged.get(name) or self.decoys.get(name)
        if entry is None:
            raise context.WorkflowError("azure-failed", "blob show")
        return {"metadata": dict(entry["metadata"])}

    def az(self, *args, target=None, identity=None, side="target", timeout=None):
        azure_cli.check(args)
        a = list(args)
        if a[:3] == ["storage", "blob", "show"]:
            container, name = option(a, "--container-name"), option(a, "--name")
            self.log.append(("blob-show", container, name, identity, option(a, "--version-id")))
            if container == STAGING:
                return self.staged_metadata(name)
            if "blob-show" in self.failing:
                raise context.WorkflowError("azure-failed", "blob show")
            return copy.deepcopy(self.blob_props)
        if a[:3] == ["storage", "blob", "download"]:
            container, name = option(a, "--container-name"), option(a, "--name")
            self.log.append(("blob-download", container, name, identity, option(a, "--version-id")))
            data = self.staged[name]["data"] if container == STAGING else self.ciphertext
            Path(option(a, "--file")).write_bytes(data)
            return None
        if a[:3] == ["storage", "blob", "upload"]:
            container, name = option(a, "--container-name"), option(a, "--name")
            start = a.index("--metadata") + 1
            metadata = []
            while start < len(a) and not a[start].startswith("--"):
                metadata.append(a[start])
                start += 1
            self.log.append(("blob-upload", container, name, identity, option(a, "--overwrite")))
            self.staged[name] = {"data": Path(option(a, "--file")).read_bytes(),
                                 "metadata": dict(item.split("=", 1) for item in metadata)}
            return None
        if a[:3] == ["keyvault", "secret", "show"]:
            self.log.append(("keyvault", identity, side))
            return {"value": self.vault_value}
        if a[:2] == ["vm", "run-command"]:
            return self.run_command(a[2], a, identity)
        return super().az(*args, target=target, identity=identity, side=side, timeout=timeout)

    def run_command(self, verb, args, identity):
        """Managed run command for the real runcmd.RunCommand: the script's last line is the command."""
        name = option(args, "--name")
        self.log.append(("run-command", verb, name))
        if verb == "create":
            # Without --location the CLI reads the resource group, and the host operator roles have no right to that.
            if "--location" not in args:
                raise RuntimeError("AuthorizationFailed")
            line = option(args, "--script").strip().splitlines()[-1]
            argv = shlex.split(line[len("exec "):] if line.startswith("exec ") else line.split(" | ")[-1])
            contract = runcmd.contract()["path"]
            argv[0] = "sf-host-agent" if argv[0] == contract else argv[0][len(runcmd.KIT) + 1:] if argv[0].startswith(runcmd.KIT + "/") else argv[0]
            protected = None
            if "--protected-parameters" in args:
                parameter, _, value = option(args, "--protected-parameters").partition("=")
                assert parameter == "ciphertext", parameter
                protected = envelope.Ciphertext(base64.b64decode(value))
            self.log.append(("command", tuple(argv), {"protected": protected is not None, "canary": False, "name": name}))
            self.runs[name] = self.host_command(argv, protected)
            return {}
        if verb == "show":
            result = self.runs[name]
            return {"instanceView": {"executionState": "Succeeded", "exitCode": result.exit_code, "output": result.stdout, "error": result.stderr}}
        if verb == "delete":
            self.runs.pop(name, None)
            return None
        raise AssertionError("unexpected run-command verb " + verb)

    def use_real_run_command(self):
        self.patch(mock.patch.object(runcmd, "RunCommand", REAL_RUN_COMMAND))

    def use_delivery(self):
        self.patch(mock.patch.object(restore, "staged_delivery", lambda target: self.deliver))

    def use_staged_fetch(self):
        """Issue 83 P-S with restore.STAGED_FETCH patched True: the real restore.fetch_staged over these fakes."""
        self.patch(mock.patch.object(restore, "STAGED_FETCH", True))
        self.patch(mock.patch.object(azure, "blob_read_sas", self.read_sas))

    def age_calls(self):
        path = self.directory / "age-calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class TeardownWorld(RestoreWorld):
    workflow = "ph-teardown.yml"
    job_id = "host"

    def setup_world(self):
        super().setup_world()
        self.data_disk_present, self.host_state_present = True, True
        self.disk_unique, self.disk_owned_at = w.DISK_UNIQUE, "2026-11-01T00:00:00+00:00"
        self.plans, self.park_edit, self.prep_changes, self.receipt_edit = {}, None, None, None
        self.blob_size, self.blob_fp, self.blob_version, self.status_mode = None, None, None, None
        self.marker_fails = False
        # Review-round knobs: edits to the protect plans (one per plan, in order) and the destroy plan, addresses left
        # in state after an apply, and an edit to the kit's last-backup record and its mint receipt after backup.sh.
        self.protect_edits, self.destroy_edit, self.extra_addresses, self.record_edit = [], None, [], None
        self.leftovers = []  # what an interrupted park apply left in state (issue 196)

    def use_phase(self, phase):
        self.job_id, self.environment = "host", "production"
        os.environ.update(GITHUB_JOB="host", SF_IDENTITIES="deploy mint", SF_WORKFLOW="ph-teardown.yml")
        self.inputs = {"target": TARGET, "mode": "park", "confirm": RG}

    def destroy_inputs(self, receipt=""):
        self.inputs = {"target": TARGET, "mode": "destroy", "confirm": RG, "confirm_destroy": "DESTROY " + TARGET, "backup_receipt": receipt}

    def backup(self, completed, *, vm=None):
        value = super().backup(completed, vm=vm)
        value.update(reason="nightly", blob="backups/paperclip-hermes-" + completed.strftime("%Y%m%dT%H%M%SZ") + "-" + value["backup_id"] + ".tar.age",
                     version=backup_version(completed), recipient_fp=BACKUP_FP,
                     sha256=hashlib.sha256(CIPHERTEXT).hexdigest(), size=len(CIPHERTEXT), kit_commit=w.OLD)
        return value

    def host_command(self, argv, protected):
        if argv[:2] == ["sfctl", "status"] and self.status_mode:
            return self.result(1) if self.status_mode == "fail" else self.result(0, "not json" + chr(10))
        result = super().host_command(argv, protected)
        if argv[0] == "backup.sh" and result.exit_code == 0:
            record = self.kit["last-backup"]
            record["reason"] = argv[argv.index("--reason") + 1]
            stored = self.records[record["backup_id"] + ".json"]
            stored["reason"] = record["reason"]
            if self.record_edit:
                self.record_edit(record, stored)
            if self.receipt_edit:
                self.receipt_edit(stored)
        return result

    def alert(self, kind, target, key, title, text, *, reason=None):
        if kind == "disk-unprotected" and self.marker_fails:
            self.log.append(("alert-failed", kind, key))
            raise RuntimeError("fixture")
        return super().alert(kind, target, key, title, text, reason=reason)

    def az(self, *args, target=None, identity=None, side="target", timeout=None):
        azure_cli.check(args)
        a = list(args)
        if a[:2] == ["disk", "list"]:
            self.log.append(("disk-list",))
            if option(a, "--subscription") != w.SUBSCRIPTION:
                return []
            return [{"id": disk, "uniqueId": self.disk_unique if disk == DISK_ID else "os", "LastOwnershipUpdateTime": self.disk_owned_at} for disk in ([DISK_ID] if self.data_disk_present else []) + ([OS_DISK_ID] if self.vm_present else [])]
        if a[:3] == ["storage", "blob", "list"] and option(a, "--include") == "mv":
            # A prefix also finds longer names. Only a listing gives the metadata of a version: show has no --version-id.
            name, stamp = option(a, "--prefix"), re.search(r"-([0-9]{8}T[0-9]{6}Z)-", option(a, "--prefix"))
            version = self.blob_version or backup_version(datetime.strptime(stamp[1], "%Y%m%dT%H%M%SZ"))
            self.log.append(("blob-versions", "backups", name, identity, version))
            value = {"properties": {"contentLength": self.blob_size or len(self.ciphertext)}, "metadata": {"recipient_fp": self.blob_fp or BACKUP_FP}}
            return [dict(value, name=name + ".other", versionId=version), dict(value, name=name, versionId="2026-01-01T00:00:00.0000000Z", metadata=None),
                    dict(value, name=name, versionId=version)]
        return super().az(*args, target=target, identity=identity, side=side, timeout=timeout)

    # ------------------------------------------------------------ Terraform with the data disk

    def addresses(self):
        values = []
        if self.vm_present and self.in_state:
            values += [w.VM_ADDRESS, NIC, NSG, VNET, PIP]
        if self.data_disk_present:
            values.append(teardown.DATA_DISK)
        if self.host_state_present:
            values += [INVARIANTS, TIME]
        return values + self.leftovers + self.extra_addresses

    def state(self):
        resources = []
        if self.vm_present and self.in_state:
            resources.append(w.host_state.vm(self.vm_custom_data, id=self.vm["id"], tags=dict(self.tags)))
        if self.host_state_present and self.state_custom_data:
            resources.append(w.host_state.invariants(self.vm_custom_data))
        if self.data_disk_present:
            resources.append({"address": teardown.DATA_DISK, "type": "azurerm_managed_disk", "values": {"id": DISK_ID}})
        return w.host_state.state(*resources)

    def change(self, address, actions, typ=None, before=None):
        typ = typ or ("azapi_resource" if address in NETWORK_TYPES or address == w.VM_ADDRESS else
                      "azurerm_managed_disk" if address == teardown.DATA_DISK else "terraform_data" if address == INVARIANTS else "time_static")
        if before is None:
            before = {"type": VM_TYPE, "name": "example", "body": {"properties": {"storageProfile": {"dataDisks": [{"lun": 0, "deleteOption": "Detach"}]}}},
                      "replace_triggers_external_values": ["1" * 64, "example"], "tags": {}} if address == w.VM_ADDRESS else \
                {"type": NETWORK_TYPES[address], "id": "/subscriptions/" + w.SUBSCRIPTION + "/resourceGroups/" + RG + "/providers/"
                 + NETWORK_TYPES[address].split("@")[0] + "/example"} if address in NETWORK_TYPES else {"id": DISK_ID} if address == teardown.DATA_DISK else {}
        after = None if actions == ["delete"] else before
        return {"address": address, "type": typ, "change": {"actions": actions, "before": before, "after": after, "after_unknown": {}}}

    def teardown_plan(self, kind):
        if kind in ("park", "finish"):
            changes = [self.change(a, ["delete"]) for a in (self.leftovers if kind == "finish" else (w.VM_ADDRESS, NIC, NSG, VNET, PIP))]
            changes += [self.change(teardown.DATA_DISK, ["no-op"]), self.change(INVARIANTS, ["no-op"]), self.change(TIME, ["no-op"])]
        elif kind == "destroy":
            changes = [self.change(a, ["delete"]) for a in self.addresses()]
        else:
            changes = [self.change(a, ["no-op"]) for a in self.addresses()]
        data = {"format_version": "1.2", "complete": True, "resource_changes": changes}
        if kind in ("park", "finish") and self.park_edit:
            self.park_edit(data)
        if kind == "prep" and self.prep_changes is not None:
            data["resource_changes"] += copy.deepcopy(self.prep_changes)
        if kind == "protect" and self.protect_edits:
            edit = self.protect_edits.pop(0)
            if edit:
                edit(data)
        if kind == "destroy" and self.destroy_edit:
            self.destroy_edit(data)
        return data

    def tf(self, working_dir, *args, target, identity, side="target"):
        if Path(working_dir).name != "host":
            return super().tf(working_dir, *args, target=target, identity=identity, side=side)
        where = "rendered" if "sf-destroy-" in str(working_dir) else "stack"
        verb = args[0]
        if verb == "init":
            return ""
        if verb == "state":
            self.log.append(("state-list", where))
            return "\n".join(self.addresses())
        if verb == "show":
            return Path(args[2]).read_text() if len(args) > 2 else json.dumps(self.state())
        if verb == "plan":
            if "-refresh=false" in args:
                return super().tf(working_dir, *args, target=target, identity=identity, side=side)
            out = next(a.split("=", 1)[1] for a in args if a.startswith("-out="))
            variables = json.loads(Path(next(a.split("=", 1)[1] for a in args if a.startswith("-var-file="))).read_text())
            self.planned_sizes.append(variables.get("vm_size"))
            kind = ("destroy" if "-destroy" in args else "prep" if where == "rendered" else
                    "park" if variables.get("parked") and self.vm_present else
                    "finish" if variables.get("parked") and self.leftovers else "protect")
            self.log.append(("tf-plan", where, kind, variables.get("allow_disk_destroy"), variables.get("parked"),
                             w.DeployWorld.label(self, variables.get("bootstrap_custom_data"))))
            self.hook("plan-" + kind)
            if kind + "-plan" in self.failing:
                raise context.WorkflowError("terraform-failed", "saved plan operation")
            Path(out).write_text(json.dumps(self.teardown_plan(kind)))
            self.plans[out] = kind
            return ""
        if verb == "apply":
            kind = self.plans.get(args[-1], "other")
            self.log.append(("apply", "host", identity, side, where, kind))
            self.hook("apply-" + kind)
            if kind + "-apply" in self.failing:
                raise context.WorkflowError("terraform-failed", "saved plan operation")
            if kind == "park":
                self.vm_present, self.in_state, self.power = False, False, None
            elif kind == "finish":
                self.leftovers = []
            elif kind == "destroy":
                self.vm_present, self.in_state, self.power = False, False, None
                self.data_disk_present = self.host_state_present = False
            return ""
        raise AssertionError("unexpected terraform " + verb)

    def marker(self):
        return self.alerts.get(("disk-unprotected", TARGET, RUN + "-" + ATTEMPT))

    def resolved(self, kind):
        return [entry for entry in self.log if entry[0] == "resolve" and entry[1] == kind]


__all__ = ["RestoreWorld", "TeardownWorld", "alerts", "terraform"]
