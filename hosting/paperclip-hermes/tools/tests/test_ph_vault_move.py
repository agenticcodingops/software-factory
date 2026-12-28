"""ph-vault-move: fence, barrier-check, switch, push and verify, and the ops duties after the switch (brief 7.B).

ADR 0001 "Moving the vault". The world (fixtures/vaultmove/vault_world.py over the restore and deploy worlds) fakes
Azure, GitHub, run command and the clock; the real sfwf code runs above it. Nothing leaves the process.
"""

import ast
import contextlib
import copy
from datetime import timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import unittest
from unittest import mock
import urllib.error

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / "tests" / "fixtures" / "ops"))
sys.path.insert(0, str(TOOLS / "tests" / "fixtures" / "vaultmove"))

from sfwf import azure, config, context, ops, receipts  # noqa: E402
from support import Fixture, RESOURCE  # noqa: E402
import vault_world as v  # noqa: E402
import workflow_policy as policy  # noqa: E402

# The base has no vaultmove module. Guarded so each named test reports its own failure there and the
# existing-rule guards still run; after this PR the imports always succeed.
try:
    from sfwf import deploy, restore, vaultmove  # noqa: E402
    World = v.VaultWorld
except ImportError:
    deploy = restore = vaultmove = None

    class World:
        def setup_world(self):
            raise ImportError("sfwf.vaultmove is not on this tree")

WORKFLOW = ROOT / ".github" / "workflows" / "ph-vault-move.yml"
TARGET, RUN, ATTEMPT = v.TARGET, v.w.RUN, v.w.ATTEMPT
FIXED = ("sf-bootstrap.sh vault-move --phase barrier --apply", "sf-bootstrap.sh vault-move --phase backups --apply")


