"""always_on (#211): a host that runs 24 hours a day keeps its expiry date, cost stops and backups."""

import ast
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import unittest
from unittest import mock
import uuid

import cost_fixture
import test_ph_backup_verify as verify_tests
import test_ph_cost_guard as cost_tests
import test_ph_power as power_tests
from test_sfwf_stdlib import TOOLS
from test_ph_ops import Fixture, RESOURCE
from sfwf import azure, backupcheck, config, context, cost, ops, runcmd, timeguard

HOST_FILE = "config/host-primary.tfvars.json"
START = ["gh workflow run ph-power.yml --repo example-org/example-instance --ref main -f target=primary -f action=start"]


class AlwaysOnFixture(Fixture):
    power = power_tests.PowerTests.power
    action = power_tests.PowerTests.action
    start_receipt = power_tests.PowerTests.start_receipt
    stop_receipt = power_tests.PowerTests.stop_receipt

    def setUp(self):
        self.setup_fixture()
        self.host_values = {"always_on": True}

    def clear(self, power="running"):
        self.log.clear(); self.writes.clear(); self.records = []; self.power_state = power

    def alerts(self, *kinds):
        return [v[1] for v in self.log if v[0] == "alert" and v[1][0] in kinds]

    def resolved(self, kind):
        return [v[1] for v in self.log if v[0] == "resolve" and v[1][0] == kind]

    def backups_taken(self, reason="nightly"):
        return [v[1] for v in self.commands() if v[1][:3] == ["backup.sh", "--reason", reason]]

    def old_backup(self, hours, **values):
        """The only data backup of a host that has run since long before it."""
        record = self.backup(completed_at=(self.now - timedelta(hours=hours)).isoformat(), **values)
        self.kit["last-backup"] = record
        self.records.append((record["backup_id"] + ".json", copy.deepcopy(record)))
        self.vm["timeCreated"] = (self.now - timedelta(days=90)).isoformat()
        self.started = self.now - timedelta(days=80)


