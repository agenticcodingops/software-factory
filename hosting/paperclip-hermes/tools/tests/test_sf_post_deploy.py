import copy
import json
import os
import re
from pathlib import Path
import subprocess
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
                smoke_attempts=2, smoke_interval_seconds=1, smoke_timeout_seconds=1, rollback_timeout_seconds=900,
                bake_seconds=5, bake_interval_seconds=5, smoke_command="true", rollback_command="true",
                open_alert=True, fail_job_on_failure=True)


class Contract(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(RUNNER_TEMP=str(self.scratch), GITHUB_OUTPUT=str(self.scratch / "outputs"),
                        GITHUB_REPOSITORY="a/b", SF_HEAD="a" * 40, GITHUB_EVENT_NAME="push",
                        GITHUB_RUN_ID="1", GITHUB_RUN_ATTEMPT="1", GITHUB_WORKFLOW_REF="a/b@main")
        self.enterContext(patch.dict(os.environ, self.env))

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
        smoke = next(step for step in verify["steps"] if step.get("id") == "smoke")
        rollback = next(step for step in verify["steps"] if step.get("run", "").endswith("post-deploy rollback"))
        upload = next(step for step in verify["steps"] if step.get("id") == "upload")
        self.assertEqual(rollback["if"], "steps.smoke.outputs.rollback == 'true'")
        self.assertEqual(verify["timeout-minutes"], "360")
        self.assertEqual(doc["on"]["workflow_call"]["inputs"].get("rollback_timeout_seconds"),
                         {"type": "number", "default": "900"})
        self.assertEqual(upload["with"]["overwrite"], "true")
        self.assertEqual(verify["outputs"]["result"],
                         "${{ steps.upload.outcome == 'success' && steps.record.outputs.result || steps.smoke.outputs.result }}")
        self.assertEqual(verify["outputs"]["gate_result_artifact"],
                         "${{ steps.upload.outcome == 'success' && steps.record.outputs.artifact || '' }}")
        for key in ("result", "gate_result_artifact", "rollback_count"):
            self.assertEqual(doc["on"]["workflow_call"]["outputs"][key]["value"], "${{ jobs.verify.outputs." + key + " }}")
        for key in ("rollback_count", "warmup", "bake"):
            self.assertEqual(verify["outputs"][key], "${{ steps.record.outputs." + key + " }}")
        self.assertEqual(verify["env"], {"SF_INPUTS": "${{ toJSON(inputs) }}"})
        self.assertEqual(smoke["env"], {"SF_SMOKE_SECRET": "${{ secrets.smoke_secret }}"})
        self.assertEqual(rollback["env"], {"SF_ROLLBACK_SECRET": "${{ secrets.rollback_secret }}"})
        self.assertEqual(source.count("secrets.smoke_secret"), 1)
        self.assertEqual(source.count("secrets.rollback_secret"), 1)
        self.assertNotIn("continue-on-error", source)
        for job in (verify, alert):
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""))

    def test_cli_invalid_and_record(self):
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

    def test_command_log_boundaries(self):
        self.assertIsNotNone(pd)
        config = dict(inputs(), bake_seconds=5, bake_interval_seconds=5,
                      smoke_command="printf '::error::smoke'; printf diagnostics >&2")
        # Two executions exercise distinct unpredictable marker pairs.
        env = dict(os.environ, SF_INPUTS=json.dumps(config), GITHUB_STEP_SUMMARY=str(self.scratch / "summary"))
        cmd = [sys.executable, "-I", str(TOOLS / "sf-workflow.py"), "post-deploy"]
        smoke = subprocess.run([*cmd, "smoke"], env=env, capture_output=True, text=True, check=True)
        tokens = re.findall(r"^::stop-commands::([a-f0-9]+)$", smoke.stdout, re.M)
        self.assertEqual(len(set(tokens)), 2)
        for token in tokens:
            self.assertIn(f"::stop-commands::{token}\n::error::smokediagnostics\n::{token}::", smoke.stdout)
        self.assertEqual(smoke.stderr, "")
        subprocess.run([*cmd, "record"], env=env, check=True)
        record = (self.scratch / "post-deploy.json").read_text()
        self.assertNotIn("diagnostics", record + (self.scratch / "outputs").read_text())
        self.assertFalse((self.scratch / "summary").exists())

    def test_release_cli(self):
        self.assertIsNotNone(pd)
        config = dict(inputs(), bake_seconds=0)
        env = dict(os.environ, SF_INPUTS=json.dumps(config), GITHUB_EVENT_NAME="release")
        cmd = [sys.executable, "-I", str(TOOLS / "sf-workflow.py"), "post-deploy"]
        for stage in ("smoke", "record"):
            result = subprocess.run([*cmd, stage], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        path = self.scratch / "post-deploy.json"
        subprocess.run([*cmd, "check", str(path)], env=env, check=True)
        data = json.loads(path.read_text())
        self.assertEqual((data["event"], data["post_deploy"]["result"]), ("release", "passed"))
        self.assertEqual(data["post_deploy"]["rollback_timeout_seconds"], 900)
        for event in ("workflow_run", "repository_dispatch", "deployment_status", "issue_comment"):
            pd.check(dict(data, event=event))
        with self.assertRaises(ValueError):
            pd.check(dict(data, event="release\ninjected"))

    def test_phase_timeouts_and_term_grace(self):
        self.assertIsNotNone(pd)
        marker = self.scratch / "term"
        config = dict(inputs(), rollback_timeout_seconds=4, rollback_command="sleep 1.3")
        self.assertEqual(pd.execute(config, "rollback", 1)["exit_code"], 0)
        config.update(rollback_timeout_seconds=1, smoke_timeout_seconds=8,
                      rollback_command=f'trap "echo done > {marker}; exit 0" TERM; sleep 30')
        row = pd.execute(config, "rollback", 1)
        self.assertEqual((row["timed_out"], row["exit_code"]), (True, 124))
        self.assertLess(row["duration_s"], 8)
        self.assertEqual(marker.read_text(), "done\n")

    def test_session_cleanup(self):
        self.assertIsNotNone(pd)
        pidfile = self.scratch / "pid"
        # GNU timeout creates a second process group when Bash has more work after it.
        config = dict(inputs(), smoke_command=f"""timeout 15 bash -c 'trap "" TERM; echo $$ > {pidfile}; exec sleep 12'; true""")
        row = pd.execute(config, "warmup", 1)
        self.assertTrue(row["timed_out"])
        pid = int(pidfile.read_text())
        config["rollback_command"] = f"test ! -e /proc/{pid}/stat || test \"$(awk '{{print $3}}' /proc/{pid}/stat)\" = Z"
        self.assertEqual(pd.execute(config, "rollback", 1)["exit_code"], 0)

    def test_fixed_path_and_private_home(self):
        self.assertIsNotNone(pd)
        for phase in ("warmup", "bake", "rollback"):
            dump = self.scratch / phase
            command = f'printf "%s\\n" "$PATH" "$HOME" > {dump}; test -d "$HOME" && test -z "$(ls -A "$HOME")"'
            config = dict(inputs(), smoke_command=command, rollback_command=command)
            self.assertEqual(pd.execute(config, phase, 1)["exit_code"], 0)
        homes = []
        for phase in ("warmup", "bake", "rollback"):
            path, home = (self.scratch / phase).read_text().splitlines()
            self.assertEqual(path, "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
            self.assertEqual(Path(home).parent, self.scratch)
            self.assertFalse(Path(home).exists())
            homes.append(home)
        self.assertEqual(len(set(homes)), 3)

    def test_time_budget_before_smoke(self):
        self.assertIsNotNone(pd)
        for timeout in (1, 3600):
            pd.validate(dict(inputs(), rollback_timeout_seconds=timeout))
        boundary = dict(inputs(), smoke_attempts=20, smoke_interval_seconds=300,
                        smoke_timeout_seconds=600, bake_seconds=0, rollback_timeout_seconds=3453)
        pd.validate(boundary)
        with self.assertRaisesRegex(ValueError, "budget"):
            pd.validate(dict(boundary, rollback_timeout_seconds=3454))
        for changes in [dict(rollback_timeout_seconds=value) for value in (0, 3601, True)] + [
                dict(smoke_attempts=20, smoke_interval_seconds=300, smoke_timeout_seconds=600,
                     bake_seconds=3600, rollback_timeout_seconds=3600)]:
            with self.subTest(changes=changes), patch.dict(os.environ, SF_INPUTS=json.dumps(dict(inputs(), **changes))), \
                    patch.object(pd, "execute", side_effect=AssertionError("smoke started")) as command:
                self.assertEqual(pd.main("smoke"), 1)
                command.assert_not_called()
                self.assertIn("result=invalid", (self.scratch / "outputs").read_text())

    def test_rollback_claim_and_precondition(self):
        self.assertIsNotNone(pd)
        ledger = self.scratch / "ledger"
        config = dict(inputs(), bake_seconds=0, smoke_attempts=1, rollback_command=f"echo call >> {ledger}; exit 1")
        with patch.dict(os.environ, SF_INPUTS=json.dumps(config)):
            pd.main("smoke")
            with self.assertRaisesRegex(ValueError, "unexpected rollback"):
                pd.main("rollback")
        self.assertFalse(ledger.exists())
        with patch.dict(os.environ, SF_INPUTS=json.dumps(dict(config, smoke_command="false"))):
            pd.main("smoke")
            state = self.scratch / "post-deploy-attempts.json"
            before = state.read_text()
            pd.main("rollback")
            with self.assertRaises(FileExistsError):
                pd.main("rollback")
            state.write_text(before)  # Runner stopped after the claim and before recording the result.
            with self.assertRaises(FileExistsError):
                pd.main("rollback")
        self.assertEqual(ledger.read_text(), "call\n")

    def test_retry_wait_and_first_failed_bake(self):
        self.assertIsNotNone(pd)
        config = dict(inputs(), smoke_interval_seconds=7, bake_seconds=10,
                      smoke_command='test "$SF_ATTEMPT" -ne 1')
        elapsed = 0
        waits = []
        def sleep(seconds):
            nonlocal elapsed
            waits.append(seconds)
            elapsed += seconds
        attempts = pd.smoke(config, clock=lambda: elapsed, sleep=sleep)
        self.assertEqual(waits, [7, 5])
        self.assertEqual([(a["phase"], a["exit_code"]) for a in attempts],
                         [("warmup", 1), ("warmup", 0), ("bake", 1)])

    def test_checker_attempt_rules(self):
        self.assertIsNotNone(pd)
        warm = dict(phase="warmup", attempt=1, duration_s=0.01, timed_out=False, exit_code=0, bake_elapsed_s=0)
        fail = dict(warm, exit_code=1)
        bake = dict(warm, phase="bake", bake_elapsed_s=5)
        rollback = dict(warm, phase="rollback")
        config = dict(inputs(), smoke_attempts=1)
        cases = [
            ("missing or unordered", [bake, warm]),
            ("missing or unordered", [bake]),
            ("invalid warmup", [fail, dict(warm, attempt=2)]),
            ("unfinished warmup", [fail, bake, rollback]),
            ("invalid bake", [warm, dict(bake, bake_elapsed_s=4)]),
            ("invalid bake", [warm, bake, dict(bake, attempt=2, bake_elapsed_s=10)]),
            ("missing or unexpected rollback", [fail]),
            ("missing or unexpected rollback", [warm, bake, rollback]),
            ("missing or unexpected rollback", [fail, rollback, dict(rollback, attempt=2)]),
            ("invalid duration", [dict(warm, duration_s=float("inf"))]),
            ("invalid duration", [warm, dict(bake, bake_elapsed_s=float("nan"))]),
            ("unexpected bake time", [dict(warm, bake_elapsed_s=1)]),
            ("timeout before deadline", [dict(fail, timed_out=True, exit_code=124), rollback]),
            ("timeout before deadline", [fail, dict(rollback, timed_out=True, exit_code=124, duration_s=2)]),
            ("command exceeded deadline", [warm, dict(bake, duration_s=900)]),
        ]
        for reason, rows in cases:
            with self.subTest(reason=reason, rows=rows), self.assertRaisesRegex(ValueError, reason):
                pd.record(config, rows)
        for reason, rows in [("invalid warmup", [warm, dict(warm, attempt=2)]), ("unfinished warmup", [fail, rollback])]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                pd.record(dict(config, smoke_attempts=2), rows)
        rows = [warm, dict(bake, exit_code=1), dict(bake, attempt=2, bake_elapsed_s=10), rollback]
        with self.assertRaisesRegex(ValueError, "invalid bake"):
            pd.record(dict(config, bake_seconds=10), rows)
        valid = pd.record(config, [warm, bake])
        with self.assertRaisesRegex(ValueError, "equal digests"):
            pd.check_record(dict(valid, artifact_digest=PREVIOUS))
        with self.assertRaisesRegex(ValueError, "contradictory bake"):
            pd.check_record(dict(valid, bake="0 passed / 1 total"))

    def test_invalid_envelope_never_published(self):
        self.assertIsNotNone(pd)
        with patch.dict(os.environ, SF_INPUTS=json.dumps(dict(inputs(), bake_seconds=0)), SF_HEAD="bad"):
            pd.main("smoke")
            with self.assertRaises(ValueError):
                pd.main("record")
        path = self.scratch / "post-deploy.json"
        self.assertFalse(path.exists())
        self.assertNotIn("artifact=", (self.scratch / "outputs").read_text())
        with patch.dict(os.environ, SF_INPUTS=json.dumps(dict(inputs(), bake_seconds=0))):
            pd.main("record")
        path.write_text(path.read_text().replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1'))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            pd.main("check", path)

    def test_caller_example_and_operator_guidance(self):
        import yaml
        docs = TOOLS.parents[2] / "docs"
        self.assertTrue((docs / "post-deploy.md").is_file())
        guide = (docs / "post-deploy.md").read_text()
        example = guide.split("```yaml\n")[1].split("```")[0]
        caller = yaml.safe_load(example)["jobs"]["verify"]
        with self.subTest("release pin"):
            self.assertTrue(caller["uses"].endswith("@<40-character SHA>"))
            self.assertIn("commit SHA of a release", guide)
        with self.subTest("first deploy and redeploy"):
            self.assertEqual(caller.get("if"), "needs.deploy.outputs.last_good != '' && needs.deploy.outputs.last_good != needs.deploy.outputs.digest")
        with self.subTest("environment protection"):
            self.assertIn("while the new release is live", guide)
            self.assertIn("Rejecting the review prevents both", guide)
        with self.subTest("interruption"):
            self.assertIn("job times out", guide)
            self.assertIn("verifier or runner fails", guide)
        with self.subTest("rerun and logs"):
            self.assertIn("A blind rerun is unsafe", guide)
            self.assertIn("public job log", guide)
        row = next((r for r in (docs / "operator/alerts.md").read_text().splitlines()
                    if r.startswith("| `rollback-failed`") and "Post-deploy verification for" in r), "")
        self.assertIn("inspect the target now", row)
        self.assertIn("By hand", row)
