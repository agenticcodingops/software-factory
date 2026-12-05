"""The real required workflow uses trusted rules readback and isolated entrypoints."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from test_sfwf_stdlib import TOOLS, ROOT
from test_ref_bump_check import BumpFixture
from sfwf import gate, selfref
import workflow_policy as policy

WORKFLOW = ROOT / gate.GATE_PATH
FRAGMENT = TOOLS.parent / "workflows/self-checkout.yml"


class MergeGateWorkflowTests(BumpFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.text = WORKFLOW.read_text()
        self.data = yaml.load(self.text, Loader=yaml.BaseLoader)
        self.classify, self.gate_job = (self.data["jobs"][job] for job in ("classify", "gate"))

    def test_trigger_and_permissions(self):
        self.assertEqual(self.data["on"], "pull_request")
        self.assertEqual(self.data["permissions"], {})
        self.assertEqual(self.classify["permissions"], {"contents": "read"})
        self.assertNotIn("environment", self.classify)
        self.assertEqual(self.gate_job["permissions"], {"actions": "read", "contents": "read", "id-token": "write", "pull-requests": "read", "statuses": "read"})
        self.assertEqual(self.gate_job["environment"], "plan")
        for job in (self.classify, self.gate_job):
            self.assertEqual(job["runs-on"], "ubuntu-24.04")
            self.assertTrue(int(job["timeout-minutes"]) > 0)
            for step in job["steps"]:
                if "run" in step: self.assertTrue(step["run"].endswith("\n"))

    def test_gate_condition_and_classify_output(self):
        self.assertEqual(self.gate_job["if"], "needs.classify.outputs.kind == 'instance'")
        self.assertEqual(self.gate_job["needs"], "classify")
        self.assertEqual(self.classify["outputs"], {"kind": "${{ steps.classify.outputs.kind }}"})
        self.assertEqual(len(self.classify["steps"]), 1)
        self.assertEqual(self.classify["steps"][0]["run"], gate.CLASSIFY_RUN)
        self.assertEqual(self.classify["steps"][0]["env"], {"SF_JOB_CONTEXT": "${{ toJSON(job) }}"})

    def test_head_never_checked_out(self):
        steps = [step for job in self.data["jobs"].values() for step in job["steps"]]
        actions = [step for step in steps if "uses" in step]
        fragment = yaml.load(FRAGMENT.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(actions, [fragment[1]])
        self.assertEqual(actions[0]["with"]["repository"], "${{ steps.self.outputs.repo }}")
        self.assertEqual(actions[0]["with"]["ref"], "${{ steps.self.outputs.sha }}")
        for token in ("github.head_ref", "github.event.pull_request.head", "github.sha"):
            self.assertNotIn(token, str(steps))

    def test_no_strict_check_text(self):
        for job in (self.classify, self.gate_job):
            for step in job["steps"]:
                self.assertNotIn(selfref.CHECK, step.get("run", ""))
        self.assertNotEqual(gate.CLASSIFY_RUN, selfref.CHECK)
        self.assertNotEqual(gate.GATE_SELF_RUN, selfref.CHECK)

    def test_policy_clean_and_hooks_required(self):
        self.assertEqual(policy.check(WORKFLOW), [])
        policy.HOOKS.clear()
        self.assertEqual(policy.check(WORKFLOW), [])
        hooks = policy._gate_hooks
        for missing in ("classify", "gate"):
            with self.subTest(missing=missing), mock.patch.object(policy, "_gate_hooks", side_effect=lambda root, job: [] if job == missing else hooks(root, job)):
                self.assertTrue(any("rule n:" in f or "rule q:" in f for f in policy.check(WORKFLOW)))
        text = self.text.replace('kind = "instance"', 'kind = "source"', 1)
        self.assertTrue(any("rule n:" in f or "rule q:" in f for f in policy.check(WORKFLOW, text=text)))
        text = self.text.replace("  gate:\n", "\n  gate:\n", 1)
        self.assertTrue(any("rule n:" in f for f in policy.check(WORKFLOW, text=text)))

    def test_checkout_bump_keeps_policy_green(self):
        fragment = yaml.load(FRAGMENT.read_text(), Loader=yaml.BaseLoader)
        old = fragment[1]["uses"].split("@", 1)[1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative, original in ((gate.GATE_PATH, self.text), ("hosting/paperclip-hermes/workflows/self-checkout.yml", FRAGMENT.read_text())):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(original.replace(old, "e" * 40).replace("# v7.0.1", "# v7.0.2"))
            self.assertEqual(policy.check(root / gate.GATE_PATH, root=root), [])

    def test_ref_bump_check_isolated_from_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-I", str(TOOLS / "ref-bump-check.py")], cwd=directory,
                env=dict(os.environ, GITHUB_STEP_SUMMARY=directory + "/summary"), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        line, = result.stdout.splitlines()
        self.assertTrue(line.startswith("SF_GATE_VERDICT="))
        self.assertEqual(json.loads(line.split("=", 1)[1])["verdict"], "bump-verified")

    def test_gate_prints_claims_and_context(self):
        runs = [step.get("run", "") for step in self.gate_job["steps"]]
        self.assertEqual(runs[2:], [policy.CLI + "print-context\n", policy.CLI + "print-claims\n", gate.REF_BUMP_RUN])

    def test_pre_latch_green_requires_fresh_approval_check(self):
        instructions = (TOOLS.parent / "rulesets/README.md").read_text()
        self.assertIn("A green gate from before a latch must not be relied on", instructions)
        self.assertIn("PR5's sf-approve must re-evaluate refuses_login immediately before approving", instructions)
        self.assertEqual(self.verdict().kind, "bump-verified")
        from test_sfwf_gate import ANCHOR
        self.statuses[ANCHOR] = [dict(context=gate.LATCH_CONTEXT, state="failure")]
        self.assertEqual(self.verdict().kind, "blocked")
        self.approve()
        self.assertEqual(self.verdict().kind, "codeowner-approved")
