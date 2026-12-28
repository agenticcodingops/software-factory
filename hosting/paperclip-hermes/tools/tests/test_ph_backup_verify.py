"""Metadata/header-only verification and refusal before credential use."""

import contextlib
import copy
from datetime import timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock
import urllib.error
import uuid

from test_ph_ops import Fixture, RESOURCE, TOOLS
from sfwf import alerts, azure, backupcheck, config, context, ops


REAL_EXPIRE = ops.Notifications.expire


def guid(n):
    return str(uuid.UUID(int=n))


def load_cli():
    spec = importlib.util.spec_from_file_location("ph_backup_verify_cli", TOOLS / "sf-workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackupVerifyTests(Fixture,unittest.TestCase):
    def setUp(self):
        self.setup_fixture()
        self.metadata={key:"fixture" for key in backupcheck.METADATA}
        self.metadata.update(target="primary",vm_id=RESOURCE,completed_at=self.now.isoformat())
        self.header=b"age-encryption.org/v1\nfixture"
        self.downloads=[];self.properties={"properties":{"contentLength":100},"metadata":self.metadata}
        self.props=self.patch(mock.patch.object(azure,"blob_properties",side_effect=lambda *a,**k:copy.deepcopy(self.properties)))
        self.patch(mock.patch.object(azure,"az",side_effect=self.download))
        self.old_receipts={}  # receipts from before the horizon of ops.read_receipts
        self.patch(mock.patch.object(azure,"blob_list",side_effect=lambda t,a,c,prefix,**k:[
            {"name":prefix+name,"properties":{"contentLength":len(json.dumps(value))}} for name,value in self.old_receipts.items()] if prefix=="receipts/primary/" else [
            {"name":v["blob"],"properties":{"creationTime":v["completed_at"]}}
            for n,v in self.records if "blob" in v]))
        self.records=[(self.backup()["backup_id"]+".json",self.backup())]

    def download(self,*args,**kw):
        name=args[args.index("--name")+1]
        if name.startswith("receipts/primary/"):
            Path(args[args.index("--file")+1]).write_text(json.dumps(self.old_receipts[name.removeprefix("receipts/primary/")]));return
        self.downloads.append((args,kw));self.assertIn("--start-range",args);self.assertIn("--end-range",args)
        self.assertEqual(args[args.index("--start-range")+1],"0");self.assertEqual(args[args.index("--end-range")+1],"63")
        Path(args[args.index("--file")+1]).write_bytes(self.header)

    def verify(self):
        try:return backupcheck.verify("primary")
        except context.WorkflowError as exc:
            self.assertEqual(exc.outcome,"ops-failed");return None

    def fencing(self):
        """A vault move in fencing with this target fenced: the probe still selects the source (6.2)."""
        destination = dict(subscription_id=guid(20), tenant_id=guid(21), account="destinationbackups", container="backups",
                           state_account_name="destinationstate", staging_account="destinationstaging",
                           client_ids={k: guid(n) for k, n in (("plan", 22), ("ops", 23), ("deploy", 24), ("restore", 25), ("mint", 26))})
        self.values.update(vault_subscription_id=guid(30), vault_tenant_id=guid(21),
                           vault_move=dict(state="fencing", destination=destination, barrier_probe_limit_hours=24))
        manifest = dict(target="primary", destination_account="destinationbackups", blob="receipts/primary/vault-fence-7-1.json",
                        fenced_at="2026-11-29T12:00:00+00:00", run_id="7", attempt="1", workflow_sha="b" * 40, vm_id=RESOURCE)
        loads = self.config_load
        self.patch(mock.patch.object(config, "load", side_effect=lambda path: manifest if path == "config/receipts/vault-fence-primary.json" else loads(path)))
        config.SELECTIONS.clear()
        self.addCleanup(config.SELECTIONS.clear)

    def test_an_archive_that_a_vault_switch_renamed_is_checked_under_its_new_name(self):
        # Issue 93: the receipts keep the old name, and the destination vault has only the new one.
        self.fencing()
        self.values["vault_move"]["state"] = "switched"
        old = self.backup(backup_id="b" * 32, completed_at=(self.now - timedelta(days=46)).isoformat(),
                          blob="backups/paperclip-hermes-20261015T120000Z-" + "b" * 32 + ".tar.age")
        self.records.append((old["backup_id"] + ".json", old))
        entries = {record["blob"]: "backups/migrated/" + digit * 64 + ".age" for digit, (_, record) in zip("34", self.records)}
        loads = config.load
        self.patch(mock.patch.object(config, "load", side_effect=lambda path: (
            {"entries": entries} if path == "config/migration/map.json" else loads(path))))
        stored = [{"name": name, "properties": {"creationTime": self.now.isoformat()}} for name in entries.values()]
        self.patch(mock.patch.object(azure, "blob_list", return_value=stored))
        self.assertIsNotNone(self.verify(), self.status_text())
        self.assertFalse(self.alert_kinds())
        self.assertEqual({call.args[3] for call in self.props.call_args_list}, set(entries.values()))
        self.assertEqual({args[args.index("--name") + 1] for args, _ in self.downloads}, set(entries.values()))

    def probe(self, code, value=True, *, cli=False):
        """Run verify with the probe flag; record every call that leaves the process boundary."""
        self.event.write_text(json.dumps({"inputs": {"delegation_probe": value}}))
        calls = []
        def login_entry(target, identity=None, side="target"):
            calls.append(("session", target, identity, side))
            return {"directory": "/nonexistent", "client_id": guid(4)}
        def az(*args, **kw):
            calls.append(("az",) + args)
            return {"accessToken": "fixture-token-placeholder"}
        def urlopen(request, timeout=None):
            calls.append(("POST", request.get_method(), request.full_url))
            if code == 201:
                return contextlib.nullcontext(mock.Mock(read=lambda: b"<UserDelegationKey/>"))
            raise urllib.error.HTTPError(request.full_url, code, "fixture", {}, None)
        out = io.StringIO()
        with mock.patch.dict(os.environ, SF_JOB_CONTEXT=json.dumps({"workflow_sha": "c" * 40}), SF_WORKFLOW="ph-backup-verify.yml",
                             GITHUB_JOB="verify"), \
                mock.patch.object(azure, "_login_entry", side_effect=login_entry), mock.patch.object(azure, "az", side_effect=az), \
                mock.patch.object(azure.urllib.request, "urlopen", side_effect=urlopen), \
                mock.patch.object(alerts, "open_or_update") as alert, mock.patch.object(context, "github") as github, \
                contextlib.redirect_stdout(out):
            os.environ.pop("SF_RECEIPT_ACCOUNT", None)
            if cli:
                code_or_error = load_cli().main(["backup-verify"])
            else:
                try:
                    backupcheck.preflight()
                    code_or_error = backupcheck.verify("primary")
                except context.WorkflowError as exc:
                    code_or_error = exc
            alert.assert_not_called()
            github.assert_not_called()
        return code_or_error, calls, [line for line in out.getvalue().splitlines() if line.startswith("SF_BARRIER_PROBE=")]

    def test_delegation_probe_denied_on_403(self):
        self.fencing()
        for value in (True, "true"):
            for cli in (False, True):
                with self.subTest(value=value, cli=cli):
                    config.SELECTIONS.clear()
                    self.writes.clear()
                    result, calls, lines = self.probe(403, value, cli=cli)
                    if cli:
                        self.assertEqual(result, 0)
                    self.assertEqual(calls, [("session", "primary", "ops", "vault"), ("session", "primary", None, "vault"),
                                             ("az", "account", "get-access-token", "--scope", "https://storage.azure.com/.default"),
                                             ("POST", "POST", "https://examplebackups.blob.core.windows.net/?restype=service&comp=userdelegationkey")])
                    self.assertEqual(len(lines), 1)
                    record = json.loads(lines[0].split("=", 1)[1])
                    self.assertEqual(lines[0], "SF_BARRIER_PROBE=" + json.dumps(record, sort_keys=True, separators=(",", ":")))
                    self.assertEqual(set(record), {"account", "at", "attempt", "client_id", "identity", "result", "run_id", "target", "workflow_sha"})
                    self.assertEqual((record["identity"], record["client_id"], record["result"], record["account"], record["target"]),
                                     ("ops", guid(4), "denied", "examplebackups", "primary"))
                    self.assertEqual((record["run_id"], record["attempt"], record["workflow_sha"]), ("100", "1", "c" * 40))
                    self.assertEqual(self.writes, [])
                    self.assertNotIn("fixture-token-placeholder", "".join(lines))
        with self.subTest("SF_RECEIPT_ACCOUNT naming another account refuses before any call"):
            config.SELECTIONS.clear()
            self.event.write_text(json.dumps({"inputs": {"delegation_probe": True}}))
            with mock.patch.dict(os.environ, SF_RECEIPT_ACCOUNT="destinationbackups", SF_WORKFLOW="ph-backup-verify.yml", GITHUB_JOB="verify"), \
                    mock.patch.object(azure, "delegation_key_probe") as probe, self.assertRaises(context.WorkflowError) as failure:
                backupcheck.verify("primary")
            self.assertEqual(failure.exception.reason, "receipt-account-mismatch")
            probe.assert_not_called()

    def test_delegation_probe_false_values_pass_preflight(self):
        for value in (False,"false",1,"True",None):
            with self.subTest(value=value):
                self.event.write_text(json.dumps({"inputs":{"delegation_probe":value}}));backupcheck.preflight()
        with mock.patch.dict(os.environ,GITHUB_EVENT_NAME="schedule"):backupcheck.preflight()

    def test_delegation_probe_allowed_and_unavailable(self):
        self.fencing()
        result, calls, lines = self.probe(201)
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0].split("=", 1)[1])["result"], "allowed")
        config.SELECTIONS.clear()
        result, calls, lines = self.probe(500)
        self.assertIsInstance(result, context.WorkflowError)
        self.assertEqual(result.outcome, "probe-unavailable")
        self.assertEqual(lines, [])
        config.SELECTIONS.clear()
        result, calls, lines = self.probe(500, cli=True)
        self.assertEqual((result, lines), (1, []))

    def test_valid_metadata_and_header(self):
        self.assertIsNotNone(self.verify())
        self.assertEqual(len(self.downloads),1)
        for args,kw in self.downloads:
            self.assertEqual(kw,{"target":"primary","identity":"ops","side":"vault"})
            self.assertFalse(Path(args[args.index("--file")+1]).exists())
        self.assertFalse(self.commands());self.assertFalse(self.plain)
        # Issue 199: a newer kit adds this field to the metadata and the receipt. It says how to restore, not that a backup is bad.
        self.metadata["kit_modified"]=self.records[0][1]["kit_modified"]="true"
        self.assertIsNotNone(self.verify())

    def test_a_fenced_target_checks_its_backups_until_the_lifecycle_deletes_them(self):
        self.patch(mock.patch.object(config,"target",return_value={"status":"fenced"}))
        self.header=b"plain";self.assertIsNone(self.verify())  # a backup that exists is still checked
        self.old_receipts={"backup-90-1-"+"b"*32+".json":{}}
        self.log.clear();self.records=[];self.assertIsNotNone(self.verify())
        self.assertFalse(self.alert_kinds());self.assertIn("fenced: no backup from the last 45 days is left",self.status_text())
        self.assertNotIn("ops",[v[1][2] for v in self.log if v[0]=="resolve"])
        self.log.clear();self.records=[("start-1.json",{"target":"other"})];self.assertIsNone(self.verify())  # not all receipts are read

    def test_a_fenced_target_that_never_had_a_good_backup_keeps_its_finding(self):
        self.patch(mock.patch.object(config,"target",return_value={"status":"fenced"}))
        self.records=[]
        kit="b"*32+".json"
        for case,receipts in {"none":{},"failed":{"stop-90-1.json":{},"backup-failed-90-1-1.json":{}},"canary":{kit:self.backup(data_backup=False)},
                              "other target":{kit:self.backup(target="other")},"too large":{kit:self.backup(size="9"*ops.RECEIPT_BYTES)},
                              "no object":{kit:[]}}.items():
            with self.subTest(case=case):
                self.old_receipts=receipts;self.log.clear()
                self.assertIsNone(self.verify())
                self.assertIn("No successful data backup receipts found",self.status_text());self.assertIn("backup-verify-failed",self.alert_kinds())

    def test_a_fenced_target_with_only_an_old_nightly_backup_had_a_good_one(self):
        self.patch(mock.patch.object(config,"target",return_value={"status":"fenced"}))
        self.records=[];self.old_receipts={"a"*32+".json":self.backup(data_backup=False),"b"*32+".json":self.backup()}
        self.assertIsNotNone(self.verify())
        self.assertFalse(self.alert_kinds());self.assertIn("fenced: no backup from the last 45 days is left",self.status_text())

    def test_a_fenced_server_that_is_gone_ran_until_ph_ops_saw_it(self):
        self.patch(mock.patch.object(config,"target",return_value={"status":"fenced"}))
        self.patch(mock.patch.object(azure,"vm_show",return_value=None))
        lost=(self.now-timedelta(days=3)).isoformat()
        self.records=[(self.backup()["backup_id"]+".json",self.backup(completed_at=lost)),
                      ("start-90-1.json",dict(target="primary",vm_id=RESOURCE,started_at=lost,stop_due_at=self.now.isoformat()))]
        ops.ops("primary");ops.ops("primary")
        [(_,stopped)]=self.writes  # one receipt, also after the second run
        self.assertEqual((stopped["vm_id"],stopped["stopped_at"],stopped["initialized"]),(RESOURCE,self.now.isoformat(),False))
        # Nobody knows on which of the three days the server went away, so they keep their finding. The next week has none.
        days={"day-"+(self.now-timedelta(days=age)).date().isoformat() for age in (2,1,0)}
        self.now+=timedelta(days=7);self.log.clear()
        self.assertIsNone(self.verify())
        self.assertEqual({v[1][2] for v in self.log if v[0]=="alert"},days)

    def test_each_metadata_key_required(self):
        for key in backupcheck.METADATA:
            with self.subTest(key=key):
                saved=self.metadata.pop(key)
                self.assertIsNone(self.verify());self.assertIn("backup-verify-failed",self.status_text());self.metadata[key]=saved
        for key in ("target","vm_id"):
            with self.subTest(mismatch=key):
                saved=self.metadata[key];self.metadata[key]="other"
                self.assertIsNone(self.verify());self.metadata[key]=saved
        self.assertIn("backup-verify-failed",self.alert_kinds())

    def test_header(self):
        for value in (b"not age",b"age-encryption.org/v1\n"+b"x"*64):
            with self.subTest(value=value):
                self.header=value;self.assertIsNone(self.verify())
        self.assertFalse(self.plain)

    def test_expire_closes_only_open_alerts_of_backups_outside_the_window(self):
        def issue(number, key, **values):
            return {"number": number, "state": "open", "user": {"login": "github-actions[bot]"},
                    "body": f"<!-- sf-alert kind=backup-verify-failed target=primary key={key} -->\ntext", **values}
        issues = [issue(1, "a" * 32), issue(2, "b" * 32), issue(3, "retention"), issue(4, "c" * 32, state="closed"),
                  issue(5, "d" * 32, user={"login": "someone"}), issue(6, "e" * 32, body=issue(6, "e" * 32)["body"].replace("primary", "other"))]
        with mock.patch.object(alerts, "_issues", return_value=issues), mock.patch.object(alerts, "_patch") as patch:
            REAL_EXPIRE(ops.Notifications(), "backup-verify-failed", "primary", "[0-9a-f]{32}", {"b" * 32}, "Closed: old.")
        self.assertEqual([call.args[0] for call in patch.call_args_list], [1])
        self.assertEqual(patch.call_args.args[1]["state"], "closed")
        self.assertIn("Closed: old.", patch.call_args.args[1]["body"])

    def test_alerts_of_old_backups_are_closed_only_when_all_receipts_are_read(self):
        self.assertIsNotNone(self.verify())
        call = next(v[1] for v in self.log if v[0] == "expire")
        self.assertEqual(call[:4], ("backup-verify-failed", "primary", "[0-9a-f]{32}", {self.backup()["backup_id"]}))
        self.log.clear();self.records.append(("start-invalid.json",{}))
        self.assertIsNone(self.verify())
        self.assertFalse([v for v in self.log if v[0] == "expire"])

    def test_an_old_day_or_stop_closes_its_alert(self):
        def issue(number, key):
            return {"number": number, "state": "open", "user": {"login": "github-actions[bot]"},
                    "body": f"<!-- sf-alert kind=backup-verify-failed target=primary key={key} -->\ntext"}
        def day(age):
            return "day-" + (self.now - timedelta(days=age)).date().isoformat()
        self.records.append(("stop-90-1.json", dict(target="primary", vm_id=RESOURCE, initialized=True, stop_operation_id="90-1",
                                                    stopped_at=(self.now - timedelta(days=46)).isoformat())))
        issues = [issue(1, day(46)), issue(2, day(45)), issue(3, day(1)), issue(4, "stop-80-1"), issue(5, "stop-90-1"), issue(6, "ops")]
        for unreadable in (True, False):
            records = self.records + [("start-invalid.json", {})] * unreadable
            with (self.subTest(unreadable=unreadable), mock.patch.object(ops.Notifications, "expire", REAL_EXPIRE),
                  mock.patch.object(ops, "read_receipts", return_value=records),
                  mock.patch.object(alerts, "_issues", return_value=issues), mock.patch.object(alerts, "_patch") as patch):
                self.verify()
                closed = {call.args[0]: call.args[1] for call in patch.call_args_list}
                self.assertEqual(sorted(closed), [] if unreadable else [1, 4])
        self.assertIn("Closed: this day is older than the 45 days", closed[1]["body"])
        self.assertIn("Closed: this stop is older than the records", closed[4]["body"])
        self.assertTrue(all(value["state"] == "closed" for value in closed.values()))

    def test_size_change(self):
        previous=self.backup(backup_id="b"*32,completed_at=(self.now-timedelta(days=1)).isoformat(),blob="backups/paperclip-hermes-20261129T120000Z-abcd.tar.age")
        self.records.insert(0,(previous["backup_id"]+".json",previous))
        for size,valid in ((120,True),(1000,True),(80,True),(79,False)):
            with self.subTest(size=size):
                self.props.side_effect=[dict(self.properties,properties={"contentLength":100}),dict(self.properties,properties={"contentLength":size})]
                self.log.clear()
                self.assertEqual(self.verify() is not None,valid)
                self.assertEqual("more than 20 percent larger" in self.status_text(),size==1000)

    def test_oldest_retention(self):
        # Retention measures listed blobs, including blobs with no live receipt.
        for days,valid in ((46,True),(47,False)):
            with self.subTest(days=days):
                listed=[{"name":self.backup()["blob"],"properties":{
                    "creationTime":(self.now-timedelta(days=days)).isoformat()}}]
                with mock.patch.object(azure,"blob_list",return_value=listed):
                    self.assertEqual(self.verify() is not None,valid)

    def test_running_day_and_stop_correlation(self):
        self.records.extend([("start-99-1.json",dict(target="primary",vm_id=RESOURCE,started_at=(self.now-timedelta(days=1)).isoformat())),
                             ("stop-99-1.json",dict(target="primary",vm_id=RESOURCE,initialized=True,stop_operation_id="99-1",stopped_at=self.now.isoformat()))])
        self.assertIsNone(self.verify());self.assertIn("No data backup for a day",self.status_text())
        previous=self.backup(backup_id="b"*32,completed_at=(self.now-timedelta(days=1)).isoformat())
        self.records.append((previous["backup_id"]+".json",previous));self.records[0][1].update(pre_stop="true",stop_operation_id="99-1")
        self.assertIsNotNone(self.verify())

    def test_starts_pair_with_their_own_stop_before_the_window_applies(self):
        def day(age):
            return self.now-timedelta(days=age)
        def start(age):
            return dict(started_at=day(age).isoformat())
        def stop(age):
            return dict(stopped_at=day(age).isoformat())
        def days(*ages):
            return {day(age).date() for age in ages}
        # A run that ended before the window adds no day, also when a later stop exists.
        self.assertEqual(backupcheck.running_days([start(50),start(3)],[stop(49),stop(2)],self.now),days(3,2))
        # A VM that has run for 50 days ran on every day of the window.
        self.assertEqual(backupcheck.running_days([start(50)],[],self.now),days(*range(46)))
        self.assertEqual(backupcheck.running_days([start(50)],[stop(44)],self.now),days(45,44))
        for op,begin,end in (("80-1",50,49),("90-1",1,0)):
            self.records.extend([("start-"+op+".json",dict(start(begin),target="primary",vm_id=RESOURCE)),
                                 ("stop-"+op+".json",dict(stop(end),target="primary",vm_id=RESOURCE,initialized=False,stop_operation_id=op))])
        previous=self.backup(backup_id="b"*32,completed_at=day(1).isoformat())
        self.records.append((previous["backup_id"]+".json",previous))
        self.assertIsNotNone(self.verify(),self.status_text())

    def test_only_completed_utc_days_require_backups(self):
        from datetime import datetime, timezone
        saturday=datetime(2026,11,28,23,tzinfo=timezone.utc)
        backup=self.backup(completed_at=(saturday+timedelta(minutes=1)).isoformat(),
            blob="backups/paperclip-hermes-20261128T230100Z-abcd.tar.age")
        self.records=[(backup["backup_id"]+".json",backup),
            ("start-90-1.json",dict(target="primary",vm_id=RESOURCE,started_at=saturday.isoformat()))]
        # Sunday 07:00: still running since Saturday 23:00; Sunday is not over.
        self.now=datetime(2026,11,29,7,tzinfo=timezone.utc)
        self.assertIsNotNone(self.verify())
        # Monday 07:00: Sunday is complete and has no backup.
        self.log.clear();self.now=datetime(2026,11,30,7,tzinfo=timezone.utc)
        self.assertIsNone(self.verify())
        self.assertIn("No data backup for a day the VM ran: 2026-11-29",self.status_text())
        self.assertNotIn("2026-11-30",self.status_text())

    def test_transport_failure_is_a_verification_finding(self):
        with mock.patch.object(azure,"az",side_effect=context.WorkflowError("azure-error")):
            self.assertIsNone(self.verify())
        self.assertIn("backup-verify-failed",self.status_text())
        self.assertRegex(self.status_text(),"why (the backup check failed|a backup file could not be checked): azure-error")
        self.assertIn("backup-verify-failed",self.alert_kinds())

    def test_no_age_or_other_binary_invoked(self):
        with mock.patch("subprocess.run",side_effect=AssertionError("unexpected binary")) as run,mock.patch("subprocess.Popen",side_effect=AssertionError("unexpected binary")) as popen:
            self.assertIsNotNone(self.verify())
            run.assert_not_called();popen.assert_not_called()


    def test_r3_aged_out_receipt_is_expected(self):
        old=self.backup(backup_id="b"*32, completed_at=(self.now-timedelta(days=60)).isoformat(),
            blob="backups/paperclip-hermes-20260930T120000Z-abcd.tar.age")
        self.records.append((old["backup_id"]+".json",old))
        current=self.backup()
        listed=[{"name":current["blob"],"properties":{"creationTime":self.now.isoformat()}}]
        with mock.patch.object(azure,"blob_list",return_value=listed):
            self.assertIsNotNone(self.verify())
        self.assertEqual(self.props.call_count,1)

    def test_stop_correlates_with_receipt_after_lifecycle_deletes_its_blob(self):
        # Lifecycle deletes backup blobs after 45 days; stop receipts are read
        # for 47. A stop whose pre-stop backup receipt is valid still correlates.
        def case(stop_id,with_backup):
            done=self.now-timedelta(days=46)
            if with_backup:
                old=self.backup(backup_id="b"*32,completed_at=done.isoformat(),pre_stop="true",
                    stop_operation_id=stop_id,blob="backups/paperclip-hermes-20261020T120000Z-abcd.tar.age")
                self.records.append((old["backup_id"]+".json",old))
            self.records.append(("stop-"+stop_id+".json",dict(target="primary",vm_id=RESOURCE,initialized=True,
                stop_operation_id=stop_id,stopped_at=(done+timedelta(minutes=5)).isoformat())))
            listed=[{"name":self.backup()["blob"],"properties":{"creationTime":self.now.isoformat()}}]
            with mock.patch.object(azure,"blob_list",return_value=listed):
                return self.verify()
        self.assertIsNotNone(case("77-1",True))
        self.assertEqual(self.props.call_count,1)
        self.assertNotIn("Stop receipt has no correlated data backup",self.status_text())
        self.log.clear();self.records=[(self.backup()["backup_id"]+".json",self.backup())]
        self.assertIsNone(case("78-1",False))
        self.assertIn("Stop receipt has no correlated data backup",self.status_text())

    def test_r3_observed_and_uninitialized_stops_are_not_pre_stop(self):
        for op,initialized in (("observed-99",False),("refuse-99",False)):
            self.records.append(("stop-"+op+".json",dict(target="primary",vm_id=RESOURCE,
                stopped_at=self.now.isoformat(),stop_operation_id=op,initialized=initialized)))
        self.assertIsNotNone(self.verify())

    def test_r3_success_resolves_verification_keys(self):
        self.verify()
        keys=[v[1][2] for v in self.log if v[0]=="resolve" and v[1][0]=="backup-verify-failed"]
        for key in ("retention","transport","receipts",self.backup()["backup_id"]):
            self.assertIn(key,keys)

    def test_r3_bad_record_preserves_other_backup_checks(self):
        self.records.append(("start-invalid.json",{}));self.header=b"invalid"
        self.verify()
        self.assertEqual(len(self.downloads),1)
        self.assertIn("Invalid age ciphertext header",self.status_text())


