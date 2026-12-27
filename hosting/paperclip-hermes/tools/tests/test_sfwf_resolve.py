"""Target resolution never accepts a path or inactive configuration."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_sfwf_stdlib import TOOLS
from sfwf import config, context, resolve


class ResolveTests(unittest.TestCase):
    def test_active_target_output_and_refusals(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, GITHUB_OUTPUT=directory + "/output"), mock.patch.object(config, "target", return_value={"status": "active"}) as read:
            self.assertEqual(resolve.resolve("demo"), "demo")
            self.assertEqual(Path(directory + "/output").read_text(), "target=demo\n")
            for name in ("../demo", "Demo", "a" * 32, "demo\n", ""):
                with self.subTest(name=name), self.assertRaises(config.ConfigError):
                    resolve.resolve(name)
            read.return_value = {"status": "removed"}
            with self.assertRaisesRegex(context.WorkflowError, "^refused: target-not-active: .*config/targets/demo.json at the commit of this run is removed.*dispatch a new run"):
                resolve.resolve("demo")
            read.return_value = {"status": "fenced"}
            with self.assertRaisesRegex(context.WorkflowError, "^refused: target-fenced: .*at the commit of this run says fenced.*must stay off.*ph-power action=stop.*dispatch a new run"):
                resolve.resolve("demo")
            self.assertEqual(Path(directory + "/output").read_text(), "target=demo\n")
            # ph-ops and ph-cost-guard look at a fenced target, and ph-power may only stop it.
            for workflow, action, allowed in (("ph-ops.yml", None, True), ("ph-cost-guard.yml", None, True), ("ph-power.yml", "stop", True),
                                              ("ph-power.yml", "start", False), ("ph-power.yml", None, False), ("ph-deploy.yml", "stop", False)):
                event = Path(directory + "/event")
                event.write_text(json.dumps({"inputs": {"action": action}}))
                with self.subTest(workflow=workflow, action=action), mock.patch.dict(os.environ, SF_WORKFLOW=workflow,
                        GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_EVENT_PATH=str(event)):
                    if allowed:
                        self.assertEqual(resolve.resolve("demo"), "demo")
                    else:
                        with self.assertRaisesRegex(context.WorkflowError, "target-fenced"):
                            resolve.resolve("demo")
        resolve.register_push_resolver(lambda: "push-result")
        self.assertEqual(resolve.push(), "push-result")
        resolve.register_push_resolver(None)
