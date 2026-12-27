"""The instance's JSON Schemas against the code that reads the same files.

Every bad example names the reader that refuses it, and every good example passes all readers, so a schema that
drifts from the code fails here. The Terraform readers are the variable blocks of the real stacks: they need no
provider, so a real `terraform plan` checks them offline. Two known differences stay out of the examples: Terraform
also takes a quoted number or boolean, and rules between two values are no part of a schema.
"""

import ast
from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import jsonschema

from test_sfwf_config import guid, target_config
from test_sfwf_stdlib import ROOT, TOOLS
from test_terraform_guards import module
from sfwf import azure, config, context, cost, deploy, envelope, monitor, move, ops, plan, pushresolve, resolve, runcmd, terraform, timeguard

spec = importlib.util.spec_from_file_location("schema_bootstrap", TOOLS.parent / "bootstrap/bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
render_trust, retention, alert_app, policy = module("render-trust"), module("lock-backup-versions"), module("alert-app"), module("policy-lint")

TEMPLATE = ROOT / "templates/instance"
SCHEMAS = {path.name.removesuffix(".schema.json"): json.loads(path.read_text(encoding="ascii"))
           for path in sorted((TEMPLATE / "schemas").iterdir())}
GUIDE = (ROOT / "docs/operator/first-install.md").read_text(encoding="utf-8")
BY_HAND = (TOOLS.parent / "bootstrap/README.md").read_text(encoding="utf-8").split("#### Settings by hand", 1)[1]
TERRAFORM = TOOLS.parent / "terraform"
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
SHA = "a" * 40
RECIPIENT = "age1" + "q" * 58
# host_plan sets these on every plan, whatever the host file says.
WORKFLOW_INPUTS = {"bootstrap_custom_data": None, "bootstrap_render_for_new_vm": True, "protocol_tags": {}, "allow_disk_destroy": False,
                   "source_repository": "agenticcodingops/software-factory"}
ABSENT = object()
REFS_EXAMPLE, COST_EXAMPLE, HOST_EXAMPLE = "`\"workflow_refs\": {}`", "Create `cost-query.json`", "create `config/host-<target>.tfvars.json`"


def role(subscription):
    return f"/subscriptions/{subscription}/providers/Microsoft.Authorization/roleDefinitions/{guid(3)}"


def guide_json(heading, fill=True, source=GUIDE):
    """The first JSON example after a heading or a sentence of the install guide or BY_HAND, with its placeholders filled in."""
    text = source.split(heading, 1)[1].split("```json\n", 1)[1].split("```", 1)[0]
    for name, value in {"<prefix>": "example", "<region>": "uksouth", "<state-account>": "examplestate", "<target>": "pilot",
                        "<tailnet-login>": "octocat@github", "<fixture-repository>": "example/fixture", "<hermes-model>": "gpt-6.1-terra",
                        "<source-repo>": "agenticcodingops/software-factory", "<release-sha>": SHA, "<target-rg>": "rg-example-pilot",
                        "<target-subscription-id>": guid(1), "<target-tenant-id>": guid(2), "<an inbox you read>": "operator@example.com",
                        "<deallocator_role_id from config/receipts/trust-deallocator-roles.json>": role(guid(1)),
                        "<app-object-id>": guid(4), "<app-id>": guid(5), "<azns-app-id>": guid(6)}.items() if fill else ():
        text = text.replace(name, value)
    return json.loads("{" + text + "}" if text.lstrip().startswith('"') else text)


def examples():
    """The four files of an instance after `trust` and `age-key`, from the template and the guide's own examples."""
    host = guide_json(HOST_EXAMPLE, source=BY_HAND)
    instance = json.loads((TEMPLATE / "config/instance.tfvars.json").read_text()) | guide_json("### A5.") | guide_json(REFS_EXAMPLE, source=BY_HAND)
    instance |= {"targets": {"pilot": {"subscription_resource_id": "/subscriptions/" + guid(1), "resource_group_name": "rg-example-pilot",
                                       "location": "uksouth", "rg_managed_by": "trust"}},
                 "role_home_target": "pilot", "vault_subscription_id": guid(8), "vault_tenant_id": guid(2), "target_tenant_id": guid(2),
                 "target_client_id": None, "operator_object_id": guid(9), "sub_claim_prefix": "repo:example/instance",
                 "age_recipient": RECIPIENT, "age_fingerprint": hashlib.sha256(RECIPIENT.encode()).hexdigest()}
    backend = {"storage_account_name": "examplestate", "resource_group_name": "rg-example-vault", "subscription_id": guid(8),
               "tenant_id": guid(2), "key": "tailnet.tfstate"}
    boot = {"org": "example", "instance_repo": "instance", "operator_login": "octocat", "reviewer": "octocat,hubot",
            "source_repo": "agenticcodingops/software-factory", "release_sha": SHA,
            "backends": {"tailnet": backend, "host-pilot": dict(backend, subscription_id=guid(1), key="host-pilot.tfstate")}}
    return {"instance.tfvars": instance, "host.tfvars": host, "target": target_config() | {"resource_group_name": "rg-example-pilot"}, "bootstrap": boot}


PATHS = {"instance.tfvars": "config/instance.tfvars.json", "host.tfvars": "config/host-pilot.tfvars.json",
         "target": "config/targets/pilot.json", "bootstrap": "bootstrap.json"}


@contextlib.contextmanager
def reading(files):
    """Serve the four files to the readers, as the contents API would at the trusted SHA."""
    by_path = {PATHS[name]: value for name, value in files.items()}

    def load(path):
        if path not in by_path:
            raise config.ConfigMissing(path)
        return copy.deepcopy(by_path[path])
    environment = {"SF_TARGET": "pilot", "GITHUB_EVENT_NAME": "push", "GITHUB_OUTPUT": os.devnull}
    prices = [{"unitOfMeasure": "1 Hour", "currencyCode": "USD", "retailPrice": 1}]
    with mock.patch.object(config, "load", load), mock.patch.dict(os.environ, environment), \
            mock.patch.object(pushresolve, "_event", return_value=("b", "c")), \
            mock.patch.object(pushresolve, "changed_paths", return_value=["config/instance.tfvars.json"]), \
            mock.patch.object(terraform, "tf"), mock.patch.object(cost, "retail_prices", return_value=prices):
        yield


def refuse(value, message):
    if value:
        raise ValueError(message)


def reap(files):
    stub = SimpleNamespace(lines=[], runs=[], accepted={}, cancelled_ids=set(), current=NOW)
    monitor.Monitor.reap_target(stub, "pilot")
    refuse(stub.lines, "approval_hold_minutes")


def age(files):
    value = files["instance.tfvars"]
    refuse(envelope.fingerprint(value["age_recipient"]) != value["age_fingerprint"], "fingerprint")


def hostname(files):
    if files["instance.tfvars"].keys() & {"tailnet_hostname", "tailnet_domain"}:
        move._hostname()


def push_default(files):
    if "default_target" in files["instance.tfvars"]:
        pushresolve.resolve_push()


def vault_mode(files):
    with contextlib.redirect_stderr(io.StringIO()):
        bootstrap.parser().parse_args(["trust", "--vault-mode", files["instance.tfvars"]["vault_mode"]])


def bootstrap_settings(files):
    app = bootstrap.Bootstrap.__new__(bootstrap.Bootstrap)
    app.a, app.config = SimpleNamespace(), files["bootstrap"]
    for key in ("org", "instance_repo", "operator_login"):
        app.cfg(key)
    bootstrap.render_template("README.md", "", source=app.cfg("source_repo"), sha=app.cfg("release_sha"), tag="v1.0.0")


def drill_entry(files):
    """Bootstrap takes the drill target only under a valid name."""
    values = files["instance.tfvars"]
    entry = {"is_drill": True, "status": "active", "subscription_resource_id": "/subscriptions/" + values["vault_subscription_id"],
             "resource_group_name": "rg-" + values["prefix"] + "-drill"}
    app = SimpleNamespace(load=lambda path, default=None: entry)
    refuse(bootstrap.Bootstrap.drill_entry(app, values.get("drill_target", "drill"), values) is None, "drill_target")


def drill_size(files):
    move.drill_estimate(dict({"vm_size": "Standard_B2as_v2"}, **files["host.tfvars"]))


def vm_name(files):
    """Every host job looks up the VM, which Terraform gives this name."""
    host = files["target"]
    vm = {"id": f"{host['subscription_resource_id']}/resourceGroups/{host['resource_group_name']}/providers/Microsoft.Compute/virtualMachines/"
                + files["host.tfvars"]["name"], "vmId": guid(7), "timeCreated": "2026-12-01T00:00:00Z", "location": "uksouth",
              "tags": {}}
    with mock.patch.object(azure, "az", return_value=[vm]), mock.patch.object(azure.context, "require_host"):
        azure.vm_show("pilot")


def deallocator(files):
    """`trust` checks the role of every host file; Azure answers here with a correct role."""
    value = files["host.tfvars"]["deallocator_role_id"]
    permissions = {"actions": bootstrap.DEALLOCATOR_ACTIONS, "notActions": [], "dataActions": [], "notDataActions": []}
    found = [{"id": value, "roleType": "CustomRole", "roleName": "example SF VM Deallocator", "permissions": [permissions]}]
    bootstrap.Bootstrap.deallocator_role(SimpleNamespace(az=lambda *args: found), value, files["instance.tfvars"]["targets"])


def alert_ids(files):
    values = files["host.tfvars"]
    with mock.patch.object(alert_app, "run"), contextlib.redirect_stderr(io.StringIO()):
        refuse(alert_app.main(["--tenant", values["tenant_id"], "--prefix", files["instance.tfvars"]["prefix"],
                               "--monitor-application-id", values["alert_application"]["monitor_application_id"]]), "alert-app")


# Each reader takes the four files and raises when the real code refuses them.
READERS = {
    "bootstrap.backup_writers_enabled": lambda files: bootstrap.backup_writers_enabled(files["instance.tfvars"]),
    "bootstrap.credential_entries": lambda files: list(bootstrap.credential_entries(files["instance.tfvars"]["workflow_refs"])),
    "bootstrap --vault-mode": vault_mode,
    "bootstrap settings": bootstrap_settings,
    "render-trust": lambda files: render_trust.composition(files["instance.tfvars"]["targets"]),
    "pilot closure": lambda files: retention.timestamp(files["instance.tfvars"]["pilot_end_date"]),
    "ph-ops retention": lambda files: timeguard.instant(files["instance.tfvars"]["pilot_end_date"]),
    "config.active_targets": lambda files: config.active_targets(),
    "config.vault_move": lambda files: config.vault_move(),
    "bootstrap drill target": drill_entry,
    "config.host": lambda files: config.host("pilot"),
    "config.wanted_size": lambda files: config.wanted_size(files["host.tfvars"]),
    "config.client_id": lambda files: [config.client_id("pilot", identity, side) for side in ("vault", "target")
                                       for identity in config.IDENTITIES if (identity, side) != ("mint", "target")],
    "resolve": lambda files: resolve.resolve("pilot"),
    "vault backend": lambda files: plan.init(".", "tailnet", "pilot", "vault"),
    "host backend": lambda files: plan.init(".", "host-pilot", "pilot", "target"),
    "plan.trust_inputs": lambda files: plan.trust_inputs(files["instance.tfvars"]),
    "plan.tailnet_variables": lambda files: plan.tailnet_variables(),
    "deploy.install_settings": lambda files: deploy.install_settings("pilot", files["host.tfvars"]),
    "deploy headroom": lambda files: deploy._positive(ops.setting("pilot", "headroom")),
    "deploy not_before": lambda files: timeguard.instant(files["instance.tfvars"].get("not_before", NOW)),
    "shutdown window": lambda files: timeguard.instance_window(ops.setting("pilot", "shutdown_time"), ops.setting("pilot", "timezone"), now=NOW),
    "ph-cost-guard": lambda files: ops.cost_settings("pilot", NOW),
    "daily_run_hours": lambda files: ops.configured("pilot", "daily_run_hours", 14),
    "backup_runtime_threshold_hours": lambda files: ops.configured("pilot", "backup_runtime_threshold_hours", 24),
    "decommission_after_days": lambda files: ops.configured("pilot", "decommission_after_days", 7),
    "ph-move window": lambda files: move._backup_window("pilot"),
    "ph-move hostname": hostname,
    "ph-move drill size": drill_size,
    "ph-host-monitor reaper": reap,
    "VM lookup": vm_name,
    "bootstrap.deallocator_role": deallocator,
    "alert-app.py": alert_ids,
    "push default": push_default,
    "age key": age,
}
REFUSALS = (ValueError, KeyError, TypeError, AttributeError, SystemExit, bootstrap.Refusal, context.WorkflowError)


class TerraformReader:
    """The real variable blocks of the stacks, planned with the variables that the workflows hand to Terraform."""

    def __init__(self, root):
        self.root = Path(root)
        for name in ("host", "trust"):
            shutil.copytree(TERRAFORM / "modules" / name, self.root / "modules" / name,
                            ignore=lambda directory, names, name=name: set(names) & {"main.tf", "outputs.tf", "storage.tf", "versions.tf"})
        for name in ("host", "trust", "tailnet"):
            stack = self.root / "stacks" / name
            stack.mkdir(parents=True)
            shutil.copyfile(TERRAFORM / "stacks" / name / "variables.tf", stack / "variables.tf")
            if name != "tailnet":
                block = (TERRAFORM / "stacks" / name / "main.tf").read_text().split("\n}\n", 1)[0] + "\n}\n"
                text = re.sub(r"(?m)^  providers .*\n", "", block)
                if name == "trust":  # modules/trust/storage.tf compares the date the same way.
                    text += 'output "retention" { value = timecmp(var.pilot_end_date, "2026-12-01T00:00:00Z") }\n'
                (stack / "main.tf").write_text(text)
            self.run(stack, "init", "-backend=false")

    def run(self, stack, *args):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("TF_")}
        return subprocess.run(["terraform", args[0], "-input=false", "-no-color", *args[1:]], cwd=stack, text=True, capture_output=True,
                              env=environment | {"CHECKPOINT_DISABLE": "1"}, check=args[0] == "init")

    def refusal(self, name, values):
        """None when Terraform accepts the values, else its message."""
        with tempfile.NamedTemporaryFile("w", suffix=".tfvars.json", dir=self.root, delete=False) as stream:
            json.dump(values, stream)
        result = self.run(self.root / "stacks" / name, "plan", "-lock=false", "-var-file=" + stream.name)
        return None if result.returncode == 0 else " ".join(re.sub("[\u2500-\u257f]", " ", result.stderr).split())