@unittest.skipUnless(hasattr(os, "geteuid"), "PR2 environment sessions require POSIX ownership checks")
class RetainedHistoryTests(unittest.TestCase):
    """Real config, session and receipt code; only GitHub and the az CLI are faked."""

    def test_45_day_history_has_bounded_transport_requests(self):
        import tempfile, uuid
        from datetime import datetime, timezone
        from sfwf import config, status
        from test_sfwf_config import target_config, guid
        now = datetime(2026, 11, 29, 7, tzinfo=timezone.utc)
        sha = "c" * 40
        blobs, receipts_, github = {}, {}, []
        for day in range(1, 46):
            base = (now - timedelta(days=day)).replace(hour=9)
            op, backup_id = f"op{day}", uuid.UUID(int=day).hex
            blob = f"backups/paperclip-hermes-{base:%Y%m%dT%H%M%SZ}-{backup_id[:8]}.tar.age"
            done = base + timedelta(hours=7, minutes=55)
            backup = dict(target="primary", vm_id=RESOURCE, success=True, data_backup=True, pre_stop="true",
                          stop_operation_id=op, completed_at=done.isoformat(), backup_id=backup_id,
                          blob=blob, sha256="a" * 64, size=100)
            receipts_[backup_id + ".json"] = (done, backup)
            receipts_[f"backup-{op}-{backup_id}.json"] = (done, dict(backup, pre_stop=True))
            receipts_[f"start-{op}s.json"] = (base, dict(target="primary", vm_id=RESOURCE, started_at=base.isoformat()))
            stopped = base + timedelta(hours=8)
            receipts_[f"stop-{op}.json"] = (stopped, dict(target="primary", vm_id=RESOURCE, stop_operation_id=op,
                stopped_at=stopped.isoformat(), initialized=True, mode="normal"))
            metadata = {key: "fixture" for key in backupcheck.METADATA}
            metadata.update(target="primary", vm_id=RESOURCE)
            blobs[blob] = (done, metadata)
        target = target_config()
        target["client_ids"]["vault"]["ops"] = guid(21)
        instance = dict(prefix="example", pre_stop_backup_window_minutes=15, backup_runtime_threshold_hours=24)

        def fake_github(path, method="GET", body=None, *, raw=False):
            github.append((method, path))
            if "/compare/" in path:
                return {"status": "identical", "merge_base_commit": {"sha": sha}}
            if "/contents/config/instance.tfvars.json?" in path:
                return copy.deepcopy(instance)
            if "/contents/config/targets/primary.json?" in path:
                return copy.deepcopy(target)
            if method == "GET" and "/issues?" in path:
                return []
            raise AssertionError("unexpected GitHub request")

        az_calls = []

        def fake_run(command, env=None, **kwargs):
            args = command[1:command.index("--output")]
            az_calls.append((args[:3], env.get("AZURE_CONFIG_DIR")))
            def flag(name):
                return args[args.index(name) + 1]
            value = None
            if args[:3] == ["storage", "blob", "list"]:
                if flag("--prefix") == "receipts/primary/":
                    value = [{"name": "receipts/primary/" + name, "properties": {"creationTime": when.isoformat(),
                              "contentLength": len(json.dumps(record))}} for name, (when, record) in receipts_.items()]
                else:
                    value = [{"name": name, "properties": {"creationTime": when.isoformat()}} for name, (when, _) in blobs.items()]
            elif args[:3] == ["storage", "blob", "show"]:
                value = {"properties": {"contentLength": 100}, "metadata": blobs[flag("--name")][1]}
            elif args[:3] == ["storage", "blob", "download"]:
                name = flag("--name")
                if "--start-range" in args:
                    Path(flag("--file")).write_bytes(b"age-encryption.org/v1\nfixture")
                else:
                    Path(flag("--file")).write_text(json.dumps(receipts_[name.split("/", 2)[2]][1]))
            else:
                raise AssertionError("unexpected CLI request")
            return subprocess.CompletedProcess(command, 0, json.dumps(value) if value is not None else "", "")

        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "vault"
            session.mkdir(mode=0o700)
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"repository": {"default_branch": "main"}}))
            env = dict(SF_TARGET="primary", SF_WORKFLOW="ph-backup-verify.yml", GITHUB_EVENT_NAME="schedule",
                       GITHUB_EVENT_PATH=str(event), GITHUB_SHA=sha, GITHUB_REF="refs/heads/main",
                       GITHUB_REPOSITORY="example-org/example-instance",
                       SF_AZURE_PRIMARY_OPS_VAULT_DIR=str(session), SF_AZURE_PRIMARY_OPS_VAULT_CLIENT_ID=guid(21))
            with mock.patch.dict(os.environ, env), mock.patch.dict(azure.LOGINS, {}, clear=True), \
                    mock.patch.object(context, "github", side_effect=fake_github), \
                    mock.patch.object(subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(status, "update") as update:
                run = backupcheck.verify("primary", clock=lambda: now)
                self.assertNotIn(("primary", "ops", "vault"), azure.LOGINS)
        self.assertFalse(run.failed, update.call_args)
        downloads = [call for call in az_calls if call[0] == ["storage", "blob", "download"]]
        self.assertEqual(len(downloads), len(receipts_) + len(blobs))
        self.assertTrue(all(directory == str(session) for _, directory in az_calls))
        # One receipt traversal and one metadata/header loop: configuration and
        # the environment session are read once each, not per CLI call.
        self.assertLess(len(github), 50)


class VaultSessionScopeTests(unittest.TestCase):
    def test_session_cache_is_scoped_and_never_caches_a_refusal(self):
        key = ("primary", "ops", "vault")
        entry = {"directory": "/fixture", "client_id": "fixture"}
        with mock.patch.dict(azure.LOGINS, {}, clear=True):
            with mock.patch.object(azure, "_login_entry", return_value=entry) as login:
                with ops.vault_session("primary"):
                    self.assertIs(azure.LOGINS[key], entry)
                login.assert_called_once_with("primary", "ops", "vault")
                self.assertNotIn(key, azure.LOGINS)
                previous = {"directory": "/previous", "client_id": "fixture"}
                azure.LOGINS[key] = previous
                with self.assertRaises(RuntimeError):
                    with ops.vault_session("primary"):
                        raise RuntimeError("duty failure")
                self.assertIs(azure.LOGINS[key], previous)
            azure.LOGINS.clear()
            refusal = context.WorkflowError("invalid-state", "unsafe Azure session directory")
            with mock.patch.object(azure, "_login_entry", side_effect=refusal):
                with ops.vault_session("primary"):
                    self.assertNotIn(key, azure.LOGINS)
                    with self.assertRaises(context.WorkflowError):
                        azure.az("storage", "blob", "list", target="primary", identity="ops", side="vault")
