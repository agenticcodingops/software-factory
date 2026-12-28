"""Exercise the public gate-result commands with one fixture per invariant."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
FIX = TOOLS / "tests/fixtures/gate-result"
TOOL = TOOLS / "gate-result.py"


def run(*args):
    return subprocess.run([sys.executable, str(TOOL), *args], text=True, capture_output=True)


def check(path):
    return run("check", "--expect-sha", "a" * 40, "--expect-repo", "example/project", path)


class ContractTests(unittest.TestCase):
    def test_round_trip(self):
        data = json.loads((FIX / "pass.json").read_text())
        del data["verdict"], data["reasons"]
        with TemporaryDirectory() as tmp:
            source, target = Path(tmp) / "input", Path(tmp) / "output"
            source.write_text(json.dumps(data))
            written = run("write", "--input", source, target)
            self.assertEqual(written.returncode, 0, written.stderr)
            self.assertEqual(check(target).returncode, 0)
            data["checks_outcome"] = "failure"
            source.write_text(json.dumps(data))
            self.assertEqual(run("write", "--input", source, target).returncode, 1)
            self.assertIn("required checks: failure", check(target).stderr)

    def test_tamper(self):
        result = check(FIX / "tamper.json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("computed verdict", result.stderr)

    def test_repo_and_tier_limits(self):
        for repo, ceiling, message in (("other/project", "T3", "repository mismatch"),
                                       ("example/project", "T0", "tier above ceiling")):
            result = run("check", "--expect-sha", "a"*40, "--expect-repo", repo,
                         "--require-tier-at-most", ceiling, FIX / "pass.json")
            self.assertEqual(result.returncode, 1)
            self.assertIn(message, result.stderr)

    def test_duplicate_json_key(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "duplicate"
            path.write_text((FIX / "pass.json").read_text().replace("{", '{"schema_version": 1,', 1))
            self.assertIn("duplicate key", check(path).stderr)

    def test_sections_that_claim_a_pass(self):
        mutation = dict(status="not_required", outcome="pass", killed=1, survived=1, timeout=1,
                        total=3, score=66.66, floor=60, seed=None, allowlist_digest=None)
        red = dict(status="not_required", outcome="pass", tests=["case"], base_sha="b"*40,
                   job_url="https://example.invalid/job")
        data = json.loads((FIX / "pass.json").read_text())
        data.update(red_green=red, mutation=mutation)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result"
            path.write_text(json.dumps(data))
            self.assertEqual(check(path).returncode, 0)
            for section, patch in ([("mutation", {key: None}) for key in ("killed", "survived", "timeout",
                                      "total", "score", "floor")] + [("mutation", {"total": 4}),
                                      ("mutation", {"score": 66.67}), ("mutation", {"floor": 70}),
                                      ("red_green", {"tests": []}), ("red_green", {"base_sha": None}),
                                      ("red_green", {"job_url": None})]):
                with self.subTest(section=section, patch=patch):
                    path.write_text(json.dumps(dict(data, **{section: dict(data[section], **patch)})))
                    self.assertEqual(check(path).returncode, 1)

    def test_workflow(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
        steps = jobs["checks"]["steps"]
        downloads = [step for step in steps if step.get("uses", "").startswith("actions/download-artifact@")]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["with"]["pattern"], "gate-counts-*")
        self.assertIs(downloads[0]["with"]["merge-multiple"], True)
        writer, upload = steps[-2:]
        for job, variable in (("repository", "REPOSITORY_ATTEMPT"), ("bootstrap-tests", "BOOTSTRAP_ATTEMPT"),
                              ("journal-compat", "JOURNAL_ATTEMPT")):
            self.assertEqual(jobs[job]["outputs"]["count-attempt"], "${{ github.run_attempt }}")
            self.assertEqual(writer["env"][variable], "${{ needs." + job + ".outputs.count-attempt }}")
        self.assertEqual(writer["run"], "bash ci/check.sh --gate-result")
        head = "${{ github.event.pull_request.head.sha || github.sha }}"
        self.assertEqual(writer["env"]["GATE_HEAD"], head)
        self.assertEqual(upload["with"]["name"], "gate-result-" + head)
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[a-f0-9]{40}$")
        for step in (writer, upload):
            self.assertEqual(step["if"], "${{ always() }}")
            self.assertNotIn("continue-on-error", step)
        self.assertEqual(upload["with"]["if-no-files-found"], "error")


def negative(case):
    def test(self):
        data = json.loads((FIX / "pass.json").read_text())
        for key, value in case["changes"].items():
            if key == "suite":
                data["suites"][0].update(value)
            else:
                data[key] = value
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result"
            path.write_text(json.dumps(data))
            result = check(path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(case["message"], result.stderr)
    return test


for name, case in json.loads((FIX / "cases.json").read_text()).items():
    setattr(ContractTests, "test_reject_" + name, negative(case))
