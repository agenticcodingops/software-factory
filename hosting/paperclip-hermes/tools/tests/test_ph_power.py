"""Power event policy, one SHA decision, ordering and shared safe stop."""

import contextlib
from datetime import timedelta
import json
import os
import unittest
from unittest import mock

from test_ph_ops import Fixture, RESOURCE
from sfwf import azure, config, context, ops, opscheck, runcmd


class PowerTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.setup_fixture()

    def power(self):
        try:
            return ops.power("primary",sleep=self.sleep)
        except context.WorkflowError as exc:
            if exc.outcome != "ops-failed":
                raise
            return None

    def action(self, value, session=None):
        inputs = {"action": value}
        if session is not None:
            inputs["session"] = session
        self.event.write_bytes(json.dumps({"inputs":inputs,"repository":{"default_branch":"main"}}).encode())

    def start_receipt(self, op, started, due):
        return ("start-"+op+".json", dict(target="primary", vm_id=RESOURCE, started_at=started.isoformat(), stop_due_at=due.isoformat()))

    def stop_receipt(self, op, stopped):
        return ("stop-"+op+".json", dict(target="primary", vm_id=RESOURCE, stop_operation_id=op, initialized=True, stopped_at=stopped.isoformat()))

    def test_start_order(self):
        self.power_state="deallocated"
        real_decide=opscheck.decide;real_host=ops.host_state;real_remint=ops.remint
        def decide(*a,**k):self.log.append(("decide",));return real_decide(*a,**k)
        def host(*a,**k):self.log.append(("host_state",));return real_host(*a,**k)
        def remint(*a,**k):self.log.append(("remint",));return real_remint(*a,**k)
        with mock.patch.object(opscheck,"decide",side_effect=decide) as decision, mock.patch.object(ops,"host_state",side_effect=host),mock.patch.object(ops,"remint",side_effect=remint),mock.patch.object(ops,"host_initialized",wraps=ops.host_initialized) as initialized:
            self.power();decision.assert_called_once();self.assertTrue(initialized.called)
        names=[v[0] for v in self.log if v[0] not in ("resolve","alert")]
        expected=["vm_show","decide","power_state","start","power_state","write","power_state","kit_status","health","host_state","construct","command","remint"]
        self.assertEqual(names[:len(expected)],expected)
        commands=self.commands()
        self.assertEqual(commands[0][1],["sfctl","start-services"])
        self.assertEqual(commands[1][1],["sfctl","set-backup-credential"])
        self.assertEqual(commands[2][1],["backup.sh","--reason","nightly","--target","primary","--vm-id",RESOURCE])
        self.assertEqual(names[-2:], ["health","status"])
        started=next(v for n,v in self.writes if "/start-" in n)
        self.assertEqual(started["vm_id"],RESOURCE)
        self.assertEqual(ops.timeguard.instant(started["stop_due_at"])-ops.timeguard.instant(started["started_at"]),timedelta(hours=12))

    def test_start_of_a_running_vm_keeps_its_runtime_clock(self):
        started = self.now - timedelta(hours=9)
        old = self.start_receipt("80-1", started, started + timedelta(hours=10))
        ended = self.start_receipt("70-1", started - timedelta(hours=9), started + timedelta(hours=1))
        stopped = self.stop_receipt("75-1", started - timedelta(hours=1))
        arm = self.now - timedelta(hours=3)
        # The receipt repeats the running session's clock, also when ARM shows a later restart outside ph-power.
        cases = (("session receipt", [ended, stopped, old], arm, (started, started + timedelta(hours=10))),
                 ("session receipt, no ARM time", [ended, stopped, old], None, (started, started + timedelta(hours=10))),
                 ("ARM start only", [ended, stopped], arm, (arm, arm + timedelta(hours=12))),
                 ("no clock evidence", [ended, stopped], None, None))
        for name, records, observed, clock in cases:
            unavailable = context.WorkflowError("azure-error")
            with self.subTest(name), mock.patch.object(azure, "start_time", side_effect=[observed] * 9 if observed else unavailable):
                self.writes.clear()
                self.power_state, self.records = "running", list(records)
                begun = ops.timeguard.instant(self.now)
                self.power()
                receipt, = [value for blob, value in self.writes if "/start-" in blob]
                begin, due = (ops.timeguard.instant(receipt[key]) for key in ("started_at", "stop_due_at"))
                if clock is None:
                    self.assertGreaterEqual(begin, begun)
                    self.assertEqual(due - begin, timedelta(hours=12))
                else:
                    self.assertEqual((begin, due), tuple(ops.timeguard.instant(value) for value in clock))
                    self.assertIn("its runtime clock is unchanged", self.status_text())

    def test_start_with_unknown_power_state_keeps_the_open_session(self):
        begin, due = self.now - timedelta(hours=11, minutes=50), self.now + timedelta(minutes=10)
        for case in ("open session", "session ended", "power state absent"):
            with self.subTest(case):
                self.writes.clear();self.log.clear()
                self.records = [self.start_receipt("90-1", begin, due)]
                if case == "session ended":
                    self.records.append(self.stop_receipt("95-1", self.now - timedelta(hours=1)))
                first = [None] if case == "power state absent" else [RuntimeError()]
                with (mock.patch.object(azure, "power_state", side_effect=first + ["running"] * 9),
                      mock.patch.object(azure, "start_time", side_effect=context.WorkflowError("invalid-state"))):
                    self.assertIsNotNone(self.power())
                receipt, = [value for blob, value in self.writes if "/start-" in blob]
                clock = tuple(ops.timeguard.instant(receipt[key]) for key in ("started_at", "stop_due_at"))
                if case == "session ended":
                    self.assertEqual(clock[1] - clock[0], timedelta(hours=12))
                    self.assertGreater(clock[0], due - timedelta(hours=1))
                else:
                    self.assertEqual(clock, (ops.timeguard.instant(begin), ops.timeguard.instant(due)))
                    self.assertIn("the open session's runtime clock is unchanged", self.status_text())

    def test_start_with_unreadable_receipts_supersedes_no_session(self):
        old = self.start_receipt("80-1", self.now - timedelta(hours=9), self.now + timedelta(hours=3))
        for case, records in (("start", [("start-90-1.json", {})]), ("stop", [old, ("stop-90-1.json", {})]), ("listing", None)):
            for before in ("running", RuntimeError()):
                with self.subTest(case=case, before=before):
                    self.writes.clear();self.log.clear()
                    self.records = list(records or [])
                    reads = mock.patch.object(ops, "read_receipts", side_effect=RuntimeError) if records is None else contextlib.nullcontext()
                    with reads, mock.patch.object(azure, "power_state", side_effect=[before] + ["running"] * 9):
                        self.assertIsNone(self.power())
                    self.assertIn(("start",), self.log)
                    self.assertFalse([blob for blob, _ in self.writes if "/start-" in blob])
                    self.assertIn("an earlier scheduled stop stays in force", self.status_text())
        with self.subTest("a stopped VM starts a new clock"):
            self.writes.clear();self.log.clear()
            self.records, self.power_state = [("start-90-1.json", {})], "deallocated"
            self.power()
            self.assertEqual(len([blob for blob, _ in self.writes if "/start-" in blob]), 1)
        with self.subTest("a receipt of another VM resource"):
            self.writes.clear();self.log.clear()
            other = dict(old[1], vm_id=RESOURCE + "2")
            self.records, self.power_state = [("start-90-1.json", other)], "running"
            self.power()
            self.assertEqual(len([blob for blob, _ in self.writes if "/start-" in blob]), 1)

    def test_start_of_a_rebuilt_vm_ignores_the_earlier_vm(self):
        # A park writes no stop receipt, and the rebuilt VM has the same ARM resource ID.
        self.vm["timeCreated"] = (self.now - timedelta(hours=1)).isoformat()
        self.started = self.now - timedelta(minutes=50)
        self.kit["last-backup"]["completed_at"] = (self.now - timedelta(minutes=30)).isoformat()
        self.records = [self.start_receipt("80-1", self.now - timedelta(hours=26), self.now - timedelta(hours=14))]
        for observed in (self.started, None):
            with self.subTest(observed=observed):
                self.writes.clear()
                begun = self.now
                with mock.patch.object(azure, "start_time", side_effect=[observed] * 9 if observed else context.WorkflowError("invalid-state")):
                    self.assertIsNotNone(self.power())
                receipt, = [value for blob, value in self.writes if "/start-" in blob]
                begin, due = (ops.timeguard.instant(receipt[key]) for key in ("started_at", "stop_due_at"))
                self.assertEqual(due - begin, timedelta(hours=12))
                self.assertGreaterEqual(begin, ops.timeguard.instant(observed or begun))
                self.records = self.records[:1]

    def test_refuse_start_and_stop(self):
        self.sha="b"*40
        self.assertIsNone(self.power());self.assertNotIn(("start",),self.log)
        self.action("stop");self.power()
        self.assertIn(("deallocate",),self.log);self.assertFalse(self.commands())

    def test_stop_path(self):
        self.action("stop");self.power()
        self.assertEqual(self.commands()[0][1][:3],["backup.sh","--reason","pre-stop"])
        self.assertIn(("deallocate",),self.log)

    def test_failed_catch_up_backup(self):
        self.fail_command="backup.sh"
        self.assertIsNone(self.power())
        self.assertIn("backup-failed",self.status_text())

    def test_failed_service_start_fails_the_run(self):
        self.fail_command="start-services"
        self.assertIsNone(self.power())
        self.assertIn("host services: failed",self.status_text())
        self.assertIn("rollback-failed",self.alert_kinds())  # the kit's ops-alert
        self.assertEqual(self.commands()[-1][1][0],"backup.sh")

    def test_uninitialized_start_and_stop(self):
        self.vm["timeCreated"]=(self.now-timedelta(minutes=30)).isoformat()
        self.kit["last-backup"]["completed_at"]=(self.now-timedelta(days=1)).isoformat()
        with mock.patch.object(ops,"host_initialized",wraps=ops.host_initialized) as initialized:
            self.power();self.assertTrue(initialized.called)
            self.action("stop");self.power()
        self.assertFalse(self.commands());self.assertIn(("deallocate",),self.log)

    def test_action_from_dispatch_only(self):
        for action in ("", "restart", True, None):
            with self.subTest(action=action):
                self.action(action)
                with self.assertRaises(context.WorkflowError) as failure:self.power()
                self.assertEqual(failure.exception.outcome,"invalid-request")
        self.action("start")
        with mock.patch.dict(os.environ,GITHUB_EVENT_NAME="schedule"):
            with self.assertRaises(context.WorkflowError):ops.power("primary")
        with mock.patch.object(azure,"vm_show",return_value=None):
            with self.assertRaises(context.WorkflowError) as failure:ops.power("primary")
            self.assertEqual(failure.exception.outcome,"invalid-request")

    def test_start_refuses_a_target_that_main_calls_fenced_now(self):
        for power_state in ("deallocated", "running"):
            with self.subTest(power_state), mock.patch.object(config, "status_on_main", return_value="fenced"):
                self.power_state = power_state
                self.log.clear()
                with self.assertRaisesRegex(context.WorkflowError, "target-fenced"):
                    ops.power("primary", sleep=self.sleep)
                self.assertNotIn(("start",), self.log)
                self.assertFalse(self.commands())

    def test_stop_works_for_a_fenced_target(self):
        self.action("stop")
        with mock.patch.object(config, "status_on_main", return_value="fenced"), mock.patch.object(config, "target", return_value={"status": "fenced"}):
            self.assertIsNotNone(self.power())
        self.assertEqual(self.power_state, "deallocated")

    def test_restored_catch_up_without_canary(self):
        self.kit={"last-op":{"operation":"restore","phase":"complete","completed_at":self.now.isoformat()}}
        self.power()
        self.assertFalse(self.commands()[1][2]["canary"])
        self.assertEqual(self.commands()[2][1][2],"nightly")

    def test_recovery_start_is_outside_the_command_vocabulary(self):
        self.sha="b"*40
        self.vm["tags"].update({"sf-recovery-sha":self.sha,"sf-recovery-until":(self.now+timedelta(hours=1)).isoformat()})
        self.assertIsNone(self.power())
        self.assertNotIn(("start",),self.log)
        self.assertFalse(self.commands())
        self.assertIn("start: refused: command outside the authorized mode; the handoff after an upgrade is not complete: finish it (docs/operator/upgrade.md, step 6)",self.status_text())


    def test_r3_post_start_failures_keep_backup_and_status(self):
        for case in ("setting", "receipt", "power"):
            with self.subTest(case=case):
                self.log.clear();self.writes.clear();self.records.clear();self.power_state="deallocated"
                self.values["daily_run_hours"]="12" if case=="setting" else 12
                with mock.patch.object(azure,"blob_write",side_effect=RuntimeError if case=="receipt" else self.write), mock.patch.object(azure,"power_state",side_effect=[RuntimeError(),"running","running"] if case=="power" else lambda t:self.power_state):
                    self.power()
                self.assertTrue(self.status_text())
                self.assertTrue(any(v[1][0]=="backup.sh" for v in self.commands()))
                if case=="setting":
                    receipt=next(v for n,v in self.writes if "/start-" in n)
                    self.assertEqual(ops.timeguard.instant(receipt["stop_due_at"])-ops.timeguard.instant(receipt["started_at"]),timedelta(hours=14))

    def test_r3_already_deallocated_stop_has_no_receipt(self):
        self.action("stop");self.power_state="deallocated"
        self.power()
        self.assertNotIn(("deallocate",),self.log)
        self.assertFalse(self.writes)
        self.assertNotIn("dead-man",self.alert_kinds())
        self.assertIn("already deallocated",self.status_text())


