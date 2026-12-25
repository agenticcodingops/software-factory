"""Receipt correlation and render/pin names carry no pinning authority."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from test_sfwf_stdlib import TOOLS
from test_sfwf_config import guid
from sfwf import receipts, timeguard


class ReceiptTests(unittest.TestCase):
    def test_names_resolve_and_correlation(self):
        with mock.patch.dict(os.environ, GITHUB_RUN_ID="100", GITHUB_RUN_ATTEMPT="2", GITHUB_JOB="host"):
            self.assertEqual(receipts.render_name("demo"), "receipts/demo/render-100-2.json")
            self.assertEqual(receipts.pin_name("demo", guid(10)), "receipts/demo/pin-" + guid(10) + ".json")
        now = datetime(2026, 11, 30, 10, tzinfo=timezone.utc)
        backup = dict(success=True, data_backup=True, pre_stop="true", target="demo", vm_id=guid(10), stop_operation_id="stop_1", completed_at=now.isoformat())
        stop = dict(target="demo", vm_id=guid(10), stop_operation_id="stop_1", stopped_at=(now + timedelta(minutes=10)).isoformat())
        self.assertTrue(receipts.correlate(backup, stop))
        for changed in (dict(backup, data_backup=False), dict(backup, success=False), dict(backup, vm_id=guid(11)), dict(backup, completed_at=(now - timedelta(minutes=10)).isoformat())):
            with self.subTest(changed=changed):
                self.assertFalse(receipts.correlate(changed, stop))
        self.assertFalse(receipts.dead_man([backup], [stop], [(now - timedelta(days=10), now)], threshold_hours=24)["runtime_exceeded"])
        self.assertEqual(receipts.resolve("receipts/demo/a.json", {"receipts/demo/a.json": "receipts/demo/b.json"}), "receipts/demo/b.json")
        with self.assertRaises(ValueError):
            receipts.resolve("receipts/../private")

    def test_kit_published_pre_stop_receipt_correlation(self):
        spec = importlib.util.spec_from_file_location("receipt_producer", TOOLS.parent / "kit/backup-restore.py")
        kit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(kit)
        now = "2026-11-30T10:00:00Z"
        stop = dict(target="demo", vm_id=guid(10), stop_operation_id="stop_1", stopped_at=now)
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive.age"
            archive.write_bytes(b"encrypted fixture")
            for reason in ("pre-stop", "final"):
                with self.subTest(reason=reason):
                    published = []
                    def upload(container, path, name, metadata=None):
                        if name.startswith("receipts/"):
                            published.append(json.loads(path.read_text()))
                    args = SimpleNamespace(reason=reason, target="demo", vm_id=guid(10), stop_operation_id="stop_1")
                    with mock.patch.object(kit, "kit_commit", return_value="a" * 40), mock.patch.object(kit, "image_pins", return_value={}), mock.patch.object(kit, "utc", return_value=now), mock.patch.object(kit, "upload", side_effect=upload), mock.patch.object(kit, "atomic_json"):
                        kit.publish_backup(args, "fixture recipient", "backups", archive, "archive.age")
                    self.assertEqual(len(published), 1)
                    backup = published[0]
                    self.assertEqual(backup["pre_stop"], "true")
                    self.assertTrue(receipts.correlate(backup, stop))
                    self.assertEqual(receipts.dead_man([backup], [stop], [])["unmatched_stops"], [])
                    for marker in (True, False, None, 1, 0, "True", "false", " true", "true ", [], {}):
                        with self.subTest(marker=marker):
                            self.assertFalse(receipts.correlate(dict(backup, pre_stop=marker), stop))
                    self.assertFalse(receipts.correlate({k: v for k, v in backup.items() if k != "pre_stop"}, stop))
                    for fields in (dict(target="other"), dict(vm_id=guid(11)), dict(stop_operation_id="stop_2"), dict(completed_at="2026-11-30T09:00:00Z"), dict(success=False), dict(data_backup=False)):
                        with self.subTest(fields=fields):
                            self.assertFalse(receipts.correlate(dict(backup, **fields), stop))

    def test_dead_man_reports_invalid_backups_without_discarding_valid_evidence(self):
        valid = dict(target="demo", success=True, data_backup=True, completed_at="2026-11-30T10:00:00Z")
        for fields in ({}, {"completed_at": "invalid"}, {"completed_at": None}):
            with self.subTest(fields=fields):
                bad = dict(target="demo", success=True, data_backup=True, **fields)
                result = receipts.dead_man([valid, bad], [], [("2026-11-29T00:00:00Z", "2026-11-30T11:00:00Z")])
                self.assertEqual(result["invalid_backups"], [bad])
                self.assertFalse(result["runtime_exceeded"])
                self.assertTrue(receipts.dead_man([bad], [], [("2026-11-29T00:00:00Z", "2026-11-30T11:00:00Z")])["runtime_exceeded"])

    def test_dead_man_rejects_mixed_target_evidence(self):
        backup = dict(target="demo", success=True, data_backup=True, completed_at="2026-11-29T00:00:00Z")
        other = dict(backup, target="other", completed_at="2026-11-30T11:00:00Z")
        intervals = [("2026-11-29T00:00:00Z", "2026-11-30T12:00:00Z")]
        for backups, stops in (([backup, other], []), ([other], [{"target": "demo"}]), ([dict(backup, target=None)], [])):
            with self.subTest(backups=backups, stops=stops), self.assertRaisesRegex(ValueError, "single-target"):
                receipts.dead_man(backups, stops, intervals)
        self.assertTrue(receipts.dead_man([backup], [], intervals)["runtime_exceeded"])
        self.assertFalse(receipts.dead_man([other], [], intervals)["runtime_exceeded"])

    def test_time_caps_and_shutdown(self):
        now = datetime(2026, 11, 30, 10, tzinfo=timezone.utc)
        timeguard.not_before(now, now=now)
        for call in (lambda: timeguard.not_before(now + timedelta(seconds=1), now=now), lambda: timeguard.maintenance(now + timedelta(hours=3), now=now), lambda: timeguard.recovery(now + timedelta(hours=25), now=now), lambda: timeguard.instance_window("1200", "UTC", now=now), lambda: timeguard.instant(datetime(2026, 11, 30)),
                     lambda: timeguard.instant("9999-12-31T23:59:59-10:00"), lambda: timeguard.instant("0001-01-01T00:00:00+10:00")):
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()
        self.assertEqual(timeguard.instance_window("1800", "UTC", now=now).hour, 18)
