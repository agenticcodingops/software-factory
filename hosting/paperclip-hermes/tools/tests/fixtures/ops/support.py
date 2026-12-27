"""Private local host/Azure fixtures; identifiers are generated at runtime."""

import base64
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from unittest import mock
import uuid

import cost_fixture
from sfwf import alerts, azure, callers, config, context, cost, envelope, ops, runcmd, selfref, status

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
RECIPIENT = "age1" + "q" * 58
RESOURCE = "/subscriptions/" + str(uuid.UUID(int=1)) + "/resourceGroups/rg-example/providers/Microsoft.Compute/virtualMachines/example"


def stanza(file, target="primary", sha="a" * 40, permissions=None):
    permissions = permissions or {"contents":"read", "id-token":"write", "issues":"write", "statuses":"read"}
    if file != "ph-backup-verify.yml" and "actions" not in permissions:
        permissions = dict(permissions, actions="read", **{"pull-requests":"read"})
    return (f"  target-{target}:\n    if: inputs.target == '' || inputs.target == '{target}'\n    permissions:\n"
            + "".join(f"      {key}: {permissions[key]}\n" for key in sorted(permissions))
            + f"    uses: {callers.SOURCE}/.github/workflows/{file}@{sha} # v1.0.0\n    with:\n      target: {target}\n"
            + "".join(f"      {key}: {value}\n" for key, value in callers.WITH[file]))


