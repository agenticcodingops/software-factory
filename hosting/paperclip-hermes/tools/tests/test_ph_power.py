"""Power event policy, one SHA decision, ordering and shared safe stop."""

from datetime import timedelta
import json
import os
import unittest
from unittest import mock

from test_ph_ops import Fixture, RESOURCE
from sfwf import azure, context, ops, opscheck, runcmd


class PowerTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.setup_fixture()

    def power(self):
        try:
            return ops.power("primary",clock=lambda:self.now,sleep=self.sleep)
        except context.WorkflowError as exc:
            if exc.outcome != "ops-failed":
                raise
            return None

    def action(self, value):
        self.event.write_text(json.dumps({"inputs":{"action":value},"repository":{"default_branch":"main"}}))

    def test_start_order(self):
        real_decide=opscheck.decide;real_host=ops.host_state;real_remint=ops.remint
        def decide(*a,**k):self.log.append(("decide",));return real_decide(*a,**k)
        def host(*a,**k):self.log.append(("host_state",));return real_host(*a,**k)
        def remint(*a,**k):self.log.append(("remint",));return real_remint(*a,**k)
        with mock.patch.object(opscheck,"decide",side_effect=decide) as decision, mock.patch.object(ops,"host_state",side_effect=host),mock.patch.object(ops,"remint",side_effect=remint),mock.patch.object(ops,"host_initialized",wraps=ops.host_initialized) as initialized:
            self.power();decision.assert_called_once();self.assertTrue(initialized.called)
        names=[v[0] for v in self.log if v[0] not in ("resolve","alert")]
        expected=["vm_show","decide","start","power_state","write","power_state","kit_status","health","host_state","remint"]
        self.assertEqual(names[:len(expected)],expected)
        commands=self.commands()
        self.assertEqual(commands[0][1],["sfctl","set-backup-credential"])
        self.assertEqual(commands[1][1],["backup.sh","--reason","nightly","--target","primary","--vm-id",RESOURCE])
        self.assertEqual(names[-2:], ["health","status"])
        started=next(v for n,v in self.writes if "/start-" in n)
        self.assertEqual(started["vm_id"],RESOURCE)
        self.assertEqual(ops.timeguard.instant(started["stop_due_at"])-ops.timeguard.instant(started["started_at"]),timedelta(hours=12))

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

    def test_restored_catch_up_without_canary(self):
        self.kit={"last-op":{"operation":"restore","phase":"complete","completed_at":self.now.isoformat()}}
        self.power()
        self.assertFalse(self.commands()[0][2]["canary"])
        self.assertEqual(self.commands()[1][1][2],"nightly")

    def test_recovery_start_is_outside_the_command_vocabulary(self):
        self.sha="b"*40
        self.vm["tags"].update({"sf-recovery-sha":self.sha,"sf-recovery-until":(self.now+timedelta(hours=1)).isoformat()})
        self.assertIsNone(self.power())
        self.assertNotIn(("start",),self.log)
        self.assertFalse(self.commands())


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