class StopTests(AlwaysOnFixture, unittest.TestCase):
    def test_no_running_time_stops_it(self):
        for uptime in (timedelta(hours=15), timedelta(days=3), timedelta(days=60)):
            with self.subTest(uptime=uptime):
                self.clear()
                self.old_backup(5)
                self.started = self.now - uptime
                self.assertIsNotNone(self.run_ops())
                self.assertNotIn(("deallocate",), self.log)
                self.assertIn("stop: not due", self.status_text())

    def test_every_other_value_keeps_the_daily_stop(self):
        for value in ("true", 1, None, False, [True]):
            with self.subTest(value=value):
                self.clear()
                self.host_values, self.started = {"always_on": value}, self.now - timedelta(hours=15)
                self.run_ops()
                self.assertIn(("deallocate",), self.log)
        with self.subTest("the host file cannot be read"):
            self.clear()
            self.host_values = config.ConfigError("unreadable")
            self.run_ops()
            self.assertIn(("deallocate",), self.log)

    def test_the_instance_file_does_not_count_and_a_line_says_so(self):
        self.host_values, self.values["always_on"] = {}, True
        self.started = self.now - timedelta(hours=15)
        self.run_ops()
        self.assertIn(("deallocate",), self.log)
        self.assertEqual(self.status_text().count(config.ALWAYS_ON_IGNORED), 1)
        self.clear()
        del self.values["always_on"]
        self.run_ops()
        self.assertNotIn(config.ALWAYS_ON_IGNORED, self.status_text())

    def test_a_drill_ignores_the_setting(self):
        self.started = self.now - timedelta(hours=3)
        for case, instance, entry in (("name", {"drill_target": "primary"}, {}), ("record", {}, {"is_drill": True})):
            with self.subTest(case):
                self.clear()
                self.values.pop("drill_target", None)
                self.values.update(instance)
                with (mock.patch.object(config, "target", return_value=dict(entry, status="active")),
                      mock.patch.object(ops, "drill_valid", return_value=True)):
                    self.run_ops()
                self.assertIn(("deallocate",), self.log)

    def test_the_expiry_date_stops_it(self):
        self.vm["tags"]["expires"] = self.now.isoformat()
        self.assertIsNotNone(self.run_ops())
        self.assertEqual(len(self.backups_taken("pre-stop")), 1)
        self.assertEqual(self.power_state, "deallocated")
        self.assertIn("stop: deallocated: expires", self.status_text())
        (alert,) = self.alerts("host-off")
        self.assertIn("This ph-ops run stopped it, because its expiry date has passed.", alert[4])
        for value in (None, "bad"):
            with self.subTest(value=value):
                self.clear()
                self.vm["tags"].pop("expires", None)
                if value:
                    self.vm["tags"]["expires"] = value
                self.run_ops()
                self.assertNotIn(("deallocate",), self.log)
                self.assertTrue(self.alerts("expires"))

    def test_the_forecast_stops_it(self):
        self.forecast = 951
        self.assertIsNotNone(self.run_ops())
        self.assertEqual(self.power_state, "deallocated")
        self.assertTrue(self.alerts("cost-forecast"))
        (alert,) = self.alerts("host-off")
        self.assertIn("This ph-ops run stopped it, because the cost forecast is too high.", alert[4])

    def test_the_cost_guard_stops_it(self):
        answers = {"threshold": (200, 1), "forecast": (1, 951)}
        for case, (spent, projected) in answers.items():
            with self.subTest(case):
                self.clear()
                self.forecast = projected
                with mock.patch.object(cost, "query", side_effect=lambda target, body: cost_tests.response(spent)):
                    ops.cost_guard("primary", sleep=self.sleep)
                self.assertEqual(self.power_state, "deallocated")

    def test_an_old_receipt_with_a_passed_deadline_does_not_stop_it(self):
        self.started = self.now - timedelta(hours=10)
        self.records = [self.start_receipt("80-1", self.started, self.now - timedelta(hours=2))]
        self.assertIsNotNone(self.run_ops())
        self.assertNotIn(("deallocate",), self.log)
        with self.subTest("turned off again"):
            self.log.clear()
            self.host_values = {}
            self.run_ops()
            self.assertIn(("deallocate",), self.log)

    def test_turned_off_again_stops_in_the_next_run(self):
        begin = self.now - timedelta(days=61)
        observed = [("start-" + str(200 + age) + "-1.json", dict(target="primary", vm_id=RESOURCE, observed=True,
                     started_at=(self.now - timedelta(days=age)).isoformat(), stop_due_at=(self.now + timedelta(days=30 - age)).isoformat()))
                    for age in (31, 0)]
        for case, start in (("Azure knows the start", {"side_effect": None, "return_value": begin}),
                            ("only observed receipts are left", {"side_effect": RuntimeError})):
            with self.subTest(case):
                self.clear()
                self.vm["timeCreated"] = (begin - timedelta(days=1)).isoformat()
                self.host_values, self.records = {"always_on": False}, copy.deepcopy(observed)
                with mock.patch.object(azure, "start_time", **start):
                    self.run_ops()
                self.assertIn(("deallocate",), self.log)

    def test_a_session_stop_is_skipped_and_green(self):
        begin = self.now - timedelta(hours=13)
        self.started = begin
        self.records = [self.start_receipt("100-1", begin, self.now - timedelta(hours=1))]
        self.action("stop", "100")
        self.assertIsNotNone(self.power())
        self.assertNotIn(("deallocate",), self.log)
        self.assertIn("stop: skipped: always-on", self.status_text())
        with self.subTest("expired"):
            self.vm["tags"]["expires"] = (self.now - timedelta(minutes=1)).isoformat()
            self.assertIsNotNone(self.power())
            self.assertIn(("deallocate",), self.log)
        with self.subTest("already off"):
            self.log.clear()
            self.assertIsNotNone(self.power())
            self.assertIn("stop: already deallocated", self.status_text())
        with self.subTest("the operator's own stop"):
            self.clear()
            del self.vm["tags"]["expires"]
            self.action("stop")
            self.assertIsNotNone(self.power())
            self.assertIn(("deallocate",), self.log)
        with self.subTest("turned off again"):
            self.clear()
            self.host_values = {}
            self.records = [self.start_receipt("100-1", begin, self.now - timedelta(hours=1))]
            self.action("stop", "100")
            self.assertIsNotNone(self.power())
            self.assertIn("stop: deallocated: session 100 due", self.status_text())


