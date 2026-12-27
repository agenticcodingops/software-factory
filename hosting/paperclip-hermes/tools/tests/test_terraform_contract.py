"""Pin, renderer and mock-plan checks that complement Terraform's runtime assertions."""

import contextlib
import copy
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import host_state_fixture as host_state
from test_sfwf_azure import CUSTOM, DIGEST
from test_terraform_guards import module
from trust_fixture import targets as trust_targets
from sfwf import config, plan, tailnet, terraform

BASE = Path(__file__).resolve().parents[2] / "terraform"
renderer = module("render-host")
trust_renderer = module("render-trust")
inspector = module("check-mock-plans")
budget_alerts = module("check-budget-alerts")
RENDER_NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


class PinTests(unittest.TestCase):
    def test_vnet_depends_on_workload_resource_group(self):
        text = (BASE / "modules/host/main.tf").read_text()
        network = text.split('module "network" {', 1)[1].split('\nmodule ', 1)[0]
        dependencies = re.search(r'depends_on\s*=\s*\[([^]]+)\]', network)
        self.assertIsNotNone(dependencies, "VNet creation must wait for its resource group, independently of subnet dependencies")
        self.assertIn("module.workload_rg", dependencies[1].split(", "))
        self.assertIn("data.azurerm_resource_group.workload", dependencies[1].split(", "))

    def test_every_adr_registry_module_and_root_provider_pin(self):
        required = {"resources-resourcegroup": "0.5.0", "managedidentity-userassignedidentity": "0.6.0", "storage-storageaccount": "0.11.0", "network-virtualnetwork": "0.23.0", "network-networksecuritygroup": "0.7.0", "network-publicipaddress": "0.3.0", "compute-virtualmachine": "0.22.1", "insights-actiongroup": "0.3.0", "logic-workflow": "0.2.0"}
        found = {}
        for path in (BASE / "modules").rglob("*.tf"):
            for source, version in re.findall(r'source\s*=\s*"Azure/avm-res-([^/]+)/azurerm"\s+version\s*=\s*"([^"]+)"', path.read_text()):
                self.assertEqual(version, required[source])
                found[source] = version
        self.assertEqual(found, required)
        pins = {"azurerm": "4.81.0", "azapi": "2.14.0", "random": "3.9.1", "time": "0.14.2", "tls": "4.4.2", "tailscale": "0.30.0"}
        for stack in (BASE / "stacks").iterdir():
            text = (stack / "versions.tf").read_text()
            self.assertIn('required_version = "= 1.17.2"', text)
            for name, version in re.findall(r'(\w+)\s*=\s*\{\s*source\s*=\s*"[^\"]+"\s*version\s*=\s*"= ([^\"]+)"', text):
                self.assertEqual(version, pins[name])
            self.assertIn("use_oidc         = true", text)
            self.assertIn("use_azuread_auth = true", text)
        for path in (BASE / "modules").glob("*/versions.tf"):
            for version in re.findall(r'version\s*=\s*"([^\"]+)"', path.read_text()):
                self.assertIn("<", version)

    def test_the_tools_and_terraform_have_the_same_default_vm_size(self):
        text = (BASE / "modules/host/main.tf").read_text()
        two, one = re.search(r'sku_size\s*= coalesce\(var\.vm_size, length\(var\.apps\) == 2 \? "(\w+)" : "(\w+)"\)\n', text).groups()
        for apps, size in ((None, two), (["paperclip", "hermes"], two), (["paperclip"], one), (["hermes"], one)):
            for values in ({}, {"vm_size": None}):
                with self.subTest(apps=apps, values=values):
                    self.assertEqual(config.wanted_size(values | ({} if apps is None else {"apps": apps}), None, "")[0], size)
        self.assertEqual(config.wanted_size({"vm_size": "Standard_B8as_v2"}, None, "")[0], "Standard_B8as_v2")

    def test_the_cost_lines_use_the_budget_formula_of_terraform(self):
        self.assertIn("rg_budget = max(5, floor(var.override_cost ? var.pilot_monthly_cap : min(var.pilot_monthly_cap, var.headroom)))",
                      (BASE / "modules/guardrails/main.tf").read_text())
        block = re.search(r'variable "pilot_monthly_cap" \{(.*?)\n\}', (BASE / "stacks/host/variables.tf").read_text(), re.S)[1]
        self.assertEqual(int(re.search(r"default\s*= (\d+)", block)[1]), plan.HOST_CAP)
        for host, budget in ((dict(headroom=50), 35), (dict(headroom=7.9), 7), (dict(headroom=1), 5),
                             (dict(headroom=1, pilot_monthly_cap=7.9, override_cost=True), 7)):
            with self.subTest(host):
                self.assertEqual(plan.azure_budget(host), budget)

    def test_protection_and_join_generation_are_literal_and_independent(self):
        text = (BASE / "modules/host/main.tf").read_text()
        self.assertIn("prevent_destroy = true", text)
        self.assertIn("generate_admin_password_or_ssh_key = false", text)
        self.assertNotIn("prevent_destroy = var.", text)
        text = (BASE / "modules/tailnet/main.tf").read_text()
        self.assertIn("replace_triggered_by = [terraform_data.join_generation]", text)
        self.assertNotIn("virtual_machine", text)
        # Unset keeps the policy on destroy; any value, also false, gives the imported baseline a diff.
        self.assertNotRegex(text, r"(?m)^\s*reset_acl_on_destroy\s*=")

    def test_backup_account_containers_state_their_version_level_immutability(self):
        # AzAPI 2.14.0 compares a null property with the answer of Azure: enabled = true for a container of an account with
        # this feature would be a difference in every plan, and trust refuses a plan with a difference.
        text = (BASE / "modules/trust/storage.tf").read_text()
        containers = text.split('module "backups" {', 1)[1].split("containers = {", 1)[1].split("\n  }", 1)[0]
        found = re.findall(r'^    (\w+)\s*= \{ name = .*$', containers, re.M)
        self.assertEqual(found, ["backups", "staging"])
        self.assertEqual(containers.count("immutable_storage_with_versioning = { enabled = true }"), 2)

    def test_ops_federation_has_no_environment_only_fallback(self):
        text = (BASE / "modules/trust/main.tf").read_text()
        self.assertIn(":job_workflow_ref:${ref}", text)
        self.assertNotIn('subject  = "${var.sub_claim_prefix}:environment:${env}"', text)
        # The candidate fixture is exercised against actual generated credentials by the CI plan inspector.
        self.assertIn("ops-unapproved-release.json", (BASE.parent / "tools/check-mock-plans.py").read_text())


    def test_target_role_table_is_exhaustive_and_precondition_names_differences(self):
        text = (BASE / "modules/trust/main.tf").read_text()
        allow = json.loads((BASE / "modules/trust/federation-allowlist.json").read_text())
        table = re.search(r"target_roles\s*=\s*\{(.*?)\n  \}", text, re.S)
        self.assertIsNotNone(table)
        self.assertEqual(set(re.findall(r"^\s*(\w+)\s*=", table[1], re.M)), set(allow["identities"]))
        self.assertNotRegex(text, r"lookup\(\s*local\.target_roles")
        self.assertIn("for role in local.target_roles[identity]", text)
        contract = text.split('resource "terraform_data" "federation_contract"', 1)[1]
        first = contract.split("precondition {", 1)[1].split("precondition {", 1)[0]
        self.assertRegex(first, r"condition\s*=\s*toset\(keys\(local.allowlist.identities\)\)\s*==\s*toset\(keys\(local.target_roles\)\)")
        message = first.split("error_message =", 1)[1]
        for left, right in (("allowlist.identities", "target_roles"), ("target_roles", "allowlist.identities")):
            with self.subTest(missing_from=right):
                self.assertIn(f"setsubtract(toset(keys(local.{left})), toset(keys(local.{right})))", message)

    def test_workflow_validation_messages_name_only_offenders(self):
        source = "example-org/example-instance/.github/workflows/"
        good = source + "ph-plan.yml@" + "a" * 40
        restore = source + "ph-restore.yml@" + "a" * 40
        cases = [
            ("format", {"ops": {"bad": source + "ph-ops.yml@short"}}, "Rejected identity/file: ops/ph-ops.yml."),
            ("identity", {"unknown": {"bad": good}}, "Rejected identity/file: unknown/ph-plan.yml."),
            ("raw_budget", {"ops": {str(n): source + "ph-ops.yml@" + format(n, "040x") for n in range(21)}}, "Over 20 requested refs for identities: ops."),
            ("file", {"ops": {"bad": source + "ph-deploy.yml@" + "a" * 40}}, "Rejected identity/file: ops/ph-deploy.yml."),
            ("duplicate", {"deploy": {"a": restore, "b": restore}}, "Duplicate identity/file refs: deploy/ph-restore.yml."),
            ("expanded", {"deploy": {str(n): source + "ph-restore.yml@" + format(n, "040x") for n in range(11)}}, "Expanded credentials exceed 20 for identities: deploy; prune obsolete SHAs after handoff."),
        ]
        for relative in ("modules/trust", "stacks/trust"):
            for name, refs, expected in cases:
                with self.subTest(path=relative, case=name), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    stack = root / relative
                    stack.mkdir(parents=True)
                    allow = root / "modules/trust/federation-allowlist.json"
                    allow.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(BASE / "modules/trust/federation-allowlist.json", allow)
                    text = (BASE / relative / "variables.tf").read_text()
                    block = text.split('variable "workflow_refs" {', 1)[1].split('\nvariable "', 1)[0]
                    (stack / "main.tf").write_text('variable "workflow_refs" {' + block)
                    refs["plan"] = {"good": good}
                    (stack / "refs.json").write_text(json.dumps({"workflow_refs": refs}))
                    result = subprocess.run(["terraform", "plan", "-json", "-input=false", "-var-file=refs.json"],
                                            cwd=stack, text=True, capture_output=True, check=False)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    messages = [" ".join(json.loads(line)["diagnostic"]["detail"].split())
                                for line in result.stdout.splitlines() if json.loads(line).get("type") == "diagnostic"]
                    self.assertTrue(any(message.startswith(expected) for message in messages), messages)
                    self.assertTrue(all("plan/ph-plan.yml" not in message for message in messages), messages)


