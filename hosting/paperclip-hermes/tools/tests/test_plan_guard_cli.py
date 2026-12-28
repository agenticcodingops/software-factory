"""Exercise the plan guard CLI in-process so mutation testing can observe it."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_terraform_guards import FIXTURES, fixture, plan


class PlanGuardCliTests(unittest.TestCase):
    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["plan-guard.py", *map(str, args)]), redirect_stdout(stdout), redirect_stderr(stderr):
            status = plan.main()
        return status, stdout.getvalue(), stderr.getvalue()

    def test_help_describes_the_plan_check_and_override(self):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["plan-guard.py", "--help"]), redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as exit_info:
                plan.main()

        self.assertEqual(exit_info.exception.code, 0)
        self.assertIn("Reject destructive Terraform plans and immutable host/protocol changes.", stdout.getvalue())
        self.assertIn("--override-replace", stdout.getvalue())

    def test_accepted_plan_reports_zero_findings(self):
        self.assertEqual(self.run_cli(FIXTURES / "plan-safe.json"), (0, "plan-guard: 0 finding(s)\n", ""))

    def test_rejected_plan_reports_each_finding_and_the_total(self):
        document = fixture("plan-vm-replace.json")
        document["resource_changes"].extend(fixture("plan-lifecycle-change.json")["resource_changes"])
        expected = (
            "azurerm_linux_virtual_machine.fixture: protected resource delete/replace\n"
            "azurerm_storage_management_policy.fixture: immutability/lifecycle changed\n"
            "plan-guard: 2 finding(s)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "blocked.json"
            path.write_text(json.dumps(document))
            self.assertEqual(self.run_cli(path), (1, expected, ""))

    def test_override_accepts_an_authorized_vm_delete(self):
        document = fixture("plan-safe.json")
        document["resource_changes"][0]["change"].update(actions=["delete"], after=None)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "delete.json"
            path.write_text(json.dumps(document))
            status, stdout, stderr = self.run_cli(path)
            self.assertEqual((status, stderr), (1, ""))
            self.assertIn("protected resource delete/replace", stdout)
            self.assertEqual(self.run_cli(path, "--override-replace"), (0, "plan-guard: 0 finding(s)\n", ""))

    def test_invalid_plans_report_errors_on_stderr(self):
        invalid_plans = (
            ("missing.json", None, "missing.json"),
            ("bad-json.json", "{", "Expecting property name"),
            ("bad-shape.json", '{"resource_changes":[{"change":{"actions":null}}]}', "NoneType"),
            ("bad-body.json", '{"resource_changes":[{"type":"azurerm_linux_virtual_machine","change":{"actions":["update"],"after":{"body":"text"}}}]}', "no attribute 'get'"),
            ("bad-later-shape.json", '{"resource_changes":[{"type":"azapi_update_resource","change":{"actions":["create"],"after":{"type":"Microsoft.Storage/storageAccounts/blobServices@2025-06-01"}}},{}]}', "'change'"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for filename, content, diagnostic in invalid_plans:
                with self.subTest(filename=filename):
                    path = Path(tmp) / filename
                    if content is not None:
                        path.write_text(content)
                    status, stdout, stderr = self.run_cli(path)
                    self.assertEqual((status, stdout), (2, ""))
                    self.assertTrue(stderr.startswith("plan-guard: "), stderr)
                    self.assertIn(diagnostic, stderr)
