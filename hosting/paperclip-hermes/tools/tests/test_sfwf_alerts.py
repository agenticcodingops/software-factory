"""Write-only notifications against a local fake issues/GraphQL service."""

import ast
import copy
import json
import urllib.error
from unittest import mock

from test_sfwf_config import FakeAPITestCase
from test_sfwf_stdlib import TOOLS
from sfwf import alerts, status

BOT = {"login": "github-actions[bot]", "type": "Bot"}


class AlertTests(FakeAPITestCase):
    def setUp(self):
        super().setUp()
        self.issues = []
        self.pin_failure = False
        def respond(method, path, body):
            if path == "/graphql":
                return 200, {"errors": ["refused"]} if self.pin_failure else {"data": {"pinIssue": {"issue": {"id": "fixture"}}}}
            if method == "GET":
                return 200, copy.deepcopy(self.issues)
            if method == "POST":
                issue = dict(body, user=BOT, number=len(self.issues) + 1, node_id="fixture-" + str(len(self.issues) + 1))
                self.issues.append(issue)
                return 201, issue
            number = int(path.rsplit("/", 1)[1])
            issue = next(issue for issue in self.issues if issue["number"] == number)
            issue.update(body)
            return 200, issue
        self.respond = respond

    def test_dedupe_resolve_kit_stderr_and_status(self):
        for i in range(2):
            self.assertIsNone(alerts.open_or_update("disk", "demo", "disk", "Disk pressure", "canonical"))
        self.assertEqual(len(self.issues), 1)
        self.assertEqual(self.issues[0]["labels"], ["ops-alert"])
        self.assertIsNone(alerts.resolve("disk", "demo", "disk"))
        self.assertEqual(self.issues[0]["state"], "closed")
        self.assertIsNone(alerts.from_kit_stderr("demo", "ops-alert: private details"))
        self.assertNotIn("private details", self.issues[1]["body"])
        self.assertIsNone(status.update("ph-ops.yml", "demo", "healthy"))
        self.assertTrue(any(call[1] == "/graphql" for call in self.calls))
        self.assertFalse(any("/pulls" in call[1] for call in self.calls))
        with self.assertRaises(ValueError):
            alerts.open_or_update("recipient-unproven", "demo", "key", "title", "text")

    def test_ops_alert_kinds_markers_reopen_dedupe_and_resolve(self):
        for kind in ("dead-man", "backup-failed", "backup-verify-failed"):
            with self.subTest(kind=kind):
                self.issues.clear()
                marker = f"<!-- sf-alert kind={kind} target=demo key=backup:1 -->"
                alerts.open_or_update(kind, "demo", "backup:1", "Backup duty", "failed")
                self.assertEqual(self.issues[0]["body"], marker + "\nfailed")
                self.assertEqual(self.issues[0]["labels"], ["ops-alert"])
                self.issues.append(dict(self.issues[0], number=5))
                alerts.resolve(kind, "demo", "backup:1")
                self.assertTrue(all(issue["state"] == "closed" for issue in self.issues))
                self.assertEqual(self.issues[1]["body"], alerts.DUPLICATE)
                alerts.open_or_update(kind, "demo", "backup:1", "Backup duty", "failed again")
                self.assertEqual(len(self.issues), 2)
                self.assertEqual(self.issues[0]["state"], "open")
                self.assertEqual(self.issues[0]["body"], marker + "\nfailed again")
        with self.assertRaises(ValueError):
            alerts.open_or_update("unknown-backup", "demo", "backup:1", "Backup", "failed")

    def test_closed_alert_is_reopened_and_rewritten(self):
        marker = alerts._marker("disk", "demo", "disk")
        self.issues = [{"user": BOT, "number": 4, "node_id": "fixture", "state": "closed", "body": marker + "\nedited", "labels": ["foreign"]}]
        alerts.open_or_update("disk", "demo", "disk", "canonical title", "canonical body")
        self.assertEqual(self.issues[0]["state"], "open")
        self.assertEqual(self.issues[0]["body"], marker + "\ncanonical body")
        self.assertEqual(self.issues[0]["title"], "canonical title")
        self.assertEqual(self.issues[0]["labels"], ["ops-alert"])

    def test_reopen_failure_preserves_open_duplicate(self):
        marker = alerts._marker("disk", "demo", "disk")
        for failure in (8, 9, None):
            with self.subTest(failure=failure):
                self.issues = [dict(user=BOT, number=n, state=state, body=marker)
                               for n, state in ((8, "closed"), (9, "open"))]
                self.calls.clear()
                original = self.respond
                def respond(method, path, body):
                    if method == "PATCH" and path.endswith("/" + str(failure)):
                        return 500, {}
                    return original(method, path, body)
                self.respond = respond
                try:
                    if failure:
                        with self.assertRaises(urllib.error.HTTPError) as raised:
                            alerts.open_or_update("disk", "demo", "disk", "Disk", "fixed")
                        self.assertEqual(raised.exception.code, 500)
                    else:
                        alerts.open_or_update("disk", "demo", "disk", "Disk", "fixed")
                    base = "/repos/example-org/example-instance/issues/"
                    expected = [("PATCH", base + "8", {"title": "Disk", "body": marker + "\nfixed", "state": "open", "labels": ["ops-alert"]})]
                    if failure != 8:
                        expected.append(("PATCH", base + "9", {"state": "closed", "body": alerts.DUPLICATE}))
                    self.assertEqual([call[:3] for call in self.calls if call[0] == "PATCH"], expected)
                    self.assertTrue(any(issue["state"] == "open" for issue in self.issues))
                    if failure is None:
                        self.assertEqual([issue["state"] for issue in self.issues], ["open", "closed"])
                finally:
                    self.respond = original

    def test_status_rejects_both_section_delimiters(self):
        for delimiter in ("<!-- sf-status writer=ph-ops.yml target=demo -->", "<!-- /sf-status -->"):
            with self.subTest(delimiter=delimiter), self.assertRaises(ValueError):
                status.update("ph-ops.yml", "demo", "before\n" + delimiter + "\nafter")
        self.assertEqual(self.calls, [])
        status.update("ph-ops.yml", "demo", "before\nordinary text\nafter")
        status.update("ph-host-monitor.yml", "all", "healthy")
        self.assertIn("before\nordinary text\nafter", self.issues[0]["body"])

    def test_duplicate_markers_collapse(self):
        marker = alerts._marker("disk", "demo", "disk")
        self.issues = [{"user": BOT, "number": n, "state": "open", "body": marker} for n in (8, 2, 5)]
        alerts.open_or_update("disk", "demo", "disk", "Disk", "fixed")
        for issue in self.issues:
            with self.subTest(number=issue["number"]):
                self.assertEqual(issue["state"], "open" if issue["number"] == 2 else "closed")
                if issue["number"] != 2:
                    self.assertEqual(issue["body"], alerts.DUPLICATE)

    def test_status_sections_independent(self):
        status.update("ph-ops.yml", "demo", "ops one")
        self.issues[0]["body"] = self.issues[0]["body"] + "foreign suffix\n"
        status.update("ph-host-monitor.yml", "all", "monitor one")
        status.update("ph-ops.yml", "demo", "ops two")
        self.assertEqual(len(self.issues), 1)
        self.assertIn("monitor one", self.issues[0]["body"])
        self.assertIn("ops two", self.issues[0]["body"])
        self.assertNotIn("ops one", self.issues[0]["body"])
        self.assertNotIn("foreign", self.issues[0]["body"])
        self.assertEqual(len([call for call in self.calls if call[1] == "/graphql"]), 3)

    def test_status_section_lost_to_a_concurrent_writer_is_merged_again(self):
        for races, kept in ((1, True), (2, True), (9, False)):
            with self.subTest(races=races):
                self.issues.clear()
                self.calls.clear()
                status.update("ph-plan.yml", "demo", "plan")
                stale, original, lost = self.issues[0]["body"], self.respond, []
                def respond(method, path, body):
                    result = original(method, path, body)
                    if method == "PATCH" and len(lost) < races:
                        # The other writer read the issue before this update and writes afterwards.
                        lost.append(path)
                        self.issues[0]["body"] = stale.replace("plan\n<", "other plan\n<")
                    return result
                self.respond = respond
                try:
                    self.assertIsNone(status.update("ph-ops.yml", "demo", "ops"))
                finally:
                    self.respond = original
                self.assertEqual("\nops\n" in self.issues[0]["body"], kept)
                self.assertIn("other plan", self.issues[0]["body"])
                self.assertEqual(len([call for call in self.calls if call[0] == "PATCH"]), min(races + 1, status.ATTEMPTS))

    def test_status_check_failure_keeps_the_written_section(self):
        original, reads = self.respond, []
        def respond(method, path, body):
            if method == "GET":
                reads.append(path)
                if len(reads) == 2:
                    return 500, {}
                if len(reads) == 4:
                    return 200, []  # the new issue is not listed yet
            return original(method, path, body)
        self.respond = respond
        for _ in range(2):
            self.issues.clear()
            self.assertIsNone(status.update("ph-ops.yml", "demo", "ops"))
            self.assertEqual(len(self.issues), 1)
            self.assertIn("\nops\n", self.issues[0]["body"])

    def test_alerts_preserve_human_and_embedded_markers(self):
        marker = alerts._marker("disk", "demo", "disk")
        self.issues = [{"number": 10, "user": {"login": "operator", "type": "User"}, "body": marker + "\nhuman notes"},
                       {"number": 11, "user": BOT, "body": "Copied alert\n" + marker}]
        original = copy.deepcopy(self.issues)
        alerts.open_or_update("disk", "demo", "disk", "Disk", "actual alert")
        alerts.resolve("disk", "demo", "disk")
        self.assertEqual(self.issues[:2], original)
        self.assertEqual(self.issues[2]["state"], "closed")

    def test_alert_text_and_reason_cannot_inject_marker(self):
        injected = alerts._marker("disk", "demo", "disk")
        alerts.open_or_update("recipient-unproven", "demo", "pin", "Pin refused", injected, reason=injected)
        body = self.issues[0]["body"]
        self.assertEqual(body.count("<!--"), 1)
        self.assertNotIn(injected, body)
        alerts.resolve("recipient-unproven", "demo", "pin", injected)
        self.assertEqual(self.issues[0]["body"].count("<!--"), 1)

    def test_status_preserves_human_and_unanchored_issues(self):
        forged = "<!-- sf-status writer=ph-deploy.yml target=demo -->\nForged deploy\n<!-- /sf-status -->"
        self.issues = [{"number": 10, "node_id": "human", "title": "Status", "user": {"login": "operator", "type": "User"}, "body": status.MARKER + "\n" + forged},
                       {"number": 11, "node_id": "bot", "title": "Status", "user": BOT, "body": "notes\n" + status.MARKER + "\n" + forged}]
        original = copy.deepcopy(self.issues)
        status.update("ph-ops.yml", "demo", "healthy")
        self.assertEqual(self.issues[:2], original)
        self.assertEqual(len(self.issues), 3)
        self.assertNotIn("Forged deploy", self.issues[2]["body"])

    def test_status_pin_failure_recorded(self):
        self.pin_failure = True
        self.assertIsNone(status.update("ph-ops.yml", "demo", "healthy"))
        self.assertIn("Pin refusal", self.issues[0]["body"])

    def test_resolve_superseded_closes_only_earlier_open_keys(self):
        for key in ("session-1", "session-2", "session-3", "ph-power.yml"):
            alerts.open_or_update("stop-outstanding", "demo", key, "stop-outstanding: demo", "open " + key)
        alerts.open_or_update("stop-outstanding", "other", "session-1", "stop-outstanding: other", "other")
        self.issues.append(dict(self.issues[0], number=9, user={"login": "someone"}))
        closed = dict(self.issues[1], number=10, state="closed")
        self.issues.append(closed)
        self.calls.clear()
        self.assertIsNone(alerts.resolve_superseded("stop-outstanding", "demo", "session-", "session-3"))
        state = {(i["number"]): i["state"] for i in self.issues}
        self.assertEqual(state, {1: "closed", 2: "closed", 3: "open", 4: "open", 5: "open", 9: "open", 10: "closed"})
        self.assertEqual(len([c for c in self.calls if c[0] == "PATCH"]), 2)
        self.assertEqual(self.issues[0]["body"].split("\n")[0], alerts._marker("stop-outstanding", "demo", "session-1"))
        alerts.open_or_update("stop-outstanding", "demo", "session-2", "stop-outstanding: demo", "open again")
        alerts.resolve_superseded("stop-outstanding", "demo", "session-", "session-2", "session-3")
        self.assertEqual([self.issues[index]["state"] for index in (1, 2)], ["open", "open"])
        with self.assertRaises(ValueError):
            alerts.resolve_superseded("stop-outstanding", "demo", "session-", "bad key")

    def test_no_issue_state_returned(self):
        self.assertFalse(hasattr(alerts, "is_open"))
        for path in list((TOOLS / "sfwf").glob("*.py")) + [TOOLS / "sf-workflow.py"]:
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if path.name not in ("alerts.py", "status.py") and isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn("/issues", node.value, path.name)
            if path.name in ("alerts.py", "status.py"):
                for function in tree.body:
                    if isinstance(function, ast.FunctionDef) and not function.name.startswith("_"):
                        with self.subTest(file=path.name, function=function.name):
                            self.assertFalse(any(isinstance(node, ast.Return) and node.value is not None and not (isinstance(node.value, ast.Constant) and node.value.value is None) for node in ast.walk(function)))
