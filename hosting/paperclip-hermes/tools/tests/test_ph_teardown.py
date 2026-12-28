"""ph-teardown: park and destroy, and run_destroy_protocol (brief 7.B).

The world (fixtures/restore/restore_world.py TeardownWorld, a subclass of
fixtures/deploy/world.py) fakes Azure, GitHub, the Terraform CLI with the
protected data disk in state, run command and the clock; the real sfwf code runs
above it, including the merged plan-guard.py and render-host.py. Nothing leaves
the process.
"""

import ast
import contextlib
from datetime import timedelta
import hashlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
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

from sfwf import context, ops, terraform  # noqa: E402
import workflow_policy as policy  # noqa: E402
import world as w  # noqa: E402

# The base has no teardown module. Guarded so each named test reports its own failure there and the
# plan-guard half of B.13 still runs; after this PR the imports always succeed.
try:
    from sfwf import deploy, teardown  # noqa: E402
    import restore_world as rw  # noqa: E402
    World = rw.TeardownWorld
except ImportError:
    deploy = teardown = rw = None

    class World:
        def setup_world(self):
            raise ImportError("sfwf.teardown is not on this tree")

WORKFLOW = ROOT / ".github" / "workflows" / "ph-teardown.yml"
KEY = w.RUN + "-" + w.ATTEMPT
REAL_SHA256 = hashlib.sha256
MANIFEST = '{"destroyed":true,"receipt":"receipts/demo/destroy-200-1.json","run_id":"200","target":"demo"}'
TRUST = ("sf-bootstrap.sh trust --vault-subscription VAULT --target demo --subscription TARGET --resource-group RG "
         "--location REGION --remove-target --role-home-target HOME --apply")