class ReceiptTests(AlwaysOnFixture, unittest.TestCase):
    def starts(self):
        return [value for name, value in self.writes if "/start-" in name]

    def test_ph_power_writes_a_deadline_of_30_days(self):
        self.power_state = "deallocated"
        self.values["daily_run_hours"] = "invalid"  # not read for this host
        self.action("start")
        self.assertIsNotNone(self.power(), self.status_text())
        (receipt,) = self.starts()
        self.assertEqual(timeguard.instant(receipt["stop_due_at"]) - timeguard.instant(receipt["started_at"]), timedelta(days=30))

    def test_ph_ops_writes_a_new_start_receipt_after_30_days(self):
        def start(days, observed=False):
            name, value = self.start_receipt(str(300 + days) + "-1", self.now - timedelta(days=days), self.now)
            return name, dict(value, observed=True) if observed else value
        for case, records, written in (("none", [], True), ("30 days", [start(30)], False), ("31 days", [start(31)], True),
                                       ("an old one and a new one", [start(40), start(9, True)], False),
                                       ("a stop follows it", [start(9), self.stop_receipt("350-1", self.now - timedelta(days=8))], True)):
            with self.subTest(case):
                self.clear()
                self.old_backup(5)
                self.records.extend(records)
                self.run_ops()
                self.assertEqual(len(self.starts()), int(written))
                if written:
                    (receipt,) = self.starts()
                    self.assertIs(receipt["observed"], True)
                    self.assertEqual(timeguard.instant(receipt["started_at"]), self.now)
                    self.assertEqual(timeguard.instant(receipt["stop_due_at"]), self.now + timedelta(days=30))
                    since = self.now - timedelta(days=31) if case == "31 days" else None
                    self.assertEqual("running_since" in receipt and timeguard.instant(receipt["running_since"]) or None, since)
        with self.subTest("a daily-stop host with a start that Azure knows"):
            self.clear()
            self.host_values, self.started = {}, self.now - timedelta(hours=2)
            self.run_ops()
            self.assertEqual(self.starts(), [])


    def test_only_an_observed_receipt_names_an_earlier_start(self):
        begin, early = self.now, self.now - timedelta(days=31)
        for value, expected in ((early.isoformat(), early), ((begin + timedelta(hours=1)).isoformat(), begin), ("bad", begin),
                                (None, begin), (7, begin)):
            with self.subTest(value=value):
                receipt = dict(started_at=begin.isoformat(), running_since=value)
                self.assertEqual(ops.running_since(dict(receipt, observed=True)), expected)
                self.assertEqual(ops.running_since(receipt), begin)


