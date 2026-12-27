"""ph-selftest: job placement, fail-closed tests, fallback flips and the host tests (brief 7.E).

Tests take an injected transport; the host job runs against the offline world
(fixtures/deploy/world.py). selftest.now is patched; nothing leaves the process.
"""

import base64
import contextlib
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / "tests" / "fixtures" / "deploy"))

from sfwf import alerts, config, context, envelope, runcmd, status, timeguard  # noqa: E402
import workflow_policy as policy  # noqa: E402

# The base has no deploy module. Guarded so each named test reports its own failure there;
# after this PR the imports always succeed.
try:
    from sfwf import deploy, selftest  # noqa: E402
    import world as w  # noqa: E402
    World = w.DeployWorld
except ImportError:
    deploy = selftest = w = None

    class World:
        def setup_world(self):
            raise ImportError("sfwf.deploy is not on this tree")

WORKFLOW = ROOT / ".github" / "workflows" / "ph-selftest.yml"
STATUS_UPDATE = status.update  # the world replaces it
READ_SAS = "sv=2023-11-03&sp=r&sig=selftest-read-secret"


class Transport:
    """Fake transport. Host-test methods default to a passing state; scan uses the world's ARM and nmap."""

    def __init__(self, world):
        self.world, self.calls, self.target = world, [], w.TARGET
        self.echo, self.late = None, 0
        self.receipt_values = [("sas-150-1.json", self.receipt(world.now - timedelta(days=1)))]

    def receipt(self, minted, writer="ph-ops", canary=True):
        value = {"target": w.TARGET, "vm_id": w.vm_id(), "vm_guid": w.GUID, "recipient_fp": envelope.fingerprint(w.RECIPIENT),
                 "minted_at": minted.isoformat(), "expires_at": (minted + timedelta(days=7)).isoformat()}
        if writer is not None:
            value.update(writer=writer, canary=canary)
        return value

    def echo_check(self, value, name):
        """Runs the real script on a directory of its own. echo names the place that shows the parameter."""
        self.sent, self.name = base64.b64encode(value).decode("ascii"), name
        waagent = self.world.directory / "waagent"
        (waagent / "run-command-handler").mkdir(parents=True, exist_ok=True)
        (waagent / "run-command-handler" / "0.settings").write_text(json.dumps({"value": self.sent if self.echo == "server" else "encrypted"}))
        result = subprocess.run(["bash", "-c", runcmd.ECHO_SCRIPT.replace("/var/lib/waagent", str(waagent))],
                                env=dict(os.environ, ciphertext=self.sent), capture_output=True, text=True)
        answer = {"protectedParameters": [{"name": "ciphertext", "value": self.sent}] if self.echo == "answer" else None}
        return [{}, answer], runcmd.CommandResult(result.returncode, result.stdout, result.stderr)

    def activity(self, start):
        self.calls.append(("activity",))
        self.late -= 1
        return [{"operationName": {"value": "Microsoft.Compute/virtualMachines/runCommands/write"}, "status": {"value": state},
                 "category": {"value": "Administrative"}, "resourceId": w.vm_id() + "/runCommands/" + name,
                 "eventTimestamp": self.world.now.isoformat(),
                 "properties": {"requestbody": json.dumps({"value": self.sent}) if self.echo == "log" else ""}}
                for name, state in ((self.name, "Started" if self.late >= 0 else "Succeeded"), ("sf-agent-status", "Succeeded"))]

    def sas(self, permissions, expires):
        self.calls.append(("sas", permissions))
        return READ_SAS

    def vm(self):
        self.calls.append(("vm",))
        return self.world.current_vm()

    def receipts(self):
        self.calls.append(("receipts",))
        return list(self.receipt_values)

    def scan(self, vm):
        self.calls.append(("scan",))
        return deploy.port_scan(deploy.public_ip(w.TARGET, vm))


class Broken:
    """Every transport method raises (transport error) or returns a malformed value."""

    def __init__(self, mode):
        self.mode = mode

    def __getattr__(self, name):
        def method(*args, **kwargs):
            if self.mode == "error":
                raise RuntimeError("transport")
            return {"echo_check": ([], runcmd.CommandResult(0, "")), "sas": "", "put": 500, "az": {}, "tailnet_plan": {}, "host_plan": {}, "vm": {},
                    "receipts": [("sas-1-1.json", {})], "scan": None}[name]
        return method


