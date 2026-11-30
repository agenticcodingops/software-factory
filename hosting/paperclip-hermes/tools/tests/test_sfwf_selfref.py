"""Execute the canonical pre-checkout step and verify the OIDC cross-check."""

import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from test_sfwf_stdlib import TOOLS
from sfwf import selfref


def job_context():
    repo = "example-org/example-instance"
    sha = "a" * 40
    path = ".github/workflows/ph-plan.yml"
    return dict(workflow_repository=repo, workflow_sha=sha, workflow_file_path=path, workflow_ref=repo + "/" + path + "@" + sha)


class SelfrefTests(unittest.TestCase):
    def test_self_step(self):
        valid = job_context()
        variants = [valid]
        variants += [{k: v for k, v in valid.items() if k != key} for key in valid]
        variants += [dict(valid, workflow_sha="abc"), dict(valid, workflow_sha="A" * 40), dict(valid, workflow_file_path=".github/workflows/ph-ops.yml"), dict(valid, workflow_ref=valid["workflow_ref"][:-1] + "b")]
        with tempfile.TemporaryDirectory() as directory:
            for i, value in enumerate(variants):
                with self.subTest(value=value):
                    output = directory + "/output"
                    env = dict(os.environ, SF_WORKFLOW="ph-plan.yml", SF_JOB_CONTEXT=json.dumps(value), GITHUB_OUTPUT=output)
                    result = subprocess.run(["bash", "-c", selfref.CHECK], env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, i == 0, result.stderr)

    def test_claim_mismatch(self):
        value = job_context()
        claims = dict(job_workflow_ref=value["workflow_ref"], job_workflow_sha=value["workflow_sha"])
        with mock.patch.dict(os.environ, SF_JOB_CONTEXT=json.dumps(value), SF_WORKFLOW="ph-plan.yml"):
            self.assertEqual(selfref.verify(claims)["workflow"], "ph-plan.yml")
            for key in ("job_workflow_ref", "job_workflow_sha"):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    selfref.verify(dict(claims, **{key: "wrong"}))

    def test_fragment_run_equals_check(self):
        import yaml
        fragment = yaml.safe_load((TOOLS.parent / "workflows/self-checkout.yml").read_text())
        self.assertEqual(fragment[0]["run"], selfref.CHECK)
        self.assertEqual(list(fragment[0]["env"]), ["SF_JOB_CONTEXT", "SF_GATE_CLEARANCE"])