class CatchUpTests(AlwaysOnFixture, unittest.TestCase):
    def missed(self, hours=34):
        self.clear()
        self.old_backup(hours)

    def test_a_25_hour_gap_is_no_finding(self):
        for hours, limit, taken in ((25, 24, 0), (26, 24, 0), (26.1, 24, 1), (29, 30, 0), (30.1, 30, 1)):
            with self.subTest(hours=hours, limit=limit):
                self.missed(hours)
                self.values["backup_runtime_threshold_hours"] = limit
                self.assertIsNotNone(self.run_ops(), self.status_text())
                self.assertEqual(self.alerts("dead-man", "backup-failed"), [])
                self.assertEqual(len(self.backups_taken()), taken)
        with self.subTest("a daily-stop host keeps its own limit"):
            self.missed(25)
            self.values["backup_runtime_threshold_hours"] = 24
            self.host_values = {}
            with mock.patch.object(ops, "stop_due", return_value=False):
                self.assertIsNone(self.run_ops())
            self.assertEqual([v[:3] for v in self.alerts("dead-man")], [("dead-man", "primary", "runtime")])
            self.assertEqual(self.backups_taken(), [])

    def test_a_missed_backup_leads_to_one_catch_up(self):
        self.missed()
        self.assertIsNotNone(self.run_ops(), self.status_text())
        self.assertEqual(len(self.backups_taken()), 1)
        self.assertEqual(self.alerts("dead-man", "backup-failed"), [])
        self.assertIn(("backup-failed", "primary", "ops"), self.resolved("backup-failed"))
        self.log.clear()
        self.writes.clear()
        self.assertIsNotNone(self.run_ops())
        self.assertEqual(self.backups_taken(), [])

    def test_a_failed_catch_up_gives_one_alert(self):
        for case in ("exit code", "error"):
            with self.subTest(case):
                self.missed()
                original = self.command

                def command(target, name, *args, **kwargs):
                    if case == "error" and name == "sf-backup-nightly":
                        raise context.WorkflowError("azure-error")
                    return original(target, name, *args, **kwargs)
                self.fail_command = "backup.sh" if case == "exit code" else None
                with mock.patch.object(runcmd, "RunCommand", side_effect=command):
                    self.assertIsNone(self.run_ops())
                self.assertEqual([v[:3] for v in self.alerts("dead-man", "backup-failed")], [("backup-failed", "primary", "ops")])
                self.assertRegex(self.alerts("backup-failed")[0][4], ops.FAILED_AT)
                self.assertLessEqual(len(self.backups_taken()), 1)
                self.assertNotIn(("deallocate",), self.log)

    def test_a_lost_connection_during_the_catch_up_gives_one_alert(self):
        self.missed()
        original = self.command

        def command(target, name, *args, **kwargs):
            if name == "sf-backup-nightly":
                raise runcmd.RunCommandTransportError()
            return original(target, name, *args, **kwargs)
        with mock.patch.object(runcmd, "RunCommand", side_effect=command):
            self.assertIsNone(self.run_ops())
        self.assertEqual([v[0] for v in self.alerts("dead-man", "backup-failed", "agent-unavailable")], ["agent-unavailable"])

    def test_when_no_catch_up_is_tried_the_dead_man_alert_stays(self):
        def tag():
            self.vm["tags"]["sf-recovery-sha"] = "b" * 40

        def last_op(operation, hours):
            return {"operation": operation, "phase": "running", "started_at": (self.now - timedelta(hours=hours)).isoformat()}
        cases = {
            "an upgrade waits for its finalize": lambda: self.kit.update({"last-op": {"operation": "upgrade", "phase": "healthy-awaiting-handoff"}}),
            "a recovery tag": tag,
            "a backup runs now": lambda: self.kit.update({"last-op": last_op("backup", hours=1)}),
            "a backup without a start time": lambda: self.kit.update({"last-op": {"operation": "backup", "phase": "running"}}),
            "a restore was cut off": lambda: self.kit.update({"last-op": last_op("restore", hours=9)}),
            "outside the duty window": lambda: self.values.update(timezone="Pacific/Kiritimati"),  # 02:00
            "no credential": lambda: self.patch(mock.patch.object(azure, "user_delegation_sas", side_effect=ValueError)),
            "no time left": lambda: self.patch(mock.patch.object(ops, "job_deadline", side_effect=lambda t: self.now + timedelta(minutes=139))),
        }
        for case, change in cases.items():
            with self.subTest(case):
                self.setUp()
                self.missed()
                change()
                self.assertIsNone(self.run_ops())
                self.assertEqual(self.backups_taken(), [])
                self.assertEqual([v[:3] for v in self.alerts("dead-man", "backup-failed")], [("dead-man", "primary", "runtime")])

    def valid_credential(self):
        """The re-mint is then not due and uses no slot."""
        self.records.append(("sas-99-1.json", dict(target="primary", vm_id=RESOURCE, vm_guid=self.vm["vmId"], minted_at=self.now.isoformat(),
                             recipient_fp=ops.envelope.fingerprint(self.vm["tags"]["sf-delivery-recipient"].split(";")[0]),
                             expires_at=(self.now + timedelta(days=6)).isoformat())))

    def cut_off(self, phase="running", service="running", hours=14):
        """What the kit shows after a backup that was cut off: sfctl recover closes service-op and leaves last-op."""
        self.kit["last-op"] = {"operation": "backup", "phase": phase, "started_at": (self.now - timedelta(hours=hours)).isoformat()}
        self.kit["service-op"] = {"protocol": 1, "operation": "backup", "phase": service}
        original = self.command

        def command(*args, **kwargs):
            value = original(*args, **kwargs)
            inner = value.run

            def run(argv, **options):
                if argv == ["sfctl", "recover"]:
                    self.kit["service-op"]["phase"] = "complete"
                return inner(argv, **options)
            value.run = run
            return value
        return mock.patch.object(runcmd, "RunCommand", side_effect=command)

    def test_an_interrupted_backup_is_recovered_first(self):
        recover, backup = ["sfctl", "recover"], ["backup.sh", "--reason"]
        for case, values, expected in (
                ("its error was recorded", dict(phase="failed"), [recover, backup]),
                ("the host was reset", {}, [recover, backup]),
                ("the host was reset one hour ago", dict(hours=1), [recover, backup]),
                ("the host was reset during the upload", dict(service="complete"), [backup])):
            with self.subTest(case):
                self.setUp()
                self.missed()
                self.valid_credential()
                with self.cut_off(**values):
                    self.assertIsNotNone(self.run_ops(), self.status_text())
                self.assertEqual([v[1][:2] for v in self.commands()], expected)
                self.assertEqual(self.alerts("dead-man", "backup-failed"), [])

    def test_no_slot_or_time_left_is_no_failed_backup(self):
        dead_man = [("dead-man", "primary", "runtime")]
        with self.subTest("139 minutes left"):
            self.missed()
            self.valid_credential()
            with mock.patch.object(ops, "job_deadline", side_effect=lambda t: self.now + timedelta(minutes=139)):
                self.assertIsNone(self.run_ops())
            self.assertIn("re-mint: not due", self.status_text())
            self.assertIn("catch-up backup: deferred: per-run budget", self.status_text())
            self.assertEqual(self.commands(), [])
            self.assertEqual([v[:3] for v in self.alerts("dead-man", "backup-failed")], dead_man)
        with self.subTest("the re-mint and the recovery used both slots"):
            self.setUp()
            self.missed()
            with self.cut_off():
                self.assertIsNone(self.run_ops())
            self.assertEqual([v[1][:2] for v in self.commands()], [["sfctl", "set-backup-credential"], ["sfctl", "recover"]])
            self.assertEqual([v[:3] for v in self.alerts("dead-man", "backup-failed")], dead_man)

    def test_a_later_backup_covers_a_stop_without_one(self):
        def stopped():
            self.missed(5)
            name, stop = self.stop_receipt("350-1", self.now - timedelta(hours=8))
            self.records.append((name, stop))
            return "stop-" + stop["stop_operation_id"]
        key = stopped()
        self.assertIsNotNone(self.run_ops(), self.status_text())
        self.assertIn(("dead-man", "primary", key), self.resolved("dead-man"))
        with self.subTest("no backup since that stop"):
            stopped()
            self.records[-1][1]["stopped_at"] = (self.now - timedelta(hours=2)).isoformat()
            self.assertIsNone(self.run_ops())
            self.assertEqual([v[:3] for v in self.alerts("dead-man")], [("dead-man", "primary", key)])
        with self.subTest("a daily-stop host still needs a stop with a backup"):
            stopped()
            self.host_values = {}
            self.started = self.now - timedelta(hours=2)
            self.assertIsNone(self.run_ops())
            self.assertIn(("dead-man", "primary", key), [v[:3] for v in self.alerts("dead-man")])

    def test_a_restored_host_gets_no_second_backup(self):
        self.missed()
        self.kit = {"last-op": {"operation": "restore", "phase": "complete", "completed_at": self.now.isoformat()}}
        self.fail_command = "backup.sh"
        self.assertIsNone(self.run_ops())
        self.assertEqual(len(self.backups_taken()), 1)


