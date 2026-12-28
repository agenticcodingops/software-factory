"""Ops acceptance: real kit-shaped journal fixtures, isolated duties and policy."""

import ast
import base64
import contextlib
import copy
from datetime import timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import uuid

import cost_fixture
from test_sfwf_stdlib import TOOLS, ROOT
sys.path.insert(0, str(TOOLS / "tests/fixtures/ops"))
from support import Fixture, fixture_sas, NOW, RECIPIENT, RESOURCE, stanza
sys.path.append(str(TOOLS / "tests/fixtures/deploy"))
from world import nmap_xml
from sfwf import alerts, azure, callers, config, context, cost, deploy, envelope, install, ops, opscheck, receipts, restore, runcmd, selfref, status, timeguard
import workflow_policy as policy

VAULT_SUB = str(uuid.UUID(int=10))
REAL_EXPIRE = ops.Notifications.expire  # the fixture replaces it


class OpsTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.setup_fixture()

    def test_refuses_run_command_on_sha_mismatch(self):
        self.sha = "b" * 40
        self.started = self.now - timedelta(hours=15)
        self.run_ops()
        self.assertEqual(self.commands(), [])
        self.assertNotIn("kit_status", [v[0] for v in self.log])
        self.assertIn("sha-mismatch", self.alert_kinds())
        self.assertIn(("deallocate",), self.log)

    def test_gate_window_status_only(self):
        with mock.patch.object(ops, "gate_window_open", return_value=True):
            self.run_ops()
        self.assertEqual(self.commands(), [])
        self.assertIn("merge gate window open: ops is deallocate-only", self.status_text())
        self.assertFalse(any(v[0] in ("alert", "resolve") and v[1][0] == "merge-gate-missing" for v in self.log))

    def test_host_state_classifier(self):
        cases = [(None, self.health, "uninitialized"), ("bad", self.health, "uninitialized"),
                 ({"last-op": {"operation": "restore", "phase": "failed"}}, self.health, "uninitialized"),
                 (self.kit, {"healthy": False, "checks": {"compose": False}}, "unhealthy"),
                 (self.kit, self.health, "healthy"), (self.kit, None, "unhealthy")]
        for kit, health, state in cases:
            with self.subTest(kit=kit, health=health):
                self.assertEqual(ops.host_state(kit, health, RESOURCE, self.vm["timeCreated"])[0], state)
        self.assertEqual(ops.host_state(self.kit, self.health, RESOURCE, None)[0], "uninitialized")
        with mock.patch.object(runcmd, "host_initialized", side_effect=runcmd.RunCommandTransportError):
            with self.assertRaises(runcmd.RunCommandTransportError):
                ops.host_state(self.kit, self.health, RESOURCE, self.vm["timeCreated"])

    def test_uninitialized_host_gets_no_credential(self):
        for kind in ("rebuilt", "restore-failed", "status-failed"):
            with self.subTest(kind=kind):
                self.log.clear(); self.writes.clear(); self.records.clear(); self.power_state="running"
                self.vm["timeCreated"] = (self.now-timedelta(hours=2)).isoformat()
                self.vm["tags"]["expires"] = (self.now-timedelta(minutes=1)).isoformat()
                self.kit = ({"last-backup":self.backup(completed_at=(self.now-timedelta(days=1)).isoformat())} if kind=="rebuilt" else
                            {"last-op":{"operation":"restore","phase":"failed"}} if kind=="restore-failed" else None)
                self.started=self.now-timedelta(hours=1)
                self.run_ops()
                self.assertFalse(self.commands())
                self.assertIn("host-uninitialized", self.alert_kinds())
                self.assertIn(("deallocate",), self.log)

    def test_restored_host_first_sight(self):
        self.kit={"last-op":{"operation":"restore","phase":"complete","completed_at":self.now.isoformat()}}
        self.run_ops()
        commands=self.commands()
        self.assertEqual(commands[0][1], ["sfctl","set-backup-credential"])
        self.assertFalse(commands[0][2]["canary"])
        sas=[data for name,data in self.writes if name.rsplit("/",1)[-1].startswith("sas-")]
        self.assertEqual([(d.get("writer"),d.get("canary")) for d in sas], [("ph-ops",False)])  # delivery-only: no canary evidence
        self.assertEqual(commands[1][1], ["backup.sh","--reason","nightly","--target","primary","--vm-id",RESOURCE])
        self.assertEqual(ops.host_state(self.kit,self.health,RESOURCE,self.vm["timeCreated"])[1], "backup")
        self.log.clear(); self.run_ops()
        self.assertFalse(self.commands())  # new SAS receipt is not due
        self.kit={"last-op":{"operation":"restore","phase":"complete","completed_at":self.now.isoformat()}}
        self.fail_command="backup.sh";self.log.clear();self.writes.clear();self.records.clear()
        self.run_ops()
        self.assertIn("host-first-backup-failed",self.alert_kinds())

    def test_restored_host_in_recovery_needs_approved_sha(self):
        self.sha="b"*40
        self.vm["tags"].update({"sf-recovery-sha":self.sha,"sf-recovery-until":(self.now+timedelta(hours=1)).isoformat()})
        self.kit={"last-op":{"operation":"restore","phase":"complete","completed_at":self.now.isoformat()}}
        self.run_ops()
        self.assertFalse(self.commands())
        self.assertIn("host-first-backup-failed",self.alert_kinds())
        self.assertIn("needs a run at the approved SHA",self.status_text())

    def test_transport_error_gates_duties(self):
        self.started=self.now-timedelta(hours=15)
        with mock.patch.object(runcmd,"kit_status",side_effect=runcmd.RunCommandTransportError):
            self.run_ops()
        self.assertIn("agent-unavailable",self.alert_kinds())
        self.assertFalse(self.commands())
        self.assertIn(("deallocate",),self.log)
        self.assertIn("read_receipts",[v[0] for v in self.log])

    def test_a_status_that_azure_cut_off_is_named_and_stops_the_host_duties(self):
        text=json.dumps({"last-op":None,"secrets":["x"*40]*200})
        with mock.patch.object(runcmd,"kit_status",REAL_KIT_STATUS),mock.patch.object(runcmd,"RunCommand") as command:
            command.return_value.run.return_value=runcmd.CommandResult(0,text[-runcmd.OUTPUT_LIMIT:])
            self.assertIsNone(self.run_ops())
        alert=next(v[1] for v in self.log if v[0]=="alert" and v[1][0]=="agent-unavailable")
        self.assertIn("longer than the 4 KB",alert[4])
        self.assertNotIn("host-uninitialized",self.alert_kinds())

    def test_a_healthy_run_closes_the_alert_of_an_unavailable_agent(self):
        closed=("resolve",("agent-unavailable","primary","ops"))
        with mock.patch.object(runcmd,"kit_status",side_effect=runcmd.RunCommandTransportError):
            self.run_ops()
        self.assertNotIn(closed,self.log)
        self.log.clear()
        with mock.patch.object(runcmd,"agent",side_effect=context.WorkflowError("agent-unavailable")):
            self.run_ops()  # the status is readable, the delivery is not
        self.assertNotIn(closed,self.log)
        self.log.clear();self.power_state="running";self.run_ops()
        self.assertIn(closed,self.log)

    def test_a_run_that_reads_all_receipts_closes_the_alert_about_them(self):
        closed=("resolve",("dead-man","primary","receipts"))
        self.records=[("start-bad.json",{})];self.run_ops()
        self.assertIn("receipts",[v[1][2] for v in self.log if v[0]=="alert" and v[1][0]=="dead-man"])
        self.assertNotIn(closed,self.log)
        self.log.clear();self.records=[];self.run_ops()
        self.assertIn(closed,self.log)

    def test_duty_isolation(self):
        with mock.patch.object(runcmd,"agent",side_effect=context.WorkflowError("agent-unavailable")):
            self.assertIsNone(self.run_ops())
        self.assertIn("agent-unavailable",self.alert_kinds())
        self.assertFalse(self.commands())
        self.assertIn("stop: not due",self.status_text())
        self.assertIn("dead-man: checked",self.status_text())
        self.assertIn("disk usage: not reported by the kit",self.status_text())
        with mock.patch.object(ops,"token_expiry",side_effect=ValueError), mock.patch.object(ops,"worm") as worm:
            self.assertIsNone(self.run_ops())
            worm.assert_called_once()
        # Even an alert service failure while observing the host cannot bypass stop.
        self.started=self.now-timedelta(hours=15);self.kit=None
        with mock.patch.object(alerts,"open_or_update",side_effect=RuntimeError):
            self.run_ops()
        self.assertIn(("deallocate",),self.log)

    def test_run_command_modes(self):
        self.sha="b"*40
        self.vm["tags"].update({"sf-recovery-sha":self.sha,"sf-recovery-until":(self.now+timedelta(hours=1)).isoformat()})
        self.kit["last-op"]={"operation":"upgrade","phase":"installing"}
        self.run_ops()
        constructed=[v for v in self.log if v[0]=="construct"]
        self.assertEqual(len(constructed),2)
        self.assertTrue(all(v[2:]==("recovery","ops") for v in constructed))
        self.assertTrue(self.commands()[0][2]["canary"])
        self.assertEqual([v[0] for v in self.log if v[0] in ("kit_status","health","recipient")], ["kit_status","health","recipient"])
        self.vm["tags"].pop("sf-recovery-sha");self.log.clear()
        self.run_ops()
        self.assertFalse(any(v[0]=="construct" for v in self.log))

    def test_remint(self):
        for expires, due in ((24,True),(None,True),("bad",True),(100,False)):
            with self.subTest(expires=expires):
                self.records=[];self.log.clear();self.writes.clear();self.plain.clear()
                if expires is not None:
                    self.records=[("sas-99-1.json",dict(target="primary", vm_guid=self.vm["vmId"], recipient_fp=envelope.fingerprint(RECIPIENT), minted_at=self.now.isoformat(), vm_id=RESOURCE,
                        expires_at=(self.now+timedelta(hours=expires)).isoformat() if type(expires)==int else expires))]
                with mock.patch.object(azure,"user_delegation_sas",side_effect=fixture_sas) as mint:
                    self.run_ops()
                    self.assertEqual(mint.called,due)
                    if due:
                        kw=mint.call_args.kwargs
                        self.assertEqual(kw["permissions"],"cw")
                        self.assertLessEqual(kw["expires"]-kw["now"],timedelta(days=7))
                        self.assertIsInstance(self.commands()[0][2]["protected"],envelope.Ciphertext)
                        self.assertEqual(self.plain[0], ("BACKUP_AGE_RECIPIENT="+RECIPIENT+"\nBACKUP_CONTAINER_SAS_URL=https://examplebackups.blob.core.windows.net/backups?"+fixture_sas(expires=kw["expires"])+"\n").encode())
                        self.assertNotIn("fixture-sas",repr(self.log))
                        self.assertTrue(self.commands()[0][2]["canary"])
                        sas=[data for name,data in self.writes if name.rsplit("/",1)[-1].startswith("sas-")]
                        self.assertEqual([(d.get("writer"),d.get("canary")) for d in sas], [("ph-ops",True)])
                        # The receipt holds the signed end, not the later time that was asked for.
                        self.assertEqual(timeguard.instant(sas[0]["expires_at"]), kw["expires"]-timedelta(minutes=5))
        self.records=[];self.log.clear()
        with mock.patch.object(envelope,"check_recipient",side_effect=envelope.RecipientMismatch):
            self.run_ops()
        self.assertFalse(self.commands());self.assertIn("recipient-mismatch",self.alert_kinds())
        self.log.clear()
        with mock.patch.object(azure,"user_delegation_sas",side_effect=ValueError):
            self.assertIsNone(self.run_ops())
        self.assertFalse(self.commands())
        self.assertIn("re-mint: failed",self.status_text())

    def test_handoff_uses_verified_fork_source(self):
        fork="example-org/example-instance"
        text=(callers.header("ph-ops.yml")+stanza("ph-ops.yml")).replace(callers.SOURCE,fork)
        with mock.patch.object(selfref,"verify",return_value={"workflow_repository":fork}), mock.patch.object(context,"github",side_effect=lambda path:self.contents(path) if fork==callers.SOURCE else {"content":base64.b64encode(base64.b64decode(self.contents(path)["content"]).decode().replace(callers.SOURCE,fork).encode()).decode()}) as github:
            run=ops.Run("primary","ph-ops.yml",lambda:self.now,deadline=self.now+timedelta(minutes=270))
            run.vm=self.vm
            ops.handoff(run)
        self.assertTrue(github.called)
        self.assertNotIn("handoff-pending",self.alert_kinds())
        self.assertTrue(any(v[0]=="resolve" and v[1][0]=="handoff-pending" for v in self.log))

    def test_unparseable_newer_sas_cannot_reuse_an_older_receipt(self):
        self.records=[("sas-99-1.json",dict(target="primary", vm_guid=self.vm["vmId"], recipient_fp=envelope.fingerprint(RECIPIENT),minted_at=self.now.isoformat(),vm_id=RESOURCE,expires_at=(self.now+timedelta(days=5)).isoformat())),("sas-100-1.json",{})]
        self.run_ops()
        self.assertTrue(self.commands())
        self.assertIn("re-mint required",self.status_text())

    def test_stop_path(self):
        for trigger in ("cap","daily","expires","malformed-maintenance"):
            with self.subTest(trigger=trigger):
                self.log.clear();self.records=[];self.writes=[];self.power_state="running"
                self.started=self.now-timedelta(hours=15 if trigger!="daily" else 13)
                if trigger=="expires":
                    self.started=self.now-timedelta(hours=1);self.vm["tags"]["expires"]=(self.now-timedelta(seconds=1)).isoformat()
                if trigger=="malformed-maintenance":self.vm["tags"]["sf-maintenance-until"]="bad"
                self.run_ops()
                self.assertIn(("deallocate",),self.log)
                backup=next(v for name,v in self.writes if "/backup-" in name)
                stopped=next(v for name,v in self.writes if "/stop-" in name)
                self.assertEqual(set(backup),set(ops.BACKUP_FIELDS)|{"pre_stop"})
                self.assertIs(backup["pre_stop"],True);self.assertEqual(backup["vm_id"],RESOURCE)
                self.assertTrue(ops.correlate(backup,stopped,15))
                self.assertIn("deferred: stop due",self.status_text())
        self.vm["tags"].pop("expires",None);self.vm["tags"].pop("sf-maintenance-until",None)
        for locked in (False,True):
            with self.subTest(locked=locked):
                self.log.clear();self.power_state="running"
                self.kit["last-op"]={"phase":"running"} if locked else None
                if not locked:self.vm["tags"]["sf-maintenance-until"]=(self.now+timedelta(hours=1)).isoformat()
                self.run_ops();self.assertNotIn(("deallocate",),self.log)
                self.assertIn("after 20 minutes",self.status_text())
                self.vm["tags"].pop("sf-maintenance-until",None)
        self.kit["last-op"]=None;self.log.clear();self.writes=[];self.records=[];self.power_state="running"
        self.backup_age=timedelta(minutes=16)
        self.run_ops()
        names=[n for n,v in self.writes if "/backup-" in n]
        self.assertEqual(len(names),2);self.assertEqual(len(set(names)),2)
        self.log.clear();self.writes=[];self.records=[];self.power_state="running"
        self.fail_command="backup.sh";self.run_ops()
        self.assertIn(("deallocate",),self.log)
        self.assertTrue(any(n.endswith("backup-failed-100-1-1.json") for n,v in self.writes))
        self.assertIn("backup-failed",self.alert_kinds())
        self.assertRegex(next(v[1][4] for v in self.log if v[0]=="alert" and v[1][0]=="backup-failed"),ops.FAILED_AT)
        self.fail_command=None;self.power_state="running";self.log.clear();self.writes=[];self.records=[]
        self.run_ops(deadline=self.now+timedelta(minutes=139))
        self.assertFalse(self.commands());self.assertIn(("deallocate",),self.log)
        self.assertIn("per-run budget",self.status_text())

    def test_invalid_daily_hours_cannot_disable_hard_cap(self):
        self.values["daily_run_hours"]="invalid"
        self.started=self.now-timedelta(hours=15)
        self.run_ops()
        self.assertIn(("deallocate",),self.log)
        self.assertIn("hard cap remains active",self.status_text())

    def test_intervals_accept_a_receipt_slightly_ahead_of_the_clock(self):
        ahead = self.now + timedelta(minutes=4)
        self.assertEqual(ops.intervals([{"started_at": ahead.isoformat()}], [], self.now), [(ahead, ahead)])
        self.assertEqual(ops.intervals([], [], self.now, ahead.isoformat()), [(ahead, ahead)])

    def test_age_install_failure_stops_only_the_workflows_that_do_not_stop_a_vm(self):
        spec = importlib.util.spec_from_file_location("ops_cli", Path(ops.__file__).resolve().parents[1] / "sf-workflow.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        from sfwf import install
        for workflow, tool, code in (("ph-ops.yml", "age", 0), ("ph-power.yml", "age", 0), ("ph-deploy.yml", "age", 1),
                                     ("ph-ops.yml", "terraform", 1)):
            with (self.subTest(workflow=workflow, tool=tool), mock.patch.dict(os.environ, {"SF_WORKFLOW": workflow}),
                  mock.patch.object(install, "install", side_effect=RuntimeError("checksum")),
                  mock.patch.object(sys, "argv", ["sf-workflow.py", "install", tool]),
                  contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(cli.main(), code)
                self.assertEqual("::warning::age could not be installed" in out.getvalue(), code == 0)

    def test_an_earlier_vm_start_receipt_never_stops_a_rebuilt_vm(self):
        self.vm["timeCreated"]=(self.now-timedelta(hours=1)).isoformat()
        self.kit["last-backup"]["completed_at"]=(self.now-timedelta(minutes=30)).isoformat()
        self.records=[("start-80-1.json",dict(target="primary",vm_id=RESOURCE,started_at=(self.now-timedelta(hours=26)).isoformat(),
                                              stop_due_at=(self.now-timedelta(hours=14)).isoformat()))]
        with mock.patch.object(azure,"start_time",side_effect=context.WorkflowError("invalid-state")):
            self.run_ops()
        self.assertNotIn(("deallocate",),self.log)
        self.assertIn("uptime unavailable",self.status_text())

    def test_stop_due_deadline_and_boundaries(self):
        def start(started,due,op="80-1"):
            return ("start-"+op+".json",dict(target="primary",vm_id=RESOURCE,started_at=started.isoformat(),stop_due_at=due.isoformat()))
        stopped=("stop-79-1.json",dict(target="primary",vm_id=RESOURCE,stop_operation_id="79-1",initialized=True,
            stopped_at=(self.now-timedelta(hours=20)).isoformat()))
        cases=(
            # daily_run_hours is 12 in the fixture; each limit is due at equality.
            ("daily-boundary",timedelta(hours=12),[],True),
            ("cap-boundary",timedelta(hours=14),[],True),
            ("under-limits",timedelta(hours=11,minutes=59),[],False),
            # The start receipt recorded an 8 h deadline; configuration changed since.
            ("recorded-deadline",timedelta(hours=8),[start(self.now-timedelta(hours=8),self.now)],True),
            ("deadline-ahead",timedelta(hours=8),[start(self.now-timedelta(hours=8),self.now+timedelta(seconds=1))],False),
            ("older-boot",timedelta(hours=2),[start(self.now-timedelta(hours=22),self.now-timedelta(hours=14),"70-1"),stopped],False),
            ("not-this-boot",timedelta(hours=2),[start(self.now-timedelta(hours=5),self.now-timedelta(hours=1))],False),
            ("missing-deadline",timedelta(hours=8),[("start-80-1.json",dict(target="primary",vm_id=RESOURCE,
                started_at=(self.now-timedelta(hours=8)).isoformat()))],False),
        )
        for case,uptime,records,expected in cases:
            with self.subTest(case=case):
                self.started=self.now-uptime;self.records=records
                self.values["daily_run_hours"]=20 if case=="cap-boundary" else 12
                run=ops.Run("primary","ph-ops.yml",lambda:self.now,self.sleep);run.vm=self.vm;run.power="running"
                self.assertEqual(ops.stop_due(run),expected)
        with mock.patch.object(ops,"read_receipts",side_effect=context.WorkflowError("azure-error")) as reads:
            with self.subTest(case="receipts-unavailable"):
                self.started=self.now-timedelta(hours=11,minutes=59)
                run=ops.Run("primary","ph-ops.yml",lambda:self.now,self.sleep);run.vm=self.vm;run.power="running"
                self.assertFalse(ops.stop_due(run))
                self.assertIn("recorded start deadline unavailable",run.lines[-1])
            reads.reset_mock()
            with self.subTest(case="due by uptime needs no receipt"):
                self.started=self.now-timedelta(hours=12,minutes=1)
                self.assertTrue(ops.stop_due(run))
                reads.assert_not_called()
            with self.subTest(case="due by the expires tag needs no receipt"):
                self.vm["tags"]["expires"]=self.now.isoformat()
                with mock.patch.object(azure,"start_time",side_effect=context.WorkflowError("invalid-state")):
                    self.assertTrue(ops.stop_due(run))
                reads.assert_not_called()

    def open_starts(self):
        return [value for name,value in self.writes if "/start-" in name]

    def test_a_running_vm_without_a_known_start_gets_one_clock(self):
        # ARM gives no start time and ph-power did not start this VM: the limits count from first sight.
        with mock.patch.object(azure,"start_time",side_effect=context.WorkflowError("invalid-state")):
            self.run_ops()
            receipt,=self.open_starts()
            self.assertEqual(timeguard.instant(receipt["started_at"]),self.now)
            self.assertEqual(timeguard.instant(receipt["stop_due_at"]),self.now+timedelta(hours=12))
            self.assertIs(receipt["observed"],True)
            from sfwf import deploy
            self.assertTrue(all(deploy.PRE_DATA_RECORD.fullmatch(name.rsplit("/",1)[1]) for name,_ in self.writes if "/start-" in name))
            for hours,stopped in ((2,False),(11,False),(12,True)):
                with self.subTest(hours=hours),mock.patch.dict(os.environ,GITHUB_RUN_ID=str(200+hours)):
                    self.log.clear();self.now=NOW+timedelta(hours=hours)
                    self.kit["last-backup"]["completed_at"]=self.now.isoformat()
                    self.run_ops()
                    self.assertEqual(("deallocate",) in self.log,stopped)
                    self.assertEqual(self.open_starts(),[receipt])
        with self.subTest("ARM knows the start"):
            self.setup_fixture();self.run_ops()
            self.assertEqual(self.open_starts(),[])
        with self.subTest("the receipts cannot be listed"):
            with mock.patch.object(azure,"start_time",side_effect=RuntimeError),mock.patch.object(ops,"read_receipts",side_effect=RuntimeError):
                self.run_ops()
            self.assertEqual(self.open_starts(),[])

    def test_an_observed_start_never_postpones_a_stop(self):
        # A ph-power receipt that could not be read at first sight is readable again.
        begin=self.now-timedelta(hours=13)
        started=dict(target="primary",vm_id=RESOURCE,started_at=begin.isoformat(),stop_due_at=(begin+timedelta(hours=12)).isoformat())
        seen=dict(started,started_at=(self.now-timedelta(hours=3)).isoformat(),stop_due_at=(self.now+timedelta(hours=9)).isoformat(),observed=True)
        later=dict(seen,started_at=(self.now-timedelta(hours=1)).isoformat())
        self.records=[("start-80-1.json",started),("start-90-1.json",seen),("start-95-1.json",later)]
        run=ops.Run("primary","ph-ops.yml",lambda:self.now,self.sleep);run.vm=self.vm;run.power="running"
        with mock.patch.object(azure,"start_time",side_effect=RuntimeError):
            self.assertTrue(ops.stop_due(run))
            self.assertEqual(ops.session_state(run,"80")[0],"live")
            self.assertEqual(ops.running_session(run,12)[0],begin)
        self.assertEqual(ops.newest_start([later,seen]),seen)

    def test_recovery_that_expires_during_a_run_stops_host_commands(self):
        self.sha="b"*40
        until=self.now+timedelta(minutes=30)
        def recovery(minutes):
            self.log.clear();self.writes=[];self.records=[];self.plain=[]
            self.now=until-timedelta(minutes=30)
            self.vm["tags"].update({"sf-recovery-sha":self.sha,"sf-recovery-until":until.isoformat()})
            self.kit["last-op"]={"operation":"upgrade","phase":"installing"}
            original=self.command
            def command(*args,**kw):
                obj=original(*args,**kw);inner=obj.run
                def delayed(*a,**k):
                    result=inner(*a,**k);self.now+=timedelta(minutes=minutes);return result
                obj.run=delayed;return obj
            with mock.patch.object(runcmd,"RunCommand",side_effect=command):self.run_ops()
            return [v[1] for v in self.commands()]
        self.assertEqual(recovery(29),[["sfctl","set-backup-credential"],["sfctl","recover"]])
        self.assertEqual(recovery(30),[["sfctl","set-backup-credential"]])
        self.assertIn("sf-recover: refused: the recovery authorization ended",self.status_text())
        with self.subTest("a due host still stops"):
            self.started=self.now-timedelta(hours=15);self.log.clear();self.now=until-timedelta(minutes=30)
            with mock.patch.object(azure,"vm_tags",side_effect=RuntimeError):self.run_ops()
            self.assertEqual(self.commands(),[]);self.assertIn(("deallocate",),self.log)

    def stop_run(self,**kw):
        run=ops.Run("primary","ph-ops.yml",lambda:self.now,self.sleep);run.vm=self.vm;run.power="running";run.mode="normal"
        run.kit=self.kit;run.state,run.proof=ops.host_state(self.kit,self.health,RESOURCE,self.vm["timeCreated"])
        for key,value in kw.items():setattr(run,key,value)
        return run

    def test_failed_deallocation_is_sent_once_more(self):
        for failures,stopped in ((1,True),(2,False)):
            with self.subTest(failures=failures):
                self.log.clear();self.writes=[];self.records=[];self.power_state="running"
                run=self.stop_run();calls=[]
                def deallocate(target):
                    calls.append(target)
                    if len(calls)<=failures:raise context.WorkflowError("azure-error")
                    self.deallocate(target)
                with mock.patch.object(azure,"deallocate",side_effect=deallocate):
                    if stopped:
                        ops.stop(run)
                    else:
                        with self.assertRaises(context.WorkflowError) as failure:ops.stop(run)
                        self.assertEqual(failure.exception.outcome,"stop-failed")
                self.assertEqual(len(calls),2)
                self.assertEqual(bool([n for n,v in self.writes if "/stop-" in n]),stopped)
                alerts_=[v[1] for v in self.log if v[0]=="alert" and v[1][0]=="stop-outstanding"]
                self.assertEqual(len(alerts_),int(not stopped))
                if stopped:
                    self.assertFalse(run.failed)
                    self.assertIn(("resolve",("stop-outstanding","primary","ops")),self.log)
                else:
                    self.assertIn("application writers are stopped",alerts_[0][4])
                    self.assertEqual(run.power,"running")
        with self.subTest("the alert service is down too"):
            self.log.clear();self.power_state="running";self.writes=[];self.records=[]
            with mock.patch.object(azure,"deallocate",side_effect=RuntimeError),mock.patch.object(alerts,"open_or_update",side_effect=RuntimeError):
                with self.assertRaises(context.WorkflowError):ops.stop(self.stop_run())
        with self.subTest("a request that timed out but reached ARM"):
            self.log.clear();self.power_state="running";self.writes=[];self.records=[]
            def slow(target):
                self.power_state="deallocated";raise subprocess.TimeoutExpired("az",120)
            with mock.patch.object(azure,"deallocate",side_effect=slow) as request:ops.stop(self.stop_run())
            request.assert_called_once()
            self.assertTrue([n for n,v in self.writes if "/stop-" in n])

    def test_unreadable_power_state_after_a_deallocation_keeps_the_stop_receipt(self):
        for reads,failed in (([RuntimeError(),RuntimeError(),"deallocated"],False),(RuntimeError,True)):
            with self.subTest(failed=failed):
                self.log.clear();self.writes=[];self.records=[]
                run=self.stop_run();begun=self.now
                with mock.patch.object(azure,"power_state",side_effect=reads):ops.stop(run)
                self.assertEqual((run.power,run.failed),("deallocated",failed))
                stopped,=[v for n,v in self.writes if "/stop-" in n]
                backup,=[v for n,v in self.writes if "/backup-" in n]
                self.assertEqual(stopped["stop_operation_id"],backup["stop_operation_id"])
                # The receipt has the time of the completed request, not of the last read.
                self.assertEqual(timeguard.instant(stopped["stopped_at"]),begun)
                self.assertTrue(ops.correlate(backup,stopped,15))
        with self.subTest("a readable running state is no stop"):
            self.log.clear();self.writes=[];self.records=[]
            with mock.patch.object(azure,"power_state",side_effect=["running"]+[RuntimeError()]*9):
                with self.assertRaises(context.WorkflowError):ops.stop(self.stop_run())
            self.assertFalse([n for n,v in self.writes if "/stop-" in n])

    def test_slow_power_state_reads_do_not_use_up_the_job(self):
        # Every CLI call that hangs costs 120 s. Two reads always happen, and a failed request is always sent again.
        for hung_request,reads in ((False,5),(True,3)):
            with self.subTest(hung_request=hung_request):
                self.log.clear();self.writes=[];self.records=[]
                run=self.stop_run();spent=[0];requests=[]
                def hang(target):
                    spent[0]+=120;raise subprocess.TimeoutExpired("az",120)
                def request(target):
                    requests.append(target)
                    if hung_request:hang(target)
                with mock.patch.object(ops.time,"monotonic",side_effect=lambda:spent[0]),mock.patch.object(azure,"deallocate",side_effect=request),\
                     mock.patch.object(azure,"power_state",side_effect=hang) as read:
                    if hung_request:
                        with self.assertRaises(context.WorkflowError):ops.stop(run)
                    else:
                        ops.stop(run)
                self.assertEqual((read.call_count,len(requests)),(reads,2 if hung_request else 1))
                self.assertIn("stop: time for reading the power state used up",run.lines)
                self.assertEqual(bool([n for n,v in self.writes if "/stop-" in n]),not hung_request)
                self.assertTrue([v for v in self.log if v[0]=="alert" and v[1][0]=="stop-outstanding"] or not hung_request)
        with self.subTest("the second request and its read come after the limit too"):
            self.log.clear();self.writes=[];self.records=[];self.power_state="running";spent=[0];calls=[]
            def slow_first(target):
                calls.append(target)
                if len(calls)==1:spent[0]+=2*ops.STOP_SECONDS;raise subprocess.TimeoutExpired("az",120)
                self.deallocate(target)
            with mock.patch.object(ops.time,"monotonic",side_effect=lambda:spent[0]),mock.patch.object(azure,"deallocate",side_effect=slow_first):
                ops.stop(self.stop_run())
            self.assertEqual((len(calls),self.power_state),(2,"deallocated"))

    def test_failed_receipts_and_status_do_not_keep_a_due_host_running(self):
        self.started=self.now-timedelta(hours=15)
        with (mock.patch.object(ops,"read_receipts",side_effect=RuntimeError),mock.patch.object(azure,"blob_write",side_effect=RuntimeError),
              mock.patch.object(status,"update",side_effect=RuntimeError)):
            with self.assertRaises(RuntimeError):self.run_ops()
        self.assertIn(("deallocate",),self.log)
        self.assertEqual(self.power_state,"deallocated")

    def test_transport_loss_in_the_pre_stop_backup_keeps_the_host_initialized(self):
        for state,initialized in (("healthy",True),("uninitialized",False)):
            with self.subTest(state=state):
                self.log.clear();self.writes=[];self.records=[];self.power_state="running"
                run=self.stop_run(state=state)
                with mock.patch.object(runcmd,"RunCommand",side_effect=runcmd.RunCommandTransportError):ops.stop(run)
                self.assertIn(("deallocate",),self.log)
                stopped,=[v for n,v in self.writes if "/stop-" in n]
                self.assertIs(stopped["initialized"],initialized)
                self.assertEqual("dead-man" in self.alert_kinds(),initialized)

    def test_stop_of_a_silent_host_that_held_data_reports_the_missing_backup(self):
        # The host does not answer at all, so its state is unknown, but a receipt shows that this VM held data.
        old=self.backup(completed_at=(self.now-timedelta(hours=20)).isoformat())
        earlier_vm=self.backup(completed_at=(self.now-timedelta(days=3)).isoformat())
        for record,failure,initialized in ((old,runcmd.RunCommandTransportError,True),(old,context.WorkflowError("azure-error"),True),
                                           (earlier_vm,runcmd.RunCommandTransportError,False),(None,runcmd.RunCommandTransportError,False)):
            with self.subTest(record=record and record["completed_at"],failure=failure):
                self.log.clear();self.writes=[];self.power_state="running";self.started=self.now-timedelta(hours=15)
                self.records=[(record["backup_id"]+".json",record)] if record else []
                with mock.patch.object(runcmd,"kit_status",side_effect=failure):self.run_ops()
                self.assertIn(("deallocate",),self.log)
                stopped,=[v for n,v in self.writes if "/stop-" in n]
                self.assertIs(stopped["initialized"],initialized)
                self.assertEqual(any(v[0]=="alert" and v[1][:3]==("dead-man","primary","stop-100-1") for v in self.log),initialized)
        with self.subTest("the receipts cannot be read either"):
            self.log.clear();self.writes=[];self.power_state="running"
            with mock.patch.object(runcmd,"kit_status",side_effect=runcmd.RunCommandTransportError),mock.patch.object(ops,"read_receipts",side_effect=RuntimeError):
                self.run_ops()
            # A first install without data must stay repeatable (deploy.never_held_data).
            self.assertIs([v for n,v in self.writes if "/stop-" in n][0]["initialized"],False)

    def test_deallocated_vm_closes_the_unconfirmed_stop_alert(self):
        resolved=("resolve",("stop-outstanding","primary","ops"))
        self.run_ops();self.assertNotIn(resolved,self.log)
        self.log.clear();self.power_state="deallocated"
        self.run_ops();self.assertIn(resolved,self.log)
        self.log.clear()
        ops.stop(self.stop_run(power="deallocated"));self.assertIn(resolved,self.log)

    def test_invalid_backup_threshold_does_not_hide_the_start(self):
        self.values["backup_runtime_threshold_hours"]="24"
        begin=self.now-timedelta(hours=13)
        self.records=[("start-80-1.json",dict(target="primary",vm_id=RESOURCE,started_at=begin.isoformat(),stop_due_at=(begin+timedelta(hours=12)).isoformat()))]
        with mock.patch.object(azure,"start_time",side_effect=RuntimeError):self.assertIsNone(self.run_ops())
        self.assertIn(("deallocate",),self.log)

    def test_due_stop_recovers_an_interrupted_service_journal_first(self):
        # last-op says failed, but the kit refuses a backup until recover closes service-op.
        for recovered in (True,False):
            with self.subTest(recovered=recovered):
                self.log.clear();self.writes=[];self.records=[];self.power_state="running"
                self.kit["last-op"]={"operation":"backup","phase":"failed"}
                self.kit["service-op"]={"protocol":1,"operation":"backup","phase":"running"}
                self.fail_command=None if recovered else "recover"
                begun=self.now;run=self.stop_run()
                ops.stop(run)
                self.assertGreaterEqual(self.now-begun,timedelta(minutes=20))
                self.assertEqual([v[1][:2] for v in self.commands()][0],["sfctl","recover"])
                self.assertIn(("deallocate",),self.log)
                self.assertEqual(run.failed,not recovered)
        with self.subTest("a running operation still blocks the stop"):
            self.log.clear();self.power_state="running";self.kit["last-op"]["phase"]="running"
            ops.stop(self.stop_run())
            self.assertNotIn(("deallocate",),self.log)
            self.assertIn("stop-outstanding",self.alert_kinds())

    def stop_with(self, **last):
        """stop() on a host whose last-op says running. Returns (run, how long it waited)."""
        self.log.clear();self.writes=[];self.records=[];self.power_state="running"
        self.kit["last-op"]=dict({"operation":"backup","phase":"running"},**last)
        begun=self.now;run=self.stop_run();ops.stop(run)
        return run,self.now-begun

    def test_a_backup_that_was_cut_off_does_not_block_the_stop(self):
        run,waited=self.stop_with(started_at=(self.now-timedelta(hours=3)).isoformat())
        self.assertLess(waited,timedelta(minutes=20))
        self.assertIn("backup.sh",[v[1][0] for v in self.commands()])  # with its pre-stop backup
        self.assertIn(("deallocate",),self.log)
        self.assertFalse(run.failed)
        self.assertNotIn("stop-outstanding",self.alert_kinds())

    def test_an_operation_that_can_still_run_blocks_the_stop(self):
        for hours,last in ((1,{}),(2,{}),(None,{}),(None,{"started_at":"soon"}),(3,{"operation":"restore"}),(3,{"operation":"upgrade"})):
            with self.subTest(hours=hours,last=last):
                started={} if hours is None else {"started_at":(self.now-timedelta(hours=hours)).isoformat()}
                self.stop_with(**started,**last)
                self.assertNotIn(("deallocate",),self.log)
                self.assertIn("stop-outstanding",self.alert_kinds())

    def test_a_recover_that_fails_does_not_keep_an_old_backup_blocking(self):
        self.kit["service-op"]={"protocol":1,"operation":"backup","phase":"running"};self.fail_command="recover"
        run,waited=self.stop_with(started_at=(self.now-timedelta(hours=3)).isoformat())
        self.assertGreaterEqual(waited,timedelta(minutes=20))
        self.assertIn(("deallocate",),self.log)
        self.assertTrue(run.failed)

    def test_a_recover_earlier_in_the_run_proves_nothing_about_a_new_backup(self):
        self.kit["last-op"]={"operation":"backup","phase":"running","started_at":(self.now-timedelta(minutes=5)).isoformat()}
        run=self.stop_run();run.recovered=True
        ops.stop(run)
        self.assertNotIn(("deallocate",),self.log)

    def test_second_backup_deadline(self):
        self.started=self.now-timedelta(hours=15);self.backup_age=timedelta(minutes=16)
        original=self.command
        def command(*args,**kw):
            obj=original(*args,**kw);run=obj.run
            def delayed(*a,**k):
                result=run(*a,**k);self.now+=timedelta(minutes=131);return result
            obj.run=delayed;return obj
        with mock.patch.object(runcmd,"RunCommand",side_effect=command):self.run_ops()
        self.assertEqual(len(self.commands()),1)
        self.assertIn(("deallocate",),self.log)
        self.assertIn("per-run budget",self.status_text())

    def test_dead_man(self):
        stopped=dict(target="primary",vm_id=RESOURCE,stop_operation_id="90-1",stopped_at=self.now.isoformat())
        backed=self.backup(pre_stop="true",stop_operation_id="90-1")
        for case in ("unmatched","runtime","observed","matched","nightly","canary","history"):
            with self.subTest(case=case):
                self.log.clear();self.records=[];self.writes=[];self.started=self.now-timedelta(hours=25)
                self.power_state="running"
                if case in ("unmatched","matched","history"):self.records.append(("stop-90-1.json",stopped))
                if case=="matched":self.records.append((backed["backup_id"]+".json",backed))
                if case in ("nightly","canary"):
                    self.records.append((backed["backup_id"]+".json",self.backup(data_backup=case=="nightly")))
                if case=="observed":
                    self.power_state="deallocated";self.records.append(("start-80-1.json",dict(target="primary",vm_id=RESOURCE,started_at=(self.now-timedelta(hours=2)).isoformat())))
                if case=="history":
                    newer=dict(stopped,stop_operation_id="91-1",stopped_at=(self.now+timedelta(minutes=1)).isoformat())
                    self.records.extend([("stop-91-1.json",newer),(backed["backup_id"]+".json",dict(backed,stop_operation_id="91-1"))])
                for prefix in ("sas","render","pin","backup-failed"):
                    self.records.append((prefix+"-100-1.json",self.backup()))
                run=ops.Run("primary","ph-ops.yml",lambda:self.now,self.sleep);run.vm=self.vm;run.power=self.power_state
                result=ops.dead_man(run)
                self.assertEqual(result["runtime_exceeded"],case not in ("nightly","observed","matched","history"))
                if case=="observed":
                    self.assertTrue(any("observed-" in n for n,v in self.writes))
                    # docs/operator/alert-drills.md D2 relies on this alert, its title, its key and the red run.
                    self.assertEqual([v[1][:4] for v in self.log if v[0]=="alert"],
                        [("dead-man","primary","stop-observed-100-1","dead-man: primary")])
                    self.assertTrue(run.failed)
                if case=="matched":self.assertFalse(result["unmatched_stops"])
                if case=="history":
                    self.assertTrue(any("history" in line for line in run.lines))
                    self.assertFalse(any(v[0]=="alert" and v[1][2]=="stop-90-1" for v in self.log))

    def test_receipt_body_bounds(self):
        items=[{"name":"receipts/primary/"+n,"properties":{"contentLength":size,"creationTime":self.now.isoformat()}} for n,size in (("stop-large.json",65537),("start-valid.json",100),("../bad.json",1))]
        items.append({"name":"backups/archive.tar.age","properties":{"contentLength":10}})
        downloaded=[]
        def download(*args,**kw):
            downloaded.append((args,kw));Path(args[args.index("--file")+1]).write_text('{"success":true}')
        # Restore the actual function hidden by the fixture patch.
        original=ops.read_receipts.side_effect
        with mock.patch.object(azure,"blob_list",return_value=items),mock.patch.object(azure,"az",side_effect=download):
            # fixture keeps its original callable on module load below
            result=REAL_READ_RECEIPTS("primary",now=self.now)
        self.assertEqual(len(result),2);self.assertEqual(len(downloaded),1)
        self.assertEqual(downloaded[0][1]["side"],"vault")
        self.assertFalse(Path(downloaded[0][0][downloaded[0][0].index("--file")+1]).exists())
        self.assertIsNotNone(original)

    def test_interrupted_op_recover(self):
        tree=ast.parse((TOOLS.parent/"kit/kit-control.py").read_text())
        phases={node.targets[0].id:ast.literal_eval(node.value) for node in tree.body if isinstance(node,ast.Assign) and isinstance(node.targets[0],ast.Name) and node.targets[0].id in ("RESOLVED_PHASES","RECOVERY_PHASES")}
        self.assertEqual(set(phases["RESOLVED_PHASES"]),ops.RESOLVED_PHASES)
        self.assertEqual(set(phases["RECOVERY_PHASES"]),ops.RECOVERY_PHASES)
        for phase in phases["RECOVERY_PHASES"]:
            with self.subTest(phase=phase):
                self.log.clear();self.writes=[];self.records=[]
                self.kit["last-op"]={"operation":"upgrade","phase":phase}
                self.run_ops()
                self.assertEqual(any(v[1]==["sfctl","recover"] for v in self.commands()),phase!="healthy-awaiting-handoff")

    def test_service_journal_selects_recovery(self):
        # kit backup-restore.py main() can leave last-op failed with service-op
        # running; kit-control.py recover_service_operation() reads service-op.
        cases=(("backup","failed","running",True),("restore","failed","running",True),
               ("backup","running","running",True),("backup","running","complete",False),
               ("restore","running",None,False),("backup","complete","complete",False))
        for operation,last,service,expected in cases:
            with self.subTest(operation=operation,last=last,service=service):
                self.log.clear();self.writes=[];self.records=[]
                self.kit["last-op"]={"operation":operation,"phase":last}
                self.kit["service-op"]=None if service is None else {"protocol":1,"operation":operation,"phase":service}
                self.run_ops()
                self.assertEqual(any(v[1]==["sfctl","recover"] for v in self.commands()),expected)
        with self.subTest(handoff="service-op running"):
            self.log.clear();self.writes=[];self.records=[]
            self.kit["last-op"]={"operation":"upgrade","phase":"healthy-awaiting-handoff"}
            self.kit["service-op"]={"protocol":1,"operation":"restore","phase":"running"}
            self.run_ops()
            self.assertTrue(any(v[1]==["sfctl","recover"] for v in self.commands()))
        with self.subTest(handoff="no service-op"):
            self.log.clear();self.writes=[];self.records=[];self.kit["service-op"]=None
            self.run_ops()
            self.assertFalse(any(v[1]==["sfctl","recover"] for v in self.commands()))
            self.assertIn("recover: healthy-awaiting-handoff; awaiting reviewed caller handoff, then ph-deploy finalize_handoff=true",self.status_text())
            azure.clear_recovery_tags.assert_not_called()

    def test_token_expiry(self):
        for expires,alert in ((None,True),("2026-12-07 12:00:00 UTC",True),("2026-12-08 12:00:00 UTC",False)):
            with self.subTest(expires=expires):
                self.log.clear();self.kit["github-token"]={"expires_at":expires}
                self.run_ops();self.assertEqual("token-expiry" in self.alert_kinds(),alert)

    def test_expires_tag(self):
        for days,alert in ((2,True),(3,True),(4,False),(30,False),(-1,True)):
            with self.subTest(days=days):
                self.log.clear();self.writes=[];self.records=[];self.power_state="running"
                self.vm["tags"]["expires"]=(self.now+timedelta(days=days)).isoformat()
                self.run_ops();self.assertEqual("expires" in self.alert_kinds(),alert)
                self.assertEqual(any(v[0]=="resolve" and v[1][0]=="expires" for v in self.log),not alert)
                self.assertEqual(("deallocate",) in self.log,days<0)

    def test_expires_tag_in_another_spelling_still_stops_the_host(self):
        del self.vm["tags"]["expires"]
        self.vm["tags"]["Expires"]=(self.now-timedelta(days=1)).isoformat()
        self.power_state="running"
        self.run_ops();self.assertIn(("deallocate",),self.log)
        self.assertTrue(any("The server expired on" in v[1][4] for v in self.log if v[0]=="alert" and v[1][0]=="expires"))

    def test_expires_alert_says_how_to_renew(self):
        day=timedelta(days=1)
        for value,text in ((self.now+2*day,"The server expires on 2026-12-02 12:00 UTC. After that, every ph-ops run stops it."),
                           (self.now-day,"The server expired on 2026-11-29 12:00 UTC. Every ph-ops run now stops it."),
                           (self.now+30*day+timedelta(minutes=1),"The server's expiry date, 2026-12-30 12:01 UTC, is later than any deployment sets."),
                           (None,"The server has no readable expiry date"),("bad","The server has no readable expiry date"),
                           ("9999-12-31T23:59:59-10:00","The server has no readable expiry date")):
            with self.subTest(value=value):
                self.log.clear();self.writes=[];self.records=[];self.power_state="running"
                self.vm["tags"].pop("expires",None)
                if value is not None:self.vm["tags"]["expires"]=value if isinstance(value,str) else value.isoformat()
                self.run_ops()
                body=next(v[1][4] for v in self.log if v[0]=="alert" and v[1][0]=="expires")
                self.assertTrue(body.startswith(text),body)
                self.assertIn("\n\ngh workflow run ph-deploy.yml --repo example-org/example-instance --ref main -f target=primary\n\n",body)
                self.assertIn("approve the run",body)
                self.assertIn("GitHub token",body)
                self.assertEqual(("deallocate",) in self.log,not isinstance(value,(str,type(None))) and value<self.now)

    def test_an_unreadable_date_leaves_the_other_limits(self):
        for value in (None,"bad","2099-01-01","9999-12-31T23:59:59-10:00"):
            with self.subTest(value=value):
                self.log.clear();self.writes=[];self.records=[];self.power_state="running"
                self.vm["tags"].pop("expires",None)
                if value:self.vm["tags"]["expires"]=value
                self.started=self.now-timedelta(hours=15)
                self.run_ops();self.assertIn(("deallocate",),self.log)

    def test_worm_unlocked(self):
        self.values["pilot_end_date"]=(self.now-timedelta(days=1)).isoformat()
        self.run_ops();self.assertIn("worm-unlocked",self.alert_kinds())
        self.log.clear()
        with mock.patch.object(config,"load",return_value={"inventory_verified":True,"temporary_roles_removed":True}):self.run_ops()
        self.assertNotIn("worm-unlocked",self.alert_kinds())

    def test_parked_target_keeps_the_configuration_reminders(self):
        self.values["pilot_end_date"]=(self.now-timedelta(days=1)).isoformat()
        with (mock.patch.object(azure,"vm_show",return_value=None), mock.patch.object(ops,"old_trust") as old_trust,
              mock.patch.object(ops,"token_expiry") as token, mock.patch.object(ops,"expires") as expires,
              mock.patch.object(ops,"handoff") as handoff, mock.patch.object(ops,"dead_man") as dead):
            self.assertIsNotNone(self.run_ops())
            old_trust.assert_called_once()
            # A reminder that cannot be checked fails the run and is reported once.
            old_trust.side_effect=ValueError
            self.log.clear();self.assertIsNone(self.run_ops())
        for duty in (token,expires,handoff,dead):duty.assert_not_called()
        self.assertIn("worm-unlocked",self.alert_kinds())
        self.assertIn("old trust: failed",self.status_text())
        self.assertEqual(self.status_text().count("mode: "),1)

    def forecast_alerts(self):
        return [v[1] for v in self.log if v[0]=="alert" and v[1][0] in ("cost-forecast","cost-authz")]

    def test_a_vm_started_again_stops_while_the_forecast_is_too_high(self):
        self.forecast=951
        self.assertIsNotNone(self.run_ops())
        self.assertTrue(any(v[1][:3]==["backup.sh","--reason","pre-stop"] for v in self.commands()))
        self.assertEqual(self.power_state,"deallocated")
        backup=next(v for name,v in self.writes if "/backup-" in name)
        stopped=next(v for name,v in self.writes if "/stop-" in name)
        self.assertTrue(ops.correlate(backup,stopped,15))
        [(kind,target,key,_,text)]=self.forecast_alerts()
        self.assertEqual((kind,target,key),("cost-forecast","primary","ops"))
        self.assertIn("The VM is stopped",text)
        # A VM that is off needs no forecast: ph-cost-guard owns the daily one.
        cost.forecast.reset_mock();self.run_ops();cost.forecast.assert_not_called()
        # Started again, by any means: the next run stops it again.
        self.power_state="running";self.started=self.now-timedelta(minutes=5);self.writes.clear();self.log.clear()
        self.assertIsNotNone(self.run_ops())
        self.assertIn(("deallocate",),self.log);self.assertTrue(self.forecast_alerts())

    def test_a_vm_that_is_off_but_not_deallocated_stops_for_the_forecast(self):
        self.forecast=951;self.power_state="stopped"  # Azure still bills this state.
        self.run_ops()
        self.assertIn(("deallocate",),self.log)

    def test_forecast_stop_that_fails_is_reported_as_not_stopped(self):
        self.forecast=951
        with mock.patch.object(azure,"deallocate",side_effect=RuntimeError):self.assertIsNone(self.run_ops())
        self.assertIn("NOT confirmed stopped",self.forecast_alerts()[0][4])
        self.assertIn("stop-outstanding",self.alert_kinds())

    def test_no_forecast_stop_in_ops_when_low_or_drill_or_a_park_can_be_undone(self):
        for case in ("low","drill","reversible"):
            with self.subTest(case=case):
                self.log.clear();self.writes.clear();self.forecast=950 if case=="low" else 951
                with mock.patch.object(config,"is_drill",return_value=case=="drill"),mock.patch.object(restore,"STAGED_FETCH",case=="reversible"),mock.patch.object(deploy,"REAUTHORIZE_RESTORED",case=="reversible"):
                    self.assertIsNotNone(self.run_ops())
                self.assertNotIn(("deallocate",),self.log);self.assertFalse(self.forecast_alerts())
                resolved=[v[1] for v in self.log if v[0]=="resolve" and v[1][0] in ("cost-forecast","cost-authz")]
                self.assertEqual(resolved,[("cost-forecast","primary","ph-ops"),("cost-authz","primary","ph-ops")] if case=="low" else [])

    def test_unreadable_forecast_in_ops_fails_the_run_and_is_never_low(self):
        short=("empty","actual","no content","dependency")
        for case,kind in (("error","cost-forecast"),*((case,"cost-forecast") for case in short),("authz","cost-authz"),("settings","cost-forecast")):
            with self.subTest(case=case):
                self.log.clear();self.writes.clear()
                credit=self.values.pop("monthly_credit") if case=="settings" else self.values["monthly_credit"]
                effect={"error":RuntimeError(),"authz":cost.CostAuthz(),"no content":lambda t,b:None,"dependency":cost_fixture.refusal(400,"FailedDependency")}.get(case)
                with mock.patch.object(cost,"forecast",side_effect=effect,return_value={"properties":{"columns":[{"name":"Cost"},{"name":"CostStatus"}],"rows":[[1,"Actual"]] if case=="actual" else []}}):
                    self.assertIsNone(self.run_ops())
                self.values["monthly_credit"]=credit
                self.assertEqual([v[:3] for v in self.forecast_alerts()],[(kind,"primary","ph-ops")])
                self.assertEqual("one week after the first charges" in self.forecast_alerts()[0][4],case in short)
                self.assertFalse(any(v[0]=="resolve" and v[1][0] in ("cost-forecast","cost-authz") for v in self.log))

    def fence(self):
        self.patch(mock.patch.object(config, "target", return_value={"status": "fenced"}))
        self.vm["tags"].update({"sf-recovery-sha": "b"*40, "expires": (self.now-timedelta(days=9)).isoformat()})  # nothing of this matters any more
        self.sha, self.forecast = "e"*40, 951

    def test_a_fenced_server_that_is_off_is_green_and_closes_its_alerts(self):
        self.fence();self.power_state="deallocated"
        self.records=[("start-1.json",dict(target="primary",vm_id=RESOURCE,started_at=(self.now-timedelta(days=9)).isoformat(),stop_due_at=self.now.isoformat()))]
        self.assertIsNotNone(self.run_ops())
        self.assertFalse(self.alert_kinds());self.assertFalse(self.commands())
        closed={v[1][0] for v in self.log if v[0]=="resolve"}
        self.assertLessEqual({"expires","host-off","token-expiry","handoff-expired","sha-mismatch","fenced-running"},closed)
        self.assertEqual([v[1][2] for v in self.log if v[0]=="resolve" and v[1][0]=="dead-man"],["receipts"])
        self.assertFalse(closed&{"backup-failed","host-first-backup-failed"})  # the newest data can be only on this disk
        self.assertIn("fenced: the server is off",self.status_text())
        [(name,value)]=self.writes  # someone stopped it in the portal: its last start does not count as running for ever
        self.assertTrue(value["stop_operation_id"].startswith("observed-"))
        with mock.patch.object(azure,"vm_show",return_value=None):self.assertIsNotNone(self.run_ops())
        self.assertIn("fenced: the server is gone",self.status_text())

    def test_a_fenced_server_that_is_off_closes_every_alert_about_its_stop(self):
        self.fence()
        def issue(number,key,kind="stop-outstanding",target="primary"):
            return dict(number=number,state="open",user={"login":"github-actions[bot]"},body=f"<!-- sf-alert kind={kind} target={target} key={key} -->\ntext")
        issues=[issue(1,"ops"),issue(2,"session-90"),issue(3,"ph-power.yml"),issue(4,"session-90",target="other"),issue(5,"session-90","dead-man")]
        for state,expected in (("deallocated",[1,2,3]),("running",[])):
            with (self.subTest(state),mock.patch.object(ops.Notifications,"expire",REAL_EXPIRE),mock.patch.object(alerts,"_issues",return_value=copy.deepcopy(issues)),
                  mock.patch.object(alerts,"_patch") as patch):
                self.power_state=state;self.assertIsNotNone(self.run_ops())
                self.assertEqual([call.args[0] for call in patch.call_args_list],expected)
                self.assertTrue(all(call.args[1]["state"]=="closed" for call in patch.call_args_list))

    def test_a_fenced_server_that_runs_opens_an_alert_and_is_not_stopped(self):
        self.fence()
        for state in ("running","stopped"):
            with self.subTest(state):
                self.log.clear();self.power_state=state
                self.assertIsNotNone(self.run_ops())  # green: the alert tells it
                [(kind,target,key,_,text)]=[v[1] for v in self.log if v[0]=="alert"]
                self.assertEqual((kind,target,key),("fenced-running","primary","ops"))
                self.assertIn("ph-power.yml --repo example-org/example-instance --ref main -f target=primary -f action=stop",text)
                self.assertNotIn("action=start",text)
                self.assertNotIn(("deallocate",),self.log);self.assertFalse(self.commands());self.assertFalse(self.writes)
                self.assertFalse({v[1][0] for v in self.log if v[0] in ("resolve","expire")}&{"stop-outstanding","cost-forecast","fenced-running"})

    def test_an_unreadable_fenced_server_changes_no_alert_about_its_power(self):
        self.fence()
        self.records=[("start-1.json",dict(target="primary",vm_id=RESOURCE,started_at=(self.now-timedelta(days=9)).isoformat(),stop_due_at=self.now.isoformat()))]
        for call in ("vm_show","power_state"):
            with self.subTest(call),mock.patch.object(azure,call,side_effect=RuntimeError):
                self.log.clear();self.assertIsNone(self.run_ops())
                self.assertIn("VM observation: failed",self.status_text())
                self.assertFalse(self.writes)  # an error does not prove that the VM is gone: its last start stays open
                self.assertFalse(self.alert_kinds())
                self.assertFalse({v[1][0] for v in self.log if v[0] in ("resolve","expire")}&{"stop-outstanding","fenced-running"})

    def test_a_target_that_is_not_fenced_any_more_closes_the_alert_about_it(self):
        closed=("resolve",("fenced-running","primary","ops"))
        for vm in (self.vm,None):
            with self.subTest(vm=vm is not None),mock.patch.object(azure,"vm_show",return_value=vm):
                self.log.clear();self.assertIsNotNone(self.run_ops());self.assertIn(closed,self.log)
        self.log.clear()
        with mock.patch.object(config,"target",side_effect=config.ConfigError):self.run_ops()
        self.assertNotIn(closed,self.log)  # nobody knows the status

    def test_an_unreadable_status_keeps_the_stop_that_is_due(self):
        self.started=self.now-timedelta(hours=15)
        with mock.patch.object(config,"target",side_effect=config.ConfigError):self.run_ops()
        self.assertIn(("deallocate",),self.log)

    def test_decommission_alert(self):
        ops.ops_decommission("primary");self.assertNotIn("status",[v[0] for v in self.log])
        with mock.patch.object(config,"target",return_value={"status":"decommissioning"}):ops.ops_decommission("primary")
        self.assertIn("decommission-unreachable",self.alert_kinds())
        alert = next(v for v in self.log if v[0] == "alert")
        self.assertEqual(alert[1][2], self.now.date().isoformat())

    def test_handoff_alerts(self):
        for remaining,kind in ((23,"handoff-pending"),(2,"handoff-expiring"),(-1,"handoff-expired")):
            with self.subTest(remaining=remaining):
                self.log.clear();self.writes=[];self.records=[]
                self.vm["tags"].update({"sf-recovery-sha":"b"*40,"sf-recovery-until":(self.now+timedelta(hours=remaining)).isoformat()})
                self.run_ops();self.assertIn(kind,self.alert_kinds())
                self.assertFalse(any("/issues" in str(v) for v in context.github.call_args_list))

    def test_status_and_no_tag_writes(self):
        self.run_ops()
        self.assertEqual(len([v for v in self.log if v[0]=="status"]),1)
        self.assertIn("disk usage: not reported by the kit",self.status_text())
        azure.set_protocol_tags.assert_not_called();azure.set_maintenance.assert_not_called()
        azure.clear_recovery_tags.assert_not_called()
        # Issue 83 P-L: ph-ops never removes recovery tags; only ph-deploy reaches the remover.
        for name in ("ops.py","opscheck.py"):
            tree=ast.parse((TOOLS/"sfwf"/name).read_text())
            for node in ast.walk(tree):
                with self.subTest(file=name,line=getattr(node,"lineno",0)):
                    self.assertFalse(isinstance(node,ast.Attribute) and node.attr in ("clear_recovery_tags","_delete_tags","_write_tags"))
                    self.assertFalse(isinstance(node,ast.Name) and node.id in ("clear_recovery_tags","_delete_tags","_write_tags"))

    def test_setting_and_window(self):
        self.values.pop("timezone")
        self.run_ops();self.assertFalse(self.commands());self.assertIn("closed",self.status_text())
        with mock.patch.object(config,"load",return_value={"timezone":"UTC","headroom":10}):
            self.assertEqual(ops.setting("primary","timezone"),"UTC")
            self.assertEqual(ops.setting("primary","headroom"),100)
        self.values["timezone"]="bad/timezone";self.run_ops();self.assertIn("invalid timezone",self.status_text())

    def test_targets_independent(self):
        text=callers.header("ph-ops.yml")+stanza("ph-ops.yml","primary")+stanza("ph-ops.yml","other","b"*40)
        jobs=callers.parse(text,"ph-ops.yml")
        self.assertEqual(len(jobs),2);self.assertNotIn("needs:",text)
        self.assertNotEqual(jobs[0].uses,jobs[1].uses)
        self.assertEqual(opscheck.decide("a"*40,{"sf-approved-sha":"a"*40},self.now,gate_window_open=False)[0],"normal")
        self.assertEqual(opscheck.decide("b"*40,{"sf-approved-sha":"a"*40},self.now,gate_window_open=False)[0],"refuse")

    def test_workflow_shapes(self):
        for file in callers.CALLERS:
            with self.subTest(file=file):
                path=ROOT/".github/workflows"/file
                text=path.read_text();data,_=policy._load(text);jobs=data["jobs"]
                self.assertEqual(policy.check(path),[])
                self.assertEqual(set(data["on"]),{"workflow_call"});self.assertEqual(data["permissions"],{})
                inputs=data["on"]["workflow_call"]["inputs"]
                self.assertEqual(inputs["target"],{"type":"string","required":"false","default":""})
                self.assertEqual(set(inputs),{"environment","nonce","probe_only","target"}|({"action"} if file=="ph-power.yml" else {"delegation_probe"} if file=="ph-backup-verify.yml" else set()))
                expected_jobs={"probe","verify"} if file=="ph-backup-verify.yml" else {"probe","resolve","host"}|({"decommission"} if file=="ph-ops.yml" else {"dispatch"} if file=="ph-cost-guard.yml" else set())
                self.assertEqual(set(jobs),expected_jobs)
                for name,job in jobs.items():
                    kind="probe" if name=="probe" else "host" if name=="host" else "hostless"
                    env=dict(SF_JOB_KIND=kind,SF_IDENTITIES="ops" if name in ("probe","host","verify") else "",SF_WORKFLOW=file,GITHUB_TOKEN="${{ github.token }}")
                    env["SF_NONCE" if name=="probe" else "SF_TARGET"]=("${{ inputs.nonce }}" if name=="probe" else "${{ needs.resolve.outputs.target }}" if name in ("host","dispatch") else "${{ inputs.target }}")
                    self.assertEqual(job["env"],env)
                    self.assertEqual(job["runs-on"],"ubuntu-24.04")
                    perms={"contents":"read"}
                    if name in ("probe","host","verify"):perms.update({"id-token":"write","statuses":"read"})
                    if name in ("host","verify","decommission"):perms["issues"]="write"
                    if name=="host":perms.update({"actions":"read","pull-requests":"read"})
                    if name=="dispatch":perms["actions"]="write"
                    self.assertEqual(job["permissions"],perms)
                    self.assertEqual(job.get("environment"),"${{ inputs.environment }}" if name=="probe" else "ops" if name in ("host","verify") else None)
                    self.assertEqual(int(job["timeout-minutes"]),285 if name=="host" else 30 if name=="verify" else 5)
                if "host" in jobs:
                    self.assertEqual(jobs["host"]["concurrency"],policy.HOST_GROUP)
                    commands=[v["run"].split("sf-workflow.py ")[-1] for v in jobs["host"]["steps"][3:]]
                    self.assertEqual(commands,["login ops --side target","login ops --side vault"]+(["install age"] if file!="ph-cost-guard.yml" else [])+[file[3:-4]])
                if "dispatch" in jobs:
                    dispatch=jobs["dispatch"]
                    self.assertEqual(dispatch["needs"],["resolve","host"])
                    self.assertEqual(dispatch["if"],policy.COST_DISPATCH_IF)
                    self.assertEqual(jobs["host"]["outputs"],policy.COST_PARK_OUTPUT)
                    self.assertEqual(dispatch["steps"],jobs["host"]["steps"][:2]+[{"run":policy.CLI+"cost-dispatch"}])
                if "verify" in jobs:
                    self.assertNotIn("sf-host",text)
                    self.assertEqual([v["run"].split("sf-workflow.py ")[-1] for v in jobs["verify"]["steps"][3:]], ["backup-verify-preflight","login ops --side vault","backup-verify"])

    def test_host_job_ids(self):
        for file in callers.CALLERS:
            with self.subTest(file=file):
                data,_=policy._load((ROOT/".github/workflows"/file).read_text())
                if file!="ph-backup-verify.yml":self.assertNotIn("name",data["jobs"]["host"])
                else:self.assertFalse(any(j["env"]["SF_JOB_KIND"]=="host" for j in data["jobs"].values()))

    def test_caller_permission_table(self):
        tree=ast.parse((TOOLS.parent/"bootstrap/bootstrap.py").read_text())
        node=next(n for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="OPS_CALLER_PERMISSIONS" for t in n.targets))
        table=ast.literal_eval(node.value)
        for file in callers.CALLERS:
            with self.subTest(file=file):
                data,_=policy._load((ROOT/".github/workflows"/file).read_text());union={}
                for job in data["jobs"].values():
                    for key,level in job["permissions"].items():
                        if level=="write" or key not in union:union[key]=level
                expected={"contents":"read","id-token":"write","issues":"write","statuses":"read"}
                if file!="ph-backup-verify.yml":expected.update({"actions":"read","pull-requests":"read"})
                if file=="ph-cost-guard.yml":expected["actions"]="write"
                self.assertEqual(union,expected);self.assertEqual(table[file],expected)


REAL_HEALTH = runcmd.health  # the fixture replaces it


class CauseTests(Fixture, unittest.TestCase):
    """Status says why a check failed, in words of this code only."""

    def setUp(self):
        self.setup_fixture()

    def line(self, error):
        run = ops.Run("primary", "ph-ops.yml", lambda: self.now)
        run.duty("start", mock.Mock(side_effect=error))
        self.assertTrue(run.failed)
        return run.lines[-1]

    def test_a_failed_check_names_its_outcome_and_reason(self):
        for error, cause in (
                (context.WorkflowError("stop-failed", "deallocation not confirmed"), "stop-failed: deallocation not confirmed"),
                (context.WorkflowError("start-failed", "VM did not become running"), "start-failed: VM did not become running"),
                (context.WorkflowError("recipient-unproven", "recipient re-entry limit"), "recipient-unproven: recipient re-entry limit"),
                (context.WorkflowError("login-failed"), "login-failed"),
                (urllib.error.HTTPError("https://example.test/private", 429, "private", {}, None), "HTTP 429"),
                (cost.CostAuthz("cost-authz"), "CostAuthz"),
                (KeyError("example-private"), "KeyError")):
            with self.subTest(cause=cause):
                self.assertEqual(self.line(error), "start: failed: " + cause)

    def test_a_failed_check_never_shows_other_text(self):
        for hidden in ("config/targets/primary.json", "00000000-0000-0000-0000-000000000000", "operator@example.com", "token=abc",
                       "https://example.test", "example1", "two  spaces", "a line\nmore", "<!-- /sf-status -->", "x" * 61, "", None):
            with self.subTest(hidden=hidden):
                self.assertEqual(self.line(context.WorkflowError("refused", hidden, "the guidance")), "start: failed: refused")
                self.assertEqual(self.line(context.WorkflowError(hidden, hidden)), "start: failed: no reason that can be shown")
        self.assertEqual(self.line(RuntimeError("example private text")), "start: failed: RuntimeError")
        self.assertEqual(self.line(urllib.error.HTTPError("https://example.test", "private", "private", {}, None)), "start: failed: HTTPError")

    def test_the_status_issue_holds_the_cause(self):
        with mock.patch.object(azure, "vm_show", side_effect=context.WorkflowError("azure-error", "CLI request failed")):
            with self.assertRaises(context.WorkflowError):
                ops.ops("primary")
        self.assertIn("VM observation: failed: azure-error: CLI request failed", self.status_text())
        self.assertNotIn("journal", self.status_text())


class UpdateTests(Fixture, unittest.TestCase):
    """Issue 230: the line about the updates of the host, and the alert host-update."""

    def setUp(self):
        self.setup_fixture()

    def observe(self, result="ok", age=0, current=0, **changes):
        def date(hours):
            return None if hours is None else (self.now - timedelta(hours=hours)).isoformat()
        self.log.clear()
        self.kit["updates"] = {"result": result, "at": date(age), "current_at": date(current), "held": 0, "docker": True,
                               "security_updates": True, "reboot_waits": False} | changes
        self.assertIsNotNone(self.run_ops())
        return self.seen()

    def seen(self):
        lines = [line for line in self.status_text().splitlines() if line.startswith("updates: ")]
        alerted = [entry[1][4] for entry in self.log if entry[0] == "alert" and entry[1][0] == "host-update"]
        return lines, alerted, ("resolve", ("host-update", "primary", "ops")) in self.log

    def test_the_line_shows_the_age_and_a_waiting_restart(self):
        (line,), alerted, closed = self.observe(docker=False, held=2, security_updates=False, reboot_waits=True)
        day = self.now.strftime("%Y-%m-%d %H:%M UTC")
        self.assertEqual(line, f"updates: last complete run for Docker and Tailscale: {day}; last run: ok at {day}; Docker updates: off; "
                               "held packages: 2; security updates of Ubuntu: OFF; restart: waiting")
        self.assertEqual((alerted, closed), ([], True))

    def test_only_a_real_problem_opens_the_alert(self):
        ill, long, old = {"healthy": False, "checks": {}}, 15 * 24, "No update worked in the last 14 days"
        self.started = self.now - timedelta(hours=2)
        for result, age, current, health, problem in (
                ("failed", 0, 0, self.health, "did not end well"), ("unhealthy", 0, 0, ill, "still not healthy"), ("unhealthy", 0, 0, self.health, ""),
                ("running", 0, 0, ill, None), ("running", 2, 0, self.health, "was cut off"), ("postponed", 0, 24, self.health, ""),
                ("postponed", 0, long, self.health, old), ("postponed", long, long, self.health, old),
                ("ok", 13 * 24, 13 * 24, self.health, ""), ("ok", long, long, self.health, old), ("unhealthy", long, long, self.health, old)):
            with self.subTest(result=result, age=age, current=current, problem=problem):
                self.health = health
                _, alerted, closed = self.observe(result, age, current)
                self.assertEqual((len(alerted), closed), (1 if problem else 0, problem == ""))
                if problem:
                    self.assertIn(problem, alerted[0])

    def test_without_a_complete_update_the_14_days_count_from_the_first_run(self):
        def date(days):
            return (self.now - timedelta(days=days)).isoformat()
        never = "No update was complete on this server yet."  # an older record does not say when the first run was
        for changes, problem in (({"first_at": date(1)}, None), ({"first_at": date(15)}, "No update worked in the last 14 days"),
                                 ({"first_at": date(15), "current_at": date(1)}, None), ({}, never), ({"first_at": "free text"}, never)):
            with self.subTest(changes=changes):
                _, alerted, closed = self.observe("postponed", 0, None, **changes)
                self.assertEqual((len(alerted), closed), (1 if problem else 0, problem is None))
                if problem:
                    self.assertIn(problem, alerted[0])

    def test_the_health_counts_also_without_a_backup_or_restore_proof(self):
        # What the host prints, with its exit code: 1 after "healthy": false.
        for code, output, expected in ((1, '{"healthy":false,"checks":{}}', (1, False)), (0, '{"healthy":true,"checks":{}}', (0, True)),
                                       (1, "", (0, False)), (1, '{"healthy":true}', (0, False)), (4, '{"healthy":false}', (0, False))):
            def health(target, **options):
                with mock.patch.object(runcmd, "RunCommand") as command:
                    command.return_value.run.return_value = runcmd.CommandResult(code, output)
                    return REAL_HEALTH(target, **options)
            for state in (("uninitialized", None), ("unhealthy", "backup")):
                with self.subTest(code=code, output=output, state=state), mock.patch.object(ops, "host_state", return_value=state), \
                        mock.patch.object(runcmd, "health", side_effect=health):
                    _, alerted, closed = self.observe("unhealthy")
                    self.assertEqual((len(alerted), closed), expected)

    def test_a_long_run_does_not_take_an_ended_update_for_a_cut_off_one(self):
        self.kit["updates"] = {"result": "running", "at": self.now.isoformat()}
        run = ops.Run("primary", "ph-ops.yml", lambda: self.now + timedelta(hours=3))
        run.vm, run.kit, run.kit_at = {"id": "vm"}, self.kit, self.now + timedelta(minutes=5)
        with mock.patch.object(ops, "update_alert") as alert:
            ops.updates(run)
            alert.assert_not_called()
            run.kit_at = self.now + timedelta(hours=2)
            ops.updates(run)
            alert.assert_called_once()

    def test_an_old_run_changes_no_alert_just_after_a_start(self):
        # The server was off for long, or nobody knows since when it runs.
        self.started = self.now - timedelta(minutes=119)
        self.assertEqual(self.observe("ok", 15 * 24, 15 * 24)[1:], ([], False))
        self.log.clear()
        with mock.patch.object(azure, "start_time", side_effect=RuntimeError), mock.patch.object(ops, "read_receipts", side_effect=RuntimeError):
            self.run_ops()
        lines, alerted, closed = self.seen()
        self.assertEqual((len(lines), alerted, closed), (1, [], False))

    def test_wrong_values_or_no_report_change_no_alert(self):
        for changes in ({"result": "free text"}, {"result": ["ok"]}, {"at": "free text"}, {"at": 7}, {"at": 7, "held": "free text"}, {"result": None, "at": None, "current_at": None}):
            with self.subTest(changes=changes):
                lines, alerted, closed = self.observe(**{"docker": "free text", **changes})
                self.assertEqual((len(lines), alerted, closed), (1, [], False))
                self.assertNotIn("free text", self.status_text())
        for report in (None, "free text", 7):
            self.kit["updates"] = report
            self.log.clear(); self.run_ops()
            self.assertEqual(self.seen(), (["updates: not reported by the kit"], [], False))

    def test_the_alert_fails_no_run(self):
        with mock.patch.object(alerts, "open_or_update", side_effect=RuntimeError):
            self.observe("failed")
        self.assertIn("update alert: notification unavailable", self.status_text())


class MemoryTests(Fixture, unittest.TestCase):
    """Issue 213: the memory line of every run with a running host, and the alert memory-kill."""

    def setUp(self):
        self.setup_fixture()

    def observe(self, memory):
        """(memory lines, memory-kill alerts, whether it was closed) of a run that must stay green and leave the VM on."""
        self.log.clear()
        self.kit["memory"] = memory
        self.assertIsNotNone(self.run_ops())
        self.assertNotIn(("deallocate",), self.log)
        return self.seen()

    def seen(self):
        return ([line for line in self.status_text().splitlines() if line.startswith("memory: ")],
                [entry[1] for entry in self.log if entry[0] == "alert" and entry[1][0] == "memory-kill"],
                ("resolve", ("memory-kill", "primary", "ops")) in self.log)

    @staticmethod
    def report(paperclip=0, hermes=0, other=0, limit=5552):
        return {"paperclip": {"killed_7d": paperclip, "limit_mib": limit}, "hermes": {"killed_7d": hermes, "limit_mib": limit},
                "other": {"killed_7d": other}}

    def test_a_count_above_zero_opens_the_alert(self):
        application, whole = "The other application, if it is installed, kept running.", "the whole server ran out of memory."
        for counts, names, present, absent in (((2, 0, 0), "Paperclip 2.", application, whole), ((0, 1, 0), "Hermes 1.", application, whole),
                                               ((2, 1, 0), "Paperclip 2, Hermes 1.", "a job of that application was stopped", application),
                                               ((2, 0, 1), "Paperclip 2, outside the two applications 1.", whole, application),
                                               ((0, 0, 3), "outside the two applications 3.", whole, application),
                                               ((2, 1, 3), "Paperclip 2, Hermes 1, outside the two applications 3.", whole, application)):
            with self.subTest(counts=counts):
                lines, alerted, closed = self.observe(self.report(*counts))
                self.assertEqual(lines, ["memory: processes stopped in the last 7 days: paperclip {}, hermes {}, other {}; ".format(*counts)
                                         + "limit: paperclip 5552 MiB, hermes 5552 MiB"])
                ((kind, target, key, title, text),) = alerted
                self.assertEqual((target, key, title, closed), ("primary", "ops", "memory-kill: primary", False))
                self.assertIn(": " + names + "\n", text)
                self.assertIn(present, text)
                self.assertNotIn(absent, text)
                self.assertEqual("from before the upgrade" in text, counts[2] > 0)
                for part in ('docs/operator/first-deploy.md, "Change the size"', "docs/operator/alerts.md, memory-kill"):
                    self.assertIn(part, text)

    def test_no_stopped_process_closes_the_alert(self):
        lines, alerted, closed = self.observe(self.report(limit=None))
        self.assertEqual(lines, ["memory: processes stopped in the last 7 days: paperclip 0, hermes 0, other 0; limit: "
                                 "paperclip none or not running, hermes none or not running"])
        self.assertEqual((alerted, closed), ([], True))

    def test_a_host_without_a_report_changes_no_alert(self):
        self.assertEqual(self.observe(None), (["memory: not reported by the kit"], [], False))
        del self.kit["memory"]
        self.log.clear()
        self.assertIsNotNone(self.run_ops())
        self.assertEqual(self.seen(), (["memory: not reported by the kit"], [], False))
        self.kit = None
        self.log.clear(); self.run_ops()
        self.assertEqual(self.seen(), (["memory: no status from the host"], [], False))
        self.power_state = "deallocated"
        self.log.clear(); self.run_ops()
        self.assertEqual(self.seen(), ([], [], False))

    def test_a_vm_that_is_gone_closes_the_alert(self):
        with mock.patch.object(azure, "vm_show", return_value=None):
            self.log.clear(); self.run_ops()
            self.assertEqual(self.seen(), ([], [], True))
            with mock.patch.object(alerts, "resolve", side_effect=lambda kind, *args, **kw: self.assertNotEqual(kind, "memory-kill")):
                self.assertIsNotNone(self.run_ops())  # GitHub refuses it: the run stays green
            self.assertIn("memory alert: notification unavailable", self.status_text())
        with mock.patch.object(azure, "vm_show", side_effect=RuntimeError):
            self.log.clear(); self.run_ops()
            self.assertEqual(self.seen(), ([], [], False))

    def test_wrong_values_from_the_host_change_nothing(self):
        for value in (None, True, -1, 10**7 + 1, 10**400, 1.0, float("inf"), float("nan"), "2 <!-- free text -->", ["free text"], {"free text": 1}):
            with self.subTest(value=repr(value)[:20]):
                lines, alerted, closed = self.observe(self.report(value, value, value, value))
                limit = "none or not running" if value is None else "unknown"
                self.assertEqual(lines, ["memory: processes stopped in the last 7 days: paperclip unknown, hermes unknown, other unknown; "
                                         f"limit: paperclip {limit}, hermes {limit}"])
                self.assertEqual((alerted, closed), ([], False))
                self.assertNotIn("free text", self.status_text())
                # One wrong value hides no right one, and does not count as zero.
                _, alerted, closed = self.observe(self.report(value, 1, 0))
                self.assertIn(": Hermes 1.\n", alerted[0][4])
                self.assertNotIn("kept running", alerted[0][4])
                self.assertEqual(self.observe(self.report(0, value, 0))[1:], ([], False))
        for report in ("free text", 7, [], True, {}, {"paperclip": "free text", "hermes": 1, "other": None}, {"free text": {"killed_7d": 5}}):
            with self.subTest(report=report):
                lines, alerted, closed = self.observe(report)
                self.assertEqual((len(lines), alerted, closed), (1, [], False))
                self.assertNotIn("free text", self.status_text())

    def test_the_alert_fails_no_run_and_blocks_no_duty(self):
        def refuse(kind, *args, **kwargs):
            if kind == "memory-kill":
                raise RuntimeError("fixture")
        for name, count in (("open_or_update", 1), ("resolve", 0)):
            with self.subTest(name), mock.patch.object(alerts, name, side_effect=refuse):
                self.observe(self.report(count))
                self.assertIn("memory alert: notification unavailable", self.status_text())
                self.assertIn("handoff: checked", self.status_text())
        # A host that is due still stops, and the alert of that run is not lost.
        self.log.clear()
        self.kit["memory"], self.started = self.report(1), self.now - timedelta(hours=15)
        self.run_ops()
        self.assertIn(("deallocate",), self.log)
        self.assertEqual(len(self.seen()[1]), 1)


class PortScanTests(Fixture, unittest.TestCase):
    """Issue 39: ph-ops repeats the port scan of ph-deploy every week, while the server is on."""
    IP = "203.0.113.10"
    CLOSED = ("resolve", ("port-scan-open", "primary", "ops"))

    def setUp(self):
        self.setup_fixture()
        self.vm["tags"]["sf-public-ip"] = self.IP
        self.scans, self.open_ports, self.scan_exit, self.during = [], (), 0, None
        self.patch(mock.patch.object(azure, "blob_list", side_effect=self.listing))
        self.install = self.patch(mock.patch.object(install, "install"))
        self.patch(mock.patch.object(deploy, "_nmap", side_effect=self.nmap))

    def nmap(self, argv):
        self.scans.append(argv)
        self.log.append(("nmap",))
        if self.during:
            self.during()
        expected = 1000 if "--top-ports" in argv else 3
        return subprocess.CompletedProcess(argv, self.scan_exit, nmap_xml(self.IP, expected, self.open_ports if expected == 3 else ()), "")

    def listing(self, target, account, container, prefix="", *, identity=None):
        self.assertEqual((container, prefix, identity), ("backups", "receipts/primary/port-scan-" + self.vm["vmId"] + "-", "ops"))
        return [{"name": name, "properties": {"creationTime": data["scanned_at"]}} for name, data in self.writes if name.startswith(prefix)]

    def scanned(self, age):
        """Leave one record of an earlier scan."""
        self.writes[:] = [("receipts/primary/port-scan-" + self.vm["vmId"] + "-9-1.json", {"scanned_at": (self.now - age).isoformat()})]

    def observe(self):
        """(the lines, whether the run was green, whether a scan ran, whether it was stored) of one run."""
        self.log.clear(); self.scans.clear()
        before = len(self.writes)
        green = self.run_ops() is not None
        stored = [name for name, _ in self.writes[before:] if "/port-scan-" in name]
        return ([line for line in self.status_text().splitlines() if line.startswith("port scan: ")], green, bool(self.scans), bool(stored))

    def test_a_scan_runs_once_a_week_as_the_last_step(self):
        self.assertEqual(self.observe(), (["port scan: no open port"], True, True, True))
        self.assertEqual([argv[1:] for argv in self.scans], [[*args, "--host-timeout", "10m", self.IP] for args, _ in deploy.SCANS])
        self.install.assert_called_once_with("nmap", timeout=300)
        self.assertIn(self.CLOSED, self.log)
        names = [entry[0] if entry[0] != "resolve" else entry[1][0] for entry in self.log]
        self.assertGreater(names.index("nmap"), max(i for i, name in enumerate(names) if name in ("kit_status", "command", "dead-man", "expires")))
        for age, due in ((timedelta(hours=2), False), (timedelta(days=7, minutes=-1), False), (timedelta(days=7), True)):
            with self.subTest(age=age):
                self.scanned(age)
                lines, green, ran, stored = self.observe()
                self.assertEqual((green, ran, stored), (True, due, due))
                self.assertIn("no open port" if due else "not due", lines[0])
                self.assertEqual(self.CLOSED in self.log, due)

    def test_an_open_port_opens_the_alert_and_the_next_run_scans_again(self):
        self.scanned(timedelta(days=8))
        self.open_ports = (22, 443)
        for _ in range(2):
            lines, green, ran, stored = self.observe()
            self.assertEqual((lines, green, ran, stored), ([], False, True, False))
            ((kind, target, key, title, text),) = [entry[1] for entry in self.log if entry[0] == "alert"]
            self.assertEqual((kind, target, key, title), ("port-scan-open", "primary", "ops", "port-scan-open: primary"))
            self.assertIn("open public ports: 22,443.", text)
            self.assertNotIn(self.CLOSED, self.log)
            self.assertNotIn(("deallocate",), self.log)
        self.open_ports = ()
        self.assertEqual(self.observe(), (["port scan: no open port"], True, True, True))
        self.assertIn(self.CLOSED, self.log)

    def test_a_scan_that_is_not_complete_is_never_clean(self):
        cases = {"the scan fails": lambda: setattr(self, "scan_exit", 1),
                 "nmap cannot be installed": lambda: setattr(self.install, "side_effect", OSError),
                 "the server goes off": lambda: setattr(self, "during", lambda: setattr(self, "power_state", "deallocated")),
                 "the address is wrong": lambda: self.vm["tags"].update({"sf-public-ip": "--help"}),
                 "the date cannot be read": lambda: setattr(azure.blob_list, "side_effect", RuntimeError)}
        for name, change in cases.items():
            with self.subTest(name):
                self.scan_exit, self.during, self.power_state, self.install.side_effect = 0, None, "running", None
                self.vm["tags"]["sf-public-ip"] = self.IP
                self.scanned(timedelta(days=8))
                change()
                lines, green, _, stored = self.observe()
                self.assertEqual((len(lines), green, stored), (1, True, False))
                self.assertIn("NOT complete", lines[0])
                self.assertFalse([entry for entry in self.log if "port-scan-open" in str(entry[1:])])

    def test_a_scan_that_fails_for_two_weeks_makes_the_run_red(self):
        self.scan_exit = 1
        for age, green in ((timedelta(days=14), True), (timedelta(days=14, minutes=1), False)):
            with self.subTest(age=age):
                self.scanned(age)
                self.assertEqual(self.observe()[1], green)
            with self.subTest(age=age, record=None):
                self.writes.clear()
                self.vm["timeCreated"] = (self.now - age).isoformat()
                self.assertEqual(self.observe()[1], green)
        with self.subTest("an old server, and the records cannot be read once"):
            azure.blob_list.side_effect = RuntimeError
            self.assertEqual(self.observe()[:2], (["port scan: NOT complete, so it says nothing about the ports; the next run tries again"], True))

    def test_a_scan_does_not_start_when_it_cannot_run_or_would_delay_a_stop(self):
        def tag():
            del self.vm["tags"]["sf-public-ip"]
            self.vm["tags"]["sf-recovery-sha"] = "b" * 40
        cases = {"no address": (tag, "the address is not known; it is stored when the upgrade is finalized, or by a ph-deploy run at the approved release", {}),
                 "the server is off": (lambda: setattr(self, "power_state", "deallocated"), "the server is not on", {}),
                 "a stop is near": (lambda: setattr(self, "started", self.now - timedelta(hours=11, minutes=31)), "a stop or the end", {}),
                 "the job ends": (lambda: None, "a stop or the end", {"deadline": self.now + timedelta(minutes=29)}),
                 "the job ends, and nothing else asked for its end": (lambda: self.ends(minutes=29), "a stop or the end", {}),
                 "the end of the job is not known": (lambda: self.ends(None), "the end of this job is not known", {})}
        for name, (change, text, options) in cases.items():
            with self.subTest(name):
                self.power_state, self.started = "running", self.now - timedelta(hours=2)
                self.vm["tags"]["sf-public-ip"] = self.IP
                self.vm["tags"].pop("sf-recovery-sha", None)
                self.ends(minutes=270)
                self.log.clear(); self.install.reset_mock()
                change()
                self.run_ops(**options)
                self.assertIn("port scan: did not run: " + text, self.status_text())
                self.assertEqual(self.scans, [])
                self.install.assert_not_called()
                self.assertNotIn(("start",), self.log)
                self.assertNotIn(self.CLOSED, self.log)

    def ends(self, minutes):
        """The job ends in so many minutes. None: GitHub gives neither the start of the job nor that of the run."""
        ops.job_deadline.side_effect = RuntimeError if minutes is None else lambda target: self.now + timedelta(minutes=minutes)

    def valid_credential(self):
        """A credential that is still valid: then no other step of the run asks for the end of the job."""
        self.patch(mock.patch.object(ops, "remint", return_value=True))

    def test_a_due_scan_that_is_skipped_for_two_weeks_makes_the_run_red(self):
        self.valid_credential()
        cases = {"a stop is near": lambda: setattr(self, "started", self.now - timedelta(hours=11, minutes=31)),
                 "the job ends": lambda: self.ends(29), "the end of the job is not known": lambda: self.ends(None)}
        for name, change in cases.items():
            for age, green in ((timedelta(days=8), True), (timedelta(days=14), True), (timedelta(days=14, minutes=1), False)):
                with self.subTest(name, age=age):
                    self.started = self.now - timedelta(hours=2)
                    self.ends(270)
                    change()
                    self.scanned(age)
                    lines, result, ran, stored = self.observe()
                    self.assertIn("port scan: did not run: ", lines[0])
                    self.assertEqual((result, len(lines), ran, stored), (green, 1 if green else 2, False, False))
        with self.subTest("not due"):
            self.ends(None)
            self.scanned(timedelta(days=6))
            ops.job_deadline.reset_mock()
            self.assertEqual(self.observe()[1:], (True, False, False))
            ops.job_deadline.assert_not_called()

    def test_a_finalized_server_without_an_address_makes_the_run_red_after_two_weeks(self):
        del self.vm["tags"]["sf-public-ip"]
        for age, green in ((timedelta(days=14), True), (timedelta(days=14, minutes=1), False)):
            with self.subTest(age=age):
                self.scanned(age)
                lines, result, ran, _ = self.observe()
                self.assertIn("dispatch ph-deploy again", lines[0])
                self.assertEqual((result, len(lines), ran), (green, 1 if green else 2, False))
        with self.subTest("no record, and an old server"):
            self.writes.clear()
            self.vm["timeCreated"] = (self.now - timedelta(days=15)).isoformat()
            self.assertFalse(self.observe()[1])
        for name, change in (("the upgrade is not finalized", lambda: self.vm["tags"].update({"sf-recovery-sha": "b" * 40})),
                             ("only one recovery tag is left", lambda: self.vm["tags"].update({"sf-recovery-until": self.now.isoformat()})),
                             ("the upgrade has not run yet", lambda: self.vm["tags"].update({"sf-approved-sha": "b" * 40}))):
            with self.subTest(name):
                self.vm["tags"] = {"sf-approved-sha": "a" * 40, **{k: v for k, v in self.vm["tags"].items() if k in ("sf-delivery-recipient", "expires")}}
                change()
                lines, _, ran, _ = self.observe()
                self.assertEqual((len(lines), ran), (1, False))
                self.assertIn("it is stored when the upgrade is finalized", lines[0])

    def test_a_long_command_without_a_known_job_end_is_deferred_and_makes_the_run_red(self):
        self.ends(None)
        run = ops.Run("primary", "ph-ops.yml", lambda: self.now)
        with mock.patch.object(context, "github", side_effect=RuntimeError):
            self.assertFalse(run.affordable("backup"))
        self.assertEqual((run.failed, run.lines), (True, ["backup: deferred: job and run start metadata unavailable"]))

    def test_records_that_cannot_be_listed_make_the_run_red_through_the_dead_man_check(self):
        """The scan itself then stays without a date. The dead-man check lists the same container with the same login."""
        self.patch(mock.patch.object(ops, "read_receipts", REAL_READ_RECEIPTS))
        for listing, green in (([], True), (RuntimeError, False)):
            with self.subTest(green=green):
                azure.blob_list.side_effect = None if green else listing
                azure.blob_list.return_value = []
                self.assertEqual(self.observe()[1], green)
        self.assertIn("dead-man: failed", self.status_text())

    def test_the_alert_closes_when_the_server_is_gone(self):
        self.vm = None
        self.run_ops()
        self.assertIn(self.CLOSED, self.log)
        self.assertEqual(self.scans, [])


class Round3OpsTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.setup_fixture()

    def test_r3_transport_never_asserts_uninitialized(self):
        with mock.patch.object(runcmd, "kit_status", side_effect=runcmd.RunCommandTransportError):
            self.run_ops()
        self.assertIn("agent-unavailable", self.alert_kinds())
        self.assertNotIn("host-uninitialized", self.alert_kinds())

    def test_r3_bad_receipts_do_not_mask_runtime_or_stops(self):
        self.started = self.now - timedelta(hours=25)
        self.records = [("start-bad.json", {}), ("stop-bad.json", {"stopped_at":"bad"}),
            ("a"*32+".json", self.backup(completed_at=(self.now+timedelta(days=30)).isoformat())),
            ("b"*32+".json", self.backup(target="other")),
            ("c"*32+".json", self.backup(vm_id=RESOURCE+"other")),
            ("stop-good.json", dict(target="primary", vm_id=RESOURCE, stop_operation_id="good", stopped_at=self.now.isoformat()))]
        run = ops.Run("primary", "ph-ops.yml", lambda:self.now, self.sleep)
        run.vm = self.vm; run.power = "running"
        result = ops.dead_man(run)
        self.assertTrue(result["runtime_exceeded"])
        self.assertEqual(len(result["unmatched_stops"]), 1)
        self.assertIn("receipt", " ".join(run.lines).lower())

    def test_r3_start_time_fallback_and_unmatched_stop(self):
        self.records = [("start-old.json", dict(target="primary", vm_id=RESOURCE,
            started_at=(self.now-timedelta(hours=25)).isoformat())),
            ("stop-good.json", dict(target="primary", vm_id=RESOURCE,
            stop_operation_id="good", stopped_at=(self.now-timedelta(hours=26)).isoformat()))]
        with mock.patch.object(azure, "start_time", side_effect=RuntimeError):
            self.run_ops()
        self.assertIn(("deallocate",), self.log)
        self.assertIn("start receipt", self.status_text())
        self.log.clear(); self.records = self.records[:2]; self.writes.clear()
        self.records[1][1]["stopped_at"] = self.now.isoformat()
        run = ops.Run("primary","ph-ops.yml",lambda:self.now,self.sleep);run.vm=self.vm;run.power="running"
        with mock.patch.object(azure,"start_time",side_effect=RuntimeError):ops.dead_man(run)
        self.assertTrue(any(v[0]=="alert" and v[1][2]=="stop-good" for v in self.log))

    def test_a_stop_that_is_too_old_to_read_needs_a_later_stop_with_a_backup(self):
        def stopped(op, days):
            return ("stop-" + op + ".json", dict(target="primary", vm_id=RESOURCE, stop_operation_id=op, initialized=True,
                                                 stopped_at=(self.now - timedelta(days=days)).isoformat()))
        backup = self.backup(pre_stop="true", stop_operation_id="90-1", completed_at=(self.now - timedelta(days=3)).isoformat())
        covered = [stopped("90-1", 3), stopped("91-1", 1), (backup["backup_id"] + ".json", backup)]
        for name, records, keep in (("a later backup", covered, {"stop-90-1", "stop-91-1"}), ("no backup", covered[:2], None),
                                    ("a receipt that cannot be read", covered + [("stop-bad.json", {})], None)):
            with self.subTest(name):
                self.log.clear()
                self.records = records
                run = ops.Run("primary", "ph-ops.yml", lambda: self.now, self.sleep)
                run.vm, run.power = self.vm, "deallocated"
                ops.dead_man(run)
                self.assertEqual([v[1][3] for v in self.log if v[0] == "expire"], [] if keep is None else [keep])

    def test_r3_stale_running_recovers_before_stop(self):
        self.started = self.now-timedelta(hours=15)
        self.kit["last-op"] = {"operation":"backup", "phase":"running"}
        self.kit["service-op"] = {"operation":"backup", "phase":"running"}
        self.run_ops()
        cmds = [v[1] for v in self.commands()]
        self.assertIn(["sfctl", "recover"], cmds)
        self.assertIn(("deallocate",), self.log)
        self.assertLess(self.log.index(next(v for v in self.log if v[0]=="command" and v[1]==["sfctl","recover"])), self.log.index(("deallocate",)))

    def test_r3_wait_read_failures_still_reach_stop(self):
        self.started = self.now-timedelta(hours=15)
        self.vm["tags"]["sf-maintenance-until"] = (self.now+timedelta(minutes=2)).isoformat()
        with mock.patch.object(azure, "vm_tags", side_effect=RuntimeError), mock.patch.object(runcmd, "kit_status", side_effect=[self.kit, RuntimeError(), self.kit, self.kit]):
            self.run_ops()
        self.assertIn(("deallocate",), self.log)
        self.assertIn("tag refresh", self.status_text())

    def test_r3_unknown_power_keeps_independent_duties(self):
        with mock.patch.object(azure, "power_state", side_effect=RuntimeError), mock.patch.object(ops, "dead_man") as dead, mock.patch.object(ops,"worm") as worm, mock.patch.object(ops,"handoff") as handoff:
            self.run_ops()
        dead.assert_called_once(); worm.assert_called_once(); handoff.assert_called_once()
        self.assertTrue(self.status_text())

    def test_r3_missing_vm_read_keeps_independent_alerts(self):
        with mock.patch.object(azure, "vm_show", side_effect=RuntimeError), mock.patch.object(ops,"worm") as worm, mock.patch.object(ops,"dead_man") as dead:
            self.run_ops()
        worm.assert_called_once(); dead.assert_called_once()
        self.assertTrue(self.status_text())

    def test_r3_sas_binding_and_delivery_bookkeeping(self):
        valid = dict(target="primary", vm_id=RESOURCE, vm_guid=self.vm["vmId"],
            recipient_fp=envelope.fingerprint(RECIPIENT), minted_at=self.now.isoformat(),
            expires_at=(self.now+timedelta(days=5)).isoformat())
        for key, value in (("target","other"), ("vm_guid",str(uuid.UUID(int=9))), ("recipient_fp","wrong"),
                           ("minted_at",(self.now+timedelta(days=1)).isoformat())):
            with self.subTest(key=key):
                self.records=[("sas-old.json",dict(valid, **{key:value}))]
                self.log.clear();self.writes.clear()
                self.run_ops()
                self.assertTrue(self.commands())
        self.kit={"last-op":{"operation":"restore","phase":"complete","completed_at":self.now.isoformat()}}
        self.records=[];self.log.clear()
        with mock.patch.object(azure,"blob_write",side_effect=RuntimeError):
            self.run_ops()
        self.assertTrue(any(v[1][0]=="backup.sh" for v in self.commands()))
        self.assertNotIn("host-first-backup-failed", self.alert_kinds())
        self.assertIn("SAS receipt", self.status_text())

    def test_r3_job_start_falls_back_to_run_created_at(self):
        with mock.patch.object(ops,"job_deadline",side_effect=RuntimeError), mock.patch.object(context,"github",return_value={"created_at":(self.now-timedelta(minutes=5)).isoformat()}):
            self.started=self.now-timedelta(hours=15)
            self.run_ops()
        self.assertTrue(any(v[1][:3]==["backup.sh","--reason","pre-stop"] for v in self.commands()))
        self.assertIn("run creation", self.status_text())

    def test_r3_deallocation_margin_takes_second_backup(self):
        self.started=self.now-timedelta(hours=15); self.backup_age=timedelta(minutes=12)
        self.run_ops()
        self.assertEqual(sum(v[1][0]=="backup.sh" for v in self.commands()), 2)

    def test_r3_receipt_download_window_and_cache(self):
        items=[]
        for day in range(400):
            items.append({"name":f"receipts/primary/start-{day}.json", "properties":{
                "contentLength":100,"creationTime":(self.now-timedelta(days=day)).isoformat()}})
        items.append({"name":"receipts/primary/pin-other.json","properties":{"contentLength":100,"creationTime":self.now.isoformat()}})
        downloads=[]
        def download(*args,**kw):
            downloads.append(args);Path(args[args.index("--file")+1]).write_text('{}')
        with mock.patch.object(ops,"read_receipts",REAL_READ_RECEIPTS), mock.patch.object(azure,"blob_list",return_value=items) as listing, mock.patch.object(azure,"az",side_effect=download):
            run=ops.Run("primary","ph-ops.yml");run.vm=self.vm
            self.assertEqual(run.now(), self.now)
            run.records();run.records()
        listing.assert_called_once()
        self.assertLessEqual(len(downloads),48)
        self.assertGreater(len(downloads),0)

    def test_hung_receipt_downloads_do_not_block_a_due_stop(self):
        # Every older download hangs. The current start is read first, and the rest ends at the time limit.
        begin=self.now-timedelta(hours=13)
        start=dict(target="primary",vm_id=RESOURCE,started_at=begin.isoformat(),stop_due_at=(begin+timedelta(hours=12)).isoformat())
        def item(name,created):
            return {"name":"receipts/primary/"+name,"properties":{"contentLength":100,"creationTime":created.isoformat()}}
        items=[item(f"stop-{n}-1.json",self.now-timedelta(days=40,minutes=n)) for n in range(1,201)]+[item("start-900-1.json",begin)]
        spent=[0]
        def download(*args,**kw):
            if "receipts/primary/start-900-1.json" not in args:
                spent[0]+=120;raise subprocess.TimeoutExpired("az",120)
            Path(args[args.index("--file")+1]).write_text(json.dumps(start))
        with (mock.patch.object(ops,"read_receipts",REAL_READ_RECEIPTS),mock.patch.object(azure,"blob_list",return_value=items),
              mock.patch.object(azure,"az",side_effect=download),mock.patch.object(azure,"start_time",side_effect=RuntimeError),
              mock.patch.object(ops.time,"monotonic",side_effect=lambda:spent[0])):
            run=ops.Run("primary","ph-ops.yml",lambda:self.now,self.sleep);run.vm=self.vm;run.power="running"
            self.assertTrue(ops.stop_due(run))
            self.assertTrue(ops.unreadable(run))
        self.assertEqual(len(run.records()),201)
        self.assertLessEqual(spent[0],20*60)

    def test_backup_receipts_reach_one_window_further_back(self):
        horizon=self.now-timedelta(days=47)
        items=[{"name":"receipts/primary/"+name,"properties":{"contentLength":2,"creationTime":(horizon-timedelta(minutes=age)).isoformat()}}
               for name,age in (("stop-1-1.json",-1),("stop-2-1.json",1),("start-2-1.json",1),("backup-1-1-"+"a"*32+".json",14),
                                ("a"*32+".json",19),("b"*32+".json",21))]
        with mock.patch.object(azure,"blob_list",return_value=items),mock.patch.object(azure,"az",
                side_effect=lambda *args,**kw:Path(args[args.index("--file")+1]).write_text("{}")):
            names=[name for name,_ in REAL_READ_RECEIPTS("primary",now=self.now)]
        self.assertEqual(names,["stop-1-1.json","backup-1-1-"+"a"*32+".json","a"*32+".json"])

    def test_r3_workflow_sha_alerts_and_handoff_are_independent(self):
        self.sha="b"*40; self.run_ops()
        mismatch=next(v for v in self.log if v[0]=="alert" and v[1][0]=="sha-mismatch")
        self.assertEqual(mismatch[1][2],"ops-ph-ops")
        self.sha="a"*40;self.log.clear()
        def contents(path, *args, **kwargs):
            file=path.split("/workflows/")[1].split("?")[0]
            permissions={"contents":"read","id-token":"write","issues":"write","statuses":"read"}
            if file=="ph-cost-guard.yml":permissions["actions"]="write"
            text=callers.header(file)+stanza(file,sha="b"*40 if file=="ph-power.yml" else "a"*40,permissions=permissions)
            return {"content":base64.b64encode(text.encode()).decode()}
        with mock.patch.object(context,"github",side_effect=contents):self.run_ops()
        self.assertIn("handoff-pending",self.alert_kinds())


    def test_r3_first_sight_backup_updates_shared_receipt_cache(self):
        self.kit={"last-op":{"operation":"restore","phase":"complete","completed_at":self.now.isoformat()}}
        self.records=[("start-old.json",dict(target="primary",vm_id=RESOURCE,
            started_at=(self.now-timedelta(hours=30)).isoformat()))]
        self.run_ops()
        self.assertEqual(sum(v[0]=="read_receipts" for v in self.log),1)
        self.assertFalse(any(v[0]=="alert" and v[1][:3]==("dead-man","primary","runtime") for v in self.log))


    def test_r3_absent_vm_succeeds_without_evaluating_receipts(self):
        with mock.patch.object(azure,"vm_show",return_value=None):
            self.assertIsNotNone(self.run_ops())
        self.assertIn("no VM",self.status_text())
        self.assertFalse(self.commands())
        self.assertNotIn("read_receipts",[v[0] for v in self.log])


REAL_READ_RECEIPTS,REAL_KIT_STATUS=ops.read_receipts,runcmd.kit_status


class SessionTests(unittest.TestCase):
    def test_session_split(self):
        from sfwf import cost, selfref
        from test_sfwf_config import target_config, guid
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);binary=root/"az";binary.write_bytes((TOOLS/"tests/fixtures/ops/az.py").read_bytes());binary.chmod(0o755)
            target=root/"target";vault=root/"vault";target.mkdir(mode=0o700);vault.mkdir(mode=0o700)
            vm=dict(id=RESOURCE,location="uksouth",vmId=guid(2),timeCreated=(NOW-timedelta(days=2)).isoformat(),tags={"sf-approved-sha":"a"*40,"sf-delivery-recipient":RECIPIENT+";vm="+guid(2)})
            record=dict(target="primary",vm_id=RESOURCE,success=True,data_backup=True,completed_at=NOW.isoformat(),backup_id=uuid.UUID(int=10).hex,blob="backups/paperclip-hermes-20261130T120000Z-abcd.tar.age",sha256="a"*64,size=100)
            db=root/"db.json";log=root/"calls.jsonl"
            db.write_text(json.dumps(dict(vm=vm,power="running",started=(NOW-timedelta(hours=1)).isoformat(),kit={"last-backup":record,"last-op":None},recipient=RECIPIENT,commands={},blobs={})))
            env=dict(SF_JOB_KIND="host",SF_TARGET="primary",GITHUB_RUN_ID="100",GITHUB_RUN_ATTEMPT="1",GITHUB_JOB="host",RUNNER_TEMP=directory,
                     OPS_AZ_DB=str(db),OPS_AZ_LOG=str(log),PATH=directory+os.pathsep+os.environ["PATH"])
            cfg=target_config();cfg.update(subscription_resource_id="/subscriptions/"+guid(1),resource_group_name="rg-example")
            cfg["client_ids"]["target"]["ops"]=guid(20);cfg["client_ids"]["vault"]["ops"]=guid(21)
            for side,path,client in (("TARGET",target,guid(20)),("VAULT",vault,guid(21))):
                env["SF_AZURE_PRIMARY_OPS_"+side+"_DIR"]=str(path);env["SF_AZURE_PRIMARY_OPS_"+side+"_CLIENT_ID"]=client
            with mock.patch.object(ops,"_utcnow",return_value=NOW),mock.patch.dict(os.environ,env),mock.patch.dict(azure.LOGINS,{},clear=True),mock.patch.object(config,"target",return_value=cfg),mock.patch.object(config,"instance",return_value={"prefix":"example","age_recipient":RECIPIENT}),mock.patch.object(config,"load",return_value={}),mock.patch.object(ops,"gate_window_open",return_value=False),mock.patch.object(selfref,"verify",return_value={"workflow_sha":"a"*40}),mock.patch.object(ops.Notifications,"open"),mock.patch.object(ops.Notifications,"resolve"),mock.patch.object(envelope,"encrypt",return_value=envelope.Ciphertext(b"age-encryption.org/v1\nfixture")):
                run=ops.Run("primary","ph-ops.yml",lambda:NOW,deadline=NOW+timedelta(minutes=270))
                self.assertTrue(run.begin())
                def sas(t,a,c,**kw):
                    self.assertEqual(kw["permissions"],"cw")
                    return azure.az("storage","container","generate-sas",target=t,identity="ops",side="vault")
                with mock.patch.object(azure,"user_delegation_sas",side_effect=sas):self.assertTrue(ops.remint(run))
                ops.stop(run)
                self.assertTrue(REAL_READ_RECEIPTS("primary"))
                # Cost's base transport obtains the token from the target session.
                with mock.patch.object(cost,"_request",return_value={"properties":{}}):
                    cost.query("primary",{});cost.forecast("primary",{})
            calls=[json.loads(line) for line in log.read_text().splitlines()]
            for call in calls:
                with self.subTest(args=call["args"][:3]):
                    self.assertEqual(call["directory"],str(vault if call["args"][0]=="storage" else target))
                    self.assertNotIn("tag",call["args"][:1])
            creates=[c for c in calls if c["args"][:3]==["vm","run-command","create"]]
            deletes=[c for c in calls if c["args"][:3]==["vm","run-command","delete"]]
            self.assertGreater(len(creates),3);self.assertEqual(len(creates),len(deletes))
            self.assertFalse(json.loads(db.read_text())["commands"])
            self.assertNotIn("BACKUP_CONTAINER_SAS_URL",log.read_text())