def terraform_values(name, files):
    if name == "host":
        return files["host.tfvars"] | WORKFLOW_INPUTS
    if name == "trust":
        return plan.trust_variables(files["instance.tfvars"])
    with reading(files):
        return plan.tailnet_variables() | {"policy": "{}", "settings": {}}


def changed(files, name, path, value):
    files = copy.deepcopy(files)
    *parents, last = path.split("/")
    place = files[name]
    for key in parents:
        place = place[key]
    if value is ABSENT:
        del place[last]
    else:
        place[last] = value
    return files


# (file, path of the key, bad value, the reader that refuses it). "tf:<stack>" is Terraform; the text after a second
# colon must be in its message.
REF = "agenticcodingops/software-factory/.github/workflows/"
BAD = [("instance.tfvars", *case) for case in (
    ("prefix", "Example", "tf:trust:Prefix"), ("prefix", "a" * 18, "tf:trust:Prefix"),
    ("pilot_end_date", "2027-06-30", "ph-ops retention"), ("pilot_end_date", "2027-06-30T00:00:00", "pilot closure"),
    ("pilot_end_date", "2027-13-30T00:00:00Z", "tf:trust:timecmp"), ("pilot_end_date", "2027-06-30", "tf:trust:timecmp"),
    ("monthly_credit", "150", "ph-cost-guard"), ("monthly_credit", 0, "ph-cost-guard"), ("monthly_credit", True, "ph-cost-guard"),
    ("headroom", 0, "deploy headroom"), ("headroom", "20", "deploy headroom"), ("pilot_monthly_cap", -1, "ph-cost-guard"),
    ("billing_period_start_day", 0, "ph-cost-guard"), ("billing_period_start_day", 29, "ph-cost-guard"),
    ("billing_period_start_day", "1", "ph-cost-guard"), ("override_cost", "no", "ph-cost-guard"),
    ("daily_run_hours", 0, "daily_run_hours"), ("daily_run_hours", "8", "daily_run_hours"),
    ("backup_runtime_threshold_hours", "24", "backup_runtime_threshold_hours"), ("decommission_after_days", -1, "decommission_after_days"),
    ("pre_stop_backup_window_minutes", 5, "ph-move window"), ("pre_stop_backup_window_minutes", "15", "ph-move window"),
    ("approval_hold_minutes", 14, "ph-host-monitor reaper"), ("approval_hold_minutes", 241, "ph-host-monitor reaper"),
    ("approval_hold_minutes", 60.5, "ph-host-monitor reaper"),
    ("shutdown_time", "22:00", "shutdown window"), ("shutdown_time", "2400", "shutdown window"), ("shutdown_time", 2200, "shutdown window"),
    ("timezone", "Europe/../UTC", "shutdown window"), ("not_before", "2027-01-01", "deploy not_before"),
    ("fixture_repository", "owner/fixture-repository", "deploy.install_settings"), ("fixture_repository", "fixture", "deploy.install_settings"),
    ("fixture_repository", "example/..", "deploy.install_settings"), ("hermes_model", "", "deploy.install_settings"),
    ("hermes_provider", "azure-foundry", "deploy.install_settings"), ("hermes_provider", None, "deploy.install_settings"),
    ("hermes_azure_resource", "example-ai", "deploy.install_settings"),  # without hermes_provider
    ("mode", "Baseline", "plan.tailnet_variables"), ("hardening_applied", "true", "plan.tailnet_variables"),
    ("tailnet_operator_login", "octocat", "plan.tailnet_variables"), ("isolation_destinations", [], "plan.tailnet_variables"),
    ("isolation_destinations", [22], "plan.tailnet_variables"), ("non_operator_login", 5, "plan.tailnet_variables"),
    ("non_operator_login", "someone", "tf:tailnet:non-operator login"),
    ("tailnet_hostname", "agents", "ph-move hostname"), ("tailnet_domain", "sample.ts" + ".net", "ph-move hostname"),
    ("default_target", "Pilot", "push default"), ("drill_target", "Drill", "bootstrap drill target"),
    ("custody", "azure", "tf:trust:Custody"), ("vault_mode", "shared", "bootstrap --vault-mode"),
    ("workflow_refs/other", {}, "tf:trust:Rejected identity"),
    ("workflow_refs/other", {"a": REF + "ph-plan.yml@" + SHA}, "bootstrap.credential_entries"),
    ("workflow_refs/plan/1a", REF + "ph-plan.yml@" + SHA, "bootstrap.credential_entries"),
    ("workflow_refs/plan/a", REF + "ph-plan.yml@v1.0.0", "bootstrap.credential_entries"),
    ("workflow_refs/plan/a", REF + "ph-deploy.yml@" + SHA, "bootstrap.credential_entries"),
    ("workflow_refs/plan", {f"a{n}": REF + "ph-plan.yml@" + format(n, "040x") for n in range(21)}, "tf:trust:Over 20 requested refs"),
    ("age_recipient", "age1short", "age key"), ("age_fingerprint", "0" * 63, "age key"),
    ("targets", [], "config.active_targets"), ("targets", {}, "tf:trust:Register at least one target"),
    ("targets/Pilot", {"subscription_resource_id": "/subscriptions/" + guid(1), "resource_group_name": "rg", "location": "uksouth"},
     "config.active_targets"),
    ("targets/pilot/subscription_resource_id", guid(1), "render-trust"), ("targets/pilot/location", ABSENT, "tf:trust:targets"),
    ("targets/pilot/rg_managed_by", "me", "tf:trust:RG ownership"),
    ("vault_subscription_id", "example", "vault backend"), ("vault_tenant_id", "", "vault backend"),
    ("host_deallocator_role_ids", ["Owner"], "tf:trust:role definition resource IDs"),
    ("container_retention_fallback", "maybe", "tf:trust:bool"), ("backup_writers_enabled", "false", "bootstrap.backup_writers_enabled"),
    ("vault_move/state", "done", "config.vault_move"), ("vault_move/barrier_probe_limit_hours", 25, "config.vault_move"),
    ("vault_move/barrier_probe_limit_hours", ABSENT, "config.vault_move"), ("vault_move/old_trust_destroyed", "no", "config.vault_move"),
    ("vault_move/note", "x", "config.vault_move"), ("vault_move/destination/container", "other", "config.vault_move"),
    ("vault_move/destination/account", "Example", "config.vault_move"), ("vault_move/destination/tenant_id", "example", "config.vault_move"),
    ("vault_move/destination/note", "x", "config.vault_move"), ("vault_move/destination/client_ids/mint", ABSENT, "config.vault_move"),
    *((key, ABSENT, "plan.trust_inputs") for key in sorted(plan.TRUST_REQUIRED - {"targets"})),
    *((key, ABSENT, "plan.tailnet_variables") for key in ("tailnet_operator_login", "non_operator_login", "isolation_destinations", "mode",
                                                         "hardening_applied")))]