def load_bootstrap():
    spec = importlib.util.spec_from_file_location("sf_bootstrap_for_teardown", ROOT / "hosting/paperclip-hermes/bootstrap/bootstrap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TeardownTestCase(World, unittest.TestCase):
    def setUp(self):
        self.setup_world()
        self.addCleanup(self.check_notifications)

    def check_notifications(self):
        self.assertNotIn("alert-invalid", self.names())

    def fresh(self):
        self.setup_world()

    def run_teardown(self):
        return self.run_deploy(teardown.main)

    def azure_deletes_the_vm(self):
        """Azure logs the deletion and sets the ownership time of the data disk."""
        self.disk_owned_at = self.now.isoformat()
        self.extra_events.append(self.event("delete", resource=w.vm_id(), timestamp=self.now))

    def reason(self, error):
        self.assertIsNotNone(error, self.stdout)
        return deploy.reason_of(error)

    def command_index(self, *prefix, start=0):
        return self.index(lambda e: e[0] == "command" and tuple(e[1][:len(prefix)]) == prefix, start)

    def backups(self):
        return [c for c in self.commands() if c[0] == "backup.sh"]

    def final_argv(self):
        return ("backup.sh", "--reason", "final", "--stop-operation-id", KEY, "--target", w.TARGET, "--vm-id", w.vm_id())

    def assert_order(self, *positions):
        self.assertTrue(all(p >= 0 for p in positions), (positions, self.log))
        self.assertEqual(list(positions), sorted(positions), self.log)

    def written(self, short):
        return self.index(lambda e: e[0] == "write" and e[1] == short)

    def next_run(self):
        self.patch(mock.patch.dict(os.environ, GITHUB_RUN_ID="201"))
        self.now += timedelta(hours=1)

    @contextlib.contextmanager
    def losing(self, prefix, error=context.WorkflowError("azure-failed", "blob write")):
        """The vault refuses the receipts with this name prefix."""
        def write(target, account, container, name, data, *, identity=None):
            if name.split("/", 2)[2].startswith(prefix):
                raise error
            self.blob_write(target, account, container, name, data, identity=identity)
        with mock.patch.object(deploy.azure, "blob_write", write):
            yield

    def parked(self, age=timedelta(hours=2)):
        """A target parked by an earlier run: its final backup and park receipt with mint; no VM."""
        completed = w.NOW - age
        record = self.backup(completed, vm=w.vm_id())
        record.update(reason="final", stop_operation_id="100-1")
        self.records[record["backup_id"] + ".json"] = record
        self.records["park-100-1.json"] = {"target": w.TARGET, "vm_id": w.vm_id(), "vm_guid": w.GUID, "backup_id": record["backup_id"],
                                           "run_id": "100", "attempt": "1", "sha": w.NEW, "parked_at": (completed + timedelta(minutes=5)).isoformat()}
        self.vm_present, self.in_state, self.power = False, False, None
        self.destroy_inputs(record["backup_id"])
        return record

    def assert_no_protection_change(self):
        self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply")], self.log)
        self.assertEqual(self.written("destroy-auth-" + KEY + ".json"), -1)
        self.assertNotIn(("alert", "disk-unprotected", KEY), self.log)


class ParkTests(TeardownTestCase):
    def test_confirm_equals_resource_group(self):
        for mode in ("park", "destroy"):
            for name, value in (("missing", None), ("wrong", "rg-other"), ("case-changed", "RG-EXAMPLE"),
                                ("whitespace-padded", " rg-example "), ("trailing space", "rg-example ")):
                with self.subTest(mode=mode, confirm=name):
                    self.fresh()
                    if mode == "destroy":
                        self.destroy_inputs()
                    if value is None:
                        self.inputs.pop("confirm")
                    else:
                        self.inputs["confirm"] = value
                    error = self.run_teardown()
                    self.assertEqual((self.reason(error), error.guidance), ("invalid-input", "confirm"))
                    self.assertFalse([e for e in self.log if e[0] in ("start", "tags", "command", "apply", "write", "read", "list")], self.log)

    def test_cost_guard_park_inputs_pass(self):
        self.write_event()
        bodies = []
        with mock.patch.object(context, "github", lambda path, method="GET", body=None, **kwargs: bodies.append((path, method, body))):
            ops.park_dispatch(w.TARGET)
        self.assertEqual(len(bodies), 1)
        self.assertTrue(bodies[0][0].endswith("/actions/workflows/ph-teardown.yml/dispatches"))
        self.inputs = bodies[0][2]["inputs"]
        self.assertNotIn("confirm_destroy", self.inputs)
        self.assertNotIn("backup_receipt", self.inputs)
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertIn("parked: demo", self.stdout)

    def test_park_final_backup_when_initialized(self):
        for initial in ("running", "deallocated"):
            with self.subTest(initial=initial):
                self.fresh()
                self.power = initial
                self.services_stopped = initial == "deallocated"  # as its last pre-stop backup left them
                self.assertIsNone(self.run_teardown(), self.stdout)
                maintenance = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1])
                status = self.command_index("sfctl", "status")
                backup = self.command_index(*self.final_argv())
                record = self.records[[n for n in self.records if n.startswith("park-")][0]]
                receipt = self.index(lambda e: e == ("read", record["backup_id"] + ".json"))
                stop = self.index(lambda e: e == ("deallocate",))
                plan = self.index(lambda e: e[0] == "tf-plan" and e[2] == "park")
                pending = self.written("park-pending-" + KEY + ".json")
                apply = self.index(lambda e: e[0] == "apply" and e[-1] == "park")
                absent = self.index(lambda e: e == ("vm_show",), apply)
                state = self.index(lambda e: e == ("state-list", "stack"), apply)
                disks = self.index(lambda e: e == ("disk-list",), apply)
                written = self.written("park-" + KEY + ".json")
                positions = [maintenance, status, backup, receipt, stop, plan, pending, apply, absent, state, disks, written]
                if initial == "deallocated":
                    positions.insert(1, self.index(lambda e: e == ("start",)))
                self.assert_order(*positions)
                self.assertEqual(len(self.backups()), 1)
                self.assertFalse([a for a in self.addresses() if a.startswith(teardown.PARK_DELETES)])
                self.assertIn(teardown.DATA_DISK, self.addresses())
                self.assertFalse(self.vm_present)
                self.assertEqual(record["backup_id"], self.kit["last-backup"]["backup_id"])
                self.assertEqual((record["vm_id"], record["vm_guid"], record["run_id"], record["attempt"]), (w.vm_id(), w.GUID, w.RUN, w.ATTEMPT))
                blob = self.kit["last-backup"]["blob"]
                self.assertIn("parked: demo; the data disk is retained and protected; restore with ph-restore phase=rebuild target=demo, "
                              "then phase=restore target=demo blob=" + blob, self.stdout)
                self.assertNotIn("stop-outstanding", self.alert_kinds())
                self.assertEqual(self.log.count(("deallocate",)), 1)

    def test_a_second_park_starts_the_services_on_a_running_vm(self):
        self.power, self.services_stopped = "deallocated", True
        self.failing.add("start-services-transport")
        self.assertEqual(self.reason(self.run_teardown()), "final-backup-failed")
        self.assertEqual((self.power, self.services_stopped), ("running", True))
        self.failing.clear()
        with mock.patch.dict(os.environ, GITHUB_RUN_ID="201"):
            self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertFalse(self.vm_present)

    def test_park_skips_backup_when_uninitialized(self):
        uninitialized = {"last-op": None, "last-backup": None, "service-op": None}
        for name in ("well-formed status, no backup since timeCreated", "status fails, agent current null"):
            with self.subTest(name):
                self.fresh()
                self.kit, self.power = dict(uninitialized), "deallocated"
                if name.startswith("status fails"):
                    self.status_mode, self.agent_current = "fail", None
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertEqual(self.index(lambda e: e[0] == "command" and e[1][:2] == ("sfctl", "start-services")), -1)
                self.assertEqual(self.backups(), [])
                self.assertIn("final backup skipped: host uninitialized", self.stdout)
                self.assertIsNone(self.records["park-" + KEY + ".json"]["backup_id"])
        for name, mode, present in (("status non-zero, agent current set", "fail", True), ("status malformed, agent current set", "malformed", True),
                                    ("status fails, agent unreadable", "fail", False)):
            with self.subTest(name):
                self.fresh()
                self.kit = dict(uninitialized)
                self.status_mode, self.agent_present = mode, present
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "host-status-unavailable")
                self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply")])
                self.assertEqual(self.backups(), [])

    def test_park_failed_backup_deletes_nothing(self):
        for initial in ("running", "deallocated"):
            with self.subTest(initial=initial):
                self.fresh()
                self.power = initial
                self.failing.add("backup")
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "final-backup-failed")
                self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply")])
                self.assertIn("teardown-failed", self.alert_kinds())
                self.assertEqual(len(self.backups()), 1)
                self.assertNotIn(("deallocate",), self.log)
                self.assertTrue(self.vm_present)

    def test_park_plan_inspection(self):
        deletes = teardown.inspect_park(self.teardown_plan("park"))
        for prefix in teardown.PARK_DELETES:
            self.assertTrue([a for a in deletes if a.startswith(prefix)], prefix)
        self.assertIn(rw.VNET, deletes)
        self.assertTrue(rw.VNET.startswith("module.host.module.network[0]."))

        def disk(data):
            data["resource_changes"] = [c for c in data["resource_changes"] if c["address"] != teardown.DATA_DISK] + [
                self.change(teardown.DATA_DISK, ["delete"])]

        def create(data):
            data["resource_changes"].append(self.change(rw.PIP, ["create"]) | {"address": rw.PIP + "[1]"})

        def unlisted(data):
            data["resource_changes"] = [c for c in data["resource_changes"] if c["address"] != rw.TIME] + [self.change(rw.TIME, ["delete"])]

        def no_vm(data):
            data["resource_changes"] = [c for c in data["resource_changes"] if c["address"] != w.VM_ADDRESS]

        def no_ip(data):
            data["resource_changes"] = [c for c in data["resource_changes"] if c["address"] != rw.PIP]
        for name, edit in (("deletes the data disk", disk), ("has a create", create), ("touches an unlisted address", unlisted),
                           ("has no VM delete", no_vm), ("has no public-IP delete", no_ip)):
            with self.subTest(name):
                data = self.teardown_plan("park")
                edit(data)
                with self.assertRaises(context.WorkflowError) as failure:
                    teardown.inspect_park(data)
                self.assertEqual(deploy.reason_of(failure.exception), "park-plan-unexpected")
                self.fresh()
                self.park_edit = edit
                error = self.run_teardown()
                # plan-guard refuses the protected data-disk delete before the inspection can.
                self.assertEqual(self.reason(error), "plan-refused" if edit is disk else "park-plan-unexpected")
                self.assertFalse([e for e in self.log if e[0] == "apply"])
                self.assertNotIn("parked: demo", self.stdout)

    def test_park_custom_data_reuses_stored_invariants(self):
        # A rebuilt VM has no step-3 receipt and its azapi state never carries custom_data; a job-SHA render after a
        # release would differ from the stored invariants input and make the park plan update that resource.
        stored = "c3RvcmVkLWJvb3RzdHJhcA=="
        hs = w.host_state
        with mock.patch.object(deploy, "step3_receipt", return_value=None), \
                mock.patch.object(terraform, "_speculative_render", return_value="cmVuZGVyZWQtYXQtam9iLXNoYQ==") as render:
            for guid, state in ((w.NEW_GUID, hs.state(hs.vm(stored), hs.invariants(stored))), (None, hs.state(hs.invariants(stored)))):
                self.assertEqual(teardown.custom_data_bytes(w.TARGET, guid, "host", {}, state), (stored, "host invariants"))
            for state in (hs.state(hs.vm(stored)), hs.state(hs.vm("other"), hs.invariants(stored))):
                with self.assertRaises(context.WorkflowError) as failure:
                    teardown.custom_data_bytes(w.TARGET, w.NEW_GUID, "host", {}, state)
                self.assertEqual(deploy.reason_of(failure.exception), "park-custom-data-unavailable")
            render.assert_not_called()  # a render would be a guess about a VM that exists
            self.assertEqual(teardown.custom_data_bytes(w.TARGET, None, "host", {}, hs.state()),
                             ("cmVuZGVyZWQtYXQtam9iLXNoYQ==", "job-SHA render"))

    def test_park_failure_after_backup_deallocates(self):
        self.failing.add("park-apply")
        error = self.run_teardown()
        self.assertEqual(self.reason(error), "terraform-failed")
        self.assertEqual(len(self.backups()), 1)
        backup = self.command_index(*self.final_argv())
        dealloc = self.index(lambda e: e == ("deallocate",))
        self.assert_order(backup, dealloc)
        self.assertFalse([e for e in self.log[dealloc:] if e[0] == "command" and e[1][0] == "backup.sh"])
        self.assertIn("teardown-failed", self.alert_kinds())
        self.assertNotIn("parked:", self.stdout)
        self.assertNotIn("park-" + KEY + ".json", self.records)


    def test_park_rechecks(self):
        """6.6: park takes no destroy inputs; the VM identity before the plan and the state after the apply (rule 18)."""
        for name, value in (("confirm_destroy", "DESTROY demo"), ("backup_receipt", "1" * 32)):
            with self.subTest("park with " + name):
                self.fresh()
                self.inputs[name] = value
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "invalid-input")
                self.assertFalse([e for e in self.log if e[0] in ("start", "tags", "command", "tf-plan", "apply", "write", "vm_show")], self.log)
        with self.subTest("vmId changed after prepare"):
            self.fresh()
            self.hooks["backup"] = lambda: self.vm.update(vmId=w.NEW_GUID)
            error = self.run_teardown()
            self.assertEqual(self.reason(error), "VM identity changed")
            self.assertNotIn(("deallocate",), self.log)  # issue 90: the final backup is not this VM's
            self.assertIn("power left as is: this VM is not the one of the final backup", self.stdout)
            self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply")], self.log)
            self.assertNotIn("park-" + KEY + ".json", self.records)
        with self.subTest("a public IP left in state after the apply"):
            self.fresh()
            self.hooks["apply-park"] = lambda: self.extra_addresses.append(rw.PIP)
            error = self.run_teardown()
            self.assertEqual(self.reason(error), "park state unexpected")
            self.assertNotIn("park-" + KEY + ".json", self.records)
            self.assertNotIn("parked: demo", self.stdout)

    def lose_the_park_receipt(self):
        """The park apply deletes the VM, Azure frees the disk, and the vault then refuses the receipt."""
        self.hooks["apply-park"] = self.azure_deletes_the_vm
        with self.losing("park-2"):
            self.assertEqual(self.reason(self.run_teardown()), "park-receipt-failed")
        self.hooks.clear()
        self.assertFalse(self.vm_present)
        self.assertIn("dispatch mode=park again after 30 minutes", self.stdout)
        self.assertNotIn("park-" + KEY + ".json", self.records)
        self.next_run()
        self.log.clear()

    def test_a_retry_completes_a_lost_park_receipt(self):
        """Issue 90: a destroy accepts the receipt that the retry makes from the pending record."""
        self.lose_the_park_receipt()
        pending = self.records["park-pending-" + KEY + ".json"]
        self.assertIsNone(self.run_teardown(), self.stdout)
        record = self.records["park-201-1.json"]
        self.assertEqual({key: record[key] for key in ("vm_id", "vm_guid", "backup_id", "pending")},
                         {"vm_id": w.vm_id(), "vm_guid": w.GUID, "backup_id": self.kit["last-backup"]["backup_id"], "pending": KEY})
        self.assertEqual(pending["backup_id"], record["backup_id"])
        self.assertIn("park receipt completed from the record of the interrupted park: final backup " + record["backup_id"], self.stdout)
        self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply", "start", "deallocate", "command")], self.log)
        with self.subTest("a third park writes nothing"):
            self.log.clear()
            with mock.patch.dict(os.environ, GITHUB_RUN_ID="202"):
                self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertFalse([e for e in self.log if e[0] == "write"], self.log)
        self.destroy_inputs(record["backup_id"])
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertFalse(self.data_disk_present)

    def test_a_retry_never_invents_a_park_receipt(self):
        """Issue 90: the pending record proves nothing once the disk may have been used after it."""
        incomplete, pending = "park-receipt-incomplete", "park-pending-" + KEY + ".json"

        def event(operation, **changes):
            return lambda: self.extra_events.append(dict(self.event(operation, timestamp=self.now - timedelta(minutes=50)), **changes))
        cases = {
            "an address that no record names": (lambda: (self.extra_addresses.append(rw.PIP), self.records.pop(pending)), "park state unexpected"),
            "a second disk": (lambda: self.patch(mock.patch.object(deploy.azure, "az", lambda *a, **k: (
                self.az(*a, **k) + ([{"id": "other"}] if a[:2] == ("disk", "list") else [])))),
                              "the resource group must hold only the data disk"),
            "a VM created since": (event("write"), incomplete),
            "another VM created since": (event("write", resourceId=w.vm_id("other")), incomplete),
            "a VM whose creation failed": (event("write", status={"value": "Failed"}), incomplete),
            "a VM started since": (event("start/action"), incomplete),
            "a VM restarted since": (event("restart/action"), incomplete),
            "an unreadable log": (lambda: self.patch(mock.patch.object(
                deploy.azure, "activity_log", side_effect=context.WorkflowError("recipient-unproven", "activity-log-unavailable"))), incomplete),
            "a disk used while the log may be late": (lambda: setattr(self, "disk_owned_at", (self.now - timedelta(minutes=29)).isoformat()),
                                                     incomplete),
            "a disk that a VM of another resource group used": (lambda: (
                setattr(self, "now", self.now + timedelta(hours=2)),
                setattr(self, "disk_owned_at", (self.now - timedelta(hours=1)).isoformat())), incomplete),
            "a disk that such a VM used minutes after the deletion": (lambda: setattr(
                self, "disk_owned_at", (self.now - timedelta(minutes=40)).isoformat()), incomplete),
            "no deletion in the log": (lambda: self.extra_events.clear(), incomplete),
            "a deletion that failed": (lambda: self.extra_events[0].update(status={"value": "Failed"}), incomplete),
            "only the deletion of another VM": (lambda: self.extra_events[0].update(resourceId=w.vm_id("other")), incomplete),
            "no ownership time": (lambda: setattr(self, "disk_owned_at", None), incomplete),
            "a record older than the log": (lambda: setattr(self, "now", self.now + timedelta(days=89)), incomplete),
            "a record of another target": (lambda: self.records[pending].update(target="other"), incomplete),
            "a record of another disk": (lambda: self.records[pending].update(disk="other"), incomplete),
            "a record without its VM": (lambda: self.records[pending].pop("vm_guid"), incomplete),
            "a record without never_used": (lambda: self.records[pending].pop("never_used"), incomplete),
            "a malformed backup ID": (lambda: self.records[pending].update(backup_id="x"), incomplete),
        }
        for name, (change, expected) in cases.items():
            with self.subTest(name):
                self.fresh()
                self.lose_the_park_receipt()
                change()
                self.assertEqual(self.reason(self.run_teardown()), expected, self.stdout)
                self.assertFalse([e for e in self.log if e[0] in ("write", "tf-plan", "apply")], self.log)
                self.assertIn("teardown-failed", self.alert_kinds())
                self.destroy_inputs(self.kit["last-backup"]["backup_id"])
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-invalid", self.stdout)
                self.assert_no_protection_change()

    def test_a_retry_after_the_vm_was_deleted_later(self):
        """The park apply failed, and the stopped VM was deleted two hours later: the log explains the ownership time."""
        self.lose_the_park_receipt()
        self.now += timedelta(hours=2)
        deleted = self.now - timedelta(hours=1)
        self.extra_events.append(self.event("delete", resource=w.vm_id(), timestamp=deleted))
        self.disk_owned_at = (deleted + timedelta(minutes=2)).isoformat()
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertIn("park-201-1.json", self.records)

    def interrupt_the_park(self, *left):
        """Azure deletes the VM, and the park apply then stops with these addresses still in state."""
        def partial():
            self.azure_deletes_the_vm()
            self.vm_present, self.in_state, self.power, self.leftovers = False, False, None, list(left)
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        self.hooks["apply-park"] = partial
        self.assertEqual(self.reason(self.run_teardown()), "terraform-failed")
        self.hooks.clear()
        self.assertNotIn("park-" + KEY + ".json", self.records)
        self.next_run()
        self.log.clear()

    def test_a_retry_finishes_a_park_that_stopped_after_the_vm_was_deleted(self):
        """Issue 196: the retry deletes the rest and writes the receipt that a destroy needs."""
        rest = (rw.NIC, rw.NSG, rw.VNET, rw.PIP)
        for left in (*((address,) for address in rest), rest):
            with self.subTest(left=left):
                self.fresh()
                os.environ["GITHUB_RUN_ID"] = w.RUN
                self.interrupt_the_park(*left)
                pending = self.records["park-pending-" + KEY + ".json"]
                self.assertEqual(set(pending["deletes"]), {w.VM_ADDRESS, *rest})
                with mock.patch.object(terraform, "host_plan", side_effect=terraform.host_plan) as planned:
                    self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertEqual([call.kwargs["override_replace"] for call in planned.call_args_list], [False])
                self.assertIn("interrupted park finished: " + str(len(left)) + " deletes", self.stdout)
                self.assert_order(self.index(lambda e: e[0] == "tf-plan" and e[2:5] == ("finish", False, True)),
                                  self.index(lambda e: e[0] == "apply" and e[-1] == "finish"), self.written("park-201-1.json"))
                self.assertEqual([e[-1] for e in self.log if e[0] == "apply"], ["finish"])
                self.assertFalse([e for e in self.log if e[0] in ("start", "deallocate", "command", "tags")], self.log)
                self.assertFalse([a for a in self.addresses() if a.startswith(teardown.PARK_DELETES)])
                self.assertTrue(self.data_disk_present)
                record = self.records["park-201-1.json"]
                self.assertEqual({key: record[key] for key in ("vm_id", "vm_guid", "backup_id", "pending")},
                                 {"vm_id": w.vm_id(), "vm_guid": w.GUID, "backup_id": pending["backup_id"], "pending": KEY})
        self.destroy_inputs(record["backup_id"])
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertFalse(self.data_disk_present)
        with self.subTest("the run was cut off before it saved the state: Azure has nothing left to delete"):
            self.fresh()
            os.environ["GITHUB_RUN_ID"] = w.RUN
            self.interrupt_the_park(w.VM_ADDRESS, *rest)
            self.park_edit = lambda data: data.update(resource_changes=[c for c in data["resource_changes"] if c["change"]["actions"] == ["no-op"]])
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertIn("interrupted park finished: 0 deletes", self.stdout)
            self.assertIn("park-201-1.json", self.records)
        with self.subTest("a first install that never held data"):
            self.fresh()
            os.environ["GITHUB_RUN_ID"] = w.RUN
            self.kit = {"last-op": None, "last-backup": None, "service-op": None}
            self.interrupt_the_park(rw.PIP)
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertIsNone(self.records["park-201-1.json"]["backup_id"])

    def test_a_retry_deletes_only_what_the_interrupted_park_planned(self):
        """Issue 196: without that proof the retry deletes nothing and writes no receipt."""
        pending, incomplete, unexpected = "park-pending-" + KEY + ".json", "park-receipt-incomplete", "park-plan-unexpected"

        def record(**changes):
            return lambda: self.records[pending].update(changes)

        def plan(*args, **kwargs):
            return lambda: setattr(self, "park_edit", lambda data: data["resource_changes"].append(self.change(*args, **kwargs)))

        def without(data):
            data["resource_changes"] = [c for c in data["resource_changes"] if c["address"] != teardown.DATA_DISK]
        cases = {
            "no pending record": (lambda: self.records.pop(pending), "park state unexpected"),
            "a pending record that has its receipt": (lambda: self.records.update(
                {"park-" + KEY + ".json": dict(self.records[pending], parked_at=self.now.isoformat())}), "park state unexpected"),
            "a pending record of another target": (record(target="other"), incomplete),
            "a pending record of another disk": (record(disk="other"), incomplete),
            "a pending record of another VM": (record(vm_id=w.vm_id("other")), incomplete),
            "a pending record of an older release": (lambda: self.records[pending].pop("deletes"), unexpected),
            "a malformed list of deletes": (record(deletes=[rw.PIP]), unexpected),
            "another resource at the same address": (lambda: self.records[pending]["deletes"].update({rw.PIP: "other"}), unexpected),
            "an unknown disk in the resource group": (lambda: self.patch(mock.patch.object(deploy.azure, "az", lambda *a, **k: (
                self.az(*a, **k) + ([{"id": "other"}] if a[:2] == ("disk", "list") else [])))), "park state unexpected"),
            "a VM started since": (lambda: self.extra_events.append(self.event("start/action", timestamp=self.now - timedelta(minutes=50))),
                                   incomplete),
            "a log that may be late": (lambda: setattr(self, "disk_owned_at", (self.now - timedelta(minutes=29)).isoformat()), incomplete),
            "a plan that deletes an unknown network": (plan(rw.VNET + "[1]", ["delete"], before={"id": "other"}), unexpected),
            "a plan that creates a public IP": (plan(rw.PIP + "[1]", ["create"], before={}), unexpected),
            "a plan that creates a VM": (plan(w.VM_ADDRESS, ["create"]), unexpected),
            "a plan that deletes a VM": (plan(w.VM_ADDRESS, ["delete"]), "plan-refused"),
            "a plan that updates something else": (plan(rw.TIME, ["update"]), unexpected),
            "a plan that deletes something else": (plan(rw.TIME, ["delete"]), unexpected),
            "a plan that deletes the data disk": (plan(teardown.DATA_DISK, ["delete"]), "plan-refused"),
            "a plan without the data disk": (lambda: setattr(self, "park_edit", without), unexpected),
        }
        for name, (change, expected) in cases.items():
            with self.subTest(name):
                self.fresh()
                os.environ["GITHUB_RUN_ID"] = w.RUN
                self.interrupt_the_park(rw.VNET, rw.PIP)
                change()
                self.assertEqual(self.reason(self.run_teardown()), expected, self.stdout)
                self.assertFalse([e for e in self.log if e[0] in ("write", "apply", "start", "deallocate")], self.log)
                self.assertIn("teardown-failed", self.alert_kinds())
                self.assertEqual(self.leftovers, [rw.VNET, rw.PIP])
                self.assertTrue(self.data_disk_present)

    def test_a_retry_that_is_interrupted_too_is_dispatched_again(self):
        """Issue 196: the record of the first run still names what is left; the second run writes none."""
        self.interrupt_the_park(rw.NSG, rw.VNET, rw.PIP)

        def partial():
            self.leftovers = [rw.PIP]
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        self.hooks["apply-finish"] = partial
        self.assertEqual(self.reason(self.run_teardown()), "terraform-failed")
        self.assertFalse([e for e in self.log if e[0] == "write"], self.log)
        self.hooks.clear()
        with mock.patch.dict(os.environ, GITHUB_RUN_ID="202"):
            self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertIn("interrupted park finished: 1 deletes", self.stdout)
        self.assertEqual(self.records["park-202-1.json"]["pending"], KEY)

    def test_park_records_its_intent_before_the_apply(self):
        with self.losing("park-pending-"):
            self.assertEqual(self.reason(self.run_teardown()), "park-record-failed")
        self.assertFalse([e for e in self.log if e[0] == "apply"], self.log)
        self.assertTrue(self.vm_present)
        self.assertFalse([name for name in self.records if name.startswith("park-")])

    def test_disk_ids_are_compared_without_letter_case(self):
        with mock.patch.object(deploy.azure, "az", return_value=[{"id": rw.DISK_ID.upper()}]):
            self.assertEqual(teardown.disks(w.TARGET), [rw.DISK_ID.lower()])

    def test_final_backup_identity(self):
        """6.6 step 3: the last-backup record names this VM and equals the mint-read kit receipt."""
        other = w.vm_id("other")

        def record_other_vm(record, stored):
            record["vm_id"] = stored["vm_id"] = other

        def receipt_other_backup(record, stored):
            stored["backup_id"] = "2" * 32

        def receipt_other_vm(record, stored):
            stored["vm_id"] = other
        for mode in ("park", "destroy"):
            for name, edit in (("last-backup and its receipt name another VM", record_other_vm),
                               ("the kit receipt has another backup_id", receipt_other_backup),
                               ("the kit receipt names another VM", receipt_other_vm)):
                with self.subTest(mode=mode, case=name):
                    self.fresh()
                    if mode == "destroy":
                        self.destroy_inputs()
                    self.record_edit = edit
                    error = self.run_teardown()
                    self.assertEqual(self.reason(error), "final-backup-failed")
                    self.assertEqual(len(self.backups()), 1)
                    self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply")], self.log)
                    self.assertEqual(self.written("destroy-auth-" + KEY + ".json"), -1)
                    self.assertFalse([n for n in self.records if n.startswith("park-")])
                    self.assertTrue(self.vm_present)


