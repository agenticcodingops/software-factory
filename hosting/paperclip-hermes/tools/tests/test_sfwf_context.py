"""Event policy is independent of issue contents and workflow inputs."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_sfwf_stdlib import TOOLS
from test_sfwf_selfref import job_context
from sfwf import claims, context


class ContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.event = Path(temporary.name) / "event"
        self.event.write_text(json.dumps({"repository": {"default_branch": "main"}, "pull_request": {"base": {"ref": "main", "sha": "b" * 40}}}))
        patch = mock.patch.dict(os.environ, GITHUB_EVENT_PATH=str(self.event), GITHUB_SHA="a" * 40,
            GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main", SF_WORKFLOW="ph-plan.yml",
            GITHUB_REPOSITORY="example-org/example-instance", GITHUB_JOB="host", SF_GATE_CLEARANCE="raw data\n")
        patch.start()
        self.addCleanup(patch.stop)
        self.compare = mock.patch.object(context, "github", return_value={"status": "identical", "merge_base_commit": {"sha": "a" * 40}}).start()
        self.addCleanup(mock.patch.stopall)

    def test_login_table(self):
        with mock.patch("sfwf.selfref.verify", side_effect=lambda: {"workflow": os.environ["SF_WORKFLOW"]}), mock.patch("sfwf.gate.verify_self", return_value=None), mock.patch("sfwf.gate.refuses_login", return_value=None):
            for workflow, identity, allowed in [("ph-plan.yml", "plan", True), ("sf-merge-gate.yml", "plan", True), ("ph-tailnet-import.yml", "plan", False)] + [("ph-ops.yml", name, False) for name in ("ops", "deploy", "mint", "restore")]:
                with self.subTest(workflow=workflow, identity=identity), mock.patch.dict(os.environ, SF_WORKFLOW=workflow, GITHUB_EVENT_NAME="pull_request"):
                    if allowed:
                        self.compare.return_value = {"status": "behind", "merge_base_commit": {"sha": "b" * 40}}
                        self.assertEqual(context.trusted(identity, workflow), "b" * 40)
                        self.assertTrue(self.compare.call_args.args[0].endswith("/compare/main..." + "b" * 40))
                    else:
                        with self.assertRaises(context.WorkflowError):
                            context.trusted(identity, workflow)

    def test_default_branch_and_reachability(self):
        for event in ("push", "workflow_dispatch"):
            with self.subTest(event=event), mock.patch.dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF="refs/heads/other"), self.assertRaises(context.WorkflowError):
                context.trusted_config_sha()
        self.compare.return_value = {"status": "diverged", "merge_base_commit": {"sha": "b" * 40}}
        with self.assertRaises(context.WorkflowError):
            context.trusted_config_sha()
        self.event.write_text(json.dumps({"repository": {"default_branch": "main"}, "pull_request": {"base": {"ref": "other"}}}))
        with mock.patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request"), self.assertRaises(context.WorkflowError):
            context.trusted_config_sha()

    def test_pr_config_uses_only_reachable_base_sha(self):
        with mock.patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/1/merge"):
            for status in ("identical", "behind"):
                with self.subTest(status=status):
                    self.compare.return_value = {"status": status, "merge_base_commit": {"sha": "b" * 40}}
                    self.assertEqual(context.trusted_config_sha(), "b" * 40)
                    self.assertTrue(self.compare.call_args.args[0].endswith("/compare/main..." + "b" * 40))
            for comparison in ({"status": "ahead", "merge_base_commit": {"sha": "b" * 40}},
                               {"status": "diverged", "merge_base_commit": {"sha": "b" * 40}},
                               {"status": "behind", "merge_base_commit": {"sha": "a" * 40}}, {}):
                with self.subTest(comparison=comparison), self.assertRaises(context.WorkflowError):
                    self.compare.return_value = comparison
                    context.trusted_config_sha()
            for base in ({"ref": "main"}, {"ref": "main", "sha": "bad"},
                         {"ref": "other", "sha": "b" * 40}, {"ref": "main", "sha": None}):
                with self.subTest(base=base):
                    self.event.write_text(json.dumps({"repository": {"default_branch": "main"}, "pull_request": {"base": base}}))
                    self.compare.reset_mock()
                    with self.assertRaises(context.WorkflowError):
                        context.trusted_config_sha()
                    self.compare.assert_not_called()

    def test_job_and_clearance_unchanged(self):
        value = job_context()
        value["workflow_file_path"] = ".github/workflows/ph-deploy.yml"
        value["workflow_ref"] = value["workflow_repository"] + "/" + value["workflow_file_path"] + "@" + value["workflow_sha"]
        token_claims = {"job_workflow_ref": value["workflow_ref"], "job_workflow_sha": value["workflow_sha"], "environment": "production"}
        with mock.patch.dict(os.environ, SF_WORKFLOW="ph-deploy.yml", SF_JOB_CONTEXT=json.dumps(value)), mock.patch.object(claims, "request_token", return_value="opaque"), mock.patch.object(claims, "decode", return_value=token_claims):
            self.assertEqual(context.job(), ("ph-deploy.yml", "host", "production"))
        self.assertEqual(context.gate_clearance_text(), "raw data\n")
