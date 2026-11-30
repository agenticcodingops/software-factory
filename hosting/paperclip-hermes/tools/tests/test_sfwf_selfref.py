"""Execute the canonical pre-checkout step and verify the OIDC cross-check."""

import base64
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from pathlib import Path

from test_sfwf_stdlib import TOOLS, ROOT
from test_sfwf_config import FakeAPITestCase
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
                    env = dict(os.environ, SF_WORKFLOW="ph-plan.yml", SF_JOB_CONTEXT=json.dumps(value), GITHUB_OUTPUT=output, GITHUB_ENV=directory + "/env", SF_GATE_CLEARANCE="clearance")
                    result = subprocess.run(["bash", "-c", selfref.CHECK], env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, i == 0, result.stderr)

    def test_self_step_rejects_dot_only_repository_components(self):
        with tempfile.TemporaryDirectory() as directory:
            for repo in ("./example-instance", "../example-instance", ".../example-instance",
                         "example-org/.", "example-org/..", "example-org/..."):
                with self.subTest(repo=repo):
                    value = job_context()
                    value["workflow_repository"] = repo
                    value["workflow_ref"] = repo + "/" + value["workflow_file_path"] + "@" + value["workflow_sha"]
                    result = subprocess.run(["bash", "-c", selfref.CHECK], capture_output=True, text=True,
                        env=dict(os.environ, SF_WORKFLOW="ph-plan.yml", SF_JOB_CONTEXT=json.dumps(value),
                                 GITHUB_OUTPUT=directory + "/output", GITHUB_ENV=directory + "/env", SF_GATE_CLEARANCE=""))
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("unverified job workflow context", result.stderr)
                    self.assertFalse((Path(directory) / "output").exists())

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


class StepIntegrationTests(FakeAPITestCase):
    def test_self_verify_with_runner_environment_handoff(self):
        import yaml
        value = job_context()
        public = dict(job_workflow_ref=value["workflow_ref"], job_workflow_sha=value["workflow_sha"], aud="api://AzureADTokenExchange")
        token = "header." + base64.urlsafe_b64encode(json.dumps(public).encode()).decode().rstrip("=") + ".signature"
        self.respond = lambda *args: (200, {"value": token})
        fragment = yaml.safe_load((TOOLS.parent / "workflows/self-checkout.yml").read_text())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sf").symlink_to(ROOT, target_is_directory=True)
            job_env = {key: val for key, val in os.environ.items() if key not in ("SF_JOB_CONTEXT", "SF_GATE_CLEARANCE")}
            job_env.update(SF_WORKFLOW="ph-plan.yml", GITHUB_OUTPUT=str(root / "outputs"), GITHUB_ENV=str(root / "env"),
                           ACTIONS_ID_TOKEN_REQUEST_URL=self.base + "/token", ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture")
            clearance = "first line\nsecond line"
            step_a_env = dict(job_env, SF_JOB_CONTEXT=json.dumps(dict(value, ignored="not persisted")), SF_GATE_CLEARANCE=clearance)
            first = subprocess.run(["bash", "-c", fragment[0]["run"]], env=step_a_env, cwd=root, capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            # Emulate the runner's GITHUB_ENV command file, not step-env inheritance.
            lines = iter((root / "env").read_text().splitlines())
            for line in lines:
                if "<<" in line:
                    key, delimiter = line.split("<<", 1)
                    values = []
                    for content in lines:
                        if content == delimiter:
                            break
                        values.append(content)
                    job_env[key] = "\n".join(values)
                else:
                    key, content = line.split("=", 1)
                    job_env[key] = content
            self.assertEqual(json.loads(job_env["SF_JOB_CONTEXT"]), value)
            self.assertEqual(job_env["SF_GATE_CLEARANCE"], clearance)
            third = subprocess.run(["bash", "-c", fragment[2]["run"]], env=job_env, cwd=root, capture_output=True, text=True)
            self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
            self.assertTrue(self.calls)
