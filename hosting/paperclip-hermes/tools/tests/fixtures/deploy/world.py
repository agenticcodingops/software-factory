"""Offline world for ph-deploy, ph-rotate-age and ph-selftest tests (brief 7).

Azure, GitHub, the Terraform CLI, run command, nmap and the clock are fakes that
record one call log (self.log). The real sfwf code runs above them: deploy, the
azure tag writers (set_protocol_tags, set_maintenance, clear_recovery_tags above a
faked _delete_tags), terraform.host_plan,
host_apply, tailnet_plan and _guard (with the merged plan-guard.py), runcmd's
allowlist and agent parsing, and envelope's recipient checks. Identifiers are
placeholders made at import time; nothing leaves the process.
"""

import base64
import contextlib
import copy
import io
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock
import urllib.parse
import uuid

from sfwf import alerts, azure, callers, config, context, cost, deploy, envelope, ops, plan, runcmd, selfref, status, terraform

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import azure_cli  # noqa: E402
import cost_fixture  # noqa: E402
import host_state_fixture as host_state  # noqa: E402

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
TARGET = "demo"
OLD, NEW, OTHER = "a" * 40, "b" * 40, "c" * 40
SOURCE = callers.SOURCE
REPO = "example-org/example-instance"
SUBSCRIPTION = str(uuid.UUID(int=1))
GUID, NEW_GUID = str(uuid.UUID(int=2)), str(uuid.UUID(int=4))
RECIPIENT = "age1" + "q" * 58
OTHER_RECIPIENT = "age1" + "p" * 58
ACCOUNT = "examplebackups"
IP = "203.0.113.10"
VM_ADDRESS = host_state.VM
FIXTURES = Path(__file__).resolve().parents[1]
RUN, ATTEMPT = "200", "1"
SAS_SECRET = "sv=2023-11-03&sig=fixture-secret-signature"
SAS_EARLY = timedelta(minutes=5)  # azure._sign_delegation_sas ends a 7-day SAS this much earlier
TAGS = {"v0.1.0": OLD, "v0.2.0": NEW, "v0.0.9": OTHER}
DISPATCH, MAIN = "e" * 40, "9" * 40  # the trusted event commit and main's live head
CHECK_RECIPIENT = envelope.check_recipient


def vm_id(name="example"):
    return "/subscriptions/" + SUBSCRIPTION + "/resourceGroups/rg-example/providers/Microsoft.Compute/virtualMachines/" + name


def sas_text(expires):
    return SAS_SECRET + "&se=" + (expires - SAS_EARLY).strftime("%Y-%m-%dT%H:%M:%SZ")


def custom_data(label):
    """Base64 cloud-init text whose gz+b64 agent entry azure.agent_digest accepts."""
    content = base64.b64encode(gzip.compress(("#!/bin/sh\n# agent " + label + "\n").encode(), mtime=0)).decode()
    text = ("#cloud-config\nwrite_files:\n  - path: /usr/local/sbin/sf-host-agent\n    encoding: gz+b64\n"
            "    content: " + content + "\n    permissions: '0700'\n")
    return base64.b64encode(text.encode()).decode()


CUSTOM_OLD, CUSTOM_RESUME, CUSTOM_FRESH = custom_data("installed"), custom_data("resume"), custom_data("fresh")


def journal(phase, candidate=NEW, previous=OLD, operation="upgrade"):
    return {"protocol": 1, "operation": operation, "phase": phase, "candidate_sha": candidate, "previous_sha": previous,
            "run_id": "100-1", "rollback_point": "/data/rollback/100-1", "previous_running": ["postgres"],
            "operation_id": "d" * 64, "updated_at": NOW.isoformat()}


def caller_text(caller, sha):
    permissions = {"contents": "read", "id-token": "write", "issues": "write", "statuses": "read"}
    if caller != "ph-backup-verify.yml":
        permissions.update({"actions": "read", "pull-requests": "read"})
    return (callers.header(caller) + f"  target-{TARGET}:\n    if: inputs.target == '' || inputs.target == '{TARGET}'\n    permissions:\n"
            + "".join(f"      {key}: {permissions[key]}\n" for key in sorted(permissions))
            + f"    uses: {SOURCE}/.github/workflows/{caller}@{sha} # v0.1.0\n    with:\n      target: {TARGET}\n"
            + "".join(f"      {key}: {value}\n" for key, value in callers.WITH[caller]))


def nmap_xml(ip, expected, open_ports=(), *, hosts=1, count=None):
    ports = "".join(f'<port protocol="tcp" portid="{p}"><state state="open"/></port>' for p in open_ports)
    extra = (expected if count is None else count) - len(open_ports)
    host = (f'<host><status state="up"/><address addr="{ip}" addrtype="ipv4"/><ports>'
            f'<extraports state="closed" count="{extra}"/>{ports}</ports></host>')
    return (f'<?xml version="1.0"?><nmaprun><scaninfo type="connect" protocol="tcp" numservices="{expected}"/>'
            + host * hosts + "</nmaprun>")


DISK_UNIQUE = "disk-unique-1"
DISK_ID = "/subscriptions/" + SUBSCRIPTION + "/resourceGroups/rg-example/providers/Microsoft.Compute/disks/example-data"


class _Clock(datetime):
    world = None

    @classmethod
    def now(cls, tz=None):
        return cls.world.now if tz is None else cls.world.now.astimezone(tz)


class _Subprocess:
    """terraform's subprocess: the prerequisites script is faked; plan-guard runs for real."""

    def __init__(self, world):
        self.world = world

    def run(self, argv, *args, **kwargs):
        if argv[:1] == ["bash"] and str(argv[1]).endswith("check-azure-prerequisites.sh"):
            self.world.log.append(("prerequisites",))
            return subprocess.CompletedProcess(argv, self.world.prereq_rc, b"", b"")
        return subprocess.run(argv, *args, **kwargs)