class HostOffTests(AlwaysOnFixture, unittest.TestCase):
    def test_it_opens_while_the_host_is_off_and_never_starts_it(self):
        for state in ("deallocated", "stopped"):
            with self.subTest(state):
                self.clear(state)
                self.assertIsNotNone(self.run_ops())
                (alert,) = self.alerts("host-off")
                self.assertEqual(alert[:4], ("host-off", "primary", "ops", "host-off: primary"))
                for part in START + ["expiry date", "cost forecast", "Azure budget", "a person stopped it", "Activity log", "No workflow starts"]:
                    self.assertIn(part, alert[4])
                self.assertNotIn("This ph-ops run stopped it", alert[4])
                self.assertNotIn(("start",), self.log)
        with self.subTest("expired before this run"):
            self.clear("deallocated")
            self.vm["tags"]["expires"] = (self.now - timedelta(days=1)).isoformat()
            self.run_ops()
            self.assertIn("Its expiry date has passed", self.alerts("host-off")[0][4])

    def test_it_closes(self):
        closed = [("host-off", "primary", "ops")]
        with self.subTest("the host runs"):
            self.run_ops()
            self.assertEqual((self.resolved("host-off"), self.alerts("host-off")), (closed, []))
        with self.subTest("the setting is off"):
            self.clear("deallocated")
            self.host_values = {}
            self.run_ops()
            self.assertEqual((self.resolved("host-off"), self.alerts("host-off")), (closed, []))
        with self.subTest("no VM"):
            self.clear()
            self.host_values = {"always_on": True}
            with mock.patch.object(azure, "vm_show", return_value=None):
                self.run_ops()
            self.assertEqual((self.resolved("host-off"), self.alerts("host-off")), (closed, []))

    def test_an_unknown_state_changes_nothing(self):
        for name, patch in (("power", mock.patch.object(azure, "power_state", side_effect=RuntimeError)),
                            ("a state in between", mock.patch.object(azure, "power_state", side_effect=lambda t: "starting")),
                            ("VM", mock.patch.object(azure, "vm_show", side_effect=RuntimeError))):
            with self.subTest(name), patch:
                self.clear()
                self.run_ops()
                self.assertEqual((self.resolved("host-off"), self.alerts("host-off")), ([], []))