class DestroyTests(TeardownTestCase):
    def test_destroy_requires_typed_confirmation(self):
        for value in ("", "destroy demo", "DESTROY  demo", "DESTROY other", "DESTROY *", "DESTROY demo\n"):
            with self.subTest(value=value):
                self.fresh()
                self.destroy_inputs()
                self.inputs["confirm_destroy"] = value
                error = self.run_teardown()
                self.assertEqual((self.reason(error), error.guidance), ("invalid-input", "confirm_destroy"))
                self.assertFalse([e for e in self.log if e[0] in ("read", "list", "start", "tags", "command", "write")], self.log)

    def test_destroy_requires_fresh_verified_receipt(self):
        cases = {
            "older than 24 h": (lambda: self.parked(age=timedelta(hours=25)), "backup-receipt-invalid"),
            "hash mismatch": (lambda: (self.parked(), setattr(self, "ciphertext", rw.CIPHERTEXT[:-2] + b"A\n")), "backup-hash-mismatch"),
            "size mismatch": (lambda: (self.parked(), setattr(self, "blob_size", 5)), "backup-hash-mismatch"),
            "version mismatch": (lambda: (self.parked(), setattr(self, "blob_version", "2026-01-01T00:00:00Z")), "backup-hash-mismatch"),
            "recipient_fp mismatch": (lambda: (self.parked(), setattr(self, "blob_fp", "d" * 64)), "backup-hash-mismatch"),
            "target mismatch": (lambda: (self.destroy_inputs(), setattr(self, "receipt_edit", lambda r: r.update(target="other"))), "backup-receipt-invalid"),
            "VM mismatch": (lambda: (self.parked(), self.records["park-100-1.json"].update(vm_id=w.vm_id("other"))), "backup-receipt-invalid"),
            "reason not final": (lambda: self.parked().update(reason="nightly"), "backup-receipt-invalid"),
            "canary": (lambda: self.parked().update(reason="canary"), "backup-receipt-invalid"),
            "missing field": (lambda: self.parked().pop("version"), "backup-receipt-invalid"),
            "parked target without backup_receipt": (lambda: (self.parked(), self.destroy_inputs("")), "backup-receipt-required"),
            "backup_receipt while a VM runs": (lambda: self.destroy_inputs(self.kit["last-backup"]["backup_id"]), "backup-receipt-invalid"),
            "VM started after the receipt's backup": (lambda: (self.parked(), setattr(self, "vm_present", True), setattr(self, "in_state", True),
                                                               setattr(self, "power", "running")), "backup-receipt-invalid"),
            "not the newest park's backup_id": (lambda: (self.parked(), self.records.update({"park-150-1.json": dict(
                self.records["park-100-1.json"], backup_id="2" * 32, run_id="150", parked_at=w.NOW.isoformat())})), "backup-receipt-invalid"),
            "a backup from before a later rebuild and park": (lambda: (self.parked(), self.records.update({"park-150-1.json": dict(
                self.records["park-100-1.json"], backup_id=None, run_id="150", parked_at=w.NOW.isoformat())})), "backup-receipt-invalid"),
            "live VM uninitialized": (lambda: (self.destroy_inputs(), self.kit.update({"last-backup": None, "last-op": None})), "backup-receipt-required"),
            "live VM status unreadable": (lambda: (self.destroy_inputs(), setattr(self, "status_mode", "fail")), "backup-receipt-required"),
            "the newest park receipt names another target": (lambda: (self.parked(), self.records["park-100-1.json"].update(target="other")),
                                                             "backup-receipt-invalid"),
            "the park's backup completed after parked_at": (lambda: (self.parked(), self.records["park-100-1.json"].update(
                parked_at=(w.NOW - timedelta(hours=3)).isoformat())), "backup-receipt-invalid"),
            "the live VM's final backup completed before its timeCreated": (lambda: (
                self.destroy_inputs(), self.vm.update(timeCreated=(w.NOW - timedelta(minutes=30)).isoformat()),
                self.kit.update({"last-backup": self.backup(w.NOW - timedelta(minutes=10), vm=w.vm_id())}),
                setattr(self, "receipt_edit", lambda r: r.update(completed_at=(w.NOW - timedelta(minutes=45)).isoformat()))),
                "backup-receipt-invalid"),
        }
        for name, (change, expected) in cases.items():
            with self.subTest(name):
                self.fresh()
                change()
                error = self.run_teardown()
                self.assertEqual(self.reason(error), expected, self.stdout)
                self.assert_no_protection_change()
        real = teardown.RENDER.authorize
        for name in ("live VM", "parked"):
            with self.subTest("writers_stopped evidence", path=name):
                self.fresh()
                if name == "parked":
                    self.parked()
                else:
                    self.destroy_inputs()

                def spy(receipt, target, run_id, now=None):
                    self.log.append(("authorize", receipt["backup"]["writers_stopped"]))
                    return real(receipt, target, run_id, now)
                self.patch(mock.patch.object(teardown.RENDER, "authorize", spy))
                self.assertIsNone(self.run_teardown(), self.stdout)
                authorize = self.index(lambda e: e == ("authorize", True))
                if name == "live VM":
                    self.assert_order(self.command_index(*self.final_argv()), self.index(lambda e: e == ("deallocate",)),
                                      self.index(lambda e: e == ("power_state",), self.index(lambda e: e == ("deallocate",))), authorize)
                else:
                    self.assert_order(self.index(lambda e: e == ("read", "park-100-1.json")), authorize)
                    self.assertEqual(self.backups(), [])

    def test_preparatory_apply_shows_zero_deletes(self):
        for name, address, actions in (("a delete", rw.NSG, ["delete"]), ("a create", rw.NSG, ["create"]),
                                       ("a replace", rw.NSG, ["delete", "create"]),
                                       ("an update outside PREPARATORY_UPDATES (the data disk)", teardown.DATA_DISK, ["update"])):
            with self.subTest(name):
                self.fresh()
                self.destroy_inputs()
                change = self.change(address, actions)
                if "create" in actions:
                    change["change"]["after"] = {"type": rw.NETWORK_TYPES[rw.NSG]}
                self.prep_changes = [change]
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "preparatory-plan-deletes")
                self.assertFalse([e for e in self.log if e[0] == "apply" and e[1] == "host"])
                self.assertFalse([e for e in self.log if e[0] == "tf-plan" and e[1] == "stack"])
                self.assertTrue(self.data_disk_present)
                self.assertTrue(self.resolved("disk-unprotected"))
        with self.subTest("an update at PREPARATORY_UPDATES is accepted"):
            self.fresh()
            self.destroy_inputs()
            self.prep_changes = [self.change(rw.INVARIANTS, ["update"])]
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertIn(MANIFEST, self.stdout.splitlines())

    def test_destroy_window_rechecks(self):
        """Rule 18 inside the window: freshness before each plan (steps 6 and 7), VM identity, the step-4 disk ID."""
        def late():
            self.now += timedelta(hours=25)

        def other_disk(data):
            for entry in data["resource_changes"]:
                if entry["address"] == teardown.DATA_DISK:
                    entry["change"]["before"] = {"id": rw.DISK_ID + "-other"}
        cases = (("backup turns 24 h old before the preparatory plan", "init", late, None, "backup-receipt-invalid", False),
                 ("backup turns 24 h old before the destroy plan", "apply-prep", late, None, "backup-receipt-invalid", True),
                 ("VM identity changed after the authorization", "init", lambda: self.vm.update(vmId=w.NEW_GUID), None,
                  "VM identity changed", False),
                 ("the destroy plan deletes another data disk ID", None, None, other_disk, "destroy-plan-unexpected", True))
        for name, hook, action, edit, expected, applied in cases:
            with self.subTest(name):
                self.fresh()
                self.destroy_inputs()
                if hook:
                    self.hooks[hook] = action
                self.destroy_edit = edit
                error = self.run_teardown()
                self.assertEqual(self.reason(error), expected, self.stdout)
                self.assertGreaterEqual(self.written("destroy-auth-" + KEY + ".json"), 0)
                self.assertFalse([e for e in self.log if e[0] == "apply" and e[-1] == "destroy"], self.log)
                self.assertEqual(bool([e for e in self.log if e[0] == "apply" and e[-1] == "prep"]), applied, self.log)
                if expected != "destroy-plan-unexpected":
                    self.assertFalse([e for e in self.log if e[:3] == ("tf-plan", "rendered", "destroy")], self.log)
                if not applied:
                    self.assertFalse([e for e in self.log if e[:3] == ("tf-plan", "rendered", "prep")], self.log)
                text = self.alerts[("teardown-failed", w.TARGET, KEY)]["text"]
                self.assertEqual(text, "destroy interrupted; protection restored" if applied else
                                 "destroy stopped before any change; protection unchanged")
                self.assertIn(("resolve", "disk-unprotected", KEY), self.log)
                self.assertTrue(self.data_disk_present)
                self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)

    def test_destroy_freshness_rechecked_before_each_apply(self):
        """Rule 18: the 24 h freshness is re-checked after each plan, immediately before its apply."""
        def late():
            self.now += timedelta(hours=25)
        for hook, applied in (("plan-prep", False), ("plan-destroy", True)):
            with self.subTest(hook):
                self.fresh()
                self.destroy_inputs()
                self.hooks[hook] = late
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "backup-receipt-invalid", self.stdout)
                self.assertFalse([e for e in self.log if e[0] == "apply" and e[-1] == "destroy"], self.log)
                self.assertEqual(bool([e for e in self.log if e[0] == "apply" and e[-1] == "prep"]), applied, self.log)
                text = self.alerts[("teardown-failed", w.TARGET, KEY)]["text"]
                self.assertEqual(text, "destroy interrupted; protection restored" if applied else
                                 "destroy stopped before any change; protection unchanged")
                self.assertTrue(self.data_disk_present)
                self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)

    def test_the_preparatory_apply_keeps_the_live_size(self):
        self.destroy_inputs()
        self.host_values["allowed_vm_sizes"] = ["Standard_B2as_v2", "Standard_B4as_v2"]
        self.vm["vm_size"] = "Standard_B4as_v2"
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertEqual(self.planned_sizes[0], "Standard_B4as_v2")
        self.assertNotIn("Standard_B2as_v2", self.planned_sizes)

    def test_without_the_marker_nothing_is_deleted_and_the_message_says_that_the_vm_is_off(self):
        def alert(kind, *args, **kwargs):
            if kind == "disk-unprotected":
                raise RuntimeError("example private text")
            self.alert(kind, *args, **kwargs)
        self.destroy_inputs()
        with mock.patch.object(deploy.alerts, "open_or_update", alert):
            error = self.run_teardown()
        self.assertEqual(self.reason(error), "urgent-marker-unavailable")
        self.assertIn("Nothing was deleted, but the VM, if there still is one, is off", str(error))
        self.assertEqual((self.vm_present, self.power), (True, "deallocated"))
        self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply")], self.log)

    def test_destroy_order(self):
        for initial in ("running", "deallocated"):
            with self.subTest(initial=initial):
                self.fresh()
                self.destroy_inputs()
                self.power = initial
                self.assertIsNone(self.run_teardown(), self.stdout)
                backup = self.command_index(*self.final_argv())
                dealloc = self.index(lambda e: e == ("deallocate",))
                auth = self.written("destroy-auth-" + KEY + ".json")
                marker = self.index(lambda e: e == ("alert", "disk-unprotected", KEY))
                init = self.index(lambda e: e[:2] == ("init", "rendered"))
                prep = self.index(lambda e: e[:3] == ("tf-plan", "rendered", "prep"))
                prep_apply = self.index(lambda e: e[0] == "apply" and e[-1] == "prep")
                plan = self.index(lambda e: e[:3] == ("tf-plan", "rendered", "destroy"))
                apply = self.index(lambda e: e[0] == "apply" and e[-1] == "destroy")
                tailnet = self.index(lambda e: e[0] == "apply" and e[1] == "tailnet", apply)
                removed = self.index(lambda e: e == ("state-list", "rendered"), tailnet)
                disks = self.index(lambda e: e == ("disk-list",), removed)
                resolved = self.index(lambda e: e == ("resolve", "disk-unprotected", KEY))
                receipt = self.written("destroy-" + KEY + ".json")
                self.assert_order(backup, dealloc, auth, marker, init, prep, prep_apply, plan, apply, tailnet, removed, disks, resolved, receipt)
                terraform_calls = [i for i, e in enumerate(self.log) if e[0] in ("tf-plan", "apply", "init")]
                self.assertLess(marker, terraform_calls[0])
                self.assertEqual(len([e for e in self.log if e == ("deallocate",)]), 1)
                self.assertNotIn("stop-outstanding", self.alert_kinds())
                destroying = [e for e in self.log if e[0] == "tf-plan" and e[3] is True]
                self.assertTrue(destroying)
                self.assertTrue(all(e[1] == "rendered" for e in destroying))
                self.assertFalse([e for e in self.log if e[0] == "tf-plan" and e[1] == "stack" and e[3]])
                self.assertIn(MANIFEST, self.stdout.splitlines())
                self.assertFalse(self.data_disk_present or self.vm_present)

    def test_interruption_reapplies_protection(self):
        for name, failure in (("failure after the preparatory apply", "destroy-plan"), ("destroy apply failure, disk present", "destroy-apply")):
            with self.subTest(name):
                self.fresh()
                self.destroy_inputs()
                self.failing.add(failure)
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "terraform-failed")
                protect = [e for e in self.log if e[0] == "tf-plan" and e[1] == "stack"]
                self.assertEqual([(e[2], e[3], e[4]) for e in protect], [("protect", False, False), ("protect", False, False)])
                self.assertTrue([e for e in self.log if e[0] == "apply" and e[-1] == "protect"])
                self.assertIn(("resolve", "disk-unprotected", KEY), self.log)
                self.assertIn(("teardown-failed", w.TARGET, KEY), self.alerts)
                self.assertIn("protection restored", self.alerts[("teardown-failed", w.TARGET, KEY)]["text"])
                self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)
                self.assertNotIn(MANIFEST, self.stdout)
                self.assertTrue(self.data_disk_present)
        for name, signal in (("SIGTERM during the destroy plan", SystemExit(143)), ("KeyboardInterrupt", KeyboardInterrupt())):
            with self.subTest(name):
                self.fresh()
                self.destroy_inputs()

                def interrupt(signal=signal):
                    self.log.append(("signal",))
                    raise signal
                self.hooks["plan-destroy"] = interrupt
                with self.assertRaises(type(signal)):
                    self.run_teardown()
                at = self.index(lambda e: e == ("signal",))
                self.assertLess(self.index(lambda e: e == ("alert", "disk-unprotected", KEY)), at)
                self.assertFalse([e for e in self.log[at:] if e[0] in ("tf-plan", "apply", "init", "state-list")], self.log[at:])
                self.assertNotIn(("resolve", "disk-unprotected", KEY), self.log)
                self.assertIn("NOTICE URGENT: the data disk of demo may be unprotected", self.stdout)
                self.assertNotIn("or already deleted", self.stdout)
                self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)
                self.assertNotIn(MANIFEST, self.stdout)
                self.assertIn("host-run-cancelled", self.alert_kinds())

    def test_cancel_after_the_destroy_apply_names_operator_steps(self):
        """Issue 90: the disk is gone, so the notice must not speak of a disk that a re-run could protect."""
        def cancel():
            raise SystemExit(143)
        self.destroy_inputs()
        self.hooks["apply-tailnet"] = cancel
        with self.assertRaises(SystemExit):
            self.run_teardown()
        self.assertFalse(self.data_disk_present)
        self.assertIn("destroy interrupted after the data disk was deleted", self.stdout)
        self.assertIn("receipts/demo/destroy-auth-" + KEY + ".json", self.stdout)
        self.assertNotIn("NOTICE URGENT", self.stdout)

    def test_cancel_during_the_destroy_apply_covers_both_states(self):
        """Azure may have deleted the disk before the apply returned, so the notice names the steps for both cases."""
        for gone in (True, False):
            with self.subTest(gone=gone):
                self.fresh()
                self.destroy_inputs()

                def cancel():
                    self.data_disk_present = not gone
                    raise SystemExit(143)
                self.hooks["apply-destroy"] = cancel
                with self.assertRaises(SystemExit):
                    self.run_teardown()
                notice = next(line for line in self.stdout.splitlines() if line.startswith("NOTICE URGENT"))
                self.assertIn("the data disk of demo may be unprotected, or already deleted", notice)
                self.assertIn(rw.DISK_ID, notice)
                self.assertIn("receipts/demo/destroy-auth-" + KEY + ".json", notice)
                self.assertNotIn(("resolve", "disk-unprotected", KEY), self.log)

    def test_lost_destroy_receipt_names_the_authorization(self):
        """Issue 90: the target is destroyed, and only this run can say so."""
        authorized = "receipts/demo/destroy-auth-" + KEY + ".json"
        for name, error in (("the write fails", context.WorkflowError("azure-failed", "blob write")), ("the run is cancelled", SystemExit(143))):
            with self.subTest(name):
                self.fresh()
                self.destroy_inputs()
                with self.losing("destroy-2", error):
                    if isinstance(error, SystemExit):
                        with self.assertRaises(SystemExit):
                            self.run_teardown()
                    else:
                        self.assertEqual(self.reason(self.run_teardown()), "destroy-record-failed")
                        text = self.alerts[("teardown-failed", w.TARGET, KEY)]["text"]
                        self.assertIn("demo is destroyed, but writing its destroy receipt failed or was cut off", text)
                        self.assertIn(authorized, text)
                self.assertFalse(self.data_disk_present)
                self.assertIn("Do not dispatch the destroy again", self.stdout)
                self.assertIn(MANIFEST.replace("receipts/demo/destroy-" + KEY + ".json", authorized), self.stdout.splitlines())
                self.assertNotIn(MANIFEST, self.stdout)
                self.assertIn("then run: " + TRUST, self.stdout.splitlines())
                self.assertNotIn("NOTICE URGENT", self.stdout)

    def test_a_failed_marker_resolution_never_hides_the_outcome(self):
        def deleted():
            self.vm_present, self.in_state, self.power, self.data_disk_present = False, False, None, False
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        for hook, action, expected in (("apply-destroy", deleted, "destroy interrupted after the data disk was deleted"),
                                       ("plan-destroy", None, "destroy interrupted; protection restored")):
            with self.subTest(hook):
                self.fresh()
                self.destroy_inputs()
                if action:
                    self.hooks[hook] = action
                else:
                    self.failing.add("destroy-plan")
                self.resolve_failures.add(("disk-unprotected", KEY))
                self.assertEqual(self.reason(self.run_teardown()), "terraform-failed")
                self.assertIn(expected, self.alerts[("teardown-failed", w.TARGET, KEY)]["text"])
                self.assertIn("disk-unprotected marker resolution failed", self.stdout)
                self.assertNotIn("NOTICE URGENT", self.stdout)

    def test_protection_restore_verifies_plans(self):
        """6.7 step 9: no create in the protect plan and a no-change re-plan, else the marker stays open."""
        def create(data):
            data["resource_changes"].append(self.change(rw.PIP, ["create"]) | {"address": rw.PIP + "[1]"})

        def update(data):
            data["resource_changes"].append(self.change(rw.INVARIANTS, ["update"]) | {"address": rw.INVARIANTS + "[1]"})
        for name, edits, applied in (("the protect plan has a create", [create], False),
                                     ("the re-plan still shows an update", [None, update], True)):
            with self.subTest(name):
                self.fresh()
                self.destroy_inputs()
                self.failing.add("destroy-plan")
                self.protect_edits = list(edits)
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "terraform-failed")
                self.assertEqual(bool([e for e in self.log if e[0] == "apply" and e[-1] == "protect"]), applied, self.log)
                marker = self.marker()
                self.assertEqual((marker["count"], marker["text"]), (2, teardown.URGENT.format(t="demo")))
                self.assertNotIn(("resolve", "disk-unprotected", KEY), self.log)
                self.assertIn("NOTICE URGENT: the data disk of demo may be unprotected", self.stdout)
                self.assertNotIn("protection restored", self.stdout + str(self.alerts))
                self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)

    def test_interruption_after_disk_deleted_names_operator_steps(self):
        """The data disk is gone: no protection to restore, and no workflow resumes the destroy, so the alert says so."""
        def deleted():
            self.vm_present, self.in_state, self.power, self.data_disk_present = False, False, None, False
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        for name, expected in (("the destroy apply fails after deleting the VM and the data disk", "terraform-failed"),
                               ("the tailnet cleanup fails after the destroy", "deploy-failed")):
            with self.subTest(name):
                self.fresh()
                self.destroy_inputs()
                if expected == "terraform-failed":
                    self.hooks["apply-destroy"] = deleted
                else:
                    self.failing.add("tailnet-apply")
                error = self.run_teardown()
                self.assertEqual(self.reason(error), expected, self.stdout)
                self.assertFalse([e for e in self.log if e[0] == "tf-plan" and e[1] == "stack"], self.log)
                self.assertIn(("resolve", "disk-unprotected", KEY), self.log)
                text = self.alerts[("teardown-failed", w.TARGET, KEY)]["text"]
                self.assertNotIn("finish with an approved ph-teardown", text)
                self.assertTrue(text.startswith("destroy interrupted after the data disk was deleted; no workflow can resume it"), text)
                self.assertIn("remove the remaining host resources of demo and the tailnet device of its deleted VM (vmId " + w.GUID + ") by hand", text)
                self.assertIn("receipts/demo/destroy-auth-" + KEY + ".json", text)
                self.assertIn(text, self.stdout)
                self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)
                self.assertNotIn(MANIFEST, self.stdout)
                self.assertFalse(self.data_disk_present)
                # The alert's claim: a re-dispatched destroy refuses before any change.
                self.log.clear()
                self.destroy_inputs()
                error = self.run_teardown()
                self.assertEqual(self.reason(error), "backup-receipt-required")
                self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply", "write")], self.log)

    def test_interruption_after_the_device_was_deleted(self):
        """Issue 125: the operator's steps never name a device that this run deleted."""
        dns = "example.example.ts.net"
        for result in (("deleted", (dns,)), ("deleted", ()), ("delete-refused", (dns,))):
            with self.subTest(result=result):
                self.fresh()
                self.destroy_inputs()
                self.records["tailnet-node-" + w.GUID + ".json"] = {"vm_id": w.GUID, "node_id": "nExample", "dns_name": dns}

                def delete(target, vm_guid, result=result):
                    self.extra_addresses.append(rw.PIP)
                    return result
                self.patch(mock.patch.object(teardown, "delete_device", delete))
                self.assertEqual(self.reason(self.run_teardown()), "host resources remain after destroy", self.stdout)
                text = self.alerts[("teardown-failed", w.TARGET, KEY)]["text"]
                self.assertIn("remove the remaining host resources of demo (the tailnet device of its deleted VM is already gone) by hand", text)
                self.assertNotIn(dns, text)
                older = "Another device still needs removal. It is on the " + teardown.MACHINES + "an older machine of this host"
                (self.assertIn if result[0] == "delete-refused" else self.assertNotIn)(older, text)

    def test_protection_restore_failure_raises_urgent_alert(self):
        self.destroy_inputs()
        self.failing.update({"destroy-plan", "protect-apply"})
        error = self.run_teardown()
        self.assertEqual(self.reason(error), "terraform-failed")
        marker = self.marker()
        self.assertEqual(marker["count"], 2)
        self.assertEqual(marker["text"], teardown.URGENT.format(t="demo"))
        self.assertTrue(marker["text"].startswith("URGENT: a destroy of demo is in progress or was interrupted"))
        self.assertNotIn(("resolve", "disk-unprotected", KEY), self.log)
        self.assertIn("NOTICE URGENT: the data disk of demo may be unprotected", self.stdout)
        self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)

    def test_destroy_manifest_and_receipt(self):
        self.destroy_inputs()
        self.assertIsNone(self.run_teardown(), self.stdout)
        lines = self.stdout.splitlines()
        self.assertIn(MANIFEST, lines)
        manifest = json.loads(MANIFEST)
        self.assertEqual(json.dumps(manifest, sort_keys=True, separators=(",", ":")), MANIFEST)
        # bootstrap.py trust --remove-target: destroyed.get("destroyed") is True and destroyed.get("target") == target.
        self.assertTrue(manifest.get("destroyed") is True and manifest.get("target") == "demo")
        record = self.records["destroy-" + KEY + ".json"]
        self.assertEqual((record["target"], record["destroyed"], record["run_id"], record["attempt"], record["sha"]),
                         ("demo", True, w.RUN, w.ATTEMPT, self.sha))
        self.assertEqual(record["authorization"], "receipts/demo/destroy-auth-" + KEY + ".json")
        self.assertEqual(set(record["backup"]), {"vm_id", "blob", "version", "ciphertext_sha256", "recipient_fp", "size", "completed_at"})
        self.assertIn("then run: " + TRUST, lines)
        self.assertNotIn("--remove-target demo", self.stdout)
        with self.subTest("parsed by bootstrap.py's parser"):
            args = load_bootstrap().parser().parse_args(TRUST.split()[1:])
            self.assertIs(args.remove_target, True)
            self.assertEqual(args.target, "demo")
            self.assertTrue(args.apply)

    def test_tailnet_device_pending(self):
        with self.subTest("seam None"):
            self.destroy_inputs()
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "operator-pending")
            self.assertIn("NOTICE the tailnet device of demo needs deletion by the operator (P-U follow-up)", self.stdout)
            self.assertIn(("teardown-failed", w.TARGET, "device-" + KEY), self.alerts)
            self.assertIn(("resolve", "disk-unprotected", KEY), self.log)
        with self.subTest("patched seam"):
            self.fresh()
            self.destroy_inputs()
            self.patch(mock.patch.object(teardown, "delete_device", lambda target, vm_guid: ("deleted", ())))
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "deleted")
            self.assertNotIn(("teardown-failed", w.TARGET, "device-" + KEY), self.alerts)

    def test_recorded_device_delete_behind_flag(self):
        # Issue 83 P-U (brief 6.8 item 5, acceptance F).
        device_key = ("teardown-failed", w.TARGET, "device-" + KEY)
        with self.subTest("flag False never calls the helper"):
            self.destroy_inputs()
            self.patch(mock.patch("sfwf.tailscale.delete_recorded", side_effect=AssertionError("helper called")))
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "operator-pending")
            self.assertIn("NOTICE the tailnet device of demo needs deletion by the operator (P-U follow-up)", self.stdout)
        with self.subTest("deleted"):
            self.fresh()
            self.destroy_inputs()
            self.patch(mock.patch.object(teardown, "DEVICE_DELETE", True))
            helper = mock.patch("sfwf.tailscale.delete_recorded", return_value=("deleted", ("example.example.ts.net",)))
            called = self.patch(helper)
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "deleted")
            # The destroyed VM's GUID, so a rebuilt VM without its own node record is never reported deleted.
            self.assertEqual(called.call_args.args, (w.TARGET, w.GUID))
            self.assertNotIn(device_key, self.alerts)
            self.assertIn("tailnet device: deleted", self.stdout)
        for reason in ("no-node-record", "device-unverified", "delete-refused", "delete-unverified", "helper-failed"):
            with self.subTest(reason):
                self.fresh()
                self.destroy_inputs()
                self.patch(mock.patch.object(teardown, "DEVICE_DELETE", True))
                self.patch(mock.patch("sfwf.tailscale.delete_recorded", return_value=(reason, ())))
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "operator-pending")
                self.assertIn("NOTICE the tailnet device of demo needs deletion by the operator (device delete: " + reason + ")",
                              self.stdout)
                self.assertIn(device_key, self.alerts)
                self.assertIn(reason, self.alerts[device_key]["text"])
        with self.subTest("a raising helper is helper-failed, never the disk-gone branch"):
            self.fresh()
            self.destroy_inputs()
            self.patch(mock.patch.object(teardown, "DEVICE_DELETE", True))
            self.patch(mock.patch("sfwf.tailscale.delete_recorded", side_effect=RuntimeError("bearer fixture-secret")))
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "operator-pending")
            self.assertIn("helper-failed", self.alerts[device_key]["text"])
            self.assertNotIn(("teardown-failed", w.TARGET, KEY), self.alerts)
            self.assertNotIn("fixture-secret", self.stdout + str(self.alerts))
        with self.subTest("an unknown outcome is operator-pending without a reason"):
            self.fresh()
            self.destroy_inputs()
            self.patch(mock.patch.object(teardown, "DEVICE_DELETE", True))
            self.patch(mock.patch("sfwf.tailscale.delete_recorded", return_value=("token fixture-secret", ("fixture-secret",))))
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "operator-pending")
            self.assertIn("NOTICE the tailnet device of demo needs deletion by the operator (P-U follow-up)", self.stdout)
            self.assertNotIn("fixture-secret", self.stdout + str(self.alerts))

    def test_destroy_verifies_the_copy_after_a_vault_switch(self):
        """Issue 93: the switch gave the archive a new name and version; only the committed records say which."""
        copied, version = "backups/migrated/" + "3" * 64 + ".age", "2026-11-30T11:00:00.7654321Z"

        def switched(*copies, sha256=hashlib.sha256(rw.CIPHERTEXT).hexdigest()):
            self.fresh()
            record = self.parked()
            blobs = {str(n): dict({"name": copied, "version": version, "sha256": sha256}, **copy) for n, copy in enumerate(copies)}
            self.patch(mock.patch.object(teardown.receipts, "migration_map", lambda target: {record["blob"]: copied}))
            self.patch(mock.patch.object(teardown.config, "load", lambda path: (
                {"blobs": blobs} if path == "config/receipts/vault-move.json" else self.config_load(path))))
            self.blob_version = version
        switched({}, {"name": "backups/migrated/" + "4" * 64 + ".age"})
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertEqual([e[2:] for e in self.log if e[0] == "blob-versions"], [(copied, "mint", version)])
        for name in ("destroy-auth-", "destroy-"):
            backup = self.records[name + KEY + ".json"]["backup"]
            self.assertEqual((backup["blob"], backup["version"]), (copied, version))
        for name, copies in (("no record of the copy", ()), ("two records of the copy", ({}, {})), ("another hash", ({"sha256": "a" * 64},)),
                             ("no version", ({"version": None},))):
            with self.subTest(name):
                switched(*copies)
                self.assertEqual(self.reason(self.run_teardown()), "backup-hash-mismatch")
                self.assert_no_protection_change()

    def test_destroy_refuses_the_backup_of_an_older_park(self):
        """Issue 90: a later VM was parked and its receipt was lost, so the newest receipt is about an older VM."""
        self.parked()
        self.records["park-pending-150-1.json"] = {"target": w.TARGET, "vm_id": w.vm_id(), "vm_guid": w.NEW_GUID, "backup_id": None,
                                                   "never_used": False, "disk": rw.DISK_ID, "recorded_at": (w.NOW - timedelta(hours=1)).isoformat()}
        error = self.run_teardown()
        self.assertEqual(self.reason(error), "backup-receipt-invalid", self.stdout)
        self.assertIn("dispatch mode=park again first", str(error))
        self.assert_no_protection_change()
        self.assertTrue(self.data_disk_present)

    def test_partial_device_delete_names_what_is_gone(self):
        """Issue 125: the operator must not look for a device that this run deleted, and must check the VM's own."""
        key, record = ("teardown-failed", w.TARGET, "device-" + KEY), "tailnet-node-" + w.GUID + ".json"
        gone = "Already gone, do not look for: old.example.ts.net"
        for reason, deleted, own in (("no-node-record", ("old.example.ts.net", "fixture-secret"), False),
                                     ("delete-refused", ("old.example.ts.net",), True),
                                     ("delete-unverified", ("old.example.ts.net", "example.example.ts.net"), True)):
            with self.subTest(reason):
                self.fresh()
                self.destroy_inputs()
                if own:
                    self.records[record] = {"vm_id": w.GUID, "node_id": "nExample", "dns_name": "example.example.ts.net"}
                self.patch(mock.patch.object(teardown, "DEVICE_DELETE", True))
                self.patch(mock.patch("sfwf.tailscale.delete_recorded", return_value=(reason, deleted)))
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "operator-pending")
                notice = next(line for line in self.stdout.splitlines() if line.startswith("NOTICE the tailnet device"))
                for text in (notice, self.alerts[key]["text"]):
                    self.assertIn(gone, text)
                    self.assertEqual("has no record of its own and still needs a check" in text, reason == "no-node-record")
                # The device to remove by hand is never one that is gone.
                self.assertEqual("admin/machines): example.example.ts.net (node ID nExample)" in self.alerts[key]["text"], reason == "delete-refused")
                self.assertNotIn("fixture-secret", self.stdout + str(self.alerts))

    def test_probe_device_only_reads(self):
        """Issue 125: the probe runs under the identity of a destroy, with DEVICE_DELETE off, and changes nothing."""
        def dispatch(**inputs):
            self.fresh()
            self.inputs = {"target": w.TARGET, "mode": "probe-device", "confirm": "rg-example", **inputs}
        calls = []
        self.patch(mock.patch.object(teardown.tailscale, "probe", lambda target, vm_guid, line: (calls.append((target, vm_guid)), line("probed"))))
        for present in (True, False):
            with self.subTest(vm=present):
                dispatch()
                self.vm_present, self.power = present, "deallocated"
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertEqual(calls.pop(), (w.TARGET, w.GUID if present else None))
                self.assertIn("probed", self.stdout)
                self.assertLessEqual(set(self.names()), {"vm_show", "status-update"})
        for inputs in ({"confirm": "rg-other"}, {"confirm_destroy": "DESTROY demo"}, {"backup_receipt": "1" * 32}):
            with self.subTest(inputs):
                dispatch(**inputs)
                self.assertEqual(self.reason(self.run_teardown()), "invalid-input")
                self.assertEqual(calls, [])
        for name, change in (("a failed probe", {"side_effect": deploy.refused("tailnet-probe-failed", "x")}),
                             ("an unreadable record", {"side_effect": context.WorkflowError("invalid-state", "install-state-unreadable")})):
            with self.subTest(name):
                dispatch()
                self.patch(mock.patch.object(teardown.tailscale, "probe", **change))
                self.assertIsNotNone(self.run_teardown())
                # Its own issue: "nothing was changed" must not replace the text of a failed park or destroy.
                self.assertIn("nothing was changed", self.alerts[("teardown-failed", w.TARGET, "probe-device")]["text"])
                self.assertNotIn(("teardown-failed", w.TARGET, "teardown"), self.alerts)

    def test_run_destroy_protocol_is_reusable(self):
        parameters = list(inspect.signature(teardown.run_destroy_protocol).parameters.values())
        self.assertEqual([(p.name, p.kind) for p in parameters],
                         [("target", inspect.Parameter.POSITIONAL_OR_KEYWORD), ("receipt", inspect.Parameter.POSITIONAL_OR_KEYWORD),
                          ("confirm", inspect.Parameter.KEYWORD_ONLY), ("confirm_destroy", inspect.Parameter.KEYWORD_ONLY),
                          ("expected_vm", inspect.Parameter.KEYWORD_ONLY)])
        self.assertIsNone(parameters[-1].default)  # ph-teardown passes no expected VM

        def forbidden(key):
            raise AssertionError("run_destroy_protocol read a dispatch input")

        def protocol(**kwargs):
            buffer = io.StringIO()
            with mock.patch.object(ops, "event_input", forbidden), contextlib.redirect_stdout(buffer):
                try:
                    teardown.run_destroy_protocol(w.TARGET, None, **kwargs)
                except context.WorkflowError as exc:
                    return exc
            return None
        self.workflow, self.job_id = "ph-move.yml", "decommission"
        for name, kwargs, expected in (("missing confirm", dict(confirm=None, confirm_destroy="DESTROY demo"), ("invalid-input", "confirm")),
                                       ("wrong confirm", dict(confirm="rg-other", confirm_destroy="DESTROY demo"), ("invalid-input", "confirm")),
                                       ("wrong confirm_destroy", dict(confirm="rg-example", confirm_destroy="DESTROY other"),
                                        ("invalid-input", "confirm_destroy"))):
            with self.subTest(name):
                self.log.clear()
                error = protocol(**kwargs)
                self.assertEqual(self.reason(error), expected[0])
                self.assertEqual(error.guidance, expected[1])
                self.assertFalse([e for e in self.log if e[0] in ("read", "list", "command", "tf-plan", "apply", "write", "tags", "start",
                                                                  "vm_show", "init")], self.log)
        with self.subTest("correct"):
            # PR12 (P-K): the ph-move decommission job proceeds past the confirmation checks to its first evidence read.
            self.log.clear()
            error = protocol(confirm="rg-example", confirm_destroy="DESTROY demo")
            self.assertTrue([e for e in self.log if e[0] in ("vm_show", "command", "read", "list")], self.log)
            if error is not None:
                self.assertNotEqual(self.reason(error), "destroy-path-unavailable")
        with self.subTest("full destroy under the ph-move decommission job"):
            # PR12 (P-K): the same destroy world succeeds under ph-move exactly as under ph-teardown.
            self.fresh()
            self.workflow, self.job_id = "ph-move.yml", "decommission"
            self.patch(mock.patch.object(teardown, "delete_device", lambda target, vm_guid: ("deleted", ())))
            self.assertIsNone(protocol(confirm="rg-example", confirm_destroy="DESTROY demo"))
            self.assertEqual(self.records["destroy-" + KEY + ".json"]["tailnet_device"], "deleted")
            self.assertFalse([a for a in self.alerts if a[0] == "teardown-failed"], self.alerts)
        with self.subTest("ph-restore rebuild job"):
            self.workflow, self.job_id = "ph-restore.yml", "rebuild"
            self.log.clear()
            error = protocol(confirm="rg-example", confirm_destroy="DESTROY demo")
            self.assertEqual((error.outcome, error.reason), ("invalid-request", "teardown job"))
            self.assertFalse([e for e in self.log if e[0] in ("read", "list", "command", "tf-plan", "apply", "write", "vm_show")], self.log)

    def test_blob_sha256_streams(self):
        payload = bytes(range(256)) * 10240  # 2.5 MiB: more than one chunk
        sizes = []

        class Recorder:
            def __init__(self):
                self.inner = REAL_SHA256()

            def update(self, chunk):
                sizes.append(len(chunk))
                self.inner.update(chunk)

            def hexdigest(self):
                return self.inner.hexdigest()

        for fails in (False, True):
            with self.subTest(fails=fails), tempfile.TemporaryDirectory() as directory:
                seen = []

                def az(*args, **kwargs):
                    path = Path(args[args.index("--file") + 1])
                    seen.append(path)
                    path.write_bytes(payload)
                    self.assertEqual(args[args.index("--version-id") + 1], rw.VERSION_ID)
                    if fails:
                        raise context.WorkflowError("azure-failed", "download")
                sizes.clear()
                with mock.patch.dict(os.environ, RUNNER_TEMP=directory), mock.patch.object(teardown.deploy.azure, "az", az), \
                        mock.patch.object(teardown.hashlib, "sha256", Recorder):
                    if fails:
                        with self.assertRaises(context.WorkflowError):
                            teardown.blob_sha256(w.TARGET, rw.BLOB, rw.VERSION_ID)
                    else:
                        digest = teardown.blob_sha256(w.TARGET, rw.BLOB, rw.VERSION_ID)
                        self.assertEqual(digest, REAL_SHA256(payload).hexdigest())
                        self.assertEqual(sizes, [1048576, 1048576, len(payload) - 2097152])
                self.assertTrue(seen)
                self.assertFalse(seen[0].exists())
                self.assertEqual(list(Path(directory).iterdir()), [])


