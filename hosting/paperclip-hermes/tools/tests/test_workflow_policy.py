"""Exercise every reusable and template policy rule in temporary repositories."""

import copy
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

from test_sfwf_stdlib import ROOT, TOOLS
import workflow_policy as policy
from sfwf import callers
from sfwf.callers import SOURCE
from test_sfwf_callers import stanza

FRAGMENT = (TOOLS.parent / "workflows/self-checkout.yml").read_text()


def job_env(workflow, kind="hostless", identities=""):
    return dict(SF_JOB_KIND=kind, SF_IDENTITIES=identities, SF_WORKFLOW=workflow, GITHUB_TOKEN="${{ github.token }}")


def base_job(workflow, kind="hostless", identity=""):
    value = {"if": "!inputs.probe_only", "runs-on": "ubuntu-24.04", "timeout-minutes": 5,
             "permissions": {"contents": "read"}, "env": job_env(workflow, kind, identity)}
    if identity:
        value["permissions"].update({"id-token": "write", "statuses": "read"})
        value["environment"] = "plan" if identity == "plan" else "ops" if identity == "ops" else "production"
    return value


def model(workflow="ph-ops.yml"):
    identity = "plan" if workflow == "ph-plan.yml" else "deploy" if workflow in ("ph-restore.yml", "ph-move.yml", "ph-deploy.yml") else "ops"
    resolve = base_job(workflow)
    resolve["command"] = "resolve --target demo"
    resolve["outputs"] = {"target": "${{ steps.target.outputs.target }}"}
    host = base_job(workflow, "host", identity)
    host.update(needs="resolve", concurrency=copy.deepcopy(policy.HOST_GROUP))
    host["env"]["SF_TARGET"] = "${{ needs.resolve.outputs.target }}"
    host["command"] = "login " + identity + " --side target"
    probe = base_job(workflow, "probe", identity)
    probe["if"] = "inputs.probe_only"
    probe["environment"] = "${{ inputs.environment }}"
    probe["command"] = "print-claims"
    probe["env"]["SF_NONCE"] = "${{ inputs.nonce }}"
    return {"name": "fixture", "on": {"workflow_call": {"inputs": {key: {"type": kind, "required": False} for key, kind in (("environment", "string"), ("nonce", "string"), ("probe_only", "boolean"), ("phase", "string"))}}}, "permissions": {}, "jobs": {"resolve": resolve, "host": host, "probe": probe}}


def cost_dispatch_model():
    workflow = "ph-cost-guard.yml"
    value = model(workflow)
    value["jobs"]["host"]["command"] = None
    value["jobs"]["host"]["outputs"] = {"park": "${{ steps.cost.outputs.park }}"}
    value["jobs"]["host"]["extra_steps"] = "      - id: cost\n        run: " + policy.CLI + "cost-guard\n"
    dispatch = base_job(workflow)
    dispatch.update({"needs": ["resolve", "host"],
                     "if": "${{ !inputs.probe_only && needs.host.outputs.park == 'true' }}",
                     "permissions": {"actions": "write", "contents": "read"}, "command": "cost-dispatch"})
    dispatch["env"]["SF_TARGET"] = "${{ needs.resolve.outputs.target }}"
    value["jobs"]["dispatch"] = dispatch
    return value


def render(value, *, fragment=FRAGMENT, openings=None):
    value = copy.deepcopy(value)
    jobs = value.pop("jobs")
    text = yaml.safe_dump(value, sort_keys=False, width=1000) + "jobs:\n"
    for job_id, job in jobs.items():
        command = job.pop("command", None)
        extra = job.pop("extra_steps", "")
        opening = fragment if job.get("permissions", {}).get("id-token") == "write" else fragment[:fragment.rfind("  - run:")]
        if openings and job_id in openings:
            opening = openings[job_id]
        if job.get("concurrency", {}).get("cancel-in-progress") == "false":
            job["concurrency"]["cancel-in-progress"] = False
        job_text = yaml.safe_dump({job_id: job}, sort_keys=False, width=1000)
        text += "".join("  " + line + "\n" for line in job_text.splitlines())
        text += "    steps:\n" + "".join("    " + line if line.strip("\n") else line for line in opening.splitlines(keepends=True))
        if command:
            if command.startswith("resolve "):
                text += "      - id: target\n        run: " + policy.CLI + command + "\n"
            else:
                text += "      - run: " + policy.CLI + command + "\n"
        text += extra
    return text


class WorkflowPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        fragment = self.root / "hosting/paperclip-hermes/workflows/self-checkout.yml"
        fragment.parent.mkdir(parents=True)
        fragment.write_text(FRAGMENT)
        self.fragment = fragment
        self.path = self.root / ".github/workflows/ph-ops.yml"
        self.path.parent.mkdir(parents=True)
        self.addCleanup(policy.HOOKS.clear)

    def check(self, value=None, text=None, name="ph-ops.yml"):
        path = self.path.with_name(name)
        path.write_text(render(value or model(name)) if text is None else text)
        return policy.check(path, root=self.root)

    def assert_rule(self, rule, value=None, text=None, name="ph-ops.yml"):
        found = self.check(value, text, name)
        self.assertTrue(any("rule " + rule + ":" in item for item in found), found)

    def test_scheduled_caller_headers_pass_policy(self):
        for caller in ("ph-ops.yml", "ph-cost-guard.yml", "ph-backup-verify.yml"):
            with self.subTest(caller=caller):
                called = self.path.with_name(caller)
                called.write_text(render(model(caller)))
                path = self.root / "templates/instance/.github/workflows" / caller
                path.parent.mkdir(parents=True, exist_ok=True)
                text = callers.header(caller) + stanza(caller)
                self.assertIn("  schedule:", text)
                self.assertEqual(policy.check(path, root=self.root, text=text), [])
                result = subprocess.run(["actionlint", "-oneline", "-config-file", str(ROOT / ".github/actionlint.yaml"), "-"],
                                        input=text, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cost_dispatch_exact_channel(self):
        value = cost_dispatch_model()
        self.assertEqual(self.check(value, name="ph-cost-guard.yml"), [])
        result = subprocess.run(["actionlint", "-oneline", "-config-file", str(ROOT / ".github/actionlint.yaml"),
                                 str(self.path.with_name("ph-cost-guard.yml"))], cwd=self.root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cost_dispatch_near_misses_refused(self):
        changes = {
            "other job": lambda m: m["jobs"].update(other=m["jobs"].pop("dispatch")),
            "extra permissions": lambda m: m["jobs"]["dispatch"]["permissions"].update(issues="write"),
            "id-token": lambda m: m["jobs"]["dispatch"]["permissions"].update({"id-token": "write"}),
            "environment": lambda m: m["jobs"]["dispatch"].update(environment="ops"),
            "other if": lambda m: m["jobs"]["dispatch"].update({"if": "!inputs.probe_only"}),
            "expressionless if": lambda m: m["jobs"]["dispatch"].update({"if": "!inputs.probe_only && needs.host.outputs.park == 'true'"}),
            "probe bypass": lambda m: m["jobs"]["dispatch"].update({"if": "${{ needs.host.outputs.park == 'true' }}"}),
            "boolean if": lambda m: m["jobs"]["dispatch"].update({"if": "${{ !inputs.probe_only && needs.host.outputs.park == true }}"}),
            "other needs": lambda m: m["jobs"]["dispatch"].update(needs=["host"]),
            "extra command": lambda m: m["jobs"]["dispatch"].update(extra_steps="      - run: " + policy.CLI + "print-context\n"),
            "other command": lambda m: m["jobs"]["dispatch"].update(command="cost-dispatch --other"),
            "expression in run": lambda m: m["jobs"]["dispatch"].update(command="cost-dispatch ${{ needs.host.outputs.park }}"),
            "shell command": lambda m: m["jobs"]["dispatch"].update(command="cost-dispatch; true"),
            "host dispatch": lambda m: m["jobs"]["dispatch"]["env"].update(SF_JOB_KIND="host"),
            "extra env": lambda m: m["jobs"]["dispatch"]["env"].update(SF_PARK="${{ needs.host.outputs.park }}"),
            "checkout extra": lambda m: m["jobs"]["dispatch"].update(extra_steps="      - uses: actions/checkout@" + "a" * 40 + " # v1.0.0\n"),
            "dispatch outputs": lambda m: m["jobs"]["dispatch"].update(outputs={"park": "true"}),
            "host output extra": lambda m: m["jobs"]["host"]["outputs"].update(extra="true"),
            "host output literal": lambda m: m["jobs"]["host"].update(outputs={"park": "true"}),
            "host output other step": lambda m: m["jobs"]["host"].update(outputs={"park": "${{ steps.other.outputs.park }}"}),
            "host output missing": lambda m: m["jobs"]["host"].pop("outputs"),
            "host output wrong command": lambda m: m["jobs"]["host"].update(extra_steps="      - id: cost\n        run: " + policy.CLI + "print-context\n"),
        }
        for case, mutate in changes.items():
            with self.subTest(case=case):
                value = cost_dispatch_model()
                mutate(value)
                self.assertTrue(self.check(value, name="ph-cost-guard.yml"))
        for workflow in ("ph-ops.yml", "ph-power.yml", "ph-backup-verify.yml", "ph-host-monitor.yml"):
            with self.subTest(workflow=workflow):
                value = cost_dispatch_model()
                for job in value["jobs"].values():
                    job["env"]["SF_WORKFLOW"] = workflow
                self.assertTrue(self.check(value, name=workflow))
        # Host outputs are closed even when no dispatch job is present.
        for workflow in ("ph-ops.yml", "ph-cost-guard.yml"):
            with self.subTest(host_output_file=workflow):
                value = model(workflow)
                value["jobs"]["host"]["outputs"] = {"other": "${{ steps.cost.outputs.park }}"}
                self.assertTrue(self.check(value, name=workflow))

    def test_paths_preserve_workflow_and_fragment_line_endings(self):
        text = render(model())
        self.path.write_bytes(text.encode("ascii"))
        self.assertEqual(policy.check(self.path, root=self.root), [])
        self.path.write_bytes(text.replace("\n", "\r\n").encode("ascii"))
        self.assertTrue(any("rule style:" in finding for finding in policy.check(self.path, root=self.root)))
        self.path.write_bytes(text.encode("ascii"))
        self.fragment.write_bytes(FRAGMENT.replace("\n", "\r\n").encode("ascii"))
        self.assertTrue(any("rule s:" in finding or "rule n:" in finding for finding in policy.check(self.path, root=self.root)))

    def test_malformed_job_containers_return_syntax_findings(self):
        valid = yaml.load(render(model()), Loader=yaml.BaseLoader)
        for caller in (False, True):
            for field, value in ((None, "scalar"), ("env", "scalar"), ("env", []), ("permissions", "write-all"), ("permissions", []), ("steps", "scalar"), ("steps", {}), ("steps", ["scalar"]), ("steps", [{"env": "scalar"}]), ("steps", [{"with": []}])):
                with self.subTest(caller=caller, field=field, value=value):
                    data = copy.deepcopy(valid)
                    if field is None:
                        data["jobs"]["host"] = value
                    else:
                        data["jobs"]["host"][field] = value
                    path = self.root / "templates/instance/.github/workflows/caller.yml" if caller else self.path
                    found = policy.check(path, root=self.root, text=yaml.safe_dump(data))
                    self.assertTrue(any("rule syntax:" in item for item in found), found)

    def test_quoted_pr_write_permissions_rejected(self):
        for grant in ('"pull-requests": write', 'pull-requests: "write"', '"pull-requests": "write"'):
            for flow in (False, True):
                with self.subTest(grant=grant, flow=flow):
                    permissions = "permissions: {" + grant + "}" if flow else "permissions:\n  " + grant
                    reusable = render(model()) + "  forbidden:\n    " + permissions.replace("\n", "\n    ") + "\n"
                    self.assert_rule("h", text=reusable)
                    caller = "permissions: {}\nrun-name: ph-ops all run\njobs:\n  run:\n    " + permissions.replace("\n", "\n    ") + "\n"
                    path = self.root / "templates/instance/.github/workflows/caller.yml"
                    self.assertTrue(any("rule C4:" in item for item in policy.check(path, root=self.root, text=caller)))

    def test_fragment_checkout_inputs_are_fixed_independently_of_copy(self):
        for key, replacement in (("repository", "example-org/example-instance"), ("ref", "a" * 40), ("path", "other"), ("persist-credentials", "true")):
            with self.subTest(key=key):
                fragment = FRAGMENT.replace("      " + key + ": " + {"repository": "${{ steps.self.outputs.repo }}", "ref": "${{ steps.self.outputs.sha }}", "path": "sf", "persist-credentials": "false"}[key], "      " + key + ": " + replacement)
                self.assertNotEqual(fragment, FRAGMENT)
                self.fragment.write_text(fragment)
                self.assert_rule("s", text=render(model(), openings={key: fragment[:fragment.rfind("  - run:")] if key == "resolve" else fragment for key in model()["jobs"]}))
        self.fragment.write_text(FRAGMENT)

    def test_tree_writer_assertion_allows_registered_latch(self):
        release = ROOT / ".github/workflows/release-notes-gate.yml"
        audit_root = self.root / "audit"
        workflows = audit_root / ".github/workflows"
        workflows.mkdir(parents=True)
        (workflows / release.name).write_text(release.read_text())
        value = model("ph-plan.yml")
        latch = base_job("ph-plan.yml")
        latch["permissions"]["statuses"] = "write"
        value["jobs"]["latch"] = latch
        (workflows / "ph-plan.yml").write_text(render(value))
        with mock.patch.dict(self.test_statuses_write_only_latch_jobs.__globals__, ROOT=audit_root):
            self.test_statuses_write_only_latch_jobs()

    def test_read_only_pull_request_metadata_is_permitted(self):
        for source in ('github("/repos/example-org/example-instance/pulls/1", "GET")',
                       'github("/repos/example-org/example-instance/pulls/1")',
                       'P = "/pulls/1"\nM = "GET"\ngithub(base + P, method=M)',
                       'client.get("/pulls/1")',
                       'github("/pulls/1", "GET")\ngithub("/issues", "POST", {})'):
            with self.subTest(source=source):
                path = self.root / "hosting/paperclip-hermes/tools/sfwf/fixture.py"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source + "\n")
                self.assertEqual(policy.check_repository(self.root, [path]), [])

    def test_positive_host_workflow(self):
        self.assertEqual(self.check(), [])
        lint = subprocess.run(["actionlint", "-oneline", "-config-file", str(ROOT / ".github/actionlint.yaml"), str(self.path)],
                              cwd=self.root, capture_output=True, text=True)
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)

    def test_rules_a_to_s(self):
        changes = {
            "a": lambda m: m.update(on={"push": {}}),
            "b": lambda m: m["jobs"]["host"]["env"].update(SF_WORKFLOW="ph-other.yml"),
            "c": lambda m: m["jobs"]["host"]["concurrency"].update(queue="min"),
            "d": lambda m: m["jobs"].update(other=copy.deepcopy(m["jobs"]["host"])),
            "e": lambda m: m["jobs"]["host"].update(uses="example-org/example-instance/.github/workflows/ph-ops.yml@" + "a" * 40),
            "f": lambda m: m["on"]["workflow_call"]["inputs"].pop("probe_only"),
            "g": lambda m: m["jobs"]["host"].update(secrets="inherit"),
            "h": lambda m: m["jobs"]["host"]["permissions"].update({"pull-requests": "write"}),
            "i": lambda m: m["jobs"]["host"]["permissions"].update(contents="write"),
            "j": lambda m: m["jobs"]["host"]["env"].update(SF_IDENTITIES="mint"),
            "k": lambda m: m["jobs"]["host"].update(environment="ops"),
            "l": lambda m: m["jobs"]["host"].update(command="tailscale"),
            "m": lambda m: m["jobs"]["host"].update(command="plan --var allow_disk_destroy=true"),
            "n": lambda m: m["jobs"]["host"].update(extra_steps="      - run: " + policy.CLI + "print-context\n"),
            "p": lambda m: m["jobs"]["host"]["env"].update(SF_TARGET="demo"),
            "q": lambda m: m["jobs"]["host"].update(extra_steps="      - run: az vm list\n"),
            "r": lambda m: m["jobs"]["host"]["permissions"].pop("statuses"),
        }
        for rule, mutate in changes.items():
            name = "ph-deploy.yml" if rule == "k" else "ph-ops.yml"
            value = model(name)
            mutate(value)
            text = render(value)
            if rule == "n":
                text = text.replace("        path: sf\n", "        path: 'sf'\n")
            with self.subTest(rule=rule):
                self.assert_rule(rule, text=text, name=name)
        self.fragment.write_text(FRAGMENT.replace(" # v7.0.1", " # checkout v7.0.1"))
        self.assert_rule("s")

    def test_ph_deploy_host_job_is_deploy(self):
        """P-B: ph-deploy's single host job is `deploy` (azure.PIN_JOBS); rule c refuses `host` there."""
        def renamed(workflow, job_id):
            value = model(workflow)
            value["jobs"] = {(job_id if key == "host" else key): job for key, job in value["jobs"].items()}
            return value
        self.assertEqual(self.check(renamed("ph-deploy.yml", "deploy"), name="ph-deploy.yml"), [])
        self.assert_rule("c", renamed("ph-deploy.yml", "host"), name="ph-deploy.yml")
        for workflow in ("ph-ops.yml", "ph-restore.yml"):
            with self.subTest(workflow=workflow):
                self.assert_rule("c", renamed(workflow, "deploy"), name=workflow)

    def test_rule_q_commands(self):
        for command in ("az", "terraform", "curl", "gh", "wget", "bash"):
            with self.subTest(command=command):
                value = model()
                value["jobs"]["host"]["extra_steps"] = "      - run: " + command + " anything\n"
                self.assert_rule("q", value)
        for suffix in ("status | cat", "status; true", "status && true", "status $(bash)", "resolve --target ${{ inputs.target }}"):
            with self.subTest(suffix=suffix):
                value = model()
                value["jobs"]["host"]["command"] = suffix
                self.assert_rule("q", value)

        value = model()
        value["jobs"]["host"]["extra_steps"] = "      - run: |\n          " + policy.CLI + "print-context\n          bash anything\n"
        self.assert_rule("q", value)

    def test_probe_isolation_and_fragment_drift(self):
        value = model()
        value["jobs"]["probe"]["env"].pop("SF_NONCE")
        self.assert_rule("f", value)
        value = model()
        value["jobs"]["resolve"]["if"] = "inputs.probe_only || !inputs.probe_only"
        self.assert_rule("f", value)
        self.fragment.write_text(FRAGMENT.replace("unverified job workflow context", "changed check"))
        self.assert_rule("s")

    def test_host_job_ids(self):
        value = model()
        value["jobs"]["deploy"] = value["jobs"].pop("host")
        self.assert_rule("c", value)
        value = model()
        value["jobs"]["host"]["name"] = "host"
        self.assert_rule("c", value)
        value = model("ph-restore.yml")
        host = value["jobs"].pop("host")
        host["if"] = "inputs.phase == 'restore'"
        host["environment"] = "restore"
        value["jobs"]["other"] = host
        self.assert_rule("c", value, name="ph-restore.yml")
        value["jobs"].pop("other")
        rebuild = copy.deepcopy(host)
        rebuild["if"] = "${{ inputs.phase == 'rebuild' }}"
        rebuild["environment"] = "production"
        value["jobs"].update(rebuild=rebuild, restore=host)
        self.assertEqual(self.check(value, name="ph-restore.yml"), [])

    def test_monitor_group_exception(self):
        for name, job_id, block, passes in (("ph-host-monitor.yml", "monitor", policy.MONITOR_GROUP, True), ("ph-ops.yml", "monitor", policy.MONITOR_GROUP, False), ("ph-host-monitor.yml", "other", policy.MONITOR_GROUP, False), ("ph-host-monitor.yml", "monitor", dict(policy.MONITOR_GROUP, queue="max"), False)):
            with self.subTest(name=name, job=job_id, block=block):
                value = model(name)
                value["jobs"].pop("host")
                value["jobs"].pop("probe")
                # Monitor does not federate; interface still needs a claims probe in later PR6.
                value["jobs"][job_id] = base_job(name)
                value["jobs"][job_id]["concurrency"] = block
                found = self.check(value, name=name)
                self.assertEqual(any("rule c:" in item for item in found), not passes, found)

    def test_rule_n_hook(self):
        variant = FRAGMENT.replace("  - id: self", "  - name: registered\n    id: self")
        run = yaml.safe_load(variant)[0]["run"]
        policy.register_hook("classify", job="host", opening=variant, runs=[run])
        self.assert_rule("n", text=render(model(), openings={"host": variant}))
        gate_job = base_job("sf-merge-gate.yml", identity="plan")
        gate_job.pop("if")
        gate_job["command"] = "print-claims"
        gate = {"name": "gate", "on": {"pull_request": {}}, "permissions": {}, "jobs": {"host": gate_job}}
        text = render(gate, openings={"host": variant})
        # Rule t refuses this one-job gate; the registered opening itself passes.
        found = self.check(text=text, name="sf-merge-gate.yml")
        self.assertTrue(found and all("rule t:" in item for item in found), found)
        policy.unregister_hook("classify", job="host")
        self.assert_rule("n", text=text, name="sf-merge-gate.yml")

    def test_login_jobs_receive_gate_clearance(self):
        for replacement in ("", "${{ vars.OTHER }}", "${{ inputs.clearance }}", "${{ secrets.CLEARANCE }}"):
            with self.subTest(replacement=replacement):
                text = render(model()).replace("    SF_GATE_CLEARANCE: " + policy.GATE_CLEARANCE, "    SF_GATE_CLEARANCE: " + replacement)
                self.assert_rule("r", text=text)

    def test_statuses_write_only_latch_jobs(self):
        value = model("ph-plan.yml")
        latch = base_job("ph-plan.yml")
        latch["permissions"]["statuses"] = "write"
        value["jobs"]["latch"] = latch
        self.assertEqual(self.check(value, name="ph-plan.yml"), [])
        for extra in ({"issues": "write"}, {"actions": "write"}):
            with self.subTest(extra=extra):
                changed = copy.deepcopy(value)
                changed["jobs"]["latch"]["permissions"].update(extra)
                self.assert_rule("r", changed, name="ph-plan.yml")
        changed = copy.deepcopy(value)
        changed["jobs"]["other"] = changed["jobs"].pop("latch")
        self.assert_rule("r", changed, name="ph-plan.yml")
        self.assert_rule("r", value, name="ph-ops.yml")
        writers = []
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            data = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            writers.extend((path.name, job_id) for job_id, job in data["jobs"].items() if job.get("permissions", {}).get("statuses") == "write")
        self.assertIn(("release-notes-gate.yml", "notes"), writers)
        self.assertEqual(policy.check_repository(ROOT, list((ROOT / ".github/workflows").glob("*.yml"))), [])

    def test_no_job_has_id_token_and_statuses_write(self):
        value = model("ph-plan.yml")
        for variant in ("id-token", "login", "secret", "environment"):
            with self.subTest(variant=variant):
                changed = copy.deepcopy(value)
                latch = base_job("ph-plan.yml")
                latch["permissions"]["statuses"] = "write"
                if variant == "id-token":
                    latch["permissions"]["id-token"] = "write"
                elif variant == "login":
                    latch["command"] = "login plan --side target"
                elif variant == "secret":
                    latch["env"]["BAD"] = "${{ secrets.BAD }}"
                else:
                    latch["environment"] = "plan"
                changed["jobs"]["latch"] = latch
                self.assert_rule("r", changed, name="ph-plan.yml")

    def test_callers_c1_to_c6_and_permission_union(self):
        called = self.path.with_name("ph-plan.yml")
        called_model = model("ph-plan.yml")
        called_model["jobs"].pop("host")
        push = base_job("ph-plan.yml")
        push["permissions"] = {"contents": "write"}
        called_model["jobs"]["push"] = push
        called.write_text(render(called_model))
        self.assertEqual(policy.check(called, root=self.root), [])
        value = {"name": "caller", "run-name": "ph-plan all run", "on": "workflow_dispatch", "permissions": {}, "jobs": {"run": {"permissions": {"contents": "write", "id-token": "write", "statuses": "read"}, "uses": SOURCE + "/.github/workflows/ph-plan.yml@" + "a" * 40}}}
        path = self.root / "templates/instance/.github/workflows/caller.yml"
        path.parent.mkdir(parents=True)
        def caller_text(data):
            return yaml.safe_dump(data).replace("a" * 40, "a" * 40 + " # v0.1.0")
        self.assertEqual(policy.check(path, root=self.root, text=caller_text(value)), [])
        changes = {
            "C1": lambda m: m.update(concurrency={"group": "caller"}),
            "C2": lambda m: m.update(permissions={"contents": "read"}),
            "C3": lambda m: m["jobs"]["run"].update(secrets="inherit"),
            "C4": lambda m: m["jobs"]["run"]["permissions"].update({"pull-requests": "write"}),
            "C5": lambda m: m["jobs"]["run"].update(environment="production"),
            "C6": lambda m: m["jobs"]["run"]["permissions"].update(contents="read"),
        }
        for rule, mutate in changes.items():
            with self.subTest(rule=rule):
                changed = copy.deepcopy(value)
                mutate(changed)
                findings = policy.check(path, root=self.root, text=caller_text(changed))
                self.assertTrue(any("rule " + rule + ":" in item for item in findings), findings)
        reusable = model()
        reusable["jobs"]["host"]["permissions"]["contents"] = "write"
        self.assert_rule("i", reusable)

    def test_canonical_caller_headers_pass_c1(self):
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                called = self.path.with_name(caller)
                called_model = model(caller)
                for key, _ in (("target", ""), *callers.WITH[caller]):
                    called_model["on"]["workflow_call"]["inputs"][key] = {"type": "boolean" if key == "delegation_probe" else "string", "required": False}
                called.write_text(render(called_model))
                self.assertEqual(policy.check(called, root=self.root), [])
                path = self.root / "templates/instance/.github/workflows" / caller
                text = callers.header(caller) + stanza(caller)
                self.assertEqual(len(callers.parse(text, caller)), 1)
                self.assertEqual(policy.check(path, root=self.root, text=text), [])
                canonical = text.splitlines()[1]
                bad_names = ("ph-ops all run", caller[:-4] + " ${{ inputs.target }} run",
                             caller[:-4] + " ${{ github.actor }} run", caller[:-4] + " all stop",
                             "ph-other ${{ inputs.target || 'all' }} run",
                             caller[:-4] + " ${{ inputs.target || 'other' }} run",
                             caller[:-4] + " ${{ inputs.target || 'all' }} " + ("run" if caller == "ph-power.yml" else "${{ inputs.action }}"))
                for bad in bad_names:
                    with self.subTest(run_name=bad):
                        changed = text.replace(canonical, "run-name: " + bad, 1)
                        self.assertTrue(any("rule C1:" in item for item in policy.check(path, root=self.root, text=changed)))

    def test_legacy_power_run_name_passes_c1(self):
        # Issue 107: an instance keeps its pre-session ph-power header until bootstrap restages it.
        caller = "ph-power.yml"
        called = self.path.with_name(caller)
        called_model = model(caller)
        for key, _ in (("target", ""), *callers.WITH[caller]):
            called_model["on"]["workflow_call"]["inputs"][key] = {"type": "string", "required": False}
        called.write_text(render(called_model))
        path = self.root / "templates/instance/.github/workflows" / caller
        legacy = callers.header(caller, legacy=True) + stanza(caller)
        self.assertEqual(policy.check(path, root=self.root, text=legacy), [])
        self.assertEqual(policy.check(path, root=self.root, text=callers.header(caller) + stanza(caller)), [])
        changed = legacy.replace("${{ inputs.action }}\n", "${{ inputs.action }} session\n", 1)
        self.assertTrue(any("rule C1:" in item for item in policy.check(path, root=self.root, text=changed)))

    def test_fragment_is_renovate_managed(self):
        data = json.loads((ROOT / "renovate/default.json").read_text())
        self.assertTrue(any(re.search(pattern.strip("/"), "hosting/paperclip-hermes/workflows/self-checkout.yml") for pattern in data["github-actions"]["managerFilePatterns"]))
        # Renovate 45.1.0 github-actions usesLineRegex requires leading space.
        # Check the production fragment, also consumed by the JS stream fixtures.
        lines = [re.fullmatch(r"\s+(?:-\s+)?uses\s*:\s*(.+)", line) for line in FRAGMENT.splitlines()]
        dependencies = [match[1] for match in lines if match]
        self.assertEqual(len(dependencies), 1)
        self.assertRegex(dependencies[0], r"^actions/checkout@[0-9a-f]{40} # v[0-9]+\.[0-9]+\.[0-9]+$")

    def test_runtime_pr_api_call_arguments(self):
        path = self.root / "hosting/paperclip-hermes/tools/sfwf/fixture.py"
        path.parent.mkdir(parents=True)
        for call in ('github("/repos/example-org/example-instance/pulls", "POST")',
                     'github("/repos/example-org/example-instance/pulls", method="POST")',
                     'client.post("/repos/example-org/example-instance/pulls")'):
            with self.subTest(call=call):
                path.write_text(call + "\n")
                self.assertTrue(any("rule h:" in item for item in policy.check_repository(self.root, [path])))
        path.write_text('github("/repos/example-org/example-instance/issues", "GET")\n')
        self.assertEqual(policy.check_repository(self.root, [path]), [])

    def test_execution_wrappers_refused(self):
        for scope, key, value in (("workflow", "env", {"BASH_ENV": "payload"}),
                ("workflow", "defaults", {"run": {"shell": "perl {0}"}}),
                ("job", "env", {"BASH_ENV": "payload"}),
                ("job", "defaults", {"run": {"shell": "perl {0}"}}),
                ("job", "container", {"image": "example/image:latest"}),
                ("job", "services", {"service": {"image": "example/image:latest"}})):
            with self.subTest(scope=scope, key=key):
                value_model = model()
                dest = value_model if scope == "workflow" else value_model["jobs"]["host"]
                if key == "env" and scope == "job":
                    dest[key].update(value)
                else:
                    dest[key] = value
                self.assert_rule("execution", value_model)
        for key, value in (("shell", "perl {0}"), ("working-directory", "/tmp")):
            with self.subTest(step_key=key):
                value_model = model()
                value_model["jobs"]["host"]["extra_steps"] = "      - run: " + policy.CLI + "print-context\n        " + key + ": " + value + "\n"
                self.assert_rule("execution", value_model)

    def test_the_vm_size_input_reaches_only_the_resolve_job_of_ph_deploy(self):
        path = ROOT / ".github/workflows/ph-deploy.yml"
        self.assertIn("SF_VM_SIZE: ${{ inputs.vm_size }}", path.read_text())
        self.assertEqual(policy.check(path), [])
        for job in ("resolve", "host"):
            with self.subTest(job=job):
                value = model()
                value["jobs"][job]["env"]["SF_VM_SIZE"] = "${{ inputs.vm_size }}"
                self.assert_rule("execution", value)

    def test_step_and_job_env_cannot_override_context(self):
        for key in ("SF_JOB_KIND", "SF_TARGET", "SF_IDENTITIES", "SF_GATE_CLEARANCE", "SF_JOB_CONTEXT", "SF_OTHER", "GITHUB_TOKEN", "BASH_ENV"):
            with self.subTest(key=key, scope="step"):
                value = model()
                value["jobs"]["resolve"]["extra_steps"] = "      - run: " + policy.CLI + "print-context\n        env:\n          " + key + ": forged\n"
                self.assert_rule("execution", value)
        for key in ("SF_GATE_CLEARANCE", "SF_JOB_CONTEXT", "SF_OTHER"):
            with self.subTest(key=key, scope="job"):
                value = model()
                value["jobs"]["host"]["env"][key] = "${{ inputs.phase }}"
                self.assert_rule("execution", value)

    def test_extra_actions_refused_and_inputs_scanned(self):
        for action in ("actions/checkout", "actions/github-script", "azure/cli", "azure/login"):
            with self.subTest(action=action):
                value = model()
                value["jobs"]["host"]["extra_steps"] = "      - uses: " + action + "@" + "a" * 40 + " # v1.0.0\n        with:\n          script: tailscale up; allow_disk_destroy=true; sf-approved-sha\n          persist-credentials: false\n"
                self.assert_rule("q", value)
                self.assert_rule("m", value)
                self.assert_rule("l", value)

    def test_probe_exact_steps(self):
        value = model()
        for extra in ("      - uses: azure/login@" + "a" * 40 + " # v1.0.0\n",
                      "      - run: " + policy.CLI + "print-context\n"):
            with self.subTest(extra=extra):
                value["jobs"]["probe"]["extra_steps"] = extra
                self.assert_rule("f", value)
        value["jobs"]["probe"]["extra_steps"] = ""
        self.assert_rule("f", text=render(value, openings={"probe": ""}))

    def test_probe_skip_cannot_be_overridden(self):
        for condition in ("${{ !cancelled() }}", "failure() || !cancelled()", "success() || failure()", "always ()", "inputs.phase != 'other'"):
            with self.subTest(condition=condition):
                value = model()
                value["jobs"]["host"]["if"] = condition
                self.assert_rule("f", value)

    def test_resolve_output_and_steps_are_closed(self):
        for outputs in ({"target": "${{ inputs.phase }}"}, {}, {"target": "${{ steps.other.outputs.target }}"},
                        {"target": "${{ steps.target.outputs.target }}", "other": "forged"}):
            with self.subTest(outputs=outputs):
                value = model()
                value["jobs"]["resolve"]["outputs"] = outputs
                self.assert_rule("c", value)
        value = model()
        value["jobs"]["resolve"]["extra_steps"] = "      - run: " + policy.CLI + "print-context\n"
        self.assert_rule("c", value)

    def test_caller_source_and_run_name(self):
        self.path.write_text(render(model()))
        path = self.root / "templates/instance/.github/workflows/caller.yml"
        value = {"run-name": "ph-ops all run", "permissions": {}, "jobs": {"run": {
            "permissions": {"contents": "read", "id-token": "write", "statuses": "read"},
            "uses": SOURCE + "/.github/workflows/ph-ops.yml@" + "a" * 40}}}
        self.assertEqual(policy.check(path, root=self.root, text=yaml.safe_dump(value)), [])
        for name in (None, "ph-ops anything goes here", "ph-x ${{ github.actor }} y", 3):
            with self.subTest(name=name):
                changed = dict(value, **{"run-name": name})
                self.assertTrue(any("rule C1:" in item for item in policy.check(path, root=self.root, text=yaml.safe_dump(changed))))
        value["jobs"]["run"]["uses"] = "example-org/example-instance/.github/workflows/ph-ops.yml@" + "a" * 40
        self.assertTrue(any("rule C6:" in item for item in policy.check(path, root=self.root, text=yaml.safe_dump(value))))

    def test_runtime_pr_api_split_constants(self):
        for source in ('P = "/pulls"\nM = "POST"\ngithub(base + P, M, {})',
                       'QUERY = "mutation { create" "PullRequest(x)"',
                       'PATH = "/pu" + "lls"\ngithub(base + PATH, "POST", {})'):
            with self.subTest(source=source):
                self.assertTrue(policy._opens_pr(source))

    def test_runtime_pr_api_bindings_are_local_to_functions(self):
        post = 'def create():\n    method = "POST"\n    github("/pulls", method=method)\n'
        get = 'def read():\n    method = "GET"\n    github("/pulls/1", method=method)\n'
        for source, forbidden in ((post + get, True), (get, False), (get + post, True),
                                  ('method = "POST"\nclass Client:\n    method = "GET"\n    def create(self):\n        github("/pulls", method=method)\n', True),
                                  ('method = "POST"\ndef create(value=github("/pulls", method=method)):\n    method = "GET"\n', True),
                                  ('def create():\n    method = "POST"\n    github("/pulls", method=method)\n    method = "GET"\n', True),
                                  # global and nonlocal assign the declared owner's binding.
                                  ('method = "GET"\ndef configure():\n    global method\n    method = "POST"\nconfigure()\ngithub("/pulls", method=method)\n', True),
                                  ('def outer():\n    method = "GET"\n    def configure():\n        nonlocal method\n        method = "POST"\n    configure()\n    github("/pulls", method=method)\n', True),
                                  ('def outer():\n    method = "GET"\n    def inner():\n        def configure():\n            nonlocal method\n            method = "POST"\n        configure()\n    github("/pulls", method=method)\n', True),
                                  ('method = "POST"\ndef outer():\n    method = "GET"\n    def create():\n        global method\n        github("/pulls", method=method)\n', True),
                                  ('method = "GET"\ndef configure():\n    global method\n    method = "HEAD"\ngithub("/pulls", method=method)\n', False),
                                  ('def outer():\n    method = "GET"\n    def configure():\n        nonlocal method\n        method = "GET"\n    github("/pulls", method=method)\n', False),
                                  # A closure inside the declaring function also follows its global.
                                  ('def outer():\n    method = "GET"\n    def inner():\n        global method\n        method = "POST"\n        def deeper():\n            github("/pulls", method=method)\n', True),
                                  ('def outer():\n    method = "GET"\n    def inner():\n        global method\n        method = "POST"\n        send = lambda: github("/pulls", method=method)\n', True),
                                  # nonlocal binds the nearest function that binds the name in any form.
                                  ('def outer():\n    method, count = "GET", 1\n    def configure():\n        nonlocal method\n        method = "POST"\n    github("/pulls", method=method)\n', True),
                                  # A comprehension target does not capture an inner nonlocal.
                                  *((f'def a():\n    method = "GET"\n    def b():\n        {comprehension}\n        def c():\n            nonlocal method\n            method = "PUT"\n        c()\n    b()\n    github("/pulls", method=method)\n', True)
                                    for comprehension in ('list(0 for method in ("GET",))', '[0 for method in ("GET",)]')),
                                  *((f'def a():\n    method = "POST"\n    def b():\n        {binding}\n        def c():\n            nonlocal method\n            method = "GET"\n            github("/pulls", method=method)\n', False)
                                    for binding in ('for method in ("GET",): pass', 'method, count = "GET", 1', '(method := "GET")',
                                                    'method += ""', 'from fixture import method', 'import method'))):
            with self.subTest(source=source):
                path = self.root / "hosting/paperclip-hermes/tools/sfwf/fixture.py"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source)
                findings = policy.check_repository(self.root, [path])
                self.assertEqual(any("rule h:" in item for item in findings), forbidden, findings)

    def test_expected_host_jobs_table(self):
        readme = (TOOLS / "README.md").read_text()
        self.assert_host_jobs_table(readme, ROOT)
        # Exercise the README mapping even before any ph-* workflow is committed.
        for name, ids in (("ph-restore", {"rebuild", "restore"}), ("ph-plan", set()), ("ph-ops", {"host"})):
            path = self.path.with_name(name + ".yml")
            path.write_text(yaml.safe_dump({"jobs": {key: {"env": {"SF_JOB_KIND": "host"}} for key in ids}}))
        self.assert_host_jobs_table(readme, self.root)
        with self.assertRaises(AssertionError):
            self.assert_host_jobs_table(readme.replace("`rebuild`, `restore`", "`rebuild`"), self.root)

    def assert_host_jobs_table(self, readme, root):
        section = readme.split("### Expected host jobs\n", 1)[1].split("\n## ", 1)[0]
        expected = {}
        default = None
        for line in section.splitlines():
            if not line.startswith("| ph-"):
                continue
            files, jobs = line.split("|")[1:3]
            ids = set(re.findall(r"`([a-z-]+)`", jobs))
            for name in re.findall(r"ph-[a-z-]+", files):
                expected[name] = ids
            if "every other single-host-job file" in files:
                default = ids
        self.assertTrue(expected)
        self.assertIsNotNone(default)
        for path in (root / ".github/workflows").glob("ph-*.yml"):
            data = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            actual = {key for key, job in data["jobs"].items() if job.get("env", {}).get("SF_JOB_KIND") == "host"}
            self.assertEqual(actual, expected.get(path.stem, default), path.name)