class CredentialKeyTests(unittest.TestCase):
    """List order must never rename a federated credential, in Terraform or in bootstrap (issue #28)."""

    PREFIX = "repo:example@1/instance@2"
    SOURCE = "example-org/example-instance/.github/workflows/"
    SHA = "@" + "a" * 40
    # Identity, Terraform key, Azure name, environment and file of every credential of one full SHA set.
    # The subject holds the last two. Existing rows never change.
    CREDENTIALS = [tuple(row.split()) for row in """
        plan    ph_plan               github-ph_plan               plan       ph-plan.yml
        plan    ph_tailnet_import     github-ph_tailnet_import     plan       ph-tailnet-import.yml
        plan    sf_merge_gate         github-sf_merge_gate         plan       sf-merge-gate.yml
        plan    ph_selftest           github-ph_selftest           plan       ph-selftest.yml
        ops     ph_ops                github-ph_ops                ops        ph-ops.yml
        ops     ph_power              github-ph_power              ops        ph-power.yml
        ops     ph_cost_guard         github-ph_cost_guard         ops        ph-cost-guard.yml
        ops     ph_backup_verify      github-ph_backup_verify      ops        ph-backup-verify.yml
        mint    ph_deploy             github-ph_deploy             production ph-deploy.yml
        mint    ph_vault_move         github-ph_vault_move         production ph-vault-move.yml
        mint    ph_move               github-ph_move               production ph-move.yml
        mint    ph_teardown           github-ph_teardown           production ph-teardown.yml
        mint    ph_rotate_age         github-ph_rotate_age         production ph-rotate-age.yml
        mint    ph_selftest           github-ph_selftest           production ph-selftest.yml
        deploy  ph_deploy             github-ph_deploy             production ph-deploy.yml
        deploy  ph_teardown           github-ph_teardown           production ph-teardown.yml
        deploy  ph_rotate_age         github-ph_rotate_age         production ph-rotate-age.yml
        deploy  ph_selftest           github-ph_selftest           production ph-selftest.yml
        deploy  ph_move               github-ph_move               production ph-move.yml
        deploy  ph_move-restore       github-ph_move-restore       restore    ph-move.yml
        deploy  ph_restore            github-ph_restore            production ph-restore.yml
        deploy  ph_restore-restore    github-ph_restore-restore    restore    ph-restore.yml
        deploy  ph_vault_move         github-ph_vault_move         production ph-vault-move.yml
        deploy  ph_vault_move-restore github-ph_vault_move-restore restore    ph-vault-move.yml
        restore ph_restore            github-ph_restore            restore    ph-restore.yml
        restore ph_move               github-ph_move               restore    ph-move.yml
        restore ph_vault_move         github-ph_vault_move         restore    ph-vault-move.yml
    """.strip().splitlines()]

    def setUp(self):
        self.allow = json.loads((BASE / "modules/trust/federation-allowlist.json").read_text())
        self.refs = {}
        for identity, _, _, _, file in self.CREDENTIALS:
            self.refs.setdefault(identity, {})[file.removesuffix(".yml").replace("-", "_")] = self.SOURCE + file + self.SHA
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "terraform/modules/trust"
        self.root.mkdir(parents=True)
        text = (BASE / "modules/trust/main.tf").read_text()
        derivation = re.search(r"^  allowlist .*?(?=^  backup_account_id )", text, re.M | re.S)[0]
        roles = re.search(r"^  target_roles = \{.*?^  \}\n", text, re.M | re.S)[0]
        contract = re.search(r'^resource "terraform_data" "federation_contract" \{.*?^\}\n', text, re.M | re.S)[0]
        (self.root / "main.tf").write_text(
            'variable "workflow_refs" {\n  type = map(map(string))\n}\nvariable "sub_claim_prefix" {\n  type = string\n}\n'
            f"locals {{\n{derivation}{roles}}}\n{contract}")
        (self.root / "terraform.tfvars.json").write_text(
            json.dumps({"workflow_refs": self.refs, "sub_claim_prefix": self.PREFIX}))

    def terraform(self, allow, *arguments, **options):
        (self.root / "federation-allowlist.json").write_text(json.dumps(allow))
        return subprocess.run(["terraform", *arguments], cwd=self.root, text=True, capture_output=True, check=False, **options)

    def terraform_credentials(self, allow):
        result = self.terraform(allow, "console", input="jsonencode(local.federations)\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return {(identity, key): (value["name"], value["subject"])
                for identity, entries in json.loads(json.loads(result.stdout)).items() for key, value in entries.items()}

    def bootstrap_entries(self, allow):
        """Import bootstrap beside this allowlist, because it reads the primary environments at import."""
        (self.root / "federation-allowlist.json").write_text(json.dumps(allow))
        path = self.root.parents[2] / "bootstrap/bootstrap.py"
        path.parent.mkdir(exist_ok=True)
        shutil.copyfile(BASE.parent / "bootstrap/bootstrap.py", path)
        spec = importlib.util.spec_from_file_location("bootstrap_credential_keys", path)
        bootstrap = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(BASE.parent / "tools"), *sys.path]):
            spec.loader.exec_module(bootstrap)
        return list(bootstrap.credential_entries(self.refs))

    def assert_credentials(self, allow, rows):
        subject = f"{self.PREFIX}:environment:{{}}:job_workflow_ref:{self.SOURCE}{{}}{self.SHA}"
        self.assertEqual(self.terraform_credentials(allow),
                         {(identity, key): (name, subject.format(env, file)) for identity, key, name, env, file in rows})
        self.assertEqual(sorted(self.bootstrap_entries(allow)),
                         sorted((identity, key, self.SOURCE + file + self.SHA, env) for identity, key, _, env, file in rows))

    def test_committed_allowlist_keeps_every_key_name_and_subject(self):
        self.assertEqual(len(self.CREDENTIALS), 27)
        self.assert_credentials(self.allow, self.CREDENTIALS)

    def test_reordered_environments_and_files_rename_nothing(self):
        self.allow["identities"] = {identity: {file: envs[::-1] for file, envs in reversed(files.items())}
                                    for identity, files in self.allow["identities"].items()}
        self.assertEqual(next(iter(self.allow["identities"]["deploy"].values())), ["restore", "production"])
        self.assert_credentials(self.allow, self.CREDENTIALS)

    def test_prepended_environment_only_adds_its_own_credentials(self):
        added = []
        for identity, files in self.allow["identities"].items():
            for file, envs in files.items():
                envs.insert(0, "extra")
                key = file.removesuffix(".yml").replace("-", "_") + "-extra"
                added.append((identity, key, "github-" + key, "extra", file))
        self.assert_credentials(self.allow, self.CREDENTIALS + added)

    def test_every_identity_requires_a_primary_environment_that_it_uses(self):
        initialized = self.terraform(self.allow, "init", "-input=false")
        self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
        accepted = self.terraform(self.allow, "plan", "-json", "-input=false")
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        primary = self.allow["primary_environments"]
        differ = ("primary_environments and identities differ in federation-allowlist.json: {}. "
                  "Every identity requires exactly one primary environment; changing it renames credentials.")
        unused = ("primary_environments in federation-allowlist.json names an environment that no file of the identity uses: {}. "
                  "It would rename every credential of the identity.")
        for message, changed in (
                (differ.format("mint"), {k: v for k, v in primary.items() if k != "mint"}),
                (differ.format("unknown"), {**primary, "unknown": "plan"}),
                (unused.format("deploy/prod, mint/restore"), {**primary, "deploy": "prod", "mint": "restore"})):
            with self.subTest(message=message):
                allow = {**self.allow, "primary_environments": changed}
                # Bootstrap must refuse the same allowlists, because init and the probe run before any Terraform plan.
                with self.assertRaises(Exception) as refused:
                    self.bootstrap_entries(allow)
                self.assertEqual((type(refused.exception).__name__, str(refused.exception)), ("Refusal", message))
                result = self.terraform(allow, "plan", "-json", "-input=false")
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                messages = [" ".join(json.loads(line)["diagnostic"]["detail"].split())
                            for line in result.stdout.splitlines() if json.loads(line).get("type") == "diagnostic"]
                self.assertEqual(messages, [message])


class RendererTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(renderer, "_utcnow", return_value=RENDER_NOW))

    def test_trust_composes_static_subscription_providers_and_moves(self):
        targets = trust_targets()
        for third in (False, True):
            if third:
                targets["gamma"] = {**targets["alpha"], "subscription_resource_id": f"/subscriptions/{uuid.uuid5(uuid.NAMESPACE_DNS, 'gamma.example.test')}", "rg_managed_by": "host"}
            with tempfile.TemporaryDirectory() as tmp:
                root = trust_renderer.render(BASE, Path(tmp) / "rendered", targets)
                config = json.loads((root / "workload-subscriptions.tf.json").read_text())
                self.assertEqual(len(config["provider"]["azapi"]), 3 if third else 2)
                for provider in config["provider"]["azapi"]:
                    name = "workload_rg_" + provider["alias"]
                    self.assertEqual(config["module"][name]["providers"]["azapi"], "azapi." + provider["alias"])
                    self.assertIn(provider["subscription_id"], config["module"][name]["targets"])
                self.assertEqual(len(config["moved"]), 2)
                self.assertIn('module.trust.module.workload_rg["alpha"]', [move["from"] for move in config["moved"]])
                overrides = json.loads((root / "composition_override.tf.json").read_text())
                self.assertIn("merge(module.workload_rg_subscription_", overrides["module"]["trust"]["workload_resource_group_ids"])
                self.assertFalse((root / ".terraform").exists())

    def test_trust_composition_rejects_empty_or_invalid_subscriptions(self):
        for targets in ({}, {"alpha": {"subscription_resource_id": "not-a-subscription"}}):
            with self.assertRaises(ValueError):
                trust_renderer.composition(targets)

    def receipt(self):
        return {"target": "alpha", "run_id": "7", "environment": "production", "approved": True, "confirm_destroy": "DESTROY alpha", "backup": {"target": "alpha", "vm_id": "/mock/vm", "blob": "backups/final", "version": "fixture", "ciphertext_sha256": "0" * 64, "recipient_fp": "fixture", "size": 42, "verified": True, "successful": True, "reason": "final", "writers_stopped": True, "completed_at": RENDER_NOW.isoformat()}}

    def test_gated_render_keeps_address_and_changes_only_two_literals(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "rendered"
            renderer.render(BASE, destination, True, self.receipt(), "alpha", "7")
            original = (BASE / "modules/host/main.tf").read_text()
            result = (destination / "modules/host/main.tf").read_text()
            self.assertEqual(result, original.replace("prevent_destroy = true", "prevent_destroy = false").replace("disk_destroy_enabled = false", "disk_destroy_enabled = true"))
            self.assertIn('resource "azurerm_managed_disk" "data"', result)
            self.assertFalse((destination / "stacks/host/.terraform").exists())
            self.assertIn("prevent_destroy = true", (BASE / "modules/host/main.tf").read_text())

    def test_reject_missing_wrong_target_wrong_run_stale_or_unverified_evidence(self):
        for key, value in (("approved", False), ("environment", "ops"), ("confirm_destroy", "DESTROY beta"), ("target", "beta"), ("run_id", "8")):
            receipt = self.receipt()
            receipt[key] = value
            with self.assertRaises(ValueError):
                renderer.authorize(receipt, "alpha", "7")
        for key, value in (("completed_at", "2000-01-01T00:00:00Z"), ("completed_at", "9999-01-01T00:00:00Z"), ("target", "beta"), ("verified", False), ("reason", "canary"), ("writers_stopped", False), ("ciphertext_sha256", "")):
            receipt = self.receipt()
            receipt["backup"][key] = value
            with self.assertRaises(ValueError):
                renderer.authorize(receipt, "alpha", "7")
        with self.assertRaises(ValueError):
            renderer.authorize({}, "alpha", "7")

    def test_uninitialized_proof_replaces_the_backup_only_when_complete(self):
        """Issue 133: a host that never held data has no backup; its proof is checked instead, never alongside one."""
        def receipt(**edit):
            value = self.receipt()
            backup = value.pop("backup")
            value["uninitialized"] = dict({"target": "alpha", "vm_id": "/mock/vm", "vm_guid": "fixture", "verified": True,
                                           "writers_stopped": True, "checked_at": RENDER_NOW.isoformat()}, **edit)
            return value, backup
        renderer.authorize(receipt()[0], "alpha", "7")
        for edit in ({"target": "beta"}, {"vm_id": None}, {"vm_guid": ""}, {"verified": False}, {"writers_stopped": 1},
                     {"checked_at": None}, {"checked_at": "2000-01-01T00:00:00Z"}, {"checked_at": "9999-01-01T00:00:00Z"}):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                renderer.authorize(receipt(**edit)[0], "alpha", "7")
        value, backup = receipt()
        for changed in (dict(value, backup=backup), dict(value, uninitialized=None), dict(value, uninitialized=True),
                        dict(value, approved=False), dict(value, confirm_destroy="DESTROY beta")):
            with self.assertRaises(ValueError):
                renderer.authorize(changed, "alpha", "7")


class ToolReaderTests(unittest.TestCase):
    """check-mock-plans.py proves what the tools read. CI runs it on the real mocked output; these events only copy its shape."""

    def setUp(self):
        def entry(address, actions, after=None, typ="azapi_resource"):
            return {"address": address, "type": typ, "change": {"actions": actions, "before": after, "after": None if actions == ["delete"] else after}}
        disk = {"address": host_state.DATA_DISK, "type": "azurerm_managed_disk", "values": {"id": "/subscriptions/fixture"}}
        vm = host_state.vm(CUSTOM, id="/subscriptions/fixture", tags={}, body={"properties": {"hardwareProfile": {"vmSize": "Standard_B2as_v2"}}})
        accepted = {"custom_data": CUSTOM, "agent_sha256": DIGEST}
        budget = entry("module.guardrails.azurerm_consumption_budget_subscription.credit", ["create"], {"time_grain": "BillingMonth"},
                       "azurerm_consumption_budget_subscription")

        def state(*resources):
            return {"outputs": {"invariants": {"value": dict(accepted)}}, **host_state.state(*resources)["values"]}
        self.runs = {
            "first_host_plan": {"output_changes": {"invariants": {"after": accepted}}, "resource_changes": [
                entry(host_state.VM, ["create"], vm["values"]),
                entry(host_state.INVARIANTS, ["create"], {"input": CUSTOM}, "terraform_data"),
                entry(host_state.DATA_DISK, ["create"], {"create_option": "Empty", "name": "fixture-data"}, "azurerm_managed_disk")]},
            "initialize_host_for_park": state(vm, host_state.invariants(CUSTOM), disk),
            "park_guard_accepts_vm_and_state_only_patch_delete": {"resource_changes": [
                *(entry(address, ["delete"], {}) for address in (
                    host_state.VM, "module.host.module.nsg[0].azapi_resource.this", "module.host.module.network[0].azapi_resource.vnet",
                    "module.host.module.public_ip[0].azapi_resource.this")),
                entry(host_state.DATA_DISK, ["no-op"], {}, "azurerm_managed_disk")]},
            "parked_host": state(host_state.invariants(CUSTOM), disk),
            "billing_month_and_override_budget": {"resource_changes": [budget, entry("module.host.module.workload_rg[0].azapi_resource.this", ["create"], {})]},
            "hardened_tailnet": {"output_changes": {"join_key": {}}, "resource_changes": [
                entry("module.tailnet.tailscale_tailnet_key.join[0]", ["create"], {"tags": ["tag:pcpilot"]}, "tailscale_tailnet_key"),
                entry("module.tailnet.tailscale_acl.this", ["create"], {}, "tailscale_acl"),
                entry("module.tailnet.tailscale_tailnet_settings.this", ["create"], {}, "tailscale_tailnet_settings")]},
            "baseline_no_diff": {"resource_changes": [
                entry("module.tailnet.tailscale_acl.this", ["no-op"], {"acl": "{}"}, "tailscale_acl"),
                entry("module.tailnet.tailscale_tailnet_settings.this", ["no-op"], dict.fromkeys(tailnet.SETTINGS), "tailscale_tailnet_settings"),
                entry("module.tailnet.tailscale_dns_preferences.this", ["no-op"], {"magic_dns": True}, "tailscale_dns_preferences")]}}

    def inspect(self, **metadata):
        """main() on the events: the exit code and the findings about the tools. The small events lack what other checks want."""
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "log.jsonl"
            log.write_text("".join(json.dumps({"type": kind, "@testrun": name, kind: data, **metadata}) + "\n" for name, data in self.runs.items()
                                   for kind in ["test_plan" if "resource_changes" in data else "test_state"]))
            output = io.StringIO()
            with patch.object(sys, "argv", ["check-mock-plans.py", str(log)]), contextlib.redirect_stdout(output):
                code = inspector.main()
        self.assertNotIn(CUSTOM, output.getvalue())
        return code, [line for line in output.getvalue().splitlines() if line.startswith("tool readers of ") or " names a Terraform address " in line]

    def refuse(self, *texts, **metadata):
        code, findings = self.inspect(**metadata)
        self.assertEqual(code, 1)
        for text in texts:
            self.assertIn(text, "\n".join(findings))

    def resource(self, run, address):
        data = self.runs[run]
        return next(r for r in data.get("resource_changes") or data["root_module"]["child_modules"][0]["resources"] if r["address"] == address)

    def test_the_addresses_and_readers_of_the_tools_pass(self):
        self.assertEqual(self.inspect()[1], [])

    def test_the_old_vm_address_fails(self):
        with patch.object(terraform, "VM_ADDRESS", "module.host.module.vm[0].azapi_resource.this[0]"):
            self.refuse("tool readers of host: ValueError at line")

    def test_an_address_that_the_modules_do_not_have_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "tool.py"
            for name, wrong in {
                    "module.host.module.vm[0].azapi_resource.this[0]": True, host_state.VM: False, "module.host.module.vm[": False,
                    "module.host.module.vm[0].": False, "module.host.module.vm": False, "module.host.module.v": True,
                    "-target=module.host.azurerm_managed_disk.data": False, "-target=module.host.azurerm_managed_disk.disk": True,
                    "module.trust.missing.this": False, "text with module.host.wrong inside": False}.items():
                source.write_text("NAME = " + repr(name))
                findings = inspector.address_findings({host_state.VM, host_state.DATA_DISK}, {"host"}, [source])
                with self.subTest(name):
                    self.assertEqual(len(findings), wrong)
                    self.assertTrue(all(name.removeprefix("-target=") in finding for finding in findings))

    def test_a_missing_run_fails(self):
        for run, stack in (("parked_host", "host"), ("baseline_no_diff", "tailnet")):
            with self.subTest(run=run):
                self.setUp()
                del self.runs[run]
                self.refuse(f"tool readers of {stack}: no mocked run {run}")

    def test_a_stack_without_its_module_fails(self):
        testfile = {"@testfile": "tests/host-lifecycle.tftest.hcl"}
        self.runs = json.loads(json.dumps(self.runs).replace("module.host.", "module.machine."))
        self.refuse("terraform.py names a Terraform address that the pinned modules do not have: " + host_state.VM, "tool readers of host: ", **testfile)
        self.runs = {"any_run": {"resource_changes": []}}
        self.refuse("terraform.py names a Terraform address that the pinned modules do not have: " + host_state.VM,
                    "tool readers of host: no mocked run", **testfile)

    def test_a_read_that_waits_for_the_apply_fails(self):
        self.runs["park_guard_accepts_vm_and_state_only_patch_delete"]["resource_changes"].append(
            {"address": "module.guardrails.data.azapi_resource.endpoint", "type": "azapi_resource", "change": {"actions": ["read"], "after": {}}})
        self.refuse("park plan: no read waits for the apply: failed")

    def test_every_reader_notices_a_changed_shape(self):
        def values(run, address, **edit):
            resource = self.resource(run, address)
            (resource.get("values") or resource["change"]["after"]).update(edit)
        host, first, parked = "initialize_host_for_park", "first_host_plan", "parked_host"
        for name, edit in {
                "first plan: creates the VM": lambda: values(first, host_state.VM, type="Microsoft.Compute/other@1"),
                "first plan: the name of the new data disk": lambda: values(first, host_state.DATA_DISK, create_option="Copy"),
                "first plan: custom_data": lambda: values(first, host_state.INVARIANTS, input="other"),
                "first plan: agent digest": lambda: self.runs[first]["output_changes"]["invariants"]["after"].update(agent_sha256="other"),
                "host state: the VM's ID, type and tags": lambda: values(host, host_state.VM, tags=None),
                "host state: the VM's size": lambda: values(host, host_state.VM, body={"properties": {}}),
                "host state: the data disk's ID": lambda: values(host, host_state.DATA_DISK, id="other"),
                "host state: the VM holds no custom_data": lambda: values(host, host_state.VM, custom_data=CUSTOM),
                "host state: the accepted custom_data": lambda: self.runs[host]["outputs"]["invariants"]["value"].update(custom_data="other"),
                "tool readers of host: WorkflowError at line": lambda: values(host, host_state.VM, replace_triggers_external_values=["other"]),
                "parked state: only the data disk is left": lambda: self.runs[parked]["root_module"]["child_modules"][0]["resources"].append(
                    {"address": "module.host.module.nsg[0].azapi_resource.this", "type": "azapi_resource", "values": {}}),
                "parked state: the accepted custom_data": lambda: values(parked, host_state.INVARIANTS, input="other"),
                "self-test 7": lambda: values("billing_month_and_override_budget", "module.guardrails.azurerm_consumption_budget_subscription.credit", time_grain="Monthly"),
                "self-tests 4, 5 and 6": lambda: values("hardened_tailnet", "module.tailnet.tailscale_tailnet_key.join[0]", tags=[]),
                "output join_key": lambda: self.runs["hardened_tailnet"]["output_changes"].clear(),
                "baseline: no diff": lambda: self.resource("baseline_no_diff", "module.tailnet.tailscale_acl.this")["change"].update(actions=["update"]),
                "baseline: the live policy, settings and MagicDNS": lambda: values("baseline_no_diff", "module.tailnet.tailscale_dns_preferences.this", magic_dns=None),
        }.items():
            # The addresses in the tools have their own tests above; to read them takes most of the time.
            with self.subTest(name), patch.object(inspector, "address_findings", return_value=[]):
                self.setUp()
                edit()
                self.refuse(name)
        with self.subTest("a reader that accepts the bytes of another VM"), \
                patch.object(terraform, "stored_custom_data", side_effect=lambda state, **_: CUSTOM):
            self.setUp()
            self.refuse("host state: the VM's fingerprint refuses other custom_data: failed")

    def test_trust_readers(self):
        address = 'module.trust.module.identities["plan"].azurerm_role_assignment.this["state_read"]'
        role = {"address": address, "type": "azurerm_role_assignment", "change": {"actions": ["create"], "after": {"scope": "/subscriptions/fixture"}}}
        outputs = {"authorization": {}, "deallocator_role_id": {}}

        def findings(resources, outputs):
            return inspector.reader_findings({address}, {"trust_storage_and_authorization": {"resource_changes": resources, "output_changes": outputs}}, sources=[])
        self.assertEqual(findings([role], outputs), [])
        self.assertEqual(findings([role], {}), ["tool readers of trust: bootstrap: the outputs: failed"])
        for resources in ([], [dict(role, change={"after": {"scope": None}})]):
            self.assertEqual(findings(resources, outputs), ["tool readers of trust: bootstrap: the scope of every role assignment: failed"])


class MockPlanTests(unittest.TestCase):
    def test_the_webhook_goes_alone_and_keeps_its_addresses(self):
        budgets = [{"address": address, "change": {"actions": ["update"], "before": {"amount": 5, "notification": 1}, "after": {"amount": 5, "notification": 2}}}
                   for address in sorted(inspector.BUDGET_ADDRESSES)]
        webhook = [{"address": address, "change": {"actions": ["delete"]}} for address in sorted(inspector.WEBHOOK_ADDRESSES)]
        mail = {"address": 'module.action_group["email"].azapi_resource.this', "change": {"actions": ["no-op"]}}
        amount = copy.deepcopy(budgets)
        amount[0]["change"]["after"]["amount"] = 6
        self.assertEqual(inspector.webhook_off_findings({"resource_changes": [*budgets, *webhook, mail]}), [])
        for name, changes in {"a part stays": [*budgets, *webhook[1:], mail], "a budget goes": [*budgets[1:], *webhook, mail],
                              "the mails go": [*budgets, *webhook, dict(mail, change={"actions": ["delete"]})], "another amount": [*amount, *webhook, mail]}.items():
            with self.subTest(name):
                self.assertTrue(inspector.webhook_off_findings({"resource_changes": changes}))

        def findings(folder, addresses):
            resources = [{"mode": "managed", "address": "module.guardrails." + address} for address in addresses]
            return inspector.webhook_address_findings(folder + "/host-lifecycle.tftest.hcl", {"root_module": {"resources": resources}})
        without = {*inspector.BUDGET_ADDRESSES, mail["address"]}
        self.assertEqual(findings("tests", without | inspector.WEBHOOK_ADDRESSES), [])
        self.assertEqual(findings("tests-no-webhook", without), [])
        self.assertTrue(findings("tests", without))
        self.assertTrue(findings("tests-no-webhook", without | inspector.WEBHOOK_ADDRESSES))
        self.assertTrue(findings("tests", without | {address.replace("deallocator", "deallocator[0]") for address in inspector.WEBHOOK_ADDRESSES}))

    def test_budget_payload_thresholds_respect_maintenance(self):
        text = (BASE / "modules/guardrails/webhook.tf").read_text()
        ratio = re.search(r'threshold_ratio\s*=\s*"(.*)"', text)[1]
        expression = re.search(r'expression\s*=\s*"(@.*)"', text)[1]
        expression = expression.replace('${local.threshold_ratio}', ratio).replace('${var.name}', 'fixture').replace('${split("/", var.subscription_resource_id)[2]}', '00000000-0000-0000-0000-000000000000')
        rendered = expression.replace('${var.billing_month_verified}', 'true')
        for kind, budget, amount, expected in (("rg", 5.03, 4.024, True), ("rg", 5.03, 4.02, True), ("rg", 35, 27.99, False), ("subscription", 100.17, 85.1445, True), ("subscription", 101.7, 86.44, True), ("subscription", 100, 84.99, False)):
            payload = {"schemaId": "AIP Budget Notification", "data": {"SubscriptionId": "00000000-0000-0000-0000-000000000000", "BudgetName": f"fixture-{kind}", "Budget": budget, "NotificationThresholdAmount": amount}}
            self.assertEqual(budget_alerts.evaluate(rendered, payload, {}), expected)

    def test_secret_resource_and_pem_rejections(self):
        for typ, after in (("tls_private_key", {}), ("random_password", {}), ("azurerm_storage_account", {}), ("terraform_data", {"private_key_pem": "planted"})):
            self.assertTrue(inspector.inspect_plan({"resource_changes": [{"type": typ, "change": {"after": after}}]}))
        self.assertFalse(inspector.inspect_plan({"resource_changes": []}))

    def test_host_tag_findings(self):
        vm = "module.host.module.vm[0].azapi_resource.this_linux_virtual_machine[0]"

        def change(address, before, after, unknown=None, actions=("update",)):
            return {"address": address, "type": "terraform_data", "change": {
                "actions": list(actions), "before": before, "after": after, "after_unknown": unknown or {}}}
        old, new = {"tags": {"expires": "a"}}, {"tags": {"expires": "b"}}
        same = [change(vm, old, dict(old)), change("disk", old, new, actions=("no-op",)), change("data", None, new, actions=("read",))]
        unchanged, written = "unchanged_host_plans_no_change", "tool_tag_writes_change_only_the_vm"
        for run, changes, good in ((unchanged, same, True), (unchanged, [change(vm, old, new)], False),
                                   (unchanged, [change(vm, old, old, {"tags": True})], False),
                                   (written, [change(vm, old, new)], True), (written, same, False),
                                   (written, [change(vm, old, new), change("nic", old, new)], False)):
            with self.subTest(run=run, changes=changes):
                plan = {"resource_changes": changes}
                self.assertEqual(not inspector.host_tag_findings(run, plan), good)
                with tempfile.TemporaryDirectory() as folder:
                    log = Path(folder) / "log"
                    log.write_text(json.dumps({"type": "test_plan", "@testrun": run, "@testfile": "host-lifecycle.tftest.hcl", "test_plan": plan}))
                    # One plan is not the full log that the reader checks need; they have their own tests above.
                    with patch.object(sys, "argv", ["check-mock-plans.py", str(log)]), patch.object(inspector, "reader_findings", return_value=[]), \
                            contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(inspector.main(), 0 if good else 1, out.getvalue())

    def test_always_on_changes_only_the_status_of_the_daily_shutdown(self):
        schedule = 'module.host.module.vm[0].azapi_resource.this_shutdown_schedule["daily"]'

        def change(address, before, after, actions=("update",)):
            return {"address": address, "type": "terraform_data", "change": {
                "actions": list(actions), "before": {"body": {"properties": before}}, "after": {"body": {"properties": after}}, "after_unknown": {}}}
        on, off = {"status": "Enabled", "timeZoneId": "UTC"}, {"status": "Disabled", "timeZoneId": "UTC"}
        good = change(schedule, on, off)
        self.assertEqual(inspector.host_tag_findings(inspector.ALWAYS_ON_RUN, {"resource_changes": [good]}), [])
        for changes in ([], [change(schedule, on, on)], [change(schedule, off, off)], [change(schedule, on, off | {"timeZoneId": "x"})],
                        [change(schedule, on, off, actions=("delete", "create"))], [good, change("vm", on, off)]):
            with self.subTest(changes=changes):
                self.assertEqual(len(inspector.host_tag_findings(inspector.ALWAYS_ON_RUN, {"resource_changes": changes})), 1)

    def test_a_public_ip_that_names_zones_is_rejected(self):
        for body, count in (({}, 0), ({"zones": ["1", "2", "3"]}, 1)):
            plan = {"resource_changes": [{"type": "azapi_resource", "change": {"after": {
                "type": "Microsoft.Network/publicIPAddresses@2024-01-01",
                "body": {"properties": {"publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"}, **body}}}}]}
            self.assertEqual(len([e for e in inspector.inspect_plan(plan) if "zones" in e]), count)
        module = (BASE / "modules/host/main.tf").read_text().split('module "public_ip" {')[1].split("\n}\n")[0]
        self.assertRegex(module, r"(?m)^  zones\s+= \[\]$")

    def test_network_intermediaries_and_inbound_are_rejected(self):
        for typ in ("azurerm_lb", "azurerm_lb_nat_rule", "azurerm_bastion_host", "azurerm_nat_gateway"):
            self.assertTrue(inspector.inspect_plan({"resource_changes": [{"type": typ, "change": {"after": {}}}]}))
        for kind, props in (("Microsoft.Network/loadBalancers", {}), ("Microsoft.Network/bastionHosts", {}), ("Microsoft.Network/networkSecurityGroups/securityRules", {"direction": "Inbound", "access": "Allow"}), ("Microsoft.Network/publicIPAddresses", {"publicIPAllocationMethod": "Dynamic"})):
            self.assertTrue(inspector.inspect_plan({"resource_changes": [{"type": "azapi_resource", "change": {"after": {"type": kind + "@2024-01-01", "body": {"properties": props}}}}]}))


class MintBoundaryTests(unittest.TestCase):
    def test_forbidden_workflow_relationships_do_not_depend_on_fixture_shas(self):
        allow = json.loads((BASE / "modules/trust/federation-allowlist.json").read_text())["identities"]
        for identity, files in allow.items():
            for file in {file for workflows in allow.values() for file in workflows}:
                for environment in ("plan", "ops", "production", "restore"):
                    for prefix in ("identities", "target_identities") if identity != "mint" else ("identities",):
                        with self.subTest(identity=identity, file=file, environment=environment, prefix=prefix):
                            subject = ("repo:example@1/instance@2:environment:" + environment +
                                       ":job_workflow_ref:example-org/example-instance/.github/workflows/" + file + "@" + "b" * 40)
                            resource = self.credential(identity, subject, prefix)
                            findings = inspector.inspect_plan({"resource_changes": [resource]})
                            if environment in files.get(file, []):
                                self.assertEqual(findings, [])
                            else:
                                self.assertIn("mint boundary: workflow/environment not allowed for identity at " + resource["address"], findings)
        for prefix in ("identities", "target_identities"):
            with self.subTest(prefix=prefix, subject="malformed"):
                resource = self.credential("ops", "malformed", prefix)
                self.assertIn("mint boundary: workflow/environment not allowed for identity at " + resource["address"],
                              inspector.inspect_plan({"resource_changes": [resource]}))

    def credential(self, identity, subject, prefix="identities"):
        return {"address": f'module.trust.module.{prefix}["{identity}"].azurerm_federated_identity_credential.this["pin"]',
                "type": "azurerm_federated_identity_credential",
                "change": {"after": {"subject": subject, "issuer": "https://token.actions.githubusercontent.com",
                                     "audience": ["api://AzureADTokenExchange"]}}}

    def subject(self, file="ph-selftest.yml", environment="production"):
        return (f"repo:example@1/instance@2:environment:{environment}:job_workflow_ref:"
                f"example-org/example-instance/.github/workflows/{file}@" + "b" * 40)

    def azapi_credential(self, identity, subject, typ="azapi_resource", string_body=False):
        body = {"properties": {"issuer": "https://token.actions.githubusercontent.com",
                               "audiences": ["api://AzureADTokenExchange"], "subject": subject}}
        return {"address": f'module.trust.{typ}.extra["pin"]', "type": typ,
                "change": {"after": {
                    "type": "MICROSOFT.ManagedIdentity/userAssignedIdentities/FederatedIdentityCredentials@2023-01-31",
                    "parent_id": "/mock/userAssignedIdentities/id-sf-" + identity,
                    "body": json.dumps(body) if string_body else body}}}

    def test_azapi_credentials_enforce_every_subject_check(self):
        fixture = json.loads((BASE.parent / "tools/tests/fixtures/ops-unapproved-release.json").read_text())
        for typ in ("azapi_resource", "azapi_update_resource", "azapi_resource_action"):
            for string_body in (False, True):
                for identity, subject, expected in (
                    ("mint", self.subject("ph-power.yml", "ops"),
                     "mint boundary: ops/production plane separation violated at "),
                    ("plan", self.subject("ph-power.yml", "plan"),
                     "mint boundary: workflow/environment not allowed for identity at "),
                    ("mint", "environment:production", "federation is not bound to an exact workflow identity"),
                    ("ops", fixture["subjects"][0], "unapproved release can exchange an ops credential"),
                ):
                    with self.subTest(type=typ, string_body=string_body, identity=identity, subject=subject):
                        resource = self.azapi_credential(identity, subject, typ, string_body)
                        findings = inspector.inspect_plan({"resource_changes": [resource]})
                        self.assertIn(expected + resource["address"] if expected.endswith("at ") else expected, findings)

    def test_credentials_are_confined_to_existing_resource_addresses(self):
        for typ in ("azurerm_federated_identity_credential", "azapi_resource", "azapi_update_resource", "azapi_resource_action"):
            for address in ('module.trust.EXTRA["mint"]',
                            'module.trust.module.identities["mint"].TYPE.extra["pin"]',
                            *(['module.trust.module.identities["mint"].TYPE.this["pin"]'] if typ.startswith("azapi_") else []),
                            'module.renamed.TYPE.this["pin"]'):
                with self.subTest(type=typ, address=address):
                    resource = (self.credential("mint", self.subject()) if typ.startswith("azurerm_") else
                                self.azapi_credential("mint", self.subject(), typ, string_body=True))
                    resource["address"] = address.replace("TYPE", typ)
                    resource["change"]["after"]["parent_id"] = "/mock/userAssignedIdentities/id-sf-mint"
                    findings = inspector.inspect_plan({"resource_changes": [resource]})
                    self.assertIn("mint boundary: credential at unexpected address " + resource["address"], findings)
                    self.assertEqual([f for f in findings if f.startswith("mint boundary:")],
                                     ["mint boundary: credential at unexpected address " + resource["address"]])

    def test_azapi_malformed_bodies_fail_closed(self):
        for body in ("invalid JSON", '[]', [], {"properties": None}):
            with self.subTest(body=body):
                resource = self.azapi_credential("mint", self.subject())
                resource["change"]["after"]["body"] = body
                findings = inspector.inspect_plan({"resource_changes": [resource]})
                self.assertIn("federation is not bound to an exact workflow identity", findings)
                self.assertIn("mint boundary: workflow/environment not allowed for identity at " + resource["address"], findings)

    def test_azapi_update_and_action_resolve_resource_id(self):
        for typ in ("azapi_update_resource", "azapi_resource_action"):
            with self.subTest(type=typ):
                resource = self.azapi_credential("mint", self.subject("ph-power.yml", "ops"), typ)
                after = resource["change"]["after"]
                after["resource_id"] = after.pop("parent_id") + "/federatedIdentityCredentials/extra"
                findings = inspector.inspect_plan({"resource_changes": [resource]})
                self.assertIn("mint boundary: ops/production plane separation violated at " + resource["address"], findings)
                self.assertNotIn("mint boundary: credential identity unresolved at " + resource["address"], findings)

    def test_azapi_action_cannot_put_a_credential_beneath_a_uami(self):
        resource = self.azapi_credential("mint", self.subject("ph-power.yml", "ops"), "azapi_resource_action")
        after = resource["change"]["after"]
        after.update({"type": "Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31",
                      "action": "federatedIdentityCredentials/extra", "method": "PUT",
                      "resource_id": after.pop("parent_id")})
        findings = inspector.inspect_plan({"resource_changes": [resource]})
        self.assertIn("mint boundary: ops/production plane separation violated at " + resource["address"], findings)
        self.assertIn("mint boundary: credential at unexpected address " + resource["address"], findings)

    def assert_trust_resource_rejected(self, resource):
        findings = inspector.inspect_plan({"resource_changes": [resource]})
        self.assertTrue(any("trust resource outside allowlist" in finding and
                            resource["address"] in finding and resource["type"] in finding
                            for finding in findings), findings)

    def action_bypass(self, kind, resource_id, action):
        resource = self.azapi_credential("mint", self.subject("ph-power.yml", "ops"), "azapi_resource_action")
        after = resource["change"]["after"]
        after.pop("parent_id")
        after.update(type=kind + "@2023-01-31", resource_id=resource_id, action=action, method="PUT")
        return resource

    def test_trust_bypass_a_resource_group_action_is_rejected(self):
        self.assert_trust_resource_rejected(self.action_bypass(
            "Microsoft.Resources/resourceGroups", "/mock/resourceGroups/rg-fixture",
            "providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-mint/federatedIdentityCredentials/evil"))

    def test_trust_bypass_b_subscription_action_is_rejected(self):
        self.assert_trust_resource_rejected(self.action_bypass(
            "Microsoft.Resources/subscriptions", "/mock/subscription",
            "providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-mint/federatedIdentityCredentials/evil"))

    def test_trust_bypass_c_path_cleaned_uami_actions_are_rejected(self):
        for action in ("/federatedIdentityCredentials/evil", "./federatedIdentityCredentials/evil"):
            with self.subTest(action=action):
                self.assert_trust_resource_rejected(self.action_bypass(
                    "Microsoft.ManagedIdentity/userAssignedIdentities", "/mock/userAssignedIdentities/id-sf-mint", action))

    def deployment_template(self):
        return {"resources": [{"type": "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials",
                               "apiVersion": "2023-01-31", "name": "id-sf-mint/evil",
                               "properties": {"issuer": "https://token.actions.githubusercontent.com",
                                              "audiences": ["api://AzureADTokenExchange"],
                                              "subject": self.subject("ph-power.yml", "ops")}}]}

    def test_trust_bypass_d_azapi_nested_template_is_rejected(self):
        resource = {"address": "module.trust.azapi_resource.evil", "type": "azapi_resource", "change": {"after": {
            "type": "Microsoft.Resources/deployments@2022-09-01",
            "body": {"properties": {"template": self.deployment_template(), "mode": "Incremental"}}}}}
        self.assert_trust_resource_rejected(resource)

    def test_trust_bypass_e_azurerm_json_template_is_rejected(self):
        for typ in ("azurerm_template_deployment", "azurerm_resource_group_template_deployment",
                    "azurerm_subscription_template_deployment", "azurerm_management_group_template_deployment",
                    "azurerm_tenant_template_deployment"):
            with self.subTest(type=typ):
                self.assert_trust_resource_rejected({"address": "module.trust." + typ + ".evil", "type": typ,
                    "change": {"after": {"template_content": json.dumps(self.deployment_template())}}})

    def test_trust_bypass_f_unknown_azapi_type_is_rejected(self):
        for after in ({}, {"type": None}, {"type": "Microsoft.Storage/storageAccounts@2024-01-01"}):
            for unknown in ({"type": True}, True):
                with self.subTest(after=after, unknown=unknown):
                    resource = {"address": "module.trust.module.backups.azapi_resource.this", "type": "azapi_resource",
                                "change": {"after": after, "after_unknown": unknown}}
                    findings = inspector.inspect_plan({"resource_changes": [resource]})
                    self.assertIn(resource["address"] + ": missing/unknown ARM resource type", findings)
        resource["change"] = {"after": {}}
        self.assertIn(resource["address"] + ": missing/unknown ARM resource type",
                      inspector.inspect_plan({"resource_changes": [resource]}))

    def test_trust_unlisted_type_at_legitimate_address_is_rejected(self):
        resource = {"address": 'module.trust.module.identities["mint"].azurerm_user_assigned_identity.this',
                    "type": "azurerm_resource_group_template_deployment", "change": {"after": {}}}
        self.assert_trust_resource_rejected(resource)

    def test_non_fic_azapi_string_bodies_never_pass(self):
        for body in ("invalid JSON", json.dumps({"properties": {"direction": "Inbound", "access": "Allow"}}),
                     json.dumps({}), json.dumps("unexpected")):
            with self.subTest(body=body):
                resource = {"address": "module.network.azapi_resource.rule", "type": "azapi_resource", "change": {"after": {
                    "type": "microsoft.network/networksecuritygroups/securityrules@2024-01-01", "body": body}}}
                try:
                    findings = inspector.inspect_plan({"resource_changes": [resource]})
                except (ValueError, TypeError, AttributeError):
                    continue
                self.assertTrue(findings)

    def test_non_fic_malformed_types_never_pass(self):
        for kind in (None, True, 1, {}, []):
            with self.subTest(kind=kind):
                resource = {"address": "module.network.azapi_resource.rule", "type": "azapi_resource",
                            "change": {"after": {"type": kind, "body": {}}}}
                try:
                    findings = inspector.inspect_plan({"resource_changes": [resource]})
                except (ValueError, TypeError, AttributeError):
                    continue
                self.assertTrue(findings)

    def test_plane_boundary_survives_allowlist_edits(self):
        allow_path = BASE / "modules/trust/federation-allowlist.json"
        original_read = Path.read_text
        # Give the auditor the same corrupted policy Terraform would render.
        for file, replaced in (("ph-selftest.yml", None), ("ph-deploy.yml", None),
                               ("ph-power.yml", "ph-selftest.yml")):
            with self.subTest(file=file):
                allow = json.loads(allow_path.read_text())
                if replaced:
                    self.assertNotIn(file, allow["identities"]["mint"], "Expected the original allowlist before swapping a file")
                    self.assertIn(replaced, allow["identities"]["mint"], "Expected the original file before swapping it")
                    del allow["identities"]["mint"][replaced]
                allow["identities"]["mint"][file] = ["ops"]
                def read_text(path, *args, **kwargs):
                    return json.dumps(allow) if path == allow_path else original_read(path, *args, **kwargs)
                resource = self.credential("mint", self.subject(file, "ops"))
                with patch.object(Path, "read_text", read_text):
                    findings = inspector.inspect_plan({"resource_changes": [resource]})
                    self.assertIn("mint boundary: ops/production plane separation violated at " + resource["address"],
                                  findings)
                    self.assertNotIn("mint boundary: workflow/environment not allowed for identity at " + resource["address"], findings)

    def test_plane_boundary_rejects_cross_plane_allowlist_entries(self):
        allow_path = BASE / "modules/trust/federation-allowlist.json"
        original_read = Path.read_text
        ops_files = ("ph-ops.yml", "ph-power.yml", "ph-cost-guard.yml", "ph-backup-verify.yml")
        production_files = ("ph-deploy.yml", "ph-vault-move.yml", "ph-move.yml", "ph-teardown.yml",
                            "ph-rotate-age.yml", "ph-selftest.yml", "ph-restore.yml")
        cases = [(identity, file, environment) for identity in ("mint", "deploy", "restore")
                 for file in ops_files for environment in ("ops", "production", "restore")]
        cases += [(identity, "ph-selftest.yml", "ops") for identity in ("mint", "deploy", "restore")]
        cases += [("ops", file, environment) for file in production_files for environment in ("ops", "production", "restore")]
        cases += [("ops", "ph-ops.yml", environment) for environment in ("plan", "production", "restore")]
        for identity, file, environment in cases:
            for prefix in ("identities", "target_identities") if identity != "mint" else ("identities",):
                with self.subTest(identity=identity, file=file, environment=environment, prefix=prefix):
                    allow = json.loads(allow_path.read_text())
                    allow["identities"][identity][file] = [environment]
                    def read_text(path, *args, **kwargs):
                        return json.dumps(allow) if path == allow_path else original_read(path, *args, **kwargs)
                    resource = self.credential(identity, self.subject(file, environment), prefix)
                    with patch.object(Path, "read_text", read_text):
                        findings = inspector.inspect_plan({"resource_changes": [resource]})
                        self.assertIn("mint boundary: ops/production plane separation violated at " + resource["address"],
                                      findings)
                        self.assertNotIn("mint boundary: workflow/environment not allowed for identity at " + resource["address"], findings)

    def test_credential_identity_resolves_from_parent_and_fails_closed(self):
        for identity in ("plan", "mint", "deploy", "restore", "ops"):
            environment = {"plan": "plan", "restore": "restore", "ops": "ops"}.get(identity, "production")
            file = {"plan": "ph-plan.yml", "restore": "ph-restore.yml", "ops": "ph-ops.yml"}.get(identity, "ph-deploy.yml")
            with self.subTest(identity=identity):
                resource = self.credential(identity, self.subject(file, environment))
                resource["address"] = 'module.renamed.azurerm_federated_identity_credential.this["pin"]'
                after = resource["change"]["after"]
                after["parent_id"] = "/mock/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-" + identity
                self.assertEqual(inspector.inspect_plan({"resource_changes": [resource]}),
                                 ["mint boundary: credential at unexpected address " + resource["address"]])
                after["subject"] = self.subject("ph-power.yml" if identity != "ops" else "ph-deploy.yml", "production")
                self.assertIn("mint boundary: workflow/environment not allowed for identity at " + resource["address"],
                              inspector.inspect_plan({"resource_changes": [resource]}))
        for parent in (None, "/mock/unrecognized", "/mock/userAssignedIdentities/id-sf-unknown"):
            with self.subTest(parent=parent):
                resource = self.credential("mint", self.subject())
                resource["address"] = 'module.renamed.azurerm_federated_identity_credential.this["pin"]'
                resource["change"]["after"]["parent_id"] = parent
                self.assertIn("mint boundary: credential identity unresolved at " + resource["address"],
                              inspector.inspect_plan({"resource_changes": [resource]}))

    def test_known_invalid_parent_cannot_fall_back_to_module_address(self):
        for typ in ("azurerm_federated_identity_credential", "azapi_resource", "azapi_update_resource"):
            for parent in ("", "/mock/unrecognized", "/mock/userAssignedIdentities/id-sf-foo",
                           "/mock/userAssignedIdentities/id-sf-mint-x", "/mock/userAssignedIdentities/id-sf-mint/extra"):
                with self.subTest(type=typ, parent=parent):
                    resource = (self.credential("mint", self.subject()) if typ.startswith("azurerm_") else
                                self.azapi_credential("mint", self.subject(), typ))
                    resource["address"] = f'module.trust.module.identities["mint"].{typ}.this["pin"]'
                    resource["change"]["after"]["parent_id"] = parent
                    self.assertIn("mint boundary: credential identity unresolved at " + resource["address"],
                                  inspector.inspect_plan({"resource_changes": [resource]}))

    def test_absent_and_unknown_parent_can_use_existing_address(self):
        for parent in ("absent", "null", "unknown"):
            with self.subTest(parent=parent):
                resource = self.credential("mint", self.subject())
                if parent != "absent":
                    resource["change"]["after"]["parent_id"] = None
                if parent == "unknown":
                    resource["change"]["after_unknown"] = {"parent_id": True}
                self.assertEqual(inspector.inspect_plan({"resource_changes": [resource]}), [])

    def test_azurerm_alternate_identity_field_is_checked(self):
        for identity in ("mint", "foo", "mint-x", "ops"):
            for null_parent in (False, True):
                with self.subTest(identity=identity, null_parent=null_parent):
                    resource = self.credential("mint", self.subject())
                    if null_parent:
                        resource["change"]["after"]["parent_id"] = None
                        resource["change"]["after_unknown"] = {"parent_id": True}
                    resource["change"]["after"]["user_assigned_identity_id"] = "/mock/userAssignedIdentities/id-sf-" + identity
                    findings = inspector.inspect_plan({"resource_changes": [resource]})
                    if identity == "mint":
                        self.assertEqual(findings, [])
                    elif identity == "ops":
                        self.assertIn("mint boundary: credential identity disagrees with address at " + resource["address"], findings)
                    else:
                        self.assertIn("mint boundary: credential identity unresolved at " + resource["address"], findings)

    def test_fixture_relationships_use_resolved_identity(self):
        fixture = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())
        for typ in ("azurerm_federated_identity_credential", "azapi_resource", "azapi_update_resource"):
            for case in fixture["cases"]:
                for identity in case["identities"]:
                    with self.subTest(type=typ, identity=identity, subject=case["subject"]):
                        resource = (self.credential("plan", case["subject"]) if typ.startswith("azurerm_") else
                                    self.azapi_credential(identity, case["subject"], typ, string_body=True))
                        resource["change"]["after"]["parent_id"] = "/mock/userAssignedIdentities/id-sf-" + identity
                        self.assertIn("mint boundary: forbidden subject can exchange " + resource["address"],
                                      inspector.inspect_plan({"resource_changes": [resource]}))

    def test_credential_identity_mismatch_is_rejected(self):
        resource = self.credential("deploy", self.subject())
        resource["change"]["after"]["parent_id"] = "/mock/userAssignedIdentities/id-sf-ops"
        self.assertIn("mint boundary: credential identity disagrees with address at " + resource["address"],
                      inspector.inspect_plan({"resource_changes": [resource]}))

    def test_mint_resolved_permissions_match_each_grants_allowed_action_sets(self):
        fragments = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["plan_fragments"]
        self.assertEqual(inspector.inspect_plan(fragments["allowed"]), [])
        for grant, role in (("backup_write", "backup-writer"), ("backup_read", "blob-reader"), ("delegation", "delegation")):
            for field, action in (("data_actions", "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/delete"),
                                  ("actions", "Microsoft.Authorization/roleAssignments/write"),
                                  ("not_actions", "Microsoft.Storage/storageAccounts/read"),
                                  ("not_data_actions", "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read")):
                with self.subTest(grant=grant, field=field):
                    plan = json.loads(json.dumps(fragments["allowed"]))
                    if grant == "backup_read":
                        # Resolve a definition with the built-in reader's documented
                        # permissions, so its name cannot hide an added permission.
                        plan["resource_changes"].append({"address": 'module.trust.azurerm_role_definition.vault["vault_authorization_reader"]',
                            "type": "azurerm_role_definition", "change": {"after": {
                            "name": "Storage Blob Data Reader", "role_definition_resource_id": "/mock/role/blob-reader",
                            "permissions": [{"actions": ["Microsoft.Storage/storageAccounts/blobServices/containers/read",
                                                         "Microsoft.Storage/storageAccounts/blobServices/generateUserDelegationKey/action"],
                                             "data_actions": ["Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read"]}]}}})
                        assignment = next(r for r in plan["resource_changes"] if r["type"] == "azurerm_role_assignment" and r.get("address", "").endswith('["backup_read"]'))
                        assignment["change"]["after"]["role_definition_id"] = "/mock/role/blob-reader"
                        self.assertEqual(inspector.inspect_plan(plan), [])
                    definition = next(r["change"]["after"] for r in plan["resource_changes"]
                                      if r["type"] == "azurerm_role_definition" and r["change"]["after"]["role_definition_resource_id"] == "/mock/role/" + role)
                    definition["permissions"].append({field: [action]})
                    assignment = next(r for r in plan["resource_changes"] if r["type"] == "azurerm_role_assignment" and r.get("address", "").endswith(f'["{grant}"]'))
                    self.assertIn(f"mint grant {grant} has permissions outside its allowed action sets at " + assignment["address"],
                                  inspector.inspect_plan(plan))

    def test_allowlist_is_complete_and_excludes_probe(self):
        allow = json.loads((BASE / "modules/trust/federation-allowlist.json").read_text())
        self.assertEqual(set(allow["identities"]), {"plan", "deploy", "ops", "restore", "mint"})
        self.assertEqual(allow["primary_environments"], {
            "plan": "plan", "ops": "ops", "mint": "production", "deploy": "production", "restore": "restore"},
            "Changing a primary environment renames existing credentials")
        expected = {
            "ops": {f + ".yml": ["ops"] for f in ("ph-ops", "ph-power", "ph-cost-guard", "ph-backup-verify")},
            "mint": {f + ".yml": ["production"] for f in (
                "ph-deploy", "ph-vault-move", "ph-move", "ph-teardown", "ph-rotate-age", "ph-selftest")},
            "deploy": {**{f + ".yml": ["production"] for f in ("ph-deploy", "ph-teardown", "ph-rotate-age", "ph-selftest")},
                       **{f + ".yml": ["production", "restore"] for f in ("ph-move", "ph-restore", "ph-vault-move")}},
            "plan": {f + ".yml": ["plan"] for f in ("ph-plan", "ph-tailnet-import", "sf-merge-gate", "ph-selftest")},
            "restore": {f + ".yml": ["restore"] for f in ("ph-restore", "ph-move", "ph-vault-move")},
        }
        for identity, files in expected.items():
            with self.subTest(identity=identity):
                self.assertEqual(allow["identities"][identity], files)
        for files in allow["identities"].values():
            self.assertNotIn("sf-oidc-probe.yml", files)
        self.assertNotIn("sf-merge-gate.yml", allow["tailscale"]["plan"])
        self.assertNotIn("ph-vault-move.yml", allow["tailscale"]["deploy"])

    def test_every_forbidden_fixture_subject_is_rejected(self):
        fixture = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())
        for case in fixture["cases"]:
            for identity in case["identities"]:
                with self.subTest(subject=case["subject"], identity=identity):
                    credential = {"address": f'module.trust.module.identities["{identity}"].azurerm_federated_identity_credential.this["bad"]',
                                  "type": "azurerm_federated_identity_credential",
                                  "change": {"after": {"subject": case["subject"], "issuer": fixture["issuer"], "audience": [fixture["audience"]]}}}
                    self.assertTrue(inspector.inspect_plan({"resource_changes": [credential]}))

    def test_mint_plan_fragments_enforce_grant_keys(self):
        fragments = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["plan_fragments"]
        for name, expected in (("forbidden", "mint has forbidden grant key at "), ("allowed", None)):
            with self.subTest(fragment=name):
                findings = inspector.inspect_plan(fragments[name])
                if expected:
                    address = fragments[name]["resource_changes"][0]["address"]
                    self.assertIn(expected + address, findings)
                else:
                    self.assertEqual(findings, [])
        # An allowed key must still reject the wrong role, independently of key/scope checks.
        plan = json.loads(json.dumps(fragments["allowed"]))
        resource = plan["resource_changes"][-1]
        resource["change"]["after"].pop("role_definition_id")
        resource["change"]["after"]["role_definition_name"] = "Reader"
        self.assertIn("mint grant delegation must use sffixture SF Delegation Key at " + resource["address"],
                      inspector.inspect_plan(plan))

    def test_mint_grants_reject_other_keys_and_nonbackup_scopes(self):
        fragments = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["plan_fragments"]
        for key in ("state_read", "authorization_read", "backup_read", "backup_write", "delegation"):
            with self.subTest(key=key):
                plan = json.loads(json.dumps(fragments["allowed"]))
                resource = next(r for r in plan["resource_changes"] if r["type"] == "azurerm_role_assignment" and r.get("address", "").endswith('["backup_read"]'))
                resource["address"] = 'module.trust.module.identities["mint"].azurerm_role_assignment.this["' + key + '"]'
                resource["change"]["after"]["scope"] = resource["change"]["after"]["scope"].replace("/containers/backups", "/containers/tfstate")
                self.assertTrue(inspector.inspect_plan(plan))

    def test_mint_twin_resources_are_rejected_without_assignments(self):
        for typ in ("azurerm_user_assigned_identity", "azurerm_federated_identity_credential", "terraform_data"):
            with self.subTest(resource_type=typ):
                resource = {"address": 'module.trust.module.target_identities["mint"].' + typ + '.this',
                            "type": typ, "change": {"after": {}}}
                self.assertIn("mint must have no tenant twin", inspector.inspect_plan({"resource_changes": [resource]}))

    def test_mint_compute_action_is_rejected_at_every_scope(self):
        for scope in ("/mock/subscription", "/mock/rg", "/mock/storage"):
            for action in ("Microsoft.Compute/virtualMachines/read", "Microsoft.Compute/virtualMachines/runCommands/*", "*"):
                with self.subTest(scope=scope, action=action):
                    plan = {"resource_changes": [
                        {"address": 'module.trust.azurerm_role_definition.vault["delegation"]',
                         "type": "azurerm_role_definition", "change": {"after": {"name": "sffixture SF Delegation Key", "role_definition_resource_id": "/mock/role", "permissions": [{"actions": [action]}]}}},
                        {"address": 'module.trust.module.identities["mint"].azurerm_role_assignment.this["delegation"]', "type": "azurerm_role_assignment",
                         "change": {"after": {"role_definition_id": "/mock/role", "scope": scope}}}
                    ]}
                    self.assertTrue(any("mint has Microsoft.Compute" in finding for finding in inspector.inspect_plan(plan)))
                    # AzureRM computes a name when a custom role ID is supplied;
                    # after an apply the mock name is arbitrary. Audit the resolved ID's actions.
                    plan["resource_changes"][1]["change"]["after"]["role_definition_name"] = "computed-custom-role"
                    self.assertTrue(any("mint has Microsoft.Compute" in finding for finding in inspector.inspect_plan(plan)))
                    plan["resource_changes"][0]["change"]["after"]["permissions"] = [{"actions": ["Microsoft.Storage/storageAccounts/blobServices/generateUserDelegationKey/action"]}]
                    plan["resource_changes"][1]["change"]["after"]["scope"] = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-sffixture-vault/providers/Microsoft.Storage/storageAccounts/sffixturebackups"
                    # Supply the independent inputs and owning principal required
                    # by the complete trust-grant audit, retaining the clean case.
                    context = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["plan_fragments"]["allowed"]
                    plan["output_changes"] = context["output_changes"]
                    plan["resource_changes"].append(next(r for r in context["resource_changes"] if r["type"] == "azurerm_user_assigned_identity"))
                    plan["resource_changes"][1]["change"]["after"]["principal_id"] = "00000000-0000-0000-0000-000000000000"
                    plan["resource_changes"][1]["change"]["after"]["role_definition_name"] = "sffixture SF Delegation Key"
                    self.assertFalse(inspector.inspect_plan(plan))

    def test_mint_allowed_keys_are_bound_to_exact_roles(self):
        fragments = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["plan_fragments"]
        for grant, expected in (("backup_write", "SF Backup Writer"), ("backup_read", "Storage Blob Data Reader"),
                                ("delegation", "SF Delegation Key")):
            for role in ("SF Vault Authorization Reader", "SF Assignment Writer", "SF Backup Writer", "SF Delegation Key"):
                if role == expected:
                    continue
                with self.subTest(grant=grant, role=role):
                    plan = json.loads(json.dumps(fragments["allowed"]))
                    definition = plan["resource_changes"][0]["change"]["after"]
                    definition["name"] = "sffixture " + role
                    definition["permissions"] = [{"actions": ["Microsoft.Authorization/roleAssignments/write"]}]
                    assignment = next(r for r in plan["resource_changes"] if r["type"] == "azurerm_role_assignment" and r.get("address", "").endswith(f'["{grant}"]'))
                    assignment["change"]["after"].pop("role_definition_name", None)
                    assignment["change"]["after"]["role_definition_id"] = definition["role_definition_resource_id"]
                    role_name = expected if grant == "backup_read" else "sffixture " + expected
                    self.assertIn(f"mint grant {grant} must use {role_name} at " + assignment["address"],
                                  inspector.inspect_plan(plan))

    def test_mint_scopes_match_exact_vault_and_account(self):
        fragments = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["plan_fragments"]
        for grant in ("backup_write", "backup_read", "delegation"):
            for old, new in (("sffixturebackups", "foreignbackups"), ("rg-sffixture-vault", "rg-other"),
                             ("/subscriptions/", "/unexpected/subscriptions/")):
                with self.subTest(grant=grant, replacement=new):
                    plan = json.loads(json.dumps(fragments["allowed"]))
                    assignment = next(r for r in plan["resource_changes"] if r["type"] == "azurerm_role_assignment" and r.get("address", "").endswith(f'["{grant}"]'))
                    assignment["change"]["after"]["scope"] = assignment["change"]["after"]["scope"].replace(old, new)
                    self.assertIn("mint grant must use the backups container/account at " + assignment["address"],
                                  inspector.inspect_plan(plan))

    def test_mint_mock_plan_uses_independent_vault_inputs(self):
        fragments = json.loads((BASE.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["plan_fragments"]
        plan = json.loads(json.dumps(fragments["allowed"]).replace("sffixture", "sfsecond"))
        subscription = str(uuid.uuid5(uuid.NAMESPACE_DNS, "vault-second.example.test"))
        plan = json.loads(json.dumps(plan).replace("00000000-0000-0000-0000-000000000000", subscription))
        plan["resource_changes"].append({"address": "module.trust.azurerm_resource_group.vault",
                                         "type": "azurerm_resource_group", "change": {"after": {"name": "rg-sfsecond-vault"}}})
        definition = plan["resource_changes"][0]
        definition["address"] = 'module.trust.azurerm_role_definition.vault["backup_writer"]'
        definition["change"]["after"]["scope"] = "/subscriptions/" + subscription
        # Actual verbose Terraform events have no variables field, including the
        # role_names_include_instance_prefix run. Their vault declarations vary.
        self.assertEqual(inspector.inspect_plan(plan), [])
        for grant in ("backup_write", "backup_read", "delegation"):
            with self.subTest(grant=grant):
                bad = json.loads(json.dumps(plan))
                assignment = next(r for r in bad["resource_changes"] if r["type"] == "azurerm_role_assignment" and r.get("address", "").endswith(f'["{grant}"]'))
                assignment["change"]["after"]["scope"] = assignment["change"]["after"]["scope"].replace("sfsecondbackups", "otherbackups")
                self.assertIn("mint grant must use the backups container/account at " + assignment["address"],
                              inspector.inspect_plan(bad))

    def test_mint_builtin_compute_roles_are_rejected(self):
        for role in ("Contributor", "Reader", "Virtual Machine Contributor"):
            with self.subTest(role=role):
                resource = {"address": 'module.trust.module.identities["mint"].azurerm_role_assignment.this["delegation"]',
                            "type": "azurerm_role_assignment", "change": {"after": {"role_definition_name": role, "scope": "/mock/rg"}}}
                self.assertIn("mint grant delegation must use sffixture SF Delegation Key at " + resource["address"],
                              inspector.inspect_plan({"resource_changes": [resource]}))

class TrustInventoryTests(unittest.TestCase):
    def test_all_30_real_trust_plans_have_allowlisted_resources(self):
        self.assertTrue(getattr(inspector, "TRUST_RESOURCES", []), "Trust resource allowlist must be explicit and nonempty")
        with tempfile.TemporaryDirectory() as temporary:
            root = trust_renderer.render(BASE, Path(temporary) / "rendered", trust_targets())
            init = subprocess.run(["terraform", f"-chdir={root}", "init", "-backend=false", "-input=false", "-lockfile=readonly"],
                                  text=True, capture_output=True, check=False)
            self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
            result = subprocess.run(["terraform", f"-chdir={root}", "test", "-json", "-verbose"],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            events = [json.loads(line) for line in result.stdout.splitlines()]
            plans = [event for event in events if event.get("type") == "test_plan"]
            self.assertEqual(len(plans), 30, "Must audit every real rendered trust plan")
            # Expected-failure testruns can emit partial plans without identities.
            self.assertTrue(any(r["type"] == "azurerm_user_assigned_identity"
                                for event in plans for r in event["test_plan"]["resource_changes"]))
            for event in plans:
                with self.subTest(run=event["@testrun"]):
                    resources = event["test_plan"]["resource_changes"]
                    self.assertGreater(len(resources), 0)
                    self.assertEqual(inspector.trust_resource_findings(event["test_plan"]), [])
                    self.assertEqual(inspector.trust_grant_findings(event["test_plan"]), [])
                    self.assertEqual(inspector.role_definition_findings(event["test_plan"]), [])
                    for resource in resources:
                        with self.subTest(address=resource["address"]):
                            values = resource["change"].get("after") or resource["change"].get("before") or {}
                            kind = str(values.get("type", "")).split("@", 1)[0].lower() if resource["type"].startswith("azapi_") else ""
                            self.assertEqual(sum(resource["type"] == typ and kind == arm_kind and resource["mode"] == mode and
                                                 bool(pattern.fullmatch(resource["address"]))
                                                 for typ, arm_kind, mode, pattern in inspector.TRUST_RESOURCES), 1, resource["address"])
            log = Path(temporary) / "plans.jsonl"
            log.write_text(result.stdout)
            audit = subprocess.run(["python3", str(BASE.parent / "tools/check-mock-plans.py"), str(log)],
                                   text=True, capture_output=True, check=False)
            self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
            self.assertIn("30 plan(s), 0 finding(s)", audit.stdout)

    def lock_action(self):
        return {"address": "module.trust.azapi_resource_action.lock_container_retention[0]", "type": "azapi_resource_action",
                "change": {"after": {"type": "Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies@2023-05-01",
                                     "method": "POST", "action": "lock", "when": "apply"}}}

    def test_only_exact_existing_retention_action_is_allowlisted(self):
        resource = self.lock_action()
        self.assertEqual(inspector.inspect_plan({"resource_changes": [resource]}), [])
        for field, value in (("method", "PUT"), ("method", "PATCH"), ("method", "DELETE"), ("method", "post"),
                             ("action", "/lock"), ("action", "./lock"), ("action", "a/b"), ("action", "a.b"),
                             ("action", "Lock"), ("when", "destroy"), ("method", None), ("action", None)):
            with self.subTest(field=field, value=value):
                resource = self.lock_action()
                resource["change"]["after"][field] = value
                self.assertTrue(inspector.inspect_plan({"resource_changes": [resource]}))
        for field in ("type", "method", "action", "when"):
            with self.subTest(unknown=field):
                resource = self.lock_action()
                resource["change"]["after_unknown"] = {field: True}
                self.assertTrue(inspector.inspect_plan({"resource_changes": [resource]}))
        resource = self.lock_action()
        resource["address"] = "module.trust.azapi_resource_action.extra[0]"
        self.assertTrue(inspector.inspect_plan({"resource_changes": [resource]}))

    def test_azapi_kind_is_bound_to_address_and_deployments_are_forbidden(self):
        for kind in ("Microsoft.Resources/deployments", "Microsoft.Resources/deploymentStacks", "Microsoft.ManagedIdentity/userAssignedIdentities"):
            for typ in ("azapi_resource", "azapi_update_resource"):
                with self.subTest(kind=kind, type=typ):
                    resource = {"address": "module.trust.module.backups.azapi_resource.this", "type": typ,
                                "change": {"after": {"type": kind + "@2024-01-01"}}}
                    self.assertTrue(inspector.inspect_plan({"resource_changes": [resource]}))
        resource["type"] = "azapi_resource"
        resource["change"]["after"]["type"] = "MICROSOFT.STORAGE/storageAccounts@2024-01-01"
        self.assertEqual(inspector.inspect_plan({"resource_changes": [resource]}), [])
        resource["mode"] = "data"
        self.assertTrue(inspector.inspect_plan({"resource_changes": [resource]}))

    def test_trust_file_metadata_enforces_inventory_even_without_trust_addresses(self):
        resource = {"address": "unrecognized_resource.evil", "type": "unrecognized_resource", "change": {"after": {}}}
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "plan.jsonl"
            log.write_text(json.dumps({"type": "test_plan", "@testfile": "tests/trust.tftest.hcl",
                                       "test_plan": {"resource_changes": [resource]}}) + "\n")
            result = subprocess.run(["python3", str(BASE.parent / "tools/check-mock-plans.py"), str(log)],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("unrecognized_resource.evil: trust resource outside allowlist", result.stdout)

    def test_every_inventory_row_binds_its_address(self):
        # One legitimate address per inventory row; preserve type/kind/mode while
        # moving it elsewhere. Calling this check directly prevents other policy
        # findings from hiding a missing address comparison.
        subscription_module = "module.workload_rg_subscription_00000000_0000_0000_0000_000000000000"
        cases = [
            ("azurerm_resource_group", "", "managed", "module.trust.azurerm_resource_group.vault"),
            ("azurerm_role_definition", "", "managed", 'module.trust.azurerm_role_definition.target["host_operator"]'),
            ("azurerm_role_definition", "", "managed", 'module.trust.azurerm_role_definition.vault["backup_writer"]'),
            ("azurerm_role_definition", "", "managed", "module.trust.azurerm_role_definition.migration_writer"),
            ("azurerm_role_assignment", "", "managed", 'module.trust.azurerm_role_assignment.operator["backups"]'),
            ("terraform_data", "", "managed", "module.trust.terraform_data.trust_home"),
            ("azurerm_user_assigned_identity", "", "managed", 'module.trust.module.identities["ops"].azurerm_user_assigned_identity.this'),
            ("azurerm_federated_identity_credential", "", "managed", 'module.trust.module.identities["ops"].azurerm_federated_identity_credential.this["pin"]'),
            ("azurerm_role_assignment", "", "managed", 'module.trust.module.identities["ops"].azurerm_role_assignment.this["backup_read"]'),
            ("azurerm_key_vault", "", "managed", "module.trust.azurerm_key_vault.this"),
            ("azapi_resource", "microsoft.storage/storageaccounts/blobservices/containers/immutabilitypolicies", "managed", "module.trust.azapi_resource.container_retention[0]"),
            ("azapi_resource_action", "microsoft.storage/storageaccounts/blobservices/containers/immutabilitypolicies", "managed", "module.trust.azapi_resource_action.lock_container_retention[0]"),
            ("azapi_resource", "microsoft.storage/storageaccounts", "managed", "module.trust.module.backups.azapi_resource.this"),
            ("azapi_resource", "microsoft.authorization/locks", "managed", "module.trust.module.state.azapi_resource.lock[0]"),
            ("azapi_update_resource", "microsoft.storage/storageaccounts/blobservices", "managed", "module.trust.module.state.module.blob_service[0].azapi_update_resource.this"),
            ("azapi_resource", "microsoft.storage/storageaccounts/blobservices/containers", "managed", 'module.trust.module.state.module.containers["tfstate"].azapi_resource.this'),
            ("azapi_resource", "microsoft.storage/storageaccounts/managementpolicies", "managed", "module.trust.module.backups.module.management_policy[0].azapi_resource.this"),
            ("azapi_resource", "microsoft.resources/resourcegroups", "managed", subscription_module + '.module.workload_rg["alpha"].azapi_resource.this[0]'),
            ("azapi_resource", "microsoft.resources/resourcegroups", "data", subscription_module + '.data.azapi_resource.host_owned["alpha"]'),
        ]
        self.assertEqual(len(cases), len(inspector.TRUST_RESOURCES))
        covered = set()
        for typ, kind, mode, address in cases:
            with self.subTest(type=typ, kind=kind, mode=mode, address=address):
                values = {"type": kind + "@2023-01-01"} if kind else {}
                if typ == "azapi_resource_action":
                    values.update(method="POST", action="lock")
                resource = {"address": address, "type": typ, "mode": mode, "change": {"after": values}}
                self.assertEqual(inspector.trust_resource_findings({"resource_changes": [resource]}), [])
                covered.update(i for i, (t, k, m, pattern) in enumerate(inspector.TRUST_RESOURCES)
                               if (typ, kind, mode) == (t, k, m) and pattern.fullmatch(address))
                for bad_address in (f"module.trust.{typ}.evil", address.replace('["ops"]', '["evil"]') if '["ops"]' in address else address + ".evil"):
                    with self.subTest(bad_address=bad_address):
                        resource["address"] = bad_address
                        findings = inspector.trust_resource_findings({"resource_changes": [resource]})
                        self.assertIn(f"{bad_address}: trust resource outside allowlist ({typ}, {kind})", findings)
        self.assertEqual(covered, set(range(len(inspector.TRUST_RESOURCES))))

    def test_drill_role_inventory_binds_vault_address(self):
        for key, accepted in (("drill_host_operator", True), ("host_operator", False)):
            with self.subTest(key=key):
                resource = {"address": f'module.trust.azurerm_role_definition.vault["{key}"]',
                            "type": "azurerm_role_definition", "mode": "managed", "change": {"after": {}}}
                findings = inspector.trust_resource_findings({"resource_changes": [resource]})
                self.assertEqual(not findings, accepted, findings)

    def test_delete_only_inventory_uses_before_values(self):
        for kind, accepted in (("Microsoft.Storage/storageAccounts", True), ("Microsoft.Resources/deployments", False)):
            with self.subTest(kind=kind):
                resource = {"address": "module.trust.module.backups.azapi_resource.this", "type": "azapi_resource",
                            "change": {"actions": ["delete"], "after": None, "before": {"type": kind + "@2023-01-01"}}}
                findings = inspector.inspect_plan({"resource_changes": [resource]}, trust_plan=True)
                if accepted:
                    self.assertEqual(findings, [])
                else:
                    self.assertIn(resource["address"] + ": trust resource outside allowlist (azapi_resource, microsoft.resources/deployments)", findings)

    def test_mock_audit_threat_model_is_documented(self):
        text = (BASE / "README.md").read_text()
        for phrase in ("fail-closed CI check", "accidental drift", "deliberately malicious edit", "CODEOWNERS", "operator review",
                       "resources that no test run enables", "provisioners", "parent_id", "resource_id", "data sources", "plan-guard",
                       "high-severity findings"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)


class TrustGrantTests(unittest.TestCase):
    def plan(self, identity="ops", key="backup_read", role="Storage Blob Data Reader", scope=None, module_name="identities"):
        subscription = "/subscriptions/00000000-0000-0000-0000-000000000000"
        vault = subscription + "/resourceGroups/rg-sffixture-vault"
        self.vault = vault
        self.mint = vault + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-mint"
        self.backups = vault + "/providers/Microsoft.Storage/storageAccounts/sffixturebackups/blobServices/default/containers/backups"
        self.principal = "00000000-0000-0000-0000-000000000000"
        address = f'module.trust.module.{module_name}["{identity}"].azurerm_role_assignment.this["{key}"]'
        return {"variables": {key: {"value": value} for key, value in {
            "prefix": "sffixture", "vault_subscription_id": self.principal,
            "vault_tenant_id": "same", "target_tenant_id": "same", "operator_object_id": self.principal,
            "state_account_name": "sffixturestate", "custody": "vault", "role_home_target": "alpha",
            "targets": {"alpha": {"subscription_resource_id": subscription, "resource_group_name": "rg-fixture"}},
        }.items()}, "resource_changes": [
            {"address": f'module.trust.module.{module_name}["{identity}"].azurerm_user_assigned_identity.this',
             "type": "azurerm_user_assigned_identity", "change": {"after": {"principal_id": self.principal}}},
            {"address": address, "type": "azurerm_role_assignment", "change": {"after": {
                "role_definition_name": role, "scope": scope or self.backups, "principal_id": self.principal}}}]}

    def assert_grant_rejected(self, plan, reason):
        address = plan["resource_changes"][-1]["address"]
        findings = inspector.inspect_plan(plan, trust_plan=True)
        self.assertIn(address + ": trust grant " + reason, findings)

    def drill_definition(self):
        subscription = self.vault.split("/resourceGroups/")[0]
        return {"address": 'module.trust.azurerm_role_definition.vault["drill_host_operator"]',
                "type": "azurerm_role_definition", "change": {"after": {
                    "name": "sffixture SF Drill Host Operator", "scope": subscription,
                    "assignable_scopes": [subscription], "role_definition_resource_id": "/mock/role/drill_host_operator",
                    "permissions": [{"actions": [
                        "Microsoft.Compute/virtualMachines/read", "Microsoft.Compute/virtualMachines/start/action",
                        "Microsoft.Compute/virtualMachines/deallocate/action", "Microsoft.Compute/virtualMachines/runCommands/*"],
                        "data_actions": [], "not_actions": [], "not_data_actions": []}]}}}

    def drill_plan(self, identity="ops", module_name="identities", cross_tenant=False):
        plan = self.plan(identity=identity, key="drill_host_operator", module_name=module_name)
        plan["resource_changes"].insert(0, self.drill_definition())
        assignment = plan["resource_changes"][-1]["change"]["after"]
        assignment.update(scope=self.vault.split("/resourceGroups/")[0] + "/resourceGroups/rg-sffixture-drill",
                          role_definition_id="/mock/role/drill_host_operator")
        assignment.pop("role_definition_name")
        if cross_tenant:
            plan["variables"]["target_tenant_id"]["value"] = "other"
        return plan

    def test_drill_operator_grant_is_reviewed_for_ops_and_restore_only(self):
        for cross_tenant in (False, True):
            for identity in ("ops", "restore"):
                with self.subTest(identity=identity, cross_tenant=cross_tenant):
                    self.assertEqual(inspector.inspect_plan(self.drill_plan(identity, cross_tenant=cross_tenant), trust_plan=True), [])
        for identity, module_name, reason in (
                ("mint", "identities", "key outside reviewed grants"),
                ("plan", "identities", "key outside reviewed grants"),
                ("deploy", "identities", "key outside reviewed grants"),
                ("ops", "target_identities", "key outside reviewed grants"),
                ("restore", "target_identities", "key outside reviewed grants"),
                ("ops", "identities", "scope differs from reviewed grant"),
                ("ops", "identities", "role differs from reviewed grant")):
            with self.subTest(identity=identity, module=module_name, reason=reason):
                plan = self.drill_plan(identity, module_name, cross_tenant=True)
                values = plan["resource_changes"][-1]["change"]["after"]
                if reason.startswith("scope"):
                    values["scope"] = self.vault.split("/resourceGroups/")[0] + "/resourceGroups/rg-fixture"
                if reason.startswith("role"):
                    values["role_definition_id"] = "/mock/role/host_operator"
                    plan["resource_changes"].insert(0, {
                        "address": 'module.trust.azurerm_role_definition.target["host_operator"]',
                        "type": "azurerm_role_definition", "change": {"after": {
                            "role_definition_resource_id": "/mock/role/host_operator",
                            "assignable_scopes": [plan["variables"]["targets"]["value"]["alpha"]["subscription_resource_id"]]}}})
                self.assert_grant_rejected(plan, reason)
                findings = inspector.inspect_plan(plan, trust_plan=True)
                if reason.startswith("role"):
                    self.assertEqual(findings, [plan["resource_changes"][-1]["address"] + ": trust grant " + reason])
                if identity == "mint":
                    self.assertIn("mint has forbidden grant key at " + plan["resource_changes"][-1]["address"], findings)

    def test_drill_role_definition_and_target_assignable_scopes_fail_closed(self):
        plan = self.drill_plan()
        subscription = self.vault.split("/resourceGroups/")[0]
        extra_subscription = "/subscriptions/" + str(uuid.uuid5(uuid.NAMESPACE_DNS, "extra.example.test"))
        target = {"address": 'module.trust.azurerm_role_definition.target["host_operator"]',
                  "type": "azurerm_role_definition", "change": {"after": {
                      "role_definition_resource_id": "/mock/role/host_operator", "assignable_scopes": [subscription]}}}
        plan["resource_changes"].insert(1, target)
        self.assertEqual(inspector.inspect_plan(plan, trust_plan=True), [])
        nullable = json.loads(json.dumps(plan))
        nullable["resource_changes"][0]["change"]["after"]["permissions"][0].update(not_actions=None, not_data_actions=None)
        self.assertEqual(inspector.inspect_plan(nullable, trust_plan=True), [])
        # Verbose test plans omit variables and carry the independent root inputs instead.
        fallback = json.loads(json.dumps(plan))
        fallback["output_changes"] = {"trust_audit_inputs": {"after": {key: entry["value"] for key, entry in fallback.pop("variables").items()}}}
        self.assertEqual(inspector.inspect_plan(fallback, trust_plan=True), [])
        # Rejected targets retain independently exported vault inputs only.
        partial = self.drill_plan()
        vault_inputs = {key: entry["value"] for key, entry in partial.pop("variables").items()
                        if key not in {"targets", "role_home_target"}}
        partial["output_changes"] = {"trust_audit_vault_inputs": {"after": vault_inputs}}
        self.assertEqual(inspector.inspect_plan(partial, trust_plan=True), [])
        for mutation in ("missing_inputs", "bad_role", "target_without_inputs"):
            with self.subTest(partial=mutation):
                bad = json.loads(json.dumps(partial))
                if mutation == "missing_inputs":
                    bad.pop("output_changes")
                elif mutation == "bad_role":
                    bad["resource_changes"][0]["change"]["after"]["scope"] = extra_subscription
                else:
                    bad["resource_changes"].append(json.loads(json.dumps(target)))
                self.assertTrue(inspector.role_definition_findings(bad))
        cases = [("extra_action", action) for action in ("Microsoft.Compute/virtualMachines/write", "*")]
        cases += [(name, None) for name in ("missing_action", "data_action", "not_actions", "not_data_actions", "wrong_name",
                  "target_scope", "management_group", "foreign_drill_rg", "missing_assignable_scopes", "unknown_assignable_scopes",
                  "target_extra_scope", "target_missing_scopes", "target_unknown_scopes", "missing_targets", "non_drill_assignment")]
        # Every constrained field must reject missing and unresolved values, including nested permissions.
        cases += [(mode, field) for mode in ("missing_field", "unknown_field") for field in ("name", "scope", "permissions")]
        cases += [(mode, field) for mode in ("missing_permission", "unknown_permission") for field in ("actions", "data_actions", "not_actions", "not_data_actions")]
        for name, value in cases:
            with self.subTest(case=name, value=value):
                bad = json.loads(json.dumps(plan))
                definition, target_definition = bad["resource_changes"][:2]
                after = definition["change"]["after"]
                permissions = after["permissions"][0]
                if name == "extra_action":
                    permissions["actions"].append(value)
                elif name == "missing_action":
                    permissions["actions"].pop()
                elif name in ("data_action", "not_actions", "not_data_actions"):
                    permissions["data_actions" if name == "data_action" else name] = ["Microsoft.Compute/virtualMachines/read"]
                elif name == "wrong_name":
                    after["name"] = "sffixture SF Host Operator"
                elif name == "target_scope":
                    after["assignable_scopes"].append(extra_subscription)
                elif name == "management_group":
                    after["assignable_scopes"].append("/providers/Microsoft.Management/managementGroups/example")
                elif name == "foreign_drill_rg":
                    after["assignable_scopes"] = [extra_subscription + "/resourceGroups/rg-sffixture-drill"]
                elif name == "missing_assignable_scopes":
                    after.pop("assignable_scopes")
                elif name == "unknown_assignable_scopes":
                    definition["change"]["after_unknown"] = {"assignable_scopes": True}
                elif name == "target_extra_scope":
                    target_definition["change"]["after"]["assignable_scopes"].append(extra_subscription)
                elif name == "target_missing_scopes":
                    target_definition["change"]["after"].pop("assignable_scopes")
                elif name == "target_unknown_scopes":
                    target_definition["change"]["after_unknown"] = {"assignable_scopes": [True]}
                elif name == "missing_targets":
                    bad["variables"].pop("targets")
                elif name == "non_drill_assignment":
                    bad["resource_changes"][-1]["change"]["after"]["scope"] = subscription + "/resourceGroups/rg-fixture"
                elif name == "missing_field":
                    after.pop(value)
                elif name == "unknown_field":
                    definition["change"]["after_unknown"] = {value: True}
                elif name == "missing_permission":
                    permissions.pop(value)
                elif name == "unknown_permission":
                    definition["change"]["after_unknown"] = {"permissions": [{value: [True]}]}
                findings = inspector.inspect_plan(bad, trust_plan=True)
                address = (target_definition if name.startswith("target_") and name != "target_scope" or name == "missing_targets" else
                           bad["resource_changes"][-1] if name == "non_drill_assignment" else definition)["address"]
                self.assertTrue(any(f.startswith(address + ": trust role ") for f in findings), findings)

    def test_drill_config_leaves_rendered_trust_targets_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configs = [{"targets": trust_targets()}, {"targets": trust_targets(), "drill_targets": {"drill": {
                "subscription_resource_id": "/subscriptions/00000000-0000-0000-0000-000000000000",
                "resource_group_name": "rg-sffixture-drill", "location": "uksouth"}}}]
            for index, config in enumerate(configs):
                path = root / f"config-{index}.json"
                path.write_text(json.dumps(config))
                result = subprocess.run([sys.executable, str(BASE.parent / "tools/render-trust.py"), str(BASE),
                                         str(root / f"rendered-{index}"), "--config", str(path)],
                                        text=True, capture_output=True, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for filename in ("composition_override.tf.json", "workload-subscriptions.tf.json"):
                with self.subTest(file=filename):
                    self.assertEqual((root / "rendered-0/stacks/trust" / filename).read_bytes(),
                                     (root / "rendered-1/stacks/trust" / filename).read_bytes())

    def test_ops_managed_identity_contributor_on_mint_is_rejected(self):
        plan = self.plan(key="evil", role="Managed Identity Contributor")
        plan["resource_changes"][-1]["change"]["after"]["scope"] = self.mint
        self.assert_grant_rejected(plan, "key outside reviewed grants")
        self.assert_grant_rejected(plan, "scope under Microsoft.ManagedIdentity")

    def test_ops_owner_on_vault_is_rejected(self):
        plan = self.plan(key="evil", role="Owner")
        plan["resource_changes"][-1]["change"]["after"]["scope"] = self.vault
        self.assert_grant_rejected(plan, "key outside reviewed grants")

    def test_operator_credential_contributor_on_other_principal_is_rejected(self):
        plan = self.plan(role="Managed Identity Federated Identity Credential Contributor")
        resource = plan["resource_changes"][-1]
        resource["address"] = 'module.trust.azurerm_role_assignment.operator["backups"]'
        resource["change"]["after"].update(scope=self.mint, principal_id="other-principal")
        self.assert_grant_rejected(plan, "principal differs from reviewed input/identity")
        self.assert_grant_rejected(plan, "role differs from reviewed grant")

    def test_restore_unconditioned_rbac_admin_on_vault_is_rejected(self):
        plan = self.plan(identity="restore", key="evil", role="Role Based Access Control Administrator")
        plan["resource_changes"][-1]["change"]["after"].update(scope=self.vault, condition=None)
        self.assert_grant_rejected(plan, "key outside reviewed grants")
        self.assert_grant_rejected(plan, "RBAC administrator requires reviewed condition")

    def test_reviewed_grant_fields_fail_closed(self):
        self.assertEqual(inspector.inspect_plan(self.plan(), trust_plan=True), [])
        cases = (("role_definition_name", "Owner", "role differs from reviewed grant"),
                 ("role_definition_id", "/mock/unknown-role", "role differs from reviewed grant"),
                 ("scope", "/mock/other-container", "scope differs from reviewed grant"),
                 ("principal_id", "other-principal", "principal differs from reviewed input/identity"),
                 ("condition", "true", "condition differs from reviewed grant"),
                 ("condition_version", "2.0", "condition differs from reviewed grant"),
                 ("delegated_managed_identity_resource_id", "/mock/identity", "delegated identity is not reviewed"))
        for field, value, reason in cases:
            with self.subTest(field=field):
                plan = self.plan()
                plan["resource_changes"][-1]["change"]["after"][field] = value
                self.assert_grant_rejected(plan, reason)
        for field, _, reason in cases[:4]:
            with self.subTest(unknown=field):
                plan = self.plan()
                if field == "role_definition_id":
                    plan["resource_changes"][-1]["change"]["after"].pop("role_definition_name")
                plan["resource_changes"][-1]["change"]["after_unknown"] = {field: True}
                self.assert_grant_rejected(plan, reason)

    def test_null_or_missing_grant_selectors_are_findings(self):
        for field, reason in (("role_definition_name", "role differs from reviewed grant"),
                              ("scope", "scope differs from reviewed grant"),
                              ("principal_id", "principal differs from reviewed input/identity")):
            for missing in (False, True):
                with self.subTest(field=field, missing=missing):
                    plan = self.plan()
                    if missing:
                        plan["resource_changes"][-1]["change"]["after"].pop(field)
                    else:
                        plan["resource_changes"][-1]["change"]["after"][field] = None
                    self.assert_grant_rejected(plan, reason)

    def test_write_capable_builtins_are_rejected_outside_reviewed_grants(self):
        for role in ("Owner", "Contributor", "User Access Administrator", "Managed Identity Contributor",
                     "Managed Identity Operator", "Managed Identity Federated Identity Credential Contributor",
                     "Role Based Access Control Administrator"):
            with self.subTest(role=role):
                self.assert_grant_rejected(self.plan(role=role), "role differs from reviewed grant")

    def test_operator_grants_bind_role_scope_and_input(self):
        for key, role, account, container in (("backups", "Storage Blob Data Reader", "backups", "backups"),
                                               ("staging", "Storage Blob Data Contributor", "staging", "restore-staging")):
            for field, value, reason in ((None, None, None), ("principal_id", "other-principal", "principal differs from reviewed input/identity"),
                                         ("role_definition_name", "Owner", "role differs from reviewed grant"),
                                         ("scope", "/mock/other", "scope differs from reviewed grant")):
                with self.subTest(key=key, field=field):
                    plan = self.plan(role=role)
                    resource = plan["resource_changes"][-1]
                    resource["address"] = f'module.trust.azurerm_role_assignment.operator["{key}"]'
                    resource["change"]["after"]["scope"] = self.vault + f"/providers/Microsoft.Storage/storageAccounts/sffixture{account}/blobServices/default/containers/{container}"
                    if field:
                        resource["change"]["after"][field] = value
                        self.assert_grant_rejected(plan, reason)
                    else:
                        self.assertEqual(inspector.inspect_plan(plan, trust_plan=True), [])


    def test_target_grant_keys_roles_scopes_and_conditions_in_both_tenant_modes(self):
        roles = {
            "plan": ("Reader", "Cost Management Reader", "SF Authorization Reader"),
            "deploy": ("Contributor", "Cost Management Contributor", "Role Based Access Control Administrator", "SF Prerequisite Reader"),
            "ops": ("SF Host Operator", "Cost Management Reader"), "restore": ("SF Host Operator",),
        }
        condition = (
            "((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR "
            "(@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {00000000-0000-0000-0000-000000000000} AND "
            "@Request[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'})) AND "
            "((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR "
            "(@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {00000000-0000-0000-0000-000000000000} AND "
            "@Resource[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}))")
        for module_name in ("identities", "target_identities"):
            for identity, identity_roles in roles.items():
                for role in identity_roles:
                    with self.subTest(module=module_name, identity=identity, role=role):
                        plan = self.plan(identity=identity, role=role, module_name=module_name)
                        inputs = plan["variables"]
                        sub = inputs["targets"]["value"]["alpha"]["subscription_resource_id"]
                        subscription_role = role.startswith("Cost Management") or role in {"SF Authorization Reader", "SF Prerequisite Reader"}
                        grant_key = (sub if subscription_role else "alpha") + "-" + role
                        resource = plan["resource_changes"][-1]
                        resource["address"] = f'module.trust.module.{module_name}["{identity}"].azurerm_role_assignment.this["{grant_key}"]'
                        values = resource["change"]["after"]
                        values["scope"] = sub if subscription_role else sub + "/resourceGroups/rg-fixture"
                        if module_name == "target_identities":
                            inputs["target_tenant_id"]["value"] = "other"
                        custom = {"SF Authorization Reader": "authorization_reader", "SF Prerequisite Reader": "prerequisite_reader", "SF Host Operator": "host_operator"}
                        if role in custom:
                            values.pop("role_definition_name")
                            values["role_definition_id"] = "/mock/role/" + custom[role]
                            plan["resource_changes"].insert(0, {"address": f'module.trust.azurerm_role_definition.target["{custom[role]}"]',
                                "type": "azurerm_role_definition", "change": {"after": {"role_definition_resource_id": values["role_definition_id"], "assignable_scopes": [sub]}}})
                        if role == "Role Based Access Control Administrator":
                            plan["resource_changes"].insert(0, {"address": 'module.trust.azurerm_role_definition.target["deallocator"]',
                                "type": "azurerm_role_definition", "change": {"after": {"role_definition_resource_id": "/mock/role/00000000-0000-0000-0000-000000000000", "assignable_scopes": [sub]}}})
                            values.update(condition=condition, condition_version="2.0")
                        self.assertEqual(inspector.inspect_plan(plan, trust_plan=True), [])
                        mutations = [("address", resource["address"].replace(grant_key, grant_key + "-evil"), "key outside reviewed grants"),
                                     ("scope", sub + "/resourceGroups/rg-evil", "scope differs from reviewed grant"),
                                     ("role_definition_name", "Owner", "role differs from reviewed grant"),
                                     ("principal_id", "other-principal", "principal differs from reviewed input/identity")]
                        if role == "Role Based Access Control Administrator":
                            for bad in (None, "true", condition.replace("/delete", "/read"), condition.replace("@Resource", "@Request"),
                                        condition.replace("ServicePrincipal", "User"), condition.replace("00000000", "ffffffff")):
                                mutations.append(("condition", bad, "RBAC administrator requires reviewed condition"))
                            mutations.append(("condition_version", None, "RBAC administrator requires reviewed condition"))
                        for field, bad, reason in mutations:
                            with self.subTest(field=field, bad=bad):
                                altered = json.loads(json.dumps(plan))
                                if field == "address":
                                    altered["resource_changes"][-1][field] = bad
                                else:
                                    altered["resource_changes"][-1]["change"]["after"][field] = bad
                                self.assert_grant_rejected(altered, reason)

    def test_principals_are_resolved_from_input_and_owning_identity(self):
        for operator in (False, True):
            with self.subTest(operator=operator):
                plan = self.plan()
                expected = str(uuid.uuid5(uuid.NAMESPACE_DNS, "operator.example.test" if operator else "ops.example.test"))
                if operator:
                    plan["variables"]["operator_object_id"]["value"] = expected
                    plan["resource_changes"][-1]["address"] = 'module.trust.azurerm_role_assignment.operator["backups"]'
                else:
                    plan["resource_changes"][0]["change"]["after"]["principal_id"] = expected
                self.assert_grant_rejected(plan, "principal differs from reviewed input/identity")
                plan["resource_changes"][-1]["change"]["after"]["principal_id"] = expected
                self.assertEqual(inspector.inspect_plan(plan, trust_plan=True), [])


class EveryPlanIndirectWriteTests(unittest.TestCase):
    def assert_rejected(self, typ, values, reason, unknown=None):
        resource = {"address": "module.host." + typ + ".evil", "type": typ,
                    "change": {"after": values, "after_unknown": unknown or {}}}
        findings = inspector.inspect_plan({"resource_changes": [resource]}, trust_plan=False)
        self.assertIn(resource["address"] + ": " + reason, findings)

    def test_host_bypass_a_and_c_managed_identity_actions_are_rejected(self):
        for kind, resource_id, action in (
                ("Microsoft.Resources/resourceGroups", "/mock/resourceGroups/rg-fixture", "providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-mint/federatedIdentityCredentials/evil"),
                ("Microsoft.Resources/subscriptions", "/mock/subscription", "providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-mint/federatedIdentityCredentials/evil"),
                ("Microsoft.ManagedIdentity/userAssignedIdentities", "/mock/userAssignedIdentities/id-sf-mint", "/federatedIdentityCredentials/evil"),
                ("Microsoft.ManagedIdentity/userAssignedIdentities", "/mock/userAssignedIdentities/id-sf-mint", "./federatedIdentityCredentials/evil"),
                ("Microsoft.Resources/resourceGroups", "/mock/providers/mIcRoSoFt.MaNaGeDiDeNtItY/userAssignedIdentities/id-sf-mint", "write")):
            with self.subTest(kind=kind, action=action, resource_id=resource_id):
                self.assert_rejected("azapi_resource_action", {"type": kind + "@2023-01-31", "resource_id": resource_id,
                                     "action": action, "method": "PUT"}, "resource action targets Microsoft.ManagedIdentity")

    def test_host_resource_action_paths_are_rejected(self):
        for typ in ("azapi_resource_action", "other_resource_action"):
            for action in ("/write", "./write", "a/b", "a.b"):
                with self.subTest(type=typ, action=action):
                    self.assert_rejected(typ, {"type": "Microsoft.Resources/resourceGroups@2023-01-31", "action": action},
                                         "resource action path is not reviewed")

    def test_host_bypass_d_and_e_deployments_are_rejected(self):
        for typ in ("azurerm_template_deployment", "azurerm_resource_group_template_deployment", "azurerm_subscription_template_deployment",
                    "azurerm_management_group_template_deployment", "azurerm_tenant_template_deployment"):
            with self.subTest(type=typ):
                self.assert_rejected(typ, {"template_content": "{}"}, "template deployments/stacks are forbidden")
        for typ in ("azapi_resource", "azapi_update_resource"):
            for kind in ("Microsoft.Resources/deployments", "MICROSOFT.RESOURCES/deploymentStacks"):
                with self.subTest(type=typ, kind=kind):
                    self.assert_rejected(typ, {"type": kind + "@2023-01-31", "body": {}}, "template deployments/stacks are forbidden")

    def test_host_bypass_f_unknown_or_missing_azapi_kind_is_rejected(self):
        for typ in ("azapi_resource", "azapi_update_resource", "azapi_resource_action"):
            for values, unknown in (({}, {}), ({"type": None}, {}), ({"type": ""}, {}),
                                    ({"type": "Microsoft.Storage/storageAccounts@2023-01-31"}, {"type": True}),
                                    ({"type": "Microsoft.Storage/storageAccounts@2023-01-31"}, True)):
                with self.subTest(type=typ, values=values, unknown=unknown):
                    self.assert_rejected(typ, values, "missing/unknown ARM resource type", unknown)


if __name__ == "__main__":
    unittest.main()
