import copy
import os
from pathlib import Path
import sys
import tempfile
import time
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

    def test_step_environment_and_timeout_cleanup(self):
        self.assertIsNotNone(pd)
        with tempfile.TemporaryDirectory() as directory:
            child = Path(directory) / "child"
            config = inputs()
            config["smoke_command"] = (
                'test "$SF_SMOKE_SECRET" = smoke && test -z "${SF_ROLLBACK_SECRET+x}${GITHUB_TOKEN+x}" || exit 1; '
                f'sleep 60 & echo $! > {child}; wait')
            config["rollback_command"] = (
                'test "$SF_ROLLBACK_SECRET" = rollback && test -z "${SF_SMOKE_SECRET+x}${GITHUB_TOKEN+x}"')
            with patch.dict(os.environ, dict(SF_SMOKE_SECRET="smoke", SF_ROLLBACK_SECRET="rollback", GITHUB_TOKEN="test")):
                self.assertTrue(pd.execute(config, "warmup", 1)["timed_out"])
                stat = Path("/proc") / child.read_text().strip() / "stat"
                # SIGKILL prevents further user code. Allow the scheduler to finish
                # removing the process or marking it as a zombie under CI load.
                deadline = time.monotonic() + 2
                while True:
                    try:
                        if stat.read_text().split()[2] == "Z":
                            break
                    except FileNotFoundError:
                        break
                    self.assertLess(time.monotonic(), deadline, "smoke child survived timeout")
                    time.sleep(0.01)
                self.assertEqual(pd.execute(config, "rollback", 1)["exit_code"], 0)

    def test_check_rejects_missing_evidence(self):
        self.assertIsNotNone(pd)
        config = dict(inputs(), bake_seconds=0)
        row = pd.execute(config, "warmup", 1)
        record = pd.record(config, [row])
        for changes in [dict(attempts=[]), dict(bake_seconds=1), dict(warmup="0 passed / 0 total"),
                        dict(attempts=[dict(row, timed_out=True)]), dict(attempts=[dict(row, attempt=2)]),
                        dict(rollback={"invoked": True, "exit_code": 0})]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                pd.check_record(dict(record, **changes))

    def test_alerts(self):
        self.assertIsNotNone(pd)
        env = dict(SF_TARGET="demo", SF_DIGEST=CURRENT, SF_PREVIOUS=PREVIOUS, SF_WARMUP="0 passed / 2 total",
                   SF_BAKE="", GITHUB_REPOSITORY="owner/repo", GITHUB_SERVER_URL="https://github.com", GITHUB_RUN_ID="9")
        for result in ("rolled-back", "rollback-failed", "invalid", ""):
            with self.subTest(result=result), patch.dict(os.environ, dict(env, SF_RESULT=result)), patch.object(
                    pd.alerts.context, "github", side_effect=[[], {}]) as api:
                pd.alert()
                payload = api.call_args.args[2]
                kind = "rollback-failed" if result == "rollback-failed" else "post-deploy-failed"
                self.assertTrue(payload["body"].startswith(f"<!-- sf-alert kind={kind} target=demo key={CURRENT[7:]} -->"))
                self.assertIn("https://github.com/owner/repo/actions/runs/9", payload["body"])
                self.assertIn(PREVIOUS, payload["body"])
                if not result:
                    self.assertIn("look at the target now", payload["body"])

    def test_workflow_contract(self):
        import yaml
        path = TOOLS.parents[2] / ".github/workflows/sf-post-deploy.yml"
        self.assertTrue(path.is_file(), "missing reusable post-deploy workflow")
        source = path.read_text()
        doc = yaml.load(source, Loader=yaml.BaseLoader)
        self.assertEqual(set(doc["on"]), {"workflow_call"})
        self.assertEqual(doc["permissions"], {})
        verify, alert = doc["jobs"]["verify"], doc["jobs"]["alert"]
        self.assertEqual(verify["permissions"], {"contents": "read"})
        self.assertEqual(alert["permissions"], {"issues": "write"})
        self.assertEqual(verify["environment"], "${{ inputs.environment }}")
        self.assertNotIn("environment", alert)
        for forbidden in ("self-verify", "SF_MERGE_GATE_CLEARANCE", "id-token", "pending_deployments", "deployment_review"):
            self.assertNotIn(forbidden, source)
        self.assertEqual(alert["if"], "always() && inputs.open_alert && needs.verify.outputs.result != 'passed'")
        self.assertEqual(verify["steps"][-1]["if"], "inputs.fail_job_on_failure && steps.record.outputs.result != 'passed'")
        self.assertEqual(verify["steps"][-1]["run"], "exit 1")
        for job in (verify, alert):
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""))

    def test_cli_invalid_and_record(self):
        import json
        self.assertIsNotNone(pd)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "outputs"
            config = dict(inputs(), bake_seconds=0, fail_job_on_failure=False)
            env = dict(RUNNER_TEMP=directory, GITHUB_OUTPUT=str(out), GITHUB_REPOSITORY="a/b", SF_HEAD="a"*40,
                       GITHUB_EVENT_NAME="push", GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1", GITHUB_WORKFLOW_REF="a/b@main")
            with patch.dict(os.environ, env), patch.dict(os.environ, SF_INPUTS=json.dumps(dict(config, target="!"))):
                self.assertEqual(pd.main("smoke"), 1)
                self.assertEqual(out.read_text(), "result=invalid\n")
            config.update(smoke_command="echo private; exit 1", smoke_attempts=1)
            with patch.dict(os.environ, env), patch.dict(os.environ, SF_INPUTS=json.dumps(config)):
                for stage in ("smoke", "rollback"):
                    self.assertEqual(pd.main(stage), 0)
                with self.assertRaises((ValueError, FileExistsError)):
                    pd.main("rollback")
                self.assertEqual(pd.main("record"), 0)
                path = Path(directory) / "post-deploy.json"
                self.assertEqual(pd.main("check", path), 0)
                self.assertNotIn("private", path.read_text() + out.read_text())
                data = json.loads(path.read_text())
                self.assertEqual(data["post_deploy"]["result"], "rolled-back")
                data["unexpected"] = True
                with self.assertRaises(ValueError):
                    pd.check(data)