def load_cli():
    spec = importlib.util.spec_from_file_location("ph_vault_move_cli", TOOLS / "sf-workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_bootstrap():
    spec = importlib.util.spec_from_file_location("ph_vault_move_bootstrap", TOOLS.parent / "bootstrap" / "bootstrap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def edit(text, job, old, new):
    """Replace old with new inside one job of the workflow text."""
    start = text.index("\n  " + job + ":\n") + 1
    following = re.search(r"\n  [a-z-]+:\n", text[start + 1:])
    end = start + 1 + following.start() + 1 if following else len(text)
    section = text[start:end]
    if section.count(old) != 1:
        raise AssertionError((job, old))
    return text[:start] + section.replace(old, new) + text[end:]


# Each variant names the rule letter workflow_policy.check reports for it (recorded at the base; brief 7.B.1).
VARIANTS = {
    "switch with SF_IDENTITIES ops": ("j", "switch", "      SF_IDENTITIES: mint deploy\n", "      SF_IDENTITIES: ops\n"),
    "push with an environment": ("i", "push", "      - switch\n", "      - switch\n    environment: production\n"),
    "push with id-token": ("i", "push", "      contents: write\n", "      contents: write\n      id-token: write\n"),
    "push without SF_IDENTITIES": ("b", "push", "      SF_IDENTITIES: ''\n", ""),
    "push needing fence": ("d", "push", "      - switch\n", "      - switch\n      - fence\n"),
    "push needing verify": ("d", "push", "      - switch\n", "      - switch\n      - verify\n"),
    "fence without the HOST group": ("c", "fence", "      group: sf-host-${{ needs.resolve.outputs.target }}\n",
                                     "      group: sf-other-${{ needs.resolve.outputs.target }}\n"),
    "verify in production": ("j", "verify", "    environment: restore\n", "    environment: production\n"),
    "an ops environment": ("k", "switch", "    environment: production\n", "    environment: ops\n"),
    "a login job without statuses read": ("r", "switch", "      statuses: read\n", ""),
}


class PolicyVariantsMixin:
    def assert_variants(self):
        text = WORKFLOW.read_text()
        self.assertEqual(policy.check(WORKFLOW, text=text), [])
        for name, (rule, job, old, new) in VARIANTS.items():
            with self.subTest(variant=name):
                found = policy.check(WORKFLOW, text=edit(text, job, old, new))
                self.assertTrue(any("rule " + rule + ":" in item for item in found), found)


class VaultMovePolicyGuardTests(PolicyVariantsMixin, unittest.TestCase):
    """Existing workflow_policy rules applied to ph-vault-move.yml (guard; proved by a mutation run)."""

    def test_existing_rule_variants(self):
        self.assert_variants()


class VaultMoveTestCase(World, unittest.TestCase):
    def setUp(self):
        self.setup_world()
        self.addCleanup(self.check_notifications)

    def check_notifications(self):
        self.assertNotIn("alert-invalid", self.names())

    def refused(self, error, reason):
        self.assertIsInstance(error, context.WorkflowError, (self.stdout, self.log))
        self.assertEqual(deploy.reason_of(error), reason, (str(error), self.log))

    def at(self, kind, *prefix, start=0):
        def match(entry):
            if entry[0] != kind:
                return False
            if kind == "command":
                return entry[1][:len(prefix)] == prefix
            return tuple(entry[1:1 + len(prefix)]) == prefix
        position = self.index(match, start)
        self.assertNotEqual(position, -1, (kind, prefix, self.log))
        return position

    def call(self, function):
        """Run a job function that is not wrapped in a Job (barrier-check, switch, push): (result or error, stdout)."""
        self.write_event()
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                result = function()
        except context.WorkflowError as exc:
            result = exc
        self.stdout += buffer.getvalue()
        return result


# ---------------------------------------------------------------- B.1

class WorkflowTests(PolicyVariantsMixin, unittest.TestCase):
    def test_phase_identities_allowlisted(self):
        self.assertTrue(WORKFLOW.exists(), WORKFLOW)
        self.assertEqual(policy.check(WORKFLOW, root=ROOT), [])
        result = subprocess.run([sys.executable, str(TOOLS / "check-workflows.py")], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        inputs = data["on"]["workflow_call"]["inputs"]
        self.assertEqual(set(inputs), {"environment", "nonce", "probe_only", "phase", "target", "drill", "blob", "unfence",
                                       "accept_runner_exposure"})
        self.assertFalse([key for key, value in inputs.items() if value.get("required") == "true"])
        host = {"actions": "read", "contents": "read", "id-token": "write", "issues": "write", "pull-requests": "read", "statuses": "read"}
        table = {
            "probe": ("probe", "deploy mint restore", "${{ inputs.environment }}", {"contents": "read", "id-token": "write", "statuses": "read"}, None),
            "resolve": ("hostless", "", None, {"contents": "read"}, None),
            "fence": ("host", "deploy mint", "production", host, "resolve"),
            "barrier-check": ("hostless", "mint", "production", {k: l for k, l in host.items() if k != "issues"}, "resolve"),
            "switch": ("hostless", "mint deploy", "production", host, "resolve"),
            "push": ("hostless", "", None, {"contents": "write"}, ["resolve", "switch"]),
            "verify": ("host", "deploy restore", "restore", host, "resolve"),
        }
        jobs = data["jobs"]
        self.assertEqual(set(jobs), set(table))
        for name, (kind, identities, environment, permissions, needs) in table.items():
            with self.subTest(job=name):
                job = jobs[name]
                self.assertEqual((job["env"]["SF_JOB_KIND"], job["env"]["SF_IDENTITIES"], job.get("environment"), job["permissions"],
                                  job.get("needs")), (kind, identities, environment, permissions, needs))
                self.assertEqual("concurrency" in job, kind == "host")
                if kind == "host":
                    self.assertEqual(job["concurrency"]["group"], "sf-host-${{ needs.resolve.outputs.target }}")
                    self.assertEqual(job["env"]["SF_TARGET"], "${{ needs.resolve.outputs.target }}")
                elif name not in ("probe", "resolve"):
                    self.assertEqual(job["env"]["SF_TARGET"], "${{ inputs.target }}")
        self.assertEqual(jobs["switch"]["env"]["SF_IDENTITIES"], "mint deploy")
        for name in ("fence", "barrier-check"):
            self.assertEqual(jobs[name]["env"]["SF_RECEIPT_ACCOUNT"], "${{ vars.SF_RECEIPT_ACCOUNT }}")
        for name in ("switch", "push", "verify"):
            self.assertNotIn("SF_RECEIPT_ACCOUNT", jobs[name]["env"])
        steps = {name: [s["run"].split("sf-workflow.py ", 1)[1] for s in job["steps"] if "sf-workflow.py" in s.get("run", "")]
                 for name, job in jobs.items()}
        self.assertEqual(steps["fence"], ["self-verify", "login deploy --side target", "login mint --side vault", "install age", "vault-fence"])
        self.assertEqual(steps["barrier-check"], ["self-verify", "login mint --side vault", "vault-barrier-check"])
        # deploy reads the source Terraform states on the sides deploy._init uses (trust and tailnet vault, host target).
        self.assertEqual(steps["switch"], ["self-verify", "login mint --side vault", "login deploy --side vault",
                                           "login deploy --side target", "vault-switch"])
        self.assertEqual(steps["push"], ["vault-switch-push"])
        self.assertEqual(steps["verify"], ["self-verify", "login deploy --side target", "login restore --side vault", "install age", "vault-verify"])
        self.assert_variants()
        # No delegation key or SAS is reachable from switch or switch_push.
        tree = ast.parse((TOOLS / "sfwf" / "vaultmove.py").read_text())
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        seen, pending = set(), ["switch", "switch_push"]
        while pending:
            name = pending.pop()
            if name in seen or name not in functions:
                continue
            seen.add(name)
            for node in ast.walk(functions[name]):
                if isinstance(node, ast.Call):
                    called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
                    self.assertNotIn(called, ("delegation_key_probe", "user_delegation_sas"), name)
                    pending.append(called)
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn("userdelegationkey", node.value.lower(), name)
        self.assertTrue({"switch", "switch_push", "source_listing", "validate_move", "switch_files", "_leak", "source_state_changes",
                         "source_state"} <= seen, seen)


# ---------------------------------------------------------------- B.2 to B.5: fence

class FenceTests(VaultMoveTestCase):
    def setUp(self):
        super().setUp()
        self.use_phase("fence")

    def fence(self):
        return self.run_deploy(vaultmove.fence)

    def sas_name(self):
        return "sas-" + RUN + "-" + ATTEMPT + ".json"

    def fence_name(self):
        return "vault-fence-" + RUN + "-" + ATTEMPT + ".json"

    def assert_no_mint(self):
        self.assertNotIn("sas", self.names())
        self.assertNotIn(("sfctl", "set-backup-credential"), self.commands())
        self.assertFalse([e for e in self.log if e[0] == "write"], self.log)

    def test_fence_mints_delivers_and_writes_receipt(self):
        self.assertIsNone(self.fence(), self.stdout)
        order = [self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1]), self.at("command", "sf-host-agent", "status"),
                 self.at("command", "sfctl", "status"), self.at("command", "sfctl", "health")]
        order.append(self.index(lambda e: e == ("vm_show",), order[-1]))
        order += [self.at("sas", "cw", "mint", v.DESTINATION, "backups"), self.at("command", "sf-host-agent", "recipient"),
                  self.at("check_recipient"), self.at("encrypt", "sas"), self.at("command", "sfctl", "set-backup-credential"),
                  self.at("write", self.sas_name(), "mint", v.DESTINATION), self.at("write", self.fence_name(), "mint", v.DESTINATION)]
        self.assertNotIn(-1, order)
        self.assertEqual(order, sorted(order), self.log)
        self.assertTrue(self.log[self.at("command", "sfctl", "set-backup-credential")][2]["canary"])
        self.assertEqual(set(self.accounts()), {v.DESTINATION}, self.log)
        self.assertEqual(self.plaintexts[0].decode().splitlines()[1].split("?")[0],
                         "BACKUP_CONTAINER_SAS_URL=https://" + v.DESTINATION + ".blob.core.windows.net/backups")
        receipt = self.records[self.fence_name()]
        self.assertEqual((receipt["destination_account"], receipt["vm_guid"], receipt["power_restored"]), (v.DESTINATION, v.w.GUID, False))
        self.assertEqual(receipt["sas_expires_at"], self.records[self.sas_name()]["expires_at"])
        self.assertEqual(receipt["sas_expires_at"], deploy.azure.sas_expiry(self.plaintexts[0].decode().split("?")[1].strip()).isoformat())
        lines = self.stdout.splitlines()
        manifest = json.loads(lines[lines.index("FENCE MANIFEST config/receipts/vault-fence-" + TARGET + ".json") + 1])
        self.assertTrue(config.fence_manifest_valid(TARGET, manifest, v.DESTINATION))
        self.assertEqual(manifest["blob"], "receipts/" + TARGET + "/" + self.fence_name())
        self.assertIn("NEXT commit config/receipts/vault-fence-" + TARGET + ".json with exactly this content through review", self.stdout)
        self.assertNotIn("stop-", " ".join(self.writes()))

    def test_fence_deallocated_vm_restored_with_destination_backup(self):
        self.power, self.services_stopped = "deallocated", True  # the daily state
        self.assertIsNone(self.fence(), self.stdout)
        start = self.at("start")
        delivery = self.at("command", "sfctl", "set-backup-credential")
        backup = self.at("command", "backup.sh", "--reason", "pre-stop")
        deallocate = self.at("deallocate")
        stop = self.index(lambda e: e[0] == "write" and e[1].startswith("stop-"))
        fence = self.at("write", self.fence_name(), "mint", v.DESTINATION)
        self.assertEqual([start, delivery, backup, deallocate, stop, fence], sorted([start, delivery, backup, deallocate, stop, fence]), self.log)
        self.assertEqual(len([c for c in self.commands() if c[:3] == ("backup.sh", "--reason", "pre-stop")]), 1)
        self.assertEqual(self.names().count("deallocate"), 1)
        writes = self.writes()
        self.assertEqual(len([n for n in writes if n.startswith("stop-")]), 1)
        self.assertEqual(len([n for n in writes if n.startswith("backup-")]), 1)
        self.assertEqual(set(self.accounts()), {v.DESTINATION}, self.log)
        self.assertTrue(self.records[self.fence_name()]["power_restored"])
        self.assertEqual(self.power, "deallocated")
        self.assertLess(delivery, self.at("command", "sfctl", "start-services"))  # for the backup; the canary needs no application

    def test_fence_refuses_uninitialized_host(self):
        self.power = "deallocated"
        self.kit = {"last-op": None, "last-backup": None, "service-op": None, "restore-activate": True}
        self.refused(self.fence(), "host-uninitialized")
        self.assert_no_mint()
        self.assertFalse([c for c in self.commands() if c[0] == "backup.sh"])
        self.assertEqual(self.names().count("deallocate"), 1)
        self.assertIn("host-uninitialized", self.alert_kinds())
        self.assertNotIn("FENCE MANIFEST", self.stdout)
        self.assert_lapse()
        with self.subTest("an unhealthy host with a proof proceeds"):
            self.setup_world()
            self.use_phase("fence")
            self.health = {"healthy": False, "checks": {"compose": False}}
            self.assertIsNone(self.fence(), self.stdout)
            self.assertIn(self.fence_name(), self.records)

    def test_fence_refusals(self):
        def other_vm():
            self.vm = dict(self.vm, vmId=v.w.NEW_GUID)
        cases = {
            "state not fencing": (lambda: self.values.update(vault_move=v.block("none")), "vault-move-not-fencing"),
            "SF_RECEIPT_ACCOUNT missing": (lambda: os.environ.pop("SF_RECEIPT_ACCOUNT"), "receipt-account-mismatch"),
            "SF_RECEIPT_ACCOUNT names another account": (lambda: os.environ.update(SF_RECEIPT_ACCOUNT=v.DESTINATION), "receipt-account-mismatch"),
            "VM absent": (lambda: setattr(self, "vm_present", False), "vm-absent"),
            "VM identity changed between reads": (lambda: self.hooks.update(health=other_vm), "vm-identity-changed"),
            "agent unavailable": (lambda: setattr(self, "agent_present", False), "agent-unavailable"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.use_phase("fence")
                change()
                self.refused(self.fence(), reason)
                self.assert_no_mint()
        with self.subTest("recipient mismatch"):
            # deploy.deliver mints before the agent's recipient is compared (the shared delivery path); nothing is delivered.
            self.setup_world()
            self.use_phase("fence")
            self.agent_recipient = v.w.OTHER_RECIPIENT
            self.refused(self.fence(), "recipient-mismatch")
            self.assertNotIn("encrypt", self.names())
            self.assertNotIn(("sfctl", "set-backup-credential"), self.commands())
            self.assertFalse([e for e in self.log if e[0] == "write"], self.log)

    def test_cleanup_leaves_a_replacement_vm_alone(self):
        # Issue 93: the clean-up finds the VM by the target, so it stopped a VM that replaced the fenced one during the run.
        def other_vm():
            self.vm = dict(self.vm, vmId=v.w.NEW_GUID)

        def no_vm():
            self.vm_present = False

        def awaiting_restore():
            self.kit = {"last-op": None, "last-backup": None, "service-op": None, "restore-activate": True}
            other_vm()

        def after_delivery(command):
            return lambda *args, **kwargs: (command(*args, **kwargs), other_vm())[0]
        for name, hook, reason in (("before the delivery", {"health": other_vm}, "vm-identity-changed"),
                                   ("removed", {"health": no_vm}, "vm-identity-changed"),
                                   ("a new host that awaits a restore", {"start": awaiting_restore}, "host-uninitialized"),
                                   ("before the stop", None, "vm-identity-changed")):
            with self.subTest(name):
                self.setup_world()
                self.use_phase("fence")
                self.power = "deallocated"
                if hook:
                    self.hooks.update(hook)
                    self.refused(self.fence(), reason)
                else:
                    with mock.patch.object(deploy, "sas_receipt", after_delivery(deploy.sas_receipt)):
                        self.refused(self.fence(), reason)
                self.assertNotIn("deallocate", self.names())
                self.assertFalse([c for c in self.commands() if c[0] == "backup.sh"])
                self.assertEqual(len([e for e in self.log if e[0] == "tags"]), 1, self.log)  # the start of the maintenance only
                self.assertIn("the VM of this run was replaced or removed", self.stdout)
                self.assertNotIn("FENCE MANIFEST", self.stdout)
        with self.subTest("another tag on the same VM still restores the power"):
            self.setup_world()
            self.use_phase("fence")
            self.power = "deallocated"
            self.hooks.update(health=lambda: self.tags.update({"sf-delivery-recipient": "other"}))
            self.refused(self.fence(), "vm-identity-changed")
            self.assertEqual(self.power, "deallocated")
            self.assert_lapse()


# ---------------------------------------------------------------- B.6: barrier-check

class BarrierCheckTests(VaultMoveTestCase):
    def setUp(self):
        super().setUp()
        self.use_phase("barrier-check")
        self.fenced()
        self.patch(mock.patch.dict(os.environ, SF_JOB_CONTEXT=json.dumps({"workflow_sha": "c" * 40})))
        self.patch(mock.patch.object(azure, "_login_entry", side_effect=self.login))

    def login(self, target, identity=None, side="target"):
        self.log.append(("login", identity or "mint", side))
        return {"client_id": config.client_id(target, identity or "mint", side), "directory": str(self.directory)}

    def az(self, *args, target=None, identity=None, side="target", timeout=None):
        if list(args[:2]) == ["account", "get-access-token"]:
            self.log.append(("token", side))
            return {"accessToken": "fixture-token-placeholder"}
        return super().az(*args, target=target, identity=identity, side=side, timeout=timeout)

    def probe(self, code):
        def urlopen(request, timeout=None):
            self.log.append(("POST", request.full_url))
            if code == 201:
                return contextlib.nullcontext(mock.Mock(read=lambda: b"<UserDelegationKey/>"))
            raise urllib.error.HTTPError(request.full_url, code, "fixture", {}, None)
        with mock.patch.object(azure.urllib.request, "urlopen", side_effect=urlopen):
            return self.call(vaultmove.barrier_check)

    def lines(self):
        return [line for line in self.stdout.splitlines() if line.startswith("SF_BARRIER_PROBE=")]

    def test_barrier_check_prints_one_probe_line(self):
        for code, result in ((403, "denied"), (201, "allowed")):
            with self.subTest(code=code):
                self.log.clear()
                self.stdout = ""
                record = self.probe(code)
                self.assertNotIsInstance(record, Exception)
                self.assertEqual(len(self.lines()), 1, self.stdout)
                value = json.loads(self.lines()[0].split("=", 1)[1])
                self.assertEqual(set(value), {"account", "at", "attempt", "client_id", "identity", "result", "run_id", "target", "workflow_sha"})
                self.assertEqual((value["account"], value["client_id"], value["identity"], value["result"], value["run_id"], value["attempt"],
                                  value["target"], value["workflow_sha"]),
                                 (v.SOURCE_ACCOUNT, v.SOURCE_CLIENTS["mint"], "mint", result, RUN, ATTEMPT, TARGET, "c" * 40))
                self.assertEqual([e for e in self.log if e[0] == "POST"],
                                 [("POST", "https://" + v.SOURCE_ACCOUNT + ".blob.core.windows.net/?restype=service&comp=userdelegationkey")])
                self.assertTrue(all(e[0] in ("login", "token", "POST") for e in self.log), self.log)
                self.assertTrue(all(e[1:] == ("mint", "vault") for e in self.log if e[0] == "login"), self.log)
                self.assertNotIn("sas", self.names())
        with self.subTest("SF_RECEIPT_ACCOUNT names another account"):
            self.log.clear()
            self.stdout = ""
            os.environ["SF_RECEIPT_ACCOUNT"] = v.DESTINATION
            error = self.probe(403)
            self.assertIsInstance(error, context.WorkflowError)
            self.assertEqual(error.reason, "receipt-account-mismatch")
            self.assertEqual(self.log, [])
            self.assertEqual(self.lines(), [])
            os.environ["SF_RECEIPT_ACCOUNT"] = v.SOURCE_ACCOUNT
        with self.subTest("probe-unavailable"):
            self.log.clear()
            self.stdout = ""
            error = self.probe(500)
            self.assertIsInstance(error, context.WorkflowError)
            self.assertEqual(error.outcome, "probe-unavailable")
            self.assertEqual(self.lines(), [])


# ---------------------------------------------------------------- B.7 to B.11: switch and push

class SwitchTests(VaultMoveTestCase):
    def setUp(self):
        super().setUp()
        self.use_phase("switch")
        self.fenced()
        self.moved()

    def switch(self):
        return self.call(vaultmove.switch)

    def assert_recovery(self):
        lines = [line for line in self.stdout.splitlines() if line.startswith(("sf-bootstrap.sh", "dispatch ph-vault-move"))]
        self.assertEqual(lines, list(FIXED) + ["dispatch ph-vault-move phase=switch target=" + TARGET])
        parser = load_bootstrap().parser()
        for line in lines[:2]:
            parser.parse_args(shlex.split(line)[1:])
        self.assertIn("--phase barrier", self.stdout)
        self.assertIn("--phase backups", self.stdout)

    def test_switch_relists_and_pushes_nothing_itself(self):
        self.assertEqual(self.switch(), 2, self.stdout)
        self.assertEqual(self.log, [("source-list", "mint", v.SOURCE_ACCOUNT, "backups/"), ("source-list", "mint", v.SOURCE_ACCOUNT, "receipts/"),
                                    ("state-download", "deploy", "target", "examplestate", "host-" + TARGET + ".tfstate"),
                                    ("state-download", "deploy", "vault", "examplestate", "tailnet.tfstate"),
                                    ("account", "show", v.SOURCE_ACCOUNT, "backups", v.ARCHIVE),
                                    ("blob-show", "backups", v.ARCHIVE, "mint", None),
                                    ("github", "/repos/" + v.w.SOURCE + v.KIT_CONTROL + v.w.OLD)])
        self.assertIn("SWITCH VALIDATED barrier_at=" + v.BARRIER_AT + " objects=2", self.stdout)
        self.assertEqual(self.alerts, {})

    def test_switch_accepts_a_listing_of_more_than_5000_objects(self):
        # Issue 93: azure.blob_list asks for every blob, so a long listing is a complete one.
        names = ["receipts/" + TARGET + "/start-" + str(n) + "-1.json" for n in range(1000, 6001)]
        mapping = self.files["config/migration/map.json"]
        for name in names:
            self.source.append(v.listed(name, "2026-11-29T10:00:00+00:00", '"0x3"'))
            mapping["entries"][name], mapping["source_etags"][name] = name, '"0x3"'
        self.commit("config/migration/map.json", mapping)
        self.assertEqual(self.switch(), len(names) + 2, self.stdout)
        with self.subTest("the last object is still checked"):
            self.source[-1]["properties"]["etag"] = '"0x4"'
            self.refused(self.switch(), "post-barrier-write")

    def test_switch_refuses_post_barrier_creation_time(self):
        late = "receipts/" + TARGET + "/stop-60-1.json"
        self.source.append(v.listed(late, "2026-11-29T13:00:00+00:00", '"0x9"'))
        self.refused(self.switch(), "post-barrier-write")
        self.assertIn("POST-BARRIER " + late + " 2026-11-29T13:00:00+00:00", self.stdout)
        self.assertIn(("alert", "barrier-leak", RUN + "-" + ATTEMPT), self.log)
        self.assertEqual([key[1] for key in self.alerts], ["all"])
        self.assert_recovery()
        with self.subTest("a decommissioning target's receipt"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.fenced("other")
            self.moved()
            self.values["targets"]["other"] = {}
            moved = self.files["config/receipts/vault-move.json"]  # two targets: bootstrap migrates host-<target> each
            moved["states"] = {k: dict(moved["states"]["trust"]) for k in ("trust", "host-" + TARGET, "host-other", "tailnet")}
            self.commit("config/receipts/vault-move.json", moved)
            self.statuses["other"] = "decommissioning"
            self.source.append(v.listed("receipts/other/stop-61-1.json", "2026-11-29T13:00:00+00:00", '"0x8"'))
            self.refused(self.switch(), "post-barrier-write")
            self.assertIn("POST-BARRIER receipts/other/stop-61-1.json", self.stdout)
            self.assert_recovery()
        with self.subTest("an overwritten receipt: old Creation-Time, new Last-Modified and ETag"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            self.source[1] = v.listed(v.RECEIPT, "2026-11-29T10:00:00+00:00", '"0x7"', modified="2026-11-29T15:00:00+00:00")
            self.refused(self.switch(), "post-barrier-write")
            self.assertIn("POST-BARRIER " + v.RECEIPT, self.stdout)

    def test_switch_refuses_source_state_changed_since_copy(self):
        # Review: bootstrap's state phase runs before the barrier, so a host apply afterwards (ph-deploy, ph-restore,
        # ph-teardown; ph-tailnet-import for tailnet) would leave the destination snapshot the switch publishes stale.
        host = "examplestate/host-" + TARGET + ".tfstate"
        self.tfstates[host]["serial"] = 2
        self.refused(self.switch(), "vault-move-state-changed")
        self.assertIn("STATE CHANGED host-" + TARGET + " serial=2 copied=1", self.stdout)
        self.assertNotIn("SWITCH VALIDATED", self.stdout)
        with self.subTest("a new lineage at the same serial"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            self.tfstates["examplestate/tailnet.tfstate"]["lineage"] = "recreated"
            self.refused(self.switch(), "vault-move-state-changed")
            self.assertIn("STATE CHANGED tailnet serial=1 copied=1", self.stdout)
        with self.subTest("trust is not compared: the barrier applies the source trust on purpose"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            self.tfstates["examplestate/trust.tfstate"]["serial"] = 5
            self.assertEqual(self.switch(), 2, self.stdout)
        with self.subTest("an unreadable source state"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            self.failing.add("state-download")
            self.refused(self.switch(), "source-state-unavailable")
        with self.subTest("a source state without a serial"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            self.tfstates[host].pop("serial")
            self.refused(self.switch(), "source-state-unavailable")
        with self.subTest("no published source backend"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            published = self.files["bootstrap.json"]
            published["backends"].pop("host-" + TARGET)
            self.commit("bootstrap.json", published)
            self.refused(self.switch(), "vault-move-receipt-invalid")
        with self.subTest("each named host backend, skipping a decommissioned target"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.fenced("other")
            self.fenced("gone")
            self.moved()
            self.values["targets"].update(other={}, gone={})
            self.statuses.update(other="active", gone="decommissioned")
            moved = self.files["config/receipts/vault-move.json"]
            moved["states"] = {k: dict(moved["states"]["trust"]) for k in ("trust", "host-" + TARGET, "host-other", "host-gone", "tailnet")}
            self.commit("config/receipts/vault-move.json", moved)
            published = self.files["bootstrap.json"]
            published["backends"]["host-other"] = v.backend("host-other", "examplestate", v.guid(30))
            self.commit("bootstrap.json", published)
            self.tfstates["examplestate/host-other.tfstate"] = {"lineage": "fixture", "serial": 3}
            self.refused(self.switch(), "vault-move-state-changed")
            self.assertIn("STATE CHANGED host-other serial=3 copied=1", self.stdout)
            self.assertNotIn("host-gone", str(self.log))

    def test_switch_needs_an_archive_that_verify_can_restore(self):
        # Issue 93: a restore refuses a kit without restore-activate, so after such a switch verify could never finish.
        cases = {
            "an older kit": (lambda: self.kits.update({v.w.OLD: self.kits[v.w.OLD].replace("restore-activate", "other")}),
                             "vault-move-no-restorable-archive"),
            "a commit that the source does not have": (lambda: self.kits.clear(), "vault-move-no-restorable-archive"),
            "a kit that did not know its commit": (lambda: self.blob_props["metadata"].update(kit_commit="unknown"),
                                                   "vault-move-no-restorable-archive"),
            "only a canary, which holds no data": (lambda: self.blob_props["metadata"].update(reason="canary"),
                                                   "vault-move-no-restorable-archive"),
            "unreadable metadata": (lambda: self.failing.add("blob-show"), "archive-kit-unavailable"),
            "GitHub does not answer": (lambda: self.failing.add("kit-control"), "archive-kit-unavailable"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.use_phase("switch")
                self.fenced()
                self.moved()
                change()
                self.refused(self.switch(), reason)
                self.assertNotIn("SWITCH VALIDATED", self.stdout)
        with self.subTest("one newer archive is enough, and each commit is read once"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            older = ["backups/paperclip-hermes-20261128T10000" + n + "Z-" + n * 32 + ".tar.age" for n in "45"]
            mapping = self.files["config/migration/map.json"]
            for n, name in enumerate(older):
                self.source.append(v.listed(name, "2026-11-29T11:0" + str(n) + ":00+00:00", '"0x3"'))
                mapping["entries"][name], mapping["source_etags"][name] = "backups/migrated/" + str(n) * 64 + ".age", '"0x3"'
            self.commit("config/migration/map.json", mapping)
            self.kits["d" * 40] = "an older kit"
            commits = {name: "d" * 40 for name in older}
            with mock.patch.object(azure, "blob_properties", side_effect=lambda t, a, c, name, **kw: (
                    {"metadata": {"kit_commit": commits.get(name, v.w.OLD)}})) as read:
                self.assertEqual(self.switch(), 4, self.stdout)
            self.assertEqual([call.args[3] for call in read.call_args_list], [older[1], older[0], v.ARCHIVE])
            self.assertEqual([e[1].rsplit("=", 1)[1] for e in self.log if e[0] == "github"], ["d" * 40, v.w.OLD])

    def test_switch_ignores_body_time(self):
        body = dict(self.backup(v.w.NOW), completed_at="2026-11-29T18:00:00+00:00")
        self.records["backup-50-1-" + "2" * 32 + ".json"] = body
        self.source[1] = v.listed(v.RECEIPT, "2026-11-29T10:00:00+00:00", '"0x2"', modified="2026-11-29T11:00:00+00:00")
        self.assertEqual(self.switch(), 2, self.stdout)
        self.assertNotIn("read", self.names())

    def test_switch_refusals(self):
        def files(path, change):
            def apply():
                value = self.files[path]
                change(value)
                self.commit(path, value)
            return apply
        receipt, mapping = "config/receipts/vault-move.json", "config/migration/map.json"
        cases = {
            "listing failure": (lambda: self.failing.add("source-list"), "source-listing-unavailable"),
            "unmapped object": (lambda: self.source.append(v.listed("receipts/" + TARGET + "/stop-62-1.json", "2026-11-29T11:00:00+00:00", '"0x6"')),
                                "source-uncopied"),
            "receipt missing": (lambda: self.files.pop(receipt), "vault-move-receipt-invalid"),
            "map missing": (lambda: self.files.pop(mapping), "vault-move-receipt-invalid"),
            "receipt malformed": (lambda: self.commit(receipt, []), "vault-move-receipt-invalid"),
            "map malformed": (lambda: self.commit(mapping, {"entries": "x"}), "vault-move-receipt-invalid"),
            "unverified state": (files(receipt, lambda r: r["states"]["trust"].update(status="pending")), "vault-move-receipt-invalid"),
            "trust verified but no host or tailnet backend": (files(receipt, lambda r: [r["states"].pop(k) for k in ("host", "tailnet")]),
                                                              "vault-move-receipt-invalid"),
            "two targets without a host backend each": (lambda: (self.fenced("other"), self.statuses.update(other="active"), self.values["targets"].update(other={})),
                                                        "vault-move-receipt-invalid"),
            "backups completed before barrier_at": (files(receipt, lambda r: r["backups"].update(completed_at="2026-11-29T11:00:00+00:00")),
                                                    "vault-move-receipt-invalid"),
            "map barrier_at mismatch": (files(mapping, lambda m: m.update(barrier_at="2026-11-29T13:00:00+00:00")), "vault-move-receipt-invalid"),
            "map entry without source_etags": (files(mapping, lambda m: m["source_etags"].pop(v.RECEIPT)), "vault-move-receipt-invalid"),
            "target without fence or writer-absent": (lambda: self.files.pop("config/receipts/vault-fence-" + TARGET + ".json"),
                                                      "vault-move-receipt-invalid"),
            "listed object without etag": (lambda: self.source[0]["properties"].pop("etag"), "source-listing-unavailable"),
            "vault custody with no migrated keys": (lambda: self.values.update(custody="vault"), "vault-move-receipt-invalid"),
            "vault custody without a keys section": (lambda: (self.values.update(custody="vault"),
                                                              files(receipt, lambda r: r.pop("keys"))()), "vault-move-receipt-invalid"),
            "archive entry outside backups/migrated/": (files(mapping, lambda m: m["entries"].update({v.ARCHIVE: "backups/" + "3" * 64 + ".age"})),
                                                        "vault-move-receipt-invalid"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.use_phase("switch")
                self.fenced()
                self.moved()
                change()
                self.refused(self.switch(), reason)
        with self.subTest("vault custody with migrated keys proceeds"):
            self.setup_world()
            self.use_phase("switch")
            self.fenced()
            self.moved()
            self.values.update(custody="vault")
            value = self.files["config/receipts/vault-move.json"]
            value["keys"] = {"a" * 64: {"status": "verified"}}
            self.commit("config/receipts/vault-move.json", value)
            self.assertEqual(self.switch(), 2, self.stdout)
        with self.subTest("a writer-absent target needs no fence"):
            self.setup_world()
            self.use_phase("switch")
            self.moved()
            value = self.files["config/receipts/vault-move.json"]
            value["barrier"]["writer_absent"] = [TARGET]
            self.commit("config/receipts/vault-move.json", value)
            self.assertEqual(self.switch(), 2, self.stdout)

    def test_switch_push_rewrites_config_only(self):
        self.use_phase("push")
        self.target_tenant = v.VAULT_TENANT
        self.values["backup_writers_enabled"] = False
        pushed = []
        github = []

        def fake_github(path, *args, **kwargs):
            github.append(path)
            if "/git/matching-refs/heads/" in path:
                return []
            raise AssertionError(path)
        with mock.patch.object(context, "github", side_effect=fake_github), \
                mock.patch.object(vaultmove.pushmod, "push_branch", side_effect=lambda b, f, refresh=False: pushed.append((b, f, refresh))):
            files = self.call(vaultmove.switch_push)
        self.assertNotIsInstance(files, Exception, self.stdout)
        self.assertEqual(len(pushed), 1)
        branch, content, refresh = pushed[0]
        self.assertEqual((branch, refresh), ("sf/vault-switch", False))
        self.assertEqual(set(content), {"config/instance.tfvars.json", "config/targets/" + TARGET + ".json", "bootstrap.json"})
        self.assertFalse([path for path in content if path.startswith(".github")])
        instance = json.loads(content["config/instance.tfvars.json"])
        self.assertEqual((instance["vault_subscription_id"], instance["vault_tenant_id"], instance["state_account_name"],
                          instance["vault_move"]["state"]), (v.guid(20), v.VAULT_TENANT, "destinationstate", "switched"))
        # The barrier's backup_writers_enabled=false belongs to the source trust; the destination keeps its writers.
        self.assertNotIn("backup_writers_enabled", instance)
        target = json.loads(content["config/targets/" + TARGET + ".json"])
        self.assertEqual(target["client_ids"]["vault"], v.DESTINATION_CLIENTS)
        self.assertEqual(self.log, [])
        self.assertIn("NEXT review and merge sf/vault-switch; then set SF_RECEIPT_ACCOUNT to " + v.DESTINATION, self.stdout)
        with self.subTest("an invalid receipt refuses with no push"):
            pushed.clear()
            self.files.pop("config/receipts/vault-move.json")
            with mock.patch.object(context, "github", side_effect=fake_github), \
                    mock.patch.object(vaultmove.pushmod, "push_branch", side_effect=lambda *a, **k: pushed.append(a)):
                self.refused(self.call(vaultmove.switch_push), "vault-move-receipt-invalid")
            self.assertEqual(pushed, [])
        with self.subTest("vault custody with no migrated keys refuses with no push"):
            pushed.clear()
            self.moved()
            self.values.update(custody="vault")
            with mock.patch.object(context, "github", side_effect=fake_github), \
                    mock.patch.object(vaultmove.pushmod, "push_branch", side_effect=lambda *a, **k: pushed.append(a)):
                self.refused(self.call(vaultmove.switch_push), "vault-move-receipt-invalid")
            self.assertEqual(pushed, [])

    def push(self):
        """Run switch_push with GitHub faked: (result or error, pushed files or None)."""
        self.use_phase("push")
        pushed = []

        def fake_github(path, *args, **kwargs):
            if "/git/matching-refs/heads/" in path:
                return []
            raise AssertionError(path)
        with mock.patch.object(context, "github", side_effect=fake_github), \
                mock.patch.object(vaultmove.pushmod, "push_branch", side_effect=lambda b, f, refresh=False: pushed.append(f)):
            result = self.call(vaultmove.switch_push)
        return result, (pushed[0] if pushed else None)

    def test_switch_push_moves_target_side_identities(self):
        # Review 4829541473: in the vault's tenant the source vault identities are also client_ids.target, and the old
        # trust destroy deletes them; the switch must move the target side to the destination's identities too.
        self.target_tenant = v.VAULT_TENANT
        result, files = self.push()
        self.assertNotIsInstance(result, Exception, self.stdout)
        target = json.loads(files["config/targets/" + TARGET + ".json"])
        self.assertEqual(target["client_ids"]["target"], {k: c for k, c in v.DESTINATION_CLIENTS.items() if k != "mint"})
        self.assertFalse(set(target["client_ids"]["target"].values()) & set(v.SOURCE_CLIENTS.values()))
        with self.subTest("a target outside the vault's tenant refuses with no push"):
            self.target_tenant = None
            result, files = self.push()
            self.refused(result, "vault-move-target-tenant")
            self.assertIsNone(files)

    def test_switch_push_refuses_unaccepted_host_deallocator_role(self):
        # Review 4830368629: the switch moves client_ids.target to the destination deploy identity, whose RBAC
        # Administrator condition must accept the host's (source trust's) deallocator role, or teardown cannot delete it.
        self.target_tenant = v.VAULT_TENANT
        source_role = "/subscriptions/" + v.guid(1) + "/providers/Microsoft.Authorization/roleDefinitions/" + v.guid(50)
        own_role = "/subscriptions/" + v.guid(1) + "/providers/Microsoft.Authorization/roleDefinitions/" + v.guid(51)
        self.commit("config/host-" + TARGET + ".tfvars.json", {"vm_size": "Standard_B2as_v2", "deallocator_role_id": source_role})
        result, files = self.push()
        self.refused(result, "vault-move-deallocator-role")
        self.assertIsNone(files)
        self.assertIn("apply the destination trust again", str(result))
        # Review: the source instance file's list is the source trust's (the barrier source trust apply records it), so
        # it never shows that the destination trust accepts the role.
        self.values["host_deallocator_role_ids"] = [source_role]
        entry = {"vault_subscription_id": v.guid(20), "deallocator_role_id": own_role, "accepted_role_ids": [own_role]}
        for name, receipt in (("no receipt", None),
                              ("the source trust's entry only", {"examplestate": dict(entry, vault_subscription_id=v.guid(30),
                                                                                       accepted_role_ids=[own_role, source_role])}),
                              ("destination entry without the source role", {"destinationstate": entry}),
                              ("destination entry for another subscription", {"destinationstate": dict(
                                  entry, vault_subscription_id=v.guid(30), accepted_role_ids=[own_role, source_role])})):
            with self.subTest(name):
                self.files.pop(vaultmove.TRUST_ROLES_PATH, None)
                if receipt is not None:
                    self.commit(vaultmove.TRUST_ROLES_PATH, receipt)
                result, files = self.push()
                self.refused(result, "vault-move-deallocator-role")
                self.assertIsNone(files)
        self.commit(vaultmove.TRUST_ROLES_PATH, {"destinationstate": dict(entry, accepted_role_ids=[own_role, source_role])})
        result, files = self.push()
        self.assertNotIsInstance(result, Exception, self.stdout)
        self.assertEqual(json.loads(files["config/instance.tfvars.json"])["host_deallocator_role_ids"], [source_role])

    def test_switch_push_refuses_when_host_inputs_are_unreadable(self):
        # Review: only an absent host input (404) means "no guardrail assignment"; a transient read failure must refuse,
        # not skip the host's deallocator role check.
        self.target_tenant = v.VAULT_TENANT
        source_role = "/subscriptions/" + v.guid(1) + "/providers/Microsoft.Authorization/roleDefinitions/" + v.guid(50)
        self.commit("config/host-" + TARGET + ".tfvars.json", {"vm_size": "Standard_B2as_v2", "deallocator_role_id": source_role})
        host = "config/host-" + TARGET + ".tfvars.json"
        real = config.load

        def load(path):
            if path == host:
                raise config.ConfigError("configuration unavailable or malformed: " + path)
            return real(path)
        with mock.patch.object(config, "load", side_effect=load):
            result, files = self.push()
        self.refused(result, "vault-move-deallocator-role")
        self.assertIsNone(files)
        with self.subTest("an absent host input has no guardrail assignment"):
            def absent(path):
                if path == host:
                    raise config.ConfigMissing("configuration absent: " + path)
                return real(path)
            with mock.patch.object(config, "load", side_effect=absent):
                result, files = self.push()
            self.assertNotIsInstance(result, Exception, self.stdout)
            self.assertIsNotNone(files)

    def test_switch_push_publishes_destination_backends(self):
        # Review 4829541615: plan.init and deploy._init read bootstrap.json backends; the switch must repoint them to
        # the destination backends the receipt verified.
        self.target_tenant = v.VAULT_TENANT
        result, files = self.push()
        self.assertNotIsInstance(result, Exception, self.stdout)
        published = json.loads(files["bootstrap.json"])
        self.assertEqual(published["operator_login"], "example-operator")
        self.assertEqual(published["backends"], {"trust": v.backend("trust"), "tailnet": v.backend("tailnet"),
                                                 "host-" + TARGET: v.backend("host")})
        for key, change in (("tailnet", {"storage_account_name": "examplestate"}), ("trust", {"subscription_id": v.guid(30)}),
                            ("host", {"container_name": "other"}), ("tailnet", {"access_key": "x"})):
            with self.subTest(key=key, change=change):
                receipt = v.move_receipt()
                receipt["states"][key]["backend"].update(change)
                self.commit("config/receipts/vault-move.json", receipt)
                result, files = self.push()
                self.refused(result, "vault-move-receipt-invalid")
                self.assertIsNone(files)
        with self.subTest("no published bootstrap.json refuses"):
            self.moved()
            self.files.pop("bootstrap.json")
            result, files = self.push()
            self.refused(result, "vault-move-receipt-invalid")
            self.assertIsNone(files)

    def test_switch_push_refuses_a_host_backend_outside_the_target(self):
        # Issue 93: plan.backend_settings refuses such a backend, so after the merge every ph-plan and ph-deploy would stop.
        self.target_tenant = v.VAULT_TENANT
        for change in ({"subscription_id": v.guid(20)}, {"tenant_id": v.guid(30)}, {"subscription_id": "not-a-guid"}):
            with self.subTest(change):
                receipt = v.move_receipt()
                receipt["states"]["host"]["backend"].update(change)
                self.commit("config/receipts/vault-move.json", receipt)
                result, files = self.push()
                self.refused(result, "vault-move-host-backend")
                self.assertIsNone(files)
                self.assertIn("config/targets/" + TARGET + ".json", str(result))
        with self.subTest("the tools accept the backend that the switch publishes"):
            self.moved()
            result, files = self.push()
            self.assertNotIsInstance(result, Exception, self.stdout)
            backends = json.loads(files["bootstrap.json"])["backends"]
            with mock.patch.object(deploy.plan, "instance_setting", return_value=backends):
                self.assertEqual(deploy.plan.backend_settings("host-" + TARGET, TARGET, "target"), v.backend("host"))

    def test_switch_push_moves_custody_key_versions(self):
        # Review 4829541673: after the switch the destination restore identity cannot read the source Key Vault, so
        # config/age-keys.json must name the destination versions bootstrap --phase keys recorded.
        self.target_tenant = v.VAULT_TENANT
        self.values.update(custody="vault")
        destination_uri = "https://kv-destination.vault.azure.net/secrets/age-" + v.rw.BACKUP_FP + "/" + "e" * 32
        receipt = v.move_receipt()
        receipt["keys"] = {v.rw.BACKUP_FP: {"source_version_uri": v.rw.VERSION_URI, "destination_version_uri": destination_uri,
                                            "recipient": v.rw.BACKUP_RECIPIENT}}
        self.commit("config/receipts/vault-move.json", receipt)
        result, files = self.push()
        self.assertNotIsInstance(result, Exception, self.stdout)
        keys = json.loads(files["config/age-keys.json"])
        self.assertEqual(keys, {v.rw.BACKUP_FP: dict(self.age_keys[v.rw.BACKUP_FP], version_uri=destination_uri)})
        for field, value in (("source_version_uri", "https://examplevault.vault.azure.net/secrets/age-" + v.rw.BACKUP_FP + "/" + "0" * 32),
                             ("destination_version_uri", v.rw.VERSION_URI),
                             ("destination_version_uri", "https://kv-destination.vault.azure.net/secrets/age-other/" + "e" * 32),
                             ("recipient", "age1" + "y" * 58)):
            with self.subTest(field=field, value=value):
                changed = copy.deepcopy(receipt)
                changed["keys"][v.rw.BACKUP_FP][field] = value
                self.commit("config/receipts/vault-move.json", changed)
                result, files = self.push()
                self.refused(result, "vault-move-receipt-invalid")
                self.assertIsNone(files)
        with self.subTest("operator custody publishes no key map"):
            self.values.update(custody="operator")
            self.commit("config/receipts/vault-move.json", receipt)
            result, files = self.push()
            self.assertNotIsInstance(result, Exception, self.stdout)
            self.assertNotIn("config/age-keys.json", files)

    def test_switch_push_publishes_destination_vault(self):
        # Review 4830368439: bootstrap age-key takes its Key Vault from bootstrap.json (vault_info); a rotation after the
        # switch must write the key to the destination vault, which the destination restore identity can read.
        self.target_tenant = v.VAULT_TENANT
        self.values.update(custody="vault")
        destination_uri = "https://kv-destination.vault.azure.net/secrets/age-" + v.rw.BACKUP_FP + "/" + "e" * 32
        receipt = v.move_receipt()
        receipt["keys"] = {v.rw.BACKUP_FP: {"source_version_uri": v.rw.VERSION_URI, "destination_version_uri": destination_uri,
                                            "recipient": v.rw.BACKUP_RECIPIENT}}
        self.commit("config/receipts/vault-move.json", receipt)
        self.commit("bootstrap.json", {"operator_login": "example-operator", "backends": copy.deepcopy(v.SOURCE_BACKENDS),
                                       "subscription": v.guid(30), "vault_subscription": v.guid(30), "backup_account": v.SOURCE_ACCOUNT,
                                       "staging_account": v.SOURCE_STAGING, "key_vault_name": "examplevault",
                                       "key_vault_id": "/subscriptions/" + v.guid(30) + "/resourceGroups/rg-example-vault"
                                                       "/providers/Microsoft.KeyVault/vaults/examplevault"})
        result, files = self.push()
        self.assertNotIsInstance(result, Exception, self.stdout)
        published = json.loads(files["bootstrap.json"])
        self.assertEqual({key: published[key] for key in ("subscription", "vault_subscription", "backup_account", "staging_account",
                                                           "key_vault_name", "key_vault_id")},
                         {"subscription": v.guid(20), "vault_subscription": v.guid(20), "backup_account": v.DESTINATION,
                          "staging_account": v.DESTINATION_STAGING, "key_vault_name": "kv-destination", "key_vault_id": v.DESTINATION_VAULT_ID})
        self.assertEqual(published["operator_login"], "example-operator")
        other = "/subscriptions/" + v.guid(20) + "/resourceGroups/rg-destination-vault/providers/Microsoft.KeyVault/vaults/kv-other"
        for field, value in (("subscription", v.guid(30)), ("backup_account", "otherbackups"), ("state_account", "otherstate"),
                             ("key_vault_id", other), ("key_vault_name", "kv-other"),
                             ("key_vault_id", v.DESTINATION_VAULT_ID.replace(v.guid(20), v.guid(30)))):
            with self.subTest(field=field, value=value):
                changed = copy.deepcopy(receipt)
                changed["destination"][field] = value
                self.commit("config/receipts/vault-move.json", changed)
                result, files = self.push()
                self.refused(result, "vault-move-receipt-invalid")
                self.assertIsNone(files)
        with self.subTest("a receipt without the recorded destination refuses"):
            changed = copy.deepcopy(receipt)
            del changed["destination"]
            self.commit("config/receipts/vault-move.json", changed)
            result, files = self.push()
            self.refused(result, "vault-move-receipt-invalid")
            self.assertIsNone(files)


# ---------------------------------------------------------------- B.12: verify

class VerifyTests(VaultMoveTestCase):
    def setUp(self):
        super().setUp()
        self.ready()

    def ready(self):
        self.use_phase("verify")
        self.values["vault_move"] = v.block("switched")
        self.moved()
        self.rebuilt()
        self.use_delivery()
        self.stage_after = 1

    def verify(self):
        return self.run_deploy(vaultmove.verify)

    def test_verify_restores_from_destination(self):
        self.assertIsNone(self.verify(), self.stdout)
        properties = self.at("blob-show", "backups", v.MIGRATED, "restore")
        inventory = self.at("inventory", "restore", v.DESTINATION)
        maintenance = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1])
        meta = self.index(lambda e: e[:3] == ("blob-show", "backups", v.MIGRATED) and e[3] == "restore", inventory)
        check = self.index(lambda e: e[0] == "check_recipient", maintenance)
        poll = self.index(lambda e: e[0] == "staging-list" and e[1] == "restore" and e[2] == v.DESTINATION_STAGING)
        sas = self.index(lambda e: e[:5] == ("sas", "r", "restore", v.DESTINATION_STAGING, v.rw.STAGING))
        deliver = self.at("deliver")
        restored = self.index(lambda e: e[0] == "command" and e[1][0] == "restore.sh")
        order = [properties, inventory, meta, maintenance, check, poll, sas, deliver, restored]
        self.assertNotIn(-1, order, self.log)
        self.assertEqual(order, sorted(order), self.log)
        shows = [e for e in self.log if e[0] == "account" and e[3] == "backups"]
        self.assertTrue(shows)
        self.assertTrue(all(e[2] == v.DESTINATION and e[4] == v.MIGRATED for e in shows), shows)
        self.assertNotIn(v.SOURCE_ACCOUNT, self.accounts())
        self.assertNotIn(v.SOURCE_STAGING, self.accounts())
        lines = self.stdout.splitlines()
        manifest = json.loads(lines[lines.index("VERIFY MANIFEST config/receipts/vault-move-verify-" + TARGET + ".json") + 1])
        self.assertEqual(set(manifest), vaultmove.VERIFY_KEYS)
        self.assertTrue(vaultmove.verify_manifest_valid(TARGET, manifest, v.DESTINATION, v.migration_map()["entries"]))

    def test_vault_move_verify_records_the_migrated_backup(self):
        self.kit["last-restore"] = None
        self.assertIsNone(self.verify(), self.stdout)
        argv = [c for c in self.commands() if c[0] == "restore.sh"]
        self.assertEqual(len(argv), 1, self.log)
        self.assertEqual(argv[0][-4:], ("--blob", v.MIGRATED, "--vm-id", self.vm["id"]))
        self.assertEqual(self.kit["last-restore"]["blob"], v.MIGRATED)
        self.assertIn("VERIFY MANIFEST config/receipts/vault-move-verify-" + TARGET + ".json", self.stdout)

    def test_verify_restores_only_the_version_that_it_checked(self):
        # Issue 93: the sha256 of the receipt was compared with one version; another version would restore unchecked bytes.
        real = vaultmove.check_inventory

        def replaced(*args):
            version = real(*args)
            self.blob_props["versionId"] = "2026-11-30T11:00:00.1234567Z"
            return version
        with mock.patch.object(vaultmove, "check_inventory", side_effect=replaced):
            self.refused(self.verify(), "blob-metadata-invalid")
        self.assertFalse([e for e in self.log if e[0] in ("start", "tags", "command")], self.log)
        self.assertNotIn("VERIFY MANIFEST", self.stdout)

    def test_ph_restore_reads_an_older_archive_under_its_migrated_name(self):
        # Issue 93: the operator dispatches the name that the receipts give; only the reads from the vault use the new one.
        def ready():
            self.setup_world()
            self.workflow = "ph-restore.yml"
            self.use_phase("restore")
            self.values["vault_move"] = v.block("switched")
            self.moved()
            self.inputs["blob"] = v.ARCHIVE
            self.rebuilt()
            self.use_delivery()
            self.stage_after, self.kit["last-restore"] = 1, None
        for custody in ("operator", "vault"):
            with self.subTest(custody):
                ready()
                self.values["custody"] = custody
                self.inputs["accept_runner_exposure"] = custody == "vault"
                self.assertIsNone(self.run_deploy(restore.restore), self.stdout)
                reads = [e for e in self.log if e[0] in ("blob-show", "blob-download") and e[1] == "backups"]
                self.assertEqual({e[2] for e in reads}, {v.MIGRATED})
                self.assertEqual("blob-download" in {e[0] for e in reads}, custody == "vault")
                self.assertEqual(" --blob " + v.MIGRATED + " --version " in self.stdout, custody == "operator")
                argv = [c for c in self.commands() if c[0] == "restore.sh"]
                self.assertEqual(argv[0][-4:], ("--blob", v.ARCHIVE, "--vm-id", self.vm["id"]))
                self.assertEqual(self.kit["last-restore"]["blob"], v.ARCHIVE)
                start = len(self.log)
                self.assertIsNone(self.run_deploy(restore.restore), "a repeated dispatch continues after the import: " + self.stdout)
                self.assertFalse([e for e in self.log[start:] if e[0] == "command" and e[1][0] == "restore.sh"])
        with self.subTest("a switched instance without a valid map refuses before any change"):
            ready()
            self.commit("config/migration/map.json", {"entries": {}})
            self.refused(self.run_deploy(restore.restore), "vault-move-map-invalid")
            self.assertFalse([e for e in self.log if e[0] in ("start", "tags", "command")], self.log)

    def test_verify_refusals(self):
        cases = {
            "staged delivery unavailable": (lambda: self.patch(mock.patch.object(restore, "staged_delivery", lambda target: None)),
                                            "restore-fetch-unavailable"),
            "state fencing": (lambda: self.values.update(vault_move=v.block("fencing")), "vault-move-not-switched"),
            "blob not in the map": (lambda: self.inputs.update(blob="backups/migrated/" + "4" * 64 + ".age"), "vault-move-receipt-invalid"),
            "a PR9 archive name": (lambda: self.inputs.update(blob=v.rw.BLOB), "invalid-input"),
            "drill mismatch": (lambda: self.inputs.update(drill=True), "invalid-input"),
            "vault custody without accept_runner_exposure": (lambda: self.values.update(custody="vault"), "runner-exposure-not-accepted"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.ready()
                change()
                self.refused(self.verify(), reason)
                self.assertNotIn("VERIFY MANIFEST", self.stdout)

        def receipt(change):
            def apply():
                value = self.files["config/receipts/vault-move.json"]
                change(value)
                self.commit("config/receipts/vault-move.json", value)
            return apply
        record = json.dumps([v.ARCHIVE, "archive-version"])
        # 6.8 step 2: each refuses vault-move-receipt-invalid before maintenance and before any restore step.
        inventory = {
            "destination version differs from the receipt": lambda: self.blob_props.update(versionId="2026-11-30T11:00:00.1234567Z"),
            "destination metadata names another target": lambda: self.blob_props["metadata"].update(target="other"),
            "destination bytes differ from the receipt sha256": lambda: setattr(self, "ciphertext", self.ciphertext + b"x"),
            "receipt sha256 malformed": receipt(lambda r: r["blobs"][record].update(sha256="A" * 64)),
            "two receipt records name the blob": receipt(lambda r: r["blobs"].update({json.dumps(["backups/x.age", "v"]): dict(r["blobs"][record])})),
            "the archive missing from the destination listing": lambda: setattr(self, "destination_names", [v.RECEIPT]),
            "a receipt of the target missing from the destination listing": lambda: setattr(self, "destination_names", [v.MIGRATED]),
        }
        for name, change in inventory.items():
            with self.subTest(name):
                self.setup_world()
                self.ready()
                change()
                self.refused(self.verify(), "vault-move-receipt-invalid")
                self.assertNotIn("VERIFY MANIFEST", self.stdout)
                self.assertEqual(self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1]), -1, self.log)
                self.assertFalse([e for e in self.log if e[0] == "command"], self.log)
        with self.subTest("vault custody with accept_runner_exposure proceeds"):
            self.setup_world()
            self.ready()
            self.values.update(custody="vault")
            self.inputs["accept_runner_exposure"] = True
            error = self.verify()
            self.assertNotEqual(getattr(error, "reason", None), "runner-exposure-not-accepted", (str(error), self.log))
            self.assertIn("inventory", self.names())
        with self.subTest("ph-restore keeps its archive pattern"):
            self.setup_world()
            self.workflow = "ph-restore.yml"
            self.use_phase("restore")
            self.values.pop("vault_move")
            self.inputs["blob"] = v.MIGRATED
            self.refused(self.run_deploy(restore.restore), "invalid-input")
            self.setup_world()
            self.workflow = "ph-restore.yml"
            self.use_phase("restore")
            self.values.pop("vault_move")
            self.rebuilt()
            self.use_delivery()
            self.stage_after = 1
            self.assertIsNone(self.run_deploy(restore.restore), self.stdout)


# ---------------------------------------------------------------- B.13 to B.15: ops after the switch

class AfterSwitchOpsTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.setup_fixture()
        self.values.update(vault_subscription_id=v.guid(30), vault_tenant_id=v.VAULT_TENANT, vault_move=v.block("switched"),
                           targets={"primary": {}})
        receipt = v.move_receipt()
        archive = self.backup()["blob"]
        self.files = {"config/receipts/vault-move.json": receipt,
                      "config/migration/map.json": {"barrier_at": v.BARRIER_AT, "entries": {archive: v.MIGRATED},
                                                    "source_etags": {archive: '"0x1"'}}}
        config.SELECTIONS.clear()
        self.addCleanup(config.SELECTIONS.clear)

    def config_load(self, path):
        if path in self.files:
            return copy.deepcopy(self.files[path])
        return super().config_load(path)

    def old_trust(self, now):
        run = ops.Run("primary", "ph-ops.yml", lambda: now, self.sleep)
        ops.old_trust(run)
        return run

    def alerted(self, kind):
        return [e for e in self.log if e[0] == "alert" and e[1][0] == kind]

    def test_old_trust_destroy_raised_after_switch(self):
        verify = v.verify_manifest("primary")
        due = self.now + timedelta(days=31)
        cases = [
            ("fencing", lambda: self.values.update(vault_move=v.block("fencing")), self.now, None, False),
            ("switched without a verify manifest", lambda: None, due, "old trust retained: restore verification pending", False),
            ("within 30 days of barrier_at", lambda: self.files.update({"config/receipts/vault-move-verify-primary.json": verify}),
             self.now, "old trust retained: retention until 2026-12-29T12:00:00+00:00", False),
            ("after 30 days", lambda: self.files.update({"config/receipts/vault-move-verify-primary.json": verify}), due, None, True),
            ("wrong destination", lambda: self.files.update({"config/receipts/vault-move-verify-primary.json": dict(verify, destination_account="otherbackups")}),
             due, "old trust retained: restore verification pending", False),
            ("blob not in the map", lambda: self.files.update({"config/receipts/vault-move-verify-primary.json": dict(verify, blob="backups/migrated/" + "5" * 64 + ".age")}),
             due, "old trust retained: restore verification pending", False),
            ("extra key", lambda: self.files.update({"config/receipts/vault-move-verify-primary.json": dict(verify, note="x")}),
             due, "old trust retained: restore verification pending", False),
        ]
        for name, change, now, line, raised in cases:
            with self.subTest(name):
                self.log.clear()
                self.files.pop("config/receipts/vault-move-verify-primary.json", None)
                self.values["vault_move"] = v.block("switched")
                change()
                run = self.old_trust(now)
                self.assertEqual(bool(self.alerted("old-trust-destroy")), raised, self.log)
                if raised:
                    self.assertEqual(self.alerted("old-trust-destroy")[0][1][2], "vault-move")
                    self.assertIn("Vault migration", self.alerted("old-trust-destroy")[0][1][4])
                    # Review: the alert reads only the committed host input, so it asks for the ph-deploy first.
                    self.assertIn("Confirm a successful ph-deploy for each repointed active host",
                                  self.alerted("old-trust-destroy")[0][1][4])
                    # Issue 93: prevent_destroy stops the destroy, so the alert must not ask for it or for the flag.
                    self.assertIn("keep the old trust, leave this issue open and do not set vault_move.old_trust_destroyed.",
                                  self.alerted("old-trust-destroy")[0][1][4])
                if line:
                    self.assertIn(line, run.lines)
                if name == "fencing":
                    self.assertEqual(run.lines, [])
        with self.subTest("old_trust_destroyed resolves"):
            self.log.clear()
            self.values["vault_move"] = v.block("switched", old_trust_destroyed=True)
            run = self.old_trust(due)
            self.assertIn(("resolve", ("old-trust-destroy", "primary", "vault-move")), self.log)
            self.assertIn("old trust: destroyed", run.lines)
            self.assertEqual(self.alerted("old-trust-destroy"), [])
        with self.subTest("decommissioned host with unreadable host inputs"):
            # Review: status comes before the host inputs, as in the switch; a decommissioned host never blocks.
            self.log.clear()
            self.values["vault_move"] = v.block("switched")
            self.files["config/receipts/vault-move-verify-primary.json"] = verify

            def load(path):
                if path == "config/host-primary.tfvars.json":
                    raise config.ConfigError("configuration unavailable or malformed")
                return self.config_load(path)
            with mock.patch.object(config, "load", side_effect=load), \
                    mock.patch.object(config, "target", return_value={"status": "decommissioned"}):
                run = self.old_trust(due)
            self.assertTrue(self.alerted("old-trust-destroy"), (self.log, run.lines))
            self.assertNotIn("old trust retained: host primary inputs unavailable", run.lines)

    def test_old_trust_destroy_waits_for_the_deallocator_repoint(self):
        # Review: the old trust destroy deletes the source trust's SF VM Deallocator role, which Azure refuses while a
        # host's guardrail assignment uses it, and a rebuild would then name a deleted role.
        source_role = "/subscriptions/" + v.guid(1) + "/providers/Microsoft.Authorization/roleDefinitions/" + v.guid(50)
        own_role = "/subscriptions/" + v.guid(1) + "/providers/Microsoft.Authorization/roleDefinitions/" + v.guid(51)
        entry = {"vault_subscription_id": v.guid(20), "deallocator_role_id": own_role, "accepted_role_ids": sorted([own_role, source_role])}
        retained = "old trust retained: host primary deallocator_role_id is not the destination trust's role"
        self.files["config/receipts/vault-move-verify-primary.json"] = v.verify_manifest("primary")
        due = self.now + timedelta(days=31)
        cases = [("host on the source role", source_role, {"destinationstate": entry}, "active", False),
                 ("no destination trust receipt", own_role, None, "active", False),
                 ("the source trust's entry only", own_role, {"examplestate": dict(entry, vault_subscription_id=v.guid(30))}, "active", False),
                 ("host repointed", own_role, {"destinationstate": entry}, "active", True),
                 ("decommissioned host on the source role", source_role, {"destinationstate": entry}, "decommissioned", True)]
        for name, role, receipt, status, raised in cases:
            with self.subTest(name):
                self.log.clear()
                self.files["config/host-primary.tfvars.json"] = {"deallocator_role_id": role}
                self.files.pop(vaultmove.TRUST_ROLES_PATH, None)
                if receipt is not None:
                    self.files[vaultmove.TRUST_ROLES_PATH] = receipt
                with mock.patch.object(config, "target", return_value={"status": status}):
                    run = self.old_trust(due)
                self.assertEqual(bool(self.alerted("old-trust-destroy")), raised, self.log)
                if not raised:
                    self.assertIn(retained, run.lines)

    def test_old_trust_destroy_withheld_when_host_inputs_are_unreadable(self):
        # Review: a transient read failure of a host input must keep old-trust-destroy withheld; only an absent host
        # input (404) means the host has no guardrail assignment.
        own_role = "/subscriptions/" + v.guid(1) + "/providers/Microsoft.Authorization/roleDefinitions/" + v.guid(51)
        self.files["config/receipts/vault-move-verify-primary.json"] = v.verify_manifest("primary")
        self.files[vaultmove.TRUST_ROLES_PATH] = {"destinationstate": {"vault_subscription_id": v.guid(20), "deallocator_role_id": own_role,
                                                                       "accepted_role_ids": [own_role]}}
        due = self.now + timedelta(days=31)
        for name, error, raised in (("transient error", config.ConfigError("configuration unavailable or malformed"), False),
                                    ("absent host input", config.ConfigMissing("configuration absent"), True)):
            with self.subTest(name):
                self.log.clear()

                def load(path, error=error):
                    if path == "config/host-primary.tfvars.json":
                        raise error
                    return self.config_load(path)
                with mock.patch.object(config, "load", side_effect=load), \
                        mock.patch.object(config, "target", return_value={"status": "active"}):
                    run = self.old_trust(due)
                self.assertEqual(bool(self.alerted("old-trust-destroy")), raised, self.log)
                if not raised:
                    self.assertIn("old trust retained: host primary inputs unavailable", run.lines)

    def test_destination_dead_man_after_switch(self):
        accounts = []
        records = [("stop-90-1.json", dict(target="primary", vm_id=RESOURCE, stop_operation_id="90-1", stopped_at=self.now.isoformat()))]

        def read(target, **kwargs):
            accounts.append(ops.account(target))
            return copy.deepcopy(records)
        self.started = self.now - timedelta(hours=2)
        with mock.patch.object(ops, "read_receipts", side_effect=read):
            run = ops.Run("primary", "ph-ops.yml", lambda: self.now, self.sleep)
            run.vm, run.power = self.vm, "running"
            result = ops.dead_man(run)
        self.assertEqual(set(accounts), {v.DESTINATION})
        self.assertEqual(len(result["unmatched_stops"]), 1)
        self.assertTrue([e for e in self.log if e[0] == "alert" and e[1][:3] == ("dead-man", "primary", "stop-90-1")], self.log)

    def test_receipts_resolve_through_map_after_switch(self):
        stopped = dict(target="primary", vm_id=RESOURCE, stop_operation_id="90-1", stopped_at=self.now.isoformat())
        backed = self.backup(pre_stop="true", stop_operation_id="90-1", completed_at=(self.now - timedelta(minutes=5)).isoformat())
        self.records = [("stop-90-1.json", stopped), (backed["backup_id"] + ".json", backed)]
        resolved = []
        real = receipts.resolve

        def resolve(name, migration_map=None):
            value = real(name, migration_map)
            if migration_map is not None:
                resolved.append((name, value))
            return value
        self.started = self.now - timedelta(hours=2)
        with mock.patch.object(receipts, "resolve", side_effect=resolve):
            run = ops.Run("primary", "ph-ops.yml", lambda: self.now, self.sleep)
            run.vm, run.power = self.vm, "running"
            result = ops.dead_man(run)
        self.assertEqual(resolved, [(backed["blob"], v.MIGRATED)])
        self.assertEqual(result["unmatched_stops"], [])
        with self.subTest("a malformed map while switched"):
            self.files["config/migration/map.json"] = {"barrier_at": v.BARRIER_AT, "entries": {backed["blob"]: "backups/other.age"}}
            run = ops.Run("primary", "ph-ops.yml", lambda: self.now, self.sleep)
            run.vm, run.power = self.vm, "running"
            with self.assertRaises(context.WorkflowError) as caught:
                ops.dead_man(run)
            self.assertEqual(caught.exception.reason, "vault-move-map-invalid")


# ---------------------------------------------------------------- B.16

class RunOrderDocsTests(unittest.TestCase):
    """The documented fence and verify dispatches carry drill=true for the drill target (read_inputs refuses otherwise),
    and the documented switch says the pushed config drops backup_writers_enabled and why it holds deploy (only for the
    state lineage and serial read, because plan has no ph-vault-move federation; one deploy principal per side)."""

    DOCS = (TOOLS.parent / "bootstrap" / "README.md", ROOT / "docs" / "adr" / "0001-azure-deployment.md")

    def steps(self, path):
        """The numbered run-order items of the vault-move section (an item ends at the next item or a blank line)."""
        text = path.read_text()
        return [item for item in re.split(r"\n(?=\d+\. )|\n\n", text) if re.match(r"\d+\. ", item)]

    def test_fence_verify_and_switch_steps(self):
        for path in self.DOCS:
            steps = self.steps(path)
            for phase in ("fence", "verify"):
                with self.subTest(doc=path.name, phase=phase):
                    found = [item for item in steps if "`ph-vault-move phase=" + phase + " target=<t>" in item]
                    self.assertEqual(len(found), 1, path.name)
                    self.assertIn("`drill=true` when `<t>` is the configured drill target", " ".join(found[0].split()))
            with self.subTest(doc=path.name, phase="switch"):
                found = [item for item in steps if "phase=switch" in item and "sf/vault-switch" in item]
                self.assertEqual(len(found), 1, path.name)
                self.assertIn("`config/instance.tfvars.json` drops `backup_writers_enabled`", " ".join(found[0].split()))
            with self.subTest(doc=path.name, phase="switch", check="deploy held only for the state read"):
                found = [item for item in steps if "phase=switch" in item and "STATE CHANGED" in item]
                self.assertEqual(len(found), 1, path.name)
                step = " ".join(found[0].split())
                self.assertIn("holds `deploy` on both sides only for this lineage and serial read", step)
                self.assertIn("because `plan` has no `ph-vault-move` federation", step)
                self.assertIn("one deploy principal per side", step)


    def test_destination_directory_and_old_trust_steps(self):
        """Issue 93: trust overwrites the configuration of its directory, and prevent_destroy stops a destroy of the old trust."""
        steps = [" ".join(item.split()) for item in self.steps(self.DOCS[0])]
        (first,) = [item for item in steps if item.startswith("1. ") and "fill `vault_move.destination`" in item]
        self.assertIn("If a target there has `rg_managed_by` `trust`, which is the default, or no `rg_managed_by`, stop here", first)
        self.assertIn("make a separate instance directory for the destination", first)
        self.assertIn("`trust` command with `--instance-dir` naming the copy", first)
        (last,) = [item for item in steps if item.startswith("10. Old trust:")]
        self.assertIn("do not set `vault_move.old_trust_destroyed` to `true`", last)
        module = (TOOLS.parent / "terraform" / "modules" / "trust" / "main.tf").read_text()
        protected = [match for block in re.split(r"\n(?=resource )", module) if "prevent_destroy = true" in block
                     for match in re.findall(r'\Aresource "(\w+)" "(\w+)"', block)]
        self.assertEqual(len(protected), module.count("prevent_destroy = true"))
        for kind, name in protected:
            self.assertIn("`" + kind + "." + name + "`", last)


class EntryPointTests(unittest.TestCase):
    def test_workflow_entry_points(self):
        cli = load_cli()
        names = {"vault-fence": "fence", "vault-barrier-check": "barrier_check", "vault-switch": "switch",
                 "vault-switch-push": "switch_push", "vault-verify": "verify"}
        for command, function in names.items():
            with self.subTest(command=command, outcome="reached"):
                with mock.patch.object(vaultmove, function) as called:
                    self.assertEqual(cli.main([command]), 0)
                called.assert_called_once_with()
            with self.subTest(command=command, outcome="arbitrary exception"):
                error = io.StringIO()
                with mock.patch.object(vaultmove, function, side_effect=RuntimeError("token=fixture-secret")), contextlib.redirect_stderr(error):
                    self.assertEqual(cli.main([command]), 1)
                self.assertEqual(error.getvalue(), "workflow request failed\n")
            with self.subTest(command=command, outcome="named refusal"):
                error = io.StringIO()
                with mock.patch.object(vaultmove, function, side_effect=context.WorkflowError("refused", "vault-move-receipt-invalid")), \
                        contextlib.redirect_stderr(error):
                    self.assertEqual(cli.main([command]), 1)
                self.assertIn("vault-move-receipt-invalid", error.getvalue())


if __name__ == "__main__":
    unittest.main()