class SessionStopTests(Fixture, unittest.TestCase):
    """Issue 107: an automatic stop names its session; ph-power rechecks it inside the host group."""

    setUp = PowerTests.setUp
    power = PowerTests.power
    action = PowerTests.action
    start_receipt = PowerTests.start_receipt
    stop_receipt = PowerTests.stop_receipt

    def test_session_stop_superseded_by_newer_start(self):
        # Session 100 was due, a stop ended it, and session 200 now runs (not due).
        # The queued stop for session 100 executes only after session 200 started.
        old = self.start_receipt("100-1", self.now-timedelta(hours=20), self.now-timedelta(hours=8))
        for case in ("stop-receipt", "stop-only", "newer-start"):
            with self.subTest(case=case):
                self.log.clear();self.writes.clear();self.power_state="running"
                self.started=self.now-timedelta(hours=2)
                newer=self.start_receipt("200-1", self.started, self.now+timedelta(hours=10))
                stopped=self.stop_receipt("150-1", self.now-timedelta(hours=6))
                self.records={"stop-receipt":[old, stopped, newer], "stop-only":[old, stopped],
                              # Another ph-power session's receipt follows it, with no stop receipt.
                              "newer-start":[old, newer]}[case]
                self.action("stop", "100")
                self.assertIsNotNone(self.power())
                self.assertNotIn(("deallocate",),self.log)
                self.assertFalse(self.writes)
                self.assertIn("stop: skipped: session-superseded (100)",self.status_text())

    def test_session_restarted_outside_power_keeps_its_deadline(self):
        # Review of issue 107: ARM boots 2 h after the session's receipt (a portal
        # restart, service healing or a redeploy) and no newer ph-power receipt
        # exists. The session still owns the host: its own deadline applies,
        # though stop_due's uptime and boot-bound deadline restarted with ARM.
        for due, expect in ((timedelta(hours=-1), True), (timedelta(minutes=10), True), (timedelta(hours=3), False)):
            with self.subTest(due=due):
                self.log.clear();self.writes.clear();self.power_state="running";self.now=ops.timeguard.instant(self.now)
                begin=self.now-timedelta(hours=4)
                self.started=self.now-timedelta(hours=2)
                self.records=[self.start_receipt("100-1", begin, self.now+due)]
                self.action("stop", "100")
                result=self.power()
                self.assertEqual(("deallocate",) in self.log, expect)
                self.assertIn("stop: session 100 host restarted outside ph-power",self.status_text())
                if expect:
                    self.assertIsNotNone(result)
                    self.assertIn("stop: deallocated: session 100 due",self.status_text())
                else:
                    self.assertIsNone(result)
                    self.assertIn("stop: skipped: session-not-due (100)",self.status_text())

    def test_session_stop_live_and_due_deallocates(self):
        self.started=self.now-timedelta(hours=13)
        self.records=[self.start_receipt("100-1", self.started, self.now-timedelta(hours=1))]
        self.action("stop", "100")
        self.assertIsNotNone(self.power())
        self.assertIn(("deallocate",),self.log)
        self.assertIn("stop: deallocated: session 100 due",self.status_text())

    def test_repeated_start_leaves_both_sessions_the_original_deadline(self):
        # Issue 58: start 200 met the VM of session 100 and repeated its clock.
        self.started=self.now-timedelta(hours=13)
        clock=(self.started, self.now-timedelta(hours=1))
        for session in ("100", "200"):
            with self.subTest(session=session):
                self.log.clear();self.writes.clear();self.power_state="running"
                self.records=[self.start_receipt("100-1", *clock), self.start_receipt("200-1", *clock)]
                self.action("stop", session)
                self.assertIsNotNone(self.power())
                self.assertIn(("deallocate",),self.log)
                self.assertIn(f"stop: deallocated: session {session} due",self.status_text())

    def test_session_of_an_earlier_vm_is_superseded(self):
        # Parked without a stop receipt, then rebuilt under the same ARM resource ID; no newer ph-power start yet.
        self.vm["timeCreated"]=(self.now-timedelta(hours=1)).isoformat()
        self.started=self.now-timedelta(minutes=50)
        self.records=[self.start_receipt("100-1", self.now-timedelta(hours=26), self.now-timedelta(hours=14))]
        self.action("stop", "100")
        self.assertIsNotNone(self.power())
        self.assertNotIn(("deallocate",),self.log)
        self.assertIn("stop: skipped: session-superseded (100)",self.status_text())

    def test_session_not_due(self):
        with self.subTest("beyond the grace period"):
            self.started=self.now-timedelta(hours=2)
            self.records=[self.start_receipt("100-1", self.started, self.now+timedelta(hours=10))]
            self.action("stop", "100")
            with mock.patch.object(self, "sleep", wraps=self.sleep) as sleep:
                self.assertIsNone(self.power())
            self.assertNotIn(("deallocate",),self.log)
            self.assertIn("stop: skipped: session-not-due (100)",self.status_text())
            self.assertFalse(sleep.called)
        with self.subTest("due within the grace period"):
            self.log.clear();self.writes.clear();self.now=ops.timeguard.instant(self.now)
            self.started=self.now-timedelta(hours=11,minutes=50)
            self.records=[self.start_receipt("101-1", self.started, self.now+timedelta(minutes=10))]
            self.action("stop", "101")
            begin=self.now
            with mock.patch.object(self, "sleep", wraps=self.sleep) as sleep:
                self.assertIsNotNone(self.power())
            self.assertTrue(sleep.called)
            self.assertIn(("deallocate",),self.log)
            self.assertGreaterEqual(self.now-begin, timedelta(minutes=10))
            self.assertLessEqual(self.now-begin, timedelta(minutes=15))

    def test_session_unverified_falls_back_to_stop_due(self):
        other=self.start_receipt("90-1", self.now-timedelta(hours=2), self.now+timedelta(hours=10))
        mine=self.start_receipt("100-1", self.now-timedelta(hours=2), self.now+timedelta(hours=10))
        cases={"own receipt unreadable":[("start-100-1.json",{})], "own receipt of another target":[(mine[0],dict(mine[1],target="other"))],
               "own receipt of another VM":[(mine[0],dict(mine[1],vm_id=RESOURCE+"2"))],
               "another start receipt unreadable":[other,("start-95-1.json",{})], "a stop receipt unreadable":[other,("stop-95-1.json",{})],
               "listing":None}
        for name, records in cases.items():
            for due in (True, False):
                with self.subTest(name, due=due):
                    self.log.clear();self.writes.clear();self.power_state="running";self.records=list(records or [])
                    self.started=self.now-timedelta(hours=14 if due else 2)
                    self.action("stop", "100")
                    listing=mock.patch.object(ops,"read_receipts",side_effect=context.WorkflowError("azure-error")) if records is None else contextlib.nullcontext()
                    with listing:
                        result=self.power()
                    self.assertEqual(("deallocate",) in self.log, due)
                    if due:
                        self.assertIn("stop: deallocated: session 100 due",self.status_text())
                    else:
                        self.assertIsNone(result)
                        self.assertIn("stop: skipped: session-unverified (100)",self.status_text())

    def test_start_without_a_receipt_owns_no_session(self):
        open_session=self.start_receipt("90-1", self.now-timedelta(hours=2), self.now+timedelta(hours=10))
        soon=self.start_receipt("90-1", self.now-timedelta(hours=2), self.now+timedelta(minutes=10))
        old_boot=self.now-timedelta(hours=13)
        for name, records, started, stopped in (
                ("no receipt at all", [], self.now-timedelta(hours=2), False), ("another session runs", [open_session], self.now-timedelta(hours=2), False),
                ("host due", [], old_boot, True), ("due within the grace period", [soon], self.now-timedelta(hours=2), True)):
            with self.subTest(name):
                self.log.clear();self.writes.clear();self.power_state="running";self.now=ops.timeguard.instant(self.now)
                self.records, self.started = list(records), started
                self.action("stop", "100")
                begin=self.now
                self.assertIsNotNone(self.power())
                self.assertEqual(("deallocate",) in self.log, stopped)
                self.assertEqual("stop: skipped: session-unopened (100)" in self.status_text(), not stopped)
                self.assertFalse(self.alert_kinds())
                self.assertEqual(self.now-begin>=timedelta(minutes=10), name=="due within the grace period")
                self.now=begin
        with self.subTest("the start booted the VM but lost its receipt"):
            # The monitor counts from the start of the job, so its first stop comes before this boot is due.
            self.log.clear();self.writes.clear();self.power_state="running";self.records=[]
            begin=self.now;self.started=begin-timedelta(hours=11,minutes=40)
            self.action("stop", "100")
            self.assertIsNone(self.power())
            self.assertIn("stop: skipped: session-not-due (100)",self.status_text())
            self.assertNotIn(("deallocate",),self.log)
            self.now=begin+timedelta(minutes=15)
            self.assertIsNotNone(self.power())
            self.assertIn(("deallocate",),self.log)
            self.now=begin
        with self.subTest("no ARM start time and no start receipt"):
            self.log.clear();self.writes.clear();self.power_state="running";self.records=[]
            with mock.patch.object(azure,"start_time",side_effect=context.WorkflowError("invalid-state")):
                self.assertIsNone(self.power())
            self.assertNotIn(("deallocate",),self.log)
        with self.subTest("the start found no VM"), mock.patch.object(azure,"vm_show",return_value=None):
            self.log.clear()
            self.assertIsNotNone(self.power())
            self.assertIn("stop: skipped: no VM (100)",self.status_text())
            self.action("stop")
            with self.assertRaises(context.WorkflowError):ops.power("primary")

    def test_stop_of_an_earlier_attempt_leaves_a_later_session(self):
        # Attempt 1 of start 100 failed before the boot, attempt 2 opened the session. The monitor asks again at its deadline.
        for attempt, left, state in ((2, timedelta(hours=1), "session-repeated"), (2, timedelta(minutes=40), "session-not-due"),
                                     (2, timedelta(minutes=10), None), (1, timedelta(hours=1), "session-not-due")):
            for restarted in (False, True):
                with self.subTest(attempt=attempt, left=left, restarted=restarted):
                    self.log.clear();self.writes.clear();self.power_state="running";self.now=ops.timeguard.instant(self.now)
                    begin=self.now-timedelta(hours=6)
                    self.started=self.now-timedelta(hours=5) if restarted else begin
                    self.records=[self.start_receipt(f"100-{attempt}", begin, self.now+left)]
                    self.action("stop", "100")
                    result=self.power()
                    self.assertEqual(result is None, state=="session-not-due")
                    self.assertEqual(("deallocate",) in self.log, state is None)
                    if state:
                        self.assertIn(f"stop: skipped: {state} (100)",self.status_text())

    def test_failed_start_is_stopped_at_the_first_deadline(self):
        # Start 100 boots the VM, writes its receipt and fails; start 200 repeats it 50 minutes later on the running VM.
        self.power_state,self.started,self.fail_command="deallocated",self.now,"start-services"
        first=ops.timeguard.instant(self.now)
        self.assertIsNone(self.power())
        self.fail_command=None;self.now+=timedelta(minutes=50)
        with mock.patch.dict(os.environ,GITHUB_RUN_ID="200"):
            self.assertIsNotNone(self.power())
        self.assertEqual({v["stop_due_at"] for n,v in self.writes if "/start-" in n},{(first+timedelta(hours=12)).isoformat()})
        self.now=first+timedelta(hours=12,minutes=1)
        self.action("stop","100")
        with mock.patch.dict(os.environ,GITHUB_RUN_ID="300"):
            self.power()
        self.assertIn("stop: deallocated: session 100 due",self.status_text())

    def test_operator_stop_unchanged(self):
        for session in (None, ""):
            with self.subTest(session=session):
                self.log.clear();self.writes.clear();self.power_state="running"
                self.started=self.now-timedelta(hours=2)
                self.records=[self.start_receipt("100-1", self.started, self.now+timedelta(hours=10))]
                self.action("stop", session)
                self.power()
                self.assertIn(("deallocate",),self.log)

    def test_malformed_session_refuses(self):
        cases=[("stop","abc"),("stop","0"),("stop","-1"),("stop","1 2"),("stop","1"*21),("stop","01"),
               ("stop",True),("stop",1),("stop",["1"]),("start","1")]
        for action, session in cases:
            with self.subTest(action=action, session=session):
                self.log.clear()
                self.action(action, session)
                with self.assertRaises(context.WorkflowError) as failure:self.power()
                self.assertEqual(failure.exception.outcome,"invalid-request")
                self.assertEqual(self.log,[])

    def test_session_stop_already_deallocated(self):
        self.action("stop", "100");self.power_state="deallocated"
        self.assertIsNotNone(self.power())
        self.assertNotIn(("deallocate",),self.log)
        self.assertFalse(self.writes)
        self.assertIn("stop: already deallocated",self.status_text())
