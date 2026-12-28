"""ph-restore: the rebuild phase and the restore phase (brief 7.A).

The world (fixtures/restore/restore_world.py, a subclass of fixtures/deploy/world.py)
fakes Azure, GitHub, the Terraform CLI, run command and the clock; the real sfwf
code runs above it, including the merged plan-guard.py on every saved plan and the
real azure.pin_recipient over a stubbed Activity Log. Nothing leaves the process.
"""

import ast
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
FIXTURES = TOOLS / "tests" / "fixtures"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(FIXTURES / "deploy"))
sys.path.insert(0, str(FIXTURES / "restore"))

from sfwf import azure, context, envelope, runcmd, terraform  # noqa: E402
import child  # noqa: E402
import workflow_policy as policy  # noqa: E402
import world as w  # noqa: E402
from test_workflow_policy import FRAGMENT, model, render  # noqa: E402

# The base has no restore module. Guarded so each named test reports its own failure there and the
# contract guards (A.12, A.13, the synthetic half of A.23) still run; after this PR the imports succeed.
try:
    from sfwf import deploy, restore  # noqa: E402
    import restore_world as rw  # noqa: E402
    World = rw.RestoreWorld
except ImportError:
    deploy = restore = rw = None

    class World:
        def setup_world(self):
            raise ImportError("sfwf.restore is not on this tree")

WORKFLOW = ROOT / ".github" / "workflows" / "ph-restore.yml"
MAINTENANCE = "sf-maintenance-until"


class RestoreTestCase(World, unittest.TestCase):
    def setUp(self):
        self.setup_world()
        self.addCleanup(self.check_notifications)

    def check_notifications(self):
        self.assertNotIn("alert-invalid", self.names())

    def fresh(self):
        self.setup_world()

    def reason(self, error):
        self.assertIsNotNone(error, self.stdout)
        return deploy.reason_of(error)

    def command_index(self, *prefix, start=0):
        return self.index(lambda e: e[0] == "command" and tuple(e[1][:len(prefix)]) == prefix, start)

    def has_command(self, *prefix):
        return self.command_index(*prefix) >= 0

    def maintenance_index(self, start=0):
        return self.index(lambda e: e[0] == "tags" and MAINTENANCE in e[1], start)

    def assert_order(self, *positions):
        self.assertTrue(all(p >= 0 for p in positions), (positions, self.log))
        self.assertEqual(list(positions), sorted(positions), self.log)

    def rebuild_ready(self):
        self.absent()
        self.join_path = rw.JOIN_RECEIPT

    def restore_ready(self):
        self.use_phase("restore")
        self.rebuilt()
        self.use_delivery()
        self.stage_after = 1

    def summary(self):
        path = Path(os.environ["GITHUB_STEP_SUMMARY"])
        return path.read_text() if path.exists() else ""