BAD += [("target", *case) for case in (
    ("subscription_resource_id", guid(1), "config.host"), ("resource_group_name", "rg-example.", "config.host"),
    ("resource_group_name", "r" * 91, "config.host"), ("resource_group_name", "rg-(example)", "config.host"),
    ("location", "UK South", "config.host"), ("tenant", "example", "host backend"),
    ("status", "Active", "resolve"), ("status", ABSENT, "resolve"), ("client_ids/vault/mint", ABSENT, "config.client_id"),
    ("client_ids/target/plan", "example", "config.client_id"), ("client_ids", ABSENT, "config.client_id"),
    ("tenant", ABSENT, "host backend"), ("location", ABSENT, "config.host"))]
BAD += [("host.tfvars", *case) for case in (
    *((key, ABSENT, "tf:host:" + key) for key in SCHEMAS["host.tfvars"]["required"]),
    ("ssh_public_key", "-----BEGIN OPENSSH", "tf:host:public SSH key"), ("rg_managed_by", "me", "tf:host:rg_managed_by"),
    ("alert_application/object_id", ABSENT, "tf:host:object_id"), ("alert_application", "app", "tf:host:alert_application"),
    ("apps", [], "tf:host:Select paperclip"), ("apps", ["codex"], "tf:host:Select paperclip"), ("apps", "hermes", "deploy.install_settings"),
    ("shutdown_time", "22:00", "tf:host:Shutdown must be"), ("backup_time", "2560", "tf:host:Shutdown must be"),
    ("shutdown_time", "2400", "deploy.install_settings"), ("timezone", "Europe/Lodnon", "tf:host:timezone must be"),
    ("tags", {"expires": "never"}, "tf:host:Protocol tags"), ("tags", {"team": ["a"]}, "tf:host:tags"),
    ("parked", "maybe", "tf:host:bool"), ("always_on", "maybe", "tf:host:bool"), ("budget_webhook", "maybe", "tf:host:bool"),
    ("alert_application", ABSENT, "tf:host:alert_application is required"), ("alert_application", None, "tf:host:alert_application is required"),
    ("billing_month_verified", 2, "tf:host:bool"), ("override_cost", "maybe", "tf:host:bool"),
    ("name", "pilot host", "VM lookup"), ("name", "", "VM lookup"), ("pilot_monthly_cap", 0, "ph-cost-guard"),
    ("deallocator_role_id", role("example"), "bootstrap.deallocator_role"), ("deallocator_role_id", guid(3), "bootstrap.deallocator_role"),
    ("tenant_id", "example.com", "alert-app.py"), ("alert_application/monitor_application_id", "Azure Monitor", "alert-app.py"),
    ("vm_size", "Standard_B4ps_v2", "tf:host:Basv2, Dasv5 or Easv5"), ("vm_size", "Standard_D4as_v6", "config.wanted_size"),
    ("allowed_vm_sizes", "Standard_B2as_v2", "config.wanted_size"), ("allowed_vm_sizes", [], "config.wanted_size"),
    ("allowed_vm_sizes", ["Standard_B2as_v2", "Standard_B4als_v2"], "config.wanted_size"),
    ("vm_size", "Standard B2", "ph-move drill size"), ("location", "UK South", "ph-move drill size"))]
