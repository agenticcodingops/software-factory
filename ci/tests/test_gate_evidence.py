"""Check the handoff from the repository's test guard to the aggregate job."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ci import gate_evidence


ROOT = Path(__file__).resolve().parents[2]


class GateEvidenceTests(unittest.TestCase):
    def test_wrong_merge_parent_is_refused_before_collecting(self):
        env = dict(RUNNER_TEMP=".", GITHUB_SHA="b" * 40, GATE_HEAD="c" * 40, GITHUB_EVENT_NAME="pull_request")
        with patch.dict(os.environ, env), patch.object(gate_evidence, "git", side_effect=[b"b" * 40, b"d" * 40]):
            with self.assertRaisesRegex(ValueError, "expected PR head"):
                gate_evidence.collect()

    def test_missing_suites_and_failed_checks_stay_red(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            owner = path / "gate-counts/gate-counts-repository"
            owner.mkdir(parents=True)
            # Use the repository guard's real TAP reader and risk-map floor.
            tap = path / "suite.tap"
            tap.write_text("1..28\n" + "".join(f"ok {i} case {i}\n" for i in range(1, 28))
                           + "ok 28 last # skip\n")
            guard = subprocess.run([sys.executable, "-m", "ci.count_tests", "risk-map", tap], cwd=ROOT,
                                   env=dict(os.environ, SF_COUNT_DIR=str(owner)), capture_output=True, text=True)
            self.assertEqual(guard.returncode, 0, guard.stderr)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
            env = dict(os.environ, RUNNER_TEMP=tmp, GITHUB_EVENT_NAME="workflow_dispatch", GATE_HEAD=sha,
                       GATE_BASE="", GITHUB_SHA=sha, CHECKS_OUTCOME="failure", GITHUB_REPOSITORY="example/project",
                       GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1", GITHUB_WORKFLOW_REF="example/project/ci@ref",
                       GITHUB_STEP_SUMMARY=str(path / "summary"), COVERAGE_DIGEST="")
            result = subprocess.run(["bash", "ci/check.sh", "--gate-result"], cwd=ROOT, env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            data = json.loads((path / "gate-result.json").read_text())
            self.assertEqual(data["verdict"], "fail")
            self.assertIn("required checks: failure", data["reasons"])
            by_id = {s["id"]: s for s in data["suites"]}
            self.assertEqual(by_id["risk-map"]["outcome"], "pass")
            self.assertEqual(by_id["journal-compat"]["outcome"], "unproven")
            self.assertIsNone(by_id["journal-compat"]["tests_passed"])
            self.assertIn("| risk-map | 27 | 28 | 1 |", (path / "summary").read_text())
            self.assertEqual(data["tier"], "T3")