class LongRunTests(AlwaysOnFixture, unittest.TestCase):
    """Two ph-ops runs and one nightly backup a day; the receipts have a creation time, and only 47 days are read."""

    download = verify_tests.BackupVerifyTests.download

    def setUp(self):
        super().setUp()
        self.created, self.run_number = {}, 1000
        self.patch(mock.patch.object(ops, "read_receipts", side_effect=self.horizon))
        self.properties = {"properties": {"contentLength": 100}, "metadata": dict(
            {key: "fixture" for key in backupcheck.METADATA}, target="primary", vm_id=RESOURCE)}
        self.header, self.downloads = b"age-encryption.org/v1\nfixture", []
        self.patch(mock.patch.object(azure, "blob_properties", side_effect=lambda *a, **k: copy.deepcopy(self.properties)))
        self.patch(mock.patch.object(azure, "az", side_effect=self.download))
        self.patch(mock.patch.object(azure, "blob_list", side_effect=lambda *a, **k: [
            {"name": v["blob"], "properties": {"creationTime": v["completed_at"]}} for n, v in self.records
            if "blob" in v and self.now - timeguard.instant(v["completed_at"]) < timedelta(days=45)]))

    def horizon(self, target, *, now, days):
        for name, _ in self.records:
            self.created.setdefault(name, self.now)
        return copy.deepcopy([(n, v) for n, v in self.records if self.created[n] >= now - timedelta(days=days, minutes=20)])

    def step(self, moment, function):
        self.now, self.run_number = moment, self.run_number + 1
        self.vm["tags"]["expires"] = (moment + timedelta(days=20)).isoformat()
        self.log.clear()
        with mock.patch.dict(os.environ, GITHUB_RUN_ID=str(self.run_number)):
            result = function()
        self.assertIsNotNone(result, (moment, self.status_text()))
        self.assertNotIn(("deallocate",), self.log)

    def backup_at(self, moment):
        self.sequence += 1
        self.now = moment
        self.kit["last-backup"] = record = self.backup(completed_at=moment.isoformat(), backup_id=f"{self.sequence:032x}",
                                                       blob=f"backups/paperclip-hermes-{moment:%Y%m%dT%H%M%SZ}-{self.sequence:x}.tar.age")
        self.records.append((record["backup_id"] + ".json", copy.deepcopy(record)))
        self.created[record["backup_id"] + ".json"] = moment

    def test_60_and_100_days_without_a_restart(self):
        begin = self.started = self.now
        self.power_state = "deallocated"
        self.action("start")
        self.step(begin, self.power)
        self.assertEqual(len([n for n, _ in self.records if n.startswith("start-")]), 1)
        midnight = begin.replace(hour=0)
        for number in range(1, 101):
            day = midnight + timedelta(days=number)
            # The backups are at 21:15 local time, which is one UTC hour later after the clock went back.
            self.backup_at(day - timedelta(hours=2 if number > 40 else 3, minutes=-15))
            for hour in (7, 21):
                self.step(day.replace(hour=hour), self.run_ops)
                self.assertEqual(self.backups_taken(), [])
                self.assertEqual(self.alerts("dead-man", "backup-failed", "host-off"), [])
            if number in (60, 100):
                with self.subTest(days=number):
                    self.step(day.replace(hour=22), lambda: backupcheck.verify("primary"))
                    self.assertFalse(self.alerts("backup-verify-failed"))
                with self.subTest("a day before the oldest start receipt that is still read", days=number):
                    kept, lost = self.records, (midnight + timedelta(days=number - 40)).date()
                    self.records = [(n, v) for n, v in kept
                                    if "completed_at" not in v or timeguard.instant(v["completed_at"]).date() != lost]
                    self.log.clear()
                    self.assertIsNone(self.verify_status())
                    self.assertIn("No data backup for a day the VM ran: " + lost.isoformat(), self.status_text())
                    self.records = kept
        observed = [v for n, v in self.records if n.startswith("start-") and v.get("observed")]
        self.assertEqual(len(observed), 3)
        self.assertEqual({timeguard.instant(v["running_since"]) for v in observed}, {begin})
        # Turned off after 100 days, also when Azure does not tell the start time.
        with mock.patch.object(azure, "start_time", side_effect=RuntimeError), mock.patch.dict(os.environ, GITHUB_RUN_ID="9000"):
            self.host_values = {}
            self.log.clear()
            self.run_ops()
        self.assertIn(("deallocate",), self.log)

    def verify_status(self):
        try:
            return backupcheck.verify("primary")
        except context.WorkflowError:
            return None

    def verify_backups(self, *stamps, now):
        self.records, self.created = [], {}
        for stamp in stamps:
            self.backup_at(stamp)
        name, value = self.start_receipt("80-1", stamps[0] - timedelta(hours=1), now)
        self.records.append((name, value))
        self.now = now
        self.created[name] = stamps[0]
        self.log.clear()
        try:
            return backupcheck.verify("primary") is not None
        except context.WorkflowError:
            return False

    def test_backup_verify_accepts_a_gap_of_25_hours_over_midnight(self):
        def at(day, hour, minute=30):
            return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)
        # 19:30 in New York is 23:30 UTC in summer time and 00:30 UTC after it: 1 November has no backup of its own.
        shifted = (at(1, 0) - timedelta(hours=1), at(2, 0), at(3, 0))
        now = at(3, 7)
        self.assertTrue(self.verify_backups(*shifted, now=now), self.status_text())
        with self.subTest("a daily-stop host"):
            self.host_values = {}
            self.assertFalse(self.verify_backups(*shifted, now=now))
        self.host_values = {"always_on": True}
        missed = "No data backup for a day the VM ran: 2026-11-02"
        with self.subTest("a missed backup that ph-ops made good is a line, not a finding"):
            self.assertTrue(self.verify_backups(at(1, 21), at(3, 7), now=at(4, 7)), self.status_text())
            self.assertIn("missed backup: none is dated 2026-11-02; the next one came 34 hours after the last one", self.status_text())
            self.assertNotIn(missed, self.status_text())
        for case, stamps, now in (("no catch-up before the next nightly backup", (at(1, 21), at(3, 21)), at(4, 7)),
                                  ("the clock went forward in between", (at(1, 21), at(3, 20)), at(4, 7)),
                                  ("no backup since then", (at(1, 21),), at(3, 7))):
            with self.subTest(case):
                self.assertFalse(self.verify_backups(*stamps, now=now))
                self.assertIn(missed, self.status_text())
        with self.subTest("a daily-stop host with the same backups"):
            self.host_values = {}
            self.assertFalse(self.verify_backups(at(1, 21), at(3, 7), now=at(4, 7)))