class OperatorPagesTests(unittest.TestCase):
    """The operator pages quote the workflows' own texts and know every alert."""

    @staticmethod
    def page(name):
        return " ".join((ROOT / name).read_text(encoding="utf-8").split())

    def test_the_alert_page_explains_every_alert(self):
        rows = [line.split("|") for line in (ROOT / "docs/operator/alerts.md").read_text(encoding="utf-8").splitlines()
                if line.startswith("| `")]
        self.assertEqual([row for row in rows if len(row) != 6 or not all(cell.strip() for cell in row[1:5])], [])
        listed = " ".join(row[1] for row in rows) + self.page("docs/operator/alerts.md").split("## Names that you do not get", 1)[1]
        self.assertEqual([kind for kind in sorted(alerts.KINDS) if "`" + kind + "`" not in listed], [])

    def test_the_pages_quote_the_missing_forecast(self):
        text = str(ops.NoForecast())
        self.assertIn(text + ". Evaluation failed closed.", self.page("docs/operator/cost.md"))
        for name in ("live-checks.md", "alert-drills.md"):
            with self.subTest(name):
                self.assertIn("`" + text.split(". ")[0] + ".`", self.page("docs/operator/" + name))

    def test_the_guide_quotes_the_refused_start_and_the_removed_disk(self):
        for source, parts, name in (
                ("ops.py", ("start: refused: command outside the authorized mode", "; the handoff after an upgrade is not "
                            "complete: finish it (docs/operator/upgrade.md, step 6), then start again"), "live-checks.md"),
                ("deploy.py", ("first install: continuing after a host apply that created no VM; the data disk ", "is gone"), "first-deploy.md")):
            with self.subTest(name):
                code = (TOOLS / "sfwf" / source).read_text(encoding="utf-8")
                for part in parts:
                    self.assertIn('"' + part + '"', code)
                self.assertIn("`" + "".join(parts) + "`", self.page("docs/operator/" + name))

    def test_the_texts_about_a_fenced_server_name_headings_of_the_guide(self):
        headings = [line.lstrip("# ") for line in (ROOT / "docs/operator/restore.md").read_text(encoding="utf-8").splitlines() if line.startswith("#")]
        self.assertIn(str(config.inactive("demo", "fenced")).split('"')[1], headings)
        self.assertIn('\\"Cases 1 and 2: "\n            "make a replacement server\\", step 2', (TOOLS / "sfwf/ops.py").read_text(encoding="utf-8"))
        self.assertIn("Cases 1 and 2: make a replacement server", headings)

    def test_the_kit_readme_names_no_check_that_the_operator_cannot_find(self):
        self.assertNotRegex(self.page("hosting/paperclip-hermes/kit/README.md"), r"pilot step|\bL[1-9]\b")


