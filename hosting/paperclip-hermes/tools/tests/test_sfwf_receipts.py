"""Receipt correlation and render/pin names carry no pinning authority."""

from datetime import datetime, timedelta, timezone
import os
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
        backup = dict(success=True, data_backup=True, pre_stop=True, target="demo", vm_id=guid(10), stop_operation_id="stop_1", completed_at=now.isoformat())
        stop = dict(target="demo", vm_id=guid(10), stop_operation_id="stop_1", stopped_at=(now + timedelta(minutes=10)).isoformat())
        self.assertTrue(receipts.correlate(backup, stop))
        for changed in (dict(backup, data_backup=False), dict(backup, success=False), dict(backup, vm_id=guid(11)), dict(backup, completed_at=(now - timedelta(minutes=10)).isoformat())):
            with self.subTest(changed=changed):
                self.assertFalse(receipts.correlate(changed, stop))
        self.assertFalse(receipts.dead_man([backup], [stop], [(now - timedelta(days=10), now)], threshold_hours=24)["runtime_exceeded"])
        self.assertEqual(receipts.resolve("receipts/demo/a.json", {"receipts/demo/a.json": "receipts/demo/b.json"}), "receipts/demo/b.json")
        with self.assertRaises(ValueError):
            receipts.resolve("receipts/../private")

    def test_time_caps_and_shutdown(self):
        now = datetime(2026, 11, 30, 10, tzinfo=timezone.utc)
        timeguard.not_before(now, now=now)
        for call in (lambda: timeguard.not_before(now + timedelta(seconds=1), now=now), lambda: timeguard.maintenance(now + timedelta(hours=3), now=now), lambda: timeguard.recovery(now + timedelta(hours=25), now=now), lambda: timeguard.instance_window("1200", "UTC", now=now), lambda: timeguard.instant(datetime(2026, 11, 30))):
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()
        self.assertEqual(timeguard.instance_window("1800", "UTC", now=now).hour, 18)