class SelftestTestCase(World, unittest.TestCase):
    workflow = "ph-selftest.yml"
    job_id = "host"

    def setUp(self):
        self.setup_world()
        self.patch(mock.patch.object(selftest, "now", lambda: self.now))
        self.transport = Transport(self)

    def host(self):
        return self.run_deploy(lambda: selftest.host(self.transport))

    def summary(self):
        return Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text()

    def outputs(self):
        path = Path(os.environ["GITHUB_OUTPUT"])
        return dict(line.split("=", 1) for line in path.read_text().splitlines()) if path.exists() else {}

    def test_host_plan_uses_the_verified_source_repository(self):
        directory = mock.MagicMock()
        for vm in (False, True):
            tags = {"sf-release": "v0.2.0", "unrelated": "omit"}
            state = json.dumps(w.host_state.state(*([w.host_state.vm("recorded", tags=tags), w.host_state.invariants("recorded")] if vm else [])))
            with self.subTest(vm=vm), mock.patch.object(deploy, "host_stack", return_value=directory), \
                    mock.patch.object(selftest.terraform, "tf", return_value=state), \
                    mock.patch.object(config, "load", return_value={"source_repository": "example-other/software-factory"}), \
                    mock.patch.object(selftest, "_speculative") as plan:
                selftest.Transport(w.TARGET).host_plan()
                self.assertEqual(plan.call_args.args[1]["source_repository"], w.SOURCE)
                self.assertIs(plan.call_args.args[1]["bootstrap_render_for_new_vm"], not vm)
                self.assertEqual(plan.call_args.args[1]["bootstrap_custom_data"], "recorded" if vm else None)
                self.assertEqual(plan.call_args.args[1]["protocol_tags"], {k: v for k, v in tags.items() if vm and k in selftest.azure.PROTOCOL})

    def test_host_plan_keeps_the_live_size(self):
        values = {"vm_size": "Standard_B2as_v2", "allowed_vm_sizes": ["Standard_B2as_v2", "Standard_B4as_v2"]}
        body = {"properties": {"hardwareProfile": {"vmSize": "Standard_B4as_v2"}}}
        vm = [w.host_state.vm("recorded", tags={}, body=body), w.host_state.invariants("recorded")]
        for resources, expected in ((vm, "Standard_B4as_v2"), ([], "Standard_B2as_v2")):
            with self.subTest(expected), mock.patch.object(deploy, "host_stack", return_value=mock.MagicMock()), \
                    mock.patch.object(selftest.terraform, "tf", return_value=json.dumps(w.host_state.state(*resources))), \
                    mock.patch.object(config, "load_host_variables", return_value=dict(values)), \
                    mock.patch.object(selftest.azure, "vm_show", side_effect=AssertionError("the production job is no host job")), \
                    mock.patch.object(selftest, "_speculative") as plan:
                selftest.Transport(w.TARGET).host_plan()
                self.assertEqual(plan.call_args.args[1]["vm_size"], expected)

    def test_the_plan_of_self_tests_5_and_6_reads_the_live_tailnet(self):
        for environment, refresh in (("plan", True), ("production", False)):
            calls = []

            def tf(directory, *args, **auth):
                calls.append((args, auth["identity"]))
                return json.dumps({"resource_changes": []})
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            with self.subTest(environment), mock.patch.object(selftest.terraform, "tf", tf), \
                    mock.patch.object(deploy, "tailnet_variables", return_value=({}, "")), \
                    mock.patch.object(deploy, "tailnet_environment", contextlib.nullcontext), \
                    mock.patch.object(selftest.planmod, "tailnet_environment", contextlib.nullcontext), \
                    mock.patch.object(selftest.planmod, "stack_copy", lambda stack: contextlib.nullcontext(Path(directory.name))), \
                    mock.patch.object(selftest.planmod, "terraform_path"), mock.patch.object(selftest.planmod, "init"), \
                    mock.patch.object(deploy, "_init"):
                selftest.Transport(w.TARGET).tailnet_plan(issue_join_key=False, environment=environment)
                ((args, identity),) = [call for call in calls if call[0][0] == "plan"]
                self.assertEqual("-refresh=false" not in args, refresh, args)
                self.assertIn("-lock=false", args)
                self.assertEqual(identity, "plan" if refresh else "deploy")

    def test_tests_5_and_6_see_a_value_that_tailscale_left_out(self):
        policy = {"acl": "{}", "reset_acl_on_destroy": None}
        settings = {"https_enabled": True, "network_flow_logging_on": True, "devices_approval_on": False, "acls_external_link": ""}
        for test, kind, live, wanted, missing in (
                (selftest.test5, "tailscale_acl", policy, policy, None),
                (selftest.test5, "tailscale_acl", {"acl": ""}, policy, "acl"),
                (selftest.test6, "tailscale_tailnet_settings", settings, settings, None),
                (selftest.test6, "tailscale_tailnet_settings", dict(settings, https_enabled=False, network_flow_logging_on=False), settings,
                 "https_enabled, network_flow_logging_on")):
            with self.subTest(kind=kind, missing=missing):
                change = {"type": kind, "change": {"actions": ["update" if missing else "no-op"], "before": live, "after": wanted}}
                self.transport.tailnet_plan = lambda **_: {"resource_changes": [change]}
                result, reason = test(self.transport)
                self.assertEqual(result, "fail" if missing else "pass", reason)
                if missing:
                    self.assertTrue(reason.endswith("your configuration: " + missing), reason)

    def test_test7_does_not_say_that_azure_accepts_the_budget(self):
        budget = {"type": "azurerm_consumption_budget_subscription", "change": {"after": {"time_grain": "BillingMonth"}}}
        self.transport.host_plan = lambda: {"resource_changes": [budget]}
        result, reason = selftest.test7(self.transport)
        self.assertEqual(result, "pass")
        self.assertIn("Azure was not asked", reason)

    def test_job_placement(self):
        self.assertEqual((selftest.HOST_TESTS, selftest.PRODUCTION_TESTS, selftest.PLAN_TESTS), ((1, 8, 9), (2, 4, 7), (3, 5, 6)))
        self.assertEqual(sorted(selftest.HOST_TESTS + selftest.PRODUCTION_TESTS + selftest.PLAN_TESTS), list(range(1, 10)))
        self.assertEqual(policy.check(WORKFLOW), [])
        data = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(data["on"]["workflow_call"]["inputs"]["target"], {"type": "string", "required": "true"})
        jobs = data["jobs"]
        self.assertEqual(list(jobs), ["probe", "resolve", "host", "production", "plan", "push"])

        def commands(job):
            return [step["run"].split("sf-workflow.py ")[-1] for step in jobs[job]["steps"][2:]]
        self.assertEqual(commands("host"), ["self-verify", "login deploy --side target", "login mint --side vault", "install nmap", "selftest-host"])
        self.assertEqual(jobs["host"]["env"]["SF_JOB_KIND"], "host")
        self.assertEqual(jobs["host"]["concurrency"], policy.HOST_GROUP)
        for job, identities, last in (("production", "deploy mint", "selftest-production"), ("plan", "plan", "selftest-plan")):
            self.assertEqual(jobs[job]["env"]["SF_JOB_KIND"], "hostless")
            self.assertEqual(jobs[job]["env"]["SF_IDENTITIES"], identities)
            self.assertNotIn("concurrency", jobs[job])
            self.assertEqual(jobs[job]["steps"][-1], {"id": "tests", "run": policy.CLI + last})
            self.assertEqual(jobs[job]["outputs"], {"flips": "${{ steps.tests.outputs.flips }}", "mandatory": "${{ steps.tests.outputs.mandatory }}"})
        self.assertEqual((jobs["production"]["environment"], jobs["plan"]["environment"]), ("production", "plan"))
        push = jobs["push"]
        self.assertEqual(push["needs"], ["production", "plan"])
        self.assertEqual(push["permissions"], {"contents": "write"})
        runs = [step["run"].split("sf-workflow.py ")[-1] for step in push["steps"][2:]]
        self.assertEqual(runs, ["selftest-flip --test " + str(n) for n in (2, 3, 4, 5, 6, 7)] + ["selftest-push", "selftest-fail"])
        for step, number in zip(push["steps"][2:8], (2, 3, 4, 5, 6, 7)):
            source = "plan" if number in selftest.PLAN_TESTS else "production"
            self.assertEqual(step["if"], "${{ contains(format(' {0} ', needs." + source + ".outputs.flips), ' " + str(number) + " ') }}")
        self.assertEqual(push["steps"][-1]["if"], "${{ needs.production.outputs.mandatory == 'true' || needs.plan.outputs.mandatory == 'true' }}")
        text = WORKFLOW.read_text()
        for word in ("sf-handoff", "sf-approve", "gh pr", "/pulls"):
            self.assertNotIn(word, text)

    def test_the_results_of_all_three_jobs_stay_visible(self):
        issue, github = {"number": 1, "node_id": "fixture", "body": ""}, context.github
        pinned = {"data": {"pinIssue": {"issue": {"id": "fixture"}}}}
        with mock.patch.object(status, "update", STATUS_UPDATE), mock.patch.object(status, "_matches", lambda: [issue]), \
                mock.patch.object(alerts, "_patch", lambda number, values: issue.update(values)), \
                mock.patch.object(context, "github", lambda path, *args, **kw: pinned if path == "/graphql" else github(path, *args, **kw)):
            for run, job in (("150", self.host), ("151", lambda: self.run_deploy(lambda: selftest.production(Broken("error")))),
                             ("152", lambda: self.run_deploy(lambda: selftest.plan(Broken("error"))))):
                with mock.patch.dict(os.environ, GITHUB_RUN_ID=run):
                    self.assertIsNone(job(), self.log)
        for where, text in (("Status", issue["body"]), ("log", self.stdout), ("summary", self.summary())):
            with self.subTest(where):
                self.assertEqual([number for number in range(1, 10) if "\ntest " + str(number) + ": " not in text], [])
                for job, run in (("host", "150"), ("production", "151"), ("plan", "152")):
                    self.assertIn("self-tests of the job " + job + ": run " + run + ", attempt ", text)

    def test_uninitialized_host_refused(self):
        self.kit = {"last-op": None, "last-backup": None, "service-op": None}
        error = self.host()
        self.assertIsInstance(error, context.WorkflowError)
        self.assertEqual(deploy.reason_of(error), "host-uninitialized")
        self.assertEqual(self.transport.calls, [])
        self.assertNotIn("nmap", self.names())
        self.assertIn("maintenance cleared (60-second lapse)", self.stdout)
        self.assert_lapse()

    def test_each_test_fails_closed(self):
        for number in range(1, 10):
            for mode in ("error", "malformed"):
                with self.subTest(test=number, mode=mode):
                    transport = Broken(mode)
                    with mock.patch.object(deploy, "_nmap", lambda argv: subprocess.CompletedProcess(argv, 0, "<not-xml", "")):
                        if number == 9 and mode == "malformed":
                            transport = Transport(self)
                        result, reason = selftest.evaluate([number], transport)[number]
                    self.assertEqual(result, "fail", reason)
        with self.subTest("a malformed result tuple"):
            with mock.patch.dict(selftest.TESTS, {2: lambda transport: ("pass", None)}):
                self.assertEqual(selftest.evaluate([2], Broken("error"))[2][0], "fail")

    def test_test3_reads_the_backup_account_with_the_plan_identity(self):
        calls = []

        class Reads:
            def az(self, *args, identity, side):
                calls.append((args[:3], identity, side))
                if identity != "plan" or side != "vault":
                    raise context.WorkflowError("azure-error", "CLI request failed")  # deploy has no vault-RG read
                if args[1] == "account":
                    return {"immutableStorageWithVersioning": {"immutabilityPolicy": {"immutabilityPeriodSinceCreationInDays": 30}}}
                return {"immutableStorageWithVersioning": {"enabled": True}}
        self.assertIn(3, selftest.PLAN_TESTS)
        self.assertNotIn(3, selftest.PRODUCTION_TESTS)
        self.assertEqual(selftest.evaluate([3], Reads())[3][0], "pass", calls)
        self.assertEqual([(identity, side) for _, identity, side in calls], [("plan", "vault"), ("plan", "vault")])

    def test_fallback_flips_go_through_push(self):
        instance = {"prefix": "example", "default_target": w.TARGET}
        pushed = []
        with mock.patch.dict(selftest.FALLBACKS, {4: ("selftest_fallback_example", True)}), \
                mock.patch.object(selftest.pushmod, "push_branch", lambda branch, files, **kw: pushed.append((branch, files))), \
                mock.patch.object(config, "load", lambda path: dict(instance) if path == "config/instance.tfvars.json" else {}):
            results = selftest.production(Broken("error"))
            self.assertEqual(results[4][0], "fail")
            self.assertEqual(self.outputs(), {"flips": "4", "mandatory": "true"})  # tests 2 and 7 have no fallback
            selftest.flip(4)
            text = selftest.push()
        self.assertEqual(len(pushed), 1)
        branch, files = pushed[0]
        self.assertEqual(branch, "sf/selftest-" + w.RUN)
        self.assertEqual(list(files), ["config/instance.tfvars.json"])
        self.assertEqual(files["config/instance.tfvars.json"], text)
        changed = json.loads(text)
        self.assertEqual({k: v for k, v in changed.items() if instance.get(k) != v}, {"selftest_fallback_example": True})
        self.assertEqual({k: changed[k] for k in instance}, instance)

    def test_an_inactive_target_is_refused_before_any_test(self):
        self.target_status = "retired"
        for job in (selftest.production, selftest.plan):
            with self.subTest(job.__name__), mock.patch.object(selftest, "evaluate") as evaluate:
                with self.assertRaisesRegex(context.WorkflowError, "target-not-active"):
                    job(self.transport)
                evaluate.assert_not_called()
        self.assertEqual((self.outputs(), self.alert_kinds()), ({}, []))

    def test_no_fallback_is_mandatory_failure(self):
        self.assertEqual(selftest.FALLBACKS, {})
        selftest.plan(Broken("error"))
        self.assertEqual(self.outputs(), {"flips": "", "mandatory": "true"})
        with self.assertRaises(context.WorkflowError):
            selftest.flip(5)
        with mock.patch.object(selftest.pushmod, "push_branch") as push:
            self.assertIsNone(selftest.push())
        push.assert_not_called()
        with self.assertRaises(SystemExit) as caught:
            selftest.fail()
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(sorted(self.alert_kinds()), ["selftest-failed"] * len(selftest.PLAN_TESTS))

    def test_test8_mint_and_ops_canary_receipt(self):
        self.assertIsNone(self.host(), self.log)
        self.assertIn(("sas", "r"), self.transport.calls)
        self.assertNotIn(("sas", "cw"), self.transport.calls)
        self.assertIn("test 8: pass", self.summary())
        summary = Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text()
        for text in (self.stdout, summary, repr(self.log)):
            self.assertNotIn(READ_SAS, text)
            self.assertNotIn("selftest-read-secret", text)
        with self.subTest("a receipt older than 7 days fails"):
            self.transport.receipt_values = [("sas-150-1.json", self.transport.receipt(self.now - timedelta(days=8)))]
            self.assertEqual(selftest.test8(self.transport)[0], "fail")
        with self.subTest("a receipt for another recipient fails"):
            value = self.transport.receipt(self.now - timedelta(days=1))
            value["recipient_fp"] = envelope.fingerprint(w.OTHER_RECIPIENT)
            self.transport.receipt_values = [("sas-150-1.json", value)]
            self.assertEqual(selftest.test8(self.transport)[0], "fail")

    def test_test8_requires_ph_ops_canary_evidence(self):
        receipt = self.transport.receipt
        canary = ("sas-150-1.json", receipt(self.now - timedelta(days=2)))
        cases = {
            "a newer delivery-only ph-ops receipt (restore proof) fails": [canary, ("sas-160-1.json", receipt(self.now - timedelta(days=1), canary=False))],
            "a receipt without writer or canary evidence fails": [("sas-160-1.json", receipt(self.now - timedelta(days=5), writer=None))],
            "a ph-deploy receipt is not ph-ops canary evidence": [("sas-160-1.json", receipt(self.now - timedelta(days=5), writer="ph-deploy"))],
        }
        for name, values in cases.items():
            with self.subTest(name):
                self.transport.receipt_values = values
                self.assertEqual(selftest.test8(self.transport)[0], "fail")
        with self.subTest("a newer ph-deploy receipt does not hide the latest ph-ops canary receipt"):
            self.transport.receipt_values = [canary, ("sas-160-1.json", receipt(self.now - timedelta(days=1), writer="ph-deploy", canary=False))]
            self.assertEqual(selftest.test8(self.transport)[0], "pass")

    def test_test8_is_unavailable_until_ph_ops_has_to_renew(self):
        day, receipt = timedelta(days=1), self.transport.receipt
        old = receipt(self.now - 9 * day)
        other_vm = dict(receipt(self.now - 5 * day), vm_guid=w.NEW_GUID)
        # The credential of a deployment is good for 7 days, and ph-ops renews one that has less than 3 days left. The windows of
        # ph-ops can leave 16 hours without a run that may do it, so test 8 waits 18 hours more.
        overdue = 4 * day + timedelta(hours=18)
        for name, values, expected in (
                ("a new install", [receipt(self.now - day, writer=None)], "unavailable"),
                ("the last moment before the renewal", [old, receipt(self.now - 4 * day, writer=None)], "unavailable"),
                ("no run could renew it yet", [old, receipt(self.now - 4 * day - timedelta(hours=1), writer=None)], "unavailable"),
                ("the last moment of the wait", [old, receipt(self.now - overdue, writer=None)], "unavailable"),
                ("the renewal is overdue", [old, receipt(self.now - overdue - timedelta(seconds=1), writer=None)], "fail"),
                ("a deployment after the delivery of a restore", [receipt(self.now - 2 * day, canary=False), receipt(self.now - day, writer=None)], "unavailable"),
                ("ph-ops renews at once after a new VM", [other_vm, receipt(self.now - day, writer=None)], "fail"),
                ("the old VM is longer ago", [dict(other_vm, minted_at=old["minted_at"]), receipt(self.now - day, writer=None)], "unavailable"),
                ("only the old VM has a receipt", [other_vm], "fail"),
                ("no receipt at all", [], "fail")):
            with self.subTest(name):
                self.transport.receipt_values = [("sas-" + str(n) + "-1.json", value) for n, value in enumerate(values, 150)]
                result, reason = selftest.test8(self.transport)
                self.assertEqual(result, expected, reason)
                if expected == "unavailable":
                    self.assertIn("renews it in its first run after " + (timeguard.instant(values[-1]["minted_at"]) + 4 * day).strftime("%Y-%m-%d %H:%M"), reason)

    def test_test9_open_port_fails(self):
        self.open_ports = [22]
        error = self.host()
        self.assertEqual(deploy.reason_of(error), "selftest-failed")
        self.assertIn("test 9: fail: port-scan-open", self.summary())
        self.assertIn("port-scan-open", self.alert_kinds())
        for mode in ("zero-hosts", "short-count", "exit"):
            with self.subTest(scan=mode):
                self.scan_mode, self.open_ports = mode, []
                self.assertEqual(selftest.test9(self.transport), ("fail", "port-scan-incomplete"))

    def test_test1_finds_an_echo_in_each_place(self):
        for echo, expected, reason in ((None, "pass", "no echo of a protected parameter"), ("answer", "fail", "the answer of Azure shows"),
                                       ("server", "fail", "/var/lib/waagent on the server shows"), ("log", "fail", "the Activity Log shows")):
            with self.subTest(echo=echo):
                self.transport = Transport(self)
                self.transport.echo, self.stdout = echo, ""
                Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text("")
                error = self.host()
                self.assertEqual(None if error is None else error.outcome, None if echo is None else "selftest-failed", self.log)
                self.assertIn("test 1: " + expected + ": " + reason, self.summary())
                for text in (self.stdout, self.summary(), repr(self.log)):
                    self.assertNotIn(self.transport.sent[-48:], text)

    def test_test1_needs_a_search_that_ended(self):
        for text, code in (("", 0), ("0" * 64 + " 1\n", 0), (None, 1), ("2", 0)):  # no output, another value, a failed script, a failed search
            with self.subTest(text=text, code=code):
                check = Transport.echo_check

                def changed(value, name):
                    answers, result = check(self.transport, value, name)
                    output = result.stdout if text is None else result.stdout[:-2] + "2\n" if text == "2" else text
                    return answers, runcmd.CommandResult(code, output)
                with mock.patch.object(self.transport, "echo_check", changed):
                    self.assertEqual(selftest.test1(self.transport), ("fail", "the search on the server did not end"))

    def test_test1_waits_for_the_activity_log(self):
        self.transport.late = 3
        self.assertEqual(selftest.test1(self.transport)[0], "pass")
        self.assertEqual(self.transport.calls.count(("activity",)), 4)

    def test_test1_unavailable_is_non_blocking(self):
        self.transport.late = 1000
        outcome = {}
        self.assertIsNone(self.run_deploy(lambda: outcome.update(selftest.host(self.transport))), self.log)
        self.assertEqual(outcome[1][0], "unavailable")
        self.assertEqual((outcome[8][0], outcome[9][0]), ("pass", "pass"))
        self.assertEqual(self.alert_kinds(), [])

    def test_failed_test_raises_selftest_failed(self):
        self.transport.receipt_values = []
        error = self.host()
        self.assertIsInstance(error, context.WorkflowError)
        self.assertEqual(error.outcome, "selftest-failed")
        self.assertEqual([entry for entry in self.log if entry[0] == "alert"], [("alert", "selftest-failed", "8")])
        self.assertIn("test 8: fail", self.summary())
        self.assertIn("maintenance cleared (60-second lapse)", self.stdout)
        self.assert_lapse()


if __name__ == "__main__":
    unittest.main()