BAD += [("bootstrap", *case) for case in (
    ("org", ABSENT, "bootstrap settings"), ("instance_repo", "", "bootstrap settings"), ("operator_login", ABSENT, "bootstrap settings"),
    ("source_repo", "../example", "bootstrap settings"), ("source_repo", "example", "bootstrap settings"),
    ("release_sha", "0" * 40, "bootstrap settings"), ("release_sha", "v1.0.0", "bootstrap settings"),
    ("backends", [], "vault backend"), ("backends/tailnet/key", ABSENT, "vault backend"), ("backends/tailnet/key", "", "vault backend"),
    ("backends/tailnet/access_key", "x", "vault backend"), ("backends/tailnet/container_name", "other", "vault backend"),
    ("backends/tailnet/tenant_id", "example", "vault backend"))]
GOOD = [
    ("instance.tfvars", "unknown_key", {"any": "value"}), ("instance.tfvars", "$schema", ABSENT), ("instance.tfvars", "vault_move", ABSENT),
    ("instance.tfvars", "vault_subscription_id", guid(8).upper()), ("instance.tfvars", "pilot_end_date", "2027-06-30T00:00:00.5+01:00"),
    ("instance.tfvars", "timezone", "UTC"), ("instance.tfvars", "daily_run_hours", 7.5), ("instance.tfvars", "approval_hold_minutes", 240),
    ("instance.tfvars", "non_operator_login", "hubot@github"), ("instance.tfvars", "default_target", "pilot"),
    ("instance.tfvars", "drill_target", "drill-2"), ("instance.tfvars", "not_before", "2027-01-01T00:00:00Z"),
    ("instance.tfvars", "workflow_refs", {}), ("instance.tfvars", "backup_writers_enabled", False),
    ("instance.tfvars", "override_cost", True), ("instance.tfvars", "vault_move/destination/account", "otherbackups"),
    ("instance.tfvars", "targets/pilot/rg_managed_by", ABSENT), ("instance.tfvars", "targets/pilot/note", "x"),
    ("target", "unknown_key", [1]), ("target", "tenant", guid(2)), ("target", "location", "westeurope"),
    ("host.tfvars", "unknown_key", 1), ("host.tfvars", "$schema", ABSENT), ("host.tfvars", "apps", ["hermes"]),
    ("host.tfvars", "apps", ["hermes", "paperclip"]), ("host.tfvars", "vm_size", "Standard_B4as_v2"),
    ("host.tfvars", "allowed_vm_sizes", ["Standard_B2as_v2", "Standard_B4as_v2"]),
    ("host.tfvars", "name", "Pilot_1.a"), ("host.tfvars", "tenant_id", guid(2).upper()), ("instance.tfvars", "pilot_monthly_cap", 40),
    ("instance.tfvars", "location", "UK South"),
    ("host.tfvars", "tags", {"team": "a"}), ("host.tfvars", "parked", True), ("host.tfvars", "always_on", True), ("host.tfvars", "always_on", False),
    ("host.tfvars", "budget_webhook", True), ("host.tfvars", "budget_webhook", False), ("host.tfvars", "alert_application/note", "x"),
    ("bootstrap", "unknown_key", True), ("bootstrap", "backends/tailnet/container_name", "tfstate"), ("bootstrap", "reviewer", ABSENT)]