class DeployWorld:
    """Mixin for unittest.TestCase subclasses: call setup_world() in setUp."""

    workflow = "ph-deploy.yml"
    job_id = "deploy"

    def setup_world(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.now = NOW
        self.log, self.alerts, self.plaintexts, self.stdout = [], {}, [], ""
        self.pending_tags, self.tag_filter, self.state_custom_data = {}, None, True
        self.sha = NEW
        self.inputs = {"target": TARGET}
        self.event_name = "workflow_dispatch"
        self.values = dict(prefix="example", age_recipient=RECIPIENT, age_fingerprint=envelope.fingerprint(RECIPIENT), timezone="UTC",
                           shutdown_time="2300", billing_period_start_day=1, monthly_credit=1000, headroom=100,
                           default_target=TARGET, mode="hardening", hardening_applied=True,
                           tailnet_operator_login="operator@example.com",
                           fixture_repository="example-org/fixture", hermes_model="example-model")
        self.host_values = {"vm_size": "Standard_B2as_v2", "shutdown_time": "2300", "timezone": "UTC"}
        self.target_status = "active"  # at the commit of the run
        self.main_status = "active"  # at main's live head; None: GitHub does not answer
        self.spent, self.forecast, self.cost_error = 100.0, 200.0, None
        self.failing = set()
        self.lint_operators = []
        self.hooks = {}
        self.prereq_rc = 0
        self.plan_override = None
        # Issue 83 P-F: the committed policy (plan.read_file), the live ACL a tailnet plan reads back, its actions,
        # extra resource changes in every tailnet plan, and the host receipt writer's behaviour.
        self.policy_text, self.acl_live, self.acl_actions, self.tailnet_extra = "{}\n", "{}\n", ["no-op"], []
        self.receipt_mode = None
        # Issue 83 P-U: the stdout of sfctl join-tailnet (the best-effort tailnet node line).
        self.join_stdout, self.join_exit = "", 0
        self.node_stdout = ""
        # The VM, its tags and its host state: an initialized host at OLD by default.
        self.vm = {"id": vm_id(), "vmId": GUID, "timeCreated": (NOW - timedelta(days=30)).isoformat(), "name": "example", "location": "uksouth",
                   "vm_size": "Standard_B2as_v2"}
        self.offered = {"Standard_B2as_v2", "Standard_B4as_v2", "Standard_D4as_v5"}  # the sizes Azure can give this VM
        self.planned_sizes = []  # vm_size in the variables of every host plan
        self.vm_present, self.in_state = True, True
        self.tags = {"sf-approved-sha": OLD, "sf-delivery-recipient": RECIPIENT + ";vm=" + GUID, "sf-public-ip": IP}
        self.vm_custom_data = CUSTOM_OLD
        self.resume_render, self.fresh_render = CUSTOM_RESUME, CUSTOM_FRESH
        self.state_addresses, self.disks, self.state_disk_id = [], [], DISK_ID
        self.power = "running"
        self.kit = {"last-op": journal("complete", candidate=OLD, previous="d" * 40), "last-backup": self.backup(NOW - timedelta(hours=1)),
                    "service-op": None}
        self.health = {"healthy": True, "checks": {"compose": True}}
        self.records = {"install-" + GUID + ".json": {"vm_id": GUID, "custom_data": CUSTOM_OLD,
                                                       "agent_sha256": azure.agent_digest(CUSTOM_OLD), "source": "fresh-render", "new_data_disk": DISK_UNIQUE,
                                                       "run_id": "90", "attempt": "1"},
                        "install-complete-" + GUID + ".json": {"sha": OLD, "run_id": "90", "attempt": "1"}}
        self.entries = {caller: OLD for caller in callers.CALLERS}  # at the dispatch commit
        self.main_entries = None  # at main's live head; None: main has not moved since the dispatch
        self.resolve_failures = set()
        self.release_tags = dict(TAGS)
        self.deploy_pin = (NEW, "v0.2.0")
        self.agent_present, self.agent_recipient, self.prepared = True, RECIPIENT, True
        self.agent_current, self.data_disk = OLD, "mounted-existing"
        self.agent_source = SOURCE  # the repository the host was created to fetch its kit from
        self.delivery_exit, self.upgrade_exit, self.rollback_exit, self.rollback_fails = 0, 0, 0, False
        self.ips = [IP]
        self.open_ports, self.scan_mode = [], None
        self.pin_modes, self.cloud_init_modes = [], []
        self.fetch_exits = []  # the exit codes of the next sf-host-agent fetch calls; then it succeeds
        # The secrets a person set on the host; tests of the planned stop take them away before the first run.
        self.host_secrets = {"github-token", "openai-api-key"}
        self.tailnet_name = "example.example.ts.net"  # what the joined node reports; None: no usable status
        self.configure_result = None  # a canned (exit code, stdout) of sfctl configure-install
        self.start_exit, self.start_stderr = 0, ""
        self.services_stopped, self.messaging_off = False, False  # a pre-stop backup left the containers stopped
        self.new_host()
        self.created = 0
        self.patch_world()

    # ------------------------------------------------------------ patches

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def patch_world(self):
        _Clock.world = self
        event = self.directory / "event.json"
        (self.directory / "sf-bin").mkdir()
        self.patch(mock.patch.dict(os.environ, SF_JOB_KIND="host", SF_TARGET=TARGET, SF_IDENTITIES="deploy mint",
            SF_WORKFLOW=self.workflow, GITHUB_JOB=self.job_id, GITHUB_RUN_ID=RUN, GITHUB_RUN_ATTEMPT=ATTEMPT,
            RUNNER_TEMP=str(self.directory), GITHUB_OUTPUT=str(self.directory / "output"),
            GITHUB_STEP_SUMMARY=str(self.directory / "summary"), GITHUB_REPOSITORY=REPO, GITHUB_SHA="f" * 40,
            GITHUB_EVENT_NAME=self.event_name, GITHUB_EVENT_PATH=str(event), SF_RECEIPT_ACCOUNT=ACCOUNT))
        patches = [
            (deploy, "now", lambda: self.now), (deploy, "sleep", self.sleep), (deploy, "install_signal_handler", lambda: None),
            (ops, "_utcnow", lambda: self.now), (azure, "datetime", _Clock), (azure, "_utcnow", lambda: self.now),
            (context, "trusted_config_sha", lambda: DISPATCH), (context, "github", self.github),
            (context, "job", lambda: (self.workflow, self.job_id, "production")),
            (selfref, "verify", lambda *args: {"workflow_sha": self.sha, "workflow_repository": SOURCE, "workflow": self.workflow,
                                               "workflow_ref": SOURCE + "/.github/workflows/" + self.workflow + "@refs/heads/main"}),
            (config, "instance", lambda: copy.deepcopy(self.values)), (config, "load", self.config_load),
            (config, "target", self.config_target),
            (config, "host", lambda t: {"resource_group_name": "rg-example", "subscription_id": SUBSCRIPTION}),
            (plan, "read_file", lambda sha, path: self.policy_text.encode("ascii")), (plan, "instance_setting", lambda name: "example-owner"),
            (terraform, "policy_lint", self.policy_lint), (terraform, "tf", self.tf),
            (terraform, "_environment", lambda target, identity, side: dict(os.environ)),
            (terraform, "subprocess", _Subprocess(self)),
            (deploy, "host_stack", self.host_stack), (deploy, "tailnet_stack", self.tailnet_stack),
            (deploy, "tailnet_environment", contextlib.nullcontext), (deploy, "tailnet_variables", self.tailnet_variables),
            (deploy, "download", self.download), (deploy, "_nmap", self.nmap),
            (cost, "query", lambda t, body: self.cost("query", body, self.spent)),
            (cost, "forecast", lambda t, body: self.cost("forecast", body, self.forecast)),
            (azure, "vm_show", self.vm_show), (azure, "power_state", self.power_state), (azure, "start", self.start),
            (azure, "deallocate", self.deallocate), (azure, "_write_tags", self.write_tags), (azure, "pin_recipient", self.pin),
            (azure, "_delete_tags", self.delete_tags),
            (azure, "user_delegation_sas", self.sas), (azure, "blob_list", self.blob_list), (azure, "blob_write", self.blob_write),
            (azure, "az", self.az), (runcmd, "RunCommand", self.command), (envelope, "encrypt", self.encrypt),
            (envelope, "check_recipient", self.check_recipient),
            (alerts, "open_or_update", self.alert), (alerts, "resolve", self.resolve_alert),
            (status, "update", lambda *args: self.log.append(("status-update",))),
        ]
        for owner, name, value in patches:
            self.patch(mock.patch.object(owner, name, value))

    def new_host(self):
        """The host state a first install builds up: gone with the VM, kept over the runs of one install."""
        self.install_settings, self.install_hostname, self.joined = None, None, False

    def write_event(self):
        os.environ["GITHUB_EVENT_NAME"] = self.event_name
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text(json.dumps({"inputs": self.inputs, "repository": {"default_branch": "main"}}))

    # ------------------------------------------------------------ helpers

    def backup(self, completed, *, vm=None):
        return {"target": TARGET, "vm_id": vm or vm_id(), "success": True, "data_backup": True, "completed_at": completed.isoformat(),
                "backup_id": uuid.UUID(int=int(completed.timestamp())).hex, "blob": "backups/fixture.tar.age",
                "sha256": "a" * 64, "size": 100, "stop_operation_id": None}

    def hook(self, name):
        action = self.hooks.get(name)
        if action:
            action()

    def sleep(self, seconds):
        self.log.append(("sleep", seconds))
        self.now += timedelta(seconds=seconds)

    def config_load(self, path):
        if path == "config/host-" + TARGET + ".tfvars.json":
            return copy.deepcopy(self.host_values)
        if path == "config/instance.tfvars.json":
            return copy.deepcopy(self.values)
        raise config.ConfigError("missing fixture")

    def config_target(self, name=None):
        if self.target_status is None:
            raise config.ConfigError("missing target")
        return {"status": self.target_status, "tenant": SUBSCRIPTION}

    def cost(self, name, body, value):
        self.log.append(("cost", name))
        if self.cost_error == "authz":
            raise cost.CostAuthz("fixture")
        if self.cost_error == "read":
            raise RuntimeError("fixture")
        if name == "query":
            # No row, not a zero, while Azure has no cost for the period yet.
            return {"properties": {"nextLink": None, "columns": [{"name": "Cost"}], "rows": [[value]] if value else []}}
        if self.cost_error == "no history":
            raise cost_fixture.refusal(424, "FailedDependency")
        return cost_fixture.forecast(body, value)

    def policy_lint(self, mode, **kwargs):
        self.log.append(("policy-lint", mode))
        self.lint_operators.append(kwargs.get("operator"))
        if "policy-lint" in self.failing:
            raise context.WorkflowError("policy-lint-failed")

    # ------------------------------------------------------------ GitHub

    def github(self, path, *args, **kwargs):
        if "/contents/config/targets/" in path:  # config.status_on_main
            if self.main_status is None:
                raise RuntimeError("fixture")
            return {"status": self.main_status}
        self.log.append(("github", path))
        if "/issues" in path:
            raise AssertionError("issues are never decision inputs")
        if path.endswith("/git/ref/heads/main"):
            return {"object": {"type": "commit", "sha": MAIN}}
        if "/contents/.github/workflows/" in path:
            name, query = path.split("/contents/.github/workflows/", 1)[1].split("?", 1)
            ref = urllib.parse.parse_qs(query)["ref"][0]
            if ref not in (DISPATCH, MAIN):
                raise AssertionError("unexpected ref " + ref)
            entries = self.main_entries if ref == MAIN and self.main_entries is not None else self.entries
            if name == "ph-deploy.yml":
                text = ("name: ph-deploy\non: push\npermissions: {}\njobs:\n  deploy:\n"
                        f"    uses: {SOURCE}/.github/workflows/ph-deploy.yml@{self.deploy_pin[0]} # {self.deploy_pin[1]}\n")
            elif "callers-unreadable" in self.failing:
                raise RuntimeError("fixture")
            else:
                text = caller_text(name, entries[name]) if entries.get(name) else callers.header(name) + caller_text(name, OLD).split("jobs:\n", 1)[1].replace(TARGET, "other")
            return {"content": base64.b64encode(text.encode()).decode()}
        if path.startswith("/repos/" + SOURCE + "/git/ref/tags/"):
            tag = path.rsplit("/", 1)[1]
            return {"object": {"type": "commit", "sha": self.release_tags[tag]}}
        raise AssertionError("unexpected GitHub read " + path)

    # ------------------------------------------------------------ Azure

    def current_vm(self):
        if not self.vm_present:
            return None
        tags = copy.deepcopy(self.tags)
        return dict(copy.deepcopy(self.vm), tags=self.tag_filter(tags) if self.tag_filter else tags)

    def vm_show(self, target):
        self.log.append(("vm_show",))
        return self.current_vm()

    def power_state(self, target):
        self.log.append(("power_state",))
        return self.power if self.vm_present else None

    def start(self, target):
        config.refuse_fenced(target)
        self.log.append(("start",))
        self.hook("start")
        self.power = "running"

    def deallocate(self, target):
        self.log.append(("deallocate",))
        self.hook("deallocate")
        self.power = "deallocated"

    def write_tags(self, target, values):
        self.pending_tags = dict(values)
        self.hook("tags")
        self.log.append(("tags", dict(values), self.now.isoformat()))
        spelling = {key.lower(): key for key in self.tags}  # as in Azure, a name in another case is the same tag
        self.tags.update({spelling.get(key.lower(), key): value for key, value in values.items()})

    def lose_the_answer(self, *, written=True):
        """Patch: the first maintenance write fails. written: it reached Azure, and only its answer was lost."""
        lost = []

        def write(target, values):
            if "sf-maintenance-until" not in values or lost and written:
                return self.write_tags(target, values)
            if written:
                self.write_tags(target, values)
            lost.append(True)
            raise context.WorkflowError("azure-error", "CLI request timed out" if len(lost) == 1 else "CLI request failed")
        return mock.patch.object(azure, "_write_tags", write)

    def delete_tags(self, target, values):
        # azure.clear_recovery_tags runs for real above this; Delete removes only matching name=value pairs.
        self.hook("untag")
        self.log.append(("untag", dict(values), self.now.isoformat()))
        for key, value in values.items():
            if self.tags.get(key) == value:
                del self.tags[key]

    def pin(self, target, result, *, now):
        self.log.append(("pin", result.apply_vm_id))
        runcmd.agent(target, "recipient")  # pin_recipient reads the agent's recipient (stubbed watermarks)
        mode = self.pin_modes.pop(0) if self.pin_modes else None
        if mode == "retry-later":
            raise context.WorkflowError("retry-later", "agent lock busy")
        if mode == "watermark-missing":
            raise context.WorkflowError("refused", "read-watermark-missing", "leave the host intact")
        if mode == "unproven":
            raise context.WorkflowError("recipient-unproven", "foreign-creator")
        guid = self.vm["vmId"]
        if envelope.tag_state(self.tags.get("sf-delivery-recipient"), guid) == envelope.CURRENT:
            return {"outcome": "kept"}
        outcome = "pinned-new" if result.pre_vm_id is None else "pinned-resume"
        self.write_tags(target, {"sf-delivery-recipient": self.agent_recipient + ";vm=" + guid})
        self.blob_write(target, ACCOUNT, "backups", "receipts/" + target + "/pin-" + guid + ".json",
                        {"vm_id": guid, "outcome": outcome})
        self.hook("pinned")
        return {"outcome": outcome}

    def sas(self, target, account, container, *, expires, now, permissions="acw", identity=None):
        self.hook("sas")
        self.log.append(("sas", permissions, identity))
        return sas_text(expires)

    def blob_list(self, target, account, container, prefix="", *, identity=None):
        self.log.append(("list", identity))
        if "list" in self.failing:
            raise context.WorkflowError("azure-failed", "list")
        return [{"name": prefix + name} for name in sorted(self.records)]

    def blob_write(self, target, account, container, name, data, *, identity=None):
        short = name.split("/", 2)[2]
        if short in self.records:
            raise context.WorkflowError("azure-failed", "blob exists")
        self.log.append(("write", short, identity))
        self.records[short] = copy.deepcopy(data)

    def download(self, target, name):
        short = name.split("/", 2)[2]
        self.log.append(("read", short))
        if "read" in self.failing:
            raise RuntimeError("fixture")
        return copy.deepcopy(self.records[short])

    def az(self, *args, target=None, identity=None, side="target", timeout=None):
        azure_cli.check(args)
        if args[:1] == ("network",):
            # The deploy identity has network rights only on its resource group, so no list of the whole subscription.
            self.log.append(("ips", args[1]))
            vm = self.current_vm()["id"]
            if args[3:] != ("--subscription", vm.split("/")[2], "--resource-group", vm.split("/")[4]):
                raise context.WorkflowError("azure-error", "CLI request failed")
            group = vm.split("/Microsoft.Compute/")[0] + "/Microsoft.Network/"
            names = ["ip-" + str(index) for index in range(len(self.ips))]
            if args[1:3] == ("nic", "list"):
                other = {"virtualMachine": {"id": vm + "-other"}, "ipConfigurations": [{"publicIPAddress": {"id": group + "publicIPAddresses/other"}}]}
                return [other, {"virtualMachine": None, "ipConfigurations": []}, {"virtualMachine": {"id": vm.upper()}, "ipConfigurations": [
                    {"publicIPAddress": {"id": group + "publicIPAddresses/" + name}} for name in names] + [{"publicIPAddress": None}]}]
            if args[1:3] == ("public-ip", "list"):
                return [{"id": group.lower() + "publicipaddresses/" + name, "ipAddress": ip}
                        for name, ip in [("other", "203.0.113.99"), *zip(names, self.ips)]]
        if args[:2] == ("disk", "list"):
            self.log.append(("disk-list",))
            # Without --subscription the CLI asks the login's default subscription, which here has no such disk.
            return copy.deepcopy(self.disks) if args[2:4] == ("--subscription", SUBSCRIPTION) else []
        if args[:4] == ("vm", "list-vm-resize-options", "--ids", self.vm["id"]):
            self.log.append(("resize-options",))
            self.hook("resize-options")
            return [{"name": name, "numberOfCores": 2} for name in sorted(self.offered)]
        if args[:4] == ("resource", "patch", "--ids", self.vm["id"]):
            # Only the size may be in the body: everything else of the VM stays as it is.
            body = json.loads(args[args.index("--properties") + 1])
            if set(body) != {"hardwareProfile"} or set(body["hardwareProfile"]) != {"vmSize"} or self.power != "deallocated":
                raise AssertionError("unexpected VM write " + json.dumps(body))
            self.log.append(("size", body["hardwareProfile"]["vmSize"]))
            self.vm["vm_size"] = body["hardwareProfile"]["vmSize"]  # Azure can show it also after a failure
            self.hook("size")
            return {}
        raise AssertionError("unexpected az " + " ".join(args[:3]))

    # ------------------------------------------------------------ Terraform

    @contextlib.contextmanager
    def host_stack(self, target):
        self.log.append(("host-stack",))
        path = self.directory / "stacks" / "host"
        path.mkdir(parents=True, exist_ok=True)
        yield path

    @contextlib.contextmanager
    def tailnet_stack(self, target, imports):
        path = self.directory / "stacks" / "tailnet"
        path.mkdir(parents=True, exist_ok=True)
        yield path

    def tailnet_variables(self, *, issue_join_key):
        return {"mode": self.values["mode"], "hardening_applied": self.values["hardening_applied"], "issue_join_key": issue_join_key,
                "policy": self.policy_text}, ""

    def vm_resource(self, actions, before, after):
        return {"address": VM_ADDRESS, "type": "azapi_resource", "change": {"actions": actions, "before": before, "after": after, "after_unknown": {}}}

    def plan_for(self, kind, variables, speculative):
        if kind == "tailnet":
            acl = {"address": "module.tailnet.tailscale_acl.this", "type": "tailscale_acl",
                   "change": {"actions": list(self.acl_actions), "before": {"acl": self.acl_live}, "after": {"acl": variables.get("policy")},
                              "after_unknown": {}}}
            return {"format_version": "1.2", "complete": True, "resource_changes": [acl] + copy.deepcopy(self.tailnet_extra)}
        if isinstance(self.plan_override, list):
            if self.plan_override:
                return copy.deepcopy(self.plan_override.pop(0))
        elif self.plan_override is not None:
            return copy.deepcopy(self.plan_override)
        given, render = variables.get("bootstrap_custom_data"), variables.get("bootstrap_render_for_new_vm")
        if given is None and render and self.vm_present:
            return {"format_version": "1.2", "complete": True, "resource_changes": [
                {"address": "module.host.terraform_data.invariants", "type": "terraform_data",
                 "change": {"actions": ["update"], "before": {"input": self.vm_custom_data}, "after": {"input": self.resume_render}, "after_unknown": {}}}]}
        if given is None:
            body = {"type": "Microsoft.Compute/virtualMachines@2024-07-01", "name": "example", "tags": {},
                    "body": {"properties": {"storageProfile": {"dataDisks": [{"lun": 0, "deleteOption": "Detach"}]}}},
                    "replace_triggers_external_values": ["2" * 64, "example"]}
            data = {"format_version": "1.2", "complete": True, "resource_changes": [self.vm_resource(["create"], None, body)]}
            if not self.disks:
                data["resource_changes"].append({
                    "address": "module.host.azurerm_managed_disk.data", "type": "azurerm_managed_disk",
                    "change": {"actions": ["create"], "before": None, "after": {"name": "example-data", "create_option": "Empty"},
                               "after_unknown": {"id": True}}})
            accepted = self.fresh_render
        else:
            name = "plan-resume-existing-vm.json" if given == self.vm_custom_data else "plan-resume-other-sha.json"
            data = json.loads((FIXTURES / "deploy" / name).read_text())
            accepted = given
        data["planned_values"] = {"outputs": {"invariants": {"value": {"custom_data": accepted, "agent_sha256": azure.agent_digest(accepted)}}}}
        return data

    def state(self):
        if not (self.vm_present and self.in_state):
            return {"values": {"root_module": {"resources": [{"address": address, "type": "azurerm_managed_disk", "values": {"id": self.state_disk_id}}
                                                             for address in self.state_addresses]}}}
        resources = [host_state.vm(self.vm_custom_data, id=self.vm["id"], tags=dict(self.tags))]
        if self.state_custom_data:
            resources.append(host_state.invariants(self.vm_custom_data))
        return host_state.state(*resources)

    def tf(self, working_dir, *args, target, identity, side="target"):
        kind = Path(working_dir).name
        verb = args[0]
        if verb == "init":
            return ""
        if verb == "plan":
            out = next(a.split("=", 1)[1] for a in args if a.startswith("-out="))
            variables = json.loads(Path(next(a.split("=", 1)[1] for a in args if a.startswith("-var-file="))).read_text())
            speculative = "-refresh=false" in args
            given = variables.get("bootstrap_custom_data")
            self.log.append(("plan", kind, self.label(given), variables.get("bootstrap_render_for_new_vm"), speculative, identity, side))
            if kind == "host":
                self.planned_sizes.append(variables.get("vm_size"))
            self.hook("plan-" + kind)
            Path(out).write_text(json.dumps(self.plan_for(kind, variables, speculative)))
            return ""
        if verb == "show":
            return Path(args[2]).read_text() if len(args) > 2 else json.dumps(self.state())
        if verb == "state":
            self.log.append(("state-list",))
            return "\n".join(([VM_ADDRESS] if self.vm_present and self.in_state else []) + self.state_addresses)
        if verb == "apply":
            self.log.append(("apply", kind, identity, side))
            self.hook("apply-" + kind)
            if kind + "-apply" in self.failing:
                raise context.WorkflowError("terraform-failed", "saved plan operation")
            data = json.loads(Path(args[-1]).read_text())
            if kind == "host" and terraform._creates_vm(data):
                self.created += 1
                self.vm = {"id": vm_id(), "vmId": NEW_GUID if self.created == 1 else str(uuid.UUID(int=10 + self.created)),
                           "timeCreated": self.now.isoformat(), "name": "example", "location": "uksouth",
                           "vm_size": "Standard_B2as_v2"}
                self.vm_present, self.in_state, self.tags = True, True, {}
                self.vm_custom_data = data["planned_values"]["outputs"]["invariants"]["value"]["custom_data"]
                self.power = "running"
                self.agent_current, self.data_disk = None, "formatted"
                self.kit = {"last-op": None, "last-backup": None, "service-op": None}
                self.new_host()
                if not self.disks:
                    self.disks.append({"name": "example-data", "id": DISK_ID.replace("example-data", "Example-Data"), "uniqueId": DISK_UNIQUE})
            self.hook("applied-" + kind)
            return ""
        if verb == "output":
            self.log.append(("join-key-output",))
            return json.dumps("tskey-auth-fixture-secret")
        raise AssertionError("unexpected terraform " + verb)

    def label(self, value):
        return {None: None, CUSTOM_OLD: "installed", CUSTOM_RESUME: "resume", CUSTOM_FRESH: "fresh"}.get(value, "other")

    # ------------------------------------------------------------ host

    def agent_status(self):
        return {"cloud_init": "done", "delivery_key": "ok", "agent_sha256": azure.agent_digest(self.vm_custom_data),
                "source": self.agent_source, "current": self.agent_current, "data_disk": self.data_disk}

    def command(self, target, name, mode="normal", *, identity=None):
        world = self

        def run(argv, *, protected=None, canary=False):
            runcmd.validate(argv, mode, canary=canary)
            world.log.append(("command", tuple(argv), {"protected": protected is not None, "canary": canary, "name": name}))
            return world.host_command(list(argv), protected)
        return SimpleNamespace(run=run)

    def result(self, code, stdout="", stderr=""):
        return runcmd.CommandResult(code, stdout, stderr)

    def host_command(self, argv, protected):
        head = argv[0]
        if argv[:2] == ["sfctl", "status"]:
            self.hook("status")
            if "status-transport" in self.failing:
                raise runcmd.RunCommandTransportError("fixture")
            if "status-exit" in self.failing:
                return self.result(1, "", "error: fixture status failed\n")
            if "status-two-lines" in self.failing:
                return self.result(0, json.dumps(self.kit) + "\n" + json.dumps(self.kit) + "\n")
            return self.result(0, json.dumps(self.kit) + "\n")
        if argv[:2] == ["sfctl", "health"]:
            self.hook("health")
            return self.result(0, json.dumps({"healthy": False} if self.services_stopped else self.health) + "\n")
        if argv == ["sfctl", "start-services"]:
            if "start-services-transport" in self.failing:
                raise runcmd.RunCommandTransportError("fixture")
            if self.messaging_off and self.services_stopped:  # kit-control.py start_services
                return self.result(1, "", "Messaging is off (restore or move fence); the services stay stopped\n")
            if self.services_stopped != "final":  # the kit leaves what a final backup stopped
                self.services_stopped = self.services_stopped and self.start_exit != 0
            return self.result(self.start_exit, "", self.start_stderr)
        if head == "sf-host-agent":
            self.hook("agent-" + argv[1])
            if not self.agent_present:
                return self.result(127)
            if argv[1] == "recipient":
                return self.result(0, self.agent_recipient + "\n")
            if argv[1] == "status":
                value = self.agent_status()
                if self.cloud_init_modes:
                    value["cloud_init"] = self.cloud_init_modes.pop(0)
                return self.result(0, json.dumps(value))
            if self.fetch_exits:
                return self.result(self.fetch_exits.pop(0))
            self.agent_current = argv[2]
            return self.result(0, json.dumps({"fetched": True, "path": "/opt/software-factory/kit-" + argv[2], "prepared": self.prepared}))
        if argv[:2] == ["sfctl", "set-backup-credential"]:
            return self.result(self.delivery_exit)
        if argv[:2] == ["sfctl", "upgrade"]:
            self.hook("upgrade")
            if self.upgrade_exit:
                phase = "rollback-failed" if self.rollback_fails else "rolled-back"
                self.kit["last-op"] = journal(phase, candidate=argv[2], previous=self.tags.get("sf-approved-sha"))
                return self.result(self.upgrade_exit, "", "ops-alert: fixture rollback failed\n" if self.rollback_fails else "")
            self.kit["last-op"] = journal("healthy-awaiting-handoff", candidate=argv[2], previous=self.tags.get("sf-approved-sha"))
            self.agent_current, self.services_stopped = argv[2], False
            return self.result(0)
        if argv[:2] == ["sfctl", "complete-upgrade"]:
            self.hook("complete")
            if "complete-upgrade" in self.failing:
                return self.result(1, "", "error: fixture completion refused\n")
            last = self.kit.get("last-op") or {}
            same = last.get("candidate_sha") == argv[2] and last.get("operation_id") == argv[4]
            if not same or last.get("phase") not in ("healthy-awaiting-handoff", "complete"):
                return self.result(1, "", "error: Completion does not match the recorded upgrade\n")
            if "complete-readback" not in self.failing:
                self.kit["last-op"] = dict(last, phase="complete", completed_at=self.now.isoformat())
            return self.result(0, json.dumps({"journal": "complete"}) + "\n")
        if argv[:2] == ["sfctl", "rollback"]:
            self.hook("rollback")
            last = self.kit.get("last-op") or {}
            if last.get("operation") != "upgrade" or last.get("phase") in ops.RESOLVED_PHASES:
                return self.result(1, "", "error: Recovery requires an unresolved upgrade\n")  # kit-control.py read_operation
            if not self.rollback_exit:
                self.kit["last-op"] = journal("rolled-back", candidate=last["candidate_sha"], previous=self.sha)
                self.agent_current, self.services_stopped = self.sha, False
            return self.result(self.rollback_exit)
        if head == "backup.sh":
            self.hook("backup")
            last = self.kit.get("last-op") or {}
            if last.get("operation") == "upgrade" and last.get("phase") not in ops.RESOLVED_PHASES:
                return self.result(1)  # backup-restore.py require_resolved_upgrade
            # backup-restore.py journaled: every other backup replaces the journal, also one that fails.
            self.kit["last-op"] = {"protocol": 1, "operation": "backup", "phase": "failed"}
            # Only a final backup may repeat a final backup on the stopped stack (backup-restore.py stopped_for_same_stop).
            if "backup" in self.failing or self.services_stopped and not (self.services_stopped == "final" and "final" in argv):
                return self.result(1)
            self.now += timedelta(seconds=1)
            record = self.backup(self.now, vm=self.vm["id"])
            if "--stop-operation-id" in argv:
                record["stop_operation_id"] = argv[argv.index("--stop-operation-id") + 1]
            self.kit["last-backup"] = record
            self.kit["last-op"]["phase"] = "complete"
            self.records[record["backup_id"] + ".json"] = copy.deepcopy(record)
            self.services_stopped = "final" if "final" in argv else "pre-stop" in argv
            return self.result(0)
        if argv == ["sfctl", "messaging", "off"]:  # update_settings, then compose up of the whole stack
            self.messaging_off, self.services_stopped = True, False
            return self.result(0)
        if argv[:2] == ["sfctl", "join-receipt"]:
            # Issue 83 P-F: the kit writes /run/paperclip-hermes/join-policy.json and prints one JSON line.
            self.hook("join-receipt")
            mode = self.receipt_mode
            if mode == "exit":
                return self.result(1, "", "error: fixture receipt refused\n")
            if mode == "transport":
                raise runcmd.RunCommandTransportError("fixture")
            line = {"path": "/run/paperclip-hermes/join-policy.json", "policy_sha256": argv[3]}
            if mode == "wrong-path":
                line["path"] = "/tmp/join-policy.json"
            elif mode == "wrong-hash":
                line["policy_sha256"] = "0" * 64
            elif mode == "extra":
                line["extra"] = True
            elif mode == "two-lines":
                return self.result(0, json.dumps(line) + "\n" + json.dumps(line) + "\n")
            elif mode == "not-json":
                return self.result(0, "receipt written\n")
            return self.result(0, json.dumps(line) + "\n")
        if argv == ["sfctl", "tailnet-node"]:
            self.hook("tailnet-node")
            return self.result(0, self.node_stdout)
        if argv[:2] == ["sfctl", "configure-install"]:
            self.hook("configure-install")
            if self.configure_result is not None:
                return self.result(*self.configure_result)
            self.install_settings = dict(zip(argv[2::2], argv[3::2]))
            if self.joined and self.tailnet_name:
                self.install_hostname = self.tailnet_name
            missing = [name for name in self.needed_secrets() if name not in self.host_secrets]
            return self.result(0, json.dumps({"hostname": self.tailnet_name if self.joined else None, "missing": missing}) + "\n")
        if argv[:2] == ["sfctl", "join-tailnet"]:
            self.hook("join")
            self.joined = True
            self.hook("joined")
            # Exit 1 after 'tailscale up': the kit could not store the HTTPS routes (kit-control.py serve_routes).
            return self.result(self.join_exit, "" if self.join_exit else self.join_stdout)
        if head == "bash" and argv[1].endswith("/bootstrap.sh"):
            self.hook("bootstrap")
            # host-config.py validate_env refuses a host without its settings, its tailnet name or a secret.
            return self.result(0 if self.install_settings and self.install_hostname
                               and self.host_secrets.issuperset(self.needed_secrets()) else 1)
        raise AssertionError("unexpected run command " + " ".join(argv))

    def needed_secrets(self):
        """The secrets that sfctl configure-install and bootstrap.sh ask for: only the key of the chosen provider."""
        key = self.install_settings.get("--hermes-provider", "openai") + "-api-key"
        return ["github-token", *([key] if "hermes" in self.install_settings["--apps"] else [])]

    def check_recipient(self, tag, vm_guid, recipient):
        self.log.append(("check_recipient", recipient))
        return CHECK_RECIPIENT(tag, vm_guid, recipient)

    def encrypt(self, plaintext, recipient, *, binary):
        self.hook("encrypt")
        kind = "sas" if plaintext.startswith(b"BACKUP_") else "join-key"
        self.log.append(("encrypt", kind, recipient))
        if kind + "-encrypt" in self.failing:
            raise RuntimeError("fixture encrypt failure")
        self.plaintexts.append(plaintext)
        return envelope.Ciphertext(b"age-encryption.org/v1\nfixture")

    def nmap(self, argv):
        self.hook("nmap")
        self.log.append(("nmap", tuple(argv)))
        expected = 1000 if "--top-ports" in argv else 3
        ip = argv[-1]
        mode = self.scan_mode
        if mode == "exit":
            return subprocess.CompletedProcess(argv, 1, "", "")
        if mode == "zero-hosts":
            return subprocess.CompletedProcess(argv, 0, nmap_xml(ip, expected, hosts=0), "")
        if mode == "short-count":
            return subprocess.CompletedProcess(argv, 0, nmap_xml(ip, expected, count=expected - 1), "")
        if mode == "two-hosts":
            return subprocess.CompletedProcess(argv, 0, nmap_xml(ip, expected, hosts=2), "")
        edits = {"host-down": ('<status state="up"/>', '<status state="down"/>'),
                 "other-address": ('addr="' + ip + '"', 'addr="203.0.113.99"'),
                 "numservices": ('numservices="' + str(expected) + '"', 'numservices="' + str(expected + 1) + '"')}
        if mode in edits:
            return subprocess.CompletedProcess(argv, 0, nmap_xml(ip, expected).replace(*edits[mode]), "")
        ports = [p for p in self.open_ports if (p in (22, 443, 9443)) == (expected == 3)]
        return subprocess.CompletedProcess(argv, 0, nmap_xml(ip, expected, ports), "")

    # ------------------------------------------------------------ notifications

    def alert(self, kind, target, key, title, text, *, reason=None):
        # Job.alert swallows notification errors, so a bad call is logged for the test to see.
        if kind not in alerts.KINDS or "@" in text or "@" in title or kind == "recipient-unproven" and not isinstance(reason, str):
            self.log.append(("alert-invalid", kind))
            raise ValueError("invalid notification")
        self.log.append(("alert", kind, key))
        entry = self.alerts.setdefault((kind, target, key), {"count": 0})
        entry.update(count=entry["count"] + 1, title=title, text=text)

    def resolve_alert(self, kind, target, key, text=None):
        if (kind, key) in self.resolve_failures:
            self.resolve_failures.discard((kind, key))
            self.log.append(("resolve-failed", kind, key))
            raise RuntimeError("fixture GitHub write failure")
        self.log.append(("resolve", kind, key))

    # ------------------------------------------------------------ queries

    def run_deploy(self, entry=None):
        self.write_event()
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                (entry or deploy.main)()
        except context.WorkflowError as exc:
            return exc
        finally:
            self.stdout += buffer.getvalue()
        return None

    def names(self):
        return [entry[0] for entry in self.log]

    def index(self, predicate, start=0):
        for position in range(start, len(self.log)):
            if predicate(self.log[position]):
                return position
        return -1

    def commands(self):
        return [entry[1] for entry in self.log if entry[0] == "command"]

    def tag_writes(self):
        return [entry[1] for entry in self.log if entry[0] == "tags"]

    def protocol_writes(self):
        return [values for values in self.tag_writes() if any(key in values for key in azure.TAG_WRITERS)]

    def expiry_writes(self):
        return [values["expires"] for values in self.tag_writes() if "expires" in values]

    def maintenance_writes(self):
        return [values["sf-maintenance-until"] for values in self.tag_writes() if "sf-maintenance-until" in values]

    def alert_kinds(self):
        return [entry[1] for entry in self.log if entry[0] == "alert"]

    def writes(self):
        return [entry[1] for entry in self.log if entry[0] == "write"]

    def assert_lapse(self):
        """P-M: the last maintenance write is exactly now() + 60 s (the clearing lapse)."""
        writes = [entry for entry in self.log if entry[0] == "tags" and "sf-maintenance-until" in entry[1]]
        self.assertTrue(writes, self.log)
        until, at = writes[-1][1]["sf-maintenance-until"], writes[-1][2]
        self.assertEqual(datetime.fromisoformat(until), datetime.fromisoformat(at) + timedelta(seconds=60))

    def assert_untouched(self):
        """No start, maintenance, mint, run command or tag write."""
        for entry in self.log:
            self.assertNotIn(entry[0], ("start", "tags", "untag", "sas", "command", "pin", "write", "encrypt", "apply"), entry)
