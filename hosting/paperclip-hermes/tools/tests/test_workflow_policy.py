"""Exercise every reusable and template policy rule in temporary repositories."""

import copy
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml

from test_sfwf_stdlib import ROOT, TOOLS
import workflow_policy as policy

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


def render(value, *, fragment=FRAGMENT, openings=None):
    value = copy.deepcopy(value)
    jobs = value.pop("jobs")
    text = yaml.safe_dump(value, sort_keys=False, width=1000) + "jobs:\n"
    for job_id, job in jobs.items():
        command = job.pop("command", None)
        extra = job.pop("extra_steps", "")
        opening = fragment if job.get("permissions", {}).get("id-token") == "write" else fragment[:fragment.rfind("- run:")]
        if openings and job_id in openings:
            opening = openings[job_id]
        if job.get("concurrency", {}).get("cancel-in-progress") == "false":
            job["concurrency"]["cancel-in-progress"] = False
        job_text = yaml.safe_dump({job_id: job}, sort_keys=False, width=1000)
        text += "".join("  " + line + "\n" for line in job_text.splitlines())
        text += "    steps:\n" + "".join("      " + line if line.strip("\n") else line for line in opening.splitlines(keepends=True))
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
        variant = FRAGMENT.replace("- id: self", "- name: registered\n  id: self")
        run = yaml.safe_load(variant)[0]["run"]
        policy.register_hook("classify", job="host", opening=variant, runs=[run])
        self.assert_rule("n", text=render(model(), openings={"host": variant}))
        gate_job = base_job("sf-merge-gate.yml", identity="plan")
        gate_job.pop("if")
        gate_job["command"] = "print-claims"
        gate = {"name": "gate", "on": {"pull_request": {}}, "permissions": {}, "jobs": {"host": gate_job}}
        text = render(gate, openings={"host": variant})
        self.assertEqual(self.check(text=text, name="sf-merge-gate.yml"), [])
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
        self.assertEqual(writers, [("release-notes-gate.yml", "notes")])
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
        value = {"name": "caller", "run-name": "ph-plan all run", "on": "workflow_dispatch", "permissions": {}, "jobs": {"run": {"permissions": {"contents": "write", "id-token": "write", "statuses": "read"}, "uses": "example-org/example-instance/.github/workflows/ph-plan.yml@" + "a" * 40}}}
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

    def test_fragment_is_renovate_managed(self):
        data = json.loads((ROOT / "renovate/default.json").read_text())
        self.assertTrue(any(re.search(pattern.strip("/"), "hosting/paperclip-hermes/workflows/self-checkout.yml") for pattern in data["github-actions"]["managerFilePatterns"]))

    def test_runtime_pr_api_call_arguments(self):
        path = self.root / "hosting/paperclip-hermes/tools/sfwf/fixture.py"
        path.parent.mkdir(parents=True)
        for call in ('github("/repos/example-org/example-instance/pulls", "POST")',
                     'github("/repos/example-org/example-instance/pulls", method="POST")',
                     'client.post("/repos/example-org/example-instance/pulls")'):
            with self.subTest(call=call):
                path.write_text(call + "\n")
                self.assertTrue(any("rule h:" in item for item in policy.check_repository(self.root, [path])))
        path.write_text('github("/repos/example-org/example-instance/pulls", "GET")\n')
        self.assertEqual(policy.check_repository(self.root, [path]), [])

    def test_expected_host_jobs_table(self):
        readme = (TOOLS / "README.md").read_text()
        expected = {"ph-restore": {"rebuild", "restore"}, "ph-vault-move": {"fence", "verify"}, "ph-move": {"prepare", "fence", "restore", "authorize", "release-source", "cutover", "decommission"}}
        hostless = {"ph-backup-verify", "ph-plan", "ph-tailnet-import", "ph-host-monitor"}
        self.assertIn("Expected host jobs", readme)
        for path in (ROOT / ".github/workflows").glob("ph-*.yml"):
            with self.subTest(file=path.name):
                data = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
                actual = {key for key, job in data["jobs"].items() if job.get("env", {}).get("SF_JOB_KIND") == "host"}
                self.assertEqual(actual, set() if path.stem in hostless else expected.get(path.stem, {"host"}))