class RebuildTests(RestoreTestCase):
    def test_rebuild_then_delivery_succeeds(self):
        self.rebuild_ready()
        self.inputs["blob"] = rw.BLOB
        error = self.run_deploy(restore.rebuild)
        self.assertIsNone(error, self.stdout)
        lint = self.index(lambda e: e == ("policy-lint", "enforcing"))
        tailnet = self.index(lambda e: e[0] == "apply" and e[1] == "tailnet")
        host_plan = self.index(lambda e: e[0] == "plan" and e[1] == "host" and e[2] is None and e[3] is True)
        guard = self.index(lambda e: e == ("plan-guard", False, "passed"), host_plan)
        host_apply = self.index(lambda e: e[0] == "apply" and e[1] == "host")
        maintenance = self.maintenance_index()
        pinned = self.index(lambda e: e == ("pin-outcome", "pinned-new"))
        fetch = self.command_index("sf-host-agent", "fetch", w.NEW, "--prepare-only")
        recheck = self.index(lambda e: e[0] == "check_recipient", fetch)
        key = self.index(lambda e: e[0] == "join-key-output")
        join = self.command_index("sfctl", "join-tailnet", "--policy-receipt", rw.JOIN_RECEIPT)
        self.assert_order(lint, tailnet, host_plan, guard, host_apply, maintenance, pinned, fetch, recheck, key, join)
        self.assertTrue(self.log[join][2]["protected"])
        first = self.tag_writes()[0][MAINTENANCE]
        self.assertLessEqual(datetime.fromisoformat(first), w.NOW + timedelta(hours=2))
        self.assertIn("host applied (restore mode, fresh-render)", self.stdout)
        self.assertIn("next: dispatch ph-restore phase=restore target=demo blob=" + rw.BLOB, self.stdout)
        self.assert_lapse()

    def test_stale_recipient_without_pin_refused(self):
        self.rebuild_ready()
        self.hooks["agent-fetch"] = lambda: self.tags.update({"sf-delivery-recipient": w.OTHER_RECIPIENT + ";vm=" + w.GUID})
        error = self.run_deploy(restore.rebuild)
        self.assertEqual(self.reason(error), "recipient-mismatch")
        self.assertNotIn("join-key-output", self.names())
        self.assertFalse(self.has_command("sfctl", "join-tailnet"))
        self.assertNotIn("encrypt", self.names())
        self.assertIn("recipient-mismatch", self.alert_kinds())

    def test_a_rebuilt_vm_keeps_the_daily_stop_of_azure(self):
        # The operator pauses ph-ops during a restore, so an always_on host has no other stop then (issue 211).
        for value in (True, False):
            with self.subTest(always_on=value):
                self.fresh()
                self.rebuild_ready()
                self.host_values["always_on"] = value
                with mock.patch.object(self, "plan_for", wraps=self.plan_for) as plans:
                    self.assertIsNone(self.run_deploy(restore.rebuild), self.stdout)
                given = [call.args[1]["always_on"] for call in plans.call_args_list if call.args[0] == "host"]
                self.assertEqual(set(given), {False})
                self.assertEqual("always_on: not for this VM yet" in self.stdout, value)

    def test_rebuild_runs_on_vm_without_kit(self):
        self.rebuild_ready()
        self.assertIsNone(self.run_deploy(restore.rebuild), self.stdout)
        fetch = self.command_index("sf-host-agent", "fetch")
        self.assertGreaterEqual(fetch, 0)
        self.assertFalse([e for e in self.log[:fetch] if e[0] == "command" and e[1][0] == "sfctl"])
        commands = self.commands()
        for forbidden in (("backup.sh",), ("sfctl", "set-backup-credential"), ("bash", runcmd.KIT + "/bootstrap.sh"),
                          ("sfctl", "upgrade"), ("sfctl", "messaging")):
            self.assertFalse([c for c in commands if tuple(c[:len(forbidden)]) == forbidden], forbidden)
        self.assertFalse([e for e in self.log if e[0] == "command" and e[2]["canary"]])
        self.assertFalse([e for e in self.log if e[0] in ("write", "read", "list")])
        self.assertEqual(os.environ["SF_IDENTITIES"], "deploy")
        steps = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["rebuild"]["steps"]
        logins = [s["run"] for s in steps if " login " in s.get("run", "")]
        self.assertEqual(logins, [policy.CLI + "login deploy --side target", policy.CLI + "login deploy --side vault"])

    def test_rebuild_without_agent_refuses(self):
        self.rebuild_ready()
        self.agent_present = False
        error = self.run_deploy(restore.rebuild)
        self.assertEqual(self.reason(error), "agent-unavailable")
        self.assertFalse(self.has_command("sf-host-agent", "fetch"))
        self.assertNotIn("join-key-output", self.names())
        self.assertIn("agent-unavailable", self.alert_kinds())

    def test_rebuild_creates_no_vm_that_main_calls_fenced_now(self):
        self.rebuild_ready()
        for status, text in (("fenced", "target-fenced (config/targets/demo.json on main says fenced"), (None, "main-unreadable (")):
            with self.subTest(status=status):
                self.main_status = status
                error = self.run_deploy(restore.rebuild)
                self.assertEqual(self.reason(error), "deploy-failed")
                self.assertIn("host apply: " + text, str(error))
                self.assertFalse(self.vm_present)

    def test_rebuild_stops_without_join_receipt(self):
        # Issue 83 P-F: the real writer fails on the host; same reason, no key, restore-failed alert.
        for mode in ("exit", "wrong-hash"):
            with self.subTest(mode=mode):
                self.fresh()
                self.absent()
                self.real_join, self.receipt_mode = True, mode
                error = self.run_deploy(restore.rebuild)
                self.assertEqual(self.reason(error), "tailnet-join-receipt-unavailable")
                self.assertEqual(error.guidance, "the host receipt writer failed; the rebuild is resumable")
                self.assertEqual(len([e for e in self.log if e[0] == "apply" and e[1] == "tailnet"]), 1)
                self.assertGreaterEqual(self.command_index("sfctl", "join-receipt"), 0)
                self.assertNotIn("join-key-output", self.names())
                self.assertLess(self.command_index("sfctl", "join-tailnet"), 0)
                self.assertIn("restore-failed", self.alert_kinds())
                self.assert_lapse()

    def test_rebuild_does_not_record_the_tailnet_node(self):
        # Issue 83 P-U (brief 6.8 item 2): the rebuild job has no mint identity, so it records no node.
        self.rebuild_ready()
        self.join_stdout = json.dumps({"tailnet_node_id": "nExample1CNTRL", "dns_name": "example.example.ts.net"}) + "\n"
        error = self.run_deploy(restore.rebuild)
        self.assertIsNone(error, self.stdout)
        self.assertIn("tailnet node: not recorded yet (ph-deploy records it", self.stdout)
        self.assertFalse([name for name in self.records if name.startswith("tailnet-node-")])

    def test_rebuild_writes_receipt_before_key(self):
        # Issue 83 P-F: readback < join-receipt < join-key < join-tailnet, all under the verified rebuild job.
        self.absent()
        self.real_join = True
        error = self.run_deploy(restore.rebuild)
        self.assertIsNone(error, self.stdout)
        digest = deploy._sha256(self.policy_text)
        plans = [i for i, e in enumerate(self.log) if e[:2] == ("plan", "tailnet")]
        apply = self.index(lambda e: e[0] == "apply" and e[1] == "tailnet")
        receipt = self.command_index("sfctl", "join-receipt", "--policy-sha256", digest, "--applied-policy-sha256", digest,
                                     "--run-id", w.RUN + "-" + w.ATTEMPT)
        key = self.index(lambda e: e[0] == "join-key-output")
        join = self.command_index("sfctl", "join-tailnet", "--policy-receipt", deploy.JOIN_RECEIPT_PATH)
        self.assert_order(plans[0], apply, plans[1], plans[2], receipt, plans[3], key, join)
        self.assertEqual(len(plans), 4)
        self.assertFalse(self.log[receipt][2]["protected"])
        self.assertEqual(self.stdout.count("tailnet policy verified (bytes)"), 2)
        with self.subTest("a readback diff refuses before any receipt or key"):
            self.fresh()
            self.absent()
            self.real_join, self.acl_live = True, "{ }\n"
            error = self.run_deploy(restore.rebuild)
            self.assertEqual(self.reason(error), "tailnet-policy-unverified")
            self.assertLess(self.command_index("sfctl", "join-receipt"), 0)
            self.assertNotIn("join-key-output", self.names())
            self.assertIn("restore-failed", self.alert_kinds())

    def test_rebuild_interrupted_after_replace_resumes(self):
        for tag in ("ABSENT", "STALE"):
            with self.subTest(tag=tag):
                self.fresh()
                self.interrupted(tag)
                self.join_path = rw.JOIN_RECEIPT
                self.assertIsNone(self.run_deploy(restore.rebuild), self.stdout)
                self.assertIn("host applied (restore mode, resume-render)", self.stdout)
                self.assertIn(("pin-outcome", "pinned-resume"), self.log)
                self.assertIn(("activity",), self.log)
                fetch = self.command_index("sf-host-agent", "fetch", w.NEW, "--prepare-only")
                self.assert_order(self.index(lambda e: e[0] == "pin-outcome"), fetch, self.index(lambda e: e[0] == "join-key-output"),
                                  self.command_index("sfctl", "join-tailnet"))
                self.assertFalse([e for e in self.log[:fetch] if e[0] == "command" and e[1][0] == "sfctl"])
                self.assertEqual(self.tags["sf-delivery-recipient"], w.RECIPIENT + ";vm=" + w.NEW_GUID)

    def test_rebuild_interrupted_after_pin_keeps(self):
        self.interrupted("CURRENT")
        self.join_path = rw.JOIN_RECEIPT
        self.assertIsNone(self.run_deploy(restore.rebuild), self.stdout)
        self.assertIn(("pin-outcome", "kept"), self.log)
        self.assertTrue(self.has_command("sf-host-agent", "fetch", w.NEW, "--prepare-only"))

    def test_a_resumed_rebuild_keeps_the_live_size(self):
        self.interrupted("CURRENT")
        self.join_path = rw.JOIN_RECEIPT
        self.host_values["allowed_vm_sizes"] = ["Standard_B2as_v2", "Standard_B4as_v2"]
        self.vm["vm_size"] = "Standard_B4as_v2"
        self.assertIsNone(self.run_deploy(restore.rebuild), self.stdout)
        self.assertEqual(set(self.planned_sizes), {"Standard_B4as_v2"})

    def test_rebuild_interrupted_after_fetch_keeps(self):
        self.interrupted("CURRENT")
        self.agent_current = self.sha
        self.join_path = rw.JOIN_RECEIPT
        self.assertIsNone(self.run_deploy(restore.rebuild), self.stdout)
        self.assertIn(("pin-outcome", "kept"), self.log)
        self.assertFalse(self.has_command("sf-host-agent", "fetch"))
        self.assertIn("kit already prepared at this SHA", self.stdout)

    def test_rebuild_on_initialized_host_refuses_with_guidance(self):
        error = self.run_deploy(restore.rebuild)
        self.assertEqual(self.reason(error), "phase-finished")
        self.assertIn("no rebuild needed", error.guidance)
        self.assertIn("run ph-teardown target=demo mode=park confirm=rg-example, then ph-restore phase=rebuild target=demo", error.guidance)
        self.assertEqual(self.maintenance_writes(), [])
        self.assertNotIn("apply", self.names())
        self.assertFalse(self.has_command("sf-host-agent", "fetch"))
        self.assertNotIn("join-key-output", self.names())

    def test_rebuild_on_established_host_other_kit_refuses(self):
        self.interrupted("CURRENT")
        self.agent_current = w.OTHER
        error = self.run_deploy(restore.rebuild)
        self.assertEqual(self.reason(error), "phase-finished")
        self.assertFalse(self.has_command("sf-host-agent", "fetch"))
        self.assertNotIn("apply", self.names())

    def test_rebuild_prestep_agrees_with_unfinished(self):
        vm = {"id": w.vm_id(), "vmId": w.NEW_GUID, "timeCreated": (w.NOW - timedelta(hours=1)).isoformat(), "tags": {}}
        backup = {"success": True, "data_backup": True, "vm_id": vm["id"], "completed_at": w.NOW.isoformat()}
        cases = {"current null": (None, None), "current is the job SHA, uninitialized": (w.NEW, None),
                 "current is the job SHA, initialized": (w.NEW, {"last-backup": backup}),
                 "current is another SHA": (w.OTHER, None)}
        for name, (current, kit) in cases.items():
            with self.subTest(case=name), mock.patch.object(runcmd, "kit_status", return_value=kit):
                status = {"current": current}
                result = terraform.HostApplyResult(vm["vmId"], False, True, vm["vmId"], None, "resume-render", "x", context.stamp(), kit_commit=w.NEW)
                try:
                    azure._unfinished("rebuild", vm, result, status, target=w.TARGET)
                    unfinished_says_finished = False
                except context.WorkflowError as exc:
                    self.assertEqual(exc.reason, "phase-finished")
                    unfinished_says_finished = True
                self.assertEqual(restore.rebuild_finished(vm, status, w.NEW, w.TARGET), unfinished_says_finished)

    def test_rebuild_replace_plan_refused_through_rebuild(self):
        """P-B through the rebuild itself: a VM replacement never reaches apply (A.13 has the guard)."""
        self.interrupted("ABSENT")
        self.join_path = rw.JOIN_RECEIPT
        speculative = {"format_version": "1.2", "complete": True, "resource_changes": [
            {"address": "module.host.terraform_data.invariants", "type": "terraform_data",
             "change": {"actions": ["update"], "before": {"input": self.vm_custom_data}, "after": {"input": self.resume_render}, "after_unknown": {}}}]}
        replace = dict(json.loads((FIXTURES / "plan-vm-replace.json").read_text()), complete=True, format_version="1.2")
        self.plan_override = [speculative, replace]
        error = self.run_deploy(restore.rebuild)
        self.assertEqual(self.reason(error), "no accepted custom_data candidate")
        self.assertFalse([e for e in self.log if e[0] == "apply" and e[1] == "host"])

    def test_rebuild_resume_without_candidate_refuses_with_guidance(self):
        for tag in ("ABSENT", "STALE"):
            with self.subTest(tag=tag):
                self.fresh()
                self.interrupted(tag)
                self.resume_render = w.CUSTOM_RESUME
                self.join_path = rw.JOIN_RECEIPT
                error = self.run_deploy(restore.rebuild)
                self.assertEqual(self.reason(error), "no accepted custom_data candidate")
                self.assertEqual(error.guidance, "Re-run failed jobs of the interrupted rebuild run at its original SHA, or run "
                                 "ph-teardown target=demo mode=park confirm=rg-example and then a new ph-restore phase=rebuild target=demo")
                self.assertIn("restore-failed", self.alert_kinds())
                self.assertNotIn("pin", self.names())
                self.assertFalse(self.has_command("sf-host-agent", "fetch"))
                self.assertNotIn("join-key-output", self.names())

    def test_rebuild_rechecks(self):
        """6.3 steps 5, 6 and 11 (rule 18): parked tfvars, the post-apply vmId, and the pin right before the delivery."""
        with self.subTest("tag made STALE during the join-key mint"):
            self.fresh()
            self.rebuild_ready()
            self.hooks["encrypt"] = lambda: self.tags.update({"sf-delivery-recipient": w.OTHER_RECIPIENT + ";vm=" + w.GUID})
            error = self.run_deploy(restore.rebuild)
            self.assertEqual(self.reason(error), "recipient-mismatch")
            self.assertIn("join-key-output", self.names())
            self.assertFalse(self.has_command("sfctl", "join-tailnet"))
        with self.subTest("post-apply vmId differs from the apply's"):
            self.fresh()
            self.rebuild_ready()
            real, after = azure.vm_show, []

            def show(target):
                value = real(target)
                if value is not None and [e for e in self.log if e[0] == "apply" and e[1] == "host"]:
                    after.append(value)
                    if len(after) == 2:
                        value = dict(value, vmId=rw.guid(99))
                return value
            self.patch(mock.patch.object(azure, "vm_show", show))
            error = self.run_deploy(restore.rebuild)
            self.assertEqual(self.reason(error), "post-apply VM identity mismatch")
            self.assertEqual(len(after), 2)
            self.assertNotIn("pin", self.names())
            self.assertFalse(self.has_command("sf-host-agent", "fetch"))
            self.assertNotIn("join-key-output", self.names())
        with self.subTest("parked configuration"):
            self.fresh()
            self.rebuild_ready()
            load = restore.config.load
            self.patch(mock.patch.object(restore.config, "load", lambda path: dict(load(path), parked=True)
                                         if path == "config/host-" + w.TARGET + ".tfvars.json" else load(path)))
            error = self.run_deploy(restore.rebuild)
            self.assertEqual(self.reason(error), "parked configuration")
            self.assertFalse([e for e in self.log if e[0] in ("apply", "plan", "tags", "command")], self.log)

    def test_rebuild_exception_after_prepare_runs_no_power_restore(self):
        self.interrupted("ABSENT")
        self.power = "deallocated"
        self.failing.add("tailnet-apply")
        error = self.run_deploy(restore.rebuild)
        self.assertEqual(self.reason(error), "deploy-failed")
        self.assertIn(("start",), self.log)
        self.assertNotIn(("deallocate",), self.log)
        self.assertFalse(self.has_command("backup.sh"))
        self.assertFalse([e for e in self.log if e[0] in ("write", "read", "list")])
        self.assert_lapse()


