import contextlib
import io
import itertools
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from ci import kit_e2e_scope as policy
from ci import vulnerability_scope
from ci.kit_e2e_scope import e2e_pass, e2e_required

ROOT = Path(__file__).resolve().parents[2]
PH = "hosting/paperclip-hermes/"


class KitE2eScopeTests(unittest.TestCase):
    def test_event_policy(self):
        for event, ref, expected in (
            ("push", "refs/heads/main", True), ("push", "refs/heads/feature", False),
            ("push", "refs/tags/v1.0.0", False), ("merge_group", "", True),
            ("workflow_dispatch", "", True), ("schedule", "refs/heads/main", False), ("unknown", "", True),
        ):
            with self.subTest(event=event, ref=ref):
                self.assertEqual(e2e_required(event, ref, ["README.md"]), expected)

    def test_only_listed_prose_is_exempt(self):
        def required(*paths):
            return e2e_required("pull_request", "refs/pull/1/merge", list(paths))

        for path in (PH + "kit/compose.yaml", PH + "kit/README.md", PH + "tools/sfwf/deploy.py",
                     PH + "terraform/stacks/host/main.tf", PH + "bootstrap/sf-bootstrap.sh",
                     "ci/kit-e2e.sh", "ci/requirements.txt", "ci/requirements-audit.txt",
                     ".github/workflows/ci.yml", "ci/kit_e2e_scope.py", "ci/tests/test_kit_e2e_scope.py",
                     "ci/check.sh", ".terraform-version", "version.txt", "templates/instance/README.md",
                     "a/path/nobody/listed", "docs", "README.md.sh", "docs/../ci/check.sh"):
            with self.subTest(path=path):
                self.assertTrue(required(path))
                self.assertTrue(required("docs/ci.md", path, "README.md"))
        self.assertFalse(required("docs/ci.md"))
        self.assertFalse(required("docs/adr/0001-azure-deployment.md", "README.md", "CHANGELOG.md", ""))
        # No path at all means the diff told us nothing.
        self.assertTrue(required())
        self.assertTrue(required(""))

    def test_judge_fails_closed_for_every_result(self):
        for scope, result, required in itertools.product(
            ("success", "failure", "cancelled", "skipped", ""),
            ("success", "failure", "cancelled", "skipped", ""),
            ("true", "false", ""),
        ):
            with self.subTest(scope=scope, result=result, required=required):
                expected = scope == "success" and (result == "success" or required == "false")
                self.assertEqual(e2e_pass(scope, result, required), expected)
        self.assertFalse(e2e_pass("success", "skipped", "true"))
        self.assertFalse(e2e_pass("success", "skipped", ""))
        self.assertTrue(e2e_pass("success", "skipped", "false"))

    def test_main_writes_the_decision_and_judges_results(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            for event, diff, expected in (
                ("pull_request", b"docs/ci.md\0", "required=false\nrun=false\n"),
                ("pull_request", b"docs/ci.md\0ci/check.sh\0", "required=true\nrun=true\n"),
                ("schedule", AssertionError("No git"), "required=false\nrun=true\n"),
            ):
                output.unlink(missing_ok=True)
                environment = {"GITHUB_EVENT_NAME": event, "GITHUB_SHA": "b" * 40,
                               "GITHUB_REF": "refs/pull/1/merge", "GITHUB_OUTPUT": str(output)}
                with (self.subTest(event=event, diff=diff),
                      patch.dict(policy.os.environ, environment, clear=True),
                      patch.object(vulnerability_scope.subprocess, "check_output", side_effect=[diff]),
                      contextlib.redirect_stdout(io.StringIO())):
                    self.assertEqual(policy.main(), 0)
                    self.assertEqual(output.read_text(), expected)
        for result, code in (("success", 0), ("skipped", 1)):
            environment = {"KIT_E2E_CHECK_RESULTS": "1", "KIT_E2E_SCOPE_RESULT": "success",
                           "KIT_E2E_RESULT": result, "KIT_E2E_REQUIRED": "true"}
            with patch.dict(policy.os.environ, environment, clear=True), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(policy.main(), code)

    def test_ci_requires_the_suite_through_checks(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        jobs = workflow["jobs"]
        self.assertLessEqual({"kit-e2e-scope", "kit-e2e", "kit-bootstrap"}, set(jobs["checks"]["needs"]))
        self.assertEqual(jobs["checks"]["if"], "${{ always() }}")
        judge = [step for step in jobs["checks"]["steps"] if "--kit-e2e-scope" in step.get("run", "")]
        # Each of the two jobs has its own step that judges its result.
        self.assertEqual(len(judge), 2)
        for name, step in zip(("kit-e2e", "kit-bootstrap"), judge):
            with self.subTest(job=name):
                self.assertEqual(jobs[name]["needs"], ["kit-e2e-scope"])
                self.assertEqual(jobs[name]["if"], "${{ needs.kit-e2e-scope.outputs.run == 'true' }}")
                self.assertNotIn("continue-on-error", jobs[name])
                self.assertNotIn("if", step)
                self.assertNotIn("continue-on-error", step)
                self.assertEqual(step["env"], {
                    "KIT_E2E_CHECK_RESULTS": "1",
                    "KIT_E2E_SCOPE_RESULT": "${{ needs.kit-e2e-scope.result }}",
                    "KIT_E2E_RESULT": "${{ needs." + name + ".result }}",
                    "KIT_E2E_REQUIRED": "${{ needs.kit-e2e-scope.outputs.required }}",
                })
        # A later push must not cancel a run on main or a manual run: only that run has the commit's suite result.
        self.assertEqual(workflow["concurrency"]["group"],
                         "ci-${{ (github.ref == 'refs/heads/main' || github.event_name == 'workflow_dispatch')"
                         " && github.run_id || github.ref }}")
        # YAML 1.1 reads the key "on" as true.
        # A branch push run would report a green `checks` on a pull request's head without running the suite.
        self.assertEqual(workflow[True]["push"], {"branches": ["main"]})
        for trigger in workflow[True].values():
            if isinstance(trigger, dict):
                self.assertFalse({"paths", "paths-ignore"} & set(trigger))
        self.assertNotIn("kit-e2e", {path.stem for path in (ROOT / ".github/workflows").iterdir()})


if __name__ == "__main__":
    unittest.main()
