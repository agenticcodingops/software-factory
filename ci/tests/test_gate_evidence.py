"""Check the handoff from the repository's test guard to the aggregate job."""
from contextlib import chdir
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

try:
    from ci import gate_evidence
except ImportError:  # Code before this tool: each test then fails in its own body.
    gate_evidence = None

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
                                   env=dict(os.environ, SF_COUNT_DIR=str(owner), GITHUB_RUN_ATTEMPT="1"), capture_output=True, text=True)
            self.assertEqual(guard.returncode, 0, guard.stderr)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
            env = dict(os.environ, RUNNER_TEMP=tmp, GITHUB_EVENT_NAME="workflow_dispatch", GATE_HEAD=sha,
                       REPOSITORY_ATTEMPT="1", GATE_BASE="", GITHUB_SHA=sha, CHECKS_OUTCOME="failure", GITHUB_REPOSITORY="example/project",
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

    def test_expired_base_waiver_defaults_to_t3_but_bad_git_ref_fails(self):
        with TemporaryDirectory() as tmp, chdir(tmp):
            def git(*args):
                return subprocess.check_output(["git", *args], stderr=subprocess.PIPE)

            git("init", "-q")
            # The production classifier reads the map at the base revision.
            original = json.loads((ROOT / "risk-map.json").read_bytes())
            expired = dict(original, waivers=[dict(paths=["ci/**"], evidence=["red-green"],
                           reason="The old runner is being replaced.", expires="2000-01-01")])
            file = Path("risk-map.json")
            for mapping in (expired, original):
                file.write_text(json.dumps(mapping))
                git("add", "risk-map.json")
                git("-c", "user.name=Fixture", "-c", "user.email=fixture", "commit", "-qm", "map")
            digest = sha256(git("show", "HEAD^:risk-map.json")).hexdigest()
            self.assertEqual(gate_evidence.risk("HEAD^", "HEAD"), ("T3", {"sha256": digest, "rules": []}))
            with self.assertRaises(subprocess.CalledProcessError):
                gate_evidence.risk("invalid-ref", "HEAD")

    def test_checkout_mismatch(self):
        with patch.dict(os.environ, RUNNER_TEMP=".", GITHUB_SHA="b"*40), patch.object(gate_evidence, "git",
                                                                                     return_value=b"a"*40):
            with self.assertRaisesRegex(ValueError, "checkout differs"):
                gate_evidence.collect()

    def test_pr_uses_both_merge_parents(self):
        tested, base, head = ("a"*40, "b"*40, "c"*40)
        refs = {"HEAD": tested, "HEAD^1": base, "HEAD^2": head}
        with TemporaryDirectory() as tmp:
            env = self.environment(tmp)
            env.update(GITHUB_EVENT_NAME="pull_request", GATE_HEAD=head, GATE_BASE="outdated", GITHUB_SHA=tested)
            with patch.dict(os.environ, env), patch.object(gate_evidence, "git",
                    side_effect=lambda cmd, ref: refs[ref].encode()), patch.object(gate_evidence, "risk",
                    return_value=("T3", {})) as risk:
                result = gate_evidence.collect()
                self.assertEqual(result["base_sha"], base)
                risk.assert_called_once_with(base, tested)

    @staticmethod
    def environment(tmp):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        return dict(RUNNER_TEMP=tmp, GITHUB_SHA=head, GATE_HEAD=head, GATE_BASE="", GITHUB_EVENT_NAME="push",
                    CHECKS_OUTCOME="success", GITHUB_REPOSITORY="example/project", GITHUB_RUN_ID="1",
                    GITHUB_RUN_ATTEMPT="2", REPOSITORY_ATTEMPT="2", BOOTSTRAP_ATTEMPT="1", JOURNAL_ATTEMPT="1",
                    GITHUB_WORKFLOW_REF="example/project/ci@ref", GITHUB_STEP_SUMMARY=tmp+"/summary",
                    COVERAGE_DIGEST="")

    def test_missing_and_stale_records_in_successful_aggregate(self):
        with TemporaryDirectory() as tmp:
            env = dict(os.environ, **self.environment(tmp))

            def write():
                proc = subprocess.run(["bash", "ci/check.sh", "--gate-result"], env=env, cwd=ROOT,
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                return json.loads((Path(tmp) / "gate-result.json").read_text())

            for name in json.loads((ROOT / "ci/test-counts.json").read_text()):
                owner = {"bats-bootstrap": "bootstrap-tests", "journal-compat": "journal-compat"}.get(name, "repository")
                path = Path(tmp) / "gate-counts" / ("gate-counts-" + owner) / (name + ".json")
                path.parent.mkdir(parents=True, exist_ok=True)
                if name != "journal-compat":
                    path.write_text(json.dumps(dict(name=name, run_attempt=2 if owner == "repository" else 1,
                                                    passed=1, total=1, failed=0, skipped=0, verdict="pass")))
            missing = write()
            self.assertEqual(missing["verdict"], "fail")
            self.assertEqual(missing["reasons"], ["journal-compat: unproven"])
            suites = {row["id"]: row for row in missing["suites"]}
            self.assertEqual(suites["journal-compat"]["outcome"], "unproven")
            self.assertEqual(suites["bats-bootstrap"]["outcome"], "pass")
            # On a full rerun the bootstrap job also ran in attempt 2. Its old record cannot fill the gap.
            env["BOOTSTRAP_ATTEMPT"] = "2"
            self.assertIn("bats-bootstrap: unproven", write()["reasons"])
            path = Path(tmp) / "gate-counts/gate-counts-repository/ci-tests.json"
            record = json.loads(path.read_text())
            path.write_text(json.dumps(dict(record, name="wrong-suite")))
            with patch.dict(os.environ, env), self.assertRaisesRegex(ValueError, "wrong count record"):
                gate_evidence.collect()

    def test_failed_guard_writes_failed_record(self):
        with TemporaryDirectory() as tmp:
            report = Path(tmp) / "suite.tap"
            report.write_text("1..28\n" + "".join(f"ok {i} case {i}\n" for i in range(1, 28))
                              + "not ok 28 planted\n")
            proc = subprocess.run([sys.executable, "-m", "ci.count_tests", "risk-map", report],
                                  env=dict(os.environ, SF_COUNT_DIR=tmp, GITHUB_RUN_ATTEMPT="2"),
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 1)
            record = json.loads((Path(tmp) / "risk-map.json").read_text())
            self.assertEqual((record["verdict"], record["run_attempt"]), ("fail", 2))
