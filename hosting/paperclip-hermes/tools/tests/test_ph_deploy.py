"""ph-deploy: guards, upgrade, resume, rollback, finalize and first install (brief 7.A).

The world (fixtures/deploy/world.py) fakes Azure, GitHub, the Terraform CLI, run
command, nmap and the clock; the real sfwf code runs above it, including the
merged plan-guard.py on every saved plan. Nothing leaves the process.
"""

import copy
import ast
import contextlib
from datetime import datetime, timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
FIXTURES = TOOLS / "tests" / "fixtures" / "deploy"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(FIXTURES))

from sfwf import alerts, config, context, plan  # noqa: E402
import child  # noqa: E402
import workflow_policy as policy  # noqa: E402

# The base has no deploy module. Guarded so each named test reports its own failure there and
# the plan-guard regression guard (A.20) still runs; after this PR the imports always succeed.
try:
    from sfwf import deploy, handoff  # noqa: E402
    import world as w  # noqa: E402
    World = w.DeployWorld
except ImportError:
    deploy = handoff = w = None

    class World:
        def setup_world(self):
            raise ImportError("sfwf.deploy is not on this tree")

WORKFLOW = ROOT / ".github" / "workflows" / "ph-deploy.yml"
IP = "203.0.113.10"  # world.IP
SCAN_TOP = ("/usr/bin/nmap", "-Pn", "-sT", "--top-ports", "1000", "-oX", "-", IP)
SCAN_LISTED = ("/usr/bin/nmap", "-Pn", "-sT", "-p", "22,443,9443", "-oX", "-", IP)