def fixture_sas(*args, expires, **kwargs):
    """As azure._sign_delegation_sas: the SAS ends 5 minutes before the time asked for."""
    return "sig=fixture-sas&se=" + (expires - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Fixture:
    def setup_fixture(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.now = NOW
        self.patch(mock.patch.object(ops, "_utcnow", side_effect=lambda: self.now))
        self.log, self.writes, self.records, self.plain = [], [], [], []
        self.vm = dict(id=RESOURCE, vmId=str(uuid.UUID(int=2)), timeCreated=(NOW - timedelta(days=2)).isoformat(),
                       tags={"sf-approved-sha": "a" * 40, "sf-delivery-recipient": RECIPIENT + ";vm=" + str(uuid.UUID(int=2)),
                             "expires": (self.now + timedelta(days=20)).isoformat()})
        self.values = dict(prefix="example", age_recipient=RECIPIENT, timezone="UTC", daily_run_hours=12,
                           billing_period_start_day=1, monthly_credit=1000, pilot_monthly_cap=100, headroom=100,
                           pre_stop_backup_window_minutes=15, backup_runtime_threshold_hours=24)
        self.kit = {"last-op": None, "last-backup": self.backup(), "github-token": None, "service-op": None}
        self.health = json.loads(Path(__file__).with_name("health.json").read_text())
        self.power_state = "running"
        self.started = NOW - timedelta(hours=2)
        self.sha = "a" * 40
        self.fail_command = None
        self.backup_age = timedelta(0)
        self.sequence = 10
        self.host_values = {}
        self.event = Path(self.directory.name) / "event.json"
        self.event.write_text(json.dumps({"inputs": {"action": "start"}, "repository": {"default_branch": "main"}}))
        self.patch(mock.patch.dict(os.environ, SF_JOB_KIND="host", SF_TARGET="primary", SF_IDENTITIES="ops",
            SF_WORKFLOW="ph-ops.yml", GITHUB_JOB="host", GITHUB_RUN_ID="100", GITHUB_RUN_ATTEMPT="1",
            RUNNER_TEMP=self.directory.name, GITHUB_OUTPUT=str(Path(self.directory.name) / "output"), GITHUB_REPOSITORY="example-org/example-instance",
            GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH=str(self.event)))
        self.patch(mock.patch.object(config, "instance", side_effect=lambda: copy.deepcopy(self.values)))
        self.patch(mock.patch.object(config, "load", side_effect=self.config_load))
        self.patch(mock.patch.object(config, "target", return_value={"status": "active"}))
        self.patch(mock.patch.object(config, "host", return_value={"resource_group_name": "rg-example"}))
        self.patch(mock.patch.object(config, "is_drill", return_value=False))
        self.patch(mock.patch.object(ops, "gate_window_open", return_value=False))
        self.patch(mock.patch.object(ops, "job_deadline", side_effect=lambda t:self.now+timedelta(minutes=270)))
        self.patch(mock.patch.object(selfref, "verify", side_effect=lambda: {"workflow_sha": self.sha, "workflow_repository": callers.SOURCE}))
        self.patch(mock.patch.object(azure, "vm_show", side_effect=lambda t: self.record("vm_show", copy.deepcopy(self.vm))))
        self.patch(mock.patch.object(azure, "power_state", side_effect=lambda t: self.record("power_state", self.power_state)))
        self.patch(mock.patch.object(azure, "start_time", side_effect=lambda t: self.record("start_time", self.started)))
        self.patch(mock.patch.object(azure, "vm_tags", side_effect=lambda t: self.record("vm_tags", copy.deepcopy(self.vm["tags"]))))
        self.patch(mock.patch.object(azure, "deallocate", side_effect=self.deallocate))
        self.patch(mock.patch.object(azure, "start", side_effect=self.start))
        self.patch(mock.patch.object(runcmd, "kit_status", side_effect=lambda t: self.record("kit_status", copy.deepcopy(self.kit))))
        self.patch(mock.patch.object(runcmd, "health", side_effect=lambda t, unhealthy=False: self.record("health", copy.deepcopy(self.health))))
        self.patch(mock.patch.object(runcmd, "agent", side_effect=lambda t,c: self.record(c, RECIPIENT)))
        self.patch(mock.patch.object(ops, "read_receipts", side_effect=lambda t,**kw: self.record("read_receipts", copy.deepcopy(self.records))))
        self.patch(mock.patch.object(azure, "user_delegation_sas", side_effect=fixture_sas))
        self.patch(mock.patch.object(azure, "blob_write", side_effect=self.write))
        self.forecast = 1
        self.patch(mock.patch.object(cost, "forecast", side_effect=lambda t, body: cost_fixture.forecast(body, self.forecast)))
        self.patch(mock.patch.object(runcmd, "RunCommand", side_effect=self.command))
        self.patch(mock.patch.object(envelope, "encrypt", side_effect=self.encrypt))
        self.patch(mock.patch.object(ops.Notifications, "open", side_effect=lambda *args,**kw: alerts.open_or_update(*args,**kw)))
        self.patch(mock.patch.object(ops.Notifications, "resolve", side_effect=lambda *args,**kw: alerts.resolve(*args,**kw)))
        self.patch(mock.patch.object(ops.Notifications, "expire", side_effect=lambda *args: self.log.append(("expire", args))))
        self.patch(mock.patch.object(ops.Notifications, "overtake", side_effect=lambda *args: self.log.append(("overtake", args))))
        self.patch(mock.patch.object(alerts, "open_or_update", side_effect=lambda *args,**kw: self.log.append(("alert",args,kw))))
        self.patch(mock.patch.object(alerts, "resolve", side_effect=lambda *args,**kw: self.log.append(("resolve",args))))
        self.patch(mock.patch.object(status, "update", side_effect=lambda *args: self.log.append(("status",args))))
        self.patch(mock.patch.object(context, "trusted_config_sha", return_value="c" * 40))
        self.patch(mock.patch.object(context, "github", side_effect=self.contents))
        self.patch(mock.patch.object(azure, "set_protocol_tags", side_effect=AssertionError("tag write")))
        self.patch(mock.patch.object(azure, "set_expires", side_effect=AssertionError("tag write")))
        self.patch(mock.patch.object(azure, "set_maintenance", side_effect=AssertionError("tag write")))
        # ph-ops never removes recovery tags (issue 83 P-L): only ph-deploy calls the remover.
        self.patch(mock.patch.object(azure, "clear_recovery_tags", side_effect=AssertionError("tag removal")))

    def contents(self, path, *args, **kwargs):
        if "/config/targets/" in path:  # config.status_on_main
            return {"status": "active"}
        file = path.split("/workflows/")[1].split("?")[0]
        permissions = {"contents":"read", "id-token":"write", "issues":"write", "statuses":"read"}
        if file == "ph-cost-guard.yml":
            permissions["actions"] = "write"
        return {"content":base64.b64encode((callers.header(file)+stanza(file,permissions=permissions)).encode()).decode()}

    def patch(self, patch):
        result = patch.start()
        self.addCleanup(patch.stop)
        return result

    def config_load(self, path):
        if path.startswith("config/host-"):
            if isinstance(self.host_values, Exception):
                raise self.host_values
            return copy.deepcopy(self.host_values)
        raise config.ConfigError("missing fixture")

    def record(self, name, value):
        self.log.append((name,))
        return value

    def backup(self, **kw):
        value = dict(target="primary", vm_id=RESOURCE, success=True, data_backup=True,
                     completed_at=NOW.isoformat(), backup_id=uuid.UUID(int=3).hex,
                     blob="backups/paperclip-hermes-20261130T120000Z-abcd.tar.age", sha256="a"*64, size=100)
        value.update(kw)
        return value

    def command(self, target, name, mode="normal", *, identity=None):
        self.log.append(("construct", name, mode, identity))
        def run(argv, **kwargs):
            runcmd.validate(argv, mode, canary=kwargs.get("canary", False))
            self.log.append(("command", list(argv), kwargs))
            if self.fail_command == argv[0] or self.fail_command == argv[-1]:
                return runcmd.CommandResult(1, "", "ops-alert: fixture")
            if argv[0] == "backup.sh":
                self.sequence += 1
                self.kit["last-backup"] = self.backup(completed_at=(self.now-self.backup_age).isoformat(),
                    backup_id=uuid.UUID(int=self.sequence).hex)
                if "pre-stop" in argv:
                    self.kit["last-backup"].update(pre_stop="true", stop_operation_id=argv[4])
                # The real kit publishes its vault receipt before returning.
                receipt = copy.deepcopy(self.kit["last-backup"])
                self.records.append((receipt["backup_id"]+".json", receipt))
            return runcmd.CommandResult(0, "")
        return mock.Mock(run=run)

    def write(self, target, account, container, name, data, **kw):
        if any(item[0] == name for item in self.writes):
            raise AssertionError("overwrite")
        self.log.append(("write", name, account, kw))
        self.writes.append((name, copy.deepcopy(data)))
        self.records.append((name.rsplit("/",1)[1], copy.deepcopy(data)))

    def encrypt(self, plain, recipient, *, binary):
        self.plain.append(plain)
        return envelope.Ciphertext(b"age-encryption.org/v1\nfixture")

    def start(self, target):
        self.log.append(("start",))
        self.power_state = "running"

    def deallocate(self, target):
        self.log.append(("deallocate",))
        self.power_state = "deallocated"

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)

    def run_ops(self, **kwargs):
        try:
            return ops.ops("primary", sleep=self.sleep, **kwargs)
        except context.WorkflowError as exc:
            self.assertEqual(exc.outcome, "ops-failed")
            return None

    def alert_kinds(self):
        return [entry[1][0] for entry in self.log if entry[0] == "alert"]

    def status_text(self):
        return "\n".join(entry[1][2] for entry in self.log if entry[0] == "status")

    def commands(self):
        return [entry for entry in self.log if entry[0] == "command"]