from test_sfwf_config import FakeAPITestCase


class HandoffAPITests(FakeAPITestCase):
    def test_handoff_ignores_deleted_or_closed_notifications(self):
        for prior in ("deleted","closed"):
            with self.subTest(prior=prior):
                issues=[] if prior=="deleted" else [{"number":1,"user":{"login":"github-actions[bot]"},"state":"closed","body":"<!-- sf-alert kind=handoff-pending target=primary key=ops -->\nold"}]
                def respond(method,path,body):
                    if "/contents/" in path:
                        file=path.split("/workflows/")[1].split("?")[0]
                        permissions={"contents":"read","id-token":"write","issues":"write","statuses":"read"}
                        if file=="ph-cost-guard.yml":permissions["actions"]="write"
                        return 200,{"content":base64.b64encode((callers.header(file)+stanza(file,sha="b"*40,permissions=permissions)).encode()).decode()}
                    if method=="GET":return 200,copy.deepcopy(issues)
                    if method=="POST":
                        issue=dict(body,number=len(issues)+1,user={"login":"github-actions[bot]"});issues.append(issue);return 201,issue
                    issue=next(v for v in issues if str(v["number"])==path.rsplit("/",1)[1]);issue.update(body);return 200,issue
                self.respond=respond
                run=ops.Run("primary","ph-ops.yml",lambda:NOW,deadline=NOW+timedelta(minutes=270))
                run.vm={"tags":{"sf-approved-sha":"a"*40,"sf-recovery-sha":"b"*40,"sf-recovery-until":(NOW+timedelta(hours=22)).isoformat()}}
                with mock.patch.object(context,"trusted_config_sha",return_value="c"*40), mock.patch.object(selfref,"verify",return_value={"workflow_repository":callers.SOURCE}):ops.handoff(run)
                self.assertTrue(any(v["state"]=="open" and "kind=handoff-pending" in v["body"] for v in issues))
                content_calls=[v for v in self.calls if "/contents/" in v[1]]
                self.assertTrue(content_calls)
                self.assertIn("ref="+"c"*40,content_calls[-1][1])

    def test_job_deadline_from_attempt_metadata(self):
        self.respond=lambda *args:(200,{"jobs":[{"name":"target-primary / host","started_at":NOW.isoformat()}]})
        with mock.patch.dict(os.environ,GITHUB_RUN_ID="100",GITHUB_RUN_ATTEMPT="1",GITHUB_JOB="host"):
            self.assertEqual(ops.job_deadline("primary"),NOW+timedelta(minutes=270))
            self.assertIn("/attempts/1/jobs?",self.calls[-1][1])
            for jobs in ([],[{"name":"target-primary / host","started_at":"bad"}], [{"name":"target-primary / host","started_at":NOW.isoformat()}]*2):
                with self.subTest(jobs=jobs):
                    self.respond=lambda *args:(200,{"jobs":jobs})
                    with self.assertRaises((ValueError,TypeError)):ops.job_deadline("primary")