def label(case):
    return f"{case[0]} {case[1]} " + ("absent" if case[2] is ABSENT else json.dumps(case[2])[:60])


class SchemaAgainstReadersTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.terraform = TerraformReader(directory.name)
        cls.files = examples()

    def errors(self, files):
        return [f"{name}: {error.json_path}: {error.message[:200]}" for name, value in files.items()
                for error in jsonschema.Draft7Validator(SCHEMAS[name]).iter_errors(value)]

    def plans(self, jobs):
        with ThreadPoolExecutor(4) as pool:
            return list(pool.map(lambda job: self.terraform.refusal(*job), jobs))

    def test_good_examples_pass_the_schemas_and_every_reader(self):
        worlds = [("the complete example", self.files)] + [(label(case), changed(self.files, *case)) for case in GOOD]
        jobs = []
        for name, files in worlds:
            with self.subTest(case=name):
                self.assertEqual(self.errors(files), [])
            for reader, read in READERS.items():
                with self.subTest(case=name, reader=reader), reading(files):
                    read(files)
            jobs += [(name, stack, terraform_values(stack, files)) for stack in ("host", "trust", "tailnet")]
        for (name, stack, _), refusal in zip(jobs, self.plans([job[1:] for job in jobs])):
            with self.subTest(case=name, stack=stack):
                self.assertIsNone(refusal)

    def test_a_host_without_the_budget_webhook_needs_no_application(self):
        files = changed(self.files, "host.tfvars", "alert_application", ABSENT)
        files["host.tfvars"]["budget_webhook"] = False
        self.assertEqual(self.errors(files), [])
        self.assertEqual(self.plans([("host", terraform_values("host", files))]), [None])
        for value in (True, "true"):
            with self.subTest(always_on=value):
                self.assertTrue(self.errors(changed(files, "host.tfvars", "always_on", value)))

    def test_bad_examples_fail_the_schema_and_the_named_reader(self):
        jobs = []
        for case in BAD:
            files = changed(self.files, *case[:3])
            with self.subTest(case=label(case), by="schema"):
                self.assertTrue(self.errors({case[0]: files[case[0]]}))
            if case[3].startswith("tf:"):
                _, stack, text = case[3].split(":", 2)
                jobs.append((case, stack, terraform_values(stack, files), text))
                continue
            with self.subTest(case=label(case), by=case[3]), reading(files), self.assertRaises(REFUSALS):
                READERS[case[3]](files)
        for (case, stack, _, text), refusal in zip(jobs, self.plans([job[1:3] for job in jobs])):
            with self.subTest(case=label(case), by="terraform " + stack):
                self.assertIn(text, refusal or "accepted")

    def test_each_key_of_a_pair_needs_the_other(self):
        pair = {"tailnet_hostname": "agents", "tailnet_domain": "sample.ts" + ".net"}
        files = dict(self.files, **{"instance.tfvars": self.files["instance.tfvars"] | pair})
        self.assertEqual(self.errors(files), [])
        with reading(files):
            hostname(files)
        for key, value in (("tailnet_hostname", "Agents"), ("tailnet_domain", "sample.example.com")):
            bad = changed(files, "instance.tfvars", key, value)
            with self.subTest(key=key), reading(bad):
                self.assertTrue(self.errors(bad))
                with self.assertRaises(REFUSALS):
                    hostname(bad)

    def test_the_providers_of_hermes(self):
        azure = changed(changed(self.files, "instance.tfvars", "hermes_provider", "azure-openai"),
                        "instance.tfvars", "hermes_azure_resource", "example-ai")
        for files in (azure, *(changed(self.files, "instance.tfvars", "hermes_provider", name) for name in ("openai", "anthropic"))):
            with self.subTest(provider=files["instance.tfvars"]["hermes_provider"]), reading(files):
                self.assertEqual(self.errors(files), [])
                READERS["deploy.install_settings"](files)
        for value in ("https://example-ai.openai.azure.com", "example-ai.openai.azure.com", "Example", "example-", ""):
            bad = changed(azure, "instance.tfvars", "hermes_azure_resource", value)
            with self.subTest(resource=value), reading(bad):
                self.assertTrue(self.errors(bad))
                with self.assertRaises(REFUSALS):
                    READERS["deploy.install_settings"](bad)

    def test_a_started_vault_move_needs_another_account(self):
        """A rule between two values: the schema takes both files, the reader takes one."""
        same = changed(self.files, "instance.tfvars", "vault_move/state", "switched")
        other = changed(same, "instance.tfvars", "vault_move/destination/account", "otherbackups")
        other = changed(other, "instance.tfvars", "vault_move/destination/staging_account", "otherstaging")
        self.assertEqual(self.errors(same) + self.errors(other), [])
        with reading(other):
            READERS["config.vault_move"](other)
        with reading(same), self.assertRaises(REFUSALS):
            READERS["config.vault_move"](same)

    def test_one_of_two_files_must_set_the_timezone_and_the_cap(self):
        """Terraform has a default, the workflows have none. A schema sees one file, so it says so in words."""
        for key, value, reader in (("timezone", "UTC", "shutdown window"), ("pilot_monthly_cap", 35, "ph-cost-guard")):
            neither = changed(self.files, "host.tfvars", key, ABSENT)
            instance = changed(neither, "instance.tfvars", key, value)
            with self.subTest(key=key):
                self.assertEqual(self.errors(neither) + self.errors(instance), [])
                with reading(instance):
                    READERS[reader](instance)
                with reading(neither), self.assertRaises(REFUSALS):
                    READERS[reader](neither)
                self.assertIn("refuses when both files leave it out", SCHEMAS["host.tfvars"]["properties"][key]["description"])

    def test_a_placeholder_that_was_not_replaced_is_marked(self):
        """The likely mistake with a copied example. Azure or Terraform refuses these values only later."""
        def placeholders(value, path=()):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield from placeholders(item, (*path, key))
            elif "<" in str(value):
                yield "/".join(path), value
        found = [(name, *item) for name, heading, source in (("instance.tfvars", "### A5.", GUIDE), ("instance.tfvars", REFS_EXAMPLE, BY_HAND),
                                                             ("host.tfvars", HOST_EXAMPLE, BY_HAND))
                 for item in placeholders(guide_json(heading, fill=False, source=source))]
        self.assertGreater(len(found), 18)
        for case in found:
            with self.subTest(case=label(case)):
                self.assertTrue(self.errors({case[0]: changed(self.files, *case)[case[0]]}))

    def test_files_that_bootstrap_writes_at_other_stages(self):
        template = json.loads((TEMPLATE / "config/instance.tfvars.json").read_text())
        removed = {"status": "removed", "tenant": guid(2), "client_ids": self.files["target"]["client_ids"]}
        drill = self.files["target"] | {"is_drill": True, "rg_managed_by": "trust", "role_home_target": "pilot"}
        new = {key: self.files["bootstrap"][key] for key in ("org", "instance_repo", "operator_login", "source_repo", "release_sha")}
        for case, files in (("init", {"instance.tfvars": template, "bootstrap": new}),
                            ("guide step A5", {"instance.tfvars": template | guide_json("### A5.")}),
                            ("trust --remove-target", {"target": removed}), ("target --drill", {"target": drill})):
            with self.subTest(case=case):
                self.assertEqual(self.errors(files), [])
        for status in ("fenced", "decommissioning", "decommissioned"):
            with self.subTest(status=status):
                self.assertEqual(self.errors({"target": self.files["target"] | {"status": status}}), [])


