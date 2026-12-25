import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest import mock
import uuid

import azure_cli

SPEC = importlib.util.spec_from_file_location("alert_app", Path(__file__).resolve().parents[1] / "alert-app.py")
alert_app = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(alert_app)


def guid(number):
    return str(uuid.UUID(int=number))


TENANT, MONITOR = guid(1), guid(2)
NAME = "sf-example-budget-webhook"


class Entra:
    """A small in-memory directory that answers the az calls the tool makes."""

    def __init__(self):
        self.apps, self.principals, self.grants, self.writes = [], [], [], []
        self.tenant, self.next = TENANT, 100

    def new(self):
        self.next += 1
        return guid(self.next)

    def az(self, *args):
        azure_cli.check(args)
        option = dict(zip(args, args[1:]))
        verb = args[:3]
        if args[:2] == ("account", "show"):
            return {"tenantId": self.tenant}
        if verb == ("ad", "app", "list"):
            return [app for app in self.apps if option["--filter"] == f"displayName eq '{app['displayName']}'"]
        if verb == ("ad", "sp", "list"):
            return [item for item in self.principals if option["--filter"] == f"appId eq '{item['appId']}'"]
        if verb == ("ad", "app", "show"):
            return next(app for app in self.apps if app["appId"] == option["--id"])
        if args[0] == "rest" and option["--method"] == "GET":
            return {"value": self.grants}
        self.writes.append(args)
        if verb == ("ad", "app", "create"):
            self.apps.append({"appId": self.new(), "id": self.new(), "displayName": option["--display-name"],
                              "identifierUris": [], "appRoles": []})
            return dict(self.apps[-1])
        if verb == ("ad", "app", "update"):
            app = next(app for app in self.apps if app["appId"] == option["--id"])
            if "--identifier-uris" in option:
                app["identifierUris"] = [option["--identifier-uris"]]
            if "--app-roles" in option:
                app["appRoles"] = json.loads(option["--app-roles"])
            return None
        if verb == ("ad", "sp", "create"):
            self.principals.append({"appId": option["--id"], "id": self.new()})
            return self.principals[-1]
        if args[0] == "rest":
            self.grants.append(json.loads(option["--body"]))
            return self.grants[-1]
        raise AssertionError(args)


class AlertAppTests(unittest.TestCase):
    def setUp(self):
        self.entra = Entra()

    def run_tool(self, *extra, prefix="example", monitor=MONITOR):
        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.object(alert_app, "az", self.entra.az), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = alert_app.main(["--tenant", TENANT, "--prefix", prefix, "--monitor-application-id", monitor, *extra])
        return code, out.getvalue() + err.getvalue()

    def test_dry_run_changes_nothing(self):
        code, text = self.run_tool()
        self.assertEqual((code, self.entra.writes), (0, []))
        self.assertIn("DRY-RUN: create " + NAME, text)

    def test_apply_creates_everything_and_prints_the_setting(self):
        code, text = self.run_tool("--apply")
        self.assertEqual(code, 0, text)
        app = self.entra.apps[0]
        setting = json.loads("{" + text.splitlines()[-1] + "}")["alert_application"]
        self.assertEqual(setting, {"object_id": app["id"], "identifier_uri": "api://" + app["appId"], "monitor_application_id": MONITOR})
        monitor = next(item for item in self.entra.principals if item["appId"] == MONITOR)
        own = next(item for item in self.entra.principals if item["appId"] == app["appId"])
        self.assertEqual(self.entra.grants, [{"principalId": monitor["id"], "resourceId": own["id"], "appRoleId": app["appRoles"][0]["id"]}])
        self.assertFalse([w for w in self.entra.writes if "owner" in w or "credential" in w])

    def test_second_apply_writes_nothing(self):
        self.run_tool("--apply")
        self.entra.writes.clear()
        code, _ = self.run_tool("--apply")
        self.assertEqual((code, self.entra.writes), (0, []))

    def test_an_interrupted_run_is_completed(self):
        self.entra.apps.append({"appId": guid(50), "id": guid(51), "displayName": NAME, "identifierUris": [], "appRoles": []})
        code, _ = self.run_tool("--apply")
        self.assertEqual((code, len(self.entra.apps), len(self.entra.grants)), (0, 1, 1))

    def test_a_dry_run_refuses_an_app_that_apply_would_refuse(self):
        self.entra.apps.append({"appId": guid(50), "id": guid(51), "displayName": NAME, "identifierUris": ["api://other"], "appRoles": []})
        code, text = self.run_tool()
        self.assertEqual((code, self.entra.writes), (1, []))
        self.assertIn("REFUSED: " + NAME + " has other identifier URIs", text)

    def test_refusals_change_nothing(self):
        app = {"appId": guid(50), "id": guid(51), "displayName": NAME, "identifierUris": [], "appRoles": []}
        for label, change in (("another tenant", lambda: setattr(self.entra, "tenant", guid(9))),
                              ("two apps", lambda: self.entra.apps.extend([app, app])),
                              ("a password", lambda: self.entra.apps.append({**app, "passwordCredentials": [{}]})),
                              ("a certificate", lambda: self.entra.apps.append({**app, "keyCredentials": [{}]})),
                              ("another identifier URI", lambda: self.entra.apps.append({**app, "identifierUris": ["api://other"]})),
                              ("a second identifier URI", lambda: self.entra.apps.append({**app, "identifierUris": ["api://" + guid(50), "api://other"]})),
                              ("version 2 tokens", lambda: self.entra.apps.append({**app, "api": {"requestedAccessTokenVersion": 2}}))):
            with self.subTest(label):
                self.entra = Entra()
                change()
                code, text = self.run_tool("--apply")
                self.assertEqual((code, self.entra.writes), (1, []))
                self.assertIn("REFUSED: ", text)
        self.entra = Entra()
        for options in ({"prefix": "x' or '1"}, {"monitor": "not-a-guid"}):
            self.assertEqual(self.run_tool("--apply", **options)[0], 1)


if __name__ == "__main__":
    unittest.main()