class ReceiptAlertAPITests(FakeAPITestCase):
    def test_r3_notifications_list_once_and_do_not_patch_closed_issues(self):
        issues=[dict(number=i+1,state="closed",user={"login":"github-actions[bot]"},
            body=alerts._marker("dead-man","primary",f"stop-{i}")+"\nold") for i in range(10)]
        def respond(method,path,body):
            if method=="GET":return 200,copy.deepcopy(issues)
            issue=next(v for v in issues if str(v["number"])==path.rsplit("/",1)[1])
            issue.update(body);return 200,issue
        self.respond=respond
        run=ops.Run("primary","ph-ops.yml",lambda:NOW)
        for i in range(10):run.clear("dead-man",f"stop-{i}")
        run.finding("dead-man","Still missing a backup.","stop-0")
        run.finding("dead-man","Still missing a backup.","stop-0")
        self.assertEqual(sum(method=="GET" for method,*_ in self.calls),1)
        patches=[(path,body) for method,path,body,_ in self.calls if method=="PATCH"]
        self.assertEqual(len(patches),1)
        self.assertEqual(patches[0][1]["state"],"open")

    def test_the_memory_alert_writes_only_when_something_changes(self):
        issues=[]
        def respond(method,path,body):
            if method=="GET":return 200,copy.deepcopy(issues)
            if method=="POST":
                self.assertTrue(path.endswith("/issues"))  # no comment
                issues.append(dict(body,number=1,user={"login":"github-actions[bot]"}));return 201,issues[0]
            issues[0].update(body);return 200,issues[0]
        self.respond=respond
        def writes(count):
            self.calls.clear()
            run=ops.Run("primary","ph-ops.yml",lambda:NOW)
            run.vm={"id":RESOURCE}
            run.kit={"memory":{name:{"killed_7d":count if name=="hermes" else 0} for name in ("paperclip","hermes","other")}}
            ops.memory(run)
            self.assertFalse(run.failed)
            return [method for method,*_ in self.calls if method!="GET"]
        self.assertEqual((writes(2),issues[0]["state"]),(["POST"],"open"))
        self.assertEqual(writes(2),[])
        self.assertEqual(writes(3),["PATCH"]);self.assertIn("Hermes 3.",issues[0]["body"])
        issues[0]["state"]="closed"  # by hand: the count cannot tell an old stop from a new one
        self.assertEqual((writes(3),issues[0]["state"]),(["PATCH"],"open"))
        self.assertEqual((writes(0),issues[0]["state"]),(["PATCH"],"closed"))
        self.assertEqual(writes(0),[])

    def test_only_a_newer_backup_of_this_vm_closes_backup_failed(self):
        issues=[]
        def respond(method,path,body):
            if method=="GET":return 200,copy.deepcopy(issues)
            if method=="POST":
                issues.append(dict(body,number=1,user={"login":"github-actions[bot]"}));return 201,issues[0]
            issues[0].update(body);return 200,issues[0]
        self.respond=respond
        failed=NOW-timedelta(hours=4)
        def fail(at):
            ops.backup_failed(ops.Run("primary","ph-power.yml",lambda:at),"Pre-stop data backup failed; deallocation will continue.")
        def check(backup,created=NOW-timedelta(days=2)):
            """The state of the issue after a ph-ops run that read this backup."""
            run=ops.Run("primary","ph-ops.yml",lambda:NOW,always_on_cache=False,power="deallocated")
            run.vm={"id":RESOURCE,"timeCreated":created.isoformat()}
            backups=[dict(target="primary",vm_id=RESOURCE,completed_at=at.isoformat(),backup_id=uuid.uuid4().hex) for at in (failed-timedelta(days=1),backup)]
            with (mock.patch.object(ops.Run,"groups",return_value=(backups,[],[])),mock.patch.object(ops,"configured",return_value=24),
                  mock.patch.object(ops.receipts,"migration_map",return_value=None)):
                ops.dead_man(run)
            return issues[0]["state"]
        hour=timedelta(hours=1)
        fail(failed)
        text=issues[0]["body"]
        self.assertEqual(check(failed-hour),"open")
        self.assertEqual(check(failed),"open")
        self.assertEqual(check(failed+hour,created=failed+hour/2),"open")  # the failure is of an earlier VM with the same ID
        for unknown in (text.replace("Failed at ","At "),text.replace("+00:00",""),text.replace("2026","9")):
            issues[0]["body"]=unknown
            self.assertEqual(check(failed+hour),"open")
        issues[0]["body"]=text
        fail(failed+2*hour)  # the same failure again: its time is new
        self.assertEqual(check(failed+hour),"open")
        self.assertEqual(check(failed+3*hour),"closed")
        self.assertIn("Closed: this server has a newer data backup, from 2026-11-30T11:00:00+00:00.",issues[0]["body"])
        self.calls.clear()
        self.assertEqual(check(failed+3*hour),"closed")
        self.assertNotIn("PATCH",[method for method,*_ in self.calls])

    def test_r3_notifications_reopen_canonical_before_closing_duplicate(self):
        marker=alerts._marker("dead-man","primary","runtime")
        issues=[dict(number=n,state=state,user={"login":"github-actions[bot]"},body=marker+"\nold")
                for n,state in ((1,"closed"),(2,"open"))]
        def respond(method,path,body):
            if method=="GET":return 200,copy.deepcopy(issues)
            return 200,{}
        self.respond=respond
        run=ops.Run("primary","ph-ops.yml",lambda:NOW)
        run.finding("dead-man","Runtime exceeded.","runtime")
        patches=[(path,body["state"]) for method,path,body,_ in self.calls if method=="PATCH"]
        self.assertEqual(patches,[("/repos/example-org/example-instance/issues/1","open"),
                                  ("/repos/example-org/example-instance/issues/2","closed")])


