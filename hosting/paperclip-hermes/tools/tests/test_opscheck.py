"""Authorization tests use only per-target VM tags and verified workflow identity."""

from datetime import datetime, timedelta, timezone
import unittest
from unittest import mock

from test_sfwf_stdlib import TOOLS
from sfwf import context, opscheck


class OpsCheckTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
        self.tags = {"sf-approved-sha": "a" * 40}

    def decide(self, sha="a" * 40, gate=False):
        return opscheck.decide(sha, self.tags, self.now, gate_window_open=gate)

    def test_normal_mode(self):
        self.assertEqual(self.decide(), ("normal", None))
        for command in opscheck.COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(opscheck.allowed("normal", command), command != "tag-write")
        self.assertFalse(opscheck.allowed("normal", "unknown"))
        with self.assertRaises(ValueError):
            opscheck.decide("a" * 40, self.tags, datetime(2026, 11, 30), gate_window_open=False)

    def test_missing_approved_tag_refuses(self):
        for value in (None, "", "A" * 40, "a" * 39, 1):
            with self.subTest(value=value):
                self.tags["sf-approved-sha"] = value
                self.assertEqual(self.decide(), ("refuse", "sha-mismatch"))

    def test_recovery_window(self):
        for deadline, mode in ((self.now + timedelta(hours=24), "recovery"),
                               (self.now, "refuse"), (self.now - timedelta(seconds=1), "refuse"),
                               (self.now + timedelta(hours=24, seconds=1), "refuse"),
                               ("2026-11-30T13:00:00", "refuse"), ("bad", "refuse")):
            with self.subTest(deadline=deadline):
                self.tags.update({"sf-recovery-sha": "b" * 40, "sf-recovery-until": str(deadline)})
                self.assertEqual(self.decide("b" * 40), (mode, None if mode == "recovery" else "sha-mismatch"))

    def test_recovery_refuses_commands(self):
        for command in opscheck.COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(opscheck.allowed("recovery", command),
                                 command in opscheck.RECOVERY and command != "set-backup-credential")
        self.assertTrue(opscheck.allowed("recovery", "set-backup-credential", canary=True))

    def test_sha_mismatch_allows_only_deallocate(self):
        self.assertEqual(self.decide("b" * 40), ("refuse", "sha-mismatch"))
        for command in opscheck.COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(opscheck.allowed("refuse", command), command == "deallocate")

    def test_opscheck_gate_window_open_refuses_all_but_deallocate(self):
        self.assertEqual(self.decide(gate=True), ("refuse", "merge-gate-missing"))
        for command in opscheck.COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(opscheck.allowed("refuse", command), command == "deallocate")

    def test_gate_seam_fails_closed(self):
        from sfwf import ops
        with mock.patch.object(context, "gate_window_open", create=True, side_effect=RuntimeError):
            self.assertTrue(ops.gate_window_open())
        if hasattr(context, "gate_window_open"):
            with mock.patch.object(context, "gate_window_open", return_value=True):
                self.assertTrue(ops.gate_window_open())
        else:
            self.assertTrue(ops.gate_window_open())
        for value in (False, True):
            with self.subTest(value=value), mock.patch.object(context, "gate_window_open", create=True, return_value=value):
                self.assertEqual(ops.gate_window_open(), value)

    def test_gate_seam_rejects_malformed_results(self):
        from sfwf import ops
        for value in (None,0,"false",{}):
            with self.subTest(value=value),mock.patch.object(context,"gate_window_open",create=True,return_value=value):
                self.assertTrue(ops.gate_window_open())