def load_cli():
    spec = importlib.util.spec_from_file_location("ph_deploy_cli", TOOLS / "sf-workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def workflow():
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


class DeployTestCase(World, unittest.TestCase):
    def setUp(self):
        self.setup_world()
        self.addCleanup(self.check_notifications)

    def check_notifications(self):
        self.assertNotIn("alert-invalid", self.names())

    def fresh(self):
        """A new world inside one test (for subTests)."""
        self.setup_world()

    def first_install_world(self):
        self.vm_present, self.in_state, self.tags, self.records = False, False, {}, {}
        self.kit = {"last-op": None, "last-backup": None, "service-op": None}
        self.agent_current, self.data_disk = None, "formatted"

    def refused(self, error, reason):
        self.assertIsInstance(error, context.WorkflowError, self.log)
        self.assertEqual(deploy.reason_of(error), reason, (str(error), self.log))

    def ok(self, error):
        self.assertIsNone(error, (str(error), self.log))

    def at(self, kind, *prefix, start=0):
        """Index of the first log entry of kind whose fields start with prefix."""
        def match(entry):
            if entry[0] != kind:
                return False
            if kind == "command":
                return entry[1][:len(prefix)] == prefix
            return tuple(entry[1:1 + len(prefix)]) == prefix
        position = self.index(match, start)
        self.assertNotEqual(position, -1, (kind, prefix, self.log))
        return position

    def absent(self, kind, *prefix):
        def match(entry):
            if entry[0] != kind:
                return False
            if kind == "command":
                return entry[1][:len(prefix)] == prefix
            return tuple(entry[1:1 + len(prefix)]) == prefix
        self.assertEqual(self.index(match), -1, (kind, prefix, self.log))

    def approved_writes(self):
        return [values for values in self.protocol_writes() if "sf-approved-sha" in values]

    def manifests(self):
        return [line.split("=", 1)[1] for line in self.stdout.splitlines() if line.startswith("SF_HANDOFF_MANIFEST=")]

    def maintenance_cleared(self):
        self.assertIn("maintenance cleared (60-second lapse)", self.stdout)
        self.assertIn("sf-maintenance-until", self.tag_writes()[-1])
        self.assert_lapse()

    def new_run(self, run="201"):
        os.environ["GITHUB_RUN_ID"] = run
        self.hooks.clear()
        self.failing.clear()

    def interrupt_on(self, name):
        def stop():
            self.hooks.pop(name, None)
            raise KeyboardInterrupt()
        self.hooks[name] = stop

    def pending(self, **tags):
        self.kit["last-op"] = w.journal("healthy-awaiting-handoff", candidate=w.NEW, previous=w.OLD)
        self.agent_current = w.NEW
        self.tags.update(tags)

    def until(self, hours):
        return (self.now + timedelta(hours=hours)).isoformat()

    def without_address(self, old=None, *, fails=False):
        """The server has no address tag, or an old one. fails: Azure refuses the write of this tag only."""
        self.tags.pop("sf-public-ip", None)
        self.tags.update({"sf-public-ip": old} if old else {})

        def refuse():
            if "sf-public-ip" in self.pending_tags:
                raise context.WorkflowError("azure-error")
        if fails:
            self.hooks["tags"] = refuse

    def address_writes(self):
        return [i for i, e in enumerate(self.log) if e[0] == "tags" and "sf-public-ip" in e[1]]


class InitSettingsTests(unittest.TestCase):
    """Issue 229: a refusal of deploy._init names the file and the setting that is wrong, and shows no value."""

    caller, identity = staticmethod(deploy._init), "deploy"
    BAD = "11111111-2222-3333-4444-5555555555zz"
    INSTANCE, TARGET_FILE = "config/instance.tfvars.json", "config/targets/pilot.json"

    def init(self, name, side, change=None):
        ids = {key: "00000000-0000-4000-8000-00000000000" + digit
               for key, digit in (("vault", "1"), ("vault_tenant", "2"), ("target", "3"), ("target_tenant", "4"))}

        def backend(owner):
            return {"storage_account_name": "examplestate", "resource_group_name": "rg-example-vault", "subscription_id": ids[owner],
                    "tenant_id": ids[owner + "_tenant"], "key": "example.tfstate"}
        files = {"bootstrap.json": {"backends": {"tailnet": backend("vault"), "host-pilot": backend("target")}},
                 self.INSTANCE: {"vault_subscription_id": ids["vault"], "vault_tenant_id": ids["vault_tenant"]},
                 self.TARGET_FILE: {"subscription_resource_id": "/subscriptions/" + ids["target"], "resource_group_name": "rg-example",
                                    "location": "uksouth", "tenant": ids["target_tenant"]}}
        if change:
            change(files)

        def load(path):
            if path not in files:
                raise config.ConfigMissing("configuration absent: " + path)
            return copy.deepcopy(files[path])
        with mock.patch.object(config, "load", load), mock.patch.object(deploy.terraform, "tf") as tf:
            try:
                self.caller("stack", name, "pilot", side)
            except context.WorkflowError as exc:
                tf.assert_not_called()
                for value in (*ids.values(), self.BAD, "wrong-value"):
                    self.assertNotIn(value, str(exc))
                return str(exc)
            tf.assert_called_once()
            self.assertEqual({key: tf.call_args.kwargs[key] for key in ("target", "identity", "side")},
                             {"target": "pilot", "identity": self.identity, "side": side})
            return None

    def test_a_refusal_names_the_file_and_the_setting(self):
        def put(path, key, value):
            return lambda files: files[path].update({key: value})

        def entry(name, key, value):
            return lambda files: files["bootstrap.json"]["backends"][name].update({key: value})
        for name, side in (("tailnet", "vault"), ("host-pilot", "target")):
            backend = "backends." + name
            own = {"vault": [(self.INSTANCE, "vault_subscription_id", ""), (self.INSTANCE, "vault_subscription_id", self.BAD),
                             (self.INSTANCE, "vault_tenant_id", None), (self.INSTANCE, "vault_tenant_id", self.BAD)],
                   "target": [(self.TARGET_FILE, "subscription_resource_id", "/subscriptions/" + self.BAD),
                              (self.TARGET_FILE, "subscription_resource_id", "/subscriptions/" + "-" * 36),
                              (self.TARGET_FILE, "resource_group_name", "wrong-value("), (self.TARGET_FILE, "location", "wrong-value"),
                              (self.TARGET_FILE, "tenant", None), (self.TARGET_FILE, "tenant", self.BAD)]}[side]
            cases = [(put(*case), case[1] + (" required" if case[2] in ("", None) and case[1] != "tenant" else ""), case[0]) for case in own]
            cases += [(entry(name, key, ""), f"{backend}.{key}", "bootstrap.json")
                      for key in ("storage_account_name", "resource_group_name", "subscription_id", "tenant_id", "key")]
            cases += [(entry(name, key, self.BAD), f"{backend}.{key}", "bootstrap.json") for key in ("subscription_id", "tenant_id")]
            cases += [(entry(name, "container_name", "wrong-value"), backend + ".container_name", "bootstrap.json"),
                      (entry(name, "wrong-value", "x"), backend, "bootstrap.json must have only"),
                      (lambda files, name=name: files["bootstrap.json"]["backends"].update({name: "wrong-value"}), backend, "bootstrap.json")]
            self.assertIsNone(self.init(name, side))
            for number, (change, setting, file) in enumerate(cases):
                with self.subTest(backend=name, case=number, setting=setting):
                    text = self.init(name, side, change)
                    self.assertTrue(text.startswith("instance-setting-missing: " + setting), text)
                    self.assertIn(" in " + file, text)

    def test_two_files_that_differ_are_both_named(self):
        other = "00000000-0000-4000-8000-00000000000" + "9"
        for name, side, key, setting, path in (
                ("tailnet", "vault", "subscription_id", "vault_subscription_id", self.INSTANCE),
                ("tailnet", "vault", "tenant_id", "vault_tenant_id", self.INSTANCE),
                ("host-pilot", "target", "subscription_id", "subscription_resource_id", self.TARGET_FILE),
                ("host-pilot", "target", "tenant_id", "tenant", self.TARGET_FILE)):
            with self.subTest(backend=name, key=key):
                text = self.init(name, side, lambda files: files["bootstrap.json"]["backends"][name].update({key: other}))
                self.assertEqual(text, f"instance-setting-missing: backends.{name}.{key} in bootstrap.json and {setting} in {path} are different")
                self.assertNotIn(other, text)

    def test_a_missing_file_or_backend(self):
        self.assertEqual(self.init("host-pilot", "target", lambda files: files["bootstrap.json"]["backends"].pop("host-pilot")),
                         "instance-setting-missing: backends.host-pilot")
        self.assertEqual(self.init("tailnet", "vault", lambda files: files.pop("bootstrap.json")), "instance-setting-missing: backends.tailnet")
        for name, side in (("tailnet", "vault"), ("host-pilot", "target")):
            with self.subTest(backend=name):
                self.assertEqual(self.init(name, side, lambda files: files.pop(self.TARGET_FILE)),
                                 "instance-setting-missing: configuration absent: " + self.TARGET_FILE)


class PlanInitSettingsTests(InitSettingsTests):
    """Issue 249: plan.init, which ph-plan runs first, gives the same texts."""

    caller, identity = staticmethod(plan.init), "plan"


class GuardTests(DeployTestCase):
    def delete_plan(self, actions=("delete",)):
        data = json.loads((FIXTURES / "plan-resume-existing-vm.json").read_text())
        change = data["resource_changes"][0]["change"]
        change["actions"] = list(actions)
        if actions == ("delete",):
            change["after"] = None
        return data

    def tag_change_plan(self):
        data = json.loads((FIXTURES / "plan-resume-existing-vm.json").read_text())
        change = data["resource_changes"][0]["change"]
        change["actions"] = ["update"]
        change["after"]["tags"] = {"sf-approved-sha": w.OTHER}
        return data

    def other_sha_plan(self):
        return json.loads((FIXTURES / "plan-resume-other-sha.json").read_text())

    def test_guards_refuse_before_any_change(self):
        cases = {
            "not-before": lambda: self.values.update(not_before=self.until(24)),
            "headroom": lambda: setattr(self, "forecast", 950.0),
            "cost-authz": lambda: setattr(self, "cost_error", "authz"),
            "shutdown-window": lambda: self.values.update(shutdown_time="1300"),
            "policy-lint-failed": lambda: self.failing.add("policy-lint"),
            "prerequisites-failed": lambda: setattr(self, "prereq_rc", 1),
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                self.fresh()
                change()
                self.refused(self.run_deploy(), reason)
                self.assert_untouched()
        # Issue 169: a missing or unusable setting is not a shutdown that is near.
        for key, value in (("timezone", None), ("timezone", "Europe/Lodnon"), ("timezone", ""), ("timezone", "../UTC"),
                           ("shutdown_time", None), ("shutdown_time", "24:00")):
            with self.subTest(key=key, value=value):
                self.fresh()
                self.values.pop(key, None)
                self.host_values.pop(key, None)  # ops.setting falls back to the host settings
                if value is not None:
                    self.values[key] = value
                self.refused(self.run_deploy(), "shutdown-settings")
                self.assert_untouched()
        plans = {
            "delete without override_replace": (self.delete_plan, False),
            "replace without override_replace": (lambda: self.delete_plan(("delete", "create")), False),
            "protocol tag change with override_replace": (self.tag_change_plan, True),
            "custom_data change with override_replace": (self.other_sha_plan, True),
        }
        for name, (make, override) in plans.items():
            with self.subTest(plan=name):
                self.fresh()
                self.plan_override = make()
                self.inputs["override_replace"] = override
                self.refused(self.run_deploy(), "plan-refused")
                self.assert_untouched()
        inputs = {
            "malformed boolean": {"allow_stale_backup": "yes"},
            "empty stacks": {"stacks": ""},
            "unknown stack": {"stacks": "tailnet,dns"},
            "duplicate stack": {"stacks": "host,host"},
        }
        for name, extra in inputs.items():
            with self.subTest(inputs=name):
                self.fresh()
                self.inputs.update(extra)
                self.refused(self.run_deploy(), "invalid-input")
                self.assert_untouched()
        with self.subTest(inputs="first install with stacks=host"):
            self.fresh()
            self.first_install_world()
            self.inputs["stacks"] = "host"
            self.refused(self.run_deploy(), "invalid-input")
            self.assert_untouched()
        with self.subTest(event="push: every input None, defaults apply"):
            self.fresh()
            self.event_name = "push"
            self.inputs = {"allow_stale_backup": "yes", "stacks": "dns"}  # ignored: not a dispatch
            self.ok(self.run_deploy())
            self.at("apply", "tailnet")
            self.at("apply", "host")
        with self.subTest(event="dispatch with string booleans"):
            self.fresh()
            self.inputs.update(allow_stale_backup="false", override_replace="false", override_cost="true", finalize_handoff="false")
            self.forecast = 950.0  # below the headroom: override_cost "true" skips only that guard
            self.ok(self.run_deploy())

    def always_on(self, value=True, **changes):
        self.fresh()
        self.host_values.update(always_on=value, operator_email="operator@example.com", alert_application={
            "object_id": w.NEW_GUID, "identifier_uri": "api://" + w.NEW_GUID, "monitor_application_id": w.NEW_GUID})
        self.host_values.update(changes)

    def test_always_on_reaches_terraform_only_as_the_decision(self):
        for value, drill, expected in ((True, "drill", True), ("true", "drill", False), (1, "drill", False), (None, "drill", False), (True, w.TARGET, False)):
            with self.subTest(value=value, drill=drill):
                self.always_on(value)
                self.values["drill_target"] = drill
                with mock.patch.object(self, "plan_for", wraps=self.plan_for) as plans:
                    self.ok(self.run_deploy())
                given = [call.args[1]["always_on"] for call in plans.call_args_list if call.args[0] == "host"]
                self.assertTrue(given)
                for item in given:
                    self.assertIs(item, expected)

    def test_always_on_guards(self):
        for change, missing in (({"operator_email": ""}, "operator_email"), ({"alert_application": {}}, "alert_application.object_id"),
                                ({"budget_webhook": False}, "always_on needs the budget webhook")):
            with self.subTest(change):
                self.always_on(**change)
                refusal = self.run_deploy()
                self.refused(refusal, "always-on-settings")
                self.assertIn(missing, str(refusal))
                self.assertIn("config/host-" + w.TARGET + ".tfvars.json", str(refusal))
                self.assert_untouched()
        for value, text in ((True, "nightly backup starts 45 minutes before that time"), ("true", "of the instance shutdown")):
            with self.subTest(window=value):
                self.always_on(value)
                self.values.update(shutdown_time="1300")
                refusal = self.run_deploy()
                self.refused(refusal, "shutdown-window")
                self.assertIn(text, str(refusal))
                self.assert_untouched()

    def test_always_on_waits_for_the_first_install_and_the_handoff(self):
        for path in ("fresh", "resume", "no ops callers yet"):
            with self.subTest(path=path):
                self.always_on()
                if path == "no ops callers yet":
                    self.entries["ph-ops.yml"] = None
                else:
                    self.first_install_world()
                if path == "resume":
                    self.host_values["always_on"] = False
                    self.interrupt_on("applied-host")
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_deploy()
                    self.new_run()
                    self.resume_render, self.data_disk = self.fresh_render, "mounted-existing"
                    self.host_values["always_on"] = True
                    self.log.clear()
                refusal = self.run_deploy()
                self.refused(refusal, "always-on-too-early")
                self.assertIn("remove always_on from config/host-" + w.TARGET + ".tfvars.json", str(refusal))
                self.assert_untouched()

    def test_guard_5_refusals_say_what_to_do(self):
        for error, texts in ((context.WorkflowError("prerequisites-failed", "Microsoft.Insights is not registered"),
                              ("Microsoft.Insights is not registered in the target subscription", "A8, again with --apply")),
                             (context.WorkflowError("prerequisites-failed"), ("dispatch again once", "A8, again with --apply")),
                             (context.WorkflowError("plan-refused", "plan-guard rejected saved plan"), ("do not dispatch again and report it",))):
            with self.subTest(str(error)):
                self.fresh()
                with mock.patch.object(w.terraform, "host_plan", side_effect=error):
                    refusal = self.run_deploy()
                self.refused(refusal, error.outcome)
                for text in texts:
                    self.assertIn(text, str(refusal))
                self.assertNotIn("Failed", str(refusal))  # this host holds data: no hint to delete it
                self.assert_untouched()

    def test_an_unreadable_forecast_says_why_and_what_to_do(self):
        for error, cause in (("no history", "one week after the first charges"), ("read", "unavailable: cost read"), ("authz", "unavailable: cost-authz")):
            with self.subTest(error=error):
                self.fresh()
                self.cost_error = error
                refusal = self.run_deploy()
                self.refused(refusal, "cost-authz")
                for text in (cause, "B4 of docs/operator/first-deploy.md", "override_cost=true"):
                    self.assertIn(text, str(refusal))
                self.assert_untouched()

    def test_a_wrong_target_file_is_not_reported_as_a_cost_problem(self):
        text = "resource_group_name required in config/targets/" + w.TARGET + ".json"
        for override in (False, True):
            with self.subTest(override_cost=override):
                self.fresh()
                self.cost_error = "read"  # the cost query needs the same file
                self.inputs["override_cost"] = override
                with mock.patch.object(config, "host", side_effect=config.ConfigError(text)):
                    refusal = self.run_deploy()
                self.refused(refusal, "instance-setting-missing")
                self.assertIn(text, str(refusal))
                self.assertNotIn("cost", self.stdout)
                self.assert_untouched()

    def test_a_billing_period_without_cost_yet_is_not_unreadable(self):
        self.spent = 0
        self.ok(self.run_deploy())
        self.assertIn("headroom 800.00", self.stdout)
        self.assertIn("projected spending-limit date unavailable: daily run rate", self.stdout)

    def test_override_cost_skips_only_headroom(self):
        for change in ("headroom", "cost-authz", "cost-read", "no history"):
            with self.subTest(skipped=change):
                self.fresh()
                self.inputs["override_cost"] = True
                if change == "headroom":
                    self.forecast = 950.0
                else:
                    self.cost_error = {"cost-authz": "authz", "cost-read": "read"}.get(change, change)
                self.ok(self.run_deploy())
                self.assertIn("unavailable" if change != "headroom" else "headroom 50.00", self.stdout)
        others = {
            "shutdown-window": lambda: self.values.update(shutdown_time="1300"),
            "not-before": lambda: self.values.update(not_before=self.until(24)),
            "policy-lint-failed": lambda: self.failing.add("policy-lint"),
            "plan-refused": lambda: setattr(self, "plan_override", self.delete_plan()),
        }
        for reason, change in others.items():
            with self.subTest(still_refused=reason):
                self.fresh()
                self.inputs["override_cost"] = True
                change()
                self.refused(self.run_deploy(), reason)
                self.assert_untouched()

    def test_override_cost_says_what_it_skipped(self):
        no_forecast = "skipped the refusal cost-authz: there is no usable cost forecast, see the line above"
        for name, change, text in (
                ("no history", lambda: setattr(self, "cost_error", "no history"), no_forecast),
                ("cost read", lambda: setattr(self, "cost_error", "read"), no_forecast),
                ("no setting", lambda: self.values.pop("headroom"), "skipped the refusal cost-authz: the setting headroom is missing or wrong"),
                ("too high", lambda: setattr(self, "forecast", 950.0),
                 "skipped the refusal headroom: the forecast headroom 50.00 is below the setting headroom 100.00"),
                ("exactly enough", lambda: setattr(self, "forecast", 900.0),
                 "was not needed: the forecast headroom 100.00 is not below the setting headroom 100.00")):
            with self.subTest(name):
                self.fresh()
                change()
                self.inputs["override_cost"] = True
                self.ok(self.run_deploy())
                self.assertEqual([line for line in self.stdout.splitlines() if "override_cost" in line],
                                 [w.TARGET + ": override_cost=true " + text])
        with self.subTest("without the input"):
            self.fresh()
            self.ok(self.run_deploy())
            self.assertNotIn("override_cost", self.stdout)

    def test_override_replace_allows_only_delete_replace(self):
        with self.subTest("VM delete passes plan-guard with override_replace"):
            self.plan_override = [self.delete_plan()]  # the guard-5 plan only
            self.inputs["override_replace"] = True
            self.ok(self.run_deploy())
            self.assertIn("host plan: plan-guard passed", self.stdout)
        refusals = {
            "replace": lambda: self.delete_plan(("delete", "create")),
            "protocol tag": self.tag_change_plan,
            "custom_data": self.other_sha_plan,
        }
        for name, make in refusals.items():
            with self.subTest(refused=name):
                self.fresh()
                self.plan_override = make()
                self.inputs["override_replace"] = True
                self.refused(self.run_deploy(), "plan-refused")
                self.assert_untouched()

    def test_turning_the_budget_webhook_off_needs_no_override_replace(self):
        webhook = [{"address": "module.guardrails." + address, "type": kind, "change": {"actions": ["delete"], "before": before, "after": None}}
                   for address, kind, before in (
                       ("module.deallocator.azapi_resource.this", "azapi_resource", {"type": "Microsoft.Logic/workflows@2019-05-01"}),
                       ('module.action_group["deallocate"].azapi_resource.this', "azapi_resource", {"type": "Microsoft.Insights/actionGroups@2023-01-01"}),
                       ("azurerm_role_assignment.deallocator", "azurerm_role_assignment", {}))]
        self.host_values["budget_webhook"] = False
        plan = json.loads((FIXTURES / "plan-resume-existing-vm.json").read_text())
        plan["resource_changes"] += webhook
        self.plan_override = [plan]  # the guard-5 plan only
        self.ok(self.run_deploy())
        self.assertIn("host plan: plan-guard passed", self.stdout)
        with self.subTest("the server in the same plan"):
            self.fresh()
            self.plan_override = self.delete_plan()
            self.plan_override["resource_changes"] += webhook
            self.refused(self.run_deploy(), "plan-refused")
            self.assert_untouched()

    def test_policy_lint_and_prerequisites_precede_host_plan(self):
        self.ok(self.run_deploy())
        lint, prerequisites, plan = self.at("policy-lint", "enforcing"), self.at("prerequisites"), self.at("plan", "host")
        self.assertLess(lint, prerequisites)
        self.assertLess(prerequisites, plan)
        self.assertLess(lint, self.at("cost", "query"))
        self.assertEqual(self.names()[:4], ["policy-lint", "cost", "cost", "host-stack"])


class PushResolutionTestCase(unittest.TestCase):
    """sf-workflow.py resolve --push and deploy-push-check over a fake compare response."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.cli = load_cli()
        self.instance = {"default_target": "demo"}
        self.statuses = {"demo": "active", "beta": "active", "gamma": "active", "parked": "parked"}
        self.compare = None
        self.requests, self.opened, self.resolved = [], [], []
        patcher = mock.patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_EVENT_PATH=str(self.directory / "event.json"),
                                  GITHUB_SHA=w.NEW, GITHUB_REPOSITORY=w.REPO, GITHUB_OUTPUT=str(self.directory / "output"),
                                  SF_JOB_KIND="hostless")
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.directory / "event.json").write_text(json.dumps({"before": w.OLD, "after": w.NEW}))
        for owner, name, value in ((context, "github", self.github), (config, "instance", lambda: dict(self.instance)),
                                   (config, "target", self.target), (alerts, "open_or_update", self.open),
                                   (alerts, "resolve", self.resolve)):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def github(self, path, *args, **kwargs):
        self.requests.append(path)
        if path != "/repos/" + w.REPO + "/compare/" + w.OLD + "..." + w.NEW:
            raise AssertionError(path)
        return self.compare

    def target(self, name=None):
        if name not in self.statuses:
            raise config.ConfigError("missing target")
        return {"status": self.statuses[name]}

    def open(self, kind, target, key, title, text, *, reason=None):
        self.assertNotIn("@", text)
        self.opened.append((kind, target, key, text))

    def resolve(self, kind, target, key, text=None):
        self.resolved.append((kind, target, key))

    def files(self, *paths, ahead=1, commits=1, previous=None):
        previous = previous or {}
        self.compare = {"status": "ahead", "ahead_by": ahead, "commits": [{}] * commits,
                        "files": [dict({"filename": path}, **({"previous_filename": previous[path]} if path in previous else {}))
                                  for path in paths]}

    def run_cli(self, *argv):
        output = Path(os.environ["GITHUB_OUTPUT"])
        output.write_text("")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = self.cli.main(list(argv))
        return code, output.read_text(), stderr.getvalue() + stdout.getvalue()

    def test_push_resolution(self):
        resolved = {
            "target file": (["config/targets/beta.json"], "beta"),
            "host tfvars": (["config/host-beta.tfvars.json"], "beta"),
            "instance tfvars": (["config/instance.tfvars.json"], "demo"),
            "ph-deploy caller": ([".github/workflows/ph-deploy.yml"], "demo"),
            "default target plus instance-wide": (["config/targets/demo.json", "config/instance.tfvars.json"], "demo"),
        }
        for name, (paths, expected) in resolved.items():
            with self.subTest(name):
                self.files(*paths)
                self.assertEqual(self.run_cli("resolve", "--target", "", "--push"), (0, "target=" + expected + "\n", ""))
        renames = {
            "renamed within one target": ({"config/targets/beta.json": "config/host-beta.tfvars.json"}, 0, "target=beta\n", None),
            "renamed across targets": ({"config/targets/beta.json": "config/targets/gamma.json"}, 1, "", "push-targets-ambiguous"),
            "renamed from an instance-wide path": ({"config/targets/beta.json": "config/beta.json"}, 1, "", "push-targets-ambiguous"),
        }
        for name, (previous, code, output, message) in renames.items():
            with self.subTest(name):
                self.files(*previous, previous=previous)
                result = self.run_cli("resolve", "--target", "", "--push")
                self.assertEqual(result[:2], (code, output))
                if message:
                    self.assertIn(message, result[2])
        with self.subTest("event after differs from GITHUB_SHA"):
            self.files("config/targets/beta.json")
            self.requests.clear()
            with mock.patch.dict(os.environ, GITHUB_SHA=w.OTHER):
                code, output, text = self.run_cli("resolve", "--target", "", "--push")
            self.assertEqual((code, output), (1, ""))
            self.assertIn("push-event-unreadable", text)
            self.assertEqual(self.requests, [])
        refused = {
            "two targets": (["config/targets/beta.json", "config/host-gamma.tfvars.json"], "push-targets-ambiguous"),
            "target plus instance-wide": (["config/targets/beta.json", "config/instance.tfvars.json"], "push-targets-ambiguous"),
            "empty": ([], "push-files-incomplete"),
            "unknown target": (["config/targets/zeta.json"], "workflow request failed"),
            "inactive target": (["config/targets/parked.json"], "refused: target-not-active: "),
        }
        for name, (paths, message) in refused.items():
            with self.subTest(name):
                self.files(*paths)
                code, output, text = self.run_cli("resolve", "--target", "", "--push")
                self.assertEqual((code, output), (1, ""))
                self.assertIn(message, text)
        with self.subTest("default_target missing"):
            self.instance = {}
            self.files("config/instance.tfvars.json")
            code, output, text = self.run_cli("resolve", "--target", "", "--push")
            self.assertEqual((code, output), (1, ""))
            self.assertIn("default-target-missing", text)
            self.instance = {"default_target": "demo"}
        for name, change in (("300 files", lambda: self.files(*["docs/f%03d.md" % n for n in range(300)])),
                             ("ahead_by mismatch", lambda: self.files("config/targets/beta.json", ahead=2, commits=1)),
                             ("not ahead", lambda: (self.files("config/targets/beta.json"), self.compare.update(status="diverged")))):
            with self.subTest(name):
                change()
                code, output, text = self.run_cli("resolve", "--target", "", "--push")
                self.assertEqual((code, output), (1, ""))
                self.assertIn("push-files-incomplete", text)
        with self.subTest("--target with a push event must equal the pushed target"):
            self.files("config/targets/beta.json")
            self.assertEqual(self.run_cli("resolve", "--target", "beta", "--push"), (0, "target=beta\n", ""))
            code, output, text = self.run_cli("resolve", "--target", "gamma", "--push")
            self.assertEqual((code, output), (1, ""))
            self.assertIn("push-target-mismatch", text)
        with self.subTest("--target decides outside a push"):
            os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
            self.requests.clear()
            self.assertEqual(self.run_cli("resolve", "--target", "gamma", "--push"), (0, "target=gamma\n", ""))
            self.assertEqual(self.requests, [])
        with self.subTest("an empty target outside a push refuses"):
            code, output, text = self.run_cli("resolve", "--target", "", "--push")
            self.assertEqual((code, output), (1, ""))
            self.assertIn("target-required", text)

    def test_push_check_alerts_on_two_targets(self):
        self.files("config/targets/beta.json", "config/host-gamma.tfvars.json")
        code, output, text = self.run_cli("deploy-push-check")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.opened), 1)
        kind, target, key, body = self.opened[0]
        self.assertEqual((kind, target, key), ("push-target-ambiguous", "all", w.NEW))
        self.assertIn("beta, gamma", body)
        self.assertIn("dispatch ph-deploy once per target", body)
        self.assertEqual(self.resolved, [])
        self.files("config/targets/beta.json")
        self.assertEqual(self.run_cli("deploy-push-check")[0], 0)
        self.assertEqual(self.resolved, [("push-target-ambiguous", "all", w.NEW)])
        self.assertEqual(len(self.opened), 1)
        os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        code, _, text = self.run_cli("deploy-push-check")
        self.assertEqual(code, 0)
        self.assertIn("push-check: not a push", text)

    def test_resolve_without_push_flag_unchanged(self):
        os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        self.assertEqual(self.run_cli("resolve", "--target", "beta"), (0, "target=beta\n", ""))
        for event in ("workflow_dispatch", "push"):
            with self.subTest(event=event):
                os.environ["GITHUB_EVENT_NAME"] = event
                self.files("config/targets/beta.json")
                self.assertEqual(self.run_cli("resolve", "--target", ""), (1, "", "workflow request failed\n"))
                self.assertEqual(self.run_cli("resolve", "--target", "parked")[:2], (1, ""))
        self.assertEqual(self.requests, [])


class UpgradeTests(DeployTestCase):
    def test_host_of_another_source_repository_refuses_before_the_upgrade(self):
        fork = "example-fork/software-factory"
        with self.subTest("before anything changes"):
            self.agent_source = fork
            self.refused(self.run_deploy(), "source-mismatch")
            for change in (("command", "sfctl", "start-services"), ("command", "sfctl", "set-backup-credential"),
                           ("command", "backup.sh"), ("command", "sfctl", "upgrade"), ("sas",), ("apply",), ("write",)):
                self.absent(*change)
            self.assertEqual(self.protocol_writes(), [])
            self.at("alert", "deploy-failed", w.NEW)
        with self.subTest("again just before the fetch"):
            self.fresh()
            self.hooks["apply-host"] = lambda: setattr(self, "agent_source", fork)
            self.refused(self.run_deploy(), "source-mismatch")
            self.at("apply", "host")
            self.absent("command", "sfctl", "upgrade")
            self.assertEqual(self.protocol_writes(), [])
        with self.subTest("a re-apply fetches no kit"):
            self.fresh()
            self.agent_source = fork
            self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
            self.ok(self.run_deploy())
            self.assertIn("mode: reapply", self.stdout)

    def test_upgrade_sequence_order(self):
        self.power = "deallocated"
        self.ok(self.run_deploy())
        guard_plan = self.at("plan", "host")
        maintenance = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1], guard_plan)
        steps = [
            ("power", self.at("power_state", start=guard_plan)),
            ("1 maintenance", maintenance),
            ("1 start", self.at("start")),
            ("6.7 status", self.at("command", "sfctl", "status")),
            ("6.7 health", self.at("command", "sfctl", "health")),
            ("2 mint", self.at("sas", "cw", "mint")),
            ("3 agent recipient", self.at("command", "sf-host-agent", "recipient")),
            ("3 check_recipient", self.at("check_recipient")),
            ("3 encrypt", self.at("encrypt", "sas")),
            ("3 deliver", self.at("command", "sfctl", "set-backup-credential")),
            ("3 sas receipt", self.at("write", "sas-200-1.json", "mint")),
            ("4 backup", self.at("command", "backup.sh", "--reason", "pre-upgrade", "--target", w.TARGET, "--vm-id", w.vm_id())),
            ("5 tailnet", self.at("apply", "tailnet", "deploy", "vault")),
            ("5 host", self.at("apply", "host", "deploy", "target")),
            ("6 upgrade", self.at("command", "sfctl", "upgrade", w.NEW, "--run-id", "200-1")),
        ]
        upgrade = steps[-1][1]
        steps += [
            ("7 health", self.at("command", "sfctl", "health", start=upgrade)),
            ("8 public ip", self.at("ips")),
            ("8 scan top", self.at("nmap", SCAN_TOP)),
            ("8 scan listed", self.at("nmap", SCAN_LISTED)),
            ("9 journal", self.at("command", "sfctl", "status", start=upgrade)),
        ]
        recovery = self.index(lambda e: e[0] == "tags" and "sf-recovery-sha" in e[1])
        approved = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
        steps += [("10 recovery tags", recovery), ("10 approved tag", approved),
                  ("11 owner-trust-step", self.at("alert", "owner-trust-step", w.NEW))]
        lapse = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1], steps[-1][1])
        steps += [("12 maintenance lapse", lapse),
                  ("13 pre-stop backup", self.at("command", "backup.sh", "--reason", "pre-stop", start=lapse)),
                  ("13 deallocate", self.at("deallocate"))]
        positions = [position for _, position in steps]
        self.assertEqual(positions, sorted(positions), steps)
        self.assertNotIn(-1, positions)
        # The refresh within the 2 h cap precedes the upgrade (step 6).
        refresh = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1], steps[13][1])
        self.assertLess(refresh, upgrade)
        self.assertEqual(self.protocol_writes(), [{"sf-recovery-sha": w.OLD, "sf-recovery-until": self.protocol_writes()[0]["sf-recovery-until"]},
                                                  {"sf-approved-sha": w.NEW}])
        self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
        self.assertEqual(len(self.manifests()), 1)
        self.assertEqual(self.manifests()[0].encode() + b"\n", handoff.manifest(w.TARGET, w.NEW, "v0.2.0", w.SOURCE))
        self.maintenance_cleared()
        self.assertEqual(self.power, "deallocated")
        self.assertNotIn(w.SAS_SECRET, self.stdout)

    def test_retry_is_idempotent(self):
        self.ok(self.run_deploy())
        first = self.manifests()
        writes = len(self.protocol_writes())
        self.new_run()
        self.ok(self.run_deploy())
        self.assertEqual(len(self.protocol_writes()), writes)
        self.assertIn("tags already published", self.stdout)
        self.assertEqual(self.manifests(), first * 2)
        self.assertEqual(list(self.alerts), [("owner-trust-step", w.TARGET, w.NEW)])
        self.assertEqual(self.alerts[("owner-trust-step", w.TARGET, w.NEW)]["count"], 2)
        self.assertEqual(len([c for c in self.commands() if c[:2] == ("sfctl", "upgrade")]), 1)

    def failure_cases(self):
        def hook(name, action):
            return lambda: self.hooks.__setitem__(name, action)
        return {
            "backup fails": (lambda: self.failing.add("backup"), "deploy-failed", "deploy-failed"),
            "tailnet apply fails": (lambda: self.failing.add("tailnet-apply"), "deploy-failed", "deploy-failed"),
            "host apply fails": (lambda: self.failing.add("host-apply"), "deploy-failed", "deploy-failed"),
            "upgrade fails": (lambda: setattr(self, "upgrade_exit", 1), "deploy-failed", "deploy-failed"),
            "health fails": (hook("upgrade", lambda: self.health.update(healthy=False)), "deploy-failed", "deploy-failed"),
            "port open": (lambda: self.open_ports.append(8080), "port-scan-open", "port-scan-open"),
            "port open, and the second scan fails": (lambda: (self.open_ports.append(8080), self.hooks.update(nmap=lambda: setattr(
                self, "scan_mode", "exit" if self.log[-1][0] == "nmap" else None))), "port-scan-open", "port-scan-open"),
            "zero hosts": (lambda: setattr(self, "scan_mode", "zero-hosts"), "port-scan-incomplete", "deploy-failed"),
            "short port count": (lambda: setattr(self, "scan_mode", "short-count"), "port-scan-incomplete", "deploy-failed"),
            "nmap exit non-zero": (lambda: setattr(self, "scan_mode", "exit"), "port-scan-incomplete", "deploy-failed"),
            "two hosts": (lambda: setattr(self, "scan_mode", "two-hosts"), "port-scan-incomplete", "deploy-failed"),
            "host reported down": (lambda: setattr(self, "scan_mode", "host-down"), "port-scan-incomplete", "deploy-failed"),
            "XML for another address": (lambda: setattr(self, "scan_mode", "other-address"), "port-scan-incomplete", "deploy-failed"),
            "scaninfo numservices differs": (lambda: setattr(self, "scan_mode", "numservices"), "port-scan-incomplete", "deploy-failed"),
            "no public IP": (lambda: setattr(self, "ips", []), "public-ip-unavailable", "deploy-failed"),
            "two public IPs": (lambda: setattr(self, "ips", [w.IP, "203.0.113.11"]), "public-ip-unavailable", "deploy-failed"),
            "journal not healthy-awaiting-handoff": (
                hook("nmap", lambda: self.kit["last-op"].update(phase="installing")), "deploy-failed", "deploy-failed"),
            "journal awaiting handoff for another candidate": (
                hook("nmap", lambda: self.kit["last-op"].update(candidate_sha=w.OTHER)), "deploy-failed", "deploy-failed"),
            "recovery readback mismatch": (
                lambda: setattr(self, "tag_filter", lambda tags: dict(tags, **{"sf-recovery-until": "2026-11-30T13:00:00+00:00"})
                                if "sf-recovery-sha" in tags else tags), "deploy-failed", "deploy-failed"),
            "transport error at status": (lambda: self.failing.add("status-transport"), "run-command-transport", "deploy-failed"),
        }

    def test_failures_never_advance_approved_sha(self):
        for name, (change, reason, kind) in self.failure_cases().items():
            with self.subTest(name):
                self.fresh()
                self.power = "deallocated"
                change()
                self.refused(self.run_deploy(), reason)
                self.assertEqual(self.approved_writes(), [])
                self.assertEqual(self.tags["sf-approved-sha"], w.OLD)
                self.assertEqual(self.expiry_writes(), [])
                self.maintenance_cleared()
                self.assertEqual(self.power, "deallocated")
                self.at("deallocate")
                self.assertIn(kind, self.alert_kinds())
                self.assertEqual(self.manifests(), [])

    def test_publication_readback_and_last_deadline_check(self):
        with self.subTest("approved readback mismatch stops before the manifest"):
            self.tag_filter = lambda tags: dict(tags, **{"sf-approved-sha": w.OLD}) if tags.get("sf-approved-sha") == w.NEW else tags
            self.refused(self.run_deploy(), "deploy-failed")
            self.assertEqual(self.approved_writes(), [{"sf-approved-sha": w.NEW}])
            self.assertEqual(self.manifests(), [])
            self.assertIn("deploy-failed", self.alert_kinds())
            self.maintenance_cleared()
        with self.subTest("recovery deadline lapses just before the approved write"):
            self.fresh()
            real, calls = deploy.main_callers, []

            def entries(target, source):
                calls.append(1)
                if len(calls) == 3:  # existing(), then publish_tags' first and second reads
                    self.now += timedelta(hours=25)
                return real(target, source)
            with mock.patch.object(deploy, "main_callers", entries):
                self.refused(self.run_deploy(), "recovery-expired")
            self.assertEqual(len(calls), 3)
            self.assertEqual(self.approved_writes(), [])
            self.assertEqual(self.manifests(), [])

    def test_rollback_failed_raises_alert(self):
        self.upgrade_exit, self.rollback_fails = 1, True
        self.refused(self.run_deploy(), "rollback-failed")
        self.assertIn("rollback-failed", self.alert_kinds())
        self.assertEqual(self.approved_writes(), [])
        self.maintenance_cleared()

    def test_cancelled_midway_is_recoverable(self):
        self.power = "deallocated"
        self.interrupt_on("nmap")  # after sfctl upgrade returned, before step 10
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        self.at("command", "sfctl", "upgrade")
        self.maintenance_cleared()
        self.at("alert", "host-run-cancelled", "200-1")
        self.absent("deallocate")
        self.absent("command", "backup.sh", "--reason", "pre-stop")
        self.assertEqual(self.protocol_writes(), [])
        self.assertIn("ph-ops", self.alerts[("host-run-cancelled", w.TARGET, "200-1")]["text"])
        start = len(self.log)
        self.new_run()
        self.ok(self.run_deploy())
        second = self.log[start:]
        self.assertIn("mode: resume", self.stdout)
        commands = [entry[1] for entry in second if entry[0] == "command"]
        self.assertNotIn(("sfctl", "set-backup-credential"), commands)
        self.assertFalse([c for c in commands if c[:2] == ("sfctl", "upgrade") or c[:1] == ("backup.sh",) and "pre-upgrade" in c])
        self.assertNotIn("sas", [entry[0] for entry in second])
        self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
        self.assertEqual(len(self.manifests()), 1)

    def test_a_cancelled_run_says_whether_it_cleared_maintenance(self):
        def fail():
            raise RuntimeError("fixture")
        for name, clears in (("the write works", True), ("the write fails", False)):
            with self.subTest(name):
                self.fresh()

                def stop():
                    self.hooks.pop("nmap")  # port_scan runs nmap twice
                    if not clears:
                        self.hooks["tags"] = fail
                    raise KeyboardInterrupt()
                self.hooks["nmap"] = stop
                with self.assertRaises(KeyboardInterrupt):
                    self.run_deploy()
                text = self.alerts[("host-run-cancelled", w.TARGET, "200-1")]["text"]
                self.assertEqual("maintenance was cleared" in text, clears)
                self.assertEqual("ends by itself within 2 hours" in text, not clears)

    def test_a_lost_answer_of_the_maintenance_write_still_ends_maintenance(self):
        for name, first_install in (("upgrade", False), ("first install", True)):
            with self.subTest(name):
                self.fresh()
                if first_install:
                    self.first_install_world()
                with self.lose_the_answer():
                    error = self.run_deploy()
                self.assertIn("CLI request timed out", str(error))
                self.assertEqual(len(self.maintenance_writes()), 2)
                self.assert_lapse()
        with self.subTest("nothing was written"):
            self.fresh()
            with self.lose_the_answer(written=False):
                error = self.run_deploy()
            self.assertIn("CLI request timed out", str(error))  # the first error, not that of the clean-up
            self.assertEqual(self.tag_writes(), [])
            self.assertIn("maintenance clear failed", self.stdout)

    def test_who_stops_a_vm_that_a_cancelled_run_leaves_on(self):
        for always_on in (False, True):
            with self.subTest(always_on=always_on):
                self.power = "deallocated"
                with mock.patch.object(deploy.config, "always_on", return_value=always_on):
                    text = deploy.later_stop(w.TARGET)
                    self.interrupt_on("nmap")
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_deploy()
                self.assertIn(text, self.alerts[("host-run-cancelled", w.TARGET, "200-1")]["text"])
                self.assertEqual("ph-power action=stop" in text, always_on)
                self.assertEqual("ph-ops stops the VM" in text, not always_on)
                self.setUp()

    def test_resume_cases(self):
        with self.subTest("(ii) between the recovery-tag and approved-tag writes"):
            deadline = self.until(10)
            self.pending(**{"sf-recovery-sha": w.OLD, "sf-recovery-until": deadline})
            self.ok(self.run_deploy())
            self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": w.NEW}])
            self.assertEqual(self.tags["sf-recovery-until"], deadline)
            self.absent("command", "sfctl", "upgrade")
            self.absent("sas")
            self.assertEqual(self.manifests()[0].encode() + b"\n", handoff.manifest(w.TARGET, w.NEW, "v0.2.0", w.SOURCE))
        with self.subTest("(iii) after publication"):
            self.fresh()
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
            self.ok(self.run_deploy())
            self.assertEqual(self.protocol_writes(), [])
            self.assertEqual(self.manifests()[0].encode() + b"\n", handoff.manifest(w.TARGET, w.NEW, "v0.2.0", w.SOURCE))
            self.absent("command", "sfctl", "upgrade")
        with self.subTest("(iii) with an expired deadline: only the handoff is missing"):
            self.fresh()
            deadline = self.until(-1)
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": deadline})
            self.ok(self.run_deploy())
            self.assertEqual(self.protocol_writes(), [])
            self.assertEqual(self.tags["sf-recovery-until"], deadline)
            self.assertEqual(len(self.manifests()), 1)
            self.assertIn("a rollback is refused", self.stdout)
            self.absent("command", "sfctl", "rollback")
        with self.subTest("(iii) with an unreadable deadline"):
            self.fresh()
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": "soon"})
            self.refused(self.run_deploy(), "recovery-expired")
            self.assertEqual((self.protocol_writes(), self.manifests()), ([], []))
        with self.subTest("(ii) with an expired deadline"):
            self.fresh()
            self.pending(**{"sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(-1)})
            self.refused(self.run_deploy(), "recovery-expired")
            self.assertEqual(self.protocol_writes(), [])
            self.absent("sas")
        until = {"sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)}
        for name, tags, way_out in (
                ("before any tag", {}, "sfctl rollback"),
                ("between the two tag writes", until, "at the recovery SHA " + w.OLD),
                ("after publication", dict(until, **{"sf-approved-sha": w.NEW}), "at the recovery SHA " + w.OLD)):
            with self.subTest("the candidate is unhealthy: " + name):
                self.fresh()
                self.pending(**tags)
                self.health.update(healthy=False)
                error = self.run_deploy()
                self.refused(error, "deploy-failed")
                self.assertIn(way_out, str(error))
                self.assertIn("mode: resume", self.stdout)
                self.assertEqual(self.protocol_writes(), [])
                self.assertEqual(self.manifests(), [])
                self.at("alert", "deploy-failed", w.NEW)
        with self.subTest("the candidate is unhealthy after the window: the advice names no rollback that would be refused"):
            self.fresh()
            self.pending(**dict(until, **{"sf-approved-sha": w.NEW, "sf-recovery-until": self.until(-1)}))
            self.health.update(healthy=False)
            self.refused(self.run_deploy(), "recovery-expired")
            self.assertEqual((self.protocol_writes(), self.manifests()), ([], []))
        with self.subTest("the services still start after the boot"):
            self.fresh()
            self.pending()
            self.power = "deallocated"
            self.health.update(healthy=False)
            self.hooks["health"] = lambda: self.health.update(healthy=self.names().count("sleep") >= 3)
            self.ok(self.run_deploy())
            self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
        with self.subTest("journal awaiting handoff for another candidate"):
            self.fresh()
            self.kit["last-op"] = w.journal("healthy-awaiting-handoff", candidate=w.OTHER, previous=w.OLD)
            error = self.run_deploy()
            self.assertIn(deploy.reason_of(error), ("previous-upgrade-unresolved", "handoff-unresolved"))
            self.absent("sas")
            self.absent("command", "sfctl", "upgrade")
            self.assertEqual(self.protocol_writes(), [])

    def test_sigterm_runs_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "result.json"
            process = subprocess.Popen([sys.executable, str(FIXTURES / "sigterm_harness.py"), str(out)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.first_line(process), "upgrade-started\n")
                process.send_signal(signal.SIGTERM)
                process.wait(timeout=60)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
                process.stderr.close()
            result = json.loads(out.read_text())
        self.assertEqual(result["exit"], 128 + signal.SIGTERM)
        log = result["log"]
        upgrade = next(i for i, e in enumerate(log) if e[0] == "command" and e[1][:2] == ["sfctl", "upgrade"])
        after = log[upgrade:]
        lapses = [e for e in after if e[0] == "tags" and set(e[1]) == {"sf-maintenance-until"}
                  and datetime.fromisoformat(e[1]["sf-maintenance-until"]) == datetime.fromisoformat(e[2]) + timedelta(seconds=60)]
        self.assertEqual(len(lapses), 1, after)
        self.assertIn(["alert", "host-run-cancelled", "200-1"], after)
        self.assertNotIn(["deallocate"], log)
        self.assertFalse([e for e in log if e[0] == "tags" and "sf-approved-sha" in e[1]])

    def test_nmap_installed_once_before_deploy_step(self):
        steps = workflow()["jobs"]["deploy"]["steps"]
        runs = [step.get("run", "") for step in steps]
        installs = [i for i, run in enumerate(runs) if run == policy.CLI + "install nmap"]
        self.assertEqual(len(installs), 1)
        self.assertEqual(runs.count(policy.CLI + "deploy"), 1)
        self.assertLess(installs[0], runs.index(policy.CLI + "deploy"))
        for job in workflow()["jobs"].values():
            for step in job["steps"]:
                for word in ("apt-get", "curl", "install-tools.sh", "install-host-tools.sh"):
                    self.assertNotIn(word, step.get("run", ""))
        self.assertEqual(deploy.NMAP, "/usr/bin/nmap")
        self.assertEqual([list(args) for args, _ in deploy.SCANS],
                         [["-Pn", "-sT", "--top-ports", "1000", "-oX", "-"], ["-Pn", "-sT", "-p", "22,443,9443", "-oX", "-"]])
        self.assertEqual([expected for _, expected in deploy.SCANS], [1000, 3])
        self.ok(self.run_deploy())
        self.assertEqual([entry[1] for entry in self.log if entry[0] == "nmap"], [SCAN_TOP, SCAN_LISTED])

    def test_an_upgrade_and_a_resume_leave_the_server_without_the_address(self):
        """A release that does not know the tag refuses the server, so no tag while a rollback is possible."""
        receipt = "port-scan-" + w.GUID + "-{}-1.json"
        self.tags.pop("sf-public-ip")
        self.interrupt_on("nmap")
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        for run, mode, before in (("201", "resume", None), ("200", "upgrade", self.fresh)):
            with self.subTest(mode):
                if before:
                    before()
                    self.tags.pop("sf-public-ip")
                else:
                    self.new_run(run)
                self.ok(self.run_deploy())
                self.assertIn("mode: " + mode, self.stdout)
                self.at("nmap", SCAN_LISTED)
                self.assertIn(receipt.format(run), self.records)
                self.assertIn("sf-recovery-sha", self.tags)
                self.assertEqual(self.address_writes(), [])
                self.assertNotIn("sf-public-ip", self.tags)

    def test_a_scan_of_a_server_that_went_off_is_not_recorded(self):
        for name, change in (("still on", lambda: None), ("off", lambda: setattr(self, "power", "deallocated")),
                             ("not known", lambda: self.patch(mock.patch.object(deploy.azure, "power_state", side_effect=context.WorkflowError("azure-error"))))):
            with self.subTest(name):
                self.fresh()
                job = mock.Mock(target="primary", stamp=lambda: ("200", "1"), lines=[])
                job.line.side_effect = job.lines.append
                self.hooks["nmap"] = change
                deploy.scan_host(job, self.current_vm())
                on = name == "still on"
                self.assertEqual("port-scan-" + w.GUID + "-200-1.json" in self.records, on)
                self.assertEqual(any(entry[:2] == ("resolve", "port-scan-open") for entry in self.log), on)
                self.assertEqual(any("its date was not stored" in line for line in job.lines), not on)

    def test_a_run_at_the_approved_release_stores_the_address(self):
        for name, old, fails, written in (("no tag yet", None, False, True), ("another address", "203.0.113.99", False, True),
                                          ("the same address", w.IP, False, False), ("the write fails", None, True, False)):
            with self.subTest(name):
                self.fresh()
                self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
                self.without_address(old, fails=fails)
                self.ok(self.run_deploy())
                self.assertIn("mode: reapply", self.stdout)
                self.assertEqual([self.log[i][1] for i in self.address_writes()], [{"sf-public-ip": w.IP}] if written else [])
                self.assertEqual(self.tags.get("sf-public-ip"), None if fails else w.IP)
                self.assertEqual("the address was not stored" in self.stdout, fails)
                if written:
                    self.assertLess(self.at("nmap", SCAN_LISTED), self.address_writes()[0])

    def test_a_complete_scan_leaves_the_receipt_that_ph_ops_looks_for(self):
        receipt = "port-scan-" + w.GUID + "-200-1.json"  # ops.last_scan: the prefix port-scan-<vmGuid>-
        self.ok(self.run_deploy())
        self.assertLess(self.at("nmap", SCAN_LISTED), self.at("resolve", "port-scan-open", "ops"))
        self.assertLess(self.at("resolve", "port-scan-open", "ops"), self.at("write", receipt, "mint"))
        self.assertEqual(self.records[receipt], {"target": w.TARGET, "vm_id": self.vm["id"], "scanned_at": self.records[receipt]["scanned_at"]})
        with self.subTest("an open port leaves none"):
            self.fresh()
            self.open_ports.append(8080)
            self.refused(self.run_deploy(), "port-scan-open")
            self.absent("resolve", "port-scan-open", "ops")
            self.absent("write", receipt)
        with self.subTest("the issue stays open: no receipt, so ph-ops scans and closes it"):
            self.fresh()
            self.resolve_failures.add(("port-scan-open", "ops"))
            self.ok(self.run_deploy())
            self.absent("write", receipt)
            self.assertIn("ph-ops scans again in its next run", self.stdout)

    def test_unresolved_handoff_ignores_issue_state(self):
        stale = {"sf-recovery-sha": w.OTHER, "sf-recovery-until": self.until(-1)}
        with self.subTest("upgrade to another SHA refused"):
            self.tags.update(stale)
            self.entries = {caller: w.OTHER for caller in self.entries}
            self.refused(self.run_deploy(), "handoff-unresolved")
            self.absent("sas")
            self.assertEqual(self.protocol_writes(), [])
            self.assertFalse([e for e in self.log if e[0] == "github" and "/issues" in e[1]])
        with self.subTest("stale entries alone refuse"):
            self.fresh()
            self.entries["ph-power.yml"] = w.OTHER
            self.refused(self.run_deploy(), "handoff-unresolved")
        with self.subTest("finalize allowed"):
            self.fresh()
            self.sha = w.OLD
            self.tags.update(stale)
            self.inputs["finalize_handoff"] = True
            # Issue 83: a recovery tag beside a completed journal is not a handoff awaiting finalize.
            self.refused(self.run_deploy(), "finalize-unverified")
            self.assertIn("finalize_handoff: callers and host verified", self.stdout)
            self.absent("untag")
            self.absent("command", "sfctl", "complete-upgrade")
        with self.subTest("resume allowed"):
            self.fresh()
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
            self.ok(self.run_deploy())
            self.assertIn("mode: resume", self.stdout)
        with self.subTest("rollback allowed"):
            self.fresh()
            self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
            self.ok(self.run_deploy())
            self.assertIn("mode: rollback", self.stdout)
            self.at("untag")
        for entry in self.log:
            if entry[0] == "github":
                self.assertNotIn("/issues", entry[1])

    def test_first_install_not_blocked(self):
        self.first_install_world()
        self.ok(self.run_deploy())
        self.assertNotIn("handoff-unresolved", self.stdout)
        self.at("pin")
        self.at("command", "sf-host-agent", "fetch", w.NEW, "--prepare-only")

    def test_rebuilt_host_awaiting_restore_refused(self):
        for event in ("push", "workflow_dispatch"):
            with self.subTest(event=event):
                self.fresh()
                self.event_name, self.power = event, "deallocated"
                self.vm = dict(self.vm, vmId=w.NEW_GUID, timeCreated=(self.now - timedelta(hours=2)).isoformat())
                self.tags["sf-delivery-recipient"] = w.RECIPIENT + ";vm=" + w.NEW_GUID
                self.kit = {"last-op": None, "last-backup": None, "service-op": None}
                self.refused(self.run_deploy(), "host-uninitialized")
                begin = self.index(lambda e: e[0] == "plan" and e[1] == "host")
                touched = [e[0] if e[0] != "command" else e[1][:2] for e in self.log[begin + 1:]
                           if e[0] in ("start", "tags", "sas", "command", "pin", "encrypt", "write", "apply", "deallocate")]
                self.assertEqual(touched[:4], ["tags", "start", ("sfctl", "status"), ("sfctl", "health")], self.log)
                self.assertEqual(touched[4:], ["tags", "deallocate", "write"])  # lapse write, power restore, stop record
                self.assertEqual(self.protocol_writes(), [])
                self.absent("sas")
                self.absent("command", "backup.sh")
                self.assertIn("host-uninitialized", self.alert_kinds())

    def test_unhealthy_initialized_host_still_deploys(self):
        self.health = {"healthy": False, "checks": {"compose": False}}
        self.hooks["upgrade"] = lambda: self.health.update(healthy=True, checks={"compose": True})
        self.ok(self.run_deploy())
        self.at("command", "sfctl", "upgrade", w.NEW)
        self.assertEqual(self.tags["sf-approved-sha"], w.NEW)

    def test_a_health_refusal_claims_a_rollback_only_when_the_kit_recorded_one(self):
        def sick():
            self.health = {"healthy": False, "checks": {"compose": False}}
        with self.subTest("upgrade returned, then the host is unhealthy"):
            self.hooks["upgrade"] = sick
            error = self.run_deploy()
            self.refused(error, "deploy-failed")
            self.assertIn("nothing was rolled back", str(error))
        with self.subTest("first install"):
            self.fresh()
            self.first_install_world()
            sick()
            error = self.run_deploy()
            self.refused(error, "deploy-failed")
            self.assertIn("nothing was rolled back", str(error))
        with self.subTest("the kit rolled back"):
            self.fresh()
            self.upgrade_exit = 1
            error = self.run_deploy()
            self.refused(error, "deploy-failed")
            self.assertIn("the kit rolled back", str(error))
        with self.subTest("the kit refused before it wrote its journal"):
            self.fresh()
            self.upgrade_exit = 1
            before, status = copy.deepcopy(self.kit["last-op"]), deploy.runcmd.kit_status
            with mock.patch.object(deploy.runcmd, "kit_status", lambda t: {**(status(t) or {}), "last-op": before}):
                error = self.run_deploy()
            self.refused(error, "deploy-failed")
            self.assertIn("recorded no rollback", str(error))

    def restored(self):
        self.kit = {"last-op": {"operation": "restore", "phase": "complete", "completed_at": self.until(-1)},
                    "last-backup": None, "service-op": None}

    def test_restored_host_takes_backup_before_upgrade(self):
        with self.subTest("backup with --vm-id precedes the upgrade"):
            self.restored()
            self.ok(self.run_deploy())
            backup = self.at("command", "backup.sh", "--reason", "pre-upgrade", "--target", w.TARGET, "--vm-id", w.vm_id())
            self.assertLess(backup, self.at("command", "sfctl", "upgrade"))
            delivery = self.log[self.at("command", "sfctl", "set-backup-credential")]
            self.assertFalse(delivery[2]["canary"])
        with self.subTest("allow_stale_backup refused"):
            self.fresh()
            self.restored()
            self.inputs["allow_stale_backup"] = True
            self.refused(self.run_deploy(), "invalid-input")
            self.absent("sas")
        with self.subTest("a failed backup stops before the upgrade"):
            self.fresh()
            self.restored()
            self.failing.add("backup")
            self.refused(self.run_deploy(), "deploy-failed")
            self.absent("command", "sfctl", "upgrade")
            self.assertEqual(self.protocol_writes(), [])
        with self.subTest("a backup the re-read status does not show stops before the upgrade"):
            self.fresh()
            self.restored()
            self.hooks["backup"] = lambda: self.hooks.__setitem__("status", lambda: self.kit.update({"last-backup": None}))
            self.refused(self.run_deploy(), "deploy-failed")
            self.at("command", "backup.sh", "--reason", "pre-upgrade")
            self.absent("command", "sfctl", "upgrade")
            self.assertEqual(self.protocol_writes(), [])

    def test_allow_stale_backup_needs_recent_offsite_backup(self):
        cases = {"no off-site backup receipt": (None, "deploy-failed"),
                 "off-site backup older than 24 h": (timedelta(hours=25), "deploy-failed"),
                 "off-site backup younger than 24 h": (timedelta(hours=1), None)}
        for name, (age, reason) in cases.items():
            with self.subTest(name):
                self.fresh()
                self.inputs["allow_stale_backup"] = True
                self.failing.add("backup")
                if age is not None:
                    record = self.backup(self.now - age)
                    self.records[record["backup_id"] + ".json"] = record
                error = self.run_deploy()
                if reason:
                    self.refused(error, reason)
                    self.absent("command", "sfctl", "upgrade")
                    self.assertEqual(self.protocol_writes(), [])
                else:
                    self.ok(error)
                    self.assertIn("allow_stale_backup with an off-site backup younger than 24 h", self.stdout)
                    self.at("command", "sfctl", "upgrade", w.NEW)

    def test_previous_upgrade_unresolved_refused_before_mint(self):
        self.kit["last-op"] = w.journal("installing", candidate=w.OTHER, previous=w.OLD)
        self.refused(self.run_deploy(), "previous-upgrade-unresolved")
        self.absent("sas")
        self.absent("encrypt")
        self.absent("command", "sfctl", "set-backup-credential")
        self.maintenance_cleared()

    def test_previous_upgrade_unresolved_guidance_names_finalize(self):
        # Issue 83 P-E: tags cleared and callers merged, journal still awaiting handoff for the approved SHA.
        self.sha, self.deploy_pin = w.OTHER, (w.OTHER, "v0.0.9")
        self.tags["sf-approved-sha"] = w.NEW
        self.entries = {caller: w.NEW for caller in self.entries}
        self.kit["last-op"] = w.journal("healthy-awaiting-handoff", candidate=w.NEW, previous=w.OLD)
        error = self.run_deploy()
        self.refused(error, "previous-upgrade-unresolved")
        self.assertIn("finalize_handoff=true at " + w.NEW, str(error))
        self.absent("sas")
        self.absent("command", "sfctl", "upgrade")
        with self.subTest("journal installing: the generic guidance"):
            self.fresh()
            self.sha, self.deploy_pin = w.OTHER, (w.OTHER, "v0.0.9")
            self.kit["last-op"] = w.journal("installing", candidate=w.OTHER, previous=w.OLD)
            error = self.run_deploy()
            self.refused(error, "previous-upgrade-unresolved")
            self.assertNotIn("finalize_handoff=true", str(error))


class FirstInstallTests(DeployTestCase):
    def setUp(self):
        super().setUp()
        self.first_install_world()

    def resume_world(self, run="201"):
        """Run 2 of an interrupted first install: same SHA re-renders the same bytes."""
        self.new_run(run)
        self.resume_render = self.fresh_render
        self.data_disk = "mounted-existing"

    def test_first_install_pins_after_create_before_delivery(self):
        self.ok(self.run_deploy())
        create, pin = self.at("apply", "host"), self.at("pin")
        self.assertLess(create, pin)
        self.assertLess(pin, self.at("command", "sf-host-agent", "fetch"))
        self.assertLess(pin, self.at("sas"))
        self.assertLess(pin, self.at("encrypt", "join-key"))
        self.assertIn("recipient pin: pinned-new", self.stdout)
        self.assertEqual(self.writes().count("pin-" + w.NEW_GUID + ".json"), 1)
        self.assertEqual(self.tags["sf-delivery-recipient"], w.RECIPIENT + ";vm=" + w.NEW_GUID)
        with self.subTest("retry-later is polled at most PIN_POLLS times"):
            self.fresh()
            self.first_install_world()
            self.pin_modes = ["retry-later"] * (deploy.PIN_POLLS + 1)
            self.refused(self.run_deploy(), "retry-later")
            self.assertEqual(self.names().count("pin"), deploy.PIN_POLLS)
            self.assertEqual([e for e in self.log if e[0] == "sleep"], [("sleep", 60)] * (deploy.PIN_POLLS - 1))
            self.absent("sas")
            self.absent("command", "sf-host-agent", "fetch")

    def test_cloud_init_running_is_polled_like_pin_retry(self):
        def status_reads():
            return [e for e in self.log if e[0] == "command" and e[1][:2] == ("sf-host-agent", "status")]
        with self.subTest("cloud-init finishes on read 20"):
            self.cloud_init_modes = ["running"] * 19
            self.ok(self.run_deploy())
            self.assertEqual([e for e in self.log if e[0] == "sleep"], [("sleep", 60)] * 19)
            self.assertEqual(self.names().count("pin"), 1)
            self.assertLess(self.index(lambda e: e[0] == "command" and e[1][:2] == ("sf-host-agent", "status")), self.at("pin"))
            self.assertGreaterEqual(len(status_reads()), 20)
        with self.subTest("cloud-init still running after PIN_POLLS reads"):
            self.fresh()
            self.first_install_world()
            self.cloud_init_modes = ["running"] * (deploy.PIN_POLLS + 1)
            error = self.run_deploy()
            self.refused(error, "retry-later")
            self.assertIn("install is resumable", str(error))
            self.assertEqual(len(status_reads()), deploy.PIN_POLLS)
            self.assertEqual([e for e in self.log if e[0] == "sleep"], [("sleep", 60)] * (deploy.PIN_POLLS - 1))
            self.absent("pin")
            self.absent("sas")
            self.absent("command", "sf-host-agent", "fetch")

    def test_delivery_without_pin_refused(self):
        for name, tag in (("absent tag", None), ("stale vm=", w.RECIPIENT + ";vm=" + str(w.uuid.UUID(int=9)))):
            with self.subTest(name):
                self.fresh()
                if tag is None:
                    del self.tags["sf-delivery-recipient"]
                else:
                    self.tags["sf-delivery-recipient"] = tag
                self.refused(self.run_deploy(), "recipient-mismatch")
                self.absent("encrypt")
                self.absent("command", "sfctl", "set-backup-credential")
                self.assertIn("recipient-mismatch", self.alert_kinds())
                self.maintenance_cleared()

    def test_first_install_order_through_agent(self):
        self.ok(self.run_deploy())
        order = [self.at("apply", "host"), self.at("write", "install-" + w.NEW_GUID + ".json"),
                 self.at("command", "sf-host-agent", "status"), self.at("command", "sf-host-agent", "recipient"),
                 self.at("command", "sf-host-agent", "fetch", w.NEW, "--prepare-only"), self.at("sas"),
                 self.at("command", "sfctl", "set-backup-credential"), self.at("encrypt", "join-key")]
        self.assertEqual(order, sorted(order), self.log)
        self.assertFalse([e for e in self.log[:order[4]] if e[0] == "command" and e[1][0] == "sfctl"])
        self.assertLess(order[-1], self.at("command", "sfctl", "join-tailnet"))
        self.maintenance_cleared()
        self.absent("deallocate")
        self.assertEqual(self.power, "running")

    def test_host_of_another_source_repository_refuses_before_the_fetch(self):
        self.agent_source = "example-fork/software-factory"
        self.refused(self.run_deploy(), "source-mismatch")
        self.absent("command", "sf-host-agent", "fetch")
        self.absent("sas")
        self.at("alert", "deploy-failed", w.NEW)

    def test_a_failed_host_apply_names_the_code_of_azure(self):
        real = w.terraform.tf

        def tf(directory, *args, **kwargs):
            if args[0] == "apply" and Path(directory).name == "host":
                raise context.WorkflowError("terraform-failed", "saved plan operation", "Azure error code AllocationFailed")
            return real(directory, *args, **kwargs)
        with mock.patch.object(w.terraform, "tf", tf):
            self.refused(self.run_deploy(), "deploy-failed")
        self.assertIn("refused: refused: deploy-failed: host apply: terraform-failed (Azure error code AllocationFailed)", self.stdout.splitlines())

    def test_a_vm_that_azure_left_failed_is_replaced_only_after_the_operator_deleted_it(self):
        """Azure created the VM and then failed it: Terraform taints it, and the run wrote only the render record."""
        self.records["render-100-1.json"] = {"custom_data": w.CUSTOM_OLD, "agent_sha256": w.azure.agent_digest(w.CUSTOM_OLD), "run_id": "100", "attempt": "1"}
        self.vm_present = self.in_state = True
        tainted = json.loads((FIXTURES / "plan-resume-existing-vm.json").read_text())
        tainted["resource_changes"][0]["change"]["actions"] = ["delete", "create"]
        self.plan_override = tainted
        refusal = self.run_deploy()
        self.refused(refusal, "plan-refused")
        self.assertIn("if Azure shows the VM as Failed, follow B4 of docs/operator/first-deploy.md", str(refusal))
        self.assert_untouched()
        # B4: the operator deleted the VM and both disks. Terraform's state still names the VM and the data disk.
        self.new_run()
        self.plan_override, self.vm_present = None, False
        self.state_addresses.extend([w.VM_ADDRESS, "module.host.azurerm_managed_disk.data"])
        self.ok(self.run_deploy())
        self.assertIn("continuing after a host apply that created no VM; the data disk is gone", self.stdout)
        self.assertIn("host plan: plan-guard passed", self.stdout)
        self.assertEqual(self.records["install-" + w.NEW_GUID + ".json"]["new_data_disk"], w.DISK_UNIQUE)

    def test_first_install_without_agent_refuses(self):
        self.agent_present = False
        self.refused(self.run_deploy(), "agent-unavailable")
        self.assertIn("agent-unavailable", self.alert_kinds())
        self.absent("sas")
        self.absent("encrypt")
        self.absent("pin")
        self.absent("command", "sfctl")

    def test_guard_5_plans_a_resume_with_the_bytes_in_the_state(self):
        self.interrupt_on("applied-host")
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        start = len(self.log)
        self.resume_world()
        self.ok(self.run_deploy())
        self.assertNotIn("guard 5: no recorded custom_data", self.stdout)
        first = next(e for e in self.log[start:] if e[0] == "plan" and e[1] == "host")
        self.assertEqual(first, ("plan", "host", self.label(w.CUSTOM_FRESH), False, False, "deploy", "target"))

    def test_first_install_interrupted_after_create_resumes(self):
        self.interrupt_on("applied-host")
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        self.absent("write", "install-" + w.NEW_GUID + ".json")
        self.at("alert", "host-run-cancelled", "200-1")
        start = len(self.log)
        self.resume_world()
        self.state_custom_data = False  # the interrupted apply left no accepted bytes in the state
        self.ok(self.run_deploy())
        second = self.log[start:]
        self.assertIn("guard 5: no recorded custom_data", self.stdout)
        plans = [e for e in second if e[0] == "plan" and e[1] == "host"]
        self.assertIn(("plan", "host", "fresh", False, False, "deploy", "target"), plans)
        self.assertIn("recipient pin: pinned-resume", self.stdout)
        receipt = self.records["install-" + w.NEW_GUID + ".json"]
        self.assertEqual((receipt["custom_data"], receipt["source"]), (w.CUSTOM_FRESH, "resume-render"))
        apply_host = self.at("apply", "host", start=start)
        pin, record = self.at("pin", start=start), self.at("write", "install-" + w.NEW_GUID + ".json", start=start)
        fetch = self.at("command", "sf-host-agent", "fetch", w.NEW, "--prepare-only", start=start)
        self.assertEqual([apply_host, record, pin, fetch, self.at("sas", start=start)],
                         sorted([apply_host, record, pin, fetch, self.at("sas", start=start)]))
        self.assertEqual(self.created, 1)
        self.assertEqual(self.agent_status()["data_disk"], "mounted-existing")
        for command in self.commands():
            self.assertFalse(any(word in " ".join(command) for word in ("mkfs", "format", "wipefs")), command)

    def test_finalize_handoff_without_approved_installation_refused(self):
        for path in ("fresh", "resume"):
            with self.subTest(path=path):
                self.fresh()
                self.first_install_world()
                if path == "resume":
                    self.interrupt_on("applied-host")
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_deploy()
                    self.resume_world()
                start = len(self.log)
                self.inputs["finalize_handoff"] = True
                self.refused(self.run_deploy(), "handoff-unresolved")
                second = self.log[start:]
                for kind in ("plan", "apply", "pin", "sas", "encrypt"):
                    self.assertEqual([e for e in second if e[0] == kind], [], (kind, second))
                self.assertFalse(any(e[0] == "command" and e[1][:2] == ("sfctl", "set-backup-credential") for e in second))

    def test_render_record_written_before_apply(self):
        self.ok(self.run_deploy())
        render = self.index(lambda e: e[0] == "write" and e[1].startswith("render-200-1"))
        self.assertNotEqual(render, -1)
        self.assertLess(render, self.at("apply", "host"))
        self.assertEqual(self.records["render-200-1.json"]["custom_data"], w.CUSTOM_FRESH)

    def test_first_install_interrupted_after_pin_keeps_pin(self):
        self.interrupt_on("pinned")
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        self.maintenance_cleared()
        start = len(self.log)
        self.resume_world()
        self.ok(self.run_deploy())
        second = self.log[start:]
        # Only maintenance writes and the final approved-SHA write (the install now completes): the pin is kept.
        self.assertFalse([e for e in second if e[0] == "tags" and set(e[1]) not in ({"sf-maintenance-until"}, {"sf-approved-sha"}, {"expires"}, {"sf-public-ip"})])
        self.assertIn("recipient pin: kept", self.stdout)
        self.assertEqual(self.writes().count("pin-" + w.NEW_GUID + ".json"), 1)
        self.at("command", "sf-host-agent", "fetch", w.NEW, "--prepare-only", start=start)
        self.at("command", "sfctl", "set-backup-credential", start=start)

    def test_first_install_interrupted_after_fetch_resumes(self):
        self.interrupt_on("sas")
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        self.assertIn("install-phase-" + w.NEW_GUID + "-fetched.json", self.records)
        start = len(self.log)
        self.resume_world()
        self.ok(self.run_deploy())
        second = self.log[start:]
        self.assertIn("recipient pin: kept", self.stdout)
        self.assertEqual(self.writes().count("pin-" + w.NEW_GUID + ".json"), 1)
        self.assertFalse([e for e in second if e[0] == "tags" and "sf-delivery-recipient" in e[1]])
        self.assertFalse([e for e in second if e[0] == "command" and e[1][:2] == ("sf-host-agent", "fetch")])
        self.at("command", "sf-host-agent", "status", start=start)
        self.at("command", "sfctl", "set-backup-credential", start=start)
        self.assertLess(self.at("command", "backup.sh", start=start), self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1]))
        self.assertEqual(self.tags["sf-approved-sha"], w.NEW)

    def test_first_install_resume_consistency_checks(self):
        phase = "install-phase-" + w.NEW_GUID + "-"
        with self.subTest("phase records from another SHA"):
            self.interrupt_on("sas")
            with self.assertRaises(KeyboardInterrupt):
                self.run_deploy()
            self.records[phase + "pinned.json"]["sha"] = w.OTHER
            start = len(self.log)
            self.resume_world()
            self.power = "deallocated"
            self.refused(self.run_deploy(), "install-sha-changed")
            # After a destroy with a backup, select_path refuses a new install, so the advice to remove has a condition.
            self.assertIn("only if its applications were never started, you can instead remove this host", self.stdout)
            self.assertFalse([e for e in self.log[start:] if e[0] in ("start", "tags", "apply", "command", "write", "sas", "encrypt")])
            self.assertEqual(self.power, "deallocated")
        with self.subTest("fetched recorded while the host is at another SHA"):
            self.fresh()
            self.first_install_world()
            self.interrupt_on("sas")
            with self.assertRaises(KeyboardInterrupt):
                self.run_deploy()
            self.assertIn(phase + "fetched.json", self.records)
            start = len(self.log)
            self.resume_world()
            self.agent_current = w.OTHER
            self.refused(self.run_deploy(), "install-records-disagree")
            self.assertFalse([e for e in self.log[start:] if e[0] in ("sas", "encrypt")])
        with self.subTest("fetch --prepare-only that did not prepare"):
            self.fresh()
            self.first_install_world()
            self.prepared = False
            self.refused(self.run_deploy(), "deploy-failed")
            self.assertNotIn(phase + "fetched.json", self.records)
            self.absent("sas")
        with self.subTest("post-apply VM identity differs from the apply result"):
            self.fresh()
            self.first_install_world()
            real = deploy.completed_installation

            def swapped(target):  # host_apply's last read; the VM is replaced before deploy's own vm_show
                self.vm = dict(self.vm, vmId=str(w.uuid.UUID(int=99)))
                return real(target)
            with mock.patch.object(deploy, "completed_installation", swapped):
                error = self.run_deploy()
            self.assertIsInstance(error, context.WorkflowError)
            self.assertEqual((error.outcome, error.reason), ("invalid-state", "post-apply VM identity mismatch"))
            self.absent("pin")
            self.assertFalse([name for name in self.writes() if name.startswith("install-")])
        with self.subTest("protocol tags appearing before the approved write"):
            self.fresh()
            self.first_install_world()
            self.hooks["backup"] = lambda: self.tags.update({"sf-recovery-sha": w.OTHER})
            self.refused(self.run_deploy(), "tags-changed")
            self.assertEqual(self.approved_writes(), [])
            self.assertNotIn("install-complete-" + w.NEW_GUID + ".json", self.records)
            self.assertEqual(self.manifests(), [])

    def test_first_install_resume_unproven_refuses(self):
        self.interrupt_on("applied-host")
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        start = len(self.log)
        self.resume_world()
        self.pin_modes = ["unproven"]
        self.refused(self.run_deploy(), "recipient-unproven")
        second = self.log[start:]
        self.assertFalse([e for e in second if e[0] in ("sas", "encrypt")])
        self.assertFalse([e for e in second if e[0] == "command" and e[1][:2] == ("sf-host-agent", "fetch")])
        self.assertFalse([e for e in second if e[0] == "output" or e == ("join-key-output",)])
        self.assertIn("recipient-unproven", self.alert_kinds())

    def test_first_install_confirms_no_vm_and_renders_for_new_vm(self):
        self.ok(self.run_deploy())
        show, state, disks = self.at("vm_show"), self.at("state-list"), self.at("disk-list")
        guard = self.at("plan", "host")
        self.assertLess(max(show, state, disks), guard)
        self.assertEqual(self.log[guard], ("plan", "host", None, True, False, "deploy", "target"))
        receipt = self.records["install-" + w.NEW_GUID + ".json"]
        self.assertEqual(receipt["custom_data"], w.CUSTOM_FRESH)
        self.assertEqual(receipt["agent_sha256"], w.azure.agent_digest(w.CUSTOM_FRESH))
        self.assertEqual((receipt["source"], receipt["new_data_disk"]), ("fresh-render", w.DISK_UNIQUE))

    def test_step3_receipt_names_only_a_disk_the_same_apply_created(self):
        """Issue 133: ph-teardown may delete that disk without a backup, so any doubt records None and the install goes on."""
        short = "install-" + w.NEW_GUID + ".json"
        kept = {"id": "/subscriptions/x/disks/example-data", "name": "example-data", "uniqueId": "old"}

        def vm_lost_during_a_resume():
            # select_path saw a VM, so it did not check for disks; the VM is gone when host_apply looks again.
            self.vm_present, self.in_state = False, False
            self.disks.append(kept)
            self.hooks.pop("apply-tailnet")
        for name in ("the disk was kept", "the disk list fails", "two disks match"):
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                if name == "the disk was kept":
                    self.hooks["apply-tailnet"] = vm_lost_during_a_resume
                elif name == "the disk list fails":
                    self.hooks["applied-host"] = lambda: setattr(self, "disks", None)
                else:
                    self.hooks["applied-host"] = lambda: self.disks.append(kept)
                self.ok(self.run_deploy())
                self.assertIsNone(self.records[short]["new_data_disk"])

    def test_only_a_plain_create_of_an_empty_disk_counts_as_new(self):
        def named(actions, option="Empty", address="module.host.azurerm_managed_disk.data"):
            return deploy.terraform._created_data_disk({"resource_changes": [
                {"address": address, "change": {"actions": actions, "after": {"name": "example-data", "create_option": option}}}]})
        self.assertEqual(named(["create"]), "example-data")
        for actions in (["no-op"], ["update"], ["delete", "create"], ["create", "delete"]):
            self.assertIsNone(named(actions), actions)
        self.assertIsNone(named(["create"], option="Copy"))
        self.assertIsNone(named(["create"], address="module.host.azurerm_managed_disk.other"))
        self.assertIsNone(deploy.terraform._created_data_disk({"resource_changes": [
            {"address": "module.host.azurerm_managed_disk.data", "change": {"actions": ["delete"], "after": None}}]}))

    def test_join_marker_precedes_the_join_key(self):
        real = deploy.join_key

        def dies(job, recipient):
            raise KeyboardInterrupt()
        with mock.patch.object(deploy, "join_key", dies), self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        self.assertIn("install-joining-" + w.NEW_GUID + ".json", self.records)
        self.assertNotIn("install-phase-" + w.NEW_GUID + "-joined.json", self.records)
        self.assertFalse(deploy.never_held_data(w.TARGET, [n for n in self.records if n.startswith("install-")]))
        self.assertIs(deploy.join_key, real)
        self.resume_world()
        self.ok(self.run_deploy())

    def test_recipient_checked_before_every_envelope(self):
        with self.subTest("SAS envelope (upgrade)"):
            self.fresh()
            self.agent_recipient = w.OTHER_RECIPIENT
            self.refused(self.run_deploy(), "recipient-mismatch")
            self.absent("encrypt")
            self.absent("command", "sfctl", "set-backup-credential")
        with self.subTest("join-key envelope (first install)"):
            self.fresh()
            self.first_install_world()
            calls = []

            def recipient():
                calls.append(1)
                if len(calls) == 3:  # pin, SAS delivery, then the join-key check
                    self.agent_recipient = w.OTHER_RECIPIENT
            self.hooks["agent-recipient"] = recipient
            self.refused(self.run_deploy(), "recipient-mismatch")
            self.at("encrypt", "sas")
            self.absent("encrypt", "join-key")
            self.absent("join-key-output")

    def test_join_key_encrypt_failure_retry_is_safe(self):
        self.failing.add("join-key-encrypt")
        self.refused(self.run_deploy(), "join-key-encrypt-failed")
        self.assertIn("deploy-failed", self.alert_kinds())
        start = len(self.log)
        self.resume_world()
        self.ok(self.run_deploy())
        self.at("join-key-output", start=start)
        self.at("encrypt", "join-key", start=start)
        self.assertFalse([e for e in self.log[start:] if e[0] == "sas"])  # delivered once, in run 1
        summary = Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text()
        for text in (self.stdout, summary):
            self.assertNotIn("tskey-auth-fixture-secret", text)

    def test_first_install_selection(self):
        cases = {
            "parked target with a retained data disk": (lambda: (setattr(self, "target_status", "parked"),
                                                                  self.state_addresses.append("module.host.azurerm_managed_disk.data[0]")),
                                                         "restore-required"),
            "active target with the data disk only in state": (
                lambda: self.state_addresses.append("module.host.azurerm_managed_disk.data[0]"), "restore-required"),
            "parked target with clean state": (lambda: setattr(self, "target_status", "parked"), "restore-required"),
            "managed disk in the host resource group": (lambda: self.disks.append({"name": "example-data"}), "restore-required"),
            "prior backup receipt": (lambda: self.records.update({"backup-200-" + "a" * 32 + ".json": {}}), "restore-required"),
            "prior kit backup receipt": (lambda: self.records.update({"a" * 32 + ".json": self.backup(self.now - timedelta(days=3))}),
                                         "restore-required"),
            "prior ph-ops SAS receipt": (lambda: self.records.update({"sas-100-1.json": {}}), "restore-required"),
            "prior ph-ops start receipt": (lambda: self.records.update({"start-100-1.json": {}}), "restore-required"),
            "prior stop receipt": (lambda: self.records.update({"stop-100-1.json": {}}), "restore-required"),
            "VM with a render record and a backup-* receipt but no backed-up phase": (
                lambda: (setattr(self, "vm_present", True),
                         self.records.update({"render-100-1.json": {}, "backup-100-1-" + "a" * 32 + ".json": {}})),
                "restore-required"),
            "VM with a render record and a kit backup receipt but no backed-up phase": (
                lambda: (setattr(self, "vm_present", True),
                         self.records.update({"render-100-1.json": {}, "a" * 32 + ".json": self.backup(self.now - timedelta(days=3))})),
                "restore-required"),
            "install-complete receipt": (lambda: self.records.update({"install-complete-" + w.GUID + ".json": {"sha": w.OLD}}),
                                         "restore-required"),
            "VM without sf-approved-sha and no records": (lambda: setattr(self, "vm_present", True), "restore-required"),
            "receipt listing error": (lambda: self.failing.add("list"), "install-state-unreadable"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                change()
                self.refused(self.run_deploy(), reason)
                self.assert_untouched()
                self.absent("plan", "host")
        proof = {"uninitialized": {"vm_guid": w.GUID}}
        stopped = {"install-" + w.GUID + ".json": {"vm_id": w.GUID, "custom_data": w.CUSTOM_OLD}, "sas-100-1.json": {},
                   "install-phase-" + w.GUID + "-delivered.json": {"sha": w.OLD}, "start-100-1.json": {},
                   "stop-100-1.json": {"initialized": False}, "destroy-auth-110-1.json": proof, "destroy-110-1.json": proof}
        with self.subTest("issue 133: reinstall after an uninitialized host was destroyed"):
            self.fresh()
            self.first_install_world()
            self.records.update(stopped)
            self.ok(self.run_deploy())
        backed = {"backup": {"vm_id": w.vm_id()}}
        for name, change in (
                ("the destroyed host held data", lambda: self.records.update({"destroy-auth-110-1.json": backed, "destroy-110-1.json": backed})),
                ("the removed VM is another one", lambda: self.records.update({key: {"uninitialized": {"vm_guid": w.NEW_GUID}}
                                                                              for key in ("destroy-auth-110-1.json", "destroy-110-1.json")})),
                ("a second VM was installed", lambda: self.records.update({"install-00000000-0000-0000-0000-000000000000.json": {}})),
                # This destroy asked a host that had not joined; it says nothing about what happened after a join.
                ("a joined phase", lambda: self.records.update({"install-phase-" + w.GUID + "-joined.json": {}})),
                ("a join of another VM", lambda: self.records.update({"install-joining-" + w.NEW_GUID + ".json": {}})),
                ("an initialized phase", lambda: self.records.update({"install-phase-" + w.GUID + "-initialized.json": {}})),
                ("a kit backup receipt", lambda: self.records.update({"a" * 32 + ".json": self.backup(self.now - timedelta(days=3))})),
                ("the data disk is still in state", lambda: self.state_addresses.append("module.host.azurerm_managed_disk.data")),
                ("a disk is still in the resource group", lambda: self.disks.append({"name": "example-data"}))):
            with self.subTest("issue 133: no reinstall: " + name):
                self.fresh()
                self.first_install_world()
                self.records.update(stopped)
                change()
                self.refused(self.run_deploy(), "restore-required")
                self.assert_untouched()
        never_attached = {"id": w.DISK_ID.replace("resourceGroups/rg-example", "resourceGroups/RG-EXAMPLE"), "name": "example-data", "uniqueId": w.DISK_UNIQUE,
                          "diskState": "Unattached", "creationData": {"createOption": "Empty"}, "managedBy": None}
        in_state = "module.host.azurerm_managed_disk.data"

        def failed_apply(records=(), disks=(never_attached,), state=(in_state,), state_disk=w.DISK_ID):
            self.fresh()
            self.first_install_world()
            self.records.update({"render-100-1.json": {}, **dict(records)})
            self.disks.extend(copy.deepcopy(list(disks)))
            self.state_addresses.extend(state)
            self.state_disk_id = state_disk
        elsewhere = w.DISK_ID.replace(w.SUBSCRIPTION, "00000000-0000-0000-0000-000000000000")
        for name, options, unique in (
                ("the empty disk is kept", {}, w.DISK_UNIQUE),
                ("a reinstall after a proved destroy", {"records": stopped}, w.DISK_UNIQUE),
                ("the operator deleted the empty disk", {"disks": ()}, w.DISK_UNIQUE)):
            with self.subTest("issue 137: retry: " + name):
                failed_apply(**options)
                self.ok(self.run_deploy())
                self.assertIn("continuing after a host apply that created no VM", self.stdout)
                self.assertEqual(self.records["install-" + w.NEW_GUID + ".json"]["new_data_disk"], unique)
        for name, options in (
                ("attached once, new spelling", {"disks": ({**never_attached, "lastOwnershipUpdateTime": "2026-01-01T00:00:00Z"},)}),
                ("attached once, old spelling", {"disks": ({**never_attached, "LastOwnershipUpdateTime": "2026-01-01T00:00:00Z"},)}),
                ("attached now", {"disks": ({**never_attached, "managedBy": "/subscriptions/x/vm"},)}),
                ("reserved", {"disks": ({**never_attached, "diskState": "Reserved"},)}),
                ("a copied disk", {"disks": ({**never_attached, "creationData": {"createOption": "Copy"}},)}),
                ("no creation data", {"disks": ({k: v for k, v in never_attached.items() if k != "creationData"},)}),
                ("no unique ID", {"disks": ({**never_attached, "uniqueId": ""},)}),
                ("a second disk", {"disks": (never_attached, {**never_attached, "uniqueId": "other"})}),
                ("the disk is not in state", {"state": ()}),
                ("another disk than the one in state", {"state_disk": w.DISK_ID + "-2"}),
                ("the disk in state is in another subscription", {"state_disk": elsewhere, "disks": ()}),
                ("the disk in state has no ID", {"state_disk": None, "disks": ()}),
                ("a joined phase", {"records": {"install-phase-" + w.GUID + "-joined.json": {}}}),
                ("a kit backup receipt", {"records": {"a" * 32 + ".json": self.backup(self.now - timedelta(days=3))}}),
                ("an unproved earlier install", {"records": {"install-" + w.GUID + ".json": {}}})):
            with self.subTest("issue 137: no retry: " + name):
                failed_apply(**options)
                self.refused(self.run_deploy(), "restore-required")
                self.assert_untouched()
                self.absent("plan", "host")
        with self.subTest("issue 137: no retry without a render record"):
            failed_apply()
            del self.records["render-100-1.json"]
            self.refused(self.run_deploy(), "restore-required")
        with self.subTest("completed_installation never returns False for a read error"):
            self.fresh()
            self.first_install_world()
            self.assertIs(deploy.completed_installation(w.TARGET), False)
            self.records["install-complete-" + w.GUID + ".json"] = {"sha": w.OLD}
            self.assertIs(deploy.completed_installation(w.TARGET), True)
            self.failing.add("list")
            with self.assertRaises(context.WorkflowError) as caught:
                deploy.completed_installation(w.TARGET)
            self.assertEqual(caught.exception.reason, "install-state-unreadable")

    def test_install_records(self):
        receipt = "install-" + w.NEW_GUID + ".json"
        with self.subTest("fresh apply, phases after effects, install-complete after the readback"):
            self.ok(self.run_deploy())
            self.assertLess(self.at("apply", "host"), self.at("write", receipt))
            phase = "install-phase-" + w.NEW_GUID + "-"
            effects = {"pinned": self.at("pin"), "fetched": self.at("command", "sf-host-agent", "fetch"),
                       "delivered": self.at("write", "sas-200-1.json"), "joined": self.at("command", "sfctl", "join-tailnet"),
                       "initialized": self.at("command", "bash"), "backed-up": self.at("command", "backup.sh", "--reason", "nightly")}
            for name, effect in effects.items():
                self.assertLess(effect, self.at("write", phase + name + ".json"), name)
            approved = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
            self.assertLess(approved, self.at("write", "install-complete-" + w.NEW_GUID + ".json"))
            self.assertEqual(self.records["install-complete-" + w.NEW_GUID + ".json"]["sha"], w.NEW)
            self.assertEqual(len(self.manifests()), 1)
            self.assertEqual(self.records[receipt]["agent_sha256"], w.azure.agent_digest(w.CUSTOM_FRESH))
        with self.subTest("an equal record makes no write; a resume apply records the accepted bytes"):
            self.fresh()
            self.first_install_world()
            self.interrupt_on("pinned")
            with self.assertRaises(KeyboardInterrupt):
                self.run_deploy()
            start = len(self.log)
            self.resume_world()
            self.ok(self.run_deploy())
            self.assertFalse([e for e in self.log[start:] if e[:2] == ("write", receipt)])
            self.assertEqual(self.records[receipt]["custom_data"], w.CUSTOM_FRESH)
        with self.subTest("a differing record stops"):
            self.fresh()
            self.first_install_world()
            self.interrupt_on("pinned")
            with self.assertRaises(KeyboardInterrupt):
                self.run_deploy()
            self.records[receipt]["agent_sha256"] = "0" * 64
            self.resume_world()
            self.refused(self.run_deploy(), "install-records-disagree")
            self.absent("command", "sf-host-agent", "fetch")
        with self.subTest("guard 5 of an existing VM passes the receipt bytes"):
            self.fresh()
            self.ok(self.run_deploy())
            self.assertEqual(self.log[self.at("plan", "host")], ("plan", "host", "installed", False, False, "deploy", "target"))


class JoinReceiptTests(DeployTestCase):
    """Issue 83 P-F (brief 6.3, acceptance D.13): the applied-policy readback and the host join-tailnet policy receipt."""

    def setUp(self):
        super().setUp()
        self.first_install_world()

    def tailnet_plans(self, start=0):
        return [i for i, e in enumerate(self.log) if i >= start and e[:2] == ("plan", "tailnet")]

    def receipts(self):
        return [e for e in self.log if e[0] == "command" and e[1][:2] == ("sfctl", "join-receipt")]

    def assert_no_receipt_or_key(self):
        self.absent("command", "sfctl", "join-receipt")
        self.absent("join-key-output")
        self.absent("encrypt", "join-key")
        self.absent("command", "sfctl", "join-tailnet")
        self.assertNotIn("install-phase-" + w.NEW_GUID + "-joined.json", self.records)

    def assert_stopped_cleanly(self):
        self.maintenance_cleared()
        self.absent("deallocate")
        self.assertEqual(self.power, "running")
        self.assertEqual(self.approved_writes(), [])

    def test_first_install_writes_receipt_before_key(self):
        self.ok(self.run_deploy())
        digest = deploy._sha256(self.policy_text)
        lint, apply = self.at("policy-lint", "enforcing"), self.at("apply", "tailnet")
        plans = self.tailnet_plans()
        receipt = self.at("command", "sfctl", "join-receipt")
        order = [lint, plans[0], apply, plans[1], self.at("apply", "host"), plans[2], receipt, self.at("join-key-output"),
                 self.at("encrypt", "join-key"), self.at("command", "sfctl", "join-tailnet", "--policy-receipt", deploy.JOIN_RECEIPT_PATH),
                 self.at("write", "install-phase-" + w.NEW_GUID + "-joined.json")]
        self.assertEqual(order, sorted(order), self.log)
        # The join-key plan (issue_join_key) is the only tailnet plan after the receipt; the readbacks never apply.
        self.assertEqual(len(plans), 4)
        self.assertEqual(self.names().count("apply"), 3)  # tailnet, host and the join-key apply
        self.assertEqual(self.receipts(), [("command", ("sfctl", "join-receipt", "--policy-sha256", digest, "--applied-policy-sha256",
                                                        digest, "--run-id", w.RUN + "-" + w.ATTEMPT),
                                            {"protected": False, "canary": False, "name": "sf-join-receipt"})])
        self.assertEqual(self.stdout.count("tailnet policy verified (bytes)"), 2)
        self.assertIn("join-tailnet policy receipt written", self.stdout)
        summary = Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text()
        for text in (self.stdout, summary, json.dumps(self.receipts())):
            self.assertNotIn("tskey-auth-fixture-secret", text)

    def test_receipt_writer_failures(self):
        for mode in ("exit", "transport", "wrong-path", "wrong-hash", "extra", "two-lines", "not-json"):
            with self.subTest(mode=mode):
                self.fresh()
                self.first_install_world()
                self.receipt_mode = mode
                error = self.run_deploy()
                self.refused(error, "tailnet-join-receipt-unavailable")
                self.assertIn("the host receipt writer failed; the install is resumable", str(error.guidance))
                self.assertEqual(len(self.receipts()), 1)
                self.absent("join-key-output")
                self.absent("encrypt", "join-key")
                self.absent("command", "sfctl", "join-tailnet")
                self.assertNotIn("install-phase-" + w.NEW_GUID + "-joined.json", self.records)
                self.at("alert", "deploy-failed", w.NEW)
                self.assert_stopped_cleanly()
                # Resumable: the next run with a working writer completes the install.
                self.new_run()
                self.resume_render, self.data_disk, self.receipt_mode = self.fresh_render, "mounted-existing", None
                self.ok(self.run_deploy())
                self.at("command", "sfctl", "join-tailnet")
                self.assertEqual(self.tags["sf-approved-sha"], w.NEW)

    def test_policy_unverified_before_any_receipt_or_key(self):
        read = {"address": "module.tailnet.data.tailscale_devices.all", "type": "tailscale_devices", "mode": "data",
                "change": {"actions": ["read"], "before": None, "after": {}, "after_unknown": {}}}
        cases = {
            "diff on tailscale_acl": lambda: setattr(self, "acl_actions", ["update"]),
            "a read action on a data source": lambda: self.tailnet_extra.append(read),
            "before.acl bytes differ": lambda: setattr(self, "acl_live", "{ }\n"),
            "before.acl not a string": lambda: setattr(self, "acl_live", {"acls": []}),
            "before.acl not ASCII": lambda: setattr(self, "acl_live", "{}\u00a0\n"),
            "lint hash differs": self.change_policy_after_lint,
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                change()
                error = self.run_deploy()
                self.refused(error, "tailnet-policy-unverified")
                self.assertEqual(error.guidance, deploy.POLICY_UNVERIFIED)
                self.absent("apply", "host")
                self.absent("pin")
                self.assert_no_receipt_or_key()
                self.at("alert", "deploy-failed", w.NEW)
                self.assertEqual(self.approved_writes(), [])
        with self.subTest("the live policy changes between the apply and the join"):
            self.fresh()
            self.first_install_world()
            self.hooks["applied-host"] = lambda: setattr(self, "acl_live", "{\"acls\": []}\n")
            error = self.run_deploy()
            self.refused(error, "tailnet-policy-unverified")
            self.at("apply", "host")
            self.at("pin")
            self.assert_no_receipt_or_key()
            self.at("alert", "deploy-failed", w.NEW)
            self.assert_stopped_cleanly()

    def change_policy_after_lint(self):
        """The committed policy read for the tailnet plans differs from the bytes the lint passed."""
        def lint(mode, **kwargs):
            self.log.append(("policy-lint", mode))
            self.policy_text = "{\"acls\": []}\n"
        self.patch(mock.patch.object(w.terraform, "policy_lint", lint))

    def test_acl_readback_modes(self):
        with self.subTest("noop-and-committed-hash accepts normalised bytes with a no-op plan"):
            self.acl_live = "{\n}\n"
            with mock.patch.object(deploy, "ACL_READBACK", "noop-and-committed-hash"):
                self.ok(self.run_deploy())
            self.assertEqual(self.stdout.count("tailnet policy verified (noop-and-committed-hash)"), 2)
            self.at("command", "sfctl", "join-receipt", "--policy-sha256", deploy._sha256(self.policy_text))
        with self.subTest("bytes refuses the same normalised bytes"):
            self.fresh()
            self.first_install_world()
            self.acl_live = "{\n}\n"
            self.refused(self.run_deploy(), "tailnet-policy-unverified")
        for mode, change in (("noop-and-committed-hash", lambda: setattr(self, "acl_actions", ["update"])),
                             ("noop-and-committed-hash", self.change_policy_after_lint),
                             ("unknown-mode", lambda: None)):
            with self.subTest(mode=mode):
                self.fresh()
                self.first_install_world()
                change()
                with mock.patch.object(deploy, "ACL_READBACK", mode):
                    self.refused(self.run_deploy(), "tailnet-policy-unverified")
                self.assert_no_receipt_or_key()
        with self.subTest("the shipped mode"):
            self.assertEqual(deploy.ACL_READBACK, "bytes")

    def test_wrong_verified_job_sends_no_receipt(self):
        self.assertEqual(deploy.JOIN_RECEIPT_JOBS, frozenset(w.azure.PIN_JOBS))
        for job in (("ph-deploy.yml", "deploy", "plan"), ("ph-deploy.yml", "other", "production"),
                    ("ph-ops.yml", "start", "production"), ("ph-move.yml", "authorize", "production"),
                    ("ph-restore.yml", "restore", "restore")):
            with self.subTest(job=job):
                self.fresh()
                self.first_install_world()
                deploy_job = deploy.Job(w.TARGET, "ph-deploy.yml")
                deploy_job.policy_sha256 = deploy_job.applied_policy_sha256 = deploy._sha256(self.policy_text)
                with mock.patch.object(deploy.context, "job", lambda: job):
                    self.assertIsNone(deploy.join_receipt(deploy_job))
                self.assertEqual(self.log, [])
        with self.subTest("an end-to-end run whose verified job is outside the pin"):
            self.fresh()
            self.first_install_world()
            with mock.patch.object(deploy, "JOIN_RECEIPT_JOBS", frozenset()):
                self.refused(self.run_deploy(), "tailnet-join-receipt-unavailable")
            self.assert_no_receipt_or_key()
            self.assertEqual(len(self.tailnet_plans()), 2)  # the apply and its readback; no readback for a refused job

    def test_evidence_mismatch_returns_none(self):
        job = deploy.Job(w.TARGET, "ph-deploy.yml")
        with contextlib.redirect_stdout(io.StringIO()):
            deploy.policy_lint(job)
        self.assertEqual(job.policy_sha256, deploy._sha256(self.policy_text))
        with mock.patch.object(deploy, "verify_applied_policy", lambda job: setattr(job, "applied_policy_sha256", "0" * 64)):
            self.assertIsNone(deploy.join_receipt(job))
        with mock.patch.object(deploy, "verify_applied_policy", lambda job: None):
            job.policy_sha256 = job.applied_policy_sha256 = "A" * 64
            self.assertIsNone(deploy.join_receipt(job))
        self.assertFalse(self.receipts())
        with self.subTest("a failed lint leaves no evidence"):
            self.failing.add("policy-lint")
            job.policy_sha256 = "a" * 64
            with self.assertRaises(context.WorkflowError):
                deploy.policy_lint(job)
            self.assertIsNone(job.policy_sha256)

    def test_policy_lint_uses_tailnet_operator_login(self):
        """Issue 130: deploy lints with instance tailnet_operator_login (name@domain) and fails closed without it."""
        job = deploy.Job(w.TARGET, "ph-deploy.yml")
        with contextlib.redirect_stdout(io.StringIO()):
            deploy.policy_lint(job)
        self.assertEqual(self.lint_operators, ["operator@example.com"])
        for bad in (None, "octocat", "", "operator@example.com@x", "*@example.com", 7):
            with self.subTest(value=bad):
                self.log.clear()
                self.lint_operators.clear()
                if bad is None:
                    self.values.pop("tailnet_operator_login", None)
                else:
                    self.values["tailnet_operator_login"] = bad
                job.policy_sha256 = "a" * 64
                with self.assertRaises(context.WorkflowError) as caught:
                    deploy.policy_lint(job)
                self.assertEqual(caught.exception.outcome, "instance-setting-missing")
                self.assertIn("tailnet_operator_login", str(caught.exception))
                self.assertIsNone(job.policy_sha256)
                self.assertEqual(self.lint_operators, [])
                self.assertNotIn(("policy-lint", "enforcing"), self.log)

    def test_resume_after_joined_sends_no_receipt_or_key(self):
        real, stopped = self.host_command, []

        def stop_at_bootstrap(argv, protected):
            if argv[0] == "bash" and argv[1].endswith("/bootstrap.sh") and not stopped:
                stopped.append(1)
                raise KeyboardInterrupt()
            return real(argv, protected)
        with mock.patch.object(self, "host_command", stop_at_bootstrap):
            with self.assertRaises(KeyboardInterrupt):
                self.run_deploy()
        self.assertIn("install-phase-" + w.NEW_GUID + "-joined.json", self.records)
        start = len(self.log)
        self.new_run()
        self.resume_render = self.fresh_render
        self.data_disk = "mounted-existing"
        self.ok(self.run_deploy())
        second = self.log[start:]
        self.assertFalse([e for e in second if e[0] == "command" and e[1][:2] in (("sfctl", "join-receipt"), ("sfctl", "join-tailnet"))])
        self.assertNotIn(("join-key-output",), second)
        self.assertFalse([e for e in second if e[:2] == ("encrypt", "join-key")])


class TailnetNodeTests(DeployTestCase):
    """Issue 83 P-U (brief 6.8 item 2, acceptance D.15): the first install records the joined tailnet node."""

    NODE = {"tailnet_node_id": "nExample1CNTRL", "dns_name": "example.example.ts.net"}

    def setUp(self):
        super().setUp()
        self.first_install_world()

    def record_name(self):
        return "tailnet-node-" + w.NEW_GUID + ".json"

    def test_node_record_written_after_joined(self):
        self.join_stdout = json.dumps(self.NODE) + "\n"
        self.ok(self.run_deploy())
        install = self.records["install-" + w.NEW_GUID + ".json"]
        self.assertEqual(self.records[self.record_name()],
                         {"vm_id": w.NEW_GUID, "node_id": "nExample1CNTRL", "dns_name": "example.example.ts.net",
                          "run_id": install["run_id"], "attempt": install["attempt"]})
        # The joined checkpoint first: the node record is best effort and never holds it back.
        order = [self.at("command", "sfctl", "join-tailnet"), self.at("write", "install-phase-" + w.NEW_GUID + "-joined.json"),
                 self.at("write", self.record_name(), "mint")]
        self.assertEqual(order, sorted(order), self.log)
        self.assertIn("tailnet node: recorded", self.stdout)
        self.assertNotIn("tailnet node: unrecorded", self.stdout)

    def test_missing_or_invalid_node_line_is_unrecorded(self):
        for name, stdout in (("missing", ""), ("not json", "joined\n"),
                             ("extra key", json.dumps(dict(self.NODE, extra=True)) + "\n"),
                             ("bad node id", json.dumps(dict(self.NODE, tailnet_node_id="../x")) + "\n"),
                             ("bad dns name", json.dumps(dict(self.NODE, dns_name="example.example.com")) + "\n"),
                             ("two lines", (json.dumps(self.NODE) + "\n") * 2)):
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                self.join_stdout = stdout
                self.ok(self.run_deploy())
                self.assertIn("tailnet node: unrecorded", self.stdout)
                self.assertNotIn(self.record_name(), self.records)
                self.assertIn("install-phase-" + w.NEW_GUID + "-joined.json", self.records)
                self.assertIn("install-complete-" + w.NEW_GUID + ".json", self.records)

    def test_equal_record_is_a_no_op(self):
        self.join_stdout = json.dumps(self.NODE) + "\n"
        self.records[self.record_name()] = {"vm_id": w.NEW_GUID, "node_id": "nExample1CNTRL",
                                            "dns_name": "example.example.ts.net", "run_id": "99", "attempt": "1"}
        self.ok(self.run_deploy())
        self.absent("write", self.record_name())
        self.assertEqual(self.records[self.record_name()]["run_id"], "99")

    def test_record_failure_never_stops_the_install(self):
        def write_fails(*args, **kwargs):
            raise context.WorkflowError("azure-failed", "fixture")
        cases = {
            "a different node ID": lambda: self.records.update({self.record_name(): {
                "vm_id": w.NEW_GUID, "node_id": "nOther1CNTRL", "dns_name": "example.example.ts.net", "run_id": "99",
                "attempt": "1"}}),
            "the record write fails": lambda: self.patch(mock.patch.object(deploy, "write_record", side_effect=lambda *a, **k: (
                write_fails() if a[1] == "tailnet-node" else real(*a, **k)))),
        }
        real = deploy.write_record
        for name, change in cases.items():
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                self.join_stdout = json.dumps(self.NODE) + "\n"
                change()
                self.ok(self.run_deploy())
                self.assertIn("tailnet node: unrecorded (the record write failed)", self.stdout)
                self.assertIn("install-phase-" + w.NEW_GUID + "-joined.json", self.records)
                self.assertIn("install-complete-" + w.NEW_GUID + ".json", self.records)
                self.assertEqual(self.approved_writes(), [{"sf-approved-sha": w.NEW}])
                if name == "a different node ID":
                    self.assertEqual(self.records[self.record_name()]["node_id"], "nOther1CNTRL")
                else:
                    self.assertNotIn(self.record_name(), self.records)


class InstallStateTests(DeployTestCase):
    """The first install over several runs: host settings, the planned stop for the secrets, and a stop at every step."""

    HOST = "example.example.ts.net"  # world.tailnet_name

    def setUp(self):
        super().setUp()
        self.first_install_world()

    def next_run(self, run="201"):
        self.new_run(run)
        self.now += timedelta(minutes=5)
        self.resume_render, self.data_disk = self.fresh_render, "mounted-existing"

    def dies_in(self, function, when=lambda *args: True, owner=None):
        """One run that stops where `function` would do its work."""
        owner = owner or deploy
        real = getattr(owner, function)

        def stops(*args, **kwargs):
            if when(*args):
                raise KeyboardInterrupt()
            return real(*args, **kwargs)
        with mock.patch.object(owner, function, stops), self.assertRaises(KeyboardInterrupt):
            self.run_deploy()

    def dies_at_hook(self, name):
        self.interrupt_on(name)
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()

    def dies_at_phase(self, phase):
        self.dies_in("write_phase", lambda job, guid, name: name == phase)

    def count(self, *command):
        return len([c for c in self.commands() if c[:len(command)] == command])

    def totals(self):
        """(SAS deliveries, join keys, joins, configure-install calls, bootstrap.sh calls) over every run so far."""
        return (self.count("sfctl", "set-backup-credential"), self.names().count("join-key-output"), self.count("sfctl", "join-tailnet"),
                self.count("sfctl", "configure-install"), self.count("bash"))

    def phase(self, name):
        return "install-phase-" + w.NEW_GUID + "-" + name + ".json"

    def assert_installed(self):
        self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
        for phase in deploy.PHASES:
            self.assertIn("install-phase-" + self.vm["vmId"] + "-" + phase + ".json", self.records)
        self.assertIn("install-complete-" + self.vm["vmId"] + ".json", self.records)
        self.assertEqual(self.install_hostname, self.HOST)
        self.assertEqual(self.install_settings["--vm-id"], self.vm["id"])

    def test_one_run_when_nothing_is_missing(self):
        self.ok(self.run_deploy())
        self.assert_installed()
        self.assertEqual(self.totals(), (1, 1, 1, 2, 1))
        settings = [i for i, e in enumerate(self.log) if e[0] == "command" and e[1][:2] == ("sfctl", "configure-install")]
        self.assertEqual(self.log[settings[0]][1], (
            "sfctl", "configure-install", "--target", w.TARGET, "--vm-id", w.vm_id(), "--timezone", "UTC", "--shutdown-time", "23:00",
            "--apps", "paperclip,hermes", "--fixture-repository", "example-org/fixture", "--hermes-model", "example-model"))
        self.assertFalse(self.log[settings[0]][2]["protected"])
        order = [self.at("write", self.phase("fetched")), settings[0], self.at("sas"), self.at("command", "sfctl", "join-tailnet"),
                 self.at("write", self.phase("joined")), settings[1], self.at("command", "bash")]
        self.assertEqual(order, sorted(order), self.log)
        # The 2 h maintenance deadline is renewed after the pin, and again right before and after the long bootstrap.
        renewals = [i for i, e in enumerate(self.log) if e[0] == "tags" and "sf-maintenance-until" in e[1]]
        self.assertTrue(any(self.at("pin") < i < settings[0] for i in renewals), self.log)
        self.assertTrue(any(settings[1] < i < order[-1] for i in renewals), self.log)
        self.assertTrue(any(order[-1] < i < self.at("command", "backup.sh") for i in renewals), self.log)

    def test_planned_stop_for_the_secrets(self):
        openai, token = (f"tailscale ssh admin@{self.HOST} -t sudo /opt/software-factory/current/sfctl secret set {name}"
                         for name in ("openai-api-key", "github-token"))
        again = f"gh workflow run ph-deploy.yml --repo {w.REPO} --ref main -f target={w.TARGET}"
        self.host_secrets = set()
        error = self.run_deploy()
        self.refused(error, "operator-secrets-required")
        self.assertIn(self.phase("joined"), self.records)
        self.assertNotIn(self.phase("initialized"), self.records)
        lines = self.stdout.splitlines()
        self.assertEqual(lines[lines.index(token):][:3], [token, openai, again])
        self.assertIn(token, Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text())
        self.assertEqual((self.alert_kinds(), self.power), ([], "running"))
        self.absent("command", "bash")
        self.absent("deallocate")
        self.maintenance_cleared()
        # Too early, with one of the two: the stop repeats and names only the other one.
        self.host_secrets, self.stdout = {"github-token"}, ""
        self.next_run()
        self.refused(self.run_deploy(), "operator-secrets-required")
        self.assertIn(openai, self.stdout.splitlines())
        self.assertNotIn(token, self.stdout.splitlines())
        self.absent("command", "bash")
        self.host_secrets.add("openai-api-key")
        self.next_run("202")
        self.ok(self.run_deploy())
        self.assert_installed()
        self.assertEqual(self.totals(), (1, 1, 1, 4, 1))
        self.assertEqual(self.alert_kinds(), ["owner-trust-step"])

    def test_without_hermes_no_openai_key(self):
        self.host_values["apps"] = ["paperclip"]
        self.host_secrets = set()
        self.refused(self.run_deploy(), "operator-secrets-required")
        self.assertIn("secret set github-token", self.stdout)
        self.assertNotIn("openai-api-key", self.stdout)
        self.assertEqual(self.install_settings["--apps"], "paperclip")
        self.host_secrets = {"github-token"}
        self.next_run()
        self.ok(self.run_deploy())
        self.assert_installed()

    def test_first_install_for_another_provider(self):
        for provider, resource in (("azure-openai", "example-ai"), ("anthropic", None)):
            with self.subTest(provider):
                self.fresh()
                self.first_install_world()
                self.values.update({"hermes_provider": provider} | ({"hermes_azure_resource": resource} if resource else {}))
                self.host_secrets = {"github-token", "openai-api-key"}
                self.refused(self.run_deploy(), "operator-secrets-required")
                self.assertIn(f"tailscale ssh admin@{self.HOST} -t sudo /opt/software-factory/current/sfctl secret set {provider}-api-key",
                              self.stdout.splitlines())
                self.assertNotIn("secret set openai-api-key", self.stdout)
                self.host_secrets = {"github-token", provider + "-api-key"}
                self.next_run()
                self.ok(self.run_deploy())
                self.assert_installed()
                self.assertEqual({flag: value for flag, value in self.install_settings.items() if flag in w.runcmd.INSTALL_PROVIDER_SETTINGS},
                                 {"--hermes-provider": provider} | ({"--hermes-azure-resource": resource} if resource else {}))

    def test_an_explicit_openai_sends_no_provider(self):
        self.values["hermes_provider"] = "openai"
        self.ok(self.run_deploy())
        self.assert_installed()
        self.assertEqual({"--" + flag for flag in ("target", "vm-id", "timezone", "shutdown-time", "apps", "fixture-repository", "hermes-model")},
                         set(self.install_settings))

    def test_a_stop_at_every_step_resumes(self):
        def polls_run_out():
            self.cloud_init_modes = ["running"] * deploy.PIN_POLLS
            self.refused(self.run_deploy(), "retry-later")
            self.absent("sas")

        def nightly_ran():
            self.dies_at_hook("nmap")
            self.assertIn(self.phase("initialized"), self.records)
            record = self.kit["last-backup"] = self.backup(self.now, vm=self.vm["id"])
            self.records[record["backup_id"] + ".json"] = copy.deepcopy(record)
        # What stops run 1; then the totals over both runs, as in totals().
        cases = {
            "the VM exists, without a step-3 receipt": (lambda: self.dies_at_hook("applied-host"), (1, 1, 1, 2, 1)),
            "the pin polls run out": (polls_run_out, (1, 1, 1, 2, 1)),
            "pinned": (lambda: self.dies_at_phase("pinned"), (1, 1, 1, 2, 1)),
            "fetched": (lambda: self.dies_in("configure_install"), (1, 1, 1, 2, 1)),
            "inside configure-install": (lambda: self.dies_at_hook("configure-install"), (1, 1, 1, 3, 1)),
            "the SAS delivered, without its receipt": (lambda: self.dies_in("sas_receipt"), (2, 1, 1, 3, 1)),
            "the SAS receipt, without the phase": (lambda: self.dies_at_phase("delivered"), (2, 1, 1, 3, 1)),
            "the join receipt": (lambda: self.dies_in("join_key"), (1, 1, 1, 3, 1)),
            "the join key, before tailscale up": (lambda: self.dies_at_hook("join"), (1, 2, 2, 3, 1)),
            "tailscale up done": (lambda: self.dies_at_hook("joined"), (1, 1, 1, 2, 1)),
            "tailscale up done, before the record": (lambda: self.dies_at_phase("joined"), (1, 1, 1, 2, 1)),
            "joined, before the hostname is stored": (lambda: self.dies_in("record_tailnet_node"), (1, 1, 1, 2, 1)),
            "inside bootstrap.sh": (lambda: self.dies_at_hook("bootstrap"), (1, 1, 1, 3, 2)),
            "initialized, and a nightly backup ran": (nightly_ran, (1, 1, 1, 3, 2)),
            "the first backup, before its record": (lambda: self.dies_at_phase("backed-up"), (1, 1, 1, 3, 2)),
            "backed-up, before the tag": (lambda: self.dies_in("set_protocol_tags", owner=deploy.azure), (1, 1, 1, 3, 2)),
        }
        for name, (stop, expected) in cases.items():
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                stop()
                self.assertNotIn("sf-approved-sha", self.tags)
                self.next_run()
                self.ok(self.run_deploy())
                self.assert_installed()
                self.assertEqual(self.totals(), expected)
                self.assertEqual((self.created, self.power), (1, "running"))

    def test_a_resumed_run_applies_the_settings_that_changed_on_main(self):
        for name, stop in (("initialized", lambda: self.dies_at_phase("initialized")),
                           ("the backup, before the tag", lambda: self.dies_in("set_protocol_tags", owner=deploy.azure))):
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                stop()
                self.assertEqual(self.install_settings["--hermes-model"], "example-model")
                self.values["hermes_model"] = "newer-model"
                start = len(self.log)
                self.next_run()
                self.ok(self.run_deploy())
                self.assertEqual(self.install_settings["--hermes-model"], "newer-model")
                order = [self.at("command", "sfctl", "configure-install", start=start), self.at("command", "bash", start=start),
                         self.at("nmap", start=start), self.at("command", "backup.sh", "--reason", "nightly", start=start)]
                self.assertEqual(order, sorted(order), self.log)

    def test_a_first_install_stores_the_address_also_when_it_was_interrupted(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                self.fresh()
                self.first_install_world()
                if stopped:
                    self.dies_in("store_address")
                    self.assertIn("sf-approved-sha", self.tags)
                    self.assertNotIn("sf-public-ip", self.tags)
                    self.next_run()
                self.ok(self.run_deploy())
                self.assert_installed()
                self.assertEqual(self.tags["sf-public-ip"], w.IP)
                approved = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
                self.assertEqual([i > approved for i in self.address_writes()], [True])
        with self.subTest("the write fails"):
            self.fresh()
            self.first_install_world()
            self.without_address(fails=True)
            self.ok(self.run_deploy())
            self.assert_installed()
            self.assertNotIn("sf-public-ip", self.tags)

    def test_resume_after_the_join_records_the_node_without_a_key(self):
        self.dies_at_hook("joined")
        self.assertNotIn(self.phase("joined"), self.records)
        self.node_stdout = json.dumps(TailnetNodeTests.NODE) + "\n"
        start = len(self.log)
        self.next_run()
        self.ok(self.run_deploy())
        second = self.log[start:]
        self.assertFalse([e for e in second if e == ("join-key-output",) or e[:2] == ("encrypt", "join-key")])
        self.assertFalse([e for e in second if e[0] == "command" and e[1][:2] in (("sfctl", "join-receipt"), ("sfctl", "join-tailnet"))])
        self.assertEqual(self.records["tailnet-node-" + w.NEW_GUID + ".json"]["node_id"], "nExample1CNTRL")
        self.assertIn("install-joining-" + w.NEW_GUID + ".json", self.records)

    def test_a_join_that_fails_after_tailscale_up_resumes_without_a_second_key(self):
        self.join_exit = 1
        error = self.run_deploy()
        self.refused(error, "deploy-failed")
        self.assertIn("join-tailnet failed", str(error))
        self.assertNotIn(self.phase("joined"), self.records)
        self.next_run()
        self.ok(self.run_deploy())
        self.assert_installed()
        self.assertEqual(self.totals()[1:3], (1, 1))

    def test_a_failed_fetch_names_its_outcome_and_the_next_run_repeats_it(self):
        for code, outcome in ((4, "verification-failed"), (6, "recovery-required"), (7, "prepare-failed")):
            with self.subTest(exit=code):
                self.fresh()
                self.first_install_world()
                self.fetch_exits = [code]
                self.refused(self.run_deploy(), outcome)
                self.assertNotIn(self.phase("fetched"), self.records)
                self.absent("command", "sfctl")
                self.next_run()
                self.ok(self.run_deploy())
                self.assert_installed()

    def test_missing_read_watermark_leaves_the_host(self):
        self.dies_at_hook("applied-host")
        self.next_run()
        self.pin_modes = ["watermark-missing"]
        self.refused(self.run_deploy(), "read-watermark-missing")
        self.assertEqual(self.names().count("pin"), 1)  # not polled: the wait is inside pin_recipient
        self.assertEqual((self.totals(), self.created, self.vm_present), ((0, 0, 0, 0, 0), 1, True))
        self.assertNotIn("sf-delivery-recipient", self.tags)

    def test_sas_renewed_only_when_it_ends_soon(self):
        def sas_receipt(**changes):
            (name,) = [name for name in self.records if name.startswith("sas-")]
            self.records[name].update(changes)

        def newer_short_receipt():
            (name,) = [name for name in self.records if name.startswith("sas-")]
            minted = datetime.fromisoformat(self.records[name]["minted_at"]) + timedelta(minutes=1)
            self.records["sas-199-1.json"] = dict(self.records[name], minted_at=minted.isoformat(),
                                                  expires_at=(minted + timedelta(days=1)).isoformat())
        other = str(w.uuid.UUID(int=9))
        for name, hours, change, deliveries in (
                ("73 h left", 73, lambda: None, 1), ("71 h left", 71, lambda: None, 2), ("expired", -1, lambda: None, 2),
                ("malformed receipt", 167, lambda: sas_receipt(expires_at="soon"), 2),
                ("receipt without a time zone", 167, lambda: sas_receipt(expires_at="2026-12-31T00:00:00"), 2),
                ("another VM's receipt", 167, lambda: sas_receipt(vm_guid=other), 2),
                ("another target's receipt", 167, lambda: sas_receipt(target="other"), 2),
                ("another recipient's receipt", 167, lambda: sas_receipt(recipient_fp="0" * 64), 2),
                ("no mint time", 167, lambda: sas_receipt(minted_at=None), 2),
                ("minted in the future", 167, lambda: sas_receipt(minted_at="2099-01-01T00:00:00Z", expires_at="2099-01-02T00:00:00Z"), 2),
                ("an end after seven days", 167, lambda: sas_receipt(expires_at="2099-01-01T00:00:00Z"), 2),
                ("a newer receipt that ends sooner", 160, newer_short_receipt, 2)):
            for stage in ("the planned stop", "initialized"):
                with self.subTest(name, stage=stage):
                    self.fresh()
                    self.first_install_world()
                    if stage == "initialized":
                        self.dies_at_hook("nmap")
                    else:
                        self.host_secrets = set()
                        self.refused(self.run_deploy(), "operator-secrets-required")
                    change()
                    self.next_run()
                    self.now, self.host_secrets = w.NOW + timedelta(days=7) - timedelta(hours=hours), {"github-token", "openai-api-key"}
                    start = len(self.log)
                    self.ok(self.run_deploy())
                    self.assertEqual(self.totals()[0], deliveries)
                    if deliveries == 2:
                        renewed = self.at("command", "sfctl", "set-backup-credential", start=start)
                        self.assertLess(renewed, self.at("command", "backup.sh", start=start))
                        self.assertIn("sas-201-1.json", self.records)

    def test_the_sas_receipt_records_the_signed_end(self):
        self.ok(self.run_deploy())
        signed = w.azure.sas_expiry(self.plaintexts[0].decode().splitlines()[1].split("?", 1)[1])
        receipt = self.records["sas-200-1.json"]
        self.assertEqual(receipt["expires_at"], signed.isoformat())
        self.assertLess(signed, datetime.fromisoformat(receipt["minted_at"]) + timedelta(days=7))

    def after_the_tag(self):
        return {
            "the readback": lambda: self.dies_in("tag_readback"),
            "the manifest": lambda: self.dies_in("emit_manifest"),
            "the last record": lambda: self.dies_in("write_record", lambda target, kind, *args: kind == "install-complete")}

    def test_a_stop_after_the_tag_finishes_on_the_next_run(self):
        for name in self.after_the_tag():
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                self.after_the_tag()[name]()
                self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
                self.assertNotIn("install-complete-" + w.NEW_GUID + ".json", self.records)
                before, tags = self.totals(), len(self.protocol_writes())
                self.next_run()
                self.power, self.services_stopped = "deallocated", True  # the daily shutdown
                self.stdout = ""
                start = len(self.log)
                self.ok(self.run_deploy())
                self.assert_installed()
                self.assertEqual((self.totals(), len(self.protocol_writes())), (before, tags))
                order = [self.at("command", "sfctl", "start-services", start=start), self.at("nmap", start=start),
                         self.at("write", "install-complete-" + w.NEW_GUID + ".json", start=start)]
                self.assertEqual(order, sorted(order), self.log)
                self.assertEqual((len(self.manifests()), self.power), (1, "running"))
                self.assertIn("installation complete", self.stdout)
                self.assertIn("it applies no merged configuration change", self.stdout)

    def test_a_merged_handoff_needs_only_the_record(self):
        for finalize in (False, True):
            for name in self.after_the_tag():
                with self.subTest(name, finalize=finalize):
                    self.fresh()
                    self.first_install_world()
                    self.after_the_tag()[name]()
                    self.next_run()
                    self.entries = {caller: w.NEW for caller in self.entries}
                    self.inputs["finalize_handoff"] = finalize
                    self.power, self.stdout = "deallocated", ""
                    start = len(self.log)
                    self.ok(self.run_deploy())
                    self.assert_installed()
                    self.assertEqual((self.manifests(), self.power), ([], "deallocated"))
                    self.assertIn("mode: " + ("finalize" if finalize else "reapply"), self.stdout)
                    applied = self.index(lambda e: e[:2] == ("apply", "host"), start)
                    self.assertEqual(applied == -1, finalize, self.log)  # a merged host change is applied

    def test_finalize_never_hides_a_missing_handoff(self):
        self.after_the_tag()["the manifest"]()
        self.next_run()
        self.inputs["finalize_handoff"] = True
        self.refused(self.run_deploy(), "handoff-unresolved")
        self.assertNotIn("install-complete-" + w.NEW_GUID + ".json", self.records)

    def test_the_input_vm_size_waits_for_the_end_of_the_install(self):
        self.dies_in("emit_manifest")
        self.next_run()
        self.host_values["allowed_vm_sizes"] = [B2, B4]
        self.inputs["vm_size"] = B4
        error = self.run_deploy()
        self.refused(error, "invalid-input")
        self.assertIn("the first install is not finished", str(error))
        self.absent("size")
        self.assertNotIn("install-complete-" + w.NEW_GUID + ".json", self.records)

    def test_finishing_renews_a_sas_that_ends_soon(self):
        for hours, deliveries in ((73, 1), (-1, 2)):
            with self.subTest(hours=hours):
                self.fresh()
                self.first_install_world()
                self.dies_in("emit_manifest")
                self.next_run()
                self.now = w.NOW + timedelta(days=7) - timedelta(hours=hours)
                self.ok(self.run_deploy())
                self.assert_installed()
                self.assertEqual((self.totals()[0], "sas-201-1.json" in self.records), (deliveries, deliveries == 2))
                if deliveries == 2:
                    delivery = [e for e in self.log if e[0] == "command" and e[1][:2] == ("sfctl", "set-backup-credential")][-1]
                    self.assertTrue(delivery[2]["canary"])

    def test_only_an_interrupted_first_install_is_finished(self):
        def record(kind, **value):
            self.records[kind + ".json"] = value

        def other_release():
            for phase in deploy.PHASES:
                self.records[self.phase(phase)]["sha"] = w.OLD
        cases = {
            "upgraded before": lambda: record("a" * 32, reason="pre-upgrade"),
            "an upgrade journal": lambda: self.kit.update({"last-op": w.journal("rolled-back", candidate=w.OTHER, previous=w.NEW)}),
            "a restore journal": lambda: self.kit.update({"last-op": {"operation": "restore", "phase": "complete"}}),
            "restore evidence": lambda: self.kit.update({"last-restore": {"backup_id": "1" * 32}}),
            "fenced for a move": lambda: record("move-fence-150-1"),
            "re-authorized": lambda: record("reauthorize-" + w.NEW_GUID),
            "another release": other_release,
            "a phase of another VM only": lambda: record("install-phase-" + w.GUID + "-joined", **self.records.pop(self.phase("joined"))),
            "no install receipt": lambda: self.records.pop("install-" + w.NEW_GUID + ".json"),
            "recovery tags": lambda: self.tags.update({"sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)}),
            "finished": lambda: record("install-complete-" + w.NEW_GUID, sha=w.NEW),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                self.dies_in("emit_manifest")
                self.next_run()
                change()
                before = "install-complete-" + w.NEW_GUID + ".json" in self.records
                self.stdout = ""
                self.run_deploy()
                self.assertNotIn("first install: finishing", self.stdout)
                self.assertNotIn("installation complete", self.stdout)
                self.assertEqual("install-complete-" + w.NEW_GUID + ".json" in self.records, before)

    def test_finishing_refuses_an_unhealthy_or_changed_host(self):
        for name, change, reason in (("unhealthy", lambda: self.health.update(healthy=False), "deploy-failed"),
                                     ("tags changed", lambda: self.hooks.update(nmap=lambda: self.tags.update({"sf-approved-sha": w.OTHER})),
                                      "tags-changed")):
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                self.dies_in("emit_manifest")
                self.next_run()
                change()
                self.refused(self.run_deploy(), reason)
                self.assertNotIn("install-complete-" + w.NEW_GUID + ".json", self.records)
                self.assertEqual(self.manifests(), [])

    def test_a_joined_host_stays_on(self):
        self.host_secrets = set()
        self.refused(self.run_deploy(), "operator-secrets-required")
        for run, secrets in (("201", set()), ("202", {"github-token", "openai-api-key"})):
            with self.subTest(secrets=bool(secrets)):
                self.next_run(run)
                self.power, self.host_secrets = "deallocated", secrets  # the daily shutdown
                start = len(self.log)
                error = self.run_deploy()
                self.ok(error) if secrets else self.refused(error, "operator-secrets-required")
                self.at("start", start=start)
                self.absent("deallocate")
                self.assertEqual(self.power, "running")
        self.assert_installed()
        with self.subTest("before the join the power state is restored"):
            self.fresh()
            self.first_install_world()
            self.dies_at_phase("pinned")
            self.next_run()
            self.power, self.prepared = "deallocated", False
            self.refused(self.run_deploy(), "deploy-failed")
            self.at("deallocate")
            self.assertEqual(self.power, "deallocated")

    def test_a_joined_host_is_not_stopped_again_when_its_start_takes_too_long(self):
        self.host_secrets = set()
        self.refused(self.run_deploy(), "operator-secrets-required")
        self.next_run()
        self.power, self.stdout = "deallocated", ""
        with mock.patch.object(w.azure, "start", side_effect=context.WorkflowError("azure-error", "CLI request timed out")):
            self.refused(self.run_deploy(), "azure-error")
        self.assertIn("refused: azure-error: CLI request timed out", self.stdout.splitlines())
        self.absent("deallocate")
        self.maintenance_cleared()

    def test_a_joined_host_stays_on_whatever_stops_the_run(self):
        def settings_refused():
            self.configure_result = (1, "")

        def sas_refused():
            self.now += timedelta(days=5)  # the last SAS is due
            self.delivery_exit = 1
        # Until configure-install answers, only the joined record shows that the host joined.
        for name, record, stop, reason in (
                ("the pin", True, lambda: setattr(self, "pin_modes", ["unproven"]), "recipient-unproven"),
                ("the settings", True, settings_refused, "install-settings-refused"),
                ("a new SAS", True, sas_refused, "credential-delivery-failed"),
                ("a new SAS", False, sas_refused, "credential-delivery-failed")):
            with self.subTest(name, record=record):
                self.fresh()
                self.first_install_world()
                if record:
                    self.host_secrets = set()
                    self.refused(self.run_deploy(), "operator-secrets-required")
                else:
                    self.dies_at_phase("joined")
                self.next_run()
                self.power = "deallocated"  # the daily shutdown
                stop()
                self.refused(self.run_deploy(), reason)
                self.at("start")
                self.absent("deallocate")
                self.assertEqual(self.power, "running")
        with self.subTest("the settings, right after a join in this run"):
            self.fresh()
            self.first_install_world()
            self.dies_at_phase("pinned")
            self.next_run()
            self.power = "deallocated"
            self.hooks["joined"] = settings_refused
            self.refused(self.run_deploy(), "install-settings-refused")
            self.absent("deallocate")
            self.assertEqual(self.power, "running")

    def test_configure_install_refusals(self):
        good = {"hostname": None, "missing": []}
        for name, code, stdout in (
                ("exit 1", 1, json.dumps(good)), ("no output", 0, ""), ("not JSON", 0, "done\n"), ("two lines", 0, (json.dumps(good) + "\n") * 2),
                ("extra key", 0, json.dumps(dict(good, extra=1))), ("missing key", 0, json.dumps({"missing": []})),
                ("unknown secret", 0, json.dumps(dict(good, missing=["other"]))), ("secrets not a list", 0, json.dumps(dict(good, missing="github-token"))),
                ("another domain", 0, json.dumps(dict(good, hostname="example.example.com"))),
                ("shell text in the name", 0, json.dumps(dict(good, hostname=self.HOST + ";id"))), ("name not text", 0, json.dumps(dict(good, hostname=1)))):
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                self.configure_result = (code, stdout)
                error = self.run_deploy()
                self.refused(error, "install-settings-refused")
                # The host's own message stays there, so the refusal names every cause that the operator can fix.
                for cause in ("sfctl secret set prompt", "timezone name", "HTTPS certificates", "tag:pcpilot", "sfctl recover"):
                    self.assertIn(cause, str(error))
                self.assertEqual(self.alert_kinds(), ["deploy-failed"])
                self.assertEqual(self.totals(), (0, 0, 0, 1, 0))
                self.absent("sas")
                self.absent("encrypt")
                self.configure_result = None
                self.next_run()
                self.ok(self.run_deploy())
                self.assert_installed()

    def test_an_inconclusive_tailnet_status_mints_no_second_key(self):
        self.dies_at_hook("joined")
        self.assertNotIn(self.phase("joined"), self.records)
        self.next_run()
        self.configure_result = (1, "")  # what the kit answers when tailscaled says neither joined nor logged out
        self.refused(self.run_deploy(), "install-settings-refused")
        self.assertEqual(self.totals()[1:3], (1, 1))
        self.configure_result = None
        self.next_run("202")
        self.ok(self.run_deploy())
        self.assert_installed()
        self.assertEqual(self.totals()[1:3], (1, 1))

    def test_unknown_tailnet_name_stops_before_bootstrap(self):
        self.tailnet_name = None
        self.refused(self.run_deploy(), "tailnet-hostname-unknown")
        self.assertEqual((self.alert_kinds(), self.power), (["deploy-failed"], "running"))
        self.absent("command", "bash")
        self.tailnet_name = self.HOST
        self.next_run()
        self.ok(self.run_deploy())
        self.assert_installed()
        self.assertEqual(self.totals(), (1, 1, 1, 3, 1))

    def test_settings_refuse_before_any_change(self):
        cases = {
            "instance-setting-missing: fixture_repository": (
                lambda: self.values.pop("fixture_repository"), lambda: self.values.update(fixture_repository="owner/fixture-repository"),
                lambda: self.values.update(fixture_repository="example-org"), lambda: self.values.update(fixture_repository=1)),
            "instance-setting-missing: hermes_model": (
                lambda: self.values.pop("hermes_model"), lambda: self.values.update(hermes_model="a model"),
                lambda: self.values.update(hermes_model=None)),
            "instance-setting-missing: hermes_provider": (
                lambda: self.values.update(hermes_provider="azure-foundry"), lambda: self.values.update(hermes_provider=""),
                lambda: self.values.update(hermes_provider=None), lambda: self.values.update(hermes_provider=["openai"])),
            "instance-setting-missing: hermes_azure_resource": (
                lambda: self.values.update(hermes_provider="azure-openai"),
                lambda: self.values.update(hermes_provider="azure-openai", hermes_azure_resource="https://example-ai.openai.azure.com"),
                lambda: self.values.update(hermes_provider="azure-openai", hermes_azure_resource=1),
                lambda: self.values.update(hermes_provider="anthropic", hermes_azure_resource="example-ai"),
                lambda: self.values.update(hermes_azure_resource="example-ai")),
            "instance-setting-missing: apps": (
                lambda: self.host_values.update(apps=[]), lambda: self.host_values.update(apps=["other"]),
                lambda: self.host_values.update(apps=None), lambda: self.host_values.update(apps="hermes")),
            "instance-setting-missing: shutdown_time": (lambda: self.host_values.update(shutdown_time="23:00"),
                                                        lambda: self.host_values.update(shutdown_time=2300)),
            "instance-setting-missing: timezone": (lambda: self.host_values.update(timezone="Europe/../UTC"),
                                                   lambda: self.host_values.update(timezone=None)),
            "refused: schedule-mismatch: ": (
                lambda: self.host_values.update(shutdown_time="2200"), lambda: self.host_values.pop("shutdown_time"),
                lambda: self.host_values.update(timezone="Europe/London"), lambda: (self.values.update(timezone="Europe/London"),
                                                                                    self.host_values.pop("timezone"))),
        }
        for path in ("fresh", "resume"):
            for text, changes in cases.items():
                for number, change in enumerate(changes):
                    with self.subTest(text, path=path, number=number):
                        self.fresh()
                        self.first_install_world()
                        if path == "resume":
                            self.dies_at_phase("pinned")
                            self.next_run()
                            self.log.clear()
                        self.alerts.clear()
                        change()
                        self.assertTrue(str(self.run_deploy()).startswith(text), self.stdout)
                        self.assert_untouched()
                        self.absent("plan")
                        self.assertEqual(self.alerts, {})

    def test_an_installed_host_needs_no_install_settings(self):
        # A host installed before these keys existed: nothing writes its settings again.
        def rollback():
            self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
        for name, change in (("upgrade", lambda: None), ("rollback", rollback)):
            with self.subTest(name):
                self.fresh()
                for key in ("fixture_repository", "hermes_model"):
                    del self.values[key]
                self.host_values.update(shutdown_time="2200", timezone="Europe/London")
                change()
                self.ok(self.run_deploy())
                self.at("command", "sfctl", name)
                self.absent("command", "sfctl", "configure-install")

    def test_settings_defaults_are_terraforms(self):
        self.host_values = {"vm_size": "Standard_B2as_v2"}
        self.values["shutdown_time"] = "2200"
        self.ok(self.run_deploy())
        self.assertEqual({key: self.install_settings[key] for key in ("--timezone", "--shutdown-time", "--apps")},
                         {"--timezone": "UTC", "--shutdown-time": "22:00", "--apps": "paperclip,hermes"})
        text = (TOOLS.parent / "terraform/stacks/host/variables.tf").read_text()
        for name, default in (("apps", '["paperclip", "hermes"]'), ("shutdown_time", '"2200"'), ("timezone", '"UTC"')):
            with self.subTest(name):
                block = text.split('variable "' + name + '" {', 1)[1].split("\n}", 1)[0]
                self.assertTrue(block.rstrip().endswith("= " + default), block)

    def test_backup_receipt_needs_this_vms_joined_record(self):
        for name, phase, resumes in (("joined", self.phase("joined"), True), ("only delivered", self.phase("delivered"), False),
                                     ("another VM's joined", "install-phase-" + w.GUID + "-joined.json", False)):
            with self.subTest(name):
                self.fresh()
                self.first_install_world()
                self.vm_present, self.vm = True, dict(self.vm, vmId=w.NEW_GUID)
                self.records.update({"render-100-1.json": {}, "a" * 32 + ".json": {}, phase: {"sha": w.NEW}})
                job = deploy.Job(w.TARGET, "ph-deploy.yml")
                if resumes:
                    self.assertEqual(deploy.select_path(job, self.current_vm(), self.directory)[0], "resume")
                else:
                    with self.assertRaises(context.WorkflowError) as caught:
                        deploy.select_path(job, self.current_vm(), self.directory)
                    self.assertEqual(caught.exception.reason, "restore-required")

    def test_reinstall_after_a_joined_host_was_removed(self):
        """Issue 159: the receipts of the planned stop, and a new install once a destroy proved that host unused."""
        for host_apply_fails in (False, True):
            with self.subTest(host_apply_fails=host_apply_fails):
                self.fresh()
                self.first_install_world()
                self.host_secrets = set()
                self.refused(self.run_deploy(), "operator-secrets-required")
                names = list(self.records)
                self.assertTrue({"install-joining-" + w.NEW_GUID + ".json", self.phase("joined")} <= set(names))
                self.assertFalse(deploy.never_held_data(w.TARGET, names))
                self.assertFalse(deploy.never_held_data(w.TARGET, names, {w.GUID}))
                self.assertTrue(deploy.never_held_data(w.TARGET, names, {w.NEW_GUID}))
                self.assertFalse(deploy.never_held_data(w.TARGET, [*names, self.phase("initialized")], {w.NEW_GUID}))
                proof = {"uninitialized": {"vm_guid": w.NEW_GUID, "join_receipt": True}}
                self.records["destroy-auth-150-1.json"] = self.records["destroy-150-1.json"] = proof
                self.vm_present, self.in_state, self.tags, self.joined = False, False, {}, False
                self.disks.clear()
                if host_apply_fails:  # issue 137: only the new empty disk exists
                    self.disks.append({"id": w.DISK_ID, "name": "example-data", "uniqueId": w.DISK_UNIQUE, "managedBy": None,
                                       "diskState": "Unattached", "creationData": {"createOption": "Empty"}})
                    self.state_addresses.append("module.host.azurerm_managed_disk.data")
                self.host_secrets = {"github-token", "openai-api-key"}
                self.new_run()
                self.now += timedelta(minutes=5)
                self.ok(self.run_deploy())
                self.assertNotEqual(self.vm["vmId"], w.NEW_GUID)
                self.assert_installed()
                os.environ["GITHUB_RUN_ID"] = w.RUN

    def test_a_new_vm_reuses_nothing_of_the_old_one(self):
        self.dies_in("join_receipt")
        self.assertIn(self.phase("delivered"), self.records)
        # An approved destroy of the host that never held data.
        self.records["destroy-auth-150-1.json"] = self.records["destroy-150-1.json"] = {"uninitialized": {"vm_guid": w.NEW_GUID}}
        self.vm_present, self.in_state, self.tags = False, False, {}
        self.disks.clear()
        self.new_run()
        self.now += timedelta(minutes=5)
        self.ok(self.run_deploy())
        self.assertNotEqual(self.vm["vmId"], w.NEW_GUID)
        self.assert_installed()
        self.assertEqual(self.totals(), (2, 1, 1, 3, 1))
        self.assertEqual(self.records["sas-201-1.json"]["vm_guid"], self.vm["vmId"])


class RestorePowerTests(DeployTestCase):
    """The clean-up of a run that started a stopped VM always stops it again and never hides a missing backup."""

    def setUp(self):
        super().setUp()
        self.power = "deallocated"

    def stop_record(self):
        return self.records["stop-200-1.json"]

    def test_no_backup_failure_keeps_the_vm_on(self):
        def receipt_fails(target, account, container, name, data, **kwargs):
            if "/backup-" in name:
                raise context.WorkflowError("azure-failed", "blob write")
            return real(target, account, container, name, data, **kwargs)

        def bad_record():
            if self.kit["last-backup"].get("stop_operation_id"):
                self.kit["last-backup"].pop("sha256", None)
        cases = {"the receipt write fails": lambda: mock.patch.object(w.azure, "blob_write", receipt_fails),
                 "the kit's record lacks a field": lambda: mock.patch.dict(self.hooks, status=bad_record)}
        for name, patcher in cases.items():
            with self.subTest(name):
                self.fresh()
                self.power, real = "deallocated", w.azure.blob_write
                self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")  # a re-apply: after an upgrade the kit takes no backup
                with patcher():
                    self.ok(self.run_deploy())
                self.assertEqual(self.power, "deallocated")
                self.assertIn("pre-stop backup or its receipt failed; deallocating anyway", self.stdout)
                self.assertNotIn("after a correlated pre-stop backup", self.stdout)
                self.assertIs(self.stop_record()["initialized"], True)
                self.assertNotIn("stop-outstanding", self.alert_kinds())

    def test_a_lost_host_never_hides_a_missing_backup(self):
        real = self.host_command

        def pre_stop_lost(argv, protected):
            if "pre-stop" in argv:
                raise w.runcmd.RunCommandTransportError("fixture")
            return real(argv, protected)
        with self.subTest("lost in the pre-stop backup"):
            with mock.patch.object(self, "host_command", pre_stop_lost):
                self.ok(self.run_deploy())
            self.assertIs(self.stop_record()["initialized"], True)
        for name, backups, expected in (("receipts show data", [timedelta(hours=1)], True),
                                        ("only a backup before this VM existed", [timedelta(days=40)], False),
                                        ("no backup receipt", [], False)):
            with self.subTest("no answer at all: " + name):
                self.fresh()
                self.power = "deallocated"
                for age in backups:
                    record = self.backup(self.now - age)
                    self.records[record["backup_id"] + ".json"] = record
                self.failing.add("status-transport")
                self.refused(self.run_deploy(), "run-command-transport")
                self.assertEqual(self.power, "deallocated")
                self.absent("command", "backup.sh")
                self.assertIs(self.stop_record()["initialized"], expected)

    def test_a_vm_that_never_started_gets_no_stop_receipt(self):
        def start(after):
            def failing(target):
                self.log.append(("start",))
                self.power = after
                raise context.WorkflowError("azure-failed", "vm start")
            return failing

        def no_tags(target, values):
            raise context.WorkflowError("azure-failed", "tag update")
        for name, attribute, change, recorded in (
                ("the start fails", "start", start("deallocated"), False),
                ("the maintenance tag fails before the start", "_write_tags", no_tags, False),
                ("the start times out but goes on", "start", start("starting"), True)):
            with self.subTest(name):
                self.fresh()
                self.power = "deallocated"
                record = self.backup(self.now - timedelta(hours=1))
                self.records[record["backup_id"] + ".json"] = record
                with mock.patch.object(w.azure, attribute, change):
                    self.assertIsInstance(self.run_deploy(), context.WorkflowError)
                self.at("deallocate")
                self.assertEqual(self.power, "deallocated")
                self.assertEqual("stop-200-1.json" in self.records, recorded)
                self.assertNotIn("stop-outstanding", self.alert_kinds())

    def test_a_slow_or_failed_deallocation(self):
        def world(requests, states):
            self.fresh()
            self.power = "deallocated"
            real = self.power_state

            def deallocate(target):
                self.log.append(("deallocate",))
                if requests.pop(0) == "fails":
                    raise context.WorkflowError("azure-failed", "timeout")

            def power_state(target):
                if ("deallocate",) not in self.log:
                    return real(target)
                state = states.pop(0) if len(states) > 1 else states[0]
                if state is None:
                    raise context.WorkflowError("azure-failed", "read")
                return state
            return (mock.patch.object(w.azure, "deallocate", deallocate), mock.patch.object(w.azure, "power_state", power_state))
        for name, requests, states, count in (
                ("the state follows later", ["ok"], ["running", "deallocating", "deallocated"], 1),
                ("the first request times out", ["fails", "ok"], ["running", "deallocated"], 2),
                ("the state stays unreadable", ["ok"], [None], 1)):
            with self.subTest(name):
                first, second = world(requests, states)
                with first, second:
                    self.ok(self.run_deploy())
                self.assertEqual(self.names().count("deallocate"), count)
                self.assertIs(self.stop_record()["initialized"], True)
                self.assertNotIn("stop-outstanding", self.alert_kinds())
                self.assertEqual("power state unreadable" in self.stdout, states == [None])
        with self.subTest("never stopped"):
            first, second = world(["fails", "fails"], ["running"])
            with first, second:
                self.ok(self.run_deploy())
            self.assertNotIn("stop-200-1.json", self.records)
            self.at("alert", "stop-outstanding", "ops")  # the key that ph-ops closes


B2, B4, D4 = "Standard_B2as_v2", "Standard_B4as_v2", "Standard_D4as_v5"


class ResizeTests(DeployTestCase):
    """A run changes the size of the VM after its backup, and it leaves a host that runs or an alert that says it is off."""

    def setUp(self):
        super().setUp()
        self.reapply()

    def reapply(self):
        self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")

    def world(self, wanted=B4, live=B2, **more):
        self.fresh()
        self.reapply()
        self.host_values.update(vm_size=B2, allowed_vm_sizes=[B2, B4, D4], **more)
        self.vm["vm_size"] = live
        self.inputs["vm_size"] = wanted

    def steps(self):
        """The calls of the run that touch the VM, in order."""
        names = {"deallocate": "deallocate", "resize-options": "options", "start": "start"}
        found = []
        for entry in self.log:
            if entry[0] in names:
                found.append(names[entry[0]])
            elif entry[0] == "size":
                found.append(entry[1])
            elif entry[0] == "apply" and entry[1] == "host":
                found.append("apply")
            elif entry[0] == "command" and entry[1][:2] == ("backup.sh", "--reason"):
                found.append(entry[1][2])
            elif entry[0] == "command" and entry[1] == ("sfctl", "health") and found[-1:] != ["health"]:
                found.append("health")
        return found

    def alert_text(self):
        return self.alerts[("deploy-failed", w.TARGET, self.sha)]["text"]

    def fails(self, name, times=None):
        """The next calls of a kind fail (all of them without times), with the state that Azure would leave."""
        left = [times]

        def action():
            if left[0] is None or left[0] > 0:
                left[0] = None if left[0] is None else left[0] - 1
                raise context.WorkflowError("azure-error", "CLI request failed")
        self.hooks[name] = action

    def maintenance_after(self, start):
        position = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1], start)
        self.assertNotEqual(position, -1, self.log)
        return position

    def test_the_same_size_makes_the_same_calls_as_before(self):
        def calls(**values):
            self.fresh()
            self.reapply()
            self.host_values.update(values)
            self.ok(self.run_deploy())
            return self.log
        before = calls()
        self.assertEqual(calls(allowed_vm_sizes=[B2, B4]), before)
        for name in ("deallocate", "start", "size", "resize-options"):
            self.absent(name)
        self.world(wanted=B2)
        self.ok(self.run_deploy())
        self.assertEqual(self.log, before)

    def test_bigger_and_smaller_in_the_exact_order(self):
        for name, wanted, live in (("bigger", B4, B2), ("smaller", B2, B4), ("another family", D4, B2)):
            with self.subTest(name):
                self.world(wanted=wanted, live=live)
                self.ok(self.run_deploy())
                self.assertEqual(self.steps(), ["health", "pre-upgrade", "health", "deallocate", "options", wanted, "start", "health", "apply", "health"])
                self.assertEqual((self.power, self.vm["vm_size"]), ("running", wanted))
                # Every plan and the apply name the new size, so Terraform finds no difference after the resize.
                self.assertEqual(set(self.planned_sizes), {wanted})
                self.assertLess(self.at("apply", "tailnet"), self.at("deallocate"))
                maintenance = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1], self.at("apply", "tailnet"))
                self.assertLess(maintenance, self.at("deallocate"))
                renewed = self.maintenance_after(self.at("command", "sfctl", "health", start=self.at("start")))
                self.assertLess(renewed, self.at("apply", "host"))
                self.assertFalse([n for n in self.records if n.startswith("stop-")])  # the session of the host goes on
                self.assertEqual(self.alerts, {})
                self.maintenance_cleared()

    def test_an_upgrade_resizes_before_the_apply_and_the_upgrade(self):
        self.world()
        self.sha, self.deploy_pin = w.NEW, (w.NEW, "v0.2.0")
        self.ok(self.run_deploy())
        self.assertLess(self.at("size", B4), self.at("apply", "host"))
        self.assertLess(self.at("apply", "host"), self.at("command", "sfctl", "upgrade"))
        self.assertEqual(self.tags["sf-approved-sha"], w.NEW)

    def test_a_changed_vm_size_on_main_resizes_without_an_input(self):
        self.host_values["vm_size"] = B4
        self.ok(self.run_deploy())
        self.assertEqual(self.vm["vm_size"], B4)
        self.assertIn("VM size: the server has " + B2 + "; ph-deploy changes it to the configured size " + B4, self.stdout)
        self.at("size", B4)

    def test_a_tailnet_run_does_not_resize(self):
        self.host_values["vm_size"] = B4
        self.inputs["stacks"] = "tailnet"
        self.ok(self.run_deploy())
        self.absent("size")
        self.absent("deallocate")

    def test_the_next_run_keeps_the_live_size_and_restarts_nothing(self):
        self.world()
        self.ok(self.run_deploy())
        del self.inputs["vm_size"]
        self.new_run()
        self.log.clear()
        self.planned_sizes.clear()
        self.ok(self.run_deploy())
        for name in ("deallocate", "start", "size", "resize-options"):
            self.absent(name)
        self.assertEqual(set(self.planned_sizes), {B4})
        self.assertIn("VM size: " + B4 + " is kept", self.stdout)

    def test_a_live_size_that_left_the_list_goes_back_to_vm_size(self):
        self.world(wanted="", live=D4)
        self.host_values["allowed_vm_sizes"] = [B2, B4]
        self.ok(self.run_deploy())
        self.assertEqual(self.vm["vm_size"], B2)
        self.assertIn("VM size: the server has " + D4 + ", which is not in allowed_vm_sizes", self.stdout)

    def test_a_failed_backup_changes_nothing(self):
        self.world()
        self.failing.add("backup")
        self.refused(self.run_deploy(), "deploy-failed")
        self.assertEqual(self.steps(), ["health", "pre-upgrade"])
        self.assertEqual((self.power, self.vm["vm_size"]), ("running", B2))

    def test_a_size_that_azure_does_not_offer_starts_the_host_again(self):
        self.world()
        self.offered = {B2}
        error = self.run_deploy()
        self.refused(error, "resize-failed")
        self.assertEqual(self.steps(), ["health", "pre-upgrade", "health", "deallocate", "options", "start", "health"])  # no size was written
        self.assertEqual((self.power, self.vm["vm_size"]), ("running", B2))
        self.assertIn("Azure does not offer the size " + B4, str(error))
        self.assertIn("The host runs on the old size " + B2 + ".", self.alert_text())
        self.assertIn("Set vm_size back on main", self.alert_text())
        self.maintenance_cleared()

    def test_every_failure_brings_the_old_size_back(self):
        back = ["deallocate", B2, "start", "health"]
        cases = {"the size is refused": ("size", 1, ["deallocate", "options", B4] + back, "Azure refused the size " + B4),
                 "the VM does not start": ("start", 1, ["deallocate", "options", B4, "start"] + back, "did not start with the size " + B4),
                 "the list is not readable": ("resize-options", 1, ["deallocate", "options", "start", "health"], "which sizes")}
        for name, (call, times, expected, cause) in cases.items():
            with self.subTest(name):
                self.world()
                self.fails(call, times)
                error = self.run_deploy()
                self.refused(error, "resize-failed")
                self.assertEqual(self.steps(), ["health", "pre-upgrade", "health"] + expected)
                self.assertEqual((self.power, self.vm["vm_size"]), ("running", B2))
                self.assertIn(cause, str(error))
                self.assertIn("The host runs on the old size " + B2, self.alert_text())
                self.absent("apply", "host")
                self.maintenance_cleared()
        with self.subTest("not healthy on the new size"):
            self.world()
            self.hooks["health"] = lambda: self.health.update(healthy=self.vm["vm_size"] == B2)
            error = self.run_deploy()
            self.refused(error, "resize-failed")
            self.assertEqual(self.steps(), ["health", "pre-upgrade", "health", "deallocate", "options", B4, "start", "health"] + back)
            # The way back gets its own two hours of maintenance.
            deallocations = [at for at, entry in enumerate(self.log) if entry == ("deallocate",)]
            self.assertLess(self.maintenance_after(self.at("start")), deallocations[1])
            self.assertIn("not healthy with the size " + B4 + ". The host runs on the old size " + B2 + ". ", str(error))
        with self.subTest("not healthy on the old size either"):
            self.world()
            self.hooks["health"] = lambda: self.health.update(healthy=not self.names().count("size"))
            error = self.run_deploy()
            self.refused(error, "resize-failed")
            self.assertIn("but it is not healthy", self.alert_text())
            self.assertEqual((self.power, self.vm["vm_size"]), ("running", B2))

    def test_a_host_that_needs_two_minutes_is_not_a_failure(self):
        self.world()
        real, polls = self.host_command, []

        def booting(argv, protected):
            if argv == ["sfctl", "health"] and self.vm["vm_size"] == B4 and len(polls) < 5:
                polls.append(1)
                if len(polls) < 3:
                    raise w.runcmd.RunCommandTransportError("fixture")  # the VM agent does not answer yet
                return self.result(0, json.dumps({"healthy": False}) + "\n")
            return real(argv, protected)
        with mock.patch.object(self, "host_command", booting):
            self.ok(self.run_deploy())
        self.assertEqual((self.vm["vm_size"], len(polls)), (B4, 5))
        self.assertNotIn(("size", B2), self.log)

    def test_a_start_request_that_failed_is_no_proof(self):
        def times_out(count=100):
            left = [count]

            def action():
                left[0] -= 1
                if left[0] >= 0:
                    self.power = "running"  # Azure starts the VM, but the CLI call ends with an error
                    raise context.WorkflowError("azure-error", "CLI request timed out")
            self.hooks["start"] = action
        for name, count in (("once", 1), ("every start", 100)):
            with self.subTest(name):
                self.world()
                times_out(count)
                self.ok(self.run_deploy())
                self.assertEqual((self.power, self.vm["vm_size"], self.names().count("deallocate")), ("running", B4, 1))
        with self.subTest("on the way back"):
            self.world()
            times_out()
            self.hooks["health"] = lambda: self.health.update(healthy=self.vm["vm_size"] == B2)
            error = self.run_deploy()
            self.refused(error, "resize-failed")
            self.assertIn("The host runs on the old size " + B2 + ". ", str(error))
            self.assertEqual((self.power, self.vm["vm_size"], self.names().count("deallocate")), ("running", B2, 2))
        with self.subTest("the first start of the run"):
            self.world()
            self.power = "deallocated"
            times_out(1)
            self.ok(self.run_deploy())
            self.assertEqual(self.steps()[:3], ["start", "health", "pre-upgrade"])  # no size change before the backup
            self.assertEqual((self.power, self.vm["vm_size"]), ("deallocated", B4))

    def test_an_old_run_starts_no_vm_that_main_calls_fenced_now(self):
        self.world()
        self.power, self.main_status = "deallocated", "fenced"
        error = self.run_deploy()
        self.refused(error, "target-fenced")
        self.assertIn("ph-power action=stop", str(error))
        self.assertEqual((self.power, self.vm["vm_size"], self.steps()), ("deallocated", B2, ["deallocate"]))

    def test_the_run_waits_until_azure_shows_that_the_vm_runs(self):
        def slow(looks):
            def state(target):
                value = self.power_state(target)
                starts = [at for at, entry in enumerate(self.log) if entry == ("start",)]
                if value == "running" and starts and self.vm["vm_size"] == B4 and self.names()[starts[-1]:].count("power_state") <= looks:
                    return "starting"
                return value
            return mock.patch.object(w.azure, "power_state", state)
        with self.subTest("after four looks"):
            self.world()
            with slow(3):
                self.ok(self.run_deploy())
            begin = self.at("start")
            looks = self.names()[begin:self.at("command", "sfctl", "health", start=begin)].count("power_state")
            self.assertEqual((looks, self.vm["vm_size"]), (4, B4))
        with self.subTest("never"):
            self.world()
            with slow(1000):
                error = self.run_deploy()
            self.refused(error, "resize-failed")
            self.assertIn("did not start with the size " + B4, str(error))
            self.assertEqual((self.power, self.vm["vm_size"]), ("running", B2))

    def test_a_failed_look_at_a_booting_host_is_not_a_failure(self):
        self.world()

        def once():
            if self.vm["vm_size"] == B4:
                del self.hooks["health"]
                raise context.WorkflowError("azure-error", "CLI request failed")  # runcmd lists the VM before each command
        self.hooks["health"] = once
        self.ok(self.run_deploy())
        self.assertNotIn("health", self.hooks)
        self.assertEqual((self.vm["vm_size"], self.names().count("deallocate")), (B4, 1))

    def test_a_host_that_never_answers_ends_the_wait(self):
        self.world()
        looks = []

        def silent():
            if self.vm["vm_size"] == B4:
                looks.append(self.now)
                self.now += timedelta(minutes=5)
                raise w.runcmd.RunCommandTransportError("fixture")
        self.hooks["health"] = silent
        self.refused(self.run_deploy(), "resize-failed")
        self.assertEqual(len(looks), 4)  # 20 minutes, not ten commands of 5 minutes
        self.assertEqual((self.power, self.vm["vm_size"]), ("running", B2))

    def test_a_host_that_was_not_healthy_before_the_change(self):
        with self.subTest("an upgrade goes first"):
            self.world()
            self.sha, self.deploy_pin = w.NEW, (w.NEW, "v0.2.0")
            self.hooks["health"] = lambda: self.health.update(healthy=("sfctl", "upgrade") in [c[:2] for c in self.commands()])
            error = self.run_deploy()
            self.refused(error, "resize-failed")
            self.assertIn("not healthy before the size change, so this run did not change the size " + B2, str(error))
            self.assertIn("Do the upgrade first, without a size change", self.alert_text())
            for name in ("deallocate", "size"):
                self.absent(name)
            self.absent("command", "sfctl", "upgrade")
        with self.subTest("and then it works"):
            self.inputs["vm_size"], hook = "", self.hooks["health"]
            self.new_run()
            self.hooks["health"] = hook
            self.ok(self.run_deploy())
            self.at("command", "sfctl", "upgrade")
        with self.subTest("the new size is the repair"):
            self.world()
            self.hooks["health"] = lambda: self.health.update(healthy=self.vm["vm_size"] == B4)
            self.ok(self.run_deploy())
            self.assertEqual((self.power, self.vm["vm_size"]), ("running", B4))
        with self.subTest("the new size does not help"):
            self.world()
            self.health["healthy"] = False
            error = self.run_deploy()
            self.refused(error, "resize-failed")
            self.assertIn("not healthy with the size " + B4 + ", and it was not healthy before the change. The host runs on the old size "
                          + B2 + ", but it is not healthy", str(error))

    def test_a_restart_by_the_host_apply_gets_time_too(self):
        applied = []
        self.hooks["applied-host"] = lambda: applied.append(self.now)
        self.hooks["health"] = lambda: self.health.update(healthy=not applied or self.now >= applied[0] + timedelta(minutes=2))
        self.ok(self.run_deploy())
        self.assertIn("health: healthy", self.stdout)

    def test_a_failed_way_back_says_that_the_host_is_off(self):
        for name, call in (("no start", "start"), ("no size write", "size")):
            with self.subTest(name):
                self.world()
                self.fails(call)
                self.refused(self.run_deploy(), "resize-failed")
                self.assertEqual(self.power, "deallocated")
                text = self.alert_text()
                self.assertIn("THE HOST IS OFF. Azure shows the size " + B2, text)
                self.assertIn("gh workflow run ph-power.yml --repo " + w.REPO + " --ref main -f target=" + w.TARGET + " -f action=start", text)
                self.assertIn("A host that is off when ph-deploy begins is off again when it ends", text)
                # Its stop is recorded with the backup of this run, so ph-ops reports no stop without a backup.
                receipt = self.records["stop-200-1.json"]
                self.assertEqual((receipt["initialized"], receipt["mode"], receipt["vm_id"]), (False, "normal", w.vm_id()))
                self.maintenance_cleared()

    def test_a_host_that_was_off_is_off_again(self):
        with self.subTest("resized"):
            self.world()
            self.power = "deallocated"
            self.ok(self.run_deploy())
            self.assertEqual((self.power, self.vm["vm_size"]), ("deallocated", B4))
            self.assertEqual(self.steps()[-2:], ["pre-stop", "deallocate"])
            self.assertIs(self.records["stop-200-1.json"]["initialized"], True)
        with self.subTest("back on the old size"):
            self.world()
            self.power, self.offered = "deallocated", {B2}
            error = self.run_deploy()
            self.refused(error, "resize-failed")
            self.assertIn("It was off before this run, so the run stops it again.", str(error))
            self.assertEqual((self.power, self.vm["vm_size"]), ("deallocated", B2))
            self.assertEqual(self.steps()[-2:], ["pre-stop", "deallocate"])
        with self.subTest("the way back failed"):
            self.world()
            self.power = "deallocated"
            self.hooks["size"] = lambda: self.fails("start")
            self.refused(self.run_deploy(), "resize-failed")
            self.assertEqual(self.power, "deallocated")
            self.absent("command", "backup.sh", "--reason", "pre-stop")  # nothing runs on a host that is off
            self.assertIs(self.records["stop-200-1.json"]["initialized"], False)

    def test_a_cancelled_resize_clears_maintenance_and_the_next_run_goes_on(self):
        # (the call that is cut, the power and the size it leaves, whether the stop is recorded)
        cases = (("deallocate", "running", B2, False), ("resize-options", "deallocated", B2, True), ("size", "deallocated", B4, True),
                 ("start", "deallocated", B4, False), ("health", "running", B4, False))
        for call, power, size, recorded in cases:
            with self.subTest(call):
                self.world()

                def cut(call=call):
                    if call != "health" or self.vm["vm_size"] == B4:
                        self.hooks.clear()
                        raise KeyboardInterrupt()
                self.hooks[call] = cut
                with self.assertRaises(KeyboardInterrupt):
                    self.run_deploy()
                self.assertEqual((self.power, self.vm["vm_size"]), (power, size))
                self.assertEqual("stop-200-1.json" in self.records, recorded)
                self.assert_lapse()
                text = self.alerts[("host-run-cancelled", w.TARGET, "200-1")]["text"]
                self.assertIn("The run was changing the VM size", text)
                self.assertIn("A host that is off when ph-deploy begins is off again when it ends", text)
                self.assertTrue(text.endswith("gh workflow run ph-power.yml --repo " + w.REPO + " --ref main -f target=" + w.TARGET
                                              + " -f action=start"), text)
                self.new_run()
                self.ok(self.run_deploy())
                self.assertEqual((self.power, self.vm["vm_size"]), (power, B4))  # so the alert must name ph-power

    def test_a_stop_after_the_new_size_ran_needs_its_own_backup(self):
        self.world()
        starts = []

        def start():
            starts.append(self.vm["vm_size"])
            if len(starts) > 1:
                raise context.WorkflowError("azure-error", "CLI request failed")
        self.hooks["start"] = start
        with mock.patch.object(deploy, "settled_health", side_effect=lambda t, booting=False: not booting):
            self.refused(self.run_deploy(), "resize-failed")
        self.assertEqual((starts, self.power), ([B4, B2], "deallocated"))
        self.assertIn("THE HOST IS OFF", self.alert_text())
        self.assertIs(self.records["stop-200-1.json"]["initialized"], True)
        self.assertIn("VM size: start-failed: the VM does not run", self.stdout)  # the log names the error behind the cause

    def test_a_cancelled_start_retry_says_how_to_go_on(self):
        for when, size in (("during the retry", B4), ("after the retry", B4)):
            with self.subTest(when):
                self.world()
                self.power, retry = "deallocated", when == "during the retry"

                def start():
                    if self.vm["vm_size"] != B4:
                        raise context.WorkflowError("azure-error", "CLI request failed")
                    if retry:
                        self.hooks.clear()
                        raise KeyboardInterrupt()
                self.hooks["start"] = start
                if not retry:
                    self.patch(mock.patch.object(deploy, "host_guard", side_effect=KeyboardInterrupt()))
                with self.assertRaises(KeyboardInterrupt):
                    self.run_deploy()
                self.assertEqual(self.vm["vm_size"], size)
                text = self.alerts[("host-run-cancelled", w.TARGET, "200-1")]["text"]
                (self.assertIn if retry else self.assertNotIn)("The run was changing the VM size", text)
                self.assertNotIn("stop-200-1.json", self.records)

    def test_a_vm_that_does_not_start_gets_the_wanted_size_once(self):
        def start_only_on(size):
            def action():
                if self.vm["vm_size"] != size:
                    raise context.WorkflowError("azure-error", "CLI request failed")
            return action
        for name, wanted, live in (("the input", B2, B4), ("the configured size", "", D4)):
            with self.subTest(name):
                self.world(wanted=wanted, live=live)
                self.host_values["allowed_vm_sizes"] = [B2, B4]
                self.power, self.hooks["start"] = "deallocated", start_only_on(B2)
                self.ok(self.run_deploy())
                self.assertEqual(self.steps()[:4], ["start", "deallocate", B2, "start"])
                self.assertEqual(self.names().count("size"), 1)
                self.assertIn("did not start with the size " + live + "; trying " + B2 + " once", self.stdout)
                self.assertEqual((self.vm["vm_size"], self.power), (B2, "deallocated"))
        with self.subTest("it fails too"):
            self.world()
            self.power = "deallocated"
            self.fails("start")
            self.refused(self.run_deploy(), "resize-failed")
            self.assertEqual(self.steps()[:5], ["start", "deallocate", B4, "start", "deallocate"])
            self.assertEqual((self.names().count("start"), self.vm["vm_size"], self.power), (2, B2, "deallocated"))
            self.assertIn("THE HOST IS OFF. Azure shows the size " + B2, self.alert_text())
            self.assertFalse([n for n in self.records if n.startswith("stop-")])  # nothing ran, so no backup is missing
        with self.subTest("a stopped VM that fails too"):
            self.world()
            self.power = "stopped"
            self.fails("start")
            self.refused(self.run_deploy(), "resize-failed")
            self.assertEqual(self.power, "deallocated")
            self.assertFalse([n for n in self.records if n.startswith("stop-")])
        with self.subTest("the same size"):
            self.world(wanted=B2)
            self.power = "deallocated"
            self.fails("start")
            self.assertEqual(self.run_deploy().outcome, "azure-error")
            self.absent("size")
            self.assertEqual(self.names().count("start"), 1)
        with self.subTest("an upgrade that waits for its handoff goes on"):
            self.world(wanted=B2, live=B4)
            self.sha, self.deploy_pin = w.NEW, (w.NEW, "v0.2.0")
            self.pending()
            self.power, self.hooks["start"] = "deallocated", start_only_on(B2)
            self.ok(self.run_deploy())
            self.assertIn("mode: resume", self.stdout)
            self.assertEqual((self.vm["vm_size"], self.tags["sf-approved-sha"]), (B2, w.NEW))

    def test_the_input_is_refused_where_it_cannot_work(self):
        cases = {"a wrong name": dict(vm_size="Standard_B4ms"), "an Arm size": dict(vm_size="Standard_B4ps_v2"),
                 "a v6 size": dict(vm_size="Standard_D4as_v6"), "no text": dict(vm_size=4), "not in the list": dict(vm_size="Standard_E4as_v5"),
                 "with finalize_handoff": dict(vm_size=B4, finalize_handoff=True), "without the host stack": dict(vm_size=B4, stacks="tailnet")}
        for name, inputs in cases.items():
            with self.subTest(name):
                self.world()
                self.inputs.update(inputs)
                self.refused(self.run_deploy(), "invalid-input")
                self.assert_untouched()
        with self.subTest("no list"):
            self.world()
            del self.host_values["allowed_vm_sizes"]
            self.refused(self.run_deploy(), "invalid-input")
            self.assert_untouched()
        with self.subTest("a first install"):
            self.world()
            self.first_install_world()
            self.refused(self.run_deploy(), "invalid-input")
            self.assert_untouched()
        with self.subTest("a rollback"):
            self.world()
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(4)})
            self.refused(self.run_deploy(), "invalid-input")
            self.assert_untouched()
        with self.subTest("a resume"):
            self.world()
            self.sha, self.deploy_pin = w.NEW, (w.NEW, "v0.2.0")
            self.pending()
            self.refused(self.run_deploy(), "invalid-input")
            self.absent("deallocate")
            self.absent("size")

    def test_wrong_settings_and_a_missing_live_size_are_named(self):
        for bad in ([], None, "Standard_B4as_v2", ["Standard_B4as_v2", "Standard_D4as_v6"]):
            with self.subTest(allowed=bad):
                self.world(wanted="")
                self.host_values["allowed_vm_sizes"] = bad
                error = self.run_deploy()
                self.refused(error, "vm-size-settings")
                self.assertIn("allowed_vm_sizes in the host file must be a list", str(error))
                self.assert_untouched()
        with self.subTest("vm_size"):
            self.fresh()
            self.host_values["vm_size"] = "Standard_B4ms"
            self.refused(self.run_deploy(), "vm-size-settings")
            self.assert_untouched()
        with self.subTest("no live size"):
            self.fresh()
            del self.vm["vm_size"]
            self.refused(self.run_deploy(), "VM size")
            self.assert_untouched()
            self.fresh()
            del self.vm["vm_size"]
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(4)})
            self.inputs["finalize_handoff"] = True
            self.assertNotEqual(deploy.reason_of(self.run_deploy() or context.WorkflowError("ok")), "VM size")


class ResolveSizeTests(DeployTestCase):
    """The resolve job checks the input vm_size and prints its cost before anyone approves the run."""

    def setUp(self):
        super().setUp()
        self.host_values.update(vm_size=B2, allowed_vm_sizes=[B2, B4], location="uksouth", daily_run_hours=10,
                                headroom=100, monthly_credit=1000, pilot_monthly_cap=100)
        self.values.update(pilot_monthly_cap=100)
        self.prices = {B2: .1, B4: .2}
        self.patch(mock.patch.object(plan.cost, "retail_prices", self.retail))

    def retail(self, filter_text, *, endpoint, currency="USD"):
        size = re.search("armSkuName eq '([^']+)'", filter_text)[1]
        if size not in self.prices:
            raise RuntimeError("fixture")
        return [dict(retailPrice=self.prices[size], currencyCode="USD", unitOfMeasure="1 Hour")]

    def check(self, value, event=None):
        self.inputs["vm_size"] = value if event is None else event
        self.write_event()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            deploy.resolve_size(w.TARGET, value)
        return output.getvalue()

    def test_the_cost_is_printed_before_the_approval(self):
        output = self.check(B4)
        self.assertIn("configured size " + B2 + ": USD 0.1000 an hour, USD 30.00 for 30 days with 10 hours a day", output)
        self.assertIn("requested size " + B4 + ": USD 0.2000 an hour, USD 60.00 for 30 days with 10 hours a day", output)
        self.assertIn("budget of the host 100.00, monthly_credit 1000.00", output)
        self.assertIn("if your currency is not USD, convert them first", output)
        self.assertNotIn("WARNING", output)
        self.assertIn("requested size " + B4, Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text())
        self.absent("vm_show")  # no Azure login in this job

    def test_the_warnings_and_an_unavailable_price(self):
        # 30 days cost 60. The cap of 85 stops at 68, about four days early, so a month of 31 days does not fit.
        for values, expected in ((dict(pilot_monthly_cap=70), "80 % of the budget"), (dict(pilot_monthly_cap=85), "80 % of the budget"),
                                 (dict(monthly_credit=70), "85 % of monthly_credit"), (dict(monthly_credit=80), "85 % of monthly_credit")):
            with self.subTest(values):
                self.values.update(pilot_monthly_cap=100, monthly_credit=1000)
                self.values.update(values)
                self.assertIn("WARNING: " + B4 + " costs more than " + expected, self.check(B4))
        self.values.update(pilot_monthly_cap=100, monthly_credit=1000)
        for change, budget in ((dict(pilot_monthly_cap=70), "70.00"), (dict(headroom=70), "70.00"), (dict(headroom=70, override_cost=True), "100.00"),
                               (dict(pilot_monthly_cap=70.9, override_cost=True), "70.00"), (dict(pilot_monthly_cap=None), "35.00")):
            with self.subTest("the Azure budget follows the host file", change=change), mock.patch.dict(self.host_values, change):
                if self.host_values["pilot_monthly_cap"] is None:
                    del self.host_values["pilot_monthly_cap"]
                output = self.check(B4)
                self.assertIn("budget of the host " + budget, output)
                (self.assertNotIn if budget == "100.00" else self.assertIn)("WARNING: " + B4 + " costs more than 80 % of the budget", output)
        self.prices.clear()
        output = self.check(B4)
        self.assertIn("requested size " + B4 + ": price unavailable", output)
        self.assertNotIn("WARNING", output)
        del self.values["monthly_credit"], self.host_values["monthly_credit"]
        self.assertIn("budget and monthly_credit unavailable", self.check(B4))

    def test_a_wrong_size_is_refused_before_the_approval(self):
        for value in ("Standard_E4as_v5", "Standard_B4ms", "Standard_D4as_v6", "$(id)"):
            with self.subTest(value), self.assertRaises(context.WorkflowError) as caught:
                self.check(value)
            self.assertEqual(deploy.reason_of(caught.exception), "invalid-input")
        with self.subTest("a value that the event does not have"), self.assertRaises(context.WorkflowError):
            self.check(B4, event="")
        self.assertEqual(self.check(""), "")

    def test_the_resolve_command_fails_for_a_wrong_size(self):
        self.inputs["vm_size"] = "Standard_E4as_v5"
        self.write_event()
        with (mock.patch.dict(os.environ, SF_JOB_KIND="hostless"), contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO()) as err):
            code = load_cli().main(["resolve", "--target", w.TARGET, "--push", "--vm-size", "Standard_E4as_v5"])
        self.assertEqual(code, 1)
        self.assertIn("allowed_vm_sizes", err.getvalue())


class StartServicesTests(DeployTestCase):
    """A deploy path starts what a pre-stop backup stopped, after its refusals: Docker keeps those containers stopped after a boot."""

    def setUp(self):
        super().setUp()
        self.power = "deallocated"

    def test_stopped_services_run_before_the_upgrade(self):
        self.services_stopped = True
        self.ok(self.run_deploy())
        order = [self.at("start"), self.at("command", "sfctl", "health"), self.at("command", "sfctl", "start-services"),
                 self.at("command", "backup.sh"), self.at("command", "sfctl", "upgrade")]
        self.assertEqual(order, sorted(order), self.log)
        self.assertNotIn("host services:", self.stdout)

    def test_every_deploy_path_that_reads_health_starts_them(self):
        def finalize():
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
            self.entries = {caller: w.NEW for caller in self.entries}
            self.inputs["finalize_handoff"] = True

        def finished_rollback():
            self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
            self.tags.update({"sf-approved-sha": w.OLD, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)

        def resume():
            self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
        for change in (finalize, finished_rollback, resume):
            with self.subTest(change.__name__):
                self.fresh()
                self.power, self.services_stopped = "deallocated", True
                change()
                self.ok(self.run_deploy())
                self.at("command", "sfctl", "start-services")

    def test_a_refused_run_starts_nothing(self):
        self.services_stopped = True
        self.entries["ph-power.yml"] = w.OLD
        self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
        self.inputs["finalize_handoff"] = True
        self.kit["last-op"] = w.journal("complete", candidate=w.NEW, previous=w.OLD)
        self.refused(self.run_deploy(), "handoff-unresolved")
        # Only the clean-up starts them, for the pre-stop backup that stops them again.
        order = [self.at("start"), self.at("command", "sfctl", "start-services"),
                 self.at("command", "backup.sh", "--reason", "pre-stop"), self.at("deallocate")]
        self.assertEqual(order, sorted(order), self.log)
        self.assertEqual(self.commands().count(("sfctl", "start-services")), 1)
        self.assertIn("backup-200-1-" + self.kit["last-backup"]["backup_id"] + ".json", self.records)
        self.assertTrue(self.records["stop-200-1.json"]["initialized"])

    def test_a_stop_after_the_boot_is_repaired_by_the_next_run(self):
        self.services_stopped = True
        self.interrupt_on("status")  # after azure.start, before the services start
        with self.assertRaises(KeyboardInterrupt):
            self.run_deploy()
        self.assertEqual((self.power, self.services_stopped), ("running", True))
        self.new_run()
        self.ok(self.run_deploy())
        self.assertLess(self.at("command", "sfctl", "start-services"), self.at("command", "backup.sh"))

    def test_a_failing_start_never_keeps_the_vm_on(self):
        self.services_stopped, self.start_exit, self.start_stderr = True, 1, "ops-alert: fixture\n"
        with mock.patch.object(deploy.alerts, "from_kit_stderr", side_effect=RuntimeError("fixture")), \
                self.assertRaises(RuntimeError):
            self.run_deploy()
        self.assertEqual(self.power, "deallocated")

    def test_an_older_or_refusing_kit_never_blocks(self):
        def finished_rollback():
            self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
            self.tags.update({"sf-approved-sha": w.OLD, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
        for code, text in ((2, "the installed kit has no start-services command"), (1, "not started; the kit refused")):
            for name, change in (("upgrade", lambda: None), ("finished rollback", finished_rollback)):
                with self.subTest(name, code=code):
                    self.fresh()
                    self.power, self.start_exit = "deallocated", code
                    change()
                    self.ok(self.run_deploy())
                    self.at("command", "sfctl", "start-services")
                    self.assertIn("host services: " + text, self.stdout)
                    self.assertEqual(self.alert_kinds().count("deploy-failed"), 0)

    def test_a_host_that_does_not_answer_never_blocks(self):
        self.failing.add("start-services-transport")
        self.ok(self.run_deploy())
        self.assertIn("host services: not started; the host did not answer", self.stdout)
        self.at("command", "sfctl", "upgrade")
        self.assertNotIn("deploy-failed", self.alert_kinds())

    def test_the_kits_alert_is_raised(self):
        self.start_exit, self.start_stderr = 1, "ops-alert: fixture\n"
        self.ok(self.run_deploy())
        self.at("alert", "rollback-failed", "kit")

    def test_recovery_mode_starts_nothing(self):
        self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
        self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
        self.ok(self.run_deploy())
        self.at("start")
        self.at("command", "sfctl", "rollback")
        self.absent("command", "sfctl", "start-services")


class ReauthorizeTests(DeployTestCase):
    """Issue 83 P-T (brief 6.7, acceptance D.14): re-authorizing a restored VM behind deploy.REAUTHORIZE_RESTORED."""

    COMPLETE = "install-complete-" + (w.NEW_GUID if w else "") + ".json"
    RECORD = "reauthorize-" + (w.NEW_GUID + "-" + w.NEW if w else "") + ".json"
    STALE = "reauthorize-" + (w.NEW_GUID + "-" + w.OTHER if w else "") + ".json"

    def restored_world(self, kit=None, flag=True):
        """A rebuilt VM restored by ph-restore: no protocol tags, the old VM's install-complete record, callers at NEW."""
        self.patch(mock.patch.object(deploy, "REAUTHORIZE_RESTORED", flag))
        self.vm = dict(self.vm, vmId=w.NEW_GUID, timeCreated=(self.now - timedelta(hours=2)).isoformat())
        self.tags = {"sf-delivery-recipient": w.RECIPIENT + ";vm=" + w.NEW_GUID}
        self.kit = {"last-op": {"operation": "restore", "phase": "complete", "completed_at": self.until(-1)},
                    "last-backup": None, "service-op": None}
        self.entries = {caller: w.NEW for caller in self.entries}
        self.agent_current = kit or w.NEW

    def test_flag_is_off_and_restore_required_unchanged(self):
        self.assertIs(deploy.REAUTHORIZE_RESTORED, False)
        self.assertEqual(deploy.ALERTS["reauthorize-release-mismatch"], "deploy-failed")
        self.assertEqual(w.azure.TAG_WRITERS, {key: ("ph-deploy.yml", "ph-move.yml")
                                               for key in ("sf-approved-sha", "sf-recovery-sha", "sf-recovery-until")})
        self.restored_world(flag=False)
        self.refused(self.run_deploy(), "restore-required")
        self.assert_untouched()
        self.absent("plan", "host")

    def test_selection(self):
        cases = {
            "VM absent": lambda: setattr(self, "vm_present", False),
            "sf-recovery-sha present": lambda: self.tags.update({"sf-recovery-sha": w.OLD}),
            "sf-recovery-until present": lambda: self.tags.update({"sf-recovery-until": self.until(1)}),
            "target not active": lambda: setattr(self, "target_status", "parked"),
            "no install-complete record": lambda: self.records.pop("install-complete-" + w.GUID + ".json"),
            "install-complete for this VM": lambda: self.records.update({self.COMPLETE: {"sha": w.OLD}}),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.fresh()
                self.restored_world()
                change()
                self.refused(self.run_deploy(), "restore-required")
                self.assert_untouched()
                self.absent("plan", "host")
        with self.subTest("every condition met"):
            self.fresh()
            self.restored_world()
            self.assertEqual(deploy.select_path(deploy.Job(w.TARGET, "ph-deploy.yml"), self.current_vm(), self.directory)[0],
                             "reauthorize")

    def test_the_input_vm_size_is_refused(self):
        self.restored_world()
        self.host_values["allowed_vm_sizes"] = [B2, B4]
        self.inputs["vm_size"] = B4
        error = self.run_deploy()
        self.refused(error, "invalid-input")
        self.assertIn("vm_size is only for a host that is installed and approved", str(error))
        self.assert_untouched()

    def test_stopped_services_run_before_the_backup(self):
        for messaging_off in (False, True):  # True: restored without unfence, and the kit's start-services refuses
            with self.subTest(messaging_off=messaging_off):
                self.fresh()
                self.restored_world()
                self.power, self.services_stopped, self.messaging_off = "deallocated", True, messaging_off
                self.ok(self.run_deploy())
                self.assertLess(self.at("command", "sfctl", "start-services"), self.at("command", "backup.sh"))
                self.assertEqual(("sfctl", "messaging", "off") in self.commands(), messaging_off)

    def test_the_address_is_stored_after_the_approval(self):
        for fails in (False, True):
            with self.subTest(fails=fails):
                self.fresh()
                self.restored_world()
                self.without_address(fails=fails)
                self.ok(self.run_deploy())
                approved = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
                self.assertEqual([i > approved for i in self.address_writes()], [] if fails else [True])
                self.assertEqual(self.tags.get("sf-public-ip"), None if fails else w.IP)
                self.at("write", self.COMPLETE)

    def test_the_kits_messaging_refusal_is_recognised(self):
        kit = (ROOT / "hosting/paperclip-hermes/kit/kit-control.py").read_text(encoding="utf-8")
        self.assertIn("r.fail('" + deploy.MESSAGING_OFF, kit)

    def test_happy_paths(self):
        for kit in (w.NEW, w.OLD):
            with self.subTest(kit=kit):
                self.fresh()
                self.restored_world(kit=kit)
                self.ok(self.run_deploy())
                self.at("plan", "host")
                self.absent("apply")
                recipient = self.index(lambda e: e[0] == "check_recipient")
                guard = self.at("command", "sfctl", "status")
                backup = self.at("command", "backup.sh", "--reason", "pre-upgrade", "--target", w.TARGET, "--vm-id", w.vm_id())
                scan = self.at("nmap")
                record = self.at("write", self.RECORD)
                approved = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
                complete = self.at("write", self.COMPLETE)
                resolve = self.at("resolve", "restore-pending", "restore-" + w.NEW_GUID)
                self.assertEqual([recipient, guard, backup, scan, record, approved, complete, resolve],
                                 sorted([recipient, guard, backup, scan, record, approved, complete, resolve]), self.log)
                self.assertLess(self.at("command", "sfctl", "set-backup-credential"), backup)
                if kit == w.NEW:
                    self.absent("command", "sfctl", "upgrade")
                    self.absent("command", "sfctl", "complete-upgrade")
                else:
                    upgrade = self.at("command", "sfctl", "upgrade", w.NEW)
                    completion = self.at("command", "sfctl", "complete-upgrade", w.NEW)
                    self.assertLess(backup, upgrade)
                    self.assertLess(completion, approved)
                    self.assertEqual(self.kit["last-op"]["phase"], "complete")
                self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": w.NEW}])
                self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
                self.assertNotIn("sf-recovery-sha", self.tags)
                self.assertEqual(self.records[self.COMPLETE]["sha"], w.NEW)
                self.assertEqual(self.records[self.RECORD]["sha"], w.NEW)
                self.assertEqual(self.manifests(), [])
                self.assertNotIn("owner-trust-step", self.alert_kinds())
                self.absent("untag")
                self.maintenance_cleared()

    def test_records_the_rebuilt_node(self):
        node = "tailnet-node-" + w.NEW_GUID + ".json"
        self.restored_world()
        self.node_stdout = json.dumps(TailnetNodeTests.NODE) + "\n"
        self.ok(self.run_deploy())
        self.assertEqual((self.records[node]["node_id"], self.records[node]["vm_id"]), ("nExample1CNTRL", w.NEW_GUID))
        self.assertIn("tailnet node: recorded", self.stdout)

        def fail():
            raise RuntimeError("no answer")
        for name, prepare in (("nothing reported", lambda: None), ("no answer", lambda: self.hooks.update({"tailnet-node": fail}))):
            with self.subTest(name):
                self.fresh()
                self.restored_world()
                prepare()
                self.ok(self.run_deploy())
                self.assertIn("tailnet node: unrecorded", self.stdout)
                self.assertNotIn(node, self.records)
                self.at("resolve", "restore-pending", "restore-" + w.NEW_GUID)
        with self.subTest("already recorded"):
            self.fresh()
            self.restored_world()
            self.records[node] = {"vm_id": w.NEW_GUID, "node_id": "nOther", "dns_name": "example.example.ts.net"}
            self.ok(self.run_deploy())
            self.absent("command", "sfctl", "tailnet-node")
            self.assertEqual(self.records[node]["node_id"], "nOther")

    def test_refusals_write_no_approved_tag(self):
        first = sorted(self.entries)[0]
        cases = {
            "a caller entry at another SHA": (lambda: self.entries.update({first: w.OLD}), "reauthorize-release-mismatch"),
            "a caller entry absent": (lambda: self.entries.update({first: None}), "reauthorize-release-mismatch"),
            "finalize_handoff": (lambda: self.inputs.update(finalize_handoff=True), "handoff-unresolved"),
            "allow_stale_backup": (lambda: self.inputs.update(allow_stale_backup=True), "invalid-input"),
            "recipient mismatch": (lambda: setattr(self, "agent_recipient", w.OTHER_RECIPIENT), "recipient-mismatch"),
            "host uninitialized": (lambda: self.kit.update({"last-op": None}), "host-uninitialized"),
            "another upgrade unresolved": (lambda: self.kit.update({"last-op": w.journal("installing", candidate=w.OTHER),
                                                                    "last-backup": self.backup(self.now)}),
                                           "previous-upgrade-unresolved"),
            "no active kit": (lambda: setattr(self, "agent_current", None), "deploy-failed"),
            "first backup fails": (lambda: self.failing.add("backup"), "deploy-failed"),
            "upgrade fails": (lambda: (setattr(self, "agent_current", w.OLD), setattr(self, "upgrade_exit", 1)), "deploy-failed"),
            "completion fails": (lambda: (setattr(self, "agent_current", w.OLD), self.failing.add("complete-upgrade")),
                                 "deploy-failed"),
            "open public port": (lambda: self.open_ports.append(22), "port-scan-open"),
            "callers moved before the write": (lambda: self.hooks.update(nmap=lambda: self.entries.update({first: w.OLD})),
                                               "tags-changed"),
            # Current main, not the dispatch commit, is the approval: the dispatch commit still names this release.
            "main names another release": (lambda: setattr(self, "main_entries", dict(self.entries, **{first: w.OLD})),
                                           "reauthorize-release-mismatch"),
            "main moved before the write": (lambda: self.hooks.update(
                nmap=lambda: setattr(self, "main_entries", dict(self.entries, **{first: w.OLD}))), "tags-changed"),
            "recovery tag appeared before the write": (
                lambda: self.hooks.update(nmap=lambda: self.tags.update({"sf-recovery-sha": w.OLD})), "tags-changed"),
            "another approved SHA appeared before the write": (
                lambda: self.hooks.update(nmap=lambda: self.tags.update({"sf-approved-sha": w.OTHER})), "tags-changed"),
            "a re-authorization record for another SHA": (lambda: self.records.update({self.RECORD: {"sha": w.OTHER}}),
                                                          "install-records-disagree"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.fresh()
                self.restored_world()
                change()
                error = self.run_deploy()
                self.refused(error, reason)
                self.assertEqual(self.approved_writes(), [])
                self.assertNotIn(self.COMPLETE, self.records)
                self.absent("resolve", "restore-pending")
                if reason == "reauthorize-release-mismatch":
                    self.assertIn(("alert", "deploy-failed", w.NEW), self.log)
                    self.absent("command")

    def test_the_source_is_checked_before_anything_changes(self):
        """Issue 177."""
        fork = "example-fork/software-factory"
        changes = (("command", "sfctl", "start-services"), ("command", "sfctl", "messaging"), ("sas",),
                   ("command", "sfctl", "set-backup-credential"), ("command", "backup.sh"), ("command", "sfctl", "upgrade"), ("write",))

        def refused_early():
            self.refused(self.run_deploy(), "source-mismatch")
            for change in changes:
                self.absent(*change)
            self.assertEqual(self.approved_writes(), [])
            self.at("alert", "deploy-failed", w.NEW)
        with self.subTest("the host fetches from another repository"):
            self.restored_world(kit=w.OLD)
            self.agent_source = fork
            refused_early()
        with self.subTest("the run started the VM: only the cleanup touches the services"):
            self.fresh()
            self.restored_world(kit=w.OLD)
            self.agent_source, self.power = fork, "deallocated"
            self.refused(self.run_deploy(), "source-mismatch")
            self.absent("sas")
            self.absent("command", "sfctl", "upgrade")
            self.assertEqual((self.approved_writes(), self.power), ([], "deallocated"))
        with self.subTest("again just before the fetch"):
            self.fresh()
            self.restored_world(kit=w.OLD)
            self.hooks["backup"] = lambda: setattr(self, "agent_source", fork)
            self.refused(self.run_deploy(), "source-mismatch")
            self.at("command", "backup.sh")
            self.absent("command", "sfctl", "upgrade")
        with self.subTest("the restored kit is already this release: nothing is fetched"):
            self.fresh()
            self.restored_world(kit=w.NEW)
            self.agent_source = fork
            self.ok(self.run_deploy())
        with self.subTest("an earlier run already upgraded: nothing is fetched"):
            self.fresh()
            self.restored_world(kit=w.OLD)
            self.failing.add("complete-upgrade")
            self.refused(self.run_deploy(), "deploy-failed")
            self.new_run()
            self.failing.discard("complete-upgrade")
            self.agent_source = fork
            self.ok(self.run_deploy())

    def test_always_on_needs_one_more_run(self):
        for value in (True, False):
            with self.subTest(always_on=value):
                self.fresh()
                self.restored_world()
                self.host_values.update(always_on=value, operator_email="operator@example.com", alert_application={
                    "object_id": w.GUID, "identifier_uri": "api://budget", "monitor_application_id": w.GUID})
                self.ok(self.run_deploy())
                self.assertIn("re-authorization complete", self.stdout)
                self.assertEqual("dispatch ph-deploy once more to turn it off" in self.stdout, value)

    def test_moved_callers_recover_by_naming_the_first_release_again(self):
        """Issue 124: the recovery in docs/operator/before-flags.md, after main moved past an unfinished re-authorization."""
        self.restored_world(kit=w.OLD)
        self.failing.add("complete-upgrade")
        self.refused(self.run_deploy(), "deploy-failed")
        self.assertEqual((self.kit["last-op"]["phase"], self.kit["last-op"]["candidate_sha"]), ("healthy-awaiting-handoff", w.NEW))

        def release(sha, pin, main):
            self.new_run()
            self.sha, self.deploy_pin = sha, pin
            self.entries = {caller: main for caller in self.entries}
            return self.run_deploy()
        first = self.deploy_pin
        self.refused(release(w.NEW, first, w.OTHER), "reauthorize-release-mismatch")
        self.refused(release(w.OTHER, (w.OTHER, "v0.0.9"), w.OTHER), "previous-upgrade-unresolved")
        self.assertEqual(self.approved_writes(), [])
        self.assertNotIn(self.COMPLETE, self.records)
        self.ok(release(w.NEW, first, w.NEW))
        self.assertIn("re-authorization complete", self.stdout)
        self.assertEqual(self.approved_writes(), [{"sf-approved-sha": w.NEW}])
        self.assertEqual(self.records[self.COMPLETE]["sha"], w.NEW)

    def test_resume_before_and_after_the_tag_write(self):
        for kit in (w.NEW, w.OLD):
            with self.subTest("stop between the record and the tag write", kit=kit):
                self.fresh()
                self.restored_world(kit=kit)

                def stop():
                    if "sf-approved-sha" in self.pending_tags:
                        self.hooks.pop("tags")
                        raise KeyboardInterrupt()
                self.hooks["tags"] = stop
                with self.assertRaises(KeyboardInterrupt):
                    self.run_deploy()
                self.assertIn(self.RECORD, self.records)
                self.assertNotIn("sf-approved-sha", self.tags)
                self.new_run()
                start = len(self.log)
                self.ok(self.run_deploy())
                self.assertFalse([e for e in self.log[start:] if e[:2] == ("write", self.RECORD)])
                self.absent("command", "sfctl", "rollback")
                self.assertEqual(self.approved_writes(), [{"sf-approved-sha": w.NEW}])
                self.assertEqual(self.records[self.COMPLETE]["sha"], w.NEW)
                self.at("resolve", "restore-pending", "restore-" + w.NEW_GUID)
        with self.subTest("stop between the tag write and install-complete: the reapply tail finishes"):
            self.fresh()
            self.restored_world()
            with mock.patch.object(deploy, "reauthorized", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_deploy()
            self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
            self.assertNotIn(self.COMPLETE, self.records)
            self.new_run()
            self.inputs["stacks"] = "tailnet"
            start = len(self.log)
            self.ok(self.run_deploy())
            self.assertIn("mode: reapply", self.stdout)
            self.assertEqual([e for e in self.log[start:] if e[0] == "tags" and "sf-approved-sha" in e[1]], [])
            self.assertEqual(self.records[self.COMPLETE]["sha"], w.NEW)
            self.assertLess(self.at("nmap", start=start), self.at("write", self.COMPLETE, start=start))
            self.at("resolve", "restore-pending", "restore-" + w.NEW_GUID, start=start)
        with self.subTest("stop between install-complete and the alert: the reapply tail resolves it, the record is kept"):
            self.fresh()
            self.restored_world()

            def interrupt(kind, *args):
                if kind == "restore-pending":
                    raise KeyboardInterrupt()
            with mock.patch.object(deploy.alerts, "resolve", side_effect=interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_deploy()
            self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
            written = dict(self.records[self.COMPLETE])
            self.absent("resolve", "restore-pending")
            self.new_run()
            self.inputs["stacks"] = "tailnet"
            start = len(self.log)
            self.ok(self.run_deploy())
            self.assertIn("mode: reapply", self.stdout)
            self.assertFalse([e for e in self.log[start:] if e[:2] == ("write", self.COMPLETE)])
            self.assertEqual(self.records[self.COMPLETE], written)
            self.at("resolve", "restore-pending", "restore-" + w.NEW_GUID, start=start)
        with self.subTest("a stop before the tag write at another release: this release re-authorizes"):
            self.fresh()
            self.restored_world()
            self.records[self.STALE] = {"sha": w.OTHER, "vm_id": w.NEW_GUID}
            self.ok(self.run_deploy())
            self.assertEqual(self.approved_writes(), [{"sf-approved-sha": w.NEW}])
            self.assertEqual(self.records[self.RECORD]["sha"], w.NEW)
            self.assertEqual(self.records[self.COMPLETE]["sha"], w.NEW)
            self.at("resolve", "restore-pending", "restore-" + w.NEW_GUID)
        with self.subTest("the reapply tail finishes after an upgrade moved the approved SHA"):
            self.fresh()
            self.restored_world()
            self.tags["sf-approved-sha"] = w.NEW
            self.records[self.STALE] = {"sha": w.OTHER, "vm_id": w.NEW_GUID}
            self.inputs["stacks"] = "tailnet"
            self.ok(self.run_deploy())
            self.assertIn("mode: reapply", self.stdout)
            self.assertEqual(self.records[self.COMPLETE]["sha"], w.NEW)
            self.at("resolve", "restore-pending", "restore-" + w.NEW_GUID)
        with self.subTest("flag False: no reapply tail"):
            self.fresh()
            self.restored_world(flag=False)
            self.tags["sf-approved-sha"] = w.NEW
            self.records[self.RECORD] = {"sha": w.NEW}
            self.inputs["stacks"] = "tailnet"
            self.ok(self.run_deploy())
            self.assertNotIn(self.COMPLETE, self.records)
            self.absent("resolve", "restore-pending")


class PlanGuardFixturesTestCase(unittest.TestCase):
    """A.20 regression guard: merged plan-guard.py on the copied resume fixtures (green on the base too)."""

    def test_resume_plan_passes_merged_plan_guard(self):
        def guard(name):
            return subprocess.run([sys.executable, "-I", str(TOOLS / "plan-guard.py"), str(FIXTURES / name)],
                                  capture_output=True, text=True)
        passed = guard("plan-resume-existing-vm.json")
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        failed = guard("plan-resume-other-sha.json")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("AVM custom_data fingerprint changed/unknown", failed.stdout)


class HandoffStateTests(DeployTestCase):
    def test_owner_trust_step_alert_and_summary(self):
        self.ok(self.run_deploy())
        text = self.alerts[("owner-trust-step", w.TARGET, w.NEW)]["text"]
        summary = Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text()
        deadline = self.protocol_writes()[0]["sf-recovery-until"]
        self.assertIn(text, summary)
        for body in (text,):
            for caller in ("ph-ops.yml", "ph-power.yml", "ph-cost-guard.yml", "ph-backup-verify.yml"):
                self.assertIn(w.SOURCE + "/.github/workflows/" + caller + "` at `" + w.NEW, body)
            for phrase in (deadline, "python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo " + w.REPO + " --run-id 200 --apply",
                           "sf-handoff.py monitor --repo " + w.REPO + " --target " + w.TARGET + " --apply", "sf-approve.py",
                           "fresh pull_request event", "close and reopen", "finalize_handoff=true", "sf-bootstrap.sh trust"):
                self.assertIn(phrase, body)
            self.assertNotIn("@", body)
            self.assertNotIn("no finalize_handoff", body)
        self.assertIn("SF_HANDOFF_MANIFEST=", self.stdout)
        self.assertIn(self.manifests()[0], summary)
        # The only at-signs in the job summary are the manifest's pinned `uses:` lines.
        self.assertNotIn("@", summary.replace(self.manifests()[0], ""))

    def test_tag_write_rechecks_predicate_immediately_before(self):
        def moved_entry():
            self.entries["ph-ops.yml"] = w.NEW

        def changed_tag():
            self.tags["sf-approved-sha"] = w.OTHER

        def between():
            if "sf-recovery-sha" in self.pending_tags:
                self.entries["ph-power.yml"] = w.NEW
        for name, hook, recovery_written in (("caller moved before step 10", ("nmap", moved_entry), False),
                                             ("tags changed before step 10", ("nmap", changed_tag), False),
                                             ("caller moved between the two writes", ("tags", between), True)):
            with self.subTest(name):
                self.fresh()
                self.hooks[hook[0]] = hook[1]
                self.refused(self.run_deploy(), "tags-changed")
                self.assertEqual(self.approved_writes(), [])
                self.assertEqual(bool(self.protocol_writes()), recovery_written)
                self.assertEqual(self.manifests(), [])
                self.assertIn("deploy-failed", self.alert_kinds())

    def test_a_merge_on_main_after_the_run_was_started(self):
        # self.entries: the dispatch commit, which never changes. self.main_entries: main's head, where the merge is.
        def merged(sha):
            self.main_entries = {caller: sha for caller in self.entries}
        with self.subTest("a handoff merged before the approval: no upgrade starts"):
            merged(w.NEW)
            self.refused(self.run_deploy(), "handoff-unresolved")
            self.absent("sas")
            self.absent("command", "sfctl", "upgrade")
            self.assertEqual(self.protocol_writes(), [])
        with self.subTest("a handoff merged while the upgrade works: no tag write"):
            self.fresh()
            self.hooks["nmap"] = lambda: merged(w.NEW)
            self.refused(self.run_deploy(), "tags-changed")
            self.at("command", "sfctl", "upgrade")
            self.assertEqual(self.protocol_writes(), [])
        with self.subTest("a handoff merged between the two tag writes"):
            self.fresh()
            self.hooks["tags"] = lambda: merged(w.NEW) if "sf-recovery-sha" in self.pending_tags else None
            self.refused(self.run_deploy(), "tags-changed")
            self.assertEqual(self.approved_writes(), [])
        with self.subTest("a later release was installed and handed over: the old run does not go back"):
            self.fresh()
            self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
            self.tags["sf-approved-sha"] = w.NEW
            self.kit["last-op"] = w.journal("complete")
            merged(w.NEW)
            self.refused(self.run_deploy(), "handoff-unresolved")
            self.absent("command", "sfctl", "upgrade")
        with self.subTest("a rollback finds the forward handoff merged: it gives the manifest to go back"):
            self.fresh()
            self.rollback_world()
            merged(w.NEW)
            self.refused(self.run_deploy(), "rollback-handoff-pending")
            self.at("command", "sfctl", "rollback")
            self.assertEqual(len(self.manifests()), 1)
            self.absent("untag")
        for hours in (10, -1):
            with self.subTest("a rollback finds its own handoff merged: it finishes", hours=hours):
                self.fresh()
                self.rollback_world(approved=w.OLD, entries=w.NEW, hours=hours)
                self.kit["last-op"] = w.journal("rolled-back")
                merged(w.OLD)
                self.ok(self.run_deploy())
                self.at("untag")
                self.assertEqual(self.manifests(), [])
        with self.subTest("a merge between the kit rollback and the tag write"):
            self.fresh()
            self.rollback_world()
            self.hooks["rollback"] = lambda: merged(w.NEW)
            self.refused(self.run_deploy(), "tags-changed")
            self.assertEqual(self.approved_writes(), [])

    def finalizable(self, hours=10):
        self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(hours)})
        self.entries = {caller: w.NEW for caller in self.entries}
        self.inputs["finalize_handoff"] = True

    def resolved(self):
        return [e[1:] for e in self.log if e[0] == "resolve"]

    def unhealthy_on_health_call(self, number):
        calls = []

        def hook():
            calls.append(1)
            if len(calls) == number:
                self.health = {"healthy": False, "checks": {"compose": False}}
        self.hooks["health"] = hook

    def test_finalize_handoff(self):
        with self.subTest("merged and healthy"):
            self.finalizable()
            self.ok(self.run_deploy())
            untag = self.at("untag")
            recheck = max(i for i, e in enumerate(self.log[:untag]) if e[0] == "command" and e[1][:2] == ("sfctl", "health"))
            complete = self.at("command", "sfctl", "complete-upgrade", w.NEW, "--operation-id", "d" * 64)
            self.assertLess(recheck, untag)
            self.assertLess(untag, complete)
            self.assertLess(untag, self.at("resolve", "deploy-failed", "recovery-tags-" + w.NEW))  # the pre-PR14 key
            for kind, key in (("owner-trust-step", w.NEW), ("handoff-pending", "ops"), ("handoff-expiring", "ops"),
                              ("handoff-expired", "ops")):
                self.assertLess(complete, self.at("resolve", kind, key))
            self.assertEqual(self.log[untag][1], {"sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
            self.assertNotIn("sf-recovery-sha", self.tags)
            self.assertNotIn("sf-recovery-until", self.tags)
            self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
            self.assertEqual(self.protocol_writes(), [])
            self.assertEqual((self.kit["last-op"]["phase"], self.kit["last-op"]["candidate_sha"]), ("complete", w.NEW))
            resolved = self.resolved()
            self.assertIn(("owner-trust-step", w.NEW), resolved)
            self.assertIn(("deploy-failed", "recovery-tags-" + w.NEW), resolved)
            for kind in ("handoff-pending", "handoff-expiring", "handoff-expired"):
                self.assertIn((kind, "ops"), resolved)
            self.assertNotIn("NOTICE", self.stdout)
            self.assertIn("tags: sf-recovery-sha and sf-recovery-until removed", self.stdout)
            self.assertIn("finalize_handoff: complete", self.stdout)
            self.assertFalse(hasattr(deploy, "NOTICE_PL"))
            self.assertFalse(hasattr(deploy, "stop_at_recovery_removal"))
            self.assertEqual(self.alert_kinds(), [])
            self.absent("sas")
            self.absent("command", "sfctl", "upgrade")
            self.maintenance_cleared()
        with self.subTest("an entry still old"):
            self.fresh()
            self.finalizable()
            self.entries["ph-cost-guard.yml"] = w.OLD
            self.refused(self.run_deploy(), "handoff-unresolved")
            self.assertEqual(self.protocol_writes(), [])
            self.absent("resolve")
            self.absent("untag")
        with self.subTest("unhealthy"):
            self.fresh()
            self.finalizable()
            self.health = {"healthy": False, "checks": {"compose": False}}
            self.refused(self.run_deploy(), "finalize-unverified")
            self.absent("resolve")
            self.absent("untag")
            self.absent("command", "sfctl", "complete-upgrade")
        with self.subTest("not at sf-approved-sha"):
            self.fresh()
            self.finalizable()
            self.sha = w.OTHER
            self.refused(self.run_deploy(), "handoff-unresolved")
            self.absent("untag")
        with self.subTest("journal candidate is not the approved SHA"):
            self.fresh()
            self.finalizable()
            self.kit["last-op"] = w.journal("healthy-awaiting-handoff", candidate=w.OTHER, previous=w.OLD)
            self.refused(self.run_deploy(), "finalize-unverified")
            self.absent("resolve")
            self.absent("untag")
            self.absent("command", "sfctl", "complete-upgrade")
        with self.subTest("recovery SHA is not the journal's previous SHA"):
            self.fresh()
            self.finalizable()
            self.tags["sf-recovery-sha"] = w.OTHER
            self.refused(self.run_deploy(), "finalize-unverified")
            self.absent("untag")
            self.absent("command", "sfctl", "complete-upgrade")
        with self.subTest("a recovery tag beside a journal in another phase"):
            self.fresh()
            self.finalizable()
            self.kit["last-op"] = w.journal("installing", candidate=w.NEW, previous=w.OLD)
            self.refused(self.run_deploy(), "finalize-unverified")
            self.absent("untag")

    def test_finalize_stores_the_address_after_everything_that_a_rollback_needs_is_gone(self):
        self.finalizable()
        self.without_address()
        self.ok(self.run_deploy())
        self.assertEqual([self.log[i][1] for i in self.address_writes()], [{"sf-public-ip": w.IP}])
        write = self.address_writes()[0]
        self.assertLess(self.at("untag"), write)
        self.assertLess(self.at("command", "sfctl", "complete-upgrade", w.NEW), write)
        self.assertLess(self.at("resolve", "handoff-expired", "ops"), write)
        self.absent("nmap")
        for name, change in (("the upgrade is not completed", lambda: self.failing.add("complete-upgrade")),
                             ("the host is not healthy", lambda: self.health.update(healthy=False))):
            with self.subTest(name):
                self.fresh()
                self.finalizable()
                self.without_address()
                change()
                self.assertIsNotNone(self.run_deploy())
                self.assertEqual(self.address_writes(), [])

    def test_finalize_is_green_when_the_address_cannot_be_stored(self):
        for name, fails, ips in (("the write fails", True, None), ("Azure gives no address", False, [])):
            with self.subTest(name):
                self.fresh()
                self.finalizable()
                self.without_address(fails=fails)
                self.ips = self.ips if ips is None else ips
                self.ok(self.run_deploy())
                self.assertNotIn("sf-public-ip", self.tags)
                self.assertNotIn("sf-recovery-sha", self.tags)
                self.assertEqual(self.kit["last-op"]["phase"], "complete")
                self.assertIn("the address was not stored", self.stdout)
                self.assertIn("finalize_handoff: complete", self.stdout)
                self.assertEqual(self.alert_kinds(), [])

    def test_finalize_rerun_after_a_stop_between_untag_and_completion(self):
        self.finalizable()
        self.failing.add("complete-upgrade")
        self.refused(self.run_deploy(), "deploy-failed")
        self.at("untag")
        self.assertNotIn("sf-recovery-sha", self.tags)
        self.assertEqual(self.kit["last-op"]["phase"], "healthy-awaiting-handoff")
        self.absent("resolve", "owner-trust-step")
        self.at("alert", "deploy-failed", "finalize-" + w.NEW)
        self.log.clear()
        self.new_run()
        self.ok(self.run_deploy())
        self.absent("untag")
        self.at("command", "sfctl", "complete-upgrade", w.NEW)
        self.assertEqual(self.kit["last-op"]["phase"], "complete")
        self.assertIn(("owner-trust-step", w.NEW), self.resolved())
        self.assertIn("finalize_handoff: complete", self.stdout)

    def test_finalize_without_recovery_tags_checks_the_callers_at_main(self):
        # The tags are gone (a stop after their removal, or no upgrade journal), so clear_recovery does not run; the
        # dispatch commit still names NEW everywhere while main's live head has moved on.
        for name in ("journal awaiting handoff", "no upgrade journal"):
            with self.subTest(name, main="moved"):
                self.fresh()
                self.finalizable()
                del self.tags["sf-recovery-sha"], self.tags["sf-recovery-until"]
                if name == "no upgrade journal":
                    self.kit["last-op"] = {"protocol": 1, "operation": "backup", "phase": "complete"}
                    self.agent_current = w.NEW
                self.main_entries = dict(self.entries, **{"ph-ops.yml": w.OTHER})
                self.refused(self.run_deploy(), "tags-changed")
                self.at("github", "/repos/" + w.REPO + "/git/ref/heads/main")
                self.absent("command", "sfctl", "complete-upgrade")
                self.absent("resolve")
                self.absent("untag")
                self.assertEqual(self.protocol_writes(), [])
                self.assertNotIn("finalize_handoff: complete", self.stdout)
            with self.subTest(name, main="unchanged"):
                self.fresh()
                self.finalizable()
                del self.tags["sf-recovery-sha"], self.tags["sf-recovery-until"]
                if name == "no upgrade journal":
                    self.kit["last-op"] = {"protocol": 1, "operation": "backup", "phase": "complete"}
                    self.agent_current = w.NEW
                self.ok(self.run_deploy())
                self.at("github", "/repos/" + w.REPO + "/git/ref/heads/main")
                self.absent("untag")
                self.assertIn(("owner-trust-step", w.NEW), self.resolved())
                self.assertIn("finalize_handoff: complete", self.stdout)

    def test_finalize_closes_its_deploy_failed_alerts(self):
        self.finalizable()
        self.failing.add("complete-upgrade")
        self.refused(self.run_deploy(), "deploy-failed")
        self.at("alert", "deploy-failed", "finalize-" + w.NEW)
        self.absent("alert", "deploy-failed", w.NEW)
        self.absent("resolve", "deploy-failed", "finalize-" + w.NEW)
        self.log.clear()
        self.new_run()
        self.ok(self.run_deploy())
        complete = self.at("command", "sfctl", "complete-upgrade", w.NEW)
        self.assertLess(complete, self.at("resolve", "deploy-failed", "finalize-" + w.NEW))
        # The key of the other runs at the SHA (a reapply's host-apply or port-scan failure): finalize proves no fix.
        self.absent("resolve", "deploy-failed", w.NEW)

    def test_finalize_closes_the_pre_pr14_recovery_tags_alert_without_tags(self):
        # A pre-PR14 run stopped at the missing remover (key recovery-tags-<sha>); with no tags left, clear_recovery
        # does not run, so only finalize's own resolve can close it.
        self.finalizable()
        del self.tags["sf-recovery-sha"], self.tags["sf-recovery-until"]
        self.ok(self.run_deploy())
        self.absent("untag")
        complete = self.at("command", "sfctl", "complete-upgrade", w.NEW)
        self.assertLess(complete, self.at("resolve", "deploy-failed", "recovery-tags-" + w.NEW))

    def test_finalize_rerun_is_idempotent(self):
        with self.subTest("journal complete, no backup in between"):
            self.finalizable()
            self.ok(self.run_deploy())
            self.log.clear()
            self.new_run()
            self.ok(self.run_deploy())
            self.absent("untag")
            self.absent("command", "sfctl", "complete-upgrade")
            self.absent("command", "sf-host-agent", "status")
            self.assertIn(("owner-trust-step", w.NEW), self.resolved())
        with self.subTest("a backup overwrote last-op: the agent proves the approved kit"):
            self.fresh()
            self.finalizable()
            self.ok(self.run_deploy())
            self.log.clear()
            self.new_run()
            self.kit["last-op"] = {"protocol": 1, "operation": "backup", "phase": "complete"}
            self.agent_current = w.NEW
            self.ok(self.run_deploy())
            self.at("command", "sf-host-agent", "status")
            self.absent("untag")
            self.absent("command", "sfctl", "complete-upgrade")
        for name, current, recovery in (("agent current is not the approved SHA", w.OLD, False),
                                        ("recovery tags present without an upgrade journal", w.NEW, True)):
            with self.subTest(name):
                self.fresh()
                self.finalizable()
                if not recovery:
                    del self.tags["sf-recovery-sha"], self.tags["sf-recovery-until"]
                self.kit["last-op"] = {"protocol": 1, "operation": "backup", "phase": "complete"}
                self.agent_current = current
                self.refused(self.run_deploy(), "finalize-unverified")
                self.absent("untag")
                self.absent("command", "sfctl", "complete-upgrade")
                self.absent("resolve")

    def test_finalize_refuses_an_unreadable_status(self):
        # Tags already removed by a run that stopped before completion; finalize's own status read then fails.
        for mode in ("status-exit", "status-two-lines"):
            with self.subTest(mode):
                self.fresh()
                self.finalizable()
                del self.tags["sf-recovery-sha"], self.tags["sf-recovery-until"]
                self.agent_current = w.NEW
                calls = []

                def flaky():
                    calls.append(1)
                    if len(calls) == 3:  # host_guard's and start_services' reads pass; finalize's is unreadable
                        self.failing.add(mode)
                    else:
                        self.failing.discard(mode)
                self.hooks["status"] = flaky
                self.refused(self.run_deploy(), "finalize-unverified")
                self.assertEqual(len(calls), 3)
                self.absent("resolve")
                self.absent("command", "sfctl", "complete-upgrade")
                self.assertNotIn("finalize_handoff: complete", self.stdout)
                self.assertEqual(self.kit["last-op"]["phase"], "healthy-awaiting-handoff")
                self.log.clear()
                self.new_run()
                self.ok(self.run_deploy())
                self.at("command", "sfctl", "complete-upgrade", w.NEW)
                self.assertEqual(self.kit["last-op"]["phase"], "complete")
                self.assertIn("finalize_handoff: complete", self.stdout)

    def test_finalize_after_first_install(self):
        self.tags = {"sf-approved-sha": w.NEW, "sf-delivery-recipient": w.RECIPIENT + ";vm=" + w.GUID}
        self.entries = {caller: w.NEW for caller in self.entries}
        self.kit["last-op"] = None
        self.agent_current = w.NEW
        self.inputs["finalize_handoff"] = True
        self.ok(self.run_deploy())
        self.absent("untag")
        self.absent("command", "sfctl", "complete-upgrade")
        self.assertIn(("owner-trust-step", w.NEW), self.resolved())
        self.assertEqual(self.protocol_writes(), [])

    def test_finalize_with_an_expired_recovery_deadline_removes_the_tags(self):
        self.finalizable(hours=-1)
        self.ok(self.run_deploy())
        self.assertEqual(self.log[self.at("untag")][1], {"sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(-1)})
        self.assertNotIn("sf-recovery-until", self.tags)
        self.at("command", "sfctl", "complete-upgrade", w.NEW)

    def test_finalize_removes_a_partial_recovery_state(self):
        # Only sf-recovery-until left (a lost delete): finalize removes it, then completes the journal.
        self.finalizable()
        del self.tags["sf-recovery-sha"]
        self.ok(self.run_deploy())
        untag = self.at("untag")
        self.assertEqual(self.log[untag][1], {"sf-recovery-until": self.until(10)})
        self.assertNotIn("sf-recovery-until", self.tags)
        self.assertLess(untag, self.at("command", "sfctl", "complete-upgrade", w.NEW, "--operation-id", "d" * 64))
        self.assertIn(("owner-trust-step", w.NEW), self.resolved())
        self.assertEqual(self.protocol_writes(), [])

    def test_finalize_refuses_a_partial_state_with_a_wrong_recovery_sha(self):
        self.finalizable()
        self.tags["sf-recovery-sha"] = w.OTHER
        self.refused(self.run_deploy(), "finalize-unverified")
        self.absent("untag")
        self.absent("command", "sfctl", "complete-upgrade")

    def test_finalize_completion_failures(self):
        for name, failing, reason in (("completion exits non-zero", "complete-upgrade", "deploy-failed"),
                                      ("readback is not complete", "complete-readback", "deploy-failed")):
            with self.subTest(name):
                self.fresh()
                self.finalizable()
                self.failing.add(failing)
                self.refused(self.run_deploy(), reason)
                self.at("untag")
                self.at("command", "sfctl", "complete-upgrade", w.NEW)
                self.absent("resolve", "owner-trust-step")
                self.at("alert", "deploy-failed", "finalize-" + w.NEW)
                self.absent("resolve", "deploy-failed", "finalize-" + w.NEW)
                self.maintenance_cleared()
        with self.subTest("host unhealthy at the re-check before the removal"):
            self.fresh()
            self.finalizable()
            self.unhealthy_on_health_call(3)  # host_guard, finalize, then the re-check in clear_recovery
            self.refused(self.run_deploy(), "finalize-unverified")
            self.assertEqual(self.names().count("untag"), 0)
            self.absent("command", "sfctl", "complete-upgrade")
            self.assertIn("sf-recovery-sha", self.tags)
        with self.subTest("main moves a caller entry after the dispatch (e.g. a rollback manifest merged)"):
            self.fresh()
            self.finalizable()
            # The dispatch commit is immutable and still names NEW everywhere; only main's live head moved.
            self.main_entries = dict(self.entries, **{"ph-ops.yml": w.OTHER})
            self.refused(self.run_deploy(), "tags-changed")
            self.absent("untag")
            self.absent("command", "sfctl", "complete-upgrade")
            self.absent("resolve", "owner-trust-step")
            self.assertEqual(self.tags["sf-recovery-sha"], w.OLD)
            self.assertIn("sf-recovery-until", self.tags)
            self.at("github", "/repos/" + w.REPO + "/git/ref/heads/main")
        with self.subTest("remover readback mismatch"):
            self.fresh()
            self.finalizable()
            self.tag_filter = lambda tags: dict(tags, **{"sf-recovery-until": self.until(10)})
            self.refused(self.run_deploy(), "deploy-failed")
            self.at("untag")
            self.absent("command", "sfctl", "complete-upgrade")

    def test_completion_jobs_pin(self):
        self.assertEqual(deploy.COMPLETION_JOBS, frozenset({("ph-deploy.yml", "deploy", "production")}))
        for job in (("ph-move.yml", "prepare", "production"), ("ph-ops.yml", "ops", "production"),
                    ("ph-deploy.yml", "deploy", "staging"), ("ph-deploy.yml", "resolve", "production")):
            with self.subTest(job=job, tags="present"):
                self.fresh()
                self.finalizable()
                with mock.patch.object(deploy.context, "job", lambda: job):
                    self.refused(self.run_deploy(), "deploy-failed")
                self.absent("untag")
                self.absent("command", "sfctl", "complete-upgrade")
            with self.subTest(job=job, tags="already removed"):
                self.fresh()
                self.finalizable()
                del self.tags["sf-recovery-sha"], self.tags["sf-recovery-until"]
                with mock.patch.object(deploy.context, "job", lambda: job):
                    error = self.run_deploy()
                self.assertEqual(error.outcome, "invalid-request", (str(error), self.log))
                self.absent("command", "sfctl", "complete-upgrade")
                self.absent("resolve")

    def test_host_command_literals_only_in_their_owners(self):
        owners = {"complete-upgrade": "complete_journal", "join-receipt": "join_receipt"}
        for path in sorted((TOOLS / "sfwf").glob("*.py")):
            tree = ast.parse(path.read_text())
            functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Constant) and node.value in owners):
                    continue
                with self.subTest(file=path.name, line=node.lineno, literal=node.value):
                    if path.name == "runcmd.py":
                        continue
                    self.assertEqual(path.name, "deploy.py")
                    enclosing = [f.name for f in functions if f.lineno <= node.lineno <= f.end_lineno]
                    self.assertEqual(enclosing, [owners[node.value]])

    def test_upgrade_after_completion_passes_decide(self):
        self.finalizable()
        self.ok(self.run_deploy())
        self.log.clear()
        self.new_run()
        self.inputs["finalize_handoff"] = False
        self.sha, self.deploy_pin = w.OTHER, (w.OTHER, "v0.0.9")
        self.ok(self.run_deploy())
        self.assertIn("mode: upgrade", self.stdout)
        self.at("command", "sfctl", "upgrade", w.OTHER)
        self.assertEqual(self.tags["sf-recovery-sha"], w.NEW)

    def test_decide_refuses_handoff_finalized(self):
        self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
        self.tags.update({"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)})
        self.kit["last-op"] = w.journal("complete", candidate=w.NEW, previous=w.OLD)
        self.refused(self.run_deploy(), "handoff-finalized")
        self.absent("command", "sfctl", "rollback")
        self.absent("untag")
        self.assertEqual(self.protocol_writes(), [])
        self.at("alert", "deploy-failed", w.OLD)

    def test_new_reasons_open_deploy_failed_alerts(self):
        # Issue 83 (critic correction 1): Job.fail alerts only mapped reasons; the key is job.sha for ph-deploy.
        for reason in ("rollback-handoff-pending", "handoff-finalized", "tailnet-policy-unverified", "tailnet-join-receipt-unavailable",
                       "reauthorize-release-mismatch", "install-settings-refused", "tailnet-hostname-unknown", "source-mismatch"):
            with self.subTest(reason=reason):
                self.fresh()
                self.assertEqual(deploy.ALERTS[reason], "deploy-failed")
                job = deploy.Job(w.TARGET, "ph-deploy.yml")
                job.alert_key = job.sha = w.OLD
                with contextlib.redirect_stdout(io.StringIO()):
                    job.fail(deploy.refused(reason, "fixture"))
                self.assertEqual(self.log, [("alert", "deploy-failed", w.OLD)])

    def rollback_world(self, approved=None, entries=None, hours=10):
        approved, entries = approved or w.NEW, entries or w.OLD
        self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")
        self.pending(**{"sf-approved-sha": approved, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(hours)})
        self.entries = {caller: entries for caller in self.entries}

    def test_rollback_to_recovery_sha(self):
        with self.subTest("handoff not merged: callers at the recovery SHA"):
            self.rollback_world()
            self.ok(self.run_deploy())
            rollback = self.at("command", "sfctl", "rollback")
            health = self.at("command", "sfctl", "health", start=rollback)
            write = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
            untag = self.at("untag")
            self.assertLess(health, write)
            self.assertLess(write, untag)
            self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": w.OLD}])
            self.assertEqual(self.manifests(), [])
            self.assertEqual(self.tags["sf-approved-sha"], w.OLD)
            self.assertNotIn("sf-recovery-sha", self.tags)
            self.assertNotIn("sf-recovery-until", self.tags)
            self.assertIn(("owner-trust-step", w.NEW), self.resolved())  # the stale forward handoff
            untag = self.at("untag")
            self.assertLess(untag, self.at("resolve", "owner-trust-step", w.OLD))
            self.assertLess(untag, self.at("resolve", "deploy-failed", w.OLD))
            self.assertIn("rollback: complete", self.stdout)
            self.assertNotIn("NOTICE", self.stdout)
        with self.subTest("handoff already merged: callers at the candidate"):
            self.fresh()
            self.rollback_world(entries=w.NEW)
            self.refused(self.run_deploy(), "rollback-handoff-pending")
            self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": w.OLD}])
            self.assertEqual([m.encode() + b"\n" for m in self.manifests()], [handoff.manifest(w.TARGET, w.OLD, "v0.1.0", w.SOURCE)])
            self.at("alert", "owner-trust-step", w.OLD)
            self.at("alert", "deploy-failed", w.OLD)
            self.absent("untag")
            self.assertEqual(self.tags["sf-recovery-sha"], w.OLD)
        with self.subTest("crash between the approved restore and the manifest"):
            self.fresh()
            self.rollback_world(approved=w.OLD, entries=w.NEW)
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)  # the kit rollback ran
            self.refused(self.run_deploy(), "rollback-handoff-pending")
            self.assertEqual(self.protocol_writes(), [])
            self.absent("command", "sfctl", "rollback")
            self.absent("untag")
            self.assertEqual(len(self.manifests()), 1)
        with self.subTest("stopped between the recovery-tag and approved-tag writes: the host still runs the candidate"):
            self.fresh()
            self.rollback_world(approved=w.OLD, entries=w.OLD)  # journal: healthy-awaiting-handoff for NEW
            self.ok(self.run_deploy())
            rollback = self.at("command", "sfctl", "rollback")
            self.at("command", "sfctl", "health", start=rollback)
            self.assertLess(rollback, self.at("untag"))
            self.assertEqual(self.kit["last-op"]["phase"], "rolled-back")
            self.assertEqual(self.protocol_writes(), [])  # approved already the recovery SHA: no second write
            self.assertNotIn("already restored", self.stdout)
            self.assertEqual(self.manifests(), [])
        with self.subTest("handoff merged back after expiry: the rerun only removes authority"):
            self.fresh()
            self.rollback_world(approved=w.OLD, entries=w.OLD, hours=-1)
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
            self.ok(self.run_deploy())
            self.absent("command", "sfctl", "rollback")
            self.assertEqual(self.log[self.at("untag")][1], {"sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(-1)})
            self.assertEqual(self.protocol_writes(), [])
            self.assertNotIn("sf-recovery-sha", self.tags)
            # The rollback-handoff-pending run opened both keyed to the recovery SHA; the cleanup closes them.
            self.assertIn(("owner-trust-step", w.OLD), self.resolved())
            self.assertIn(("deploy-failed", w.OLD), self.resolved())
        with self.subTest("handoff merged back in the window: the rerun only removes the tags"):
            self.fresh()
            self.rollback_world(approved=w.OLD, entries=w.OLD)
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
            self.ok(self.run_deploy())
            self.absent("command", "sfctl", "rollback")
            untag = self.at("untag")
            self.assertLess(untag, self.at("resolve", "owner-trust-step", w.OLD))
            self.assertLess(untag, self.at("resolve", "deploy-failed", w.OLD))
            self.assertIn(("owner-trust-step", w.NEW), self.resolved())
        with self.subTest("sf-recovery-until expired, approved at the candidate"):
            self.fresh()
            self.rollback_world(hours=-1)
            self.refused(self.run_deploy(), "recovery-expired")
            self.assert_untouched()
        with self.subTest("sf-recovery-until expired while the host still runs the candidate"):
            self.fresh()
            self.rollback_world(approved=w.OLD, entries=w.OLD, hours=-1)  # journal: healthy-awaiting-handoff for NEW
            self.refused(self.run_deploy(), "recovery-expired")
            self.absent("command", "sfctl", "rollback")
            self.absent("untag")
            self.assertEqual(self.protocol_writes(), [])
        with self.subTest("main moves a caller entry while the run works: the cleanup keeps the tags"):
            self.fresh()
            self.rollback_world(approved=w.OLD, entries=w.OLD)
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
            self.hooks["health"] = lambda: setattr(self, "main_entries", dict(self.entries, **{"ph-ops.yml": w.NEW}))
            self.refused(self.run_deploy(), "tags-changed")
            self.absent("untag")
            self.absent("command", "sfctl", "rollback")
            self.assertEqual(self.tags["sf-recovery-sha"], w.OLD)
            self.assertIn("sf-recovery-until", self.tags)
            self.assertNotIn(("owner-trust-step", w.OLD), self.resolved())
        with self.subTest("unhealthy at the re-check before the removal"):
            self.fresh()
            self.rollback_world(approved=w.OLD, entries=w.OLD)
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
            self.unhealthy_on_health_call(2)  # host_guard, then the re-check in clear_recovery
            self.refused(self.run_deploy(), "rollback-failed")  # an alerted reason, not finalize's
            self.absent("untag")
            self.at("alert", "rollback-failed", w.OLD)
            self.assertNotIn(("owner-trust-step", w.OLD), self.resolved())
            self.assertNotIn(("deploy-failed", w.OLD), self.resolved())

    def test_rollback_cleanup_closes_its_rollback_failed_alert(self):
        self.rollback_world(approved=w.OLD, entries=w.OLD)
        self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
        self.unhealthy_on_health_call(2)  # host_guard, then the re-check in clear_recovery
        self.refused(self.run_deploy(), "rollback-failed")
        self.at("alert", "rollback-failed", w.OLD)
        self.absent("resolve", "rollback-failed")
        self.log.clear()
        self.new_run()
        self.health = {"healthy": True, "checks": {"compose": True}}
        self.ok(self.run_deploy())
        untag = self.at("untag")
        self.assertLess(untag, self.at("resolve", "rollback-failed", w.OLD))

    def test_rollback_acknowledgment_resumes_after_a_failed_alert_close(self):
        self.rollback_world(approved=w.OLD, entries=w.OLD)
        self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
        self.resolve_failures.add(("owner-trust-step", w.OLD))
        with self.assertRaises(RuntimeError):
            self.run_deploy()
        self.at("untag")
        self.assertNotIn("sf-recovery-sha", self.tags)
        self.assertNotIn("sf-recovery-until", self.tags)
        self.assertEqual([key for key in self.resolved() if key[1] in (w.OLD, w.NEW)], [])
        self.log.clear()
        self.new_run()
        self.ok(self.run_deploy())
        self.assertIn("mode: reapply", self.stdout)
        self.absent("command", "sfctl", "rollback")
        self.absent("untag")
        self.assertEqual(self.protocol_writes(), [])
        resolved = self.resolved()
        for key in (("owner-trust-step", w.OLD), ("deploy-failed", w.OLD), ("rollback-failed", w.OLD),
                    ("owner-trust-step", w.NEW)):
            self.assertIn(key, resolved)
        self.assertLess(self.index(lambda e: e[0] == "nmap"), self.at("resolve", "owner-trust-step", w.OLD))
        self.assertLess(self.index(lambda e: e[0] == "nmap"), self.at("resolve", "rollback-failed", w.OLD))

    def test_reapply_without_a_rollback_closes_no_alerts(self):
        self.sha, self.deploy_pin = w.OLD, (w.OLD, "v0.1.0")  # journal: the upgrade to OLD is complete
        self.ok(self.run_deploy())
        self.assertIn("mode: reapply", self.stdout)
        self.assertEqual(self.resolved(), [("port-scan-open", "ops"), ("expires", "ops")])

    def test_rollback_guards_before_and_after_the_write(self):
        with self.subTest("unhealthy after sfctl rollback"):
            self.rollback_world()
            self.hooks["rollback"] = lambda: self.health.update(healthy=False)
            self.refused(self.run_deploy(), "rollback-failed")
            self.at("command", "sfctl", "rollback")
            self.assertEqual(self.approved_writes(), [])
            self.assertIn("rollback-failed", self.alert_kinds())
            self.maintenance_cleared()
        with self.subTest("a caller entry moves between the rollback and the write"):
            self.fresh()
            self.rollback_world()
            self.hooks["rollback"] = lambda: self.entries.update({"ph-ops.yml": w.OTHER})
            self.refused(self.run_deploy(), "tags-changed")
            self.assertEqual(self.approved_writes(), [])
        with self.subTest("the recovery tag changes between the rollback and the write"):
            self.fresh()
            self.rollback_world()
            self.hooks["rollback"] = lambda: self.tags.update({"sf-recovery-sha": w.OTHER})
            self.refused(self.run_deploy(), "tags-changed")
            self.assertEqual(self.approved_writes(), [])
        with self.subTest("approved-tag readback mismatch"):
            self.fresh()
            self.rollback_world()
            self.tag_filter = lambda tags: dict(tags, **{"sf-approved-sha": w.NEW})
            self.refused(self.run_deploy(), "deploy-failed")
            self.assertEqual(self.approved_writes(), [{"sf-approved-sha": w.OLD}])
            self.assertEqual(self.manifests(), [])
            self.absent("alert", "owner-trust-step")

    def test_a_rollback_whose_kit_part_ran_is_repeated(self):
        def finished(entries=None, **kwargs):
            self.rollback_world(entries=entries, **kwargs)
            self.kit["last-op"] = w.journal("rolled-back", candidate=w.NEW, previous=w.OLD)
            self.rollback_exit = 1  # the kit refuses a second rollback
        with self.subTest("the first run stopped the VM after an unhealthy answer"):
            self.rollback_world()
            self.power = "deallocated"
            self.hooks["rollback"] = lambda: self.health.update(healthy=False)
            self.refused(self.run_deploy(), "rollback-failed")
            self.assertEqual((self.power, self.services_stopped, self.tags["sf-approved-sha"]), ("deallocated", True, w.NEW))
            self.assertEqual(self.kit["last-op"]["operation"], "backup")  # the pre-stop backup replaced the journal
            self.log.clear()
            self.new_run()
            self.health.update(healthy=True)
            self.rollback_exit = 1
            self.ok(self.run_deploy())
            self.absent("command", "sfctl", "rollback")
            write = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
            start = self.at("command", "sfctl", "start-services")
            order = [start, self.at("command", "sfctl", "health", start=start), write, self.at("untag")]
            self.assertEqual(order, sorted(order), self.log)
            self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": w.OLD}])
            self.assertIn("rollback: complete", self.stdout)
            self.assertIn(("owner-trust-step", w.NEW), self.resolved())  # the stale forward handoff
        with self.subTest("a backup replaced the journal but the candidate is still active"):
            self.fresh()
            self.rollback_world()
            self.kit["last-op"] = {"operation": "backup", "phase": "complete"}
            self.refused(self.run_deploy(), "rollback-failed")
            self.assertEqual(self.protocol_writes(), [])
        with self.subTest("handoff already merged"):
            self.fresh()
            finished(entries=w.NEW)
            self.refused(self.run_deploy(), "rollback-handoff-pending")
            self.absent("command", "sfctl", "rollback")
            self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": w.OLD}])
            self.assertEqual(len(self.manifests()), 1)
        with self.subTest("still unhealthy"):
            self.fresh()
            finished()
            self.health.update(healthy=False)
            error = self.run_deploy()
            self.refused(error, "rollback-failed")
            self.assertIn("sfctl health, then dispatch ph-deploy again", str(error))
            self.assertEqual(self.protocol_writes(), [])
            self.at("alert", "rollback-failed", w.OLD)
        with self.subTest("the recovery tag changes before the write"):
            self.fresh()
            finished()
            started = ("sfctl", "start-services")
            self.hooks["health"] = lambda: self.tags.update({"sf-recovery-sha": w.OTHER}) if started in self.commands() else None
            self.refused(self.run_deploy(), "tags-changed")
            self.assertEqual(self.approved_writes(), [])
        with self.subTest("after the window"):
            self.fresh()
            finished(hours=-1)
            self.refused(self.run_deploy(), "recovery-expired")
            self.assertEqual(self.protocol_writes(), [])
        with self.subTest("the journal names another candidate"):
            self.fresh()
            finished()
            self.kit["last-op"]["candidate_sha"] = w.OTHER
            self.refused(self.run_deploy(), "rollback-failed")
            self.at("command", "sfctl", "rollback")
            self.assertEqual(self.protocol_writes(), [])

    def test_rollback_alert_names_the_saved_manifest_not_the_run(self):
        self.rollback_world(entries=w.NEW)
        self.refused(self.run_deploy(), "rollback-handoff-pending")
        body = self.alerts[("owner-trust-step", w.TARGET, w.OLD)]["text"]
        summary = Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text()
        for text in (body, summary):
            self.assertNotIn("--run-id", text)
            self.assertIn("sf-handoff.py handoff --repo " + w.REPO + " --manifest FILE --apply", text)
            # finalize_handoff refuses a rolled-back journal: the last step is a plain dispatch at the recovery SHA.
            self.assertNotIn("finalize_handoff=true", text)
            self.assertIn("Then dispatch `ph-deploy` with `target=" + w.TARGET + "` (no finalize_handoff); the run at "
                          "the recovery SHA removes the recovery tags, also after the deadline.", text)
        self.assertIn(body, summary)

    def test_workflow_shape(self):
        data = workflow()
        self.assertEqual(policy.check(WORKFLOW), [])
        text = WORKFLOW.read_text()
        for word in ("sf-handoff", "sf-approve", "gh pr", "/pulls"):
            self.assertNotIn(word, text)
        self.assertEqual(data["permissions"], {})
        inputs = data["on"]["workflow_call"]["inputs"]
        self.assertEqual(list(inputs), ["environment", "nonce", "probe_only", "target", "stacks", "allow_stale_backup",
                                        "override_replace", "override_cost", "finalize_handoff", "vm_size"])
        self.assertEqual((inputs["vm_size"]["type"], inputs["vm_size"]["required"], inputs["vm_size"]["default"]), ("string", "false", ""))
        self.assertEqual((inputs["target"]["type"], inputs["target"]["default"]), ("string", ""))
        self.assertEqual((inputs["stacks"]["type"], inputs["stacks"]["default"]), ("string", "tailnet,host"))
        for name in ("allow_stale_backup", "override_replace", "override_cost", "finalize_handoff"):
            self.assertEqual((inputs[name]["type"], inputs[name]["default"]), ("boolean", "false"))
        jobs = data["jobs"]
        self.assertEqual(list(jobs), ["probe", "resolve", "push-check", "deploy"])
        self.assertEqual(jobs["probe"]["env"]["SF_IDENTITIES"], "deploy mint")
        self.assertEqual(jobs["resolve"]["env"]["SF_TARGET"], "${{ inputs.target }}")
        self.assertEqual(jobs["resolve"]["steps"][-1], {"id": "target", "run": policy.CLI + 'resolve --target "$SF_TARGET" --push --vm-size "$SF_VM_SIZE"'})
        self.assertEqual(jobs["resolve"]["env"]["SF_VM_SIZE"], "${{ inputs.vm_size }}")
        check = jobs["push-check"]
        self.assertEqual(check["permissions"], {"contents": "read", "issues": "write"})
        self.assertEqual(check["env"], {"SF_JOB_KIND": "hostless", "SF_IDENTITIES": "", "SF_WORKFLOW": "ph-deploy.yml",
                                        "GITHUB_TOKEN": "${{ github.token }}"})
        self.assertNotIn("needs", check)
        self.assertEqual(check["steps"][-1]["run"], policy.CLI + "deploy-push-check")
        host = jobs["deploy"]
        self.assertEqual(host["env"], {"SF_JOB_KIND": "host", "SF_IDENTITIES": "deploy mint", "SF_WORKFLOW": "ph-deploy.yml",
                                       "GITHUB_TOKEN": "${{ github.token }}", "SF_TARGET": "${{ needs.resolve.outputs.target }}",
                                       "SF_RECEIPT_ACCOUNT": "${{ vars.SF_RECEIPT_ACCOUNT }}"})
        self.assertEqual(host["permissions"], {"actions": "read", "contents": "read", "id-token": "write", "issues": "write",
                                               "pull-requests": "read", "statuses": "read"})
        self.assertEqual((host["needs"], host["environment"]), ("resolve", "production"))
        self.assertEqual(host["concurrency"], policy.HOST_GROUP)
        self.assertGreaterEqual(int(host["timeout-minutes"]), 240)
        commands = [step["run"].split("sf-workflow.py ")[-1] for step in host["steps"][2:]]
        self.assertEqual(commands, ["self-verify", "login deploy --side target", "login mint --side vault", "login deploy --side vault",
                                    "install age", "install terraform", "install nmap", "deploy"])

    def test_tags_only_through_public_writers(self):
        for name in ("deploy.py", "selftest.py", "handoff.py", "pushresolve.py"):
            tree = ast.parse((TOOLS / "sfwf" / name).read_text())
            for node in ast.walk(tree):
                with self.subTest(file=name, line=getattr(node, "lineno", 0)):
                    self.assertFalse(isinstance(node, ast.Attribute) and node.attr in ("_write_tags", "_delete_tags"))
                    self.assertFalse(isinstance(node, ast.Name) and node.id in ("_write_tags", "_delete_tags"))
                    if isinstance(node, ast.Call):
                        function = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                        first = node.args[0] if node.args else None
                        self.assertFalse(function == "az" and isinstance(first, ast.Constant) and first.value == "tag")


class ExpiryTests(DeployTestCase):
    """The expires tag: each approved run that ends well for the host moves it to 30 days later."""

    finalizable, rollback_world = HandoffStateTests.finalizable, HandoffStateTests.rollback_world
    restored_world = ReauthorizeTests.restored_world

    def reapply(self):
        self.tags["sf-approved-sha"] = w.NEW
        self.entries = {caller: w.NEW for caller in self.entries}

    def worlds(self):
        return {"upgrade": lambda: None, "the same release again": self.reapply, "finalize": self.finalizable,
                "resumed upgrade": lambda: self.pending(**{"sf-approved-sha": w.NEW, "sf-recovery-sha": w.OLD, "sf-recovery-until": self.until(10)}),
                "rollback": self.rollback_world, "restored host": self.restored_world}

    def in_world(self, name):
        self.fresh()
        self.worlds()[name]()
        self.tags["expires"] = self.until(-24)

    def assert_renewed(self):
        written = [e for e in self.log if e[0] == "tags" and "expires" in e[1]]
        self.assertEqual(len(written), 1, self.log)
        self.assertEqual(datetime.fromisoformat(written[0][1]["expires"]), datetime.fromisoformat(written[0][2]) + timedelta(days=30))
        self.assertEqual(self.tags["expires"], written[0][1]["expires"])
        self.assertIn("expires: renewed to " + self.tags["expires"][:10], self.stdout)
        self.at("resolve", "expires", "ops")

    def tag_write_fails(self):
        def stop():
            if "expires" in self.pending_tags:
                raise context.WorkflowError("azure-failed", "tag update")
        self.hooks["tags"] = stop

    def test_every_good_run_renews_a_passed_date(self):
        for name in self.worlds():
            with self.subTest(name):
                self.in_world(name)
                self.power = "deallocated"
                self.ok(self.run_deploy())
                self.assert_renewed()
                # ph-ops waits for a live maintenance tag, and shares the concurrency group (test_workflow_shape).
                write = self.index(lambda e: e[0] == "tags" and "expires" in e[1])
                maintenance = [e for e in self.log[:write] if e[0] == "tags" and "sf-maintenance-until" in e[1]]
                self.assertLess(self.at("start"), write)
                self.assertGreater(datetime.fromisoformat(maintenance[-1][1]["sf-maintenance-until"]), datetime.fromisoformat(self.log[write][2]))
                self.assertLess(self.index(lambda e: e[0] == "command" and e[1][:2] == ("sfctl", "health")), write)
                self.assertLess(write, self.at("deallocate"))
                self.maintenance_cleared()

    def test_first_install_renews_at_its_end(self):
        self.first_install_world()
        self.ok(self.run_deploy())
        self.assert_renewed()
        write = self.index(lambda e: e[0] == "tags" and "expires" in e[1])
        self.assertLess(self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1]), write)
        self.assertLess(write, self.at("write", "install-complete-" + self.vm["vmId"] + ".json"))

    def test_the_planned_stop_for_the_secrets_renews(self):
        # A person continues weeks after the VM was made: the date must not stop the VM that this stop leaves on.
        self.first_install_world()
        self.host_secrets = set()
        self.refused(self.run_deploy(), "operator-secrets-required")
        self.assert_renewed()
        self.assertEqual(self.power, "running")
        self.host_secrets = {"github-token", "openai-api-key"}
        self.new_run()
        self.now += timedelta(days=31)
        self.resume_render, self.data_disk = self.fresh_render, "mounted-existing"
        self.ok(self.run_deploy())
        self.assertEqual(datetime.fromisoformat(self.tags["expires"]).date(), (self.now + timedelta(days=30)).date())

    def test_a_refused_or_unfinished_run_does_not_renew(self):
        with self.subTest("guard"):
            self.in_world("the same release again")
            self.spent = 10 ** 6
            self.forecast = 10 ** 6
            self.assertIsNotNone(self.run_deploy())
            self.assertEqual(self.expiry_writes(), [])
        with self.subTest("unhealthy at the same release"):
            self.in_world("the same release again")
            self.health = {"healthy": False, "checks": {"compose": False}}
            self.assertIsNotNone(self.run_deploy())
            self.assertEqual(self.expiry_writes(), [])
        with self.subTest("rollback that waits for the handoff"):
            self.fresh()
            self.rollback_world(entries=w.NEW)
            self.refused(self.run_deploy(), "rollback-handoff-pending")
            self.assertEqual(self.expiry_writes(), [])

    def test_a_failed_write_fails_the_run_and_the_next_run_repairs_it(self):
        for name in self.worlds():
            for readback in (False, True):
                with self.subTest(name, readback=readback):
                    self.in_world(name)
                    old = self.tags["expires"]
                    if readback:
                        self.tag_filter = lambda tags, old=old: dict(tags, expires=old)
                    else:
                        self.tag_write_fails()
                    error = self.run_deploy()
                    self.refused(error, "deploy-failed")
                    self.assertIn("expires tag was not renewed; dispatch ph-deploy again", str(error))
                    self.assertIn("deploy-failed", self.alert_kinds())
                    self.assertEqual(self.manifests(), [])
                    self.absent("resolve", "expires")
                    self.maintenance_cleared()
                    self.log.clear()
                    self.tag_filter = None
                    self.new_run()
                    self.inputs["finalize_handoff"] = name == "finalize"
                    if name == "restored host":
                        self.inputs["stacks"] = "tailnet"  # this world knows no custom_data for the rebuilt VM
                    if name == "rollback":  # it is complete: the next dispatch is the release that main names
                        self.assertNotIn("sf-recovery-sha", self.tags)
                    self.ok(self.run_deploy())
                    self.assert_renewed()

    def test_a_failed_write_is_repaired_after_the_recovery_deadline(self):
        self.in_world("upgrade")
        self.tag_write_fails()
        self.refused(self.run_deploy(), "deploy-failed")
        self.assertEqual(self.tags["sf-approved-sha"], w.NEW)
        deadline = self.tags["sf-recovery-until"]
        self.now += timedelta(hours=25)
        self.log.clear()
        self.new_run()
        self.ok(self.run_deploy())
        self.assert_renewed()
        self.assertEqual((len(self.manifests()), self.tags["sf-recovery-until"]), (1, deadline))

    def test_a_date_in_another_spelling_is_renewed(self):
        self.in_world("the same release again")
        self.tags["Expires"] = self.tags.pop("expires")
        self.ok(self.run_deploy())
        self.assertEqual([len(self.expiry_writes()), "expires" in self.tags], [1, False])
        self.assertEqual(datetime.fromisoformat(self.tags["Expires"]).date(), (self.now + timedelta(days=30)).date())

    def test_a_failed_write_in_a_first_install_is_repaired(self):
        self.first_install_world()
        self.tag_write_fails()
        self.refused(self.run_deploy(), "deploy-failed")
        self.assertEqual((self.manifests(), self.power), ([], "running"))
        self.assertNotIn("install-complete-" + self.vm["vmId"] + ".json", self.records)
        self.new_run()
        self.resume_render, self.data_disk = self.fresh_render, "mounted-existing"
        self.log.clear()
        self.ok(self.run_deploy())
        self.assert_renewed()
        self.assertIn("install-complete-" + self.vm["vmId"] + ".json", self.records)

    def test_an_open_issue_does_not_fail_the_run(self):
        self.resolve_failures.add(("expires", "ops"))
        self.ok(self.run_deploy())
        self.assertEqual(len(self.expiry_writes()), 1)
        self.assertIn("the next ph-ops run closes it", self.stdout)

    def test_only_ph_deploy_calls_the_writer(self):
        callers_of = {path.name for path in (TOOLS / "sfwf").glob("*.py") if "set_expires(" in path.read_text()}
        self.assertEqual(callers_of, {"azure.py", "deploy.py"})
        tree = ast.parse((TOOLS / "sfwf/deploy.py").read_text())
        used = {f.name for f in tree.body if isinstance(f, ast.FunctionDef) for n in ast.walk(f)
                if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "renew_expiry"}
        self.assertEqual(used, {"existing", "complete_install", "require_operator_input", "main"})


if __name__ == "__main__":
    unittest.main()
