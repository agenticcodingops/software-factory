"""Metadata/header-only verification and refusal before credential use."""

import copy
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from test_ph_ops import Fixture, RESOURCE, TOOLS
from sfwf import alerts, azure, backupcheck, context, ops


class BackupVerifyTests(Fixture,unittest.TestCase):
    def setUp(self):
        self.setup_fixture()
        self.metadata={key:"fixture" for key in backupcheck.METADATA}
        self.metadata.update(target="primary",vm_id=RESOURCE,completed_at=self.now.isoformat())
        self.header=b"age-encryption.org/v1\nfixture"
        self.downloads=[];self.properties={"properties":{"contentLength":100},"metadata":self.metadata}
        self.props=self.patch(mock.patch.object(azure,"blob_properties",side_effect=lambda *a,**k:copy.deepcopy(self.properties)))
        self.patch(mock.patch.object(azure,"az",side_effect=self.download))
        self.patch(mock.patch.object(azure,"blob_list",side_effect=lambda *a,**k:[
            {"name":v["blob"],"properties":{"creationTime":v["completed_at"]}}
            for n,v in self.records if "blob" in v]))
        self.records=[(self.backup()["backup_id"]+".json",self.backup())]

    def download(self,*args,**kw):
        self.downloads.append((args,kw));self.assertIn("--start-range",args);self.assertIn("--end-range",args)
        self.assertEqual(args[args.index("--start-range")+1],"0");self.assertEqual(args[args.index("--end-range")+1],"63")
        Path(args[args.index("--file")+1]).write_bytes(self.header)

    def verify(self):
        try:return backupcheck.verify("primary",clock=lambda:self.now)
        except context.WorkflowError as exc:
            self.assertEqual(exc.outcome,"ops-failed");return None

    def test_delegation_probe_refused_until_implemented(self):
        for value in (True,"true"):
            with self.subTest(value=value):
                self.event.write_text(json.dumps({"inputs":{"delegation_probe":value}}))
                with mock.patch.object(azure,"az") as az,mock.patch.object(context,"github") as github:
                    with self.assertRaises(context.WorkflowError) as failure:backupcheck.preflight()
                    self.assertIn("delegation probe not implemented",str(failure.exception));az.assert_not_called();github.assert_not_called()
                result=subprocess.run([sys.executable,"-I",str(TOOLS/"sf-workflow.py"),"backup-verify-preflight"],capture_output=True,text=True)
                self.assertNotEqual(result.returncode,0);self.assertIn("delegation probe not implemented",result.stderr)
        for value in (False,"false",1,"True",None):
            with self.subTest(value=value):
                self.event.write_text(json.dumps({"inputs":{"delegation_probe":value}}));backupcheck.preflight()
        with mock.patch.dict(os.environ,GITHUB_EVENT_NAME="schedule"):backupcheck.preflight()

    def test_valid_metadata_and_header(self):
        self.assertIsNotNone(self.verify())
        self.assertEqual(len(self.downloads),1)
        for args,kw in self.downloads:
            self.assertEqual(kw,{"target":"primary","identity":"ops","side":"vault"})
            self.assertFalse(Path(args[args.index("--file")+1]).exists())
        self.assertFalse(self.commands());self.assertFalse(self.plain)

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

    def test_size_change(self):
        previous=self.backup(backup_id="b"*32,completed_at=(self.now-timedelta(days=1)).isoformat(),blob="backups/paperclip-hermes-20261129T120000Z-abcd.tar.age")
        self.records.insert(0,(previous["backup_id"]+".json",previous))
        for size,valid in ((120,True),(121,False),(80,True),(79,False)):
            with self.subTest(size=size):
                self.props.side_effect=[dict(self.properties,properties={"contentLength":100}),dict(self.properties,properties={"contentLength":size})]
                self.assertEqual(self.verify() is not None,valid)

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

    def test_transport_failure_is_a_verification_finding(self):
        with mock.patch.object(azure,"az",side_effect=context.WorkflowError("azure-error")):
            self.assertIsNone(self.verify())
        self.assertIn("backup-verify-failed",self.status_text())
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
