import copy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
try:
    from sfwf import postdeploy as pd
except ImportError:
    pd = None

FIXTURE = TOOLS / "tests/fixtures/post-deploy/fake_target.py"
CURRENT = "sha256:" + "1" * 64
PREVIOUS = "sha256:" + "2" * 64


def inputs():
    return dict(artifact_digest=CURRENT, previous_digest=PREVIOUS, target="test", environment="",
                smoke_attempts=2, smoke_interval_seconds=1, smoke_timeout_seconds=1,
                bake_seconds=5, bake_interval_seconds=5, smoke_command="true", rollback_command="true",
                open_alert=True, fail_job_on_failure=True)


class Contract(unittest.TestCase):
    def scenario(self, mode, expected, counts, threshold=1):
        self.assertIsNotNone(pd)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "ledger"
            config = inputs()
            for phase in ("smoke", "rollback"):
                config[phase + "_command"] = f"python3 -I {FIXTURE} {phase} {mode} {state} {threshold}"
            now = [0]
            def sleep(seconds):
                now[0] += seconds
            attempts = pd.smoke(config, clock=lambda: now[0], sleep=sleep)
            if pd.needs_rollback(attempts):
                attempts.append(pd.execute(config, "rollback", 1))
            record = pd.record(config, attempts)
            self.assertEqual(record["result"], expected)
            self.assertEqual(record["warmup"], counts)
            self.assertEqual(state.read_text().splitlines() if state.exists() else [],
                             [] if expected == "passed" else [PREVIOUS])
            contradictory = copy.deepcopy(record)
            contradictory["result"] = "rolled-back" if expected == "passed" else "passed"
            with self.assertRaises(ValueError):
                pd.check_record(contradictory)
            if mode == "hang":
                self.assertTrue(attempts[0]["timed_out"])

    def test_healthy(self):
        self.scenario("healthy", "passed", "1 passed / 1 total")

    def test_flaky_recovers(self):
        self.scenario("flaky", "passed", "1 passed / 2 total", 1)

    def test_flaky_exhausted(self):
        self.scenario("flaky", "rolled-back", "0 passed / 2 total", 3)

    def test_broken(self):
        self.scenario("broken", "rolled-back", "0 passed / 2 total")

    def test_bake_failure(self):
        self.scenario("breaks-during-bake", "rolled-back", "1 passed / 1 total")

    def test_rollback_failure(self):
        self.scenario("broken-rollback", "rollback-failed", "0 passed / 2 total")

    def test_timeout(self):
        self.scenario("hang", "rolled-back", "0 passed / 2 total")

    def test_invalid(self):
        self.assertIsNotNone(pd)
        for key, value in dict(artifact_digest="latest", previous_digest=CURRENT, target="x/y",
                               smoke_command=" ", rollback_command="", smoke_attempts=21,
                               smoke_interval_seconds=False, smoke_timeout_seconds=0,
                               bake_seconds=-1, bake_interval_seconds=4).items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                pd.validate(dict(inputs(), **{key: value}, fail_job_on_failure=False))
