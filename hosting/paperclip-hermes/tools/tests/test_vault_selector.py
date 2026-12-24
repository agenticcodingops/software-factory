"""The vault-move selector: config.vault_for(name, purpose="backups") and its call sites (brief 7.A).

ADR 0001 "Moving the vault". The selector returns the source vault with no vault_move block or state none, the
destination when switched, and while fencing the side that this job's (SF_WORKFLOW, GITHUB_JOB) and the committed
fence manifest decide. Identifiers are placeholders; nothing leaves the process.
"""

import ast
import copy
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TOOLS / "tests" / "fixtures" / "ops"))
sys.path.insert(0, str(TOOLS / "tests" / "fixtures" / "vaultmove"))

from sfwf import config, context, envelope, ops, receipts, restore  # noqa: E402
from support import Fixture, RECIPIENT, RESOURCE  # noqa: E402
import vault_world as v  # noqa: E402

SFWF = TOOLS / "sfwf"
TARGET = v.TARGET


class SelectorTestCase(unittest.TestCase):
    """config.instance, config.target and config.load faked; the selector and its validation run for real."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.event = Path(directory.name) / "event.json"
        self.event.write_text(json.dumps({"inputs": {}}))
        self.values = dict(prefix="example", vault_subscription_id=v.guid(30), vault_tenant_id=v.VAULT_TENANT,
                           targets={TARGET: {}, "other": {}})
        self.files = {}
        self.clients = {"target": {key: v.guid(n) for key, n in (("plan", 13), ("ops", 14), ("deploy", 15), ("restore", 16))},
                        "vault": dict(v.SOURCE_CLIENTS)}
        for owner, name, value in ((config, "instance", lambda: copy.deepcopy(self.values)), (config, "target", self.target),
                                   (config, "load", self.load)):
            patcher = mock.patch.object(owner, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, SF_WORKFLOW="ph-ops.yml", GITHUB_JOB="host", GITHUB_EVENT_NAME="workflow_dispatch",
                                  GITHUB_EVENT_PATH=str(self.event), SF_TARGET=TARGET)
        patcher.start()
        self.addCleanup(patcher.stop)
        config.SELECTIONS.clear()
        self.addCleanup(config.SELECTIONS.clear)

    def target(self, name):
        if name not in (TARGET, "other"):
            raise config.ConfigError("missing target")
        return {"status": "active", "client_ids": copy.deepcopy(self.clients)}

    def load(self, path):
        if path in self.files:
            return copy.deepcopy(self.files[path])
        raise config.ConfigError("missing fixture")

    def state(self, state, *, manifest=None):
        if state is None:
            self.values.pop("vault_move", None)
        else:
            self.values["vault_move"] = v.block(state)
        self.files.pop("config/receipts/vault-fence-" + TARGET + ".json", None)
        if manifest is not None:
            self.files["config/receipts/vault-fence-" + TARGET + ".json"] = manifest
        config.SELECTIONS.clear()

    def job(self, workflow, job, **inputs):
        os.environ.update(SF_WORKFLOW=workflow, GITHUB_JOB=job)
        self.event.write_text(json.dumps({"inputs": inputs}))
        config.SELECTIONS.clear()

    def select(self, name=TARGET):
        return config.vault_for(name, purpose="backups")

    def assert_source(self, value):
        self.assertEqual((value["side"], value["account"], value["container"], value["subscription_id"], value["tenant_id"]),
                         ("source", v.SOURCE_ACCOUNT, "backups", v.guid(30), v.VAULT_TENANT))

    def assert_destination(self, value):
        self.assertEqual((value["side"], value["account"], value["container"], value["subscription_id"], value["tenant_id"]),
                         ("destination", v.DESTINATION, "backups", v.guid(20), v.VAULT_TENANT))


class SelectorTests(SelectorTestCase):
    def test_destination_only_when_fencing_or_switched_with_fence_receipt(self):
        manifest = v.fence_manifest()
        cases = [
            ("no block", None, None, "source"), ("none", "none", manifest, "source"), ("fencing without manifest", "fencing", None, "source"),
            ("fencing with manifest", "fencing", manifest, "destination"),
            ("manifest for another target", "fencing", dict(manifest, target="other"), "source"),
            ("another destination account", "fencing", dict(manifest, destination_account="otherbackups"), "source"),
            ("bad blob name", "fencing", dict(manifest, blob="receipts/" + TARGET + "/vault-fence-8-1.json"), "source"),
            ("extra key", "fencing", dict(manifest, note="x"), "source"),
            ("switched", "switched", None, "destination"),
        ]
        for name, state, file, side in cases:
            with self.subTest(name):
                self.state(state, manifest=file)
                value = self.select()
                (self.assert_source if side == "source" else self.assert_destination)(value)
        with self.subTest("unknown state"):
            self.values["vault_move"] = dict(v.block(), state="moving")
            config.SELECTIONS.clear()
            with self.assertRaises(config.ConfigError):
                self.select()

    def test_job_rules_in_fencing(self):
        manifest = v.fence_manifest()
        cases = [
            ("fence without a manifest", "ph-vault-move.yml", "fence", {}, None, "destination"),
            ("barrier-check with a manifest", "ph-vault-move.yml", "barrier-check", {}, manifest, "source"),
            ("switch with a manifest", "ph-vault-move.yml", "switch", {}, manifest, "source"),
            ("backup-verify probe true", "ph-backup-verify.yml", "verify", {"delegation_probe": True}, manifest, "source"),
            ("backup-verify probe 'true'", "ph-backup-verify.yml", "verify", {"delegation_probe": "true"}, manifest, "source"),
            ("backup-verify probe false, fenced", "ph-backup-verify.yml", "verify", {"delegation_probe": False}, manifest, "destination"),
            ("backup-verify probe false, unfenced", "ph-backup-verify.yml", "verify", {"delegation_probe": "false"}, None, "source"),
        ]
        for name, workflow, job, inputs, file, side in cases:
            with self.subTest(name):
                self.state("fencing", manifest=file)
                self.job(workflow, job, **inputs)
                self.assertEqual(self.select()["side"], side)
        with self.subTest("ph-vault-move verify"):
            self.state("fencing", manifest=manifest)
            self.job("ph-vault-move.yml", "verify")
            with self.assertRaises(context.WorkflowError) as caught:
                self.select()
            self.assertEqual((caught.exception.outcome, caught.exception.reason), ("refused", "vault-move-not-switched"))

    def test_purpose_state_unchanged(self):
        for state, manifest in ((None, None), ("none", None), ("fencing", v.fence_manifest()), ("switched", None)):
            with self.subTest(state=state):
                self.state(state, manifest=manifest)
                self.assertEqual(config.vault_for(TARGET), {"vault_subscription_id": v.guid(30), "vault_tenant_id": v.VAULT_TENANT})
                self.assertEqual(config.vault_for(TARGET, purpose="state"), config.vault_for(TARGET))
        with self.assertRaises(config.ConfigError):
            config.vault_for(TARGET, purpose="other")

    def test_client_id_selects_destination_for_mint_and_ops(self):
        self.state("fencing", manifest=v.fence_manifest())
        self.assertEqual(config.client_id(TARGET, "mint", "vault"), v.DESTINATION_CLIENTS["mint"])
        self.assertEqual(config.client_id(TARGET, "ops", "vault"), v.DESTINATION_CLIENTS["ops"])
        for identity in ("deploy", "restore", "plan"):
            with self.subTest(identity=identity, side="vault"):
                self.assertEqual(config.client_id(TARGET, identity, "vault"), v.SOURCE_CLIENTS[identity])
        for identity in ("plan", "ops", "deploy", "restore"):
            with self.subTest(identity=identity, side="target"):
                self.assertEqual(config.client_id(TARGET, identity, "target"), self.clients["target"][identity])
        with self.subTest("source decision"):
            self.state("fencing")
            self.assertEqual(config.client_id(TARGET, "mint", "vault"), v.SOURCE_CLIENTS["mint"])
            self.assertEqual(config.client_id(TARGET, "ops", "vault"), v.SOURCE_CLIENTS["ops"])

    def test_cross_tenant_refused(self):
        self.state("fencing", manifest=v.fence_manifest())
        self.values["vault_move"]["destination"]["tenant_id"] = v.guid(99)
        with self.assertRaises(config.ConfigError) as caught:
            self.select()
        self.assertEqual(str(caught.exception), "vault move across tenants needs a login change (follow-up)")
        with self.assertRaises(config.ConfigError):
            config.client_id(TARGET, "mint", "vault")

    def test_receipt_account_check_follows_state(self):
        from sfwf import deploy
        cases = (("fencing", v.SOURCE_ACCOUNT, True), ("fencing", v.DESTINATION, False),
                 ("switched", v.DESTINATION, True), ("switched", v.SOURCE_ACCOUNT, False))
        for state, variable, accepted in cases:
            with self.subTest(state=state, variable=variable):
                self.state(state, manifest=v.fence_manifest() if state == "fencing" else None)
                writes = []
                with mock.patch.dict(os.environ, SF_RECEIPT_ACCOUNT=variable), \
                        mock.patch.object(receipts.config, "guid", wraps=config.guid), \
                        mock.patch("sfwf.azure.blob_write", side_effect=lambda *a, **k: writes.append(a)):
                    if accepted:
                        deploy.check_receipt_account()
                        receipts._write(TARGET, "receipts/" + TARGET + "/render-1-1.json", {"run_id": "1"})
                        self.assertEqual(writes[0][1], v.DESTINATION)
                    else:
                        for call in (deploy.check_receipt_account, lambda: receipts._write(TARGET, "receipts/" + TARGET + "/render-1-1.json", {})):
                            with self.assertRaises(context.WorkflowError) as caught:
                                call()
                            self.assertEqual(caught.exception.reason, "receipt-account-mismatch")
                        self.assertEqual(writes, [])

    def test_restore_reads_source_while_fencing(self):
        for job in ("restore", "rebuild"):
            with self.subTest(job=job, state="fencing"):
                self.state("fencing", manifest=v.fence_manifest())
                self.job("ph-restore.yml", job)
                self.assert_source(self.select())
                self.assertEqual(config.client_id(TARGET, "restore", "vault"), v.SOURCE_CLIENTS["restore"])
                self.assertEqual(config.client_id(TARGET, "deploy", "vault"), v.SOURCE_CLIENTS["deploy"])
                self.assertEqual(restore.staging_account(), v.SOURCE_STAGING)
            with self.subTest(job=job, state="switched"):
                self.state("switched")
                self.job("ph-restore.yml", job)
                self.assert_destination(self.select())
                self.assertEqual(restore.staging_account(), v.DESTINATION_STAGING)
        with self.subTest("no block"):
            self.state(None)
            self.assertEqual(restore.staging_account(), "examplestaging")

    def test_selector_switched_is_unconditional(self):
        self.state("switched")
        self.assertNotIn("config/receipts/vault-fence-other.json", self.files)
        self.assert_destination(self.select("other"))
        self.assertEqual(self.select("other")["receipt_account"], v.DESTINATION)


# ---------------------------------------------------------------- A.6: every backups call site goes through the selector

CALLS = {"user_delegation_sas": 1, "blob_write": 1, "blob_list": 1, "blob_properties": 1}
FLAGS = ("--account-name", "--storage-account")


def _name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _owner(node):
    return node.value.id if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) else None


class CallSites:
    """The account argument of each storage call in one module, judged by where its value comes from."""

    def __init__(self, path):
        self.tree = ast.parse(path.read_text())
        self.functions = [node for node in ast.walk(self.tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        # Only whole "a" + "b" + ... chains; their inner BinOp nodes are parts of the same expression.
        self.inner = {id(child) for node in ast.walk(self.tree) if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
                      for child in (node.left, node.right) if isinstance(child, ast.BinOp) and isinstance(child.op, ast.Add)}

    def enclosing(self, target):
        found = None
        for function in self.functions:
            if function is not target and any(node is target for node in ast.walk(function)):
                if found is None or any(node is function for node in ast.walk(found)):
                    found = function
        return found

    def binding(self, name, function):
        """The innermost function (closures included) that binds name as a parameter or by assignment."""
        while function is not None:
            parameters = [a.arg for a in function.args.args + function.args.kwonlyargs]
            if name in parameters or self.assigned(name, function):
                return function
            function = self.enclosing(function)
        return None

    def selector(self, node, function):
        """config.vault_for(..., purpose="backups") or a name bound to it."""
        if isinstance(node, ast.Call):
            return _name(node.func) == "vault_for" and any(k.arg == "purpose" and isinstance(k.value, ast.Constant)
                                                          and k.value.value == "backups" for k in node.keywords)
        if isinstance(node, ast.Name):
            function = self.binding(node.id, function)
            values = self.assigned(node.id, function) if function is not None else []
            return bool(values) and all(self.selector(value, function) for value in values)
        return False

    def assigned(self, name, function):
        return [node.value for node in ast.walk(function) if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)]

    def derived(self, node, function, *, staging=False):
        if isinstance(node, ast.Call):
            name, owner = _name(node.func), _owner(node.func)
            if name == "account" and owner in (None, "ops"):
                return True
            return staging and name == "staging_account" and owner in (None, "restore")
        if isinstance(node, ast.Subscript):
            key = node.slice.value if isinstance(node.slice, ast.Constant) else None
            return key == ("staging_account" if staging else "account") and self.selector(node.value, function)
        if isinstance(node, ast.BoolOp):
            return all(self.derived(value, function, staging=staging) for value in node.values)
        if isinstance(node, ast.Name):
            function = self.binding(node.id, function)
            if function is None:
                return False
            parameters = [a.arg for a in function.args.args + function.args.kwonlyargs]
            if node.id in parameters:
                return self.parameter(function, parameters.index(node.id), node.id, staging)
            values = self.assigned(node.id, function)
            return bool(values) and all(self.derived(value, function, staging=staging) for value in values)
        return False

    def parameter(self, function, index, name, staging):
        """A parameter is derived when every call in this module passes a derived value (or leaves the None default)."""
        calls = [node for node in ast.walk(self.tree) if isinstance(node, ast.Call) and _name(node.func) == function.name]
        if not calls:
            return False
        for call in calls:
            value = call.args[index] if index < len(call.args) else next((k.value for k in call.keywords if k.arg == name), None)
            if value is not None and not self.derived(value, self.enclosing(call), staging=staging):
                return False
        return True

    def sites(self):
        """(line, function name, account expression, staging) for every storage call and blob URL."""
        found = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                name = _name(node.func)
                if name in CALLS and len(node.args) > CALLS[name]:
                    container = node.args[CALLS[name] + 1] if len(node.args) > CALLS[name] + 1 else None
                    found.append((node, node.args[CALLS[name]], _name(container) == "STAGING_CONTAINER"))
                elif name == "az" and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "storage":
                    words = [a.value if isinstance(a, ast.Constant) else None for a in node.args]
                    flags = [i for i, word in enumerate(words) if word in FLAGS]
                    if words[1:3] == ["account", "show"]:
                        flags.append(words.index("--name"))
                    staging = any(_name(a) == "STAGING_CONTAINER" for a in node.args)
                    for i in flags:
                        found.append((node, node.args[i + 1], staging))
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and id(node) not in self.inner:
                parts = self.flatten(node)
                for i, part in enumerate(parts):
                    if isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value.startswith(".blob.core.windows.net") and i:
                        staging = any(_name(p) == "STAGING_CONTAINER" for p in parts)
                        found.append((node, parts[i - 1], staging))
        return found

    def flatten(self, node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.flatten(node.left) + self.flatten(node.right)
        return [node]


class CallSiteTests(unittest.TestCase):
    MODULES = ("ops.py", "deploy.py", "teardown.py", "selftest.py", "backupcheck.py", "receipts.py", "restore.py", "move.py")

    def test_backup_call_sites_use_the_selector(self):
        covered = set()
        for module in self.MODULES:
            sites = CallSites(SFWF / module)
            self.assertTrue(sites.sites() or module == "teardown.py", module)
            for call, account, staging in sites.sites():
                function = sites.enclosing(call)
                label = module[:-3] + "." + (function.name if function else "<module>")
                covered.add(label)
                with self.subTest(site=label, line=call.lineno, staging=staging):
                    self.assertFalse(isinstance(account, ast.Constant), ast.unparse(account))
                    self.assertNotIn("environ", ast.unparse(account))
                    self.assertNotIn('"backups"', ast.unparse(account))
                    self.assertTrue(sites.derived(account, function, staging=staging), ast.unparse(account))
        # ops (power and cost-guard read receipts; re-mint mints), deploy (deliver, rotate-age), teardown, selftest,
        # restore (backups and staging), move (the fence manifest).
        for label in ("ops.write_receipt", "ops.read_receipts", "ops.remint", "deploy.deliver", "deploy.write_record",
                      "deploy.record_names", "deploy.download", "teardown.blob_sha256", "teardown.verify_blob", "selftest.sas",
                      "selftest.test2", "selftest.test3", "backupcheck.check", "backupcheck.blob_check", "backupcheck.header",
                      "receipts._write", "restore.metadata", "restore.reencrypt_on_runner", "restore.staged_entry", "restore._restore_staged",
                      "move._fence"):
            with self.subTest(required=label):
                self.assertIn(label, covered)
        # The scan itself rejects a literal, the variable and a prefix-built account.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.py"
            path.write_text("def f(target, prefix):\n"
                            "    azure.blob_write(target, os.environ['SF_RECEIPT_ACCOUNT'], 'backups', 'n', {})\n"
                            "    azure.blob_list(target, 'examplebackups', 'backups')\n"
                            "    azure.blob_list(target, prefix + 'backups', 'backups')\n"
                            "    url = 'https://' + prefix + '.blob.core.windows.net/backups'\n")
            sample = CallSites(path)
            self.assertEqual(len(sample.sites()), 4)
            self.assertFalse(any(sample.derived(account, sample.enclosing(call)) for call, account, _ in sample.sites()))
        # The two helpers every site goes through call the selector with purpose="backups".
        for module, name in (("ops.py", "account"), ("restore.py", "staging_account")):
            with self.subTest(helper=module + ":" + name):
                sites = CallSites(SFWF / module)
                function = next(node for node in sites.tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
                self.assertTrue(any(isinstance(node, ast.Call) and sites.selector(node, function) for node in ast.walk(function)))


# ---------------------------------------------------------------- A.8: the fence-pending deferral

class FencePendingOpsTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.setup_fixture()
        self.values.update(vault_subscription_id=v.guid(30), vault_tenant_id=v.VAULT_TENANT, vault_move=v.block(),
                           targets={"primary": {}})
        self.manifest = None
        config.SELECTIONS.clear()
        self.addCleanup(config.SELECTIONS.clear)

    def config_load(self, path):
        if path == "config/receipts/vault-fence-primary.json" and self.manifest is not None:
            return copy.deepcopy(self.manifest)
        return super().config_load(path)

    def sas_record(self, hours):
        return ("sas-99-1.json", dict(target="primary", vm_guid=self.vm["vmId"], recipient_fp=envelope.fingerprint(RECIPIENT),
                                      minted_at=(self.now - timedelta(days=1)).isoformat(), vm_id=RESOURCE,
                                      expires_at=(self.now + timedelta(hours=hours)).isoformat()))

    def deferrals(self):
        return [entry for entry in self.log if entry[0] == "alert" and entry[1][0] == "backup-failed" and entry[1][2] == "vault-fence-pending"]

    def test_remint_deferred_while_fence_pending(self):
        for hours in (70, 20):
            with self.subTest(hours=hours):
                self.log.clear()
                self.records = [self.sas_record(hours)]
                with mock.patch("sfwf.azure.user_delegation_sas", return_value="fixture-sas") as mint:
                    self.run_ops()
                mint.assert_not_called()
                self.assertNotIn(["sfctl", "set-backup-credential"], [c[1] for c in self.commands()])
                self.assertIn("re-mint: deferred: vault fence pending for primary; commit config/receipts/vault-fence-primary.json",
                              self.status_text())
                alert = self.deferrals()
                self.assertEqual(len(alert), 1, self.log)
                expiry = (self.now + timedelta(hours=hours)).isoformat()
                self.assertEqual(alert[0][1][4], "vault fence pending; SAS expires " + expiry
                                 + "; NEXT commit config/receipts/vault-fence-primary.json")
        with self.subTest("a stop and its pre-stop backup still run"):
            self.log.clear()
            self.event.write_text(json.dumps({"inputs": {"action": "stop"}, "repository": {"default_branch": "main"}}))
            with mock.patch("sfwf.azure.user_delegation_sas", return_value="fixture-sas") as mint:
                try:
                    ops.power("primary", sleep=self.sleep)
                except context.WorkflowError as exc:
                    self.assertEqual(exc.outcome, "ops-failed")
            mint.assert_not_called()
            self.assertEqual(self.commands()[0][1][:3], ["backup.sh", "--reason", "pre-stop"])
            self.assertIn(("deallocate",), self.log)
        with self.subTest("committed manifest resolves the deferral"):
            self.log.clear()
            self.power_state = "running"
            self.event.write_text(json.dumps({"inputs": {"action": "start"}, "repository": {"default_branch": "main"}}))
            self.records = [self.sas_record(20)]
            self.manifest = v.fence_manifest("primary", vm_id=RESOURCE)
            config.SELECTIONS.clear()
            with mock.patch("sfwf.azure.user_delegation_sas", return_value="fixture-sas") as mint:
                self.run_ops()
            self.assertEqual(mint.call_args.args[1], v.DESTINATION)
            self.assertIn(("resolve", ("backup-failed", "primary", "vault-fence-pending")), self.log)
            self.assertEqual(self.deferrals(), [])


class FencePendingDeployTests(v.w.DeployWorld, unittest.TestCase):
    workflow = "ph-rotate-age.yml"
    job_id = "host"

    def setUp(self):
        self.setup_world()
        self.values.update(vault_subscription_id=v.guid(30), vault_tenant_id=v.VAULT_TENANT, vault_move=v.block(),
                           targets={TARGET: {}})
        self.inputs["fingerprint"] = envelope.fingerprint(v.w.RECIPIENT)
        config.SELECTIONS.clear()
        self.addCleanup(config.SELECTIONS.clear)

    def test_deliver_refuses_while_fence_pending(self):
        from sfwf import deploy
        error = self.run_deploy(deploy.rotate_age)
        self.assertIsInstance(error, context.WorkflowError, self.log)
        self.assertEqual(deploy.reason_of(error), "vault-fence-pending")
        self.assertIn("commit config/receipts/vault-fence-" + TARGET + ".json", str(error))
        self.assertNotIn("sas", self.names())
        self.assertNotIn(("sfctl", "set-backup-credential"), self.commands())
        self.assertNotIn("encrypt", self.names())


if __name__ == "__main__":
    unittest.main()