class DrillCapTests(Fixture, unittest.TestCase):
    """PR12 E.1: a drill target is due at its observed start plus 3 h (ops.stop_due)."""

    def setUp(self):
        self.setup_fixture()

    def run_drill(self, *, drill, uptime, initialized=True):
        self.log.clear()
        self.power_state = "running"
        self.started = self.now - uptime
        if not initialized:
            self.kit = {"last-op": None, "last-backup": None, "github-token": None, "service-op": None}
        with mock.patch.object(ops, "drill_valid", return_value=drill):
            self.run_ops()
        return [entry for entry in self.commands() if entry[1][0] == "backup.sh" and "pre-stop" in entry[1]]

    def test_drill_cap(self):
        with self.subTest("2:59 not due"):
            self.assertEqual(self.run_drill(drill=True, uptime=timedelta(hours=3) - timedelta(minutes=1)), [])
            self.assertNotIn(("deallocate",), self.log)
        with self.subTest("3:00 due, initialized: pre-stop backup then deallocate"):
            backups = self.run_drill(drill=True, uptime=timedelta(hours=3))
            self.assertTrue(backups, self.log)
            self.assertIn(("deallocate",), self.log)
            self.assertLess(self.log.index(backups[0]), self.log.index(("deallocate",)))
        with self.subTest("3:00 due, uninitialized: no backup, deallocate"):
            self.assertEqual(self.run_drill(drill=True, uptime=timedelta(hours=3), initialized=False), [])
            self.assertIn(("deallocate",), self.log)
        with self.subTest("non-drill at 3 h not due"):
            self.setup_fixture()
            self.assertEqual(self.run_drill(drill=False, uptime=timedelta(hours=3)), [])
            self.assertNotIn(("deallocate",), self.log)
        with self.subTest("name match without a valid drill record at 3 h not due"):
            self.setup_fixture()
            with mock.patch.object(config, "is_drill", return_value=True):
                self.assertEqual(self.run_drill(drill=False, uptime=timedelta(hours=3)), [])
            self.assertNotIn(("deallocate",), self.log)

    def run_named(self, entry):
        # The real ops.drill_valid: the instance drill_target names this target.
        self.setup_fixture()
        self.values.update(drill_target="primary", vault_subscription_id=VAULT_SUB)
        self.log.clear()
        self.started = self.now - timedelta(hours=3)
        with mock.patch.object(config, "is_drill", return_value=True), \
                mock.patch.object(config, "target", return_value=entry):
            self.run_ops()

    def test_drill_cap_needs_the_drill_record(self):
        with self.subTest("drill_target names a non-drill target: not due at 3 h"):
            self.run_named({"status": "active", "subscription_resource_id": "/subscriptions/other",
                            "resource_group_name": "rg-example"})
            self.assertNotIn(("deallocate",), self.log)
        with self.subTest("active drill record in the vault subscription and drill group: due at 3 h"):
            self.run_named({"status": "active", "is_drill": True, "resource_group_name": "rg-example-drill",
                            "subscription_resource_id": "/subscriptions/" + VAULT_SUB.upper()})
            self.assertIn(("deallocate",), self.log)
