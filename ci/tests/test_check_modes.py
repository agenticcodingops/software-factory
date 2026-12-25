"""The CI split (#101): check.sh modes and the two parallel jobs that use them."""

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "ci" / "check.sh"
BOOTSTRAP_SUITE = "bats_suite bats-bootstrap hosting/paperclip-hermes/bootstrap/tests"


def ci_jobs():
    jobs, current = {}, None
    for line in (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8").split("\n"):
        match = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line)
        if match:
            current = match[1]
            jobs[current] = []
        elif current and (line.startswith("   ") or not line.strip()):
            jobs[current].append(line)
        elif line and not line.startswith(" "):
            current = None
    return {name: "\n".join(lines) for name, lines in jobs.items()}


class CheckModeTests(unittest.TestCase):
    def run_check(self, *args, status=7, jobs="3", path=os.environ["PATH"]):
        with TemporaryDirectory() as tmp:
            record = Path(tmp) / "bats-args"
            stub = Path(tmp) / "bats"
            stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}"\necho 1..0\nexit {status}\n', encoding="utf-8")
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
            env = dict(os.environ, PATH=f"{tmp}{os.pathsep}{path}", SF_CHECK_JOBS=jobs)
            result = subprocess.run(["bash", str(CHECK), *args], cwd=ROOT, env=env,
                                    capture_output=True, text=True, check=False)
            return result, record.read_text(encoding="utf-8") if record.exists() else None

    def test_bootstrap_mode_runs_only_the_bootstrap_suite_and_keeps_its_status(self):
        result, recorded = self.run_check("--bootstrap-tests")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(recorded, "--tap\n--jobs\n3\n--no-parallelize-across-files\n"
                                   "hosting/paperclip-hermes/bootstrap/tests\n")

    def test_one_job_or_no_flock_runs_one_bats_test_after_another(self):
        serial = "--tap\nhosting/paperclip-hermes/bootstrap/tests\n"
        result, recorded = self.run_check("--bootstrap-tests", jobs="1")
        self.assertEqual((result.returncode, recorded), (7, serial), result.stderr)
        self.assertNotIn("flock", result.stderr)
        with TemporaryDirectory() as tools:
            for tool in ("bash", "git", "mktemp", "python3", "rm", "tee"):
                os.symlink(shutil.which(tool), Path(tools) / tool)
            result, recorded = self.run_check("--bootstrap-tests", path=tools)
        self.assertEqual((result.returncode, recorded), (7, serial), result.stderr)
        self.assertIn("one test after another, because flock (util-linux) is not installed", result.stderr)

    def test_a_job_count_that_is_not_a_positive_number_is_refused(self):
        for jobs in ("0", "many", "-1", "2 "):
            with self.subTest(jobs=jobs):
                result, recorded = self.run_check("--bootstrap-tests", jobs=jobs)
                self.assertEqual((result.returncode, recorded), (2, None))
                self.assertIn("SF_CHECK_JOBS must be a positive number", result.stderr)

    def test_bootstrap_mode_fails_when_bats_passes_without_running_a_test(self):
        result, recorded = self.run_check("--bootstrap-tests", status=0)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("bats-bootstrap: no tests ran\n", result.stderr)
        self.assertIn("bootstrap/tests", recorded)

    def test_unknown_or_combined_modes_are_refused(self):
        for args in (("--bootstrap",), ("--repository", "--bootstrap-tests"), ("--bootstrap-tests", "x")):
            with self.subTest(args=args):
                result, recorded = self.run_check(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("--repository|--bootstrap-tests", result.stderr)
                self.assertIsNone(recorded)

    def test_repository_mode_skips_only_the_bootstrap_suite(self):
        script = CHECK.read_text(encoding="utf-8")
        self.assertEqual(script.count(BOOTSTRAP_SUITE), 2)
        self.assertIn(f"if [[ $mode == all ]]; then\n  {BOOTSTRAP_SUITE}\nfi\n", script)
        self.assertIn("bats_suite bats-ci ci/tests\nif [[ $mode == all ]]", script)


class CiSplitTests(unittest.TestCase):
    def test_both_halves_run_and_the_aggregate_requires_both(self):
        jobs = ci_jobs()
        self.assertIn("run: bash ci/check.sh --repository\n", jobs["repository"])
        bootstrap = jobs["bootstrap-tests"]
        self.assertIn("run: bash ci/check.sh --bootstrap-tests\n", bootstrap)
        self.assertIn("    permissions:\n      contents: read\n", bootstrap)
        self.assertIn("persist-credentials: false", bootstrap)
        checks = jobs["checks"]
        needs = re.search(r"\n    needs: \[([^\]]*)\]", "\n" + checks)
        self.assertIn("repository", [name.strip() for name in needs[1].split(",")])
        self.assertIn("bootstrap-tests", [name.strip() for name in needs[1].split(",")])
        self.assertIn("BOOTSTRAP_TESTS_RESULT: ${{ needs.bootstrap-tests.result }}", checks)
        self.assertIn('test "$BOOTSTRAP_TESTS_RESULT" = success || '
                      '{ echo "bootstrap-tests: $BOOTSTRAP_TESTS_RESULT"; exit 1; }', checks)

    def test_no_job_runs_the_unsplit_check(self):
        for name, job in ci_jobs().items():
            with self.subTest(job=name):
                self.assertNotRegex(job, r"run: bash ci/check\.sh\s*\n")


if __name__ == "__main__":
    unittest.main()
