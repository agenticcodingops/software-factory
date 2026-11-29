"""Pin, renderer and mock-plan checks that complement Terraform's runtime assertions."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid

from test_terraform_guards import module
from trust_fixture import targets as trust_targets

BASE = Path(__file__).resolve().parents[2] / "terraform"
renderer = module("render-host")
trust_renderer = module("render-trust")
inspector = module("check-mock-plans")
budget_alerts = module("check-budget-alerts")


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

    def test_protection_and_join_generation_are_literal_and_independent(self):
        text = (BASE / "modules/host/main.tf").read_text()
        self.assertIn("prevent_destroy = true", text)
        self.assertIn("generate_admin_password_or_ssh_key = false", text)
        self.assertNotIn("prevent_destroy = var.", text)
        text = (BASE / "modules/tailnet/main.tf").read_text()
        self.assertIn("replace_triggered_by = [terraform_data.join_generation]", text)
        self.assertNotIn("virtual_machine", text)
        self.assertIn("reset_acl_on_destroy = false", text)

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


class RendererTests(unittest.TestCase):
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
        return {"target": "alpha", "run_id": "7", "environment": "production", "approved": True, "confirm_destroy": "DESTROY alpha", "backup": {"target": "alpha", "vm_id": "/mock/vm", "blob": "backups/final", "version": "fixture", "ciphertext_sha256": "0" * 64, "recipient_fp": "fixture", "size": 42, "verified": True, "successful": True, "reason": "final", "writers_stopped": True, "completed_at": datetime.now(timezone.utc).isoformat()}}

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


class MockPlanTests(unittest.TestCase):
    def test_budget_payload_thresholds_respect_maintenance(self):
        text = (BASE / "modules/guardrails/main.tf").read_text()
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
                    self.assertEqual([f for f in findings if not f.startswith(resource["address"] + ": trust resource outside allowlist")],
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
    def test_all_23_real_trust_plans_have_allowlisted_resources(self):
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
            self.assertEqual(len(plans), 23, "Must audit every real rendered trust plan")
            # Expected-failure testruns can emit partial plans without identities.
            self.assertTrue(any(r["type"] == "azurerm_user_assigned_identity"
                                for event in plans for r in event["test_plan"]["resource_changes"]))
            for event in plans:
                with self.subTest(run=event["@testrun"]):
                    resources = event["test_plan"]["resource_changes"]
                    self.assertGreater(len(resources), 0)
                    self.assertEqual(inspector.trust_resource_findings(event["test_plan"]), [])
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
            self.assertIn("23 plan(s), 0 finding(s)", audit.stdout)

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


if __name__ == "__main__":
    unittest.main()
