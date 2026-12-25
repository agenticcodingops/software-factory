"""ph-rotate-age: per-target age recipient rotation (brief 7.D).

deploy.rotate_age runs against the offline world (fixtures/deploy/world.py) with
the ph-rotate-age.yml host job's context.
"""

from datetime import timedelta
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / "tests" / "fixtures" / "deploy"))

from sfwf import config, context, envelope, resolve  # noqa: E402
import workflow_policy as policy  # noqa: E402

# The base has no deploy module. Guarded so each named test reports its own failure there;
# after this PR the imports always succeed.
try:
    from sfwf import deploy  # noqa: E402
    import world as w  # noqa: E402
    World, FINGERPRINT = w.DeployWorld, envelope.fingerprint(w.RECIPIENT)
except ImportError:
    deploy = w = FINGERPRINT = None

    class World:
        def setup_world(self):
            raise ImportError("sfwf.deploy is not on this tree")

WORKFLOW = ROOT / ".github" / "workflows" / "ph-rotate-age.yml"


class RotateAgeTestCase(World, unittest.TestCase):
    workflow = "ph-rotate-age.yml"
    job_id = "host"

    def setUp(self):
        self.setup_world()
        self.inputs["fingerprint"] = FINGERPRINT

    def rotate(self):
        return self.run_deploy(deploy.rotate_age)

    def refused(self, error, reason):
        self.assertIsInstance(error, context.WorkflowError, self.log)
        self.assertEqual(deploy.reason_of(error), reason, (str(error), self.log))

    def receipts(self):
        return [name for name in self.writes() if name.startswith("age-rotation-")]

    def assert_nothing_delivered(self):
        self.assertNotIn(("sfctl", "set-backup-credential"), self.commands())
        self.assertEqual(self.receipts(), [])
        self.assertNotIn("encrypt", self.names())

    def test_target_input_required(self):
        data = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(data["on"]["workflow_call"]["inputs"]["target"], {"type": "string", "required": "true"})
        self.assertEqual(data["jobs"]["resolve"]["steps"][-1]["run"], policy.CLI + 'resolve --target "$SF_TARGET"')
        with self.assertRaises(config.ConfigError):
            resolve.resolve("")
        self.assertNotIn("target=", Path(self.directory / "output").read_text() if (self.directory / "output").exists() else "")
        with mock.patch.dict(os.environ, SF_TARGET=""):
            error = self.rotate()
        self.assertIsInstance(error, context.WorkflowError)
        self.assertEqual(error.outcome, "invalid-request")
        self.assert_untouched()

    def test_rotation_sequence(self):
        self.power, self.services_stopped = "deallocated", True  # the daily state
        self.assertIsNone(self.rotate(), self.log)
        first = "age-rotation-" + FINGERPRINT + "-200-1.json"

        def at(kind, *prefix, start=0):
            position = self.index(lambda e: e[0] == kind and (e[1][:len(prefix)] == prefix if kind == "command"
                                                               else tuple(e[1:1 + len(prefix)]) == prefix), start)
            self.assertNotEqual(position, -1, (kind, prefix, self.log))
            return position
        maintenance = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1])
        order = [maintenance, at("start"), at("command", "sfctl", "status"), at("command", "sfctl", "health"),
                 at("sas", "cw", "mint"), at("command", "sf-host-agent", "recipient"), at("check_recipient"),
                 at("encrypt", "sas"), at("command", "sfctl", "set-backup-credential"), at("write", first, "mint")]
        lapse = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1], order[-1])
        order += [lapse, at("command", "sfctl", "start-services"), at("command", "backup.sh", "--reason", "pre-stop", start=lapse), at("deallocate")]
        self.assertEqual(order, sorted(order), self.log)
        self.assertNotIn(-1, order)
        self.assertIn("power restored: deallocated after a correlated pre-stop backup", self.stdout)
        delivery = self.log[at("command", "sfctl", "set-backup-credential")]
        self.assertEqual(delivery[2], {"protected": True, "canary": True, "name": "sf-set-backup-credential"})
        receipt = self.records[first]
        self.assertEqual((receipt["fingerprint"], receipt["vm_guid"], receipt["recipient_fp"], receipt["run"], receipt["attempt"]),
                         (FINGERPRINT, w.GUID, FINGERPRINT, "200", "1"))
        self.assertEqual(self.protocol_writes(), [])
        self.assertEqual(self.expiry_writes(), [])  # it deploys nothing, and a rotation must not extend a forgotten host
        self.assertEqual(self.power, "deallocated")
        self.assertIn("maintenance cleared (60-second lapse)", self.stdout)
        self.assert_lapse()
        with mock.patch.dict(os.environ, GITHUB_RUN_ID="201"):
            self.now += timedelta(minutes=5)
            self.assertIsNone(self.rotate(), self.log)
        self.assertEqual(self.receipts(), [first, "age-rotation-" + FINGERPRINT + "-201-1.json"])

    def test_uninitialized_host_refused(self):
        self.kit = {"last-op": None, "last-backup": None, "service-op": None}
        self.refused(self.rotate(), "host-uninitialized")
        self.assert_nothing_delivered()
        self.assertNotIn("sas", self.names())
        self.assertIn("host-uninitialized", self.alert_kinds())

    def test_restore_proof_refused(self):
        self.kit = {"last-op": {"operation": "restore", "phase": "complete", "completed_at": (self.now - timedelta(hours=1)).isoformat()},
                    "last-backup": None, "service-op": None}
        self.refused(self.rotate(), "host-uninitialized")
        self.assert_nothing_delivered()
        self.assertNotIn("sas", self.names())

    def test_recipient_mismatch_delivers_nothing(self):
        self.agent_recipient = w.OTHER_RECIPIENT
        self.refused(self.rotate(), "recipient-mismatch")
        self.assert_nothing_delivered()
        self.assertIn("recipient-mismatch", self.alert_kinds())

    def test_fingerprint_mismatch_refused(self):
        old = w.OTHER_RECIPIENT
        cases = {
            "age_fingerprint missing": (lambda: self.values.pop("age_fingerprint"), "fingerprint-missing"),
            "main still holds the old recipient": (
                lambda: self.values.update(age_recipient=old, age_fingerprint=envelope.fingerprint(old)), "rotation-config-not-merged"),
            "recipient and fingerprint disagree on main": (
                lambda: self.values.update(age_recipient=old), "rotation-config-not-merged"),
            "malformed input fingerprint": (lambda: self.inputs.update(fingerprint="A" * 64), "invalid-input"),
            "absent input fingerprint": (lambda: self.inputs.pop("fingerprint"), "invalid-input"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.inputs["fingerprint"] = FINGERPRINT
                change()
                self.refused(self.rotate(), reason)
                self.assert_untouched()

    def test_workflow_shape(self):
        data = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(policy.check(WORKFLOW), [])
        text = WORKFLOW.read_text()
        self.assertNotIn("tailscale", text.lower())
        self.assertNotIn("tailnet", text.lower())
        inputs = data["on"]["workflow_call"]["inputs"]
        for name in ("target", "fingerprint"):
            self.assertEqual(inputs[name], {"type": "string", "required": "true"})
        host = data["jobs"]["host"]
        self.assertEqual(host["env"]["SF_IDENTITIES"], "deploy mint")
        self.assertEqual(host["env"]["SF_RECEIPT_ACCOUNT"], "${{ vars.SF_RECEIPT_ACCOUNT }}")
        self.assertEqual(data["jobs"]["probe"]["env"]["SF_IDENTITIES"], "deploy mint")
        self.assertEqual(host["concurrency"], policy.HOST_GROUP)
        self.assertEqual(host["environment"], "production")
        commands = [step["run"].split("sf-workflow.py ")[-1] for step in host["steps"][2:]]
        self.assertEqual(commands, ["self-verify", "login deploy --side target", "login mint --side vault", "install age", "rotate-age"])


if __name__ == "__main__":
    unittest.main()