class SettingsTests(unittest.TestCase):
    """`sf-bootstrap.sh settings` writes the same values as a person who follows "Settings by hand"."""

    def test_settings_writes_what_the_examples_by_hand_say(self):
        files = examples()
        fresh = json.loads((TEMPLATE / "config/instance.tfvars.json").read_text()) | guide_json("### A5.")
        alone = ("ssh_public_key", "operator_email", "alert_application", "pilot_monthly_cap", "timezone")
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)

            def put(name, value):
                (home / name).parent.mkdir(parents=True, exist_ok=True)
                (home / name).write_text(json.dumps(value))

            def settings(*options):
                app = bootstrap.Bootstrap(bootstrap.parser().parse_args(["settings", "--apply", "--instance-dir", directory, *options]))
                posted = []

                def gh(path, method="GET", body=None):
                    posted.extend([body] if body else [])
                    return posted[0] if path.endswith("/SF_RECEIPT_ACCOUNT") else {"variables": [], "total_count": 0}
                output = io.StringIO()
                with mock.patch.object(app, "gh", gh), contextlib.redirect_stdout(output), \
                        mock.patch.object(bootstrap, "_utcnow", return_value=datetime(2027, 1, 20, 9, tzinfo=timezone.utc)):
                    app.settings()
                return posted, output.getvalue()
            put("bootstrap.json", files["bootstrap"])
            put("config/instance.tfvars.json", fresh)
            settings("--vault-subscription", guid(8), "--subscription", guid(1))
            self.assertEqual(json.loads((home / "config/instance.tfvars.json").read_text()), fresh | guide_json(REFS_EXAMPLE, source=BY_HAND))
            self.assertEqual(json.loads((home / "cost-query.json").read_text()), guide_json(COST_EXAMPLE, source=BY_HAND))
            put("config/instance.tfvars.json", files["instance.tfvars"])
            put("config/targets/pilot.json", files["instance.tfvars"]["targets"]["pilot"] | {"status": "active", "tenant": guid(2)})
            put(bootstrap.TRUST_DEALLOCATOR_ROLES, {"examplestate": {"deallocator_role_id": role(guid(1))}})
            posted, output = settings("--target", "pilot")
            host = json.loads((home / "config/host-pilot.tfvars.json").read_text())
            self.assertEqual(host, {key: value for key, value in files["host.tfvars"].items() if key not in alone})
            self.assertEqual(sorted(re.findall(r"^FILL IN config/host-pilot.tfvars.json: (\w+): ", output, re.M)), sorted(alone))
            self.assertEqual(posted, [{"name": "SF_RECEIPT_ACCOUNT", "value": "examplebackups"}])


