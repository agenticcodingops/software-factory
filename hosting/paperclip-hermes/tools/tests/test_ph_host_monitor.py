"""Metadata-only host monitor acceptance against a local Actions service."""

import ast
import copy
from datetime import timedelta
import json
import os
from pathlib import Path
from unittest import mock

from test_ph_plan import BASE, HEAD, PIN, NEW, CLOCK, ReadonlyTestCase, canonical, plain, check_shape, squat_cases
from test_sfwf_stdlib import TOOLS
from sfwf import callers, gate, monitor, status


class HostMonitorTests(ReadonlyTestCase):
    def setUp(self):
        super().setUp()
        self.job_context("ph-host-monitor.yml")
        os.environ["SF_IDENTITIES"] = ""
        os.environ["GITHUB_JOB"] = "monitor"
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(monitor, "now", return_value=CLOCK).start()
        self.sleep = mock.patch.object(monitor.time, "sleep").start()
        self.autodispatch = True
        self.created_id = 10000
        previous = self.respond
        def respond(method, path, body):
            if method == "POST" and path.endswith("/dispatches") and self.autodispatch:
                self.created_id += 1
                basename = path.split("/")[-2]
                target = body["inputs"]["target"]
                action = body["inputs"].get("action", "run")
                session = body["inputs"].get("session")
                # The caller run-name renders " session-<id>" only when a session is given.
                title = f"{basename[:-4]} {target} {action}" + (" session-" + session if session else "")
                self.add_run(self.created_id, basename, target, action=action, state="queued", created="2026-12-01T12:00:00Z", title=title)
            return previous(method, path, body)
        self.respond = respond

    def add_target_b(self):
        value = self.value("config/instance.tfvars.json")
        value["targets"]["b"] = dict(value["targets"]["a"], resource_group_name="rg-b")
        self.put(BASE, "config/instance.tfvars.json", value)
        target = self.value("config/targets/a.json")
        target["resource_group_name"] = "rg-b"
        self.put(BASE, "config/targets/b.json", target)
        self.put(BASE, "config/host-b.tfvars.json", self.value("config/host-a.tfvars.json"))

    def add_run(self, number, basename="ph-ops.yml", target="a", *, action="run", state="completed", conclusion="cancelled", job_id="host", job_name=None,
                created="2026-12-01T09:00:00Z", job_created=None, branch="main", event="workflow_dispatch", title=None):
        if state == "waiting":
            run = json.loads((TOOLS / "tests/fixtures/actions-runs/waiting.json").read_text())
        else:run = {}
        run.update(id=number, path=".github/workflows/" + basename, head_branch=branch, event=event, head_sha=HEAD if branch != "main" else BASE,
                   display_title=title or f"{basename[:-4]} {target} {action}", status=state, conclusion=conclusion if state == "completed" else None,
                   created_at=created, run_started_at=created, html_url=f"https://github.com/example-org/example-instance/actions/runs/{number}")
        job = dict(name=job_name or f"target-{target} / {job_id}", status=state, conclusion=run["conclusion"], created_at=job_created or created)
        self.runs.append(run)
        self.run_jobs[number] = [job]
        return run

    def run_monitor(self):
        with mock.patch.object(status, "update", wraps=status.update) as update:
            result = self.run_cli("monitor")
        self.assertEqual(update.call_count, 1)
        self.status_text = update.call_args.args[2]
        self.assertEqual(update.call_args.args[:2], ("ph-host-monitor.yml", "all"))
        return result

    def writes(self, suffix):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith(suffix)]

    def test_workflow_shapes(self):
        check_shape(self, "ph-host-monitor.yml", "monitor", 30)

    def test_per_target_reaping(self):
        self.add_target_b()
        self.add_run(1, state="pending")
        self.add_run(2, "ph-deploy.yml", state="waiting", job_id="deploy")
        self.add_run(3, "ph-deploy.yml", "b", state="waiting", job_id="deploy")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual([c[1].split("/")[-2] for c in self.writes("/cancel")], ["2"])
        self.assertIn("b: accepted 1", self.status_text)

    def test_unparseable_job_name_counts_for_every_target(self):
        self.add_target_b()
        run = self.add_run(1, state="pending", title="unparseable run name")
        self.run_jobs[1].append(dict(name="unknown job name", status="pending"))
        self.add_run(2, "ph-deploy.yml", "b", state="waiting", job_id="deploy")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(len(self.writes("/cancel")), 1)
        self.assertEqual(monitor.mapped(run, {"name": "unparseable"}, ["a", "b"]), {"a", "b"})
        for target in ("all", "push"):
            with self.subTest(target=target):
                run["display_title"] = f"ph-ops {target} run"
                self.assertEqual(monitor.mapped(run, {"name": "run / host"}, ["a", "b"]), {"a", "b"})

    def test_unknown_target_waiting_run_never_cancelled(self):
        # Issue 104: a push ph-deploy renders "ph-deploy  run" and its job is
        # "run / deploy"; the fail-safe every-target mapping still counts it in
        # each target's queue, but only a known target authorises a cancel.
        cases = (("ph-deploy  run", "run / deploy", "b", False), ("ph-deploy  run", "run / deploy", "a", False),
                 ("ph-move all run", "run / prepare", "b", False), ("ph-deploy  run", "target-a / deploy", "b", False),
                 ("ph-deploy  run", "target-a / deploy", "a", True), ("ph-deploy a run", "run / deploy", "b", False),
                 ("ph-deploy a run", "run / deploy", "a", True))
        for title, job_name, blocked, cancel in cases:
            with self.subTest(title=title, job=job_name, blocked=blocked):
                self.reset()
                self.runs.clear()
                self.add_target_b()
                self.add_run(1, target=blocked, state="pending")
                basename = title.split(" ")[0] + ".yml"
                run = self.add_run(2, basename, state="waiting", job_name=job_name, event="push", title=title)
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual([c[1].split("/")[-2] for c in self.writes("/cancel")], ["2"] if cancel else [])
                self.assertEqual(bool(self.alerts_of("approval-hold-cancelled")), cancel)
                self.assertEqual(f"run-2 target not resolved as {blocked}; report only" in self.status_text, not cancel and title != "ph-deploy a run")
                if job_name == "run / deploy" and title != "ph-deploy a run":
                    for target in ("a", "b"):
                        count = 1 + (target == blocked)
                        self.assertIn(f"{target}: accepted {count}, ignored 0, pending {count}", self.status_text)
                    self.assertEqual(monitor.mapped(run, self.run_jobs[2][0], ["a", "b"]), {"a", "b"})
                    self.assertIsNone(monitor.resolved(run, self.run_jobs[2][0], ["a", "b"]))

    def test_expected_job_exact(self):
        for job in ("ops", "host"):
            with self.subTest(job=job):
                self.reset()
                self.runs.clear()
                self.add_run(1, job_id=job)
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(len(self.writes("/dispatches")), int(job == "host"))
        self.reset()
        self.runs.clear()
        self.add_run(1, state="pending")
        self.add_run(2, "ph-restore.yml", state="waiting", job_id="rebuild")
        self.add_run(3, "ph-restore.yml", state="waiting", job_id="deploy")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual([c[1].split("/")[-2] for c in self.writes("/cancel")], ["2"])
        self.reset()
        self.runs.clear()
        self.add_run(1, "ph-backup-verify.yml", state="queued", job_id="host")
        self.add_run(2, "ph-deploy.yml", state="waiting", job_id="deploy")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/cancel"), [])
        self.assertIn("release-source", monitor.EXPECTED["ph-move.yml"])

    def test_cancelled_host_jobs_redispatched_once(self):
        for basename in ("ph-ops.yml", "ph-cost-guard.yml", "ph-power.yml"):
            with self.subTest(caller=basename):
                self.reset()
                self.runs.clear()
                run = self.add_run(1, basename, action="stop" if basename == "ph-power.yml" else "run")
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(len(self.writes("/dispatches")), 1)
                self.assertTrue(self.alerts_of("host-run-cancelled"))
                self.calls.clear()
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.writes("/dispatches"), [])
                if basename == "ph-power.yml":
                    self.assertNotIn("completed stop", self.status_text)
                    self.assertNotIn("cleared", self.status_text)
        # Issue 107: a cancelled session stop is retried with the same session.
        self.reset()
        self.runs.clear()
        self.add_run(1, "ph-power.yml", action="start", conclusion="success", created="2026-12-01T08:00:00Z")
        self.add_run(2, "ph-power.yml", title="ph-power a stop session-1", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual([c[2]["inputs"] for c in self.writes("/dispatches")], [dict(target="a", action="stop", session="1")])
        self.assertTrue(self.alerts_of("host-run-cancelled"))
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.reset()
        self.runs.clear()
        run = self.add_run(1, title="ph-ops all run", event="schedule")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches")[0][2]["inputs"], {"target": "a"})
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.writes("/dispatches"), [])
        self.reset()
        self.runs.clear()
        self.add_target_b()
        self.add_run(1, target="b")
        self.add_run(2, target="a", title="ph-ops all run", event="schedule", state="queued", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.writes("/dispatches"), [])

    def test_reconcile_ignores_issue_state(self):
        # With no usable notification reads the handler still dispatches from
        # Actions evidence, then fails its final exit for notification failure.
        for state in ("deleted", "edited", "closed", "error"):
            with self.subTest(state=state):
                self.reset()
                self.runs.clear()
                self.add_run(1)
                if state == "error":self.overrides["/repos/example-org/example-instance/issues"] = (500, {})
                elif state != "deleted":
                    self.issues.append(dict(number=1, node_id="fixture", user={"login": "github-actions[bot]"}, state="closed" if state == "closed" else "open", body="<!-- sf-status -->\noperator edited display"))
                self.run_monitor()
                self.assertEqual(len(self.writes("/dispatches")), 1)
                self.calls.clear()
                self.run_monitor()
                self.assertEqual(self.writes("/dispatches"), [])
                self.overrides.clear()

    def test_pending_limit(self):
        for count in (99, 100):
            with self.subTest(pending=count):
                self.reset()
                self.runs.clear()
                self.add_run(1)
                self.run_jobs[1][0].pop("started_at", None)
                for index in range(count):self.add_run(index + 10, state="queued")
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(len(self.writes("/dispatches")), int(count == 99))
                self.assertTrue(self.alerts_of("host-run-cancelled"))
                if count == 100:
                    self.assertTrue(self.alerts_of("queue-overflow"))
                    self.assertIn("stop outstanding", self.status_text)
                    # A free queue lets the retry through, and that closes both alerts.
                    self.assertEqual(self.alert_states("queue-overflow", "stop-outstanding"), ["open", "open"])
                    del self.runs[1:]
                    self.assertEqual(self.run_monitor(), 0, self.error)
                    self.assertEqual(len(self.writes("/dispatches")), 1)
                    self.assertEqual(self.alert_states("queue-overflow", "stop-outstanding"), ["closed", "closed"])

    def alert_states(self, *kinds):
        return [issue["state"] for kind in kinds for issue in self.alerts_of(kind)]

    def job_reads(self):
        return [int(c[1].split("/")[-2]) for c in self.calls if c[1].split("?")[0].endswith("/jobs")]

    def test_unrelated_queue_does_not_block_a_stop(self):
        self.start_run(1, "2026-12-01T08:00:00Z")
        for index in range(100):self.add_run(index + 10, "ph-plan.yml", state="queued", job_id="plan")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
        self.assertEqual(self.alerts_of("queue-overflow"), [])
        self.assertIn("a: accepted 1, ignored 0, pending 0", self.status_text)
        self.assertEqual(set(self.job_reads()), {1})

    def test_overflow_alert_stays_while_another_request_waits(self):
        # The cancelled stop is covered, the cancelled ops run still meets a full queue.
        self.add_run(1)
        self.add_run(2, "ph-power.yml", action="stop")
        self.add_run(3, "ph-power.yml", action="stop", conclusion="success", created="2026-12-01T10:00:00Z")
        for index in range(100):self.add_run(index + 10, "ph-deploy.yml", state="queued", job_id="deploy")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertEqual(self.alert_states("queue-overflow"), ["open"])

    def test_covered_request_resolves_its_alerts(self):
        for key, kind in (("ph-ops.yml", "stop-outstanding"), ("queue", "queue-overflow")):
            monitor.alerts.open_or_update(kind, "a", key, kind + ": a", "older")
        self.add_run(1)
        self.add_run(2, conclusion="failure", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        # A failed ph-ops run still counts: the monitor does not retry ph-ops failures.
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertEqual(self.alert_states("queue-overflow", "stop-outstanding"), ["closed", "closed"])

    def test_refused_dispatch_leaves_the_alert_open(self):
        self.add_run(1)
        self.overrides["/repos/example-org/example-instance/actions/workflows/ph-ops.yml/dispatches"] = (500, {})
        self.autodispatch = False
        self.assertEqual(self.run_monitor(), 1)
        self.assertEqual(self.alert_states("stop-outstanding"), ["open"])

    def test_one_listing_unless_a_write_follows(self):
        def listings():
            return sum("/actions/runs?" in c[1] and "status=completed" in c[1] for c in self.calls)
        self.add_run(1, "ph-power.yml", action="stop")
        self.add_run(2, "ph-power.yml", action="stop", conclusion="success", created="2026-12-01T10:00:00Z")
        self.start_run(3, "2026-12-01T06:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual((listings(), sorted(self.job_reads())), (1, [1, 2, 3]))
        self.assertEqual(self.writes("/dispatches"), [])
        # The listing before the write is a new one: a stop that arrived meanwhile prevents a second.
        for basename, title in (("ph-power.yml", None), ("ph-power.yml", "ph-power a stop session-3"), ("ph-ops.yml", None)):
            with self.subTest(basename=basename, title=title):
                self.reset()
                self.runs.clear()
                if title:
                    self.start_run(3, "2026-12-01T06:00:00Z")
                else:
                    self.add_run(1, basename, action="stop" if basename == "ph-power.yml" else "run")
                arrive = lambda _: len(self.runs) == 1 and self.add_run(9, basename, action="stop" if basename == "ph-power.yml" else "run",
                                                                      title=title, state="queued", created="2026-12-01T11:59:00Z")
                with mock.patch.object(monitor.Monitor, "cancellations", arrive):
                    self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(listings(), 2)
                self.assertEqual(self.writes("/dispatches"), [])

    def test_scheduled_stop_once(self):
        self.add_run(1, "ph-power.yml", action="start", conclusion="success", created="2026-12-01T08:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        dispatch = self.writes("/dispatches")
        self.assertEqual(len(dispatch), 1)
        self.assertEqual(dispatch[0][2], dict(ref="main", inputs=dict(target="a", action="stop", session="1")))
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertIn("session-1 stop in flight", self.status_text)

    def start_run(self, number, created):
        return self.add_run(number, "ph-power.yml", action="start", conclusion="success", created=created)

    def stop_inputs(self):
        return [c[2]["inputs"] for c in self.writes("/dispatches")]

    def conclude(self, number, conclusion):
        run = next(r for r in self.runs if r["id"] == number)
        run.update(status="completed", conclusion=conclusion)
        for job in self.run_jobs[number]:
            job.update(status="completed", conclusion=conclusion)

    def test_scheduled_stop_carries_session(self):
        # daily_run_hours is 2 in the fixture; the start ran at 08:00, CLOCK is 12:00.
        self.start_run(1, "2026-12-01T08:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
        self.assertEqual(monitor.run_name(self.runs[-1]), ("ph-power", "a", "stop", "1"))
        self.assertIn("a: dispatched ph-power.yml stop session-1", self.status_text)

    def test_always_on_gets_no_session_stop(self):
        path = "config/host-a.tfvars.json"
        host = self.value(path)
        self.start_run(1, "2026-12-01T08:00:00Z")
        monitor.alerts.open_or_update("stop-outstanding", "a", "session-1", "stop-outstanding: a", "older")
        monitor.alerts.open_or_update("stop-outstanding", "a", "ph-ops.yml", "stop-outstanding: a", "about another run")
        self.put(BASE, path, dict(host, always_on=True))
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [])
        self.assertIn("a: always-on: no session stop", self.status_text)
        states = {"session-1" if "key=session-1 " in issue["body"] else "other": issue["state"] for issue in self.alerts_of("stop-outstanding")}
        self.assertEqual(states, {"session-1": "closed", "other": "open"})
        for value in ("true", 1, None, False):
            with self.subTest(value=value):
                self.reset()
                self.runs.clear()
                self.start_run(1, "2026-12-01T08:00:00Z")
                self.put(BASE, path, dict(host, always_on=value))
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])

    def test_start_racing_queued_stop(self):
        # Issue 107 item 1: the stop queued for session 1 runs after start 3
        # (ph-power skips it as superseded). It must not count for session 3.
        for created, due in (("2026-12-01T09:30:00Z", True), ("2026-12-01T10:30:00Z", False)):
            with self.subTest(due=due):
                self.reset()
                self.runs.clear()
                self.start_run(1, "2026-12-01T06:00:00Z")
                self.start_run(3, created)
                self.add_run(4, "ph-power.yml", title="ph-power a stop session-1", conclusion="success", created="2026-12-01T11:00:00Z")
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="3")] if due else [])

    def test_failed_stop_job_redispatched_bounded(self):
        # Issue 107 item 2: a failed stop does not cover the session; retries are bounded.
        self.start_run(1, "2026-12-01T08:00:00Z")
        self.add_run(2, "ph-power.yml", title="ph-power a stop session-1", conclusion="failure", created="2026-12-01T10:00:00Z")
        for attempt in (2, 3):
            self.calls.clear()
            self.assertEqual(self.run_monitor(), 0, self.error)
            self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")], attempt)
            self.assertIn(f"attempt {attempt} of 3", self.alerts_of("stop-outstanding")[0]["body"])
            self.conclude(self.created_id, "failure" if attempt == 2 else "timed_out")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        alert = self.alerts_of("stop-outstanding")
        self.assertEqual(len(alert), 1)
        self.assertEqual(alert[0]["state"], "open")
        self.assertIn("failed 3 times", alert[0]["body"])
        self.assertIn("key=session-1 ", alert[0]["body"])

    def test_cancelled_stop_uses_no_attempt(self):
        # Review of issue 107: queue-overflow cancellations never exhaust the bound.
        self.start_run(1, "2026-12-01T08:00:00Z")
        for number in (2, 3, 4):
            self.add_run(number, "ph-power.yml", title="ph-power a stop session-1", conclusion="cancelled", created="2026-12-01T10:00:00Z")
        self.add_run(5, "ph-power.yml", title="ph-power a stop session-1", conclusion="failure", created="2026-12-01T10:30:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
        body = self.alerts_of("stop-outstanding")[0]["body"]
        self.assertIn("attempt 2 of 3", body)
        self.assertIn("can still have deallocated", body)

    def test_repeated_start_does_not_postpone_the_scheduled_stop(self):
        # Issue 58: start 2 met the running VM of session 1 (daily_run_hours is 2, CLOCK 12:00).
        self.start_run(1, "2026-12-01T09:30:00Z")
        self.start_run(2, "2026-12-01T11:20:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
        self.assertEqual(self.alerts_of("stop-outstanding")[0]["state"], "open")
        self.conclude(self.created_id, "success")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertEqual(self.alerts_of("stop-outstanding")[0]["state"], "closed")
        # Start 2 can also be a new boot, so it keeps its own stop.
        with mock.patch.object(monitor, "now", return_value=CLOCK + timedelta(hours=2)):
            self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="2")])

    def failed_start(self, number, created, conclusion="failure", **job):
        run = self.add_run(number, "ph-power.yml", action="start", conclusion=conclusion, created=created)
        self.run_jobs[number][0].update(job)
        return run

    def test_failed_start_gets_its_stop_at_its_own_deadline(self):
        # The start booted the VM and then failed (daily_run_hours is 2, CLOCK 12:00); ph-power reads its receipt.
        for conclusion in ("failure", "timed_out", "cancelled"):
            for created, due in (("2026-12-01T10:00:00Z", True), ("2026-12-01T10:01:00Z", False)):
                with self.subTest(conclusion=conclusion, due=due):
                    self.reset()
                    self.runs.clear()
                    self.failed_start(1, created, conclusion, runner_id=7, steps=[dict(name="power", conclusion=conclusion)])
                    self.assertEqual(self.run_monitor(), 0, self.error)
                    self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")] * due)
        with self.subTest("the job start counts, not the run start"):
            self.reset()
            self.runs.clear()
            self.failed_start(1, "2026-12-01T08:00:00Z", runner_id=7, started_at="2026-12-01T11:00:00Z")
            self.assertEqual(self.run_monitor(), 0, self.error)
            self.assertEqual(self.stop_inputs(), [])

    def test_failed_start_then_success_stops_at_the_first_deadline(self):
        self.failed_start(1, "2026-12-01T09:30:00Z", runner_id=7)
        self.start_run(2, "2026-12-01T11:20:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
        # The stop run succeeds, also when ph-power finds no session for start 1: no retry and no alert is left.
        self.conclude(self.created_id, "success")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [])
        self.assertEqual(self.alert_states("stop-outstanding"), ["closed"])
        with mock.patch.object(monitor, "now", return_value=CLOCK + timedelta(hours=2)):
            self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="2")])

    def repeat(self, number, started, conclusion="success", **job):
        """GitHub's re-run of a start: the same run id and created_at, a new attempt with its own job."""
        run = next(r for r in self.runs if r["id"] == number)
        run.update(run_attempt=2, run_started_at=started, status="completed" if conclusion else "in_progress", conclusion=conclusion)
        self.run_jobs[number].append(dict(self.run_jobs[number][0], run_attempt=2, status=run["status"], conclusion=conclusion,
                                          created_at=started, started_at=started, **job))

    def test_stop_of_an_earlier_attempt_does_not_cover_a_later_one(self):
        # daily_run_hours is 2: attempt 1 is due at 07:00, attempt 2 at 11:00.
        for title in ("ph-power a stop session-1", "ph-power a stop"):
            for hour, inputs in ((10, []), (11, [dict(target="a", action="stop", session="1")])):
                with self.subTest(title=title, hour=hour):
                    self.reset()
                    self.runs.clear()
                    self.failed_start(1, "2026-12-01T05:00:00Z", runner_id=7)
                    self.add_run(2, "ph-power.yml", title=title, conclusion="success", created="2026-12-01T07:00:00Z")
                    self.repeat(1, "2026-12-01T09:00:00Z")
                    with mock.patch.object(monitor, "now", return_value=CLOCK.replace(hour=hour)):
                        self.assertEqual(self.run_monitor(), 0, self.error)
                    self.assertEqual(self.stop_inputs(), inputs)
        # A stop after the deadline of attempt 2 verifies it.
        self.conclude(self.created_id, "success")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [])
        self.assertEqual(self.alert_states("stop-outstanding"), ["closed"])

    def test_every_attempt_of_a_start_keeps_its_deadline(self):
        # Attempt 1 is due at 11:30, also while attempt 2 runs, failed or never got a runner. CLOCK is 12:00.
        for conclusion, job in (("success", {}), ("failure", {}), (None, {}), ("cancelled", dict(runner_id=0, steps=[]))):
            with self.subTest(conclusion=conclusion):
                self.reset()
                self.runs.clear()
                self.failed_start(1, "2026-12-01T09:30:00Z")
                self.repeat(1, "2026-12-01T11:00:00Z", conclusion, **job)
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
                # That stop can be one for a session that attempt 2 opened later, so attempt 2 gets its own.
                self.conclude(self.created_id, "success")
                self.calls.clear()
                with mock.patch.object(monitor, "now", return_value=CLOCK + timedelta(hours=2)):
                    self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(len(self.stop_inputs()), int(conclusion in ("success", "failure")))
        with self.subTest("attempt 1 never got a runner"):
            self.reset()
            self.runs.clear()
            self.failed_start(1, "2026-12-01T09:30:00Z", "cancelled", runner_id=0, steps=[])
            self.repeat(1, "2026-12-01T11:00:00Z", runner_id=7)
            self.assertEqual(self.run_monitor(), 0, self.error)
            self.assertEqual(self.stop_inputs(), [])

    def test_copied_job_of_an_all_target_start_keeps_its_deadline(self):
        # "Re-run failed jobs" repeats b only. GitHub copies the job of a into attempt 2 with its old started_at.
        self.add_target_b()
        self.add_run(1, "ph-power.yml", title="ph-power all start", conclusion="success", created="2026-12-01T09:30:00Z")
        self.runs[0].update(run_attempt=2, run_started_at="2026-12-01T11:00:00Z")
        first, second = "2026-12-01T09:30:00Z", "2026-12-01T11:00:00Z"
        job = lambda target, attempt, conclusion, created, started: dict(name=f"target-{target} / host", status="completed", runner_id=7,
            run_attempt=attempt, conclusion=conclusion, created_at=created, started_at=started)
        self.run_jobs[1] = [job("a", 1, "success", first, first), job("b", 1, "failure", first, first),
                            job("a", 2, "success", second, first), job("b", 2, "success", second, second)]
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target=t, action="stop", session="1") for t in "ab"])
        # The copy is no new start of a: only b gets a second stop.
        for run in self.runs[1:]:self.conclude(run["id"], "success")
        self.calls.clear()
        with mock.patch.object(monitor, "now", return_value=CLOCK + timedelta(hours=2)):
            self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="b", action="stop", session="1")])

    def test_unreadable_earlier_attempts_keep_the_newest_deadline(self):
        self.failed_start(1, "2026-12-01T06:00:00Z")
        self.repeat(1, "2026-12-01T09:00:00Z")
        read = monitor.Monitor.read_jobs
        def refuse(instance, run_id, attempts="latest"):
            if attempts == "all":raise ValueError()
            return read(instance, run_id, attempts)
        with mock.patch.object(monitor.Monitor, "read_jobs", refuse):
            self.assertEqual(self.run_monitor(), 1)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
        self.assertIn("earlier attempts run-1: evidence unavailable", self.status_text)

    def test_session_stop_does_not_cover_a_cancelled_operator_stop(self):
        # A session stop can succeed and leave the host running, because its session is over or was never opened.
        self.add_run(1, "ph-power.yml", action="stop")
        self.add_run(2, "ph-power.yml", title="ph-power a stop session-7", conclusion="success", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop")])
        self.runs[2:] = []
        for number in (3, 4, 5):
            self.add_run(number, "ph-power.yml", action="stop", conclusion="failure", created="2026-12-01T09:30:00Z")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [])
        self.assertEqual(self.alert_states("stop-outstanding"), ["open"])

    def test_start_that_never_ran_dispatches_nothing(self):
        # GitHub reports runner_id 0 or null and no steps for a job that never got a runner.
        for conclusion, runner in (("cancelled", 0), ("cancelled", None), ("skipped", None), ("failure", 0)):
            with self.subTest(conclusion=conclusion, runner=runner):
                self.reset()
                self.runs.clear()
                self.failed_start(1, "2026-12-01T06:00:00Z", conclusion, runner_id=runner, steps=[])
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.stop_inputs(), [])
                self.assertEqual(self.alerts_of("stop-outstanding"), [])
                # It does not hide the start before it either.
                self.start_run(2, "2026-12-01T05:00:00Z")
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="2")])

    def test_failed_start_closes_no_alert_of_an_older_session(self):
        monitor.alerts.open_or_update("stop-outstanding", "a", "session-7", "stop-outstanding: a", "older")
        self.failed_start(8, "2026-12-01T11:00:00Z", runner_id=7)
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.alert_states("stop-outstanding"), ["open"])
        self.start_run(9, "2026-12-01T11:30:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.alert_states("stop-outstanding"), ["closed"])

    def test_later_start_retries_an_exhausted_session(self):
        # Review of issue 107: a later start gives an exhausted session new, bounded attempts,
        # and closes the alert of a session whose start left the runs window.
        self.start_run(1, "2026-12-01T06:00:00Z")
        for number in (2, 3, 4):
            self.add_run(number, "ph-power.yml", title="ph-power a stop session-1", conclusion="failure", created="2026-12-01T09:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertIn("failed 3 times", self.alerts_of("stop-outstanding")[0]["body"])
        monitor.alerts.open_or_update("stop-outstanding", "a", "session-7", "stop-outstanding: a", "older")
        monitor.alerts.open_or_update("stop-outstanding", "a", "ph-power.yml", "stop-outstanding: a", "unbound")
        monitor.alerts.open_or_update("stop-outstanding", "b", "session-7", "stop-outstanding: b", "other target")
        self.start_run(5, "2026-12-01T11:00:00Z")
        self.calls.clear()
        for attempt in (1, 2, 3):
            self.calls.clear()
            self.assertEqual(self.run_monitor(), 0, self.error)
            self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
            self.assertIn(f"attempt {attempt} of 3", self.alerts_of("stop-outstanding")[0]["body"])
            self.conclude(self.created_id, "failure")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        state = {i["body"].split("\n", 1)[0]: i["state"] for i in self.alerts_of("stop-outstanding")}
        self.assertEqual(state, {
            "<!-- sf-alert kind=stop-outstanding target=a key=session-1 -->": "open",
            "<!-- sf-alert kind=stop-outstanding target=a key=session-7 -->": "closed",
            "<!-- sf-alert kind=stop-outstanding target=a key=ph-power.yml -->": "open",
            "<!-- sf-alert kind=stop-outstanding target=b key=session-7 -->": "open"})

    def test_in_flight_vs_verified(self):
        self.start_run(1, "2026-12-01T08:00:00Z")
        run = self.add_run(2, "ph-power.yml", title="ph-power a stop session-1", state="queued", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertIn("a: session-1 stop in flight run-2", self.status_text)
        self.conclude(2, "failure")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(len(self.writes("/dispatches")), 1)
        self.assertEqual(self.alerts_of("stop-outstanding")[0]["state"], "open")
        self.conclude(self.created_id, "success")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertIn(f"a: session-1 stop verified run-{self.created_id}", self.status_text)
        self.assertEqual(self.alerts_of("stop-outstanding")[0]["state"], "closed")
        # A verified stop for another session never covers this one.
        self.reset()
        self.runs.clear()
        self.start_run(1, "2026-12-01T08:00:00Z")
        self.add_run(2, "ph-power.yml", title="ph-power a stop session-7", conclusion="success", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])

    def test_failed_stop_not_equivalent(self):
        # A cancelled operator stop is requested again until a stop succeeds, at most three failures.
        self.add_run(1, "ph-power.yml", action="stop")
        self.add_run(2, "ph-power.yml", action="stop", created="2026-12-01T09:30:00Z")
        self.add_run(3, "ph-power.yml", action="stop", conclusion="failure", created="2026-12-01T10:00:00Z")
        for conclusion in ("failure", "timed_out"):
            self.calls.clear()
            self.assertEqual(self.run_monitor(), 0, self.error)
            self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop")])
            self.conclude(self.created_id, conclusion)
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertIn("failed 3 times", self.alerts_of("stop-outstanding")[0]["body"])
        self.assertEqual(self.alert_states("stop-outstanding"), ["open"])
        self.add_run(4, "ph-power.yml", action="stop", conclusion="success", created="2026-12-01T12:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertEqual(self.alert_states("stop-outstanding"), ["closed"])

    def test_failed_stop_of_another_target_still_covers(self):
        self.add_target_b()
        self.add_run(1, "ph-power.yml", action="stop")
        self.add_run(2, "ph-power.yml", title="ph-power all stop", conclusion="failure", created="2026-12-01T10:00:00Z")
        self.run_jobs[2] = [dict(name=f"target-{t} / host", status="completed", conclusion=c) for t, c in (("a", "success"), ("b", "failure"))]
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])

    def test_run_of_a_fenced_target_is_no_run_of_an_active_one(self):
        # Issue 200: ph-power may stop a fenced target, which the monitor does not know. Here "old" is that target.
        start = "2026-12-01T01:00:00Z"
        for title in ("ph-power old stop", "ph-power all stop"):
            with self.subTest(title=title):
                self.reset()
                self.runs.clear()
                self.start_run(1, start)
                self.add_run(2, "ph-power.yml", "old", title=title, conclusion="success", created="2026-12-01T10:00:00Z")
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertNotIn("stop verified", self.status_text)
                self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")])
        # Its green stop does not cover a cancelled stop of the active target.
        self.reset()
        self.runs.clear()
        self.add_run(1, "ph-power.yml", action="stop")
        self.add_run(2, "ph-power.yml", "old", action="stop", conclusion="success", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop")])
        # Its cancelled stop does not stop the active target.
        self.reset()
        self.runs.clear()
        self.add_run(1, "ph-power.yml", "old", action="stop")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertEqual(self.alerts_of("host-run-cancelled"), [])

    def test_later_start_supersedes_a_cancelled_stop(self):
        # The retry of an old stop must not end the session of a start requested after it.
        self.add_run(1, "ph-power.yml", action="stop")
        self.add_run(2, "ph-power.yml", action="stop", conclusion="failure", created="2026-12-01T10:00:00Z")
        monitor.alerts.open_or_update("stop-outstanding", "a", "ph-power.yml", "stop-outstanding: a", "older")
        # The start can run for hours, and one that failed can leave the VM running.
        for state, conclusion, alert in (("queued", None, "open"), ("in_progress", None, "open"), ("completed", "failure", "open"),
                                         ("completed", "cancelled", "open"), ("completed", "success", "closed")):
            with self.subTest(state=state, conclusion=conclusion):
                self.runs[2:] = []
                self.add_run(3, "ph-power.yml", action="start", state=state, conclusion=conclusion, created="2026-12-01T11:55:00Z")
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.writes("/dispatches"), [])
                self.assertEqual(self.alert_states("stop-outstanding"), [alert])
                self.assertEqual("a later start is in flight" in self.status_text, state != "completed")
        # A stop requested after the failed start is asked for again.
        self.runs[2:] = []
        self.add_run(3, "ph-power.yml", action="start", conclusion="failure", created="2026-12-01T10:30:00Z")
        self.add_run(4, "ph-power.yml", action="stop", created="2026-12-01T11:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop")])

    def test_failed_start_opens_the_alert(self):
        self.add_run(1, "ph-power.yml", action="stop")
        self.add_run(2, "ph-power.yml", action="start", conclusion="failure", created="2026-12-01T11:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertIn("host may be running", self.alerts_of("stop-outstanding")[0]["body"])

    def test_start_seen_only_in_the_fresh_listing_holds_the_stop(self):
        fresh_runs = monitor.Monitor.fresh_runs
        for state, conclusion in (("in_progress", None), ("completed", "failure"), ("completed", "success")):
            with self.subTest(state=state, conclusion=conclusion):
                self.reset()
                self.runs.clear()
                self.add_run(1, "ph-power.yml", action="stop")
                def arrive(instance):
                    self.add_run(2, "ph-power.yml", action="start", state=state, conclusion=conclusion, created="2026-12-01T11:59:00Z")
                    return fresh_runs(instance)
                with mock.patch.object(monitor.Monitor, "fresh_runs", arrive):
                    self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(len(self.runs), 2)
                self.assertEqual(self.writes("/dispatches"), [])

    def test_new_cancelled_stop_gets_new_attempts(self):
        self.add_run(1, "ph-power.yml", action="stop", created="2026-12-01T01:00:00Z")
        for number in (2, 3, 4):
            self.add_run(number, "ph-power.yml", action="stop", conclusion="failure", created=f"2026-12-01T0{number}:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertIn("failed 3 times", self.alerts_of("stop-outstanding")[0]["body"])
        self.add_run(5, "ph-power.yml", action="stop", created="2026-12-01T11:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop")])
        self.assertEqual(self.alert_states("stop-outstanding"), ["closed"])

    def test_scheduled_stop_after_all_target_start(self):
        self.add_target_b()
        for state, conclusion in (("completed", "success"), ("completed", "failure"), ("in_progress", None)):
            with self.subTest(state=state, conclusion=conclusion):
                self.reset()
                self.runs.clear()
                self.add_run(1, "ph-power.yml", title="ph-power all start", state=state, conclusion=conclusion, created="2026-12-01T08:00:00Z")
                self.run_jobs[1] = [dict(name="target-a / host", status="completed", conclusion="success", created_at="2026-12-01T08:00:00Z"),
                                    dict(name="target-b / host", status=state, conclusion=conclusion and "failure", created_at="2026-12-01T08:00:00Z")]
                self.assertEqual(self.run_monitor(), 0, self.error)
                # The host job of b ran and failed, so it can have booted its VM too.
                self.assertEqual(self.stop_inputs(), [dict(target=t, action="stop", session="1") for t in ("ab" if conclusion else "a")])
        # A job of a target that is no longer active starts no session for the active ones.
        self.reset()
        self.runs.clear()
        self.add_run(1, "ph-power.yml", "old", title="ph-power all start", conclusion="success", created="2026-12-01T08:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])

    def test_operator_stop_counts_only_when_successful(self):
        cases = (("success", "2026-12-01T10:00:00Z", 0), ("success", "2026-12-01T07:00:00Z", 1),
                 ("failure", "2026-12-01T10:00:00Z", 1), ("startup_failure", "2026-12-01T10:00:00Z", 1))
        for conclusion, created, dispatched in cases:
            with self.subTest(conclusion=conclusion, created=created):
                self.reset()
                self.runs.clear()
                self.start_run(1, "2026-12-01T08:00:00Z")
                self.add_run(2, "ph-power.yml", action="stop", conclusion=conclusion, created=created)
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop", session="1")] * dispatched)
        # Operator failures never use the session's attempts.
        self.reset()
        self.runs.clear()
        self.start_run(1, "2026-12-01T08:00:00Z")
        for number in (2, 3, 4):
            self.add_run(number, "ph-power.yml", action="stop", conclusion="failure", created="2026-12-01T10:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertIn("attempt 1 of 3", self.alerts_of("stop-outstanding")[0]["body"])

    def test_legacy_power_caller_dispatches_unbound(self):
        legacy = canonical("ph-power.yml").replace(callers.header("ph-power.yml"), callers.header("ph-power.yml", legacy=True))
        self.assertFalse(callers.binds_session(legacy))
        self.put(BASE, ".github/workflows/ph-power.yml", legacy)
        # Its stop ends whatever runs, so a later start that is not due keeps it from an earlier session.
        self.start_run(1, "2026-12-01T06:00:00Z")
        self.start_run(2, "2026-12-01T11:00:00Z")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.runs.clear()
        self.start_run(1, "2026-12-01T08:00:00Z")
        # A failed start gets no unbound stop, and it does not postpone the stop of the successful one.
        self.failed_start(2, "2026-12-01T11:00:00Z", runner_id=7)
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop")])
        self.assertIn("ph-power caller predates session binding", self.status_text)
        self.assertIn("write mode: active", self.status_text)
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        # In legacy mode an unbound stop failure uses one of the attempts.
        for _ in range(2):
            self.conclude(self.created_id, "failure")
            self.calls.clear()
            self.assertEqual(self.run_monitor(), 0, self.error)
            self.assertEqual(self.stop_inputs(), [dict(target="a", action="stop")])
        self.conclude(self.created_id, "failure")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.writes("/dispatches"), [])
        self.assertIn("failed 3 times", self.alerts_of("stop-outstanding")[0]["body"])

    def test_in_progress_never_cancelled(self):
        self.add_run(1, state="pending")
        self.add_run(2, "ph-deploy.yml", state="in_progress", job_id="deploy")
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.writes("/cancel"), [])

    def test_refused_cancel_alerts(self):
        self.add_run(1, state="pending")
        self.add_run(2, "ph-deploy.yml", state="waiting", job_id="deploy")
        self.overrides["/repos/example-org/example-instance/actions/runs/2/cancel"] = (409, {})
        self.assertEqual(self.run_monitor(), 1)
        self.assertIn("cancel refused: 409", self.alerts_of("approval-hold-cancelled")[0]["body"])

    def test_reaper_measures_job_wait(self):
        self.add_run(1, state="pending")
        self.add_run(2, "ph-deploy.yml", state="waiting", job_id="deploy", created="2026-12-01T01:00:00Z", job_created="2026-12-01T11:45:00Z")
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.writes("/cancel"), [])
        self.run_jobs[2][0].pop("created_at")
        self.calls.clear()
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.writes("/cancel"), [])
        self.assertIn("waiting job created_at unavailable", self.status_text)
        self.run_jobs[2][0]["status"] = "in_progress"
        self.assertEqual(self.run_monitor(), 0)
        self.assertIn("no waiting expected job", self.status_text)

    def test_overlapping_monitors_dispatch_once(self):
        self.add_run(1)
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(len(self.writes("/dispatches")), 1)
        check_shape(self, "ph-host-monitor.yml", "monitor", 30)

    def test_sha_gate(self):
        for sha, repository in ((NEW, callers.SOURCE), (PIN, "example-org/example-instance")):
            with self.subTest(sha=sha, repository=repository):
                self.reset()
                self.runs.clear()
                self.job_context(sha=sha, repository=repository)
                self.add_run(1)
                self.add_run(2, "ph-deploy.yml", state="waiting", job_id="deploy")
                self.add_run(3, "ph-power.yml", action="stop", state="pending")
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.writes("/cancel") + self.writes("/dispatches"), [])
                self.assertTrue(self.alerts_of("monitor-report-only"))
                self.assertTrue(self.alerts_of("host-run-cancelled"))
                self.assertIn("report-only", self.status_text)

    def test_reaper_works_while_release_deploy_waits(self):
        for job, sha in (("deploy", PIN), ("host", PIN), ("deploy", NEW)):
            with self.subTest(job=job, sha=sha):
                self.reset()
                self.runs.clear()
                self.job_context(sha=sha)
                self.add_run(1, "ph-deploy.yml", state="waiting", job_id=job, event="push")
                self.add_run(2, "ph-power.yml", action="stop", state="pending")
                self.assertEqual(self.run_monitor(), 0)
                self.assertEqual(len(self.writes("/cancel")), int(sha == PIN))
                self.assertEqual(bool(self.alerts_of("monitor-report-only")), sha != PIN)

    def test_monitor_endpoints_static(self):
        for module in (monitor,):
            tree = ast.parse(Path(module.__file__).read_text())
            posts = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "github" and len(n.args) > 1]
            self.assertEqual(len(posts), 2)
            self.assertTrue(all(isinstance(n.args[1], ast.Constant) and n.args[1].value == "POST" for n in posts))
        from sfwf import squat
        for module in (monitor, squat):
            tree = ast.parse(Path(module.__file__).read_text())
            for constant in [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]:
                with self.subTest(module=module.__name__, constant=constant):
                    self.assertFalse(any(token in constant for token in ("force-cancel", "rerun", "disable", "enable", "logs", "artifacts", "DELETE", "PATCH", "PUT")))
                    self.assertNotIn("pull" + "s", constant)
        self.assertEqual(self.run_monitor(), 0)
        self.assertFalse(any("/logs" in p or "/artifacts" in p for _, p, _, _ in self.calls))

    def test_squat_detection(self):
        for label, data, default, accepted, compare in squat_cases():
            with self.subTest(case=label):
                self.reset()
                self.runs.clear()
                self.compare_status = compare
                basename = "ph-ops.yml" if label.startswith("ops") else "claude.yml" if label == "identical" else "ph-plan.yml"
                path = ".github/workflows/" + basename
                if default is None:
                    # A new canonical ops caller can be accepted by shape, but
                    # the monitor separately refuses paths absent on main.
                    self.put(BASE, path, canonical(basename) if basename in callers.CALLERS else plain())
                else:self.put(BASE, path, default)
                self.put(HEAD, path, data)
                self.add_run(1, basename, state="queued", branch="feature")
                self.assertEqual(self.run_monitor(), 0, self.error)
                expected = accepted
                if label == "unreadable-base":expected = False
                if label == "unreadable-base":
                    # Head comparison is a shape check; a default data read is
                    # explicitly refused without removing its tree entry.
                    blob = self.files[BASE][path]
                    import hashlib
                    self.overrides["/repos/example-org/example-instance/git/blobs/" + hashlib.sha1(blob).hexdigest()] = (500, {})
                    self.reset()
                    self.run_monitor()
                    self.overrides.clear()
                self.assertEqual(bool(self.alerts_of("group-squat-suspect")), not expected)
                self.assertEqual(self.writes("/cancel") + self.writes("/dispatches"), [])
        self.reset()
        self.runs.clear()
        self.files[BASE].pop(".github/workflows/ph-selftest.yml", None)
        self.add_run(1, "ph-selftest.yml", state="queued")
        self.add_run(2, "ph-plan.yml", state="queued", event="dynamic")
        self.runs[-1]["path"] = "dynamic/fixture"
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(len(self.alerts_of("group-squat-suspect")), 1)
        self.assertIn("dynamic runs: 1", self.status_text)
        self.assertFalse(any("/logs" in p or "/artifacts" in p for _, p, _, _ in self.calls))

    def test_ignored_run_shapes(self):
        for change in (dict(head_branch="feature"), dict(event="pull_request"), dict(path="unexpected.yml")):
            with self.subTest(change=change):
                self.reset()
                self.runs.clear()
                run = self.add_run(1)
                run.update(change)
                self.assertEqual(self.run_monitor(), 0)
                self.assertEqual(self.writes("/dispatches"), [])
                # Only runs of the hosted workflows are counted.
                self.assertIn(f"a: accepted 0, ignored {int('path' not in change)}, pending 0", self.status_text)

    def test_squat_read_errors(self):
        path = ".github/workflows/ph-plan.yml"
        self.put(BASE, path, plain())
        self.put(HEAD, path, plain(sha=NEW))
        for failure in ("compare", "fork-head", "truncated-tree"):
            with self.subTest(failure=failure):
                self.reset()
                self.runs.clear()
                self.overrides.clear()
                run = self.add_run(1, "ph-plan.yml", state="queued", branch="feature")
                if failure == "compare":
                    self.overrides["/repos/" + callers.SOURCE + "/compare/" + NEW + "...main"] = (500, {})
                elif failure == "fork-head":
                    run["head_sha"] = "f" * 40
                else:
                    self.overrides["/repos/example-org/example-instance/git/trees/" + BASE] = (200, dict(truncated=True, tree=[]))
                self.assertEqual(self.run_monitor(), 1 if failure == "truncated-tree" else 0, self.error)
                self.assertTrue(self.alerts_of("group-squat-suspect"))
                self.assertEqual(self.writes("/cancel") + self.writes("/dispatches"), [])
                if failure == "compare":
                    self.assertTrue(any("/compare/" + NEW + "...main" in p for _, p, _, _ in self.calls))

    def test_integrity_duty(self):
        self.put(BASE, ".github/CODEOWNERS", gate.CARVE_OUT_LINE + "\n")
        self.overrides["/repos/example-org/example-instance/rules/branches/main"] = (200, [])
        for conclusion in ("failure", "success", "skipped", "cancelled", None, "missing", "present-status", "unreadable", "moving-ref", "status-error"):
            with self.subTest(conclusion=conclusion):
                self.reset()
                self.run_jobs[999] = [] if conclusion == "missing" else [dict(name="run / latch", status="in_progress" if conclusion is None else "completed", conclusion="failure" if conclusion in ("present-status", "unreadable", "moving-ref", "status-error") else conclusion)]
                statuses = "/repos/example-org/example-instance/commits/" + BASE + "/statuses"
                self.overrides[statuses] = (200, [dict(context=gate.LATCH_CONTEXT, state="failure")]) if conclusion == "present-status" else (500, {}) if conclusion == "status-error" else (200, [])
                if conclusion in ("unreadable", "moving-ref"):
                    self.overrides["/repos/example-org/example-instance/rules/branches/main"] = (500, {}) if conclusion == "unreadable" else (200, [dict(type="workflows", ruleset_source_type="Organization", ruleset_id=1, parameters=dict(workflows=[dict(path=gate.GATE_PATH, ref="main", sha=PIN, repository_id=1)]))])
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertTrue(self.alerts_of("merge-gate-missing"))
                self.assertEqual(self.alerts_of("merge-gate-missing")[0]["state"], "open")
                # A rule on a movable ref is positive evidence, so the latch job had a status to write.
                self.assertEqual(bool(self.alerts_of("latch-write-failed")), conclusion in ("failure", "moving-ref"))
                if conclusion in ("unreadable", "status-error"):
                    self.assertIn("latch evidence unavailable: runner or evidence error", self.status_text)
                if conclusion is None:self.assertEqual(self.sleep.call_count, 4)
                self.sleep.reset_mock()
                self.overrides["/repos/example-org/example-instance/rules/branches/main"] = (200, [])
        self.alerts_of("merge-gate-missing")[0]["body"] += "\noperator injected display"
        self.run_monitor()
        self.assertNotIn("operator injected display", self.alerts_of("merge-gate-missing")[0]["body"])

    def open_gate_alert(self):
        self.put(BASE, ".github/CODEOWNERS", gate.CARVE_OUT_LINE + "\n")
        self.overrides["/repos/example-org/example-instance/rules/branches/main"] = (200, [])
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertEqual(self.alerts_of("merge-gate-missing")[0]["state"], "open")
        self.put(BASE, ".github/CODEOWNERS", "* owner\n")
        self.overrides.clear()

    def test_gate_alert_closes_when_logins_work_again(self):
        self.open_gate_alert()
        statuses = "/repos/example-org/example-instance/commits/" + BASE + "/statuses"
        receipt = self.files[BASE].pop("config/receipts/rulesets.json")
        clearance = os.environ["SF_GATE_CLEARANCE"]
        # Closed window, but a login still refuses: the alert stays.
        for reason in ("receipt absent", "receipt malformed", "latched", "status unreadable", "no clearance"):
            with self.subTest(reason=reason):
                self.overrides.clear()
                self.files[BASE]["config/receipts/rulesets.json"] = receipt
                os.environ["SF_GATE_CLEARANCE"] = clearance
                if reason == "receipt absent":self.files[BASE].pop("config/receipts/rulesets.json")
                elif reason == "receipt malformed":self.put(BASE, "config/receipts/rulesets.json", "{")
                elif reason == "latched":self.overrides[statuses] = (200, [dict(context=gate.LATCH_CONTEXT, state="failure")])
                elif reason == "status unreadable":self.overrides[statuses] = (500, {})
                else:os.environ["SF_GATE_CLEARANCE"] = ""
                self.assertEqual(self.run_monitor(), 0, self.error)
                self.assertEqual(self.alerts_of("merge-gate-missing")[0]["state"], "open")
                self.assertIn("logins still refuse merge-gate-missing", self.status_text)
        os.environ["SF_GATE_CLEARANCE"] = clearance
        self.assertEqual(self.run_monitor(), 0, self.error)
        alert, = self.alerts_of("merge-gate-missing")
        self.assertEqual(alert["state"], "closed")
        self.assertIn("gate-clear", alert["body"])
        # Closing replaces the text that named the commits of the open window.
        self.assertIn("edit history", alert["body"])

    def test_green_and_silent_until_the_ops_handoff(self):
        """Steps A3 to B6: no target first, then a target without ops callers."""
        self.unseen = {"config/targets", *(".github/workflows/" + caller for caller in callers.CALLERS)}
        for caller in callers.CALLERS:self.files[BASE].pop(".github/workflows/" + caller)
        value = self.value("config/instance.tfvars.json")
        target = self.files[BASE].pop("config/targets/a.json")
        self.put(BASE, "config/instance.tfvars.json", {key: item for key, item in value.items() if key != "targets"})
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertIn("no target on main yet", self.status_text)
        self.assertEqual([issue["title"] for issue in self.issues], ["Status"])
        self.put(BASE, "config/instance.tfvars.json", dict(value, workflow_refs={"plan": {"phPlanR1": "ref"}}))
        self.files[BASE]["config/targets/a.json"] = target
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertIn("main has no ops callers yet", self.status_text)
        self.assertNotIn("no target on main yet", self.status_text)
        self.assertEqual([issue["title"] for issue in self.issues], ["Status"])
        # The other duties run, and nothing is written to Actions.
        self.add_run(1, "ph-deploy.yml", job_id="deploy")
        self.assertEqual(self.run_monitor(), 0, self.error)
        self.assertTrue(self.alerts_of("host-run-cancelled"))
        self.assertEqual(self.writes("/dispatches") + self.writes("/cancel"), [])

    def test_removed_ops_callers_or_targets_never_look_like_a_first_install(self):
        """One pull request can remove the callers, their refs and the targets, but not their commits on main."""
        paths = {".github/workflows/" + caller for caller in callers.CALLERS}
        for path in paths:self.files[BASE].pop(path)
        self.assertEqual(self.value("config/instance.tfvars.json")["workflow_refs"], {})
        commits = "/repos/example-org/example-instance/commits"
        for label, unseen in [("all existed", set()), ("history unreadable", paths)] + [(path, paths - {path}) for path in sorted(paths)]:
            with self.subTest(case=label):
                self.reset()
                self.unseen = unseen
                self.overrides = {commits: (500, {})} if label == "history unreadable" else {}
                self.assertEqual(self.run_monitor(), 1)
                self.assertIn("caller ph-power.yml: evidence unavailable", self.status_text)
                self.assertNotIn("no ops callers yet", self.status_text)
        self.overrides = {}
        self.files[BASE].pop("config/targets/a.json")
        self.put(BASE, "config/instance.tfvars.json", {"workflow_refs": {}})
        self.unseen = paths
        self.reset()
        self.assertEqual(self.run_cli("monitor"), 1)
        self.assertEqual(self.issues, [])

    def test_missing_ops_callers_fail_after_the_handoff(self):
        saved = {caller: self.files[BASE].pop(".github/workflows/" + caller) for caller in callers.CALLERS}
        value = self.value("config/instance.tfvars.json")
        for label, refs, kept in (("trusted ops refs", {"ops": {"phOpsR1": "ref"}}, None), ("malformed refs", [], None), ("one caller left", {}, "ph-ops.yml")):
            with self.subTest(case=label):
                self.reset()
                self.put(BASE, "config/instance.tfvars.json", dict(value, workflow_refs=refs))
                if kept:self.files[BASE][".github/workflows/" + kept] = saved[kept]
                self.assertEqual(self.run_monitor(), 1)
                self.assertIn("caller ph-power.yml: evidence unavailable", self.status_text)
                # The caller that is left names this release, so the monitor may still write.
                self.assertEqual(bool(self.alerts_of("monitor-report-only")), kept is None)

    def test_settings_validation_and_independent_duties(self):
        self.add_run(1, state="pending")
        self.add_run(2, "ph-deploy.yml", state="waiting", job_id="deploy")
        value = self.value("config/instance.tfvars.json")
        value["approval_hold_minutes"] = 10
        self.put(BASE, "config/instance.tfvars.json", value)
        self.assertEqual(self.run_monitor(), 0)
        self.assertIn("no reaping", self.status_text)
        self.assertEqual(self.writes("/cancel"), [])
        self.calls.clear()
        value["approval_hold_minutes"] = 60
        self.put(BASE, "config/instance.tfvars.json", value)
        with mock.patch.object(monitor.Monitor, "cancellations", side_effect=ValueError("fixture")):
            self.assertEqual(self.run_monitor(), 1)
        self.assertEqual(len(self.writes("/cancel")), 1)
        self.assertIn("merge gate window closed", self.status_text)

    def test_failed_status_update_is_reported(self):
        with mock.patch.object(status, "update", side_effect=ValueError("fixture")):
            self.assertEqual(self.run_cli("monitor"), 1)
        self.assertIn("status update", self.error)