class ConfigTests(unittest.TestCase):
    INSTANCE, ENTRY = {"drill_target": "drill"}, {"status": "active"}

    def value(self, host, name="primary", instance=INSTANCE, entry=ENTRY):
        return config.always_on_value(host, name, instance, entry)

    def test_only_a_json_true_counts(self):
        self.assertIs(self.value({"always_on": True}), True)
        for value in ("true", "True", 1, 1.0, None, False, [], {"a": 1}):
            with self.subTest(value=value):
                self.assertIs(self.value({"always_on": value}), False)
        for host in (None, [], {}):
            self.assertIs(self.value(host), False)

    def test_a_drill_and_an_unknown_target_entry_never_count(self):
        on = {"always_on": True}
        self.assertIs(self.value(on, "drill"), False)
        self.assertIs(self.value(on, "drill", {}), False)  # drill is the default name
        self.assertIs(self.value(on, "test", {"drill_target": "test"}), False)
        for entry in (None, {"is_drill": True}, {"is_drill": "true"}):
            self.assertIs(self.value(on, entry=entry), False)

    def files(self, **files):
        def load(path):
            value = files.get({HOST_FILE: "host", "config/instance.tfvars.json": "instance", "config/targets/primary.json": "target"}[path])
            if value is None:
                raise config.ConfigError(path)
            return copy.deepcopy(value)
        return mock.patch.object(config, "load", side_effect=load)

    def test_every_unreadable_file_keeps_the_daily_stop(self):
        files = {"host": {"always_on": True}, "instance": {}, "target": self.ENTRY}
        with self.files(**files):
            self.assertIs(config.always_on("primary"), True)
        for name in files:
            with self.subTest(name), self.files(**dict(files, **{name: None})):
                self.assertIs(config.always_on("primary"), False)
        with self.subTest("the instance file does not count"), self.files(**dict(files, host={}, instance={"always_on": True})):
            self.assertIs(config.always_on("primary"), False)

    def test_terraform_gets_the_decision_and_never_the_raw_value(self):
        for value, name, expected in ((True, "primary", True), ("true", "primary", False), (1, "primary", False), (None, "primary", False), (True, "drill", False)):
            with self.subTest(value=value, name=name):
                result = config.host_variables({"name": "x", "always_on": value}, name, {}, self.ENTRY)
                self.assertEqual(result, {"name": "x", "always_on": expected})
                self.assertIs(result["always_on"], expected)
        self.assertEqual(config.host_variables({"name": "x"}, "primary", {}, self.ENTRY), {"name": "x"})
        with self.files(host={"name": "x"}):  # without the key, no other file is read
            self.assertEqual(config.load_host_variables("primary"), {"name": "x"})
        with self.files(host={"always_on": "true"}, instance={}, target=self.ENTRY):
            self.assertEqual(config.load_host_variables("primary"), {"always_on": False})
        with self.files(host={"always_on": True}, target=self.ENTRY), self.assertRaises(config.ConfigError):
            config.load_host_variables("primary")

    def test_only_a_json_false_turns_the_budget_webhook_off(self):
        for value, expected in ((False, False), (True, True), ("false", True), (0, True), (None, True)):
            with self.subTest(value=value), self.files(host={"budget_webhook": value}):  # no other file is read
                for result in (config.load_host_variables("primary"), config.host_variables({"budget_webhook": value}, "primary", {}, self.ENTRY)):
                    self.assertIs(result["budget_webhook"], expected)

    def test_no_workflow_reads_the_host_file_for_terraform_in_another_way(self):
        readers = {"config.py", "ops.py", "monitor.py", "plan.py", "tailscale.py", "vaultmove.py"}  # plan.py normalizes; the others read one setting
        found, users = set(), set()
        for path in sorted((TOOLS / "sfwf").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name)):
                    name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                    if name == "load" and "config/host-" in ast.unparse(node):
                        found.add(path.name)
                    elif name == "load_host_variables":
                        users.add(path.name)
        self.assertEqual(found, readers)
        self.assertEqual(users, {"deploy.py", "move.py", "restore.py", "selftest.py", "teardown.py"})

    def test_the_settings_that_it_needs(self):
        guid = str(uuid.UUID(int=4))
        good = {"always_on": True, "operator_email": "operator@example.com",
                "alert_application": {"object_id": guid, "identifier_uri": "api://" + guid, "monitor_application_id": guid}}
        self.assertIsNone(config.always_on_refusal(good, "primary"))
        for key in ("operator_email", "object_id", "identifier_uri", "monitor_application_id"):
            for value in (None, "", " ", 5, "<fill in>", "00000000-0000-0000-0000-000000000000", "replace-me"):
                with self.subTest(key=key, value=value):
                    bad = copy.deepcopy(good)
                    (bad if key == "operator_email" else bad["alert_application"])[key] = value
                    text = config.always_on_refusal(bad, "primary")
                    self.assertIn(key + " in config/host-primary.tfvars.json", text)
                    self.assertIsNone(config.always_on_refusal(dict(bad, always_on=False), "primary"))
        self.assertIn("always_on needs the budget webhook", config.always_on_refusal(dict(good, budget_webhook=False), "primary"))
        self.assertIsNone(config.always_on_refusal(dict(good, budget_webhook=False, always_on=False), "primary"))
        self.assertIsNone(config.always_on_refusal(dict(good, budget_webhook=True), "primary"))
        for value in (None, "x", []):
            self.assertIn("alert_application.object_id, alert_application.identifier_uri, alert_application.monitor_application_id",
                          config.always_on_refusal(dict(good, alert_application=value), "primary"))


if __name__ == "__main__":
    unittest.main()