class SchemaSourceTests(unittest.TestCase):
    """Values that the schemas copy from the code or from Terraform."""

    def test_schemas_are_draft_7_and_ascii(self):
        self.assertEqual(sorted(SCHEMAS), sorted(PATHS))
        for name, schema in SCHEMAS.items():
            with self.subTest(schema=name):
                self.assertEqual(schema["$schema"], "http://json-schema.org/draft-07/schema#")
                jsonschema.Draft7Validator.check_schema(schema)
                self.assertIn("$schema", schema["properties"])

    def test_host_schema_lists_the_variables_of_the_host_stack(self):
        text = (TERRAFORM / "stacks/host/variables.tf").read_text()
        blocks = dict(re.findall(r'(?ms)^variable "(\w+)" \{\n(.*?)^\}', text))
        schema = SCHEMAS["host.tfvars"]
        listed = set(schema["properties"]) - {"$schema"}
        self.assertLessEqual(bootstrap.HOST_SETTINGS, listed)  # only the workflows read these
        self.assertEqual(listed - bootstrap.HOST_SETTINGS, set(blocks) - set(WORKFLOW_INPUTS))
        self.assertLessEqual(listed - bootstrap.HOST_SETTINGS, bootstrap.HOST_VARIABLES)
        kinds = {"string": "string", "number": "number", "bool": "boolean", "set(string)": "array", "map(string)": "object"}
        for name, block in blocks.items():
            if name in WORKFLOW_INPUTS:
                continue
            with self.subTest(variable=name):
                kind = re.search(r"(?m)^  type\s*= (.*)$", block)[1]
                kind = "object" if kind.startswith("object(") else kinds[kind]
                default = re.search(r"(?m)^  default\s*= (.*)$", block)
                self.assertEqual(name in schema["required"], default is None)
                expected = [kind, "null"] if default and default[1] == "null" else kind
                self.assertEqual(schema["properties"][name]["type"], expected)
                if default:
                    self.assertEqual(schema["properties"][name]["default"], json.loads(default[1]))
        zones = json.loads((TERRAFORM / "modules/host/windows-zones.json").read_text())
        self.assertEqual(schema["properties"]["timezone"]["enum"], sorted(zones))

    def test_every_place_allows_the_same_vm_sizes(self):
        keys = SCHEMAS["host.tfvars"]["properties"]
        self.assertEqual({keys["vm_size"]["pattern"], keys["allowed_vm_sizes"]["items"]["pattern"]}, {config.VM_SIZE})
        for place in ("modules/host", "stacks/host"):
            block = re.search(r'(?ms)^variable "vm_size" \{\n(.*?)^\}', (TERRAFORM / place / "variables.tf").read_text())[1]
            with self.subTest(place=place):
                self.assertEqual(re.findall(r'var\.vm_size == null \|\| can\(regex\("(.*)", var\.vm_size\)\)$', block, re.M), [config.VM_SIZE])
        for size, allowed in (("Standard_B2as_v2", True), ("Standard_D96as_v5", True), ("Standard_E20as_v5", True), ("Standard_D20as_v5", False),
                              ("Standard_B4als_v2", False), ("Standard_B2ats_v2", False), ("Standard_B4ps_v2", False), ("Standard_B4s_v2", False),
                              ("Standard_D4ads_v5", False), ("Standard_D4as_v6", False), ("Standard_E4-2as_v5", False),
                              ("Standard_E112ias_v5", False), ("standard_b4as_v2", False), ("Standard_B4as_v2 ", False)):
            with self.subTest(size=size):
                self.assertEqual(re.search(config.VM_SIZE, size) is not None, allowed)

    def test_instance_schema_copies_the_code(self):
        schema = SCHEMAS["instance.tfvars"]
        keys = schema["properties"]
        self.assertLessEqual(plan.TRUST_KEYS, set(keys))
        self.assertLessEqual(plan.TRUST_REQUIRED - {"targets"}, set(schema["dependencies"]["targets"]))
        for key, flag in (("fixture_repository", "--fixture-repository"), ("hermes_model", "--hermes-model"), ("timezone", "--timezone")):
            self.assertEqual(keys[key]["pattern"], "^" + runcmd.INSTALL_SETTINGS[flag] + "$")
        self.assertEqual("|".join(keys["hermes_provider"]["enum"]), runcmd.INSTALL_PROVIDER_SETTINGS["--hermes-provider"])
        self.assertEqual(keys["hermes_azure_resource"]["pattern"],
                         "^" + runcmd.INSTALL_PROVIDER_SETTINGS["--hermes-azure-resource"] + "$")
        allowed = json.loads((TERRAFORM / "modules/trust/federation-allowlist.json").read_text())["identities"]
        self.assertEqual(set(keys["workflow_refs"]["properties"]), set(allowed))
        for identity, files in allowed.items():
            pattern = keys["workflow_refs"]["properties"][identity]["additionalProperties"]["pattern"]
            self.assertIn("/(?:" + "|".join(name.replace(".", r"\.") for name in sorted(files)) + ")@", pattern)
        variables = (TERRAFORM / "stacks/trust/variables.tf").read_text()
        for key in ("custody", "container_retention_fallback", "backup_writers_enabled"):
            default = re.search(r'(?ms)^variable "' + key + r'" \{\n.*?^  default\s*= (.*?)$', variables)[1]
            self.assertEqual(keys[key]["default"], json.loads(default))
        # `trust` checks this name between Azure calls, so the test compares the pattern instead of running it.
        self.assertIn('re.fullmatch(r"' + keys["state_account_name"]["pattern"].strip("^$") + '", state)',
                      (TOOLS.parent / "bootstrap/bootstrap.py").read_text())

    def test_every_setting_and_default_the_workflows_read_is_in_the_instance_schema(self):
        keys, found = SCHEMAS["instance.tfvars"]["properties"], {}
        for path in sorted((TOOLS / "sfwf").glob("*.py")):
            for call, key, default in re.findall(r'\b(setting|configured)\([\w.]+, "(\w+)"(?:, (?:default=)?([^)]+))?\)', path.read_text()):
                found.setdefault(key, set()).add(default if call == "configured" or key == "approval_hold_minutes" else "")
        self.assertGreater(len(found), 8)
        self.assertLessEqual(set(found), set(keys))
        for key, defaults in found.items():
            defaults = {json.loads(value) for value in defaults if value}
            if key != "daily_run_hours" and defaults:  # 14 is its upper limit, not a value to suggest
                with self.subTest(key=key):
                    self.assertEqual({keys[key]["default"]}, defaults)