class RestorePhaseTests(RestoreTestCase):
    def test_restore_phase_order(self):
        self.restore_ready()
        self.use_real_run_command()
        error = self.run_deploy(restore.restore)
        self.assertIsNone(error, self.stdout)
        maintenance = self.maintenance_index()
        meta = self.index(lambda e: e[:3] == ("blob-show", "backups", rw.BLOB) and e[3] == "restore")
        check = self.index(lambda e: e[0] == "check_recipient", meta)
        fetch = self.command_index("sf-host-agent", "fetch", w.OLD, "--prepare-only")
        ephemeral = self.command_index("sfctl", "restore-key-ephemeral")
        poll = self.index(lambda e: e[0] == "staging-list" and e[1] == "restore" and e[2] == "examplestaging" and e[3] == rw.STAGING_BLOB)
        sas = self.index(lambda e: e == ("sas", "r", "restore", "examplestaging", rw.STAGING, 3600.0))
        recheck = self.index(lambda e: e[0] == "check_recipient", sas)
        encrypt = self.index(lambda e: e == ("encrypt", "url", w.RECIPIENT))
        deliver = self.index(lambda e: e[0] == "deliver")
        refresh = self.maintenance_index(deliver)
        argv = ("restore.sh", "--fenced", "--archive", rw.DELIVERED, "--identity", "/run/paperclip-hermes/restore.key", "--staged",
                "--target", "/opt/software-factory/restored", "--hostname", rw.NODE["dns_name"], "--work-dir", "/data", "--activate")
        restored = self.command_index(*argv)
        status = self.command_index("sfctl", "status", start=restored)
        off = self.command_index("sfctl", "messaging", "off")
        health = self.command_index("sfctl", "health", start=off)
        self.assert_order(meta, maintenance, check, fetch, ephemeral, poll, sas, recheck, encrypt, deliver, refresh, restored, status, off, health)
        self.assertEqual(self.commands()[self.commands().index(argv)], argv)
        commands = self.commands()
        for forbidden in (("sfctl", "upgrade"), ("backup.sh",), ("sfctl", "set-backup-credential"), ("sfctl", "join-tailnet")):
            self.assertFalse([c for c in commands if tuple(c[:len(forbidden)]) == forbidden], forbidden)
        self.assertFalse([e for e in self.log if e[0] == "command" and e[2]["canary"]])
        self.assertTrue(all(set(values) == {MAINTENANCE} for values in self.tag_writes()), self.tag_writes())
        self.assertFalse([e for e in self.log if e[0] in ("apply", "join-key-output", "write", "read", "list", "pin")])
        creates = [e for e in self.log if e[:2] == ("run-command", "create")]
        deletes = [e for e in self.log if e[:2] == ("run-command", "delete")]
        self.assertTrue(creates)
        self.assertEqual(sorted(e[2] for e in creates), sorted(e[2] for e in deletes))
        alert_text = str(self.alerts)
        for text in (self.stdout, self.summary(), alert_text, json.dumps(self.log, default=str)):
            self.assertNotIn(w.SAS_SECRET, text)
        self.assertEqual(len(self.plaintexts), 1)
        self.assertIn(w.SAS_SECRET.encode(), self.plaintexts[0])
        self.assertEqual(os.environ["SF_IDENTITIES"], "deploy restore")

    def capable(self):
        self.restore_ready()
        self.kit["last-restore"] = None

    def test_restore_on_a_capable_kit_records_which_backup_it_came_from(self):
        self.capable()
        self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
        argv = [c for c in self.commands() if c[0] == "restore.sh"]
        self.assertEqual(len(argv), 1)
        self.assertEqual(argv[0][-6:], ("--backup-id", rw.BACKUP_ID, "--blob", rw.BLOB, "--vm-id", self.vm["id"]))
        self.assertEqual(self.kit["last-restore"]["backup_id"], rw.BACKUP_ID)
        with self.subTest("a record of another backup is not a success"):
            self.fresh()
            self.capable()
            self.evidence_edit = lambda r: r.update(backup_id="2" * 32)
            error = self.run_deploy(restore.restore)
            self.assertEqual((self.reason(error), error.guidance), ("restore-failed", "restore evidence not recorded"))

    def test_a_repeated_dispatch_resumes_after_the_import(self):
        self.capable()
        self.health["healthy"] = False
        self.inputs["unfence"] = True
        self.assertEqual(self.reason(self.run_deploy(restore.restore)), "restore-failed")
        self.assertTrue(self.has_command("restore.sh"))
        self.assertNotIn("restore-pending", self.alert_kinds())
        self.health["healthy"], start = True, len(self.log)
        # No staged delivery is needed any more.
        self.patch(mock.patch.object(restore, "staged_delivery", lambda target: None))
        self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
        again = [e[1] for e in self.log[start:] if e[0] == "command"]
        for skipped in (("restore.sh",), ("sfctl", "restore-key-ephemeral"), ("sf-host-agent", "fetch")):
            self.assertFalse([c for c in again if tuple(c[:len(skipped)]) == skipped], again)
        self.assertIn(("sfctl", "restore-abort"), [tuple(c) for c in again])
        self.assert_order(self.command_index("sfctl", "restore-check", start=start), self.command_index("sfctl", "messaging", "off", start=start))
        self.assertFalse([e for e in self.log[start:] if e[0] in ("staging-list", "sas", "encrypt", "deliver")])
        self.assertIn("restore-pending", self.alert_kinds())

    def test_a_repeated_dispatch_never_starts_a_deleted_restore(self):
        for name, change in (("the volumes are gone", {"volumes_exist": False}), ("the host does not answer", {"check_exit": 1})):
            with self.subTest(name):
                self.fresh()
                self.capable()
                self.health["healthy"] = False
                self.assertEqual(self.reason(self.run_deploy(restore.restore)), "restore-failed")
                self.health["healthy"], start = True, len(self.log)
                for key, value in change.items():
                    setattr(self, key, value)
                error = self.run_deploy(restore.restore)
                self.assertEqual((self.reason(error), error.guidance), ("host-restored", restore.RESTORED_GONE))
                again = [tuple(e[1][:2]) for e in self.log[start:] if e[0] == "command"]
                self.assertEqual({c for c in again if c[0] != "sf-host-agent"}, {("sfctl", "status"), ("sfctl", "restore-check")})
                self.assertNotIn("restore-pending", self.alert_kinds())
        with self.subTest("after sfctl restore-clear the same dispatch imports again"):
            self.kit.update({"last-op": None, "last-restore": None})
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
            self.assertEqual(len([c for c in self.commands() if c[0] == "restore.sh"]), 2)

    def test_a_host_that_holds_another_restore_is_refused_before_it_changes(self):
        def record(**values):
            self.kit["last-op"] = {"protocol": 1, "operation": "restore", "phase": "complete", "completed_at": self.now.isoformat()}
            self.kit["last-restore"] = dict({"protocol": 1, "backup_id": rw.BACKUP_ID, "blob": rw.BLOB, "vm_id": self.vm["id"],
                                             "activated": True, "completed_at": self.now.isoformat()}, **values)
        cases = {
            "another backup": lambda: record(backup_id="2" * 32, blob=rw.BLOB.replace("1" * 32, "2" * 32)),
            "another backup, later operation": lambda: (record(backup_id="2" * 32), self.kit.update({"last-op": None})),
            "another VM": lambda: record(vm_id=w.vm_id("other")),
            "no record of the backup": lambda: (record(), self.kit.update({"last-restore": None})),
            "a kit without the record": lambda: (record(), self.kit.pop("last-restore")),
            "this backup, not activated": lambda: record(activated=False),
            "this backup, a record that does not say": lambda: (record(), self.kit["last-restore"].pop("activated")),
            "this backup, a kit that cannot activate": lambda: (record(), self.kit.pop("restore-activate")),
            "this backup, another kit since": lambda: (record(), setattr(self, "agent_current", w.OTHER)),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.fresh()
                self.capable()
                self.agent_current = w.OLD  # the backup's kit
                change()
                error = self.run_deploy(restore.restore)
                self.assertEqual((self.reason(error), error.guidance), ("host-restored", restore.RESTORED))
                self.assertEqual({tuple(c[:2]) for c in self.commands()} - {("sf-host-agent", "status"), ("sf-host-agent", "recipient")},
                                 {("sfctl", "status")})
        with self.subTest("a record from before this VM"):
            self.fresh()
            self.capable()
            record(completed_at=(datetime.fromisoformat(self.vm["timeCreated"]) - timedelta(minutes=1)).isoformat())
            self.kit["last-op"] = None
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)

    def test_an_interrupted_operation_is_settled_before_anything_else(self):
        def interrupted(**values):
            self.kit["service-op"] = dict({"protocol": 1, "operation": "restore", "phase": "running", "step": "prepare"}, **values)
            # Cut off between the outcome record and the journal: the record alone does not prove the restore.
            self.kit["last-op"] = {"protocol": 1, "operation": "restore", "phase": "complete", "completed_at": self.now.isoformat()}
            self.kit["last-restore"] = {"protocol": 1, "backup_id": rw.BACKUP_ID, "blob": rw.BLOB, "vm_id": self.vm["id"],
                                        "completed_at": self.now.isoformat()}
        with self.subTest("before the import: the same dispatch restores"):
            self.capable()
            interrupted()
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
            self.assert_order(self.command_index("sfctl", "recover"), self.command_index("sf-host-agent", "fetch"), self.command_index("restore.sh"))
        for name, values, code, guidance, recovers in (
                ("during the import", {"step": "import"}, 0, restore.INTERRUPTED, True),
                ("an older kit's journal", {"step": None}, 0, restore.INTERRUPTED, True),
                ("still running", {}, 1, restore.UNRESOLVED, True),
                ("a backup", {"operation": "backup"}, 0, restore.UNRESOLVED, False)):
            with self.subTest(name):
                self.fresh()
                self.capable()
                interrupted(**values)
                self.recover_exit = code
                error = self.run_deploy(restore.restore)
                self.assertEqual((self.reason(error), error.guidance), ("restore-unresolved", guidance))
                self.assertEqual(self.has_command("sfctl", "recover"), recovers)
                for later in (("sf-host-agent", "fetch"), ("sfctl", "restore-key-ephemeral"), ("restore.sh",), ("sfctl", "messaging")):
                    self.assertFalse(self.has_command(*later), later)

    def test_restore_needs_the_hosts_own_tailnet_name(self):
        for name, output in (("no answer", ""), ("another domain", json.dumps(dict(rw.NODE, dns_name="demo.example.com"))),
                             ("not a name", json.dumps(dict(rw.NODE, dns_name=None))), ("not an object", "[]")):
            with self.subTest(name):
                self.fresh()
                self.restore_ready()
                self.node_stdout = output + "\n"
                self.assertEqual(self.reason(self.run_deploy(restore.restore)), "restore-hostname-unknown")
                self.assertFalse(self.has_command("sfctl", "restore-key-ephemeral"))

    def test_no_host_command_outlives_the_maintenance_lease(self):
        """Issue 58: with every step slow, each command still ends inside the lease that is live when it starts."""
        self.capable()
        self.use_real_run_command()
        lease, commands, az, write = [None], [], self.az, azure.set_maintenance

        def slow():
            self.now += timedelta(minutes=45)
        for hook in ("agent-fetch", "ephemeral", "sas", "restore-abort", "restore"):
            self.hooks[hook] = slow

        def set_maintenance(target, until, *, now):
            lease[0] = until
            result = write(target, until, now=now)
            self.now += timedelta(minutes=5)  # the write itself uses up part of the lease
            return result

        def record(*args, **kwargs):
            if args[:3] == ("vm", "run-command", "create"):
                commands.append((self.now + timedelta(seconds=int(rw.option(args, "--timeout-in-seconds"))), lease[0]))
            return az(*args, **kwargs)
        self.patch(mock.patch.object(azure, "set_maintenance", set_maintenance))
        self.patch(mock.patch.object(azure, "az", record))
        self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
        self.assertGreater(len(commands), 8)
        for ends, until in commands:
            self.assertLessEqual(ends + restore.LEASE_MARGIN, until)
        self.assertIsNone(runcmd._LIMIT)

    def test_restore_owns_the_one_use_key_and_staged_archive(self):
        abort = ("sfctl", "restore-abort")
        with self.subTest("leftovers go before a new key; restore.sh --staged removes both after a success"):
            self.restore_ready()
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
            self.assertEqual(self.commands().count(abort), 1)
            self.assertLess(self.command_index(*abort), self.command_index("sfctl", "restore-key-ephemeral"))
        with self.subTest("a failure before restore.sh cleans up"):
            self.fresh()
            self.restore_ready()
            self.ephemeral_out = "not a recipient"
            self.assertEqual(self.reason(self.run_deploy(restore.restore)), "restore-failed")
            self.assertEqual(self.commands().count(abort), 2)
        def lost():
            raise runcmd.RunCommandTransportError("no instanceView result")
        for name, change in (("restore.sh failed", lambda: setattr(self, "restore_exit", 1)),
                             ("the outcome of restore.sh is unknown", lambda: self.hooks.update({"restore": lost}))):
            with self.subTest(name):
                self.fresh()
                self.restore_ready()
                change()
                self.assertIsNotNone(self.run_deploy(restore.restore))
                self.assertEqual(self.commands().count(abort), 2)
                self.assertGreater(self.command_index(*abort, start=self.command_index("restore.sh")), 0)
        with self.subTest("leftovers that cannot be removed stop the restore"):
            self.fresh()
            self.restore_ready()
            self.abort_exit = 1
            self.assertEqual(self.reason(self.run_deploy(restore.restore)), "restore-failed")
            self.assertFalse(self.has_command("sfctl", "restore-key-ephemeral"))
        with self.subTest("a kit without activation is refused before any key"):
            self.fresh()
            self.restore_ready()
            del self.kit["restore-activate"]
            error = self.run_deploy(restore.restore)
            self.assertEqual((self.reason(error), error.guidance), ("restore-activate-unsupported", restore.ACTIVATE_UNSUPPORTED))
            self.assertFalse(self.has_command(*abort))

    def test_restore_starts_deallocated_vm_under_maintenance(self):
        self.restore_ready()
        self.power = "deallocated"
        self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
        maintenance = self.maintenance_index()
        start = self.index(lambda e: e == ("start",))
        ready = self.command_index("sf-host-agent", "status", start=start)
        meta = self.index(lambda e: e[0] == "blob-show")
        recheck = self.index(lambda e: e[0] == "check_recipient")
        self.assert_order(meta, maintenance, start, ready, recheck)

    def test_restore_refuses_recipient_mismatch(self):
        cases = {"STALE": lambda: self.tags.update({"sf-delivery-recipient": w.RECIPIENT + ";vm=" + w.GUID}),
                 "CURRENT, other agent recipient": lambda: setattr(self, "agent_recipient", w.OTHER_RECIPIENT),
                 "ABSENT": lambda: self.tags.pop("sf-delivery-recipient")}
        for name, change in cases.items():
            with self.subTest(case=name):
                self.fresh()
                self.restore_ready()
                change()
                error = self.run_deploy(restore.restore)
                self.assertEqual(self.reason(error), "recipient-mismatch")
                check = self.index(lambda e: e[0] == "check_recipient")
                self.assertFalse([e for e in self.log[check + 1:] if e[0] in ("command", "staging-list", "sas", "encrypt", "deliver")])

    def test_restore_refuses_bad_state(self):
        cases = {
            "VM absent": (lambda: self.absent(), "rebuild-required"),
            "current null": (lambda: setattr(self, "agent_current", None), "rebuild-incomplete"),
            "host initialized": (lambda: self.kit.update({"last-backup": self.backup(w.NOW, vm=w.vm_id())}), "host-initialized"),
            "malformed metadata": (lambda: self.blob_props["metadata"].update(kit_commit="not-a-sha"), "blob-metadata-invalid"),
            "wrong target in metadata": (lambda: self.blob_props["metadata"].update(target="other"), "blob-metadata-invalid"),
            "missing version": (lambda: self.blob_props.pop("versionId"), "blob-metadata-invalid"),
            "contentLength zero": (lambda: self.blob_props["properties"].update(contentLength=0), "blob-metadata-invalid"),
            "contentLength a string": (lambda: self.blob_props["properties"].update(contentLength=str(len(rw.CIPHERTEXT))),
                                       "blob-metadata-invalid"),
            "bad blob name": (lambda: self.inputs.update(blob="backups/other.tar.age"), "invalid-input"),
        }
        for name, (change, expected) in cases.items():
            with self.subTest(case=name):
                self.fresh()
                self.restore_ready()
                change()
                error = self.run_deploy(restore.restore)
                self.assertEqual(self.reason(error), expected)
                self.assertFalse(self.has_command("sfctl", "restore-key-ephemeral"))
                self.assertNotIn("sas", self.names())
                if expected in ("rebuild-required", "invalid-input"):
                    self.assertEqual(self.maintenance_writes(), [])

    def test_an_unusable_archive_changes_neither_the_vm_nor_its_maintenance(self):
        cases = {"another target's archive": lambda: self.blob_props["metadata"].update(target="other"),
                 "no such version": lambda: self.blob_props.pop("versionId"),
                 "malformed metadata": lambda: self.blob_props["metadata"].update(kit_commit="not-a-sha")}
        for power in ("deallocated", "stopped", "running"):
            for name, change in cases.items():
                with self.subTest(name, power=power):
                    self.fresh()
                    self.restore_ready()
                    self.power = power
                    change()
                    self.assertEqual(self.reason(self.run_deploy(restore.restore)), "blob-metadata-invalid")
                    self.assertEqual(self.power, power)
                    self.assertFalse([e for e in self.log if e[0] in ("start", "tags", "command")], self.log)
                    self.assertIn("restore-failed", self.alert_kinds())

    def test_restore_phase_fail_closed(self):
        """6.4 steps 6, 7 and 12: the kit re-read after the fetch, the ephemeral key's one-line output, the recorded restore."""
        def stay_on_job_sha():
            self.hooks["agent-status"] = lambda: setattr(self, "agent_current", w.NEW)

        def not_recorded():
            self.hooks["status"] = lambda: self.kit.update({"last-op": None})
        cases = (("the agent stays on the job SHA after the fetch", lambda: self.hooks.update({"agent-fetch": stay_on_job_sha}),
                  "kit-checkout-failed", "sfctl", "restore-key-ephemeral"),
                 ("the ephemeral key prints two lines", lambda: setattr(self, "ephemeral_out", rw.EPHEMERAL + "\n" + rw.EPHEMERAL + "\n"),
                  "restore-failed", "staging-list", None),
                 ("the ephemeral key prints a non-recipient", lambda: setattr(self, "ephemeral_out", "not-a-recipient\n"),
                  "restore-failed", "staging-list", None),
                 ("restore.sh exits 0 without recording the restore", lambda: self.hooks.update({"restore": not_recorded}),
                  "restore-failed", "sfctl", "messaging"))
        for name, change, expected, *forbidden in cases:
            with self.subTest(name):
                self.fresh()
                self.restore_ready()
                change()
                error = self.run_deploy(restore.restore)
                self.assertEqual(self.reason(error), expected, self.stdout)
                if forbidden[0] == "staging-list":
                    self.assertFalse([e for e in self.log if e[0] in ("staging-list", "sas", "encrypt", "deliver")], self.log)
                else:
                    self.assertFalse(self.has_command(*forbidden))
                self.assertNotIn("restore-pending", self.alert_kinds())
                self.assertNotIn("restore complete", self.stdout)
        self.assertEqual(error.guidance, "restore not recorded")

    def test_operator_custody_polls_staging(self):
        with self.subTest("printed line"):
            self.restore_ready()
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
            line = ("sf restore-assist --backup-account examplebackups --staging-account examplestaging --blob " + rw.BLOB
                    + " --version " + rw.VERSION_ID + " --staging-blob " + rw.STAGING_BLOB + " --ephemeral-recipient " + rw.EPHEMERAL
                    + " --key-cmd EXECUTABLE --apply")
            self.assertIn(line + "\n", self.stdout)
            self.assertIn(line, self.summary())
        with self.subTest("other name or fingerprint ignored; found on poll 3"):
            self.fresh()
            self.restore_ready()
            self.stage_after = None
            good = {"source_recipient_fp": rw.BACKUP_FP, "sha256": "c" * 64}
            self.decoys = {rw.STAGING_BLOB + "0": {"metadata": dict(good)}}
            self.staged = {rw.STAGING_BLOB: {"data": b"x", "metadata": dict(good, source_recipient_fp="d" * 64)}}

            def third():
                if self.polls == 3:
                    self.staged[rw.STAGING_BLOB] = {"data": b"x", "metadata": dict(good)}
            self.hooks["staging-poll"] = third
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
            self.assertEqual(self.polls, 3)
            self.assertEqual([e[2] for e in self.log if e[0] == "deliver"], ["c" * 64])
        with self.subTest("never found: staging-timeout, maintenance refreshed during the poll"):
            self.fresh()
            self.restore_ready()
            self.stage_after = None
            self.hooks["ephemeral"] = lambda: setattr(self, "now", self.now + timedelta(minutes=40))
            error = self.run_deploy(restore.restore)
            self.assertEqual(self.reason(error), "staging-timeout")
            # The run removed its key, so the operator only dispatches again.
            self.assertNotIn("sudo rm", error.guidance)
            self.assertGreaterEqual(self.command_index("sfctl", "restore-abort", start=self.index(lambda e: e[0] == "staging-list")), 0)
            self.assertEqual(self.polls, 60)
            first = self.index(lambda e: e[0] == "staging-list")
            last = max(i for i, e in enumerate(self.log) if e[0] == "staging-list")
            self.assertTrue([e for e in self.log[first:last] if e[0] == "tags" and MAINTENANCE in e[1]], self.log[first:last])
            self.assertNotIn("sas", self.names())

    def test_vault_custody_requires_runner_exposure(self):
        with self.subTest("not accepted"):
            self.restore_ready()
            self.values["custody"] = "vault"
            error = self.run_deploy(restore.restore)
            self.assertEqual(self.reason(error), "runner-exposure-not-accepted")
            self.assertNotIn("keyvault", self.names())
        with self.subTest("accepted: the identity never leaves memory and the pipe"):
            self.fresh()
            self.restore_ready()
            self.values["custody"] = "vault"
            self.inputs["accept_runner_exposure"] = True
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
            self.assertEqual(self.staged[rw.STAGING_BLOB]["metadata"]["source_recipient_fp"], rw.BACKUP_FP)
            self.assertIn(("blob-upload", rw.STAGING, rw.STAGING_BLOB, "restore", "false"), self.log)
            self.assertTrue(self.staged[rw.STAGING_BLOB]["data"].startswith(b"age-encryption.org/v1\n-> " + rw.EPHEMERAL.encode()))
            secret = rw.IDENTITY.encode()
            calls = self.age_calls()
            self.assertTrue(calls)
            for call in calls:
                self.assertNotIn(rw.IDENTITY, json.dumps(call))
                self.assertNotIn("age-keygen", json.dumps(call))
            for path in self.directory.rglob("*"):
                if path.is_file():
                    self.assertNotIn(secret, path.read_bytes(), path)
            self.assertNotIn(rw.IDENTITY, self.stdout + json.dumps(self.log, default=str) + str(self.alerts))
            self.assertFalse([e for e in self.log if "age-keygen" in json.dumps(e, default=str)])
            self.assertEqual(list(self.directory.glob("sf-restore-*")), [])
        with self.subTest("a key that does not decrypt the challenge"):
            self.fresh()
            self.restore_ready()
            self.values["custody"] = "vault"
            self.inputs["accept_runner_exposure"] = True
            self.vault_value = rw.OTHER_IDENTITY
            error = self.run_deploy(restore.restore)
            self.assertEqual(self.reason(error), "reencrypt-failed")
            self.assertNotIn(("blob-download", "backups", rw.BLOB, "restore", rw.VERSION_ID), self.log)
        for name, keys in (("unknown fingerprint", {}),
                           ("disabled", {rw.BACKUP_FP: {"recipient": rw.BACKUP_RECIPIENT, "version_uri": rw.VERSION_URI, "enabled": False}})):
            with self.subTest(name):
                self.fresh()
                self.restore_ready()
                self.values["custody"] = "vault"
                self.inputs["accept_runner_exposure"] = True
                self.age_keys = keys
                error = self.run_deploy(restore.restore)
                self.assertEqual(self.reason(error), "custody-key-unknown")
                self.assertNotIn("keyvault", self.names())

    def test_vault_custody_ends_both_age_processes_on_every_error(self):
        real, children = subprocess.Popen, []

        class Hanging(real):
            def __init__(self, args, **kwargs):
                if failing == "the second does not start" and children:
                    raise OSError("fixture")
                super().__init__([sys.executable, "-c", "import time; time.sleep(600)"], **kwargs)
                children.append(self)

            def wait(self, timeout=None):
                if timeout == 5400:
                    raise subprocess.TimeoutExpired("age", timeout)
                return super().wait(timeout)

        def popen(args, **kwargs):
            # The two streaming processes read a file or a pipe end; every other age call gets its input at once.
            return (Hanging if kwargs.get("stdin") not in (None, subprocess.PIPE) else real)(args, **kwargs)
        for failing, started in (("the second does not start", 1), ("no result in time", 2)):
            with self.subTest(failing):
                self.fresh()
                self.restore_ready()
                self.values["custody"] = "vault"
                self.inputs["accept_runner_exposure"] = True
                children.clear()
                with mock.patch.object(subprocess, "Popen", popen):
                    self.assertEqual(self.reason(self.run_deploy(restore.restore)), "reencrypt-failed")
                ended = [child.returncode is not None for child in children]
                for child in children:
                    child.kill()
                    child.wait()
                    child.stdout and child.stdout.close()
                self.assertEqual(ended, [True] * started)
                self.assertEqual(list(self.directory.glob("sf-restore-*")), [])

    def test_unfence_only_when_asked_and_healthy(self):
        for unfence, healthy, expected in ((False, True, None), (True, True, None), (True, False, "restore-failed")):
            with self.subTest(unfence=unfence, healthy=healthy):
                self.fresh()
                self.restore_ready()
                self.inputs["unfence"] = unfence
                self.health = {"healthy": healthy, "checks": {"compose": healthy}}
                error = self.run_deploy(restore.restore)
                self.assertEqual(None if error is None else self.reason(error), expected)
                self.assertEqual(self.has_command("sfctl", "messaging", "on"), unfence and healthy)
                self.assertTrue(self.has_command("sfctl", "messaging", "off"))
                if not healthy:
                    self.assertIn("health failed after restore", str(error))
                    self.assertLess(self.command_index("sfctl", "messaging", "off"), self.command_index("sfctl", "health"))
                if not unfence:
                    self.assertIn("messaging stays off (unfence requires unfence=true and a healthy host)", self.stdout)

    def test_deferred_upgrade_and_pending_alert(self):
        for kit, deferred in ((w.OLD, True), (w.NEW, False)):
            with self.subTest(kit=kit):
                self.fresh()
                self.restore_ready()
                self.blob_props["metadata"]["kit_commit"] = kit
                self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
                line = ("upgrade deferred: demo restored at " + kit + "; in this release no workflow takes the first data backup of a "
                        "restored host or upgrades it (P-T, operator follow-up)")
                self.assertEqual(line in self.summary(), deferred)
                # Keyed by VM even while re-authorization is off, so enabling it later still resolves this alert.
                alert = self.alerts[("restore-pending", w.TARGET, "restore-" + self.vm["vmId"])]
                self.assertIn("P-T", alert["text"])
                self.assertEqual("deferred" in alert["text"], deferred)
                # ph-ops only deallocates this VM, so no text may send the operator there for a backup (issue 90).
                self.assertNotIn("next ph-ops run", alert["text"] + self.summary())
                self.assertIn("/data/retained-<UTC time>", self.summary())
                self.assertFalse(self.has_command("sfctl", "upgrade"))

    def test_reauthorize_pending_text_and_key(self):
        # Issue 83 P-T: only with deploy.REAUTHORIZE_RESTORED True, and only for ph-restore's own restore.
        self.assertIs(deploy.REAUTHORIZE_RESTORED, False)
        old_line = "in this release no workflow takes the first data backup"
        for kit, deferred in ((w.OLD, True), (w.NEW, False)):
            with self.subTest("flag True", kit=kit):
                self.fresh()
                self.restore_ready()
                self.patch(mock.patch.object(deploy, "REAUTHORIZE_RESTORED", True))
                self.blob_props["metadata"]["kit_commit"] = kit
                self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
                self.assertNotIn(("restore-pending", w.TARGET, w.RUN + "-" + w.ATTEMPT), self.alerts)
                text = self.alerts[("restore-pending", w.TARGET, "restore-" + self.vm["vmId"])]["text"]
                self.assertIn("an approved ph-deploy target=demo at the release main's ops caller entries name", text)
                self.assertNotIn("P-T", text)
                self.assertNotIn(old_line, text + self.summary())
                line = "upgrade deferred: demo restored at " + kit + "; the re-authorizing ph-deploy run upgrades it"
                self.assertEqual(line in self.summary(), deferred)
                self.assertEqual("deferred" in text, deferred)
        with self.subTest("flag True: the move restore keeps its text; its key is the VM's too"):
            self.fresh()
            self.restore_ready()
            self.patch(mock.patch.object(deploy, "REAUTHORIZE_RESTORED", True))
            self.blob_props["metadata"]["kit_commit"] = w.OLD
            step = dict(prepare="fixture prepare", pending="fixture pending text.", deferred="fixture deferred line")

            def entry():
                restore.guarded(restore.RestoreJob(w.TARGET, "restore"), lambda job: restore._restore(job, next_step=step))
            self.assertIsNone(self.run_deploy(entry), self.stdout)
            self.assertEqual(self.alerts[("restore-pending", w.TARGET, "restore-" + self.vm["vmId"])]["text"],
                             "fixture pending text. Fixture deferred line.")
            self.assertNotIn(("restore-pending", w.TARGET, w.RUN + "-" + w.ATTEMPT), self.alerts)
            self.assertNotIn("/data/retained-", self.summary())  # a move restores onto a new data disk

    def test_restore_fetch_unavailable(self):
        self.use_phase("restore")
        self.rebuilt()
        error = self.run_deploy(restore.restore)
        self.assertEqual(self.reason(error), "restore-fetch-unavailable")
        self.assertFalse(self.has_command("sfctl", "restore-key-ephemeral"))
        self.assertFalse(self.has_command("sf-host-agent", "fetch"))
        self.assertFalse([e for e in self.log if e[0] in ("staging-list", "keyvault", "sas", "encrypt")])
        self.assertIn("restore-failed", self.alert_kinds())
        for power in ("deallocated", "stopped"):
            with self.subTest("a refused restore does not start the VM", power=power):
                self.fresh()
                self.use_phase("restore")
                self.rebuilt()
                self.power = power
                self.assertEqual(self.reason(self.run_deploy(restore.restore)), "restore-fetch-unavailable")
                self.assertEqual(self.power, power)
                self.assertFalse([e for e in self.log if e[0] in ("start", "tags", "command")], self.log)
                self.assertIn("restore-failed", self.alert_kinds())

    # Issue 83 P-S: the staged fetch behind restore.STAGED_FETCH (False in this release).
    def staged_ready(self):
        self.use_phase("restore")
        self.rebuilt()
        self.stage_after = 1
        self.use_staged_fetch()

    def test_staged_delivery_is_pure_and_off_by_default(self):
        self.assertIs(restore.STAGED_FETCH, False)
        self.assertEqual(restore.STAGED_DIR, "/data/restore-staged")
        with mock.patch.object(runcmd, "RunCommand", side_effect=AssertionError("I/O")), \
                mock.patch.object(azure, "az", side_effect=AssertionError("I/O")):
            self.assertIsNone(restore.staged_delivery(w.TARGET))
            with mock.patch.object(restore, "STAGED_FETCH", True):
                self.assertIs(restore.staged_delivery(w.TARGET), restore.fetch_staged)
            with mock.patch.object(restore, "STAGED_FETCH", "true"):
                self.assertIsNone(restore.staged_delivery(w.TARGET))

    def test_staged_fetch_order(self):
        versioned = rw.VERSIONED.format(w.NEW) + "/sfctl"
        name = rw.STAGING_BLOB.split("/", 1)[1]
        archive = "/data/restore-staged/" + name + ".tar.age"
        for kit in (w.OLD, w.NEW):
            with self.subTest(kit=kit):
                self.fresh()
                self.staged_ready()
                self.use_real_run_command()
                self.blob_props["metadata"]["kit_commit"] = kit
                error = self.run_deploy(restore.restore)
                self.assertIsNone(error, self.stdout)
                digest = self.staged[rw.STAGING_BLOB]["metadata"]["sha256"]
                sas = self.index(lambda e: e == ("read-sas", "restore", "examplestaging", rw.STAGING_BLOB, 3600.0))
                recheck = self.index(lambda e: e[0] == "check_recipient", sas)
                encrypt = self.index(lambda e: e == ("encrypt", "url", w.RECIPIENT), recheck)
                refresh = self.maintenance_index(encrypt)
                verify = self.command_index("sf-host-agent", "fetch", w.NEW)
                argv = (versioned, "fetch-staged", "--account", "examplestaging", "--name", name, "--sha256", digest)
                fetch = self.command_index(*argv)
                again = self.maintenance_index(fetch)
                restored = self.command_index("restore.sh", "--fenced", "--archive", archive)
                self.assert_order(sas, recheck, encrypt, refresh, verify, fetch, again, restored)
                self.assertEqual(self.log[verify][1], ("sf-host-agent", "fetch", w.NEW))
                self.assertEqual(self.log[fetch][1], argv)
                self.assertTrue(self.log[fetch][2]["protected"])
                self.assertFalse([e for e in self.log if e[0] == "sas"])
                self.assertEqual(self.plaintexts, [("https://examplestaging.blob.core.windows.net/restore-staging/" + rw.STAGING_BLOB
                                                    + "?" + w.SAS_SECRET).encode("ascii")])
                for text in (self.stdout, self.summary(), str(self.alerts), json.dumps(self.log, default=str)):
                    self.assertNotIn(w.SAS_SECRET, text)
                self.assertIn(("restore-pending", w.TARGET, "restore-" + self.vm["vmId"]), self.alerts)

    def test_source_mismatch_keeps_its_name(self):
        for kit in (w.OLD, w.NEW):  # NEW is already active, so the staged fetch is the first one that checks
            with self.subTest(kit=kit):
                self.fresh()
                self.staged_ready()
                self.blob_props["metadata"]["kit_commit"] = kit
                self.agent_source = "example-fork/software-factory"
                self.assertEqual(self.reason(self.run_deploy(restore.restore)), "source-mismatch")
                self.assertFalse(self.has_command("sf-host-agent", "fetch"))
                self.assertFalse(self.has_command("restore.sh"))

    def test_staged_fetch_failures(self):
        def edit(**values):
            return lambda line: json.dumps(dict(line, **values)) + "\n"

        def drop(key):
            return lambda line: json.dumps({k: v for k, v in line.items() if k != key}) + "\n"
        cases = {
            "verify fetched another SHA": lambda: setattr(self, "verify_edit", lambda v: v.update(fetched=w.OLD)),
            "verify fetched true": lambda: setattr(self, "verify_edit", lambda v: v.update(fetched=True)),
            "verify another path": lambda: setattr(self, "verify_edit", lambda v: v.update(path=rw.VERSIONED.format(w.OLD))),
            "verify current path": lambda: setattr(self, "verify_edit", lambda v: v.update(path=runcmd.KIT)),
            "verify no path": lambda: setattr(self, "verify_edit", lambda v: v.pop("path")),
            "verify exits non-zero": lambda: self.hooks.update({"agent-verify": lambda: setattr(self, "agent_present", False)}),
            "fetch-staged exits non-zero": lambda: setattr(self, "staged_mode", "exit"),
            "other path": lambda: setattr(self, "staged_edit", edit(path="/data/restore-staged/other-1-1.tar.age")),
            "other digest": lambda: setattr(self, "staged_edit", edit(sha256="0" * 64)),
            "size zero": lambda: setattr(self, "staged_edit", edit(size=0)),
            "size a string": lambda: setattr(self, "staged_edit", edit(size="6")),
            "size a boolean": lambda: setattr(self, "staged_edit", edit(size=True)),
            "no size": lambda: setattr(self, "staged_edit", drop("size")),
            "extra field": lambda: setattr(self, "staged_edit", edit(url="fixture")),
            "two lines": lambda: setattr(self, "staged_edit", lambda line: (json.dumps(line) + "\n") * 2),
            "not JSON": lambda: setattr(self, "staged_edit", lambda line: "placed\n"),
        }
        for case, change in cases.items():
            with self.subTest(case=case):
                self.fresh()
                self.staged_ready()
                change()
                error = self.run_deploy(restore.restore)
                self.assertEqual(self.reason(error), "restore-fetch-failed", self.stdout)
                self.assertFalse(self.has_command("restore.sh"))
                self.assertIn("restore-failed", self.alert_kinds())
                self.assertNotIn("restore-pending", self.alert_kinds())
                for text in (self.stdout, self.summary(), str(self.alerts)):
                    self.assertNotIn(w.SAS_SECRET, text)

    def test_ops_guard_across_phases(self):
        self.rebuild_ready()
        old = self.backup(w.NOW - timedelta(days=1), vm=w.vm_id())
        self.hooks["applied-host"] = lambda: self.kit.update({"last-backup": dict(old), "restore-activate": True})
        self.assertIsNone(self.run_deploy(restore.rebuild), self.stdout)
        self.assertEqual(self.vm["id"], w.vm_id())
        self.assertGreater(datetime.fromisoformat(self.vm["timeCreated"]), datetime.fromisoformat(old["completed_at"]))
        self.assertIsNone(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]))
        self.use_phase("restore")
        self.use_delivery()
        self.stage_after = 1
        self.blob_props["metadata"]["kit_commit"] = self.sha
        with self.subTest("failed restore"):
            self.restore_exit = 1
            error = self.run_deploy(restore.restore)
            self.assertEqual(self.reason(error), "restore-failed")
            self.assertIsNone(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]))
        with self.subTest("successful restore"):
            self.restore_exit, self.polls, self.staged = 0, 0, {}
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
            self.assertEqual(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]), "restore")

    def test_a_lost_answer_of_the_maintenance_write_still_ends_maintenance(self):
        for ready, entry in ((self.rebuild_ready, restore.rebuild), (self.restore_ready, restore.restore)):
            with self.subTest(entry.__name__):
                self.fresh()
                ready()
                with self.lose_the_answer():
                    error = self.run_deploy(entry)
                self.assertIn("CLI request timed out", str(error))
                self.assertEqual(len(self.maintenance_writes()), 2)
                self.assert_lapse()

    def test_sigterm_lapses_maintenance(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "result.json"
            process = subprocess.Popen([sys.executable, str(FIXTURES / "restore" / "sigterm_restore.py"), str(out)],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.first_line(process), "staging-poll\n")
                process.send_signal(signal.SIGTERM)
                process.wait(timeout=60)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
                process.stderr.close()
            result = json.loads(out.read_text())
        self.assertEqual(result["exit"], 128 + signal.SIGTERM)
        log = result["log"]
        poll = next(i for i, e in enumerate(log) if e[0] == "staging-list")
        after = log[poll:]
        lapses = [e for e in after if e[0] == "tags" and set(e[1]) == {MAINTENANCE}
                  and datetime.fromisoformat(e[1][MAINTENANCE]) == datetime.fromisoformat(e[2]) + timedelta(seconds=60)]
        self.assertEqual(len(lapses), 1, after)
        self.assertIn(["alert", "host-run-cancelled", w.RUN + "-" + w.ATTEMPT], after)
        self.assertNotIn(["deallocate"], log)
        self.assertFalse([e for e in log if e[0] == "command" and e[1][0] == "restore.sh"])
        self.assertFalse([e for e in after if e[0] == "command"], after)

    def test_a_silent_child_fails_the_test_with_its_output(self):
        script = "import sys, time; sys.stderr.write('fixture trouble'); sys.stderr.flush(); time.sleep(60)"
        process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self.assertRaisesRegex(AssertionError, "no line within 5 s; .*fixture trouble"):
            child.first_line(process, seconds=5)
        self.assertEqual(process.returncode, -signal.SIGKILL)

    def test_a_cancelled_run_leaves_the_cleanup_on_the_host_to_the_next_restore(self):
        # Issue 90: a cancelled runner has seconds, and a host command takes longer.
        for stop in (SystemExit(143), KeyboardInterrupt()):
            with self.subTest(type(stop).__name__):
                self.fresh()
                self.restore_ready()

                def cancel(stop=stop):
                    raise stop
                self.hooks["staging-poll"] = cancel
                with self.assertRaises(type(stop)):
                    self.run_deploy(restore.restore)
                poll = self.index(lambda e: e[0] == "staging-list")
                after = self.log[poll:]
                self.assertFalse([e for e in after if e[0] == "command"], after)
                self.assertEqual([e[1] for e in after if e[0] == "tags"], [{MAINTENANCE: (self.now + timedelta(seconds=60)).isoformat()}])
                self.assertIn("host-run-cancelled", self.alert_kinds())
                self.assertIn("NOTICE the run was cancelled: the one-use restore key and staged archive may remain on the host", self.stdout)
                # The next dispatch removes them before it makes a new key.
                del self.hooks["staging-poll"]
                start = len(self.log)
                self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
                self.assert_order(self.command_index("sfctl", "restore-abort", start=start),
                                  self.command_index("sfctl", "restore-key-ephemeral", start=start))

    def restore_version(self, version):
        def entry():
            restore.guarded(restore.RestoreJob(w.TARGET, "restore"), lambda job: restore._restore(job, expected_version=version))
        return self.run_deploy(entry)

    def test_a_caller_can_require_the_version_that_it_checked(self):
        self.restore_ready()
        self.assertIsNone(self.restore_version(rw.VERSION_ID), self.stdout)
        self.fresh()
        self.restore_ready()
        self.power = "deallocated"
        error = self.restore_version("2026-11-30T10:00:00.7654321Z")
        self.assertEqual(self.reason(error), "blob-metadata-invalid")
        self.assertIn("not the version that was checked", error.guidance)
        self.assertFalse([e for e in self.log if e[0] in ("start", "tags", "command")], self.log)


class RestoreSourceTests(unittest.TestCase):
    def test_no_tag_or_receipt_writers(self):
        for name in ("restore.py", "teardown.py"):
            path = TOOLS / "sfwf" / name
            self.assertTrue(path.exists(), path)
            tree = ast.parse(path.read_text())
            calls = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    function = node.func
                    calls.append(function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", ""))
                    if calls[-1] == "az" and node.args and isinstance(node.args[0], ast.Constant):
                        with self.subTest(file=name, call="az"):
                            self.assertNotEqual(node.args[0].value, "tag")
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    with self.subTest(file=name, string="sf-restore-pending"):
                        self.assertNotIn("sf-restore-pending", node.value)
            for forbidden in ("set_protocol_tags", "_write_tags", "clear_recovery_tags", "_delete_tags"):
                with self.subTest(file=name, call=forbidden):
                    self.assertNotIn(forbidden, calls)
            if name == "restore.py":
                for forbidden in ("write_record", "blob_write", "restore_power"):
                    with self.subTest(file=name, call=forbidden):
                        self.assertNotIn(forbidden, calls)

    def test_phase_environments(self):
        self.assertTrue(WORKFLOW.exists(), WORKFLOW)
        self.assertEqual(policy.check(WORKFLOW, root=ROOT), [])
        result = subprocess.run([sys.executable, str(TOOLS / "check-workflows.py")], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        with self.subTest("no required input; the probe-only input set is accepted"):
            inputs = data["on"]["workflow_call"]["inputs"]
            self.assertFalse([key for key, value in inputs.items() if value.get("required") == "true"])
            self.assertTrue({"environment", "probe_only", "nonce", "target", "phase", "blob", "unfence", "accept_runner_exposure"} <= set(inputs))
        jobs = data["jobs"]
        self.assertEqual((jobs["rebuild"]["environment"], jobs["rebuild"]["env"]["SF_IDENTITIES"]), ("production", "deploy"))
        self.assertEqual((jobs["restore"]["environment"], jobs["restore"]["env"]["SF_IDENTITIES"]), ("restore", "deploy restore"))
        self.assertEqual(jobs["probe"]["env"]["SF_IDENTITIES"], "deploy restore")
        self.assertNotIn("allow_disk_destroy", WORKFLOW.read_text())


class RestoreGuardTests(unittest.TestCase):
    """Contract guards that hold on the base: proved by mutation runs, not base-red (brief 7)."""

    def test_restore_phase_cannot_pin(self):
        environment = dict(SF_JOB_KIND="host", SF_TARGET="demo", GITHUB_RUN_ID="200", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="restore")
        with mock.patch.dict(os.environ, environment), \
                mock.patch.object(context, "job", return_value=("ph-restore.yml", "restore", "restore")), \
                mock.patch.object(azure, "_write_tags") as write, mock.patch.object(azure, "vm_show") as show, \
                mock.patch.object(runcmd, "agent") as agent:
            result = terraform.HostApplyResult(None, True, True, w.NEW_GUID, None, "fresh-render", "x", context.stamp())
            with self.assertRaises(context.WorkflowError) as failure:
                azure.pin_recipient("demo", result, now=w.NOW)
        self.assertEqual(failure.exception.outcome, "invalid-request")
        write.assert_not_called()
        show.assert_not_called()
        agent.assert_not_called()

    def test_phase_environments_synthetic(self):
        """The synthetic half of A.23: the rule letters for each misplaced restore job."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fragment = root / "hosting/paperclip-hermes/workflows/self-checkout.yml"
            fragment.parent.mkdir(parents=True)
            fragment.write_text(FRAGMENT)
            path = root / ".github/workflows/ph-restore.yml"
            path.parent.mkdir(parents=True)
            self.addCleanup(policy.HOOKS.clear)

            def phased():
                value = model("ph-restore.yml")
                host = value["jobs"].pop("host")
                rebuild = dict(host, **{"if": "inputs.phase == 'rebuild'", "environment": "production"})
                restore_job = json.loads(json.dumps(host))
                restore_job.update({"if": "inputs.phase == 'restore'", "environment": "restore"})
                restore_job["env"]["SF_IDENTITIES"] = "deploy restore"
                restore_job["command"] = "login restore --side vault"
                value["jobs"].update(rebuild=rebuild, restore=restore_job)
                return value

            def check(value):
                path.write_text(render(value))
                return policy.check(path, root=root)

            self.assertEqual(check(phased()), [])
            variants = {
                "l": lambda v: v["jobs"]["restore"].update(extra_steps="      - run: " + policy.CLI + "tailnet-import\n"),
                "cd": lambda v: v["jobs"]["restore"].update(needs=["resolve", "rebuild"]),
                "k-restore": lambda v: v["jobs"]["restore"].update(environment="production"),
                "k-rebuild": lambda v: v["jobs"]["rebuild"].update(environment="restore"),
                "r": lambda v: v["jobs"]["restore"]["permissions"].pop("statuses"),
            }
            for name, change in variants.items():
                with self.subTest(variant=name):
                    value = phased()
                    change(value)
                    found = check(value)
                    rules = {"l": ("l",), "cd": ("c", "d"), "k-restore": ("k",), "k-rebuild": ("k",), "r": ("r",)}[name]
                    self.assertTrue(any("rule " + rule + ":" in item for rule in rules for item in found), found)


class RebuildReplaceGuardTests(w.DeployWorld, unittest.TestCase):
    """A.13 (guard, P-B): the merged plan-guard refuses a VM replacement with and without the override."""

    workflow = "ph-restore.yml"
    job_id = "rebuild"

    def setUp(self):
        self.setup_world()

    def test_rebuild_replace_plan_refused(self):
        replace = dict(json.loads((FIXTURES / "plan-vm-replace.json").read_text()), complete=True, format_version="1.2")
        replace["planned_values"] = {"outputs": {"invariants": {"value": {"custom_data": w.CUSTOM_OLD, "agent_sha256": None}}}}
        for override in (False, True):
            with self.subTest(override_replace=override):
                self.plan_override = json.loads(json.dumps(replace))
                with self.host_stack(w.TARGET) as directory, self.assertRaises(context.WorkflowError) as failure:
                    terraform.host_apply(w.TARGET, receipt_custom_data=w.CUSTOM_OLD, render_records=lambda: [], holds_mint=False,
                                         override_replace=override, working_dir=directory, variables={}, restore_mode=True)
                self.assertEqual(failure.exception.outcome, "plan-refused")
                self.assertFalse([e for e in self.log if e[0] == "apply"])


if __name__ == "__main__":
    unittest.main()