class UninitializedDestroyTests(TeardownTestCase):
    """Issue 133: destroy removes a first install that stopped before the host held data, and only that."""

    REINSTALL = "to install demo again instead, skip that commit and command and dispatch ph-deploy"

    def stopped_install(self, *phases):
        """A first install of this VM that stopped after these phases; the kit reports no backup or restore."""
        self.destroy_inputs()
        self.kit = {"last-op": None, "last-backup": None, "service-op": None, "last-restore": None, "join-started": None,
                    "docker-volumes": False}
        self.tags = {"sf-delivery-recipient": w.RECIPIENT + ";vm=" + w.GUID}
        self.records.pop("install-complete-" + w.GUID + ".json")
        self.records["render-90-1.json"] = {"custom_data": w.CUSTOM_OLD, "run_id": "90", "attempt": "1"}
        for phase in phases:
            self.records["install-phase-" + w.GUID + "-" + phase + ".json"] = {"sha": w.OLD, "run_id": "90", "attempt": "1"}

    def never_pinned(self):
        self.stopped_install()
        self.tags, self.agent_present, self.status_mode = {}, False, "fail"

    def person(self, operation="runCommands/write", **options):
        """An Activity Log event on the VM by somebody who is not a workflow of this instance."""
        return self.event(operation, **{"caller": "00000000-0000-0000-0000-000000000000", **options})

    # A host without a readable kit: only the Activity Log can show what was done on it.
    def suspicious_logs(self):
        serial = self.vm["id"] + "/providers/Microsoft.SerialConsole/serialPorts/0"
        return {"a run command by a person": lambda: self.extra_events.append(self.person()),
                "a serial console session": lambda: self.extra_events.append(self.person(resource=serial)),
                "a ph-restore run command": lambda: self.extra_events.append(
                    self.person(caller=teardown.config.client_id(w.TARGET, "restore", "target"))),
                "a log that no longer holds the creation": lambda: setattr(self, "creating_event", False),
                "an unreadable log": lambda: self.patch(mock.patch.object(
                    deploy.azure, "activity_log", side_effect=context.WorkflowError("recipient-unproven", "activity-log-unavailable")))}

    def assert_destroyed(self, phases):
        self.assertFalse(self.data_disk_present or self.vm_present)
        self.assertEqual(self.backups(), [])
        self.assertFalse([e for e in self.log if e[0] == "blob-versions"])
        authorization = self.records["destroy-auth-" + KEY + ".json"]
        record = self.records["destroy-" + KEY + ".json"]
        for value in (authorization, record):
            self.assertNotIn("backup", value)
            self.assertEqual((value["uninitialized"]["vm_id"], value["uninitialized"]["vm_guid"]), (w.vm_id(), w.GUID))
            self.assertEqual(value["uninitialized"]["install_phases"], list(phases))
        self.assertEqual(record["tailnet_device"], "never-joined")
        self.assertNotIn(("teardown-failed", w.TARGET, "device-" + KEY), self.alerts)
        self.assertNotIn("needs deletion by the operator", self.stdout)
        self.assertIn(MANIFEST, self.stdout.splitlines())
        self.assertIn(self.REINSTALL, self.stdout.splitlines())
        self.assertTrue(self.resolved("disk-unprotected"))

    def test_destroys_a_first_install_that_never_held_data(self):
        for phases in ((), ("pinned",), ("pinned", "fetched"), ("pinned", "fetched", "delivered")):
            for power in ("running", "deallocated"):
                with self.subTest(phases=phases, power=power):
                    self.fresh()
                    self.stopped_install(*phases)
                    self.power = power
                    self.assertIsNone(self.run_teardown(), self.stdout)
                    self.assert_destroyed(phases)
                    # The writers stop and the authorization and marker exist before any Terraform change.
                    self.assert_order(self.index(lambda e: e == ("deallocate",)), self.written("destroy-auth-" + KEY + ".json"),
                                      self.index(lambda e: e == ("alert", "disk-unprotected", KEY)),
                                      self.index(lambda e: e[0] == "apply" and e[-1] == "prep"),
                                      self.index(lambda e: e[0] == "apply" and e[-1] == "destroy"),
                                      self.written("destroy-" + KEY + ".json"))

    def test_destroys_a_silent_host_only_before_the_agent_was_pinned(self):
        self.never_pinned()
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assert_destroyed(())
        for name, target in (("readiness", "prepare"), ("the kit status", "host_proof")):
            with self.subTest("run command transport fails at " + name):
                self.fresh()
                self.never_pinned()
                failure = mock.Mock(side_effect=teardown.runcmd.RunCommandTransportError("fixture"))
                with mock.patch.object(teardown, target, failure):
                    self.assertIsNone(self.run_teardown(), self.stdout)
                self.assert_destroyed(())
                self.fresh()
                self.stopped_install("pinned")
                with mock.patch.object(teardown, target, failure):
                    self.assertEqual(self.reason(self.run_teardown()), "run-command-transport")
                self.assert_no_protection_change()
        for name in self.suspicious_logs():
            with self.subTest(name):
                self.fresh()
                self.never_pinned()
                self.suspicious_logs()[name]()
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
                self.assert_no_protection_change()
                self.assertTrue(self.data_disk_present and self.vm_present)
        with self.subTest("a run command of the ops identity is no evidence of data"):
            self.fresh()
            self.never_pinned()
            self.extra_events.append(self.person(caller=teardown.config.client_id(w.TARGET, "ops", "target")))
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assert_destroyed(())
        for name, change in (("a pinned phase", lambda: self.records.update({"install-phase-" + w.GUID + "-pinned.json": {"sha": w.OLD}})),
                             ("a recipient tag", lambda: self.tags.update({"sf-delivery-recipient": w.RECIPIENT + ";vm=" + w.GUID}))):
            with self.subTest(name):
                self.fresh()
                self.never_pinned()
                change()
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
                self.assert_no_protection_change()
                self.assertTrue(self.data_disk_present and self.vm_present)

    def test_a_host_without_a_kit_needs_a_clean_activity_log(self):
        def no_kit():
            self.fresh()
            self.no_kit()
        no_kit()
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assert_destroyed(("pinned",))
        for name in self.suspicious_logs():
            with self.subTest(name):
                no_kit()
                self.suspicious_logs()[name]()
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
                self.assert_no_protection_change()
                no_kit()
                self.suspicious_logs()[name]()
                self.use_phase("park")
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertIsNone(self.records["park-" + KEY + ".json"]["empty_disk"])

    # Hosts that only the Activity Log can vouch for, and the install phases that they reached.
    def no_kit(self):
        self.stopped_install("pinned")
        self.status_mode, self.agent_current = "fail", None

    def test_the_activity_log_counts_only_once_it_shows_this_runs_stop(self):
        old_stop = lambda: self.event("deallocate/action", timestamp=w.NOW - timedelta(hours=1))
        for name, start, phases in (("silent", self.never_pinned, ()), ("no kit", self.no_kit, ("pinned",))):
            with self.subTest(name + ": the stop shows after some minutes"):
                self.fresh()
                start()
                self.stop_lag = 7
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assert_destroyed(phases)
                self.assertEqual(self.log.count(("sleep", teardown.LOG_INTERVAL)), 7)
            for case, change in (
                    ("a command by a person shows late", lambda: self.late_events.append(self.person())),
                    ("the stop never shows", lambda: setattr(self, "stop_lag", 10 ** 6)),
                    ("only an older stop shows", lambda: (setattr(self, "stop_lag", 10 ** 6), self.extra_events.append(old_stop()))),
                    ("only somebody else's stop shows", lambda: (setattr(self, "stop_lag", 10 ** 6), self.extra_events.append(
                        self.person("deallocate/action", timestamp=w.NOW + timedelta(days=1)))))):
                with self.subTest(name + ": " + case):
                    self.fresh()
                    start()
                    self.stop_lag = 3
                    change()
                    self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
                    self.assertIn("the VM is stopped and nothing was deleted", self.stdout)
                    self.assert_no_protection_change()
                    self.assertTrue(self.data_disk_present and self.vm_present)
                    self.assertEqual(self.power, "deallocated")
        for case, change, empty in (("in time", lambda: None, True),
                                    ("a command by a person shows late", lambda: self.late_events.append(self.person()), False),
                                    ("the stop never shows", lambda: setattr(self, "stop_lag", 10 ** 6), False)):
            with self.subTest("park: " + case):
                self.fresh()
                self.no_kit()
                self.stop_lag = 3
                change()
                self.use_phase("park")
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertEqual(self.records["park-" + KEY + ".json"]["empty_disk"] is not None, empty)

    def test_the_activity_log_is_read_again_before_each_apply(self):
        for hook, applied in (("plan-prep", False), ("apply-prep", True), ("plan-destroy", True)):
            with self.subTest(hook):
                self.fresh()
                self.no_kit()
                self.hooks[hook] = lambda: self.extra_events.append(self.person())
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
                self.assertTrue(self.data_disk_present and self.vm_present)
                self.assertFalse([e for e in self.log if e[0] == "apply" and e[-1] == "destroy"])
                self.assertEqual(bool([e for e in self.log if e[0] == "apply" and e[-1] == "protect"]), applied)

    # What the kit records when somebody restored or started it by hand on a host that never joined.
    HAND_WORK = {
        "a restore that failed or was cut off": {"last-op": {"operation": "restore", "phase": "failed"},
                                                 "service-op": {"operation": "restore", "phase": "running"}},
        "only the journal of a restore": {"service-op": {"operation": "restore", "phase": "complete"}},
        "only the last operation": {"last-op": {"operation": "restore", "phase": "running"}},
        "a failed backup": {"last-backup": {"success": False}},
        "an earlier restore": {"last-restore": {"protocol": 1}},
        "a stack that was started without a record": {"docker-volumes": True},
        "a Docker that does not answer": {"docker-volumes": None},
    }

    def test_refuses_a_host_that_was_restored_or_started_by_hand(self):
        def stopped(name):
            self.fresh()
            self.stopped_install("pinned", "fetched", "delivered")
            self.kit.update(self.HAND_WORK.get(name, {}))
            if name.startswith("a kit"):
                del self.kit[name.rsplit(" ", 1)[1]]
        for name in (*self.HAND_WORK, "a kit that does not report docker-volumes", "a kit that does not report service-op",
                     "a kit that does not report last-restore"):
            with self.subTest(name):
                stopped(name)
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
                self.assert_no_protection_change()
                self.assertTrue(self.data_disk_present and self.vm_present)
                self.assertNotIn(("deallocate",), self.log)
            with self.subTest("parked: " + name):
                stopped(name)
                self.use_phase("park")
                self.assertIsNone(self.run_teardown(), self.stdout)
                self.assertIsNone(self.records["park-" + KEY + ".json"]["empty_disk"])
                self.assertIn("the host may hold data: the parked disk is not recorded as empty", self.stdout)

    def test_refuses_once_any_evidence_of_data_exists(self):
        phase, day = "install-phase-" + w.GUID + "-", w.NOW - timedelta(days=3)
        other = "00000000-0000-0000-0000-000000000000"
        cases = {
            # The kit bootstrap starts the applications before the initialized phase is written.
            "joined phase": lambda: self.records.update({phase + "joined.json": {"sha": w.OLD}}),
            # Written before the join key exists: a run that dies in the join leaves a host that people can reach.
            "a join that started": lambda: self.records.update({"install-joining-" + w.GUID + ".json": {}}),
            # An unapproved rebuilt VM can reach the resume path too; only the apply that creates the disk records it.
            "a step-3 receipt without a new data disk": lambda: self.records["install-" + w.GUID + ".json"].update(new_data_disk=None),
            "a step-3 receipt of an older release": lambda: self.records["install-" + w.GUID + ".json"].pop("new_data_disk"),
            "another data disk under the same name": lambda: setattr(self, "disk_unique", "disk-unique-2"),
            "a listing that may be cut short": lambda: self.records.update(
                {"start-" + str(n) + "-1.json": {} for n in range(1000, 1000 + deploy.LISTING_CAP)}),
            "initialized phase": lambda: self.records.update({phase + "initialized.json": {"sha": w.OLD}}),
            "backed-up phase": lambda: self.records.update({phase + "backed-up.json": {"sha": w.OLD}}),
            "another VM's initialized phase": lambda: self.records.update({"install-phase-" + other + "-initialized.json": {}}),
            "completed install": lambda: self.records.update({"install-complete-" + w.GUID + ".json": {"sha": w.OLD}}),
            "another VM's completed install": lambda: self.records.update({"install-complete-" + other + ".json": {"sha": w.OLD}}),
            "kit backup receipt": lambda: self.records.update({"a" * 32 + ".json": self.backup(day)}),
            "ops backup receipt": lambda: self.records.update({"backup-100-1-" + "a" * 32 + ".json": {}}),
            "re-authorized VM": lambda: self.records.update({"reauthorize-" + w.GUID + "-" + w.OLD + ".json": {}}),
            "a receipt of an unknown kind": lambda: self.records.update({"future-100-1.json": {}}),
            "a stop of an initialized host": lambda: self.records.update({"stop-100-1.json": {"initialized": True}}),
            "a stop receipt without the field": lambda: self.records.update({"stop-100-1.json": {}}),
            "approved VM": lambda: self.tags.update({"sf-approved-sha": w.OLD}),
            # A rebuilt, restored or moved VM has no step-3 receipt: its data disk may be an old one.
            "no step-3 receipt for this VM": lambda: self.records.pop("install-" + w.GUID + ".json"),
            # A rebuild joins this host without a receipt (it has no mint identity): only the host can tell.
            "a join that only the host recorded": lambda: self.kit.update({"join-started": {"protocol": 1}}),
            "a kit that does not record joins": lambda: self.kit.pop("join-started"),
            "status unreadable after the kit was fetched": lambda: setattr(self, "status_mode", "fail"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.fresh()
                self.stopped_install("pinned", "fetched")
                change()
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
                self.assert_no_protection_change()
                self.assertTrue(self.data_disk_present and self.vm_present)
                self.assertNotIn(("deallocate",), self.log)
        with self.subTest("a stop of an uninitialized host is no evidence of data"):
            self.fresh()
            self.stopped_install("pinned", "fetched")
            self.records.update({"stop-100-1.json": {"initialized": False}, "stop-observed-101-1.json": {"initialized": False}})
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assert_destroyed(("pinned", "fetched"))
        with self.subTest("a host that reports a backup takes its final backup, whatever the journal says"):
            self.fresh()
            self.stopped_install("pinned")
            self.kit["last-backup"] = self.backup(w.NOW - timedelta(hours=1))
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(len(self.backups()), 1)
            self.assertIn("backup", self.records["destroy-" + KEY + ".json"])

    def test_data_that_appears_before_an_apply_stops_the_destroy(self):
        self.stopped_install("pinned")
        self.hooks["plan-destroy"] = lambda: self.records.update({"install-phase-" + w.GUID + "-initialized.json": {}})
        self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
        self.assertFalse([e for e in self.log if e[0] == "apply" and e[-1] == "destroy"])
        self.assertTrue(self.data_disk_present)

    def test_a_disk_replaced_before_an_apply_stops_the_destroy(self):
        self.stopped_install("pinned")
        self.hooks["plan-destroy"] = lambda: setattr(self, "disk_unique", "disk-unique-2")
        self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
        self.assertFalse([e for e in self.log if e[0] == "apply" and e[-1] == "destroy"])
        self.assertTrue(self.data_disk_present)

    # Issue 159: a first install that went on to the join and then waited for the operator's secrets.
    NODE = {"tailnet_node_id": "nExample159", "dns_name": "example.example.ts.net"}
    DEVICE = "Machines page of the Tailscale admin console (https://console.tailscale.com/admin/machines): "
    JOINED = ("pinned", "fetched", "delivered", "joined")

    def joined_install(self, *, phases=JOINED, host_joined=True):
        self.stopped_install(*phases)
        self.records["install-joining-" + w.GUID + ".json"] = {"vm_guid": w.GUID, "sha": w.OLD, "run_id": "90", "attempt": "1"}
        self.kit["join-started"] = {"protocol": 1, "started_at": (w.NOW - timedelta(days=1)).isoformat()} if host_joined else None
        self.kit["github-token"] = {"expires_at": None}  # a secret is no application data
        self.node_stdout = json.dumps(self.NODE) + "\n"

    def assert_joined_destroyed(self, device):
        self.assertFalse(self.data_disk_present or self.vm_present)
        self.assertEqual(self.backups(), [])
        record = self.records["destroy-" + KEY + ".json"]
        self.assertEqual((record["uninitialized"]["join_receipt"], record["uninitialized"]["join_started"]), (True, True))
        self.assertNotIn("backup", record)
        self.assertEqual(record["tailnet_device"], "operator-pending")
        self.assertIn(self.DEVICE + device, self.stdout)
        self.assertIn(self.DEVICE + device, self.alerts[("teardown-failed", w.TARGET, "device-" + KEY)]["text"])
        self.assertIn("stopped after the join, and its applications were never started", self.stdout)
        self.assertIn(self.REINSTALL, self.stdout.splitlines())
        self.assertTrue(self.resolved("disk-unprotected"))

    def test_destroys_a_joined_install_that_was_never_started(self):
        for power in ("running", "deallocated"):
            for phases in (self.JOINED, self.JOINED[:3]):  # the second: the run died inside the join
                with self.subTest(power=power, phases=phases):
                    self.fresh()
                    self.joined_install(phases=phases)
                    self.power = power
                    self.assertIsNone(self.run_teardown(), self.stdout)
                    self.assert_joined_destroyed("example.example.ts.net (node ID nExample159)")
                    self.assertEqual(self.records["destroy-" + KEY + ".json"]["uninitialized"]["install_phases"], list(phases))
                    # The host is asked again after its device is known, right before the stop.
                    node = self.command_index("sfctl", "tailnet-node")
                    self.assert_order(node, self.command_index("sfctl", "status", start=node), self.index(lambda e: e == ("deallocate",)),
                                      self.written("destroy-auth-" + KEY + ".json"),
                                      self.index(lambda e: e == ("alert", "disk-unprotected", KEY)),
                                      self.index(lambda e: e[0] == "apply" and e[-1] == "destroy"))
        with self.subTest("the install recorded its device"):
            self.fresh()
            self.joined_install()
            self.node_stdout = ""
            self.records["tailnet-node-" + w.GUID + ".json"] = {"vm_id": w.GUID, "node_id": "nRecorded", "dns_name": "recorded.example.ts.net"}
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assert_joined_destroyed("recorded.example.ts.net (node ID nRecorded)")
            # A run that is cancelled during this read leaves no open marker.
            self.assert_order(self.index(lambda e: e == ("read", "tailnet-node-" + w.GUID + ".json")),
                              self.index(lambda e: e == ("alert", "disk-unprotected", KEY)))
        with self.subTest("nobody knows the device"):
            self.fresh()
            self.joined_install()
            self.node_stdout = ""
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assert_joined_destroyed("the offline machine of this host with tag:pcpilot, if there is one")
        with self.subTest("the run died before the host was asked to join"):
            self.fresh()
            self.joined_install(phases=self.JOINED[:3], host_joined=False)
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assert_destroyed(self.JOINED[:3])

    def test_refuses_a_joined_host_without_full_proof(self):
        joining, phase = "install-joining-" + w.GUID + ".json", "install-phase-" + w.GUID + "-"
        cases = {
            **{name: (lambda kit=kit: self.kit.update(kit)) for name, kit in self.HAND_WORK.items()},
            **{"a kit that does not report " + key: (lambda key=key: self.kit.pop(key))
               for key in (*teardown.HOST_RECORDS, "docker-volumes")},
            "a completed join that the host does not know": lambda: self.kit.update({"join-started": None}),
            "a malformed join record on the host": lambda: self.kit.update({"join-started": True}),
            "a status that cannot be read": lambda: setattr(self, "status_mode", "fail"),
            "a status that is not JSON": lambda: setattr(self, "status_mode", "text"),
            # Then only the Activity Log could speak for the host, and it does not show who used Tailscale SSH.
            "no status and an agent without a release": lambda: (setattr(self, "status_mode", "fail"), setattr(self, "agent_current", None)),
            "no receipt of the join": lambda: self.records.pop(joining),
            "a join receipt of another VM": lambda: self.records[joining].update(vm_guid=w.NEW_GUID),
            "an empty join receipt": lambda: self.records[joining].clear(),
            "no delivered phase": lambda: self.records.pop(phase + "delivered.json"),
            "no step-3 receipt": lambda: self.records.pop("install-" + w.GUID + ".json"),
            "a data disk that the install did not create": lambda: self.records["install-" + w.GUID + ".json"].update(new_data_disk=None),
            "another data disk": lambda: setattr(self, "disk_unique", "disk-unique-2"),
            "an initialized phase": lambda: self.records.update({phase + "initialized.json": {"sha": w.OLD}}),
            "a backed-up phase": lambda: self.records.update({phase + "backed-up.json": {"sha": w.OLD}}),
            "a kit backup receipt": lambda: self.records.update({"a" * 32 + ".json": self.backup(w.NOW - timedelta(days=3))}),
            "a stop of an initialized host": lambda: self.records.update({"stop-100-1.json": {"initialized": True}}),
            "a join of another VM": lambda: self.records.update({"install-joining-" + w.NEW_GUID + ".json": {"vm_guid": w.NEW_GUID}}),
            "an approved VM": lambda: self.tags.update({"sf-approved-sha": w.OLD}),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.fresh()
                self.joined_install()
                change()
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
                self.assert_no_protection_change()
                self.assertTrue(self.data_disk_present and self.vm_present)
                self.assertNotIn(("deallocate",), self.log)
        failure = mock.Mock(side_effect=teardown.runcmd.RunCommandTransportError("fixture"))
        for name, change, reason in (("receipts that cannot be read", lambda: self.failing.add("read"), "install-state-unreadable"),
                                     ("receipts that cannot be listed", lambda: self.failing.add("list"), "install-state-unreadable"),
                                     ("a silent host", lambda: self.patch(mock.patch.object(teardown, "host_proof", failure)),
                                      "run-command-transport")):
            with self.subTest(name):
                self.fresh()
                self.joined_install()
                change()
                self.assertEqual(self.reason(self.run_teardown()), reason, self.stdout)
                self.assert_no_protection_change()
                self.assertTrue(self.data_disk_present and self.vm_present)

    def test_a_joined_host_that_is_started_during_the_destroy_is_kept(self):
        for name, change in (("started", lambda: self.kit.update({"docker-volumes": True})),
                             ("silent", lambda: setattr(self, "status_mode", "fail"))):
            with self.subTest("before the stop: " + name):
                self.fresh()
                self.joined_install()
                self.hooks["tailnet-node"] = change
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
                self.assertNotIn(("deallocate",), self.log)
                self.assert_no_protection_change()
        for hook in ("plan-prep", "apply-prep", "plan-destroy"):
            with self.subTest("the VM is started again: " + hook):
                self.fresh()
                self.joined_install()
                self.hooks[hook] = lambda: setattr(self, "power", "running")
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
                self.assertFalse([e for e in self.log if e[0] == "apply" and e[-1] == "destroy"])
                self.assertTrue(self.data_disk_present and self.vm_present)
        with self.subTest("a join receipt that the proof did not cover"):
            self.fresh()
            self.stopped_install("pinned", "fetched", "delivered")
            self.hooks["plan-destroy"] = lambda: self.records.update({"install-joining-" + w.GUID + ".json": {"vm_guid": w.GUID}})
            self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required", self.stdout)
            self.assertFalse([e for e in self.log if e[0] == "apply" and e[-1] == "destroy"])
            self.assertTrue(self.data_disk_present)

    def test_an_interrupted_destroy_of_a_joined_host_is_dispatched_again(self):
        def cancel():
            raise SystemExit(143)
        for stop in ("status", "tailnet-node", "init", "plan-prep", "apply-prep", "plan-destroy", "apply-destroy"):
            for used in (False, True):  # somebody starts the applications between the two runs
                with self.subTest(stop=stop, used=used):
                    self.fresh()
                    self.joined_install()
                    self.hooks[stop] = cancel
                    with self.assertRaises(SystemExit):
                        self.run_teardown()
                    self.assertTrue(self.data_disk_present and self.vm_present)
                    self.hooks.clear()
                    self.next_run()
                    self.kit["docker-volumes"] = used
                    error = self.run_teardown()
                    self.assertEqual(self.data_disk_present, used, self.stdout)
                    if used:
                        self.assertEqual(self.reason(error), "backup-receipt-required", self.stdout)
                    else:
                        self.assertIsNone(error, self.stdout)
        self.fresh()
        self.joined_install()
        self.failing.add("prep-plan")
        self.assertEqual(self.reason(self.run_teardown()), "terraform-failed")
        self.assertTrue(self.data_disk_present and self.vm_present)
        self.failing.clear()
        self.next_run()
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertFalse(self.data_disk_present)
        # A reinstall that stops before its join: the removed VM's join receipts do not count against the new one.
        self.assertTrue(teardown.no_data_receipts(w.TARGET, w.NEW_GUID, list(self.records), False))
        self.assertFalse(teardown.no_data_receipts(w.TARGET, w.GUID, list(self.records), False))

    def test_disk_gone_alert_of_a_joined_host_names_its_device(self):
        self.joined_install()

        def deleted():
            self.vm_present, self.in_state, self.power, self.data_disk_present = False, False, None, False
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        self.hooks["apply-destroy"] = deleted
        self.assertEqual(self.reason(self.run_teardown()), "terraform-failed")
        text = self.alerts[("teardown-failed", w.TARGET, KEY)]["text"]
        self.assertIn("the tailnet device of its deleted VM (vmId " + w.GUID + ") by hand", text)
        self.assertIn(self.DEVICE + "example.example.ts.net (node ID nExample159)", text)

    def test_move_decommission_never_uses_the_uninitialized_path(self):
        for parked in (False, True):
            with self.subTest(parked=parked):
                self.fresh()
                self.stopped_install("pinned")
                if parked:
                    self.records["park-100-1.json"] = {
                        "target": w.TARGET, "vm_id": w.vm_id(), "vm_guid": w.GUID, "backup_id": None,
                        "empty_disk": {"unique_id": self.disk_unique, "owned_at": self.disk_owned_at, "never_used": True},
                        "parked_at": (w.NOW - timedelta(days=1)).isoformat()}
                    self.vm_present, self.in_state, self.power = False, False, None
                self.workflow, self.job_id = "ph-move.yml", "decommission"
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(context.WorkflowError) as caught:
                    teardown.run_destroy_protocol(w.TARGET, None, confirm="rg-example", confirm_destroy="DESTROY demo",
                                                  expected_vm=(w.vm_id(), w.GUID))
                self.assertEqual(self.reason(caught.exception), "backup-receipt-required")
                self.assert_no_protection_change()

    def test_parked_uninitialized_host_is_destroyed(self):
        phases = ("pinned", "fetched", "delivered")

        def park(**edit):
            self.fresh()
            self.stopped_install(*phases)
            self.records["park-100-1.json"] = dict({"target": w.TARGET, "vm_id": w.vm_id(), "vm_guid": w.GUID, "backup_id": None,
                                                    "empty_disk": {"unique_id": self.disk_unique, "owned_at": self.disk_owned_at, "never_used": True},
                                                    "parked_at": (w.NOW - timedelta(days=9)).isoformat()}, **edit)
            self.vm_present, self.in_state, self.power = False, False, None
        park()
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assert_destroyed(phases)
        for name, edit in (("with a backup", {"backup_id": "a" * 32}), ("another VM", {"vm_guid": "00000000-0000-0000-0000-000000000000"}),
                           ("another target", {"target": "other"}),
                           ("a park that did not prove the disk empty", {"empty_disk": None}),
                           ("a park of a release that checked less", {"empty_disk": {"unique_id": self.disk_unique, "owned_at": self.disk_owned_at}}),
                           ("no ownership time", {"empty_disk": {"unique_id": self.disk_unique, "owned_at": None, "never_used": True}})):
            with self.subTest(name):
                park(**edit)
                self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
                self.assert_no_protection_change()

        with self.subTest("the retained disk was replaced after the park"):
            park()
            self.disk_unique = "disk-unique-2"
            self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
            self.assert_no_protection_change()
        with self.subTest("Azure reports no ownership time, then or now"):
            park(empty_disk={"unique_id": w.DISK_UNIQUE, "owned_at": None, "never_used": True})
            self.disk_owned_at = None
            self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
            self.assert_no_protection_change()
        with self.subTest("a rebuild attached the disk after the park, and its VM is gone again"):
            park()
            self.disk_owned_at = "2026-11-02T00:00:00+00:00"
            self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
            self.assert_no_protection_change()
        with self.subTest("the disk was attached between the checks and the destroy"):
            park()
            self.hooks["plan-destroy"] = lambda: setattr(self, "disk_owned_at", "2026-11-02T00:00:00+00:00")
            self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
            self.assertTrue(self.data_disk_present)
        with self.subTest("a newer park took a backup"):
            park()
            self.records["park-101-1.json"] = dict(self.records["park-100-1.json"], backup_id="a" * 32,
                                                   parked_at=(w.NOW - timedelta(days=1)).isoformat())
            self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
            self.assert_no_protection_change()

    def test_park_records_the_disk_only_when_no_join_started(self):
        def park(**kit):
            self.fresh()
            self.stopped_install("pinned", "fetched")
            self.kit.update(kit)
            self.use_phase("park")
            self.assertIsNone(self.run_teardown(), self.stdout)
            return self.records["park-" + KEY + ".json"]
        self.assertEqual(park()["empty_disk"], {"unique_id": self.disk_unique, "owned_at": self.disk_owned_at, "never_used": True})
        self.log.clear()
        self.destroy_inputs()
        self.next_run()
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertFalse(self.data_disk_present)
        self.assertIn("uninitialized", self.records["destroy-201-1.json"])
        with self.subTest("the park receipt was lost, and a retry records the disk as empty"):
            os.environ["GITHUB_RUN_ID"] = "200"
            self.fresh()
            self.stopped_install("pinned", "fetched")
            self.use_phase("park")
            self.hooks["apply-park"] = self.azure_deletes_the_vm
            with self.losing("park-2"):
                self.assertEqual(self.reason(self.run_teardown()), "park-receipt-failed")
            self.next_run()
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertEqual(self.records["park-201-1.json"]["empty_disk"],
                             {"unique_id": self.disk_unique, "owned_at": self.disk_owned_at, "never_used": True})
            self.destroy_inputs()
            self.assertIsNone(self.run_teardown(), self.stdout)
            self.assertIn("uninitialized", self.records["destroy-201-1.json"])
        os.environ["GITHUB_RUN_ID"] = "200"
        self.assertIsNone(park(**{"join-started": {"protocol": 1}})["empty_disk"])
        self.assertNotIn("empty_disk", park(**{"last-backup": self.backup(w.NOW - timedelta(hours=1))}))

    def interrupt_after_vm_delete(self):
        """The destroy apply deletes the VM and stops: the data disk remains, and protection is re-applied."""
        def partial():
            self.vm_present, self.in_state, self.power = False, False, None
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        self.hooks["apply-destroy"] = partial
        self.assertEqual(self.reason(self.run_teardown()), "terraform-failed")
        self.assertTrue(self.data_disk_present)
        self.assertEqual(self.written("destroy-" + KEY + ".json"), -1)
        self.hooks.clear()
        self.log.clear()

    def test_interrupted_uninitialized_destroy_is_finished_by_hand(self):
        """No park recorded the disk, so nothing proves that a rebuild did not attach it after the interrupted run."""
        self.stopped_install("pinned")
        self.interrupt_after_vm_delete()
        self.next_run()
        self.assertEqual(self.reason(self.run_teardown()), "backup-receipt-required")
        self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply", "write")], self.log)
        self.assertTrue(self.data_disk_present)

    def test_disk_gone_alert_of_a_host_that_never_joined_names_no_device(self):
        """Issue 142: the operator must not look for, or delete, a tailnet device that never existed."""
        self.stopped_install("pinned")

        def deleted():
            self.vm_present, self.in_state, self.power, self.data_disk_present = False, False, None, False
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        self.hooks["apply-destroy"] = deleted
        self.assertEqual(self.reason(self.run_teardown()), "terraform-failed")
        text = self.alerts[("teardown-failed", w.TARGET, KEY)]["text"]
        self.assertIn("of demo (it never joined the tailnet, so it has no device there) by hand", text)
        self.assertNotIn("tailnet device", text)

    def test_interrupted_destroy_of_a_data_host_never_reuses_its_backup(self):
        """VM gone, data disk present: writes after that backup cannot be excluded, so the operator decides by hand."""
        self.destroy_inputs()
        self.interrupt_after_vm_delete()
        self.next_run()
        for receipt, expected in (("", "backup-receipt-required"), (self.kit["last-backup"]["backup_id"], "backup-receipt-invalid")):
            with self.subTest(receipt=bool(receipt)):
                self.log.clear()
                self.destroy_inputs(receipt)
                self.assertEqual(self.reason(self.run_teardown()), expected)
                self.assertFalse([e for e in self.log if e[0] in ("tf-plan", "apply", "write")], self.log)
                self.assertTrue(self.data_disk_present)

    def test_a_destroy_that_stopped_after_its_final_backup_is_dispatched_again(self):
        """Issue 159: nothing starts what the first final backup stopped, so the second one reads the stopped services."""
        self.destroy_inputs()
        self.blob_size = 5
        self.assertEqual(self.reason(self.run_teardown()), "backup-hash-mismatch")
        self.assertEqual((self.power, self.services_stopped), ("deallocated", "final"))
        self.blob_size = None
        self.next_run()
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertEqual(len(self.backups()), 2)
        self.assertEqual(self.kit["last-backup"]["stop_operation_id"], "201-1")
        # The target has a backup, so ph-deploy refuses to install it again: the run must not speak of a new install.
        self.assertIn("remove the tailnet device by hand. It is on the ", self.stdout)
        self.assertNotIn("install this target again", self.stdout)
        self.assertFalse(self.data_disk_present)

    def test_cancelled_destroy_with_a_live_vm_is_dispatched_again(self):
        """The documented recovery after disk-unprotected when the VM still exists: the same dispatch, a new final backup."""
        self.destroy_inputs()

        def cancel():
            raise SystemExit(143)
        self.hooks["plan-destroy"] = cancel
        with self.assertRaises(SystemExit):
            self.run_teardown()
        self.assertNotIn(("resolve", "disk-unprotected", KEY), self.log)
        self.hooks.clear()
        self.log.clear()
        self.next_run()
        self.power = "deallocated"
        self.assertIsNone(self.run_teardown(), self.stdout)
        self.assertEqual(len(self.backups()), 1)
        self.assertFalse(self.data_disk_present)
        self.assertIn(("resolve", "disk-unprotected", KEY), self.log)


class TeardownSourceTests(unittest.TestCase):
    def test_allow_disk_destroy_only_on_destroy_path(self):
        def findings(path):
            tree = ast.parse(path.read_text())
            found = []
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(function):
                    if isinstance(node, ast.Call):
                        for keyword in node.keywords:
                            if keyword.arg in ("destroy_path", "allow_disk_destroy") and isinstance(keyword.value, ast.Constant) and keyword.value.value is True:
                                found.append((function.name, keyword.arg))
                        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                        if name == "render" and len(node.args) > 2 and isinstance(node.args[2], ast.Constant) and node.args[2].value is True:
                            found.append((function.name, "render"))
                    if isinstance(node, ast.Dict):
                        for key, value in zip(node.keys, node.values):
                            if isinstance(key, ast.Constant) and key.value == "allow_disk_destroy" and isinstance(value, ast.Constant) and value.value is True:
                                found.append((function.name, "allow_disk_destroy"))
            return set(found)
        found = findings(TOOLS / "sfwf" / "teardown.py")
        self.assertEqual({kind for _, kind in found}, {"destroy_path", "allow_disk_destroy", "render"})
        self.assertEqual({name for name, _ in found}, {"window"})
        self.assertEqual(findings(TOOLS / "sfwf" / "restore.py"), set())
        self.assertNotIn("allow_disk_destroy", (ROOT / ".github/workflows/ph-restore.yml").read_text())

    def test_teardown_workflow_policy(self):
        self.assertTrue(WORKFLOW.exists(), WORKFLOW)
        self.assertEqual(policy.check(WORKFLOW, root=ROOT), [])
        result = subprocess.run([sys.executable, str(TOOLS / "check-workflows.py")], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        inputs = data["on"]["workflow_call"]["inputs"]
        self.assertTrue({"target", "confirm", "mode", "confirm_destroy", "backup_receipt"} <= set(inputs))
        self.assertFalse([key for key, value in inputs.items() if value.get("required") == "true"])
        jobs = data["jobs"]
        self.assertEqual(sorted(jobs), ["host", "probe", "resolve"])
        self.assertEqual(jobs["host"]["env"]["SF_IDENTITIES"], "deploy mint")
        self.assertEqual(jobs["host"]["environment"], "production")
        self.assertEqual(jobs["host"]["env"]["SF_RECEIPT_ACCOUNT"], "${{ vars.SF_RECEIPT_ACCOUNT }}")
        self.assertFalse([job for job in jobs.values() if job.get("permissions", {}).get("contents") == "write"])
        self.assertNotIn("push", jobs)


class TeardownGuardTests(unittest.TestCase):
    """The plan-guard half of B.13 (guard): green on the base, proved by a mutation run."""

    def test_protection_restore_guard_refuses_protected_disk_delete(self):
        data = {"format_version": "1.2", "complete": True, "resource_changes": [
            {"address": "module.host.azurerm_managed_disk.data", "type": "azurerm_managed_disk",
             "change": {"actions": ["delete"], "before": {"id": "/subscriptions/x/resourceGroups/rg/providers/Microsoft.Compute/disks/d"},
                        "after": None, "after_unknown": {}}}]}
        with tempfile.TemporaryDirectory() as directory:
            plan = terraform.HostPlan(Path(directory) / "plan", data, {}, Path(directory), tempfile.TemporaryDirectory())
            try:
                for override in (False, True):
                    with self.subTest(override_replace=override), self.assertRaises(context.WorkflowError) as failure:
                        terraform._guard(plan, override)
                    self.assertEqual(failure.exception.outcome, "plan-refused")
            finally:
                plan.close()


if __name__ == "__main__":
    unittest.main()