class EditorTests(unittest.TestCase):
    def test_an_editor_finds_the_schema_of_every_file(self):
        associations = json.loads((TEMPLATE / ".vscode/settings.json").read_text())["json.schemas"]
        self.assertEqual({tuple(entry["fileMatch"]): entry["url"] for entry in associations},
                         {("/" + PATHS[name].replace("pilot", "*"),): f"./schemas/{name}.schema.json" for name in SCHEMAS})
        files = examples()
        for name in ("instance.tfvars", "host.tfvars"):
            with self.subTest(file=name):
                self.assertEqual((TEMPLATE / "config" / files[name]["$schema"]).resolve(), TEMPLATE / f"schemas/{name}.schema.json")

    def test_no_reader_passes_the_schema_key_on(self):
        instance = examples()["instance.tfvars"]
        self.assertNotIn("$schema", plan.trust_inputs(instance))
        self.assertNotIn("$schema", bootstrap.Bootstrap.trust_vars(None, instance))
        self.assertNotIn("$schema", bootstrap.HOST_VARIABLES)


class InstallGuideTests(unittest.TestCase):
    """The install guide quotes the texts that the operator sees, and gives examples that this product accepts."""

    PLAIN = " ".join(GUIDE.split())

    def test_the_guide_quotes_the_messages_of_bootstrap(self):
        texts = []
        for node in ast.walk(ast.parse((TOOLS.parent / "bootstrap/bootstrap.py").read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                texts.append(node.value)
            elif isinstance(node, ast.JoinedStr):  # {...} stands for each value that the code fills in
                texts.append("".join(part.value if isinstance(part, ast.Constant) else "{...}" for part in node.values))
        for quote in (" is not valid JSON: line ", 'twice. ', "Azure cannot give you the name ", ": it is already taken. ",
                      "DRY-RUN: register the providers, then refuse if a storage account name or the key vault name is already taken in Azure",
                      "Terraform works now and prints nothing. This can take several minutes. Do not stop it and do not close this window",
                      "INTERRUPTED: Terraform saves its state and releases the lock now.",
                      "The Terraform state ", "Another run uses it now, or an earlier run was cut off. ", "Terraform could not save the state of the ",
                      " is the only copy of what Terraform has just created. ", "The recovery folder of the private directory holds an errored.tfstate file: ",
                      "Unfinished assignment ledger: run cleanup --apply before resuming", "Unrestored storage locks: run cleanup --apply before resuming",
                      " operation failed (diagnostics withheld; may contain secrets)", "A new Azure role does not work yet",
                      "Azure gave no forecast", "Azure refused the forecast request", "Nothing was written, because a value that is there differs ", "Harmless probe did not wait for both reviewer gates"):
            with self.subTest(quote=quote):
                self.assertIn(quote, self.PLAIN)
                self.assertTrue(any(quote in text for text in texts))

    def test_the_guide_quotes_the_alert_for_a_missing_forecast(self):
        self.assertIn("`" + str(ops.NoForecast()).split(". ")[0] + ". ...`", self.PLAIN)

    def test_the_replacement_for_the_allow_all_rule_passes_policy_lint(self):
        rules = [json.loads(rule) for rule in re.findall(r'\{"src": \["(?:autogroup:member|<tailnet-login>)"\], "dst".*?\}', self.PLAIN) if '"ip"' in rule]
        self.assertEqual(sorted(rule["src"][0] for rule in rules), ["<tailnet-login>", "autogroup:member"])
        for rule in rules:
            rule["src"] = [name.replace("<tailnet-login>", "operator@example.com") for name in rule["src"]]
        self.assertEqual(policy.findings({"grants": rules}, "operator@example.com"), [])

    def test_the_tools_are_ready_before_the_steps_that_need_them(self):
        """`gh release verify` is in the help from 2.81 on, and a new WSL has no Git identity."""
        row = next(line for line in GUIDE.splitlines() if line.startswith("| GitHub CLI"))
        self.assertRegex(row, r"\| 2\.(?:8[1-9]|9\d|\d{3,}) or later, from \[[^]]+\]\(https://github\.com/cli/cli/")
        self.assertIn("git config --global user.email", GUIDE.split("git commit", 1)[0])


if __name__ == "__main__":
    unittest.main()
