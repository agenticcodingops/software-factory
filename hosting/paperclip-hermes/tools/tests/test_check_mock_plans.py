"""The rules of check-mock-plans.py, one by one, on small plans. Each test states every finding that it expects.

The mutation run of the script uses this file (ci/mutation.toml), so call its functions in process and keep the plans small.
"""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import traceback
import unittest
from unittest.mock import patch
import uuid

import host_state_fixture as host_state
import test_terraform_contract as contract
from trust_fixture import targets

inspector, TERRAFORM = contract.inspector, contract.BASE

TARGETS = targets()
ALPHA, BETA = (TARGETS[key]["subscription_resource_id"] for key in ("alpha", "beta"))
VAULT_ID = str(uuid.uuid5(uuid.NAMESPACE_DNS, "vault.example.test"))
VAULT_SUB = "/subscriptions/" + VAULT_ID
VAULT = VAULT_SUB + "/resourceGroups/rg-sffixture-vault"
DRILL = VAULT_SUB + "/resourceGroups/rg-sffixture-drill"
ACCOUNTS = VAULT + "/providers/Microsoft.Storage/storageAccounts/"
BACKUPS = ACCOUNTS + "sffixturebackups/blobServices/default/containers/backups"
STAGING = ACCOUNTS + "sffixturestaging/blobServices/default/containers/restore-staging"
STATE = ACCOUNTS + "sffixturestate/blobServices/default/containers/tfstate"
ADMIN = "Role Based Access Control Administrator"
# The reviewed grants of ADR 0001: identity, key, role and scope. A role that starts with SF is a custom role.
VAULT_GRANTS = [
    ("plan", "authorization_read", "SF Vault Authorization Reader", VAULT_SUB), ("plan", "drill_read", "Reader", DRILL),
    ("plan", "vault_read", "Reader", VAULT), ("plan", "state_read", "Storage Blob Data Reader", STATE),
    ("deploy", "state_write", "Storage Blob Data Contributor", STATE), ("deploy", "drill", "Contributor", DRILL),
    ("ops", "backup_write", "SF Backup Writer", BACKUPS), ("ops", "backup_read", "Storage Blob Data Reader", BACKUPS),
    ("ops", "delegation", "SF Delegation Key", ACCOUNTS + "sffixturebackups"), ("ops", "drill_host_operator", "SF Drill Host Operator", DRILL),
    ("mint", "backup_write", "SF Backup Writer", BACKUPS), ("mint", "backup_read", "Storage Blob Data Reader", BACKUPS),
    ("mint", "delegation", "SF Delegation Key", ACCOUNTS + "sffixturebackups"),
    ("restore", "backup_read", "Storage Blob Data Reader", BACKUPS), ("restore", "staging_write", "Storage Blob Data Contributor", STAGING),
    ("restore", "delegation", "SF Delegation Key", ACCOUNTS + "sffixturestaging"),
    ("restore", "drill_host_operator", "SF Drill Host Operator", DRILL),
    ("restore", "key_read", "Key Vault Secrets User", VAULT + "/providers/Microsoft.KeyVault/vaults/kv-sffixture")]
# The same for each target: identity, role, and whether the scope is the subscription and not the resource group.
TARGET_GRANTS = [
    ("plan", "Reader", False), ("plan", "Cost Management Reader", True), ("plan", "SF Authorization Reader", True),
    ("deploy", "Contributor", False), ("deploy", "Cost Management Contributor", True), ("deploy", ADMIN, False),
    ("deploy", "SF Prerequisite Reader", True), ("ops", "SF Host Operator", False), ("ops", "Cost Management Reader", True),
    ("restore", "SF Host Operator", False)]
DEFINITIONS = {
    "SF Authorization Reader": 'target["authorization_reader"]', "SF Prerequisite Reader": 'target["prerequisite_reader"]',
    "SF Host Operator": 'target["host_operator"]', "SF Deallocator": 'target["deallocator"]',
    "SF Drill Host Operator": 'vault["drill_host_operator"]', "SF Backup Writer": 'vault["backup_writer"]',
    "SF Delegation Key": 'vault["delegation"]', "SF Vault Authorization Reader": 'vault["vault_authorization_reader"]'}
STORAGE = "Microsoft.Storage/storageAccounts/blobServices/"
PERMISSIONS = {
    "SF Drill Host Operator": {"actions": ["Microsoft.Compute/virtualMachines/" + action for action in (
        "read", "start/action", "deallocate/action", "runCommands/*")], "data_actions": [], "not_actions": [], "not_data_actions": []},
    "SF Backup Writer": {"actions": [], "data_actions": [STORAGE + "containers/blobs/add/action", STORAGE + "containers/blobs/write"]},
    "SF Delegation Key": {"actions": [STORAGE + "generateUserDelegationKey/action"]}}
CONDITION = (
    "((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR "
    "(@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {GUIDS} AND "
    "@Request[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'})) AND "
    "((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR "
    "(@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {GUIDS} AND "
    "@Resource[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}))")


def entry(address, typ, after=None, unknown=None, **rest):
    return {"address": address, "type": typ, "change": {"after": after or {}, "after_unknown": unknown or {}}, **rest}


def role_address(identity, key, group="identities"):
    return f'module.trust.module.{group}["{identity}"].azurerm_role_assignment.this["{key}"]'


def trust_plan(cross_tenant=False, guids="deallocator-guid", **inputs):
    """A trust plan with every reviewed role definition, identity and grant."""
    inputs = {"prefix": "sffixture", "vault_subscription_id": VAULT_ID, "vault_tenant_id": "vault", "operator_object_id": "operator-id",
              "target_tenant_id": "target" if cross_tenant else "vault", "state_account_name": "sffixturestate", "custody": "vault",
              "role_home_target": "beta", "targets": targets(), **inputs}
    resources = [entry("module.trust.azurerm_role_definition." + key, "azurerm_role_definition", {
        "name": "sffixture " + role, "scope": VAULT_SUB if key.startswith("vault") else BETA,
        "assignable_scopes": [VAULT_SUB] if key.startswith("vault") else [ALPHA, BETA],
        "role_definition_resource_id": "/mock/roleDefinitions/deallocator-guid" if role == "SF Deallocator" else "/mock/role/" + role,
        "permissions": [PERMISSIONS[role]] if role in PERMISSIONS else []}) for role, key in DEFINITIONS.items()]
    group = "target_identities" if cross_tenant else "identities"
    grants = [("identities", *grant) for grant in VAULT_GRANTS if inputs["custody"] == "vault" or grant[1] != "key_read"]
    for key, target in TARGETS.items():
        sub = target["subscription_resource_id"]
        grants += [(group, identity, (sub if wide else key) + "-" + role, role, sub if wide else sub + "/resourceGroups/" + target["resource_group_name"])
                   for identity, role, wide in TARGET_GRANTS]
    if cross_tenant:
        grants.append((group, "plan", "trust_read", "Reader", BETA + "/resourceGroups/rg-sffixture-trust"))
    resources += [entry(f'module.trust.module.{name}["{identity}"].azurerm_user_assigned_identity.this', "azurerm_user_assigned_identity",
                        {"principal_id": f"{name} {identity}"}) for name, identity in sorted({grant[:2] for grant in grants})]
    for name, identity, key, role, scope in grants:
        values = {"scope": scope, "principal_id": f"{name} {identity}"}
        values |= {"role_definition_id": "/mock/role/" + role} if role in DEFINITIONS else {"role_definition_name": role}
        if role == ADMIN:
            values |= {"condition": CONDITION.replace("GUIDS", guids), "condition_version": "2.0"}
        resources.append(entry(role_address(identity, key, name), "azurerm_role_assignment", values))
    resources += [entry(f'module.trust.azurerm_role_assignment.operator["{key}"]', "azurerm_role_assignment",
                        {"scope": scope, "principal_id": "operator-id", "role_definition_name": role})
                  for key, role, scope in (("backups", "Storage Blob Data Reader", BACKUPS), ("staging", "Storage Blob Data Contributor", STAGING))]
    return {"variables": {key: {"value": value} for key, value in inputs.items()}, "resource_changes": resources}


def find(plan, address):
    return next(resource for resource in plan["resource_changes"] if resource.get("address") == address)


def edit(resource, unknown=None, **values):
    """Set fields of the planned values, or remove them with the value `...`, and set what is unknown."""
    after = resource["change"]["after"]
    after.update(values)
    for key in [key for key, value in after.items() if value is ...]:
        del after[key]
    if unknown:
        resource["change"]["after_unknown"] = unknown


class ReviewedTrustPlanTests(unittest.TestCase):
    def test_every_reviewed_grant_passes(self):
        for name, plan in {"one tenant": trust_plan(), "two tenants": trust_plan(True), "no key vault": trust_plan(custody="file")}.items():
            with self.subTest(name):
                self.assertEqual(inspector.trust_grant_findings(plan), [])
                self.assertEqual(inspector.role_definition_findings(plan), [])
                self.assertEqual(inspector.inspect_plan(plan, trust_plan=True), [])

    def test_the_table_of_target_roles_has_only_the_reviewed_roles(self):
        # The plans above show that no role is missing. An added role would let a wider grant pass.
        self.assertEqual({(identity, role) for identity, roles in inspector.TARGET_ROLES.items() for role in roles},
                         {(identity, role) for identity, role, _ in TARGET_GRANTS})

    def test_inputs_come_from_the_audit_outputs_without_variables(self):
        plan = trust_plan()
        inputs = {key: entry["value"] for key, entry in plan.pop("variables").items()}
        home = {"trust_audit_role_home_target": {"after": "alpha"}}
        self.assertEqual(inspector.trust_inputs(plan), {})
        self.assertEqual(inspector.trust_inputs({"output_changes": home}), {})
        self.assertEqual(inspector.trust_inputs({"output_changes": {"trust_audit_inputs": {"after": inputs}, **home}}), inputs)
        del inputs["role_home_target"]
        for name in ("trust_audit_inputs", "trust_audit_vault_inputs"):
            self.assertEqual(inspector.trust_inputs({"output_changes": {name: {"after": inputs}, **home}}), {**inputs, "role_home_target": "alpha"})
            self.assertEqual(inspector.trust_inputs({"output_changes": {name: {"after": inputs}}}), {**inputs, "role_home_target": None})


KEY, PRINCIPAL = "key outside reviewed grants", "principal differs from reviewed input/identity"
ROLE, SCOPE = "role differs from reviewed grant", "scope differs from reviewed grant"
NO_CONDITION, RBAC = "condition differs from reviewed grant", "RBAC administrator requires reviewed condition"
DELEGATED, INPUTS = "delegated identity is not reviewed", "audit inputs unresolved"


class TrustGrantRuleTests(unittest.TestCase):
    BUILTIN, CUSTOM = role_address("ops", "backup_read"), role_address("ops", "backup_write")
    ADMIN = role_address("deploy", "alpha-" + ADMIN)

    def check(self, address, *reasons, plan=None, unknown=None, **values):
        plan = plan or trust_plan()
        edit(find(plan, address), unknown, **values)
        with self.subTest(address=address, unknown=unknown, **values):
            self.assertEqual(inspector.trust_grant_findings(plan), [f"{address}: trust grant {reason}" for reason in reasons])

    def test_the_barrier_plan_has_no_writer_grant(self):
        # Issue 93: backup_writers_enabled=false takes the backup writers and the delegation keys from ops and mint.
        writers = [role_address(identity, key) for identity in ("mint", "ops") for key in ("backup_write", "delegation")]
        for value in (False, "false", None):
            with self.subTest(value=value):
                plan = trust_plan(backup_writers_enabled=value)
                self.assertCountEqual(inspector.trust_grant_findings(plan), [f"{address}: trust grant {KEY}" for address in writers])
                for address in writers:
                    change = find(plan, address)["change"]
                    change.update(actions=["delete"], before=change["after"], after=None)
                self.assertEqual(inspector.trust_grant_findings(plan), [])
        self.assertEqual(inspector.trust_grant_findings(trust_plan(backup_writers_enabled=True)), [])

    def test_the_stack_gives_the_writer_setting_to_the_audit(self):
        for name, file in (("trust_audit_inputs", "main.tf"), ("trust_audit_vault_inputs", "variables.tf")):
            with self.subTest(name):
                output = (TERRAFORM / "stacks/trust" / file).read_text().split(f'output "{name}" {{', 1)[1].split("\n}\n", 1)[0]
                self.assertRegex(output, r"(?m)^    backup_writers_enabled +=\s*var\.backup_writers_enabled$")

    def test_every_field_of_a_grant_is_checked(self):
        for address in (self.BUILTIN, self.CUSTOM, 'module.trust.azurerm_role_assignment.operator["staging"]'):
            for field, reason in (("principal_id", PRINCIPAL), ("scope", SCOPE)):
                self.check(address, reason, **{field: "/other"})
                self.check(address, reason, **{field: ...})
                self.check(address, reason, unknown={field: True})
            for field, reason in (("condition", NO_CONDITION), ("condition_version", NO_CONDITION), ("delegated_managed_identity_resource_id", DELEGATED)):
                self.check(address, reason, **{field: "2.0"})
            self.check(address, NO_CONDITION, unknown={"condition": True})
            self.check(address, DELEGATED, unknown={"delegated_managed_identity_resource_id": True})
            self.check(address, PRINCIPAL, ROLE, SCOPE, NO_CONDITION, DELEGATED, unknown=True)

    def test_a_scope_under_a_managed_identity_is_named(self):
        for scope, found in (("/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-mint", True),
                             ("/providers/Microsoft.ManagedIdentity", True), ("/providers/Microsoft.ManagedIdentityOther/x", False)):
            self.check(self.BUILTIN, *["scope under Microsoft.ManagedIdentity"] * found, SCOPE, scope=VAULT + scope)

    def test_a_built_in_role_is_bound_to_its_name(self):
        self.check(self.BUILTIN, ROLE, role_definition_name="Reader")
        self.check(self.BUILTIN, ROLE, role_definition_name=...)
        self.check(self.BUILTIN, ROLE, unknown={"role_definition_name": True})
        self.check(self.BUILTIN, unknown={"role_definition_id": True})
        for name, reasons in (("Storage Blob Data Reader", []), ("Owner", [ROLE])):
            plan = trust_plan()
            plan["resource_changes"].append(entry("data.role", "azurerm_role_definition", {"name": name, "role_definition_resource_id": "/mock/id"}))
            self.check(self.BUILTIN, *reasons, plan=plan, role_definition_id="/mock/id")
        self.check(self.BUILTIN, ROLE, role_definition_id="/mock/other")

    def test_a_custom_role_is_bound_to_its_definition(self):
        self.check(self.CUSTOM, ROLE, role_definition_id="/mock/role/SF Host Operator")
        self.check(self.CUSTOM, ROLE, role_definition_id=...)
        self.check(self.CUSTOM, ROLE, unknown={"role_definition_id": True})
        self.check(self.CUSTOM, role_definition_name="sffixture SF Backup Writer")
        self.check(self.CUSTOM, ROLE, role_definition_name="SF Backup Writer")
        definition = 'module.trust.azurerm_role_definition.vault["drill_host_operator"]'
        address = role_address("ops", "drill_host_operator")
        for change in ({"address": "elsewhere"}, {"type": "terraform_data"}, {"change": {"after": {}}}):
            plan = trust_plan()
            plan["resource_changes"].remove(find(plan, role_address("restore", "drill_host_operator")))
            find(plan, definition).update(change)
            self.check(address, ROLE, plan=plan)
            edit(find(plan, address), role_definition_id=...)
            self.check(address, ROLE, plan=plan)

    def test_the_administrator_role_needs_the_reviewed_condition(self):
        good = CONDITION.replace("GUIDS", "deallocator-guid")
        self.check(self.ADMIN, condition=good.replace(" AND ", "\n  AND "))
        for bad in (..., None, "true", good.replace("deallocator-guid", ""), good.replace("deallocator-guid", "other")):
            self.check(self.ADMIN, RBAC, condition=bad)
        for version in (..., "1.0"):
            self.check(self.ADMIN, RBAC, condition_version=version)
        for field in ("condition", "condition_version"):
            self.check(self.ADMIN, RBAC, unknown={field: True})
        self.check(self.BUILTIN, ROLE, RBAC, role_definition_name=ADMIN)
        for identifier in (None, 5):
            plan = trust_plan()
            plan["resource_changes"].remove(find(plan, role_address("deploy", "beta-" + ADMIN)))
            edit(find(plan, 'module.trust.azurerm_role_definition.target["deallocator"]'), role_definition_resource_id=identifier)
            self.check(self.ADMIN, RBAC, plan=plan, condition=good.replace("deallocator-guid", ""))

    def test_the_condition_names_the_deallocator_roles_that_the_hosts_recorded(self):
        hosts = ["/mock/roleDefinitions/OLD-GUID", "/mock/roleDefinitions/deallocator-guid", "old-guid"]
        self.assertEqual(inspector.trust_grant_findings(trust_plan(guids="deallocator-guid, old-guid", host_deallocator_role_ids=hosts)), [])
        plan = trust_plan(host_deallocator_role_ids=hosts)
        self.assertEqual(inspector.trust_grant_findings(plan), [
            f"{role_address('deploy', key + ADMIN)}: trust grant {RBAC}" for key in ("alpha-", "beta-")])

    def test_a_grant_outside_the_reviewed_keys(self):
        for address, reasons in {
                role_address("ops", "evil"): [KEY], 'module.trust.azurerm_role_assignment.operator["state"]': [KEY, PRINCIPAL],
                "module.trust.azurerm_role_assignment.evil": [KEY, PRINCIPAL], self.BUILTIN + ".evil": [KEY, PRINCIPAL]}.items():
            plan = trust_plan()
            find(plan, self.BUILTIN)["address"] = address
            self.check(address, *reasons, plan=plan)
            self.check(address, *reasons, RBAC, plan=plan, role_definition_name=ADMIN)

    def test_a_grant_belongs_to_one_identity_and_one_tenant(self):
        # The identities of the target tenant exist only with two tenants, and then the vault's identities have no target grant.
        for cross_tenant, group, identity, key in (
                (False, "target_identities", "ops", "beta-SF Host Operator"), (False, "target_identities", "plan", "trust_read"),
                (True, "identities", "ops", "beta-SF Host Operator"), (True, "identities", "plan", "trust_read"),
                (True, "target_identities", "ops", "backup_read"), (True, "target_identities", "ops", "trust_read")):
            plan = trust_plan(cross_tenant)
            plan["resource_changes"].append(entry(f'module.trust.module.{group}["{identity}"].azurerm_user_assigned_identity.this',
                                                  "azurerm_user_assigned_identity", {"principal_id": f"{group} {identity}"}))
            address = role_address(identity, key, group)
            plan["resource_changes"].append(entry(address, "azurerm_role_assignment", {"principal_id": f"{group} {identity}", "scope": BACKUPS}))
            self.check(address, KEY, plan=plan)

    def test_the_principal_comes_from_the_identity_resource(self):
        for change in ({"address": "elsewhere"}, {"type": "terraform_data"}, {"change": {"after": {}}}):
            plan = trust_plan()
            plan["resource_changes"] = [r for r in plan["resource_changes"] if r["type"] != "azurerm_role_assignment" or r["address"] == self.BUILTIN]
            find(plan, 'module.trust.module.identities["ops"].azurerm_user_assigned_identity.this').update(change)
            self.check(self.BUILTIN, PRINCIPAL, plan=plan)

    def test_missing_inputs_fail(self):
        self.assertEqual(inspector.trust_grant_findings({}), [])
        self.assertEqual(inspector.trust_grant_findings({"resource_changes": [{}, {"type": "azurerm_role_assignment"}]}),
                         [": trust grant " + reason for reason in (INPUTS, KEY, PRINCIPAL)])
        address = role_address("plan", "trust_read", "target_identities")
        plan = trust_plan(True)
        plan["resource_changes"] = [find(plan, 'module.trust.module.target_identities["plan"].azurerm_user_assigned_identity.this'), find(plan, address)]
        self.check(address, plan=plan)
        for missing in ("role_home_target", "targets"):
            changed = {**plan, "variables": {key: value for key, value in plan["variables"].items() if key != missing}}
            self.check(address, SCOPE, plan=changed)


SECRET, STORAGE_ACTION = "forbidden secret resource/data source in mocked plan/state", "storage credential action in mocked plan/state"
LONG_LIVED, LONG_LIVED_PLAN = "private key or long-lived storage credential in mocked plan/state", "private key or long-lived storage credential in mocked plan"
ISSUER, AUDIENCE = "https://token.actions.githubusercontent.com", "api://AzureADTokenExchange"
FIC = "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31"


class ResourceRuleTests(unittest.TestCase):
    """Rules that look at one resource."""

    def check(self, function, resource, *findings):
        with self.subTest(function=function.__name__, resource=resource):
            self.assertEqual(function({"resource_changes": [resource]}), list(findings))

    def test_indirect_writes(self):
        rule, reviewed = inspector.indirect_resource_findings, "Microsoft.Storage/storageAccounts@2023-01-31"
        kind, path = "r: missing/unknown ARM resource type", "r: resource action path is not reviewed"
        template, identity = "r: template deployments/stacks are forbidden", "r: resource action targets Microsoft.ManagedIdentity"
        self.assertEqual(rule({}), [])
        self.check(rule, {})
        self.check(rule, {"type": "azapi_resource"}, ": missing/unknown ARM resource type")
        for unknown, found in ({}, []), ({"name": True}, []), ({"type": True}, [kind]), (True, [kind]):
            self.check(rule, entry("r", "azapi_resource", {"type": reviewed}, unknown), *found)
        # A second @ does not hide the kind.
        self.check(rule, entry("r", "azapi_resource", {"type": "Microsoft.Resources/deployments@2022@x"}), template)
        self.check(rule, entry("r", "azapi_resource", {"type": "Microsoft.Resources/deploymentStacks@2022"}), template)
        self.check(rule, entry("r", "azurerm_role_definition", {"type": "Microsoft.Resources/deployments"}))
        self.check(rule, entry("r", "azurerm_resource_group_template_deployment"), template)
        for typ in ("azapi_resource_action", "other_resource_action"):
            for unknown, found in ({}, []), ({"action": True}, [path]):
                self.check(rule, entry("r", typ, {"type": reviewed, "action": "lock"}, unknown), *found)
        self.check(rule, entry("r", "azapi_resource_action", {"type": reviewed, "action": "lock"}, True), kind, path)
        for action in ("a/b", "a.b", None):
            self.check(rule, entry("r", "azapi_resource_action", {"type": reviewed, "action": action}), path)
        for resource_id, action, found in (
                ("/mock/providers/Microsoft.ManagedIdentity/x", "write", [identity]), ("/mock/Microsoft.ManagedIdentity", "write", [identity]),
                ("/mock", "Microsoft.ManagedIdentity/x", [path, identity]), ("/mock/Microsoft.ManagedIdentityOther", "write", []), (None, "write", [])):
            self.check(rule, entry("r", "azapi_resource_action", {"type": reviewed, "resource_id": resource_id, "action": action}), *found)

    def test_the_trust_inventory(self):
        rule = inspector.trust_resource_findings
        self.assertEqual(rule({}), [])
        self.check(rule, {}, ": trust resource outside allowlist (, )")
        account, vault = "module.trust.module.state.azapi_resource.this", "module.trust.azurerm_key_vault.this"
        self.check(rule, entry(account, "azapi_resource", {"type": "Microsoft.Storage/storageAccounts@2023@x"}))
        self.check(rule, entry(account, "azapi_resource", {"type": "Microsoft.Storage/storageAccounts@2023"}, mode="data"),
                   account + ": trust resource outside allowlist (azapi_resource, microsoft.storage/storageaccounts)")
        self.check(rule, entry(vault, "azurerm_key_vault", {"type": "standard"}))
        for kind, found in (("Microsoft.Storage/storageAccounts@2023", []), ("Microsoft.Other/x@2023", [
                account + ": trust resource outside allowlist (azapi_resource, microsoft.other/x)"])):
            self.check(rule, {"address": account, "type": "azapi_resource", "change": {"before": {"type": kind}, "after": None}}, *found)
        lock = "module.trust.azapi_resource_action.lock_container_retention[0]"
        values = {"type": "Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies@2023", "method": "POST", "action": "lock"}
        refused = lock + ": trust resource outside allowlist (azapi_resource_action action/method)"
        for change, unknown, found in (
                ({}, {}, []), ({"when": "apply"}, {"output": True}, []), ({}, True, [refused]), ({"when": "destroy"}, {}, [refused]),
                *(({}, {key: True}, [refused]) for key in ("method", "action", "when")),
                *(({key: value}, {}, [refused]) for key, value in (("method", "PUT"), ("action", "unlock")))):
            self.check(rule, entry(lock, "azapi_resource_action", {**values, **change}, unknown), *found)

    def test_every_spelling_of_a_federated_credential(self):
        identity = FIC.rsplit("/", 1)[0] + "@2023-01-31"
        for resource, expected in (
                ({}, False), (entry("r", "azurerm_federated_identity_credential"), True), (entry("r", "azurerm_role_assignment", {"type": FIC}), False),
                (entry("r", "azapi_resource"), False), (entry("r", "azapi_resource", {"type": FIC}), True), (entry("r", "azapi_resource", {"type": identity}), False),
                (entry("r", "azapi_resource_action", {"type": identity, "action": "federatedIdentityCredentials/x"}), True),
                (entry("r", "azapi_resource_action", {"type": identity + "@x", "action": "federatedIdentityCredentials/x"}), True),
                (entry("r", "azapi_update_resource", {"type": identity, "action": "federatedIdentityCredentials/x"}), False),
                (entry("r", "azapi_resource_action", {"type": identity, "action": "revoke"}), False),
                (entry("r", "azapi_resource_action", {"type": "Microsoft.Other/x@1", "action": "federatedIdentityCredentials/x"}), False),
                (entry("r", "azapi_resource_action", {"type": identity}), False)):
            with self.subTest(resource=resource):
                self.assertEqual(inspector.is_federated_credential(resource), expected)

    def test_the_values_of_a_federated_credential(self):
        read, parent = inspector.federated_credential_values, "/mock/userAssignedIdentities/id-sf-ops"
        self.assertEqual(read({"type": "azurerm_federated_identity_credential"}), {"parent_id": None})
        for values, expected in (({"parent_id": "a", "user_assigned_identity_id": "b"}, "a"), ({"user_assigned_identity_id": "b"}, "b")):
            self.assertEqual(read(entry("r", "azurerm_federated_identity_credential", values)), {**values, "parent_id": expected})
        nothing = {"parent_id": None, "issuer": None, "subject": "", "audience": []}
        self.assertEqual(read({"type": "azapi_resource"}), nothing)
        body = {"properties": {"issuer": "i", "subject": "s", "audiences": ["a"]}}
        for value in (body, json.dumps(body)):
            self.assertEqual(read(entry("r", "azapi_resource", {"body": value})), {"parent_id": None, "issuer": "i", "subject": "s", "audience": ["a"]})
        for value in ("{", "[]", [], {"properties": "text"}, {"properties": {"subject": None, "audiences": None}}):
            self.assertEqual(read(entry("r", "azapi_resource", {"body": value})), nothing)
        for values, expected in (({"resource_id": parent + "/FEDERATEDIDENTITYCREDENTIALS/x"}, parent), ({"resource_id": parent}, parent),
                                 ({"parent_id": "p", "resource_id": parent}, "p"), ({"resource_id": 5}, None)):
            self.assertEqual(read(entry("r", "azapi_resource_action", values))["parent_id"], expected)

    def test_credentials_in_a_plan_or_a_state(self):
        rule = inspector.credential_findings
        for typ in ("tls_private_key", "random_password", "azurerm_storage_account", "azurerm_storage_account_sas", "azurerm_storage_account_blob_container_sas"):
            self.assertEqual(rule({"type": typ}, {}), [SECRET])
        for typ in ("azapi_resource_action", "azapi_data_plane_resource"):
            self.assertEqual(rule({"type": typ}, {}), [])
            for action, found in (("listKeys", [STORAGE_ACTION]), ("listAccountSas", [STORAGE_ACTION]), ("lock", [])):
                self.assertEqual(rule({"type": typ}, {"action": action}), found)
        self.assertEqual(rule({"type": "terraform_data"}, {"action": "listKeys"}), [])
        for key in ("private_key_pem", "primary_access_key", "secondary_access_key", "primary_connection_string", "secondary_connection_string"):
            self.assertEqual(rule({"type": "terraform_data"}, {"nested": {key: "x"}}), [LONG_LIVED])

    def test_the_addresses_and_names_of_the_credentials_stay(self):
        allow = json.loads((TERRAFORM / "modules/trust/federation-allowlist.json").read_text())["identities"]
        resources = [entry(f'module.trust.module.identities["{identity}"].azurerm_federated_identity_credential.this["{key}"]', "x", {"name": "github-" + key})
                     for identity in ("plan", "deploy", "ops", "restore") for key in (file[:-len(".yml")].replace("-", "_") for file in allow[identity])]
        self.assertEqual(inspector.credential_address_findings({"resource_changes": resources}), [])
        lost = ["existing credential address/name changed: " + resource["address"] for resource in resources]
        self.assertEqual(inspector.credential_address_findings({"resource_changes": []}), lost)
        self.assertEqual(inspector.credential_address_findings({"resource_changes": [{"address": r["address"]} for r in resources]}), lost)
        self.assertEqual(inspector.credential_address_findings({"resource_changes": [{"address": r["address"], "change": {}} for r in resources]}), lost)
        resources[0]["change"]["after"]["name"] = "other"
        self.assertEqual(inspector.credential_address_findings({"resource_changes": resources}), lost[:1])


class RoleDefinitionTests(unittest.TestCase):
    DRILL, TARGET = (f"module.trust.azurerm_role_definition.{key}" for key in ('vault["drill_host_operator"]', 'target["host_operator"]'))
    TARGET_SCOPES = ": trust role target assignable scopes differ from target subscriptions or are unresolved"
    DEFINITION = ": trust role drill definition differs from reviewed name, scopes or permissions, or is unresolved"
    ASSIGNMENT = ": trust role drill assignment must use the drill resource group"

    def check(self, address, reason, plan=None, unknown=None, **values):
        plan = plan or trust_plan()
        edit(find(plan, address), unknown, **values)
        with self.subTest(address=address, unknown=unknown, **values):
            self.assertEqual(inspector.role_definition_findings(plan), [address + reason] if reason else [])

    def test_target_roles_stay_in_the_target_subscriptions(self):
        self.check(self.TARGET, "", assignable_scopes=[BETA, ALPHA])
        self.check(self.TARGET, "", unknown={"assignable_scopes": [False], "id": True})
        for scopes in (..., None, [ALPHA], [ALPHA, BETA, VAULT_SUB], {ALPHA: 1, BETA: 2}):
            self.check(self.TARGET, self.TARGET_SCOPES, assignable_scopes=scopes)
        for unknown in (True, {"assignable_scopes": True}, {"assignable_scopes": [False, True]}, {"assignable_scopes": {"x": [True]}}):
            self.check(self.TARGET, self.TARGET_SCOPES, unknown=unknown)
        plan = trust_plan(targets={})
        plan["resource_changes"] = [find(plan, self.TARGET)]
        self.check(self.TARGET, self.TARGET_SCOPES, plan=plan, assignable_scopes=[])

    def test_the_drill_role_is_exact(self):
        permission = PERMISSIONS["SF Drill Host Operator"]
        self.check(self.DRILL, "", permissions=[{**permission, "not_actions": None}])
        for field, values in {
                "name": (..., None, "SF Drill Host Operator"), "scope": (..., None, ALPHA), "assignable_scopes": (..., None, [VAULT_SUB, ALPHA], []),
                "permissions": (..., None, [], {"x": 1}, [permission, permission], ["x"], [{**permission, "actions": None}],
                                [{**permission, "actions": permission["actions"][1:]}], [{**permission, "actions": [*permission["actions"], "*"]}],
                                *([{**permission, field: value}] for field in ("data_actions", "not_actions", "not_data_actions") for value in (["*"], "")),
                                *([{key: value for key, value in permission.items() if key != field}] for field in permission))}.items():
            for value in values:
                self.check(self.DRILL, self.DEFINITION, **{field: value})
            self.check(self.DRILL, self.DEFINITION, unknown={field: True})
        self.check(self.DRILL, self.DEFINITION, unknown=True)

    def test_the_drill_role_is_assigned_only_in_the_drill_group(self):
        address = role_address("restore", "drill_host_operator")
        self.check(address, self.ASSIGNMENT, scope=VAULT)
        self.check(address, self.ASSIGNMENT, scope=...)
        self.check(address, self.ASSIGNMENT, unknown={"scope": True})
        self.check(address, self.ASSIGNMENT, unknown=True)
        self.check(address, "", unknown={"id": True})
        plan = trust_plan()
        plan["resource_changes"].append(entry("x", "terraform_data", {"role_definition_id": "/mock/role/SF Drill Host Operator"}))
        self.check(address, "", plan=plan)

    def test_missing_parts_do_not_stop_the_check(self):
        self.assertEqual(inspector.role_definition_findings({}), [])
        self.assertEqual(inspector.role_definition_findings({"resource_changes": [{}, {"type": "azurerm_role_definition"}, {"type": "azurerm_role_assignment"}]}), [])
        plan = trust_plan()
        # Without an ID of the drill role there is no role to compare an assignment with.
        self.check(self.DRILL, "", plan=plan, role_definition_resource_id=...)
        plan["resource_changes"].append({"type": "azurerm_role_assignment"})
        self.check(self.DRILL, "", plan=plan)
        plan = trust_plan()
        plan["resource_changes"].insert(0, {"type": "terraform_data"})
        self.check(self.DRILL, self.DEFINITION, plan=plan, name="other")
        self.check(self.DRILL, "", plan=plan, name="sffixture SF Drill Host Operator")
        plan["resource_changes"].append({"type": "azurerm_role_assignment", "change": {"after": {"role_definition_id": "/mock/role/SF Drill Host Operator"}}})
        self.assertEqual(inspector.role_definition_findings(plan), [self.ASSIGNMENT])


def subject(file, environment, repository="example-org/example-instance", sha="b" * 40):
    return f"repo:example@1/instance@2:environment:{environment}:job_workflow_ref:{repository}/.github/workflows/{file}@{sha}"


def credential(identity, claim, group="identities", **values):
    return entry(f'module.trust.module.{group}["{identity}"].azurerm_federated_identity_credential.this["pin"]', "azurerm_federated_identity_credential",
                 {"subject": claim, "issuer": ISSUER, "audience": [AUDIENCE], **values})


class MintBoundaryRuleTests(unittest.TestCase):
    TWIN, UNEXPECTED = "mint must have no tenant twin", "mint boundary: credential at unexpected address "
    DISAGREES, UNRESOLVED = "mint boundary: credential identity disagrees with address at ", "mint boundary: credential identity unresolved at "
    WORKFLOW, PLANE = "mint boundary: workflow/environment not allowed for identity at ", "mint boundary: ops/production plane separation violated at "
    FORBIDDEN = "mint boundary: forbidden subject can exchange "

    def check(self, resource, *findings):
        address = resource.get("address", "")
        with self.subTest(resource=resource):
            self.assertEqual(inspector.mint_boundary_findings({"resource_changes": [resource]}),
                             [finding + address if finding.endswith(" ") else finding for finding in findings])

    def test_workflows_and_environments_of_each_identity(self):
        for identity, file, environment, findings in (
                ("plan", "ph-plan.yml", "plan", []), ("plan", "ph-plan.yml", "ops", [self.WORKFLOW]), ("plan", "ph-power.yml", "plan", [self.WORKFLOW]),
                ("ops", "ph-ops.yml", "ops", []), ("ops", "ph-ops.yml", "production", [self.WORKFLOW, self.PLANE]),
                ("ops", "ph-deploy.yml", "ops", [self.WORKFLOW, self.PLANE]), ("ops", "ph-plan.yml", "ops", [self.WORKFLOW]),
                *((identity, "ph-move.yml", "restore" if identity == "restore" else "production", []) for identity in ("mint", "deploy", "restore")),
                *((identity, "ph-move.yml", "ops", [self.WORKFLOW, self.PLANE]) for identity in ("mint", "deploy", "restore")),
                *((identity, "ph-power.yml", "production", [self.WORKFLOW, self.PLANE]) for identity in ("mint", "deploy", "restore"))):
            self.check(credential(identity, subject(file, environment)), *findings)
        for claim in (None, "", "environment:ops", subject("ph-ops.yml", "ops", sha="b" * 39), subject("ph-ops.yml", "ops") + "0"):
            self.check(credential("ops", claim), self.WORKFLOW)

    def test_the_identity_comes_from_the_parent_or_the_address(self):
        good, parent = subject("ph-ops.yml", "ops"), "/mock/userAssignedIdentities/id-sf-"
        self.check(credential("ops", good, "target_identities"))
        self.check(credential("mint", subject("ph-deploy.yml", "production"), "target_identities"), self.TWIN, self.UNEXPECTED)
        self.check({"address": 'module.trust.module.target_identities["mint"].x', "type": "terraform_data"}, self.TWIN)
        self.check(credential("ops", good, parent_id=parent + "ops"))
        self.check(credential("plan", good, parent_id=parent + "ops"), self.DISAGREES)
        for unknown in ("", "/mock/other", parent + "evil", parent + "ops/x"):
            self.check(credential("ops", good, parent_id=unknown), self.UNRESOLVED)
        self.check(credential("evil", good), self.UNEXPECTED, self.UNRESOLVED)
        self.check({"type": "azurerm_federated_identity_credential"}, self.UNEXPECTED, self.UNRESOLVED)
        elsewhere = {**credential("ops", good, parent_id=parent.upper() + "OPS"), "address": "module.other.x"}
        self.check(elsewhere, self.UNEXPECTED)
        edit(elsewhere, parent_id=None)
        self.check(elsewhere, self.UNEXPECTED, self.UNRESOLVED)

    def test_the_forbidden_subjects_of_the_fixture(self):
        case = json.loads((TERRAFORM.parent / "tools/tests/fixtures/mint-boundary.json").read_text())["cases"][0]
        self.assertEqual(case["identities"], ["ops"])
        found = [self.WORKFLOW, self.PLANE]
        self.check(credential("ops", case["subject"]), *found, self.FORBIDDEN)
        self.check(credential("plan", case["subject"]), self.WORKFLOW)
        for change in ({"issuer": "other"}, {"audience": ["other"]}, {"audience": None}):
            self.check(credential("ops", case["subject"], **change), *found)

    def test_a_plan_without_mint_or_credential_has_nothing_to_check(self):
        self.assertEqual(inspector.mint_boundary_findings({}), [])
        self.assertEqual(inspector.mint_boundary_findings({"variables": {}, "resource_changes": [{}]}), [])


class MintGrantTests(unittest.TestCase):
    WRITE, READ, DELEGATION = (role_address("mint", key) for key in ("backup_write", "backup_read", "delegation"))
    PLACE, RIGHTS = "mint grant must use the backups container/account at ", "mint has Microsoft.Compute or non-backup rights at "

    def check(self, address, *findings, plan=None, **values):
        plan = plan or trust_plan()
        edit(find(plan, address), **values)
        with self.subTest(address=address, **values):
            self.assertEqual(inspector.mint_boundary_findings(plan), list(findings))

    def role(self, address, name):
        return f"mint grant {address.split(chr(34))[-2]} must use {name} at {address}"

    def permissions(self, address):
        return f"mint grant {address.split(chr(34))[-2]} has permissions outside its allowed action sets at {address}"

    def test_the_scope_of_each_grant(self):
        for address, scope in ((self.WRITE, BACKUPS), (self.READ, BACKUPS), (self.DELEGATION, ACCOUNTS + "sffixturebackups")):
            self.check(address, scope=scope)
            for other in (STAGING, VAULT, ...):
                self.check(address, self.PLACE + address, scope=other)

    def test_only_the_three_grant_keys(self):
        for address in (role_address("mint", "state_read"), self.READ.replace(".this[", ".other["), self.READ + ".x"):
            plan = trust_plan()
            find(plan, self.READ)["address"] = address
            self.check(address, "mint has forbidden grant key at " + address, plan=plan)
        plan = trust_plan()
        find(plan, self.READ).update(address=role_address("mint", "evil"), change={})
        self.check_added(plan, "mint has forbidden grant key at " + role_address("mint", "evil"), self.RIGHTS + "None")
        # Without a federated credential, one grant of mint is enough to start the check.
        self.check_added({"resource_changes": [entry(role_address("mint", "evil"), "azurerm_role_assignment", {"role_definition_name": "Storage Blob Data Reader"})]},
                         "mint has forbidden grant key at " + role_address("mint", "evil"))

    def check_added(self, plan, *findings):
        self.assertEqual(inspector.mint_boundary_findings(plan), list(findings))

    def test_the_role_of_each_grant(self):
        writer = self.role(self.WRITE, "sffixture SF Backup Writer")
        self.check(self.WRITE, writer, self.permissions(self.WRITE), role_definition_id="/mock/role/SF Delegation Key")
        self.check(self.WRITE, self.RIGHTS + BACKUPS, role_definition_id=..., role_definition_name="sffixture SF Backup Writer")
        self.check(self.DELEGATION, self.role(self.DELEGATION, "sffixture SF Delegation Key"), self.permissions(self.DELEGATION),
                   role_definition_id="/mock/role/SF Backup Writer")
        self.check(self.READ, self.role(self.READ, "Storage Blob Data Reader"), self.RIGHTS + BACKUPS, role_definition_name="Reader")
        plan = trust_plan()
        plan["resource_changes"].append(entry("same ID", "azurerm_role_definition", {"name": "other", "role_definition_resource_id": "/mock/role/SF Backup Writer"}))
        self.check(self.WRITE, writer, plan=plan)

    def test_the_permissions_of_each_role(self):
        reader = {"actions": [STORAGE + "containers/read", STORAGE + "generateUserDelegationKey/action"], "data_actions": [STORAGE + "containers/blobs/read"]}
        for address, role, good in ((self.WRITE, "SF Backup Writer", PERMISSIONS["SF Backup Writer"]), (self.READ, "Storage Blob Data Reader", reader),
                                    (self.DELEGATION, "SF Delegation Key", PERMISSIONS["SF Delegation Key"])):
            outside, scope = self.permissions(address), ACCOUNTS + "sffixturebackups" if address == self.DELEGATION else BACKUPS
            actions, data = good.get("actions", []), good.get("data_actions", [])
            for permissions, findings in (
                    ([good], []), ([{"actions": actions}, {"data_actions": data}], []), ([], [outside]),
                    *(([{**good, field: ["x"]}], [outside]) for field in ("actions", "data_actions", "not_actions", "not_data_actions")),
                    ([{"actions": [*actions, "x"], "data_actions": data}], [outside]), ([{"actions": actions, "data_actions": [*data, "x"]}], [outside]),
                    ([good, {"actions": ["*"]}], [outside, self.RIGHTS + scope]), ([good, {"data_actions": ["MICROSOFT.Compute/x"]}], [outside, self.RIGHTS + scope])):
                plan = trust_plan()
                if address == self.READ:
                    plan["resource_changes"].append(entry("reader", "azurerm_role_definition", {
                        "name": role, "role_definition_resource_id": "/mock/role/" + role}))
                definition = next(r for r in plan["resource_changes"] if r["change"]["after"].get("role_definition_resource_id") == "/mock/role/" + role)
                edit(definition, permissions=permissions)
                self.check(address, *findings, plan=plan, role_definition_id="/mock/role/" + role)

    def test_the_vault_comes_from_its_own_resources_without_variables(self):
        def without_variables(**group):
            plan = trust_plan()
            del plan["variables"]
            plan["resource_changes"].append(entry("module.trust.azurerm_resource_group.vault", "azurerm_resource_group", group))
            return plan
        writer = 'module.trust.azurerm_role_definition.vault["backup_writer"]'
        plan = without_variables(name="rg-sffixture-vault")
        self.check(self.WRITE, plan=plan)
        self.check_added({**plan, "variables": trust_plan()["variables"], "resource_changes": [
            *plan["resource_changes"], entry("module.trust.azurerm_resource_group.vault", "azurerm_resource_group", {"name": "ignored"})]})
        self.check_added(json.loads(json.dumps(plan).replace("sffixture", "sfsecond")))
        for group in ({}, {"name": "rg-other"}):
            self.check(self.WRITE, "mint vault resource group name unresolved", plan=without_variables(**group))
        for scope in (..., "/other"):
            self.check(writer, "mint vault subscription unresolved", *(self.PLACE + address for address in (self.WRITE, self.READ, self.DELEGATION)),
                       plan=without_variables(name="rg-sffixture-vault"), scope=scope)


class InspectPlanTests(unittest.TestCase):
    INTERMEDIARY = "unexpected inbound/network intermediary"

    def check(self, resources, *findings, trust_plan=False):
        with self.subTest(resources=resources):
            self.assertEqual(inspector.inspect_plan({"resource_changes": resources}, trust_plan), list(findings))

    def azapi(self, kind, body=None, **values):
        return entry("r", "azapi_resource", {"type": kind + "@2024-01-01", "body": body or {}, **values})

    def test_trust_rules_apply_to_a_trust_plan(self):
        self.assertEqual(inspector.inspect_plan({}), [])
        for address, trust in (("module.trust.x", True), ("module.workload_rg_subscription_x", True), ("module.host.x", False)):
            finding = [address + ": trust resource outside allowlist (terraform_data, )"]
            self.check([{"type": "x"}, entry(address, "terraform_data")], *[": trust resource outside allowlist (x, )", *finding] * trust, trust_plan=None)
            self.check([entry(address, "terraform_data")], *finding, trust_plan=True)
            self.check([entry(address, "terraform_data")])
        plan = {"resource_changes": [entry("module.trust.azurerm_role_assignment.x", "azurerm_role_assignment"),
                                     entry(RoleDefinitionTests.TARGET, "azurerm_role_definition")]}
        self.assertEqual(inspector.inspect_plan(plan), [
            "module.trust.azurerm_role_assignment.x: trust resource outside allowlist (azurerm_role_assignment, )",
            *("module.trust.azurerm_role_assignment.x: trust grant " + reason for reason in (INPUTS, KEY, PRINCIPAL)),
            RoleDefinitionTests.TARGET + RoleDefinitionTests.TARGET_SCOPES])

    def test_secrets_in_the_plan_and_in_the_prior_state(self):
        self.check([{"type": "random_password"}], SECRET)
        self.check([entry("r", "azurerm_storage_account", mode="data")], SECRET)
        for key in ("private_key_pem", "primary_access_key", "secondary_access_key", "primary_connection_string"):
            self.check([entry("r", "terraform_data", {"x": {key: "x"}})], LONG_LIVED, LONG_LIVED_PLAN)
        for module_ in ({"resources": [{"type": "random_password"}]}, {"child_modules": [{"child_modules": [{"resources": [{"type": "random_password"}]}]}]}):
            self.assertEqual(inspector.inspect_plan({"prior_state": {"values": {"root_module": module_}}}), [SECRET])
        state = {"resources": [{"type": "terraform_data", "values": {"private_key_pem": "x"}}]}
        self.assertEqual(inspector.inspect_plan({"prior_state": {"values": {"root_module": state}}}), [LONG_LIVED])
        for empty in ({}, {"values": {}}):
            self.assertEqual(inspector.inspect_plan({"prior_state": empty}), [])

    def test_network_rules(self):
        for typ in ("azurerm_lb", "azurerm_lb_nat_rule", "azurerm_lb_nat_pool", "azurerm_bastion_host", "azurerm_nat_gateway"):
            self.check([entry("r", typ)], self.INTERMEDIARY)
            self.check([entry("r", typ, mode="data")])
        for kind in ("loadBalancers", "bastionHosts", "loadBalancers/inboundNatRules", "natGateways", "x/inboundNatRules"):
            self.check([self.azapi("Microsoft.Network/" + kind)], self.INTERMEDIARY)
        address = {"publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"}
        self.check([self.azapi("Microsoft.Network/publicIPAddresses", {"properties": address})])
        for change in ({"publicIPAllocationMethod": "Dynamic"}, {"publicIPAddressVersion": "IPv6"}):
            self.check([self.azapi("Microsoft.Network/publicIPAddresses", {"properties": {**address, **change}})], "public IP must be static IPv4")
        self.check([self.azapi("Microsoft.Network/publicIPAddresses", {"properties": address, "zones": ["1"]})],
                   "public IP must name no zones: a region without zones refuses them")
        for direction, access, found in (("Inbound", "Allow", ["inbound allow rule"]), ("Inbound", "Deny", []), ("Outbound", "Allow", [])):
            self.check([self.azapi("Microsoft.Network/networkSecurityGroups/securityRules", {"properties": {"direction": direction, "access": access}})], *found)
        self.check([self.azapi("Microsoft.Network/routeTables", {"properties": {"direction": "Inbound", "access": "Allow", "publicIPAllocationMethod": "Dynamic"}})])

    def test_the_vm_has_no_identity_one_nic_and_one_public_ip(self):
        nic = self.azapi("Microsoft.Network/networkInterfaces")
        address = self.azapi("Microsoft.Network/publicIPAddresses", {"properties": {"publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4"}})
        kind = "Microsoft.Compute/virtualMachines"
        for body, values, found in (
                ({}, {}, []), ({"identity": {"type": "None"}}, {}, []), ({"identity": {"principalId": "x"}}, {}, []), ({}, {"identity": [{"type": "None"}]}, []),
                ({"identity": {"type": "SystemAssigned"}}, {}, ["VM managed identity"]), ({}, {"identity": [{"type": "UserAssigned"}]}, ["VM managed identity"])):
            self.check([self.azapi(kind, body, **values), nic, address], *found)
        for resources in ([nic], [address], [nic, nic, address], [nic, address, address]):
            self.check([self.azapi(kind), *resources], "host must have exactly one NIC and one public IP")
        self.check([nic, nic])

    def test_malformed_azapi_resources(self):
        kind = ": missing/unknown ARM resource type"
        self.check([entry("r", "azapi_resource", {"type": 5})], "r" + kind, "r" + kind)
        self.check([{"type": "azapi_resource", "change": {"after": {"type": 5}}}], kind, "azapi_resource" + kind)
        self.check([entry("r", "azapi_resource")], "r" + kind)
        self.check([self.azapi("Microsoft.Network/x", "text")], "non-object AzAPI body at r")
        self.check([{"type": "azapi_resource", "change": {"after": {"type": "Microsoft.Network/x@1", "body": [1]}}}], "non-object AzAPI body at azapi_resource")
        # The rules for the body belong to azapi_resource, and a later resource is still read.
        self.check([entry("r", "azapi_update_resource", {"type": "Microsoft.Network/loadBalancers@1"}), self.azapi("Microsoft.Network/x", "text"),
                    entry("d", "x", mode="data"),
                    self.azapi("Microsoft.Network/networkSecurityGroups/securityRules@x", {"properties": {"direction": "Inbound", "access": "Allow"}})],
                   "non-object AzAPI body at r", "inbound allow rule")

    def test_federated_credentials(self):
        unbound, unapproved = "federation is not bound to an exact workflow identity", "unapproved release can exchange an ops credential"
        released = subject("ph-ops.yml", "ops", "agenticcodingops/software-factory", "d9a4f2aec32c7045661b05b59660ce99753897a2")
        good = credential("ops", subject("ph-ops.yml", "ops"))
        self.check([good])
        self.check([credential("ops", released)], unapproved)
        for change in ({"issuer": "other"}, {"audience": ["other"]}, {"audience": ...}):
            resource = credential("ops", released)
            edit(resource, **change)
            self.check([resource, good])
        for claim in (None, subject("ph-ops.yml", "ops", sha="main"), subject("ph-ops.yml", "ops") + "0"):
            resource = credential("ops", claim)
            self.check([resource], MintBoundaryRuleTests.WORKFLOW + resource["address"], unbound)
        body = {"properties": {"issuer": ISSUER, "audiences": [AUDIENCE], "subject": released}}
        resource = entry(good["address"], "azapi_resource", {"type": FIC, "body": body})
        self.check([resource], unapproved)

    def test_the_scope_of_role_assignments(self):
        def grant(identity, key, scope, role="x"):
            return [entry(role_address(identity, key), "azurerm_role_assignment", {"scope": scope, "role_definition_name": role})]
        account, delegation = ACCOUNTS + "x", "delegation grant must be at storage-account scope"
        for scope, found in ((account, []), (BACKUPS, [delegation]), (VAULT, [delegation]), (None, [delegation])):
            self.check(grant("ops", "delegation", scope), *found)
        for key in ("backup_write", "backup_read", "staging_write", "state_write", "state_read"):
            self.check(grant("ops", key, BACKUPS))
            self.check(grant("ops", key, account), "data role must be container scoped")
        for identity, role, found in (("ops", "Cost Management Contributor", ["ops received cost writes"]), ("ops", "Cost Management Reader", []),
                                      ("deploy", "Cost Management Contributor", []), ("ops", "Contributor", []), ("ops", None, [])):
            self.check(grant(identity, "x", VAULT, role), *found)
        self.check([{"type": "azurerm_role_assignment"}])
        self.check([entry(role_address("ops", "delegation"), "terraform_data")])

    def test_the_budget_workflow(self):
        good = {"type": "ManagedServiceIdentity", "audience": "https://management.azure.com/"}
        refused = "Logic App HTTP action must authenticate to the ARM audience"

        def workflow(expression="@and(true, x)", inner=good, other=good):
            return self.azapi("Microsoft.Logic/workflows", {"properties": {"definition": {"actions": {"Threshold_and_maintenance": {
                "type": "If", "expression": expression, "actions": {"a": {"type": "Http", "inputs": {"authentication": inner}}},
                "else": {"actions": {"b": {"type": "Scope", "actions": {"c": {"type": "Http", "inputs": {"authentication": other}}}}}}}}}}})
        with patch.object(inspector.budget_alerts, "findings", side_effect=lambda definition, verified: [f"{len(definition['actions'])} {verified}"]):
            self.check([workflow()], "1 True")
            self.check([workflow("@and(false, x)")], "1 False")
            for bad in (None, {**good, "audience": "other"}):
                self.check([workflow(inner=bad)], "1 True", refused)
                self.check([workflow(other=bad)], "1 True", refused)

    def test_the_lifecycle_rules_of_the_storage_accounts(self):
        def rule(name, days, prefix, base=None, version=None, **change):
            return {"name": name, "enabled": True, "definition": {"filters": {"prefixMatch": [prefix]}, "actions": {
                "baseBlob": {"delete": {"daysAfterModificationGreaterThan": base or days}},
                "version": {"delete": {"daysAfterCreationGreaterThan": version or days}}}}, **change}

        def check(parent, rules, *names):
            self.check([self.azapi("Microsoft.Storage/storageAccounts/managementPolicies", {"properties": {"policy": {"rules": rules}}}, parent_id=parent)],
                       *(f"missing {name} base/version delete and prefix" for name in names))
        backups, staging = ("expire-backups", 45, "backups/backups/"), ("expire-staging", 1, "restore-staging/")
        check("/x/sfstaging", [rule(*staging)])
        check("/x/sfbackups", [rule(*backups), rule(*staging)])
        check("/x/sfbackups", [], "expire-backups", "expire-staging")
        for name, days, prefix in (backups, staging):
            other = rule(*(staging if name == "expire-backups" else backups))
            definition = rule(name, days, prefix)["definition"]
            base = {"baseBlob": definition["actions"]["baseBlob"]}
            for bad in (rule(name, days, prefix, enabled=False), rule(name, days, "other/"), rule(name, days, prefix, base=99), rule(name, days, prefix, version=99),
                        *({"name": name, "enabled": True, "definition": change} for change in (
                            {}, {"filters": definition["filters"]}, {"actions": definition["actions"]}, {**definition, "actions": {"baseBlob": {}}},
                            {**definition, "actions": base}, {**definition, "actions": {**base, "version": {}}})),
                        {"name": name, "enabled": True}):
                check("/x/sfbackups", [bad, other], name)


class TrustReadTests(unittest.TestCase):
    """The plan identity must be able to refresh every resource of the trust stack."""
    GRANTS = [entry(role_address("plan", key), "azurerm_role_assignment", {"scope": scope})
              for key, scope in (("vault_read", "/v/vault"), ("drill_read", "/v/drill"), ("authorization_read", "/v"))]

    def check(self, resource, *findings, grants=None):
        with self.subTest(resource=resource):
            self.assertEqual(inspector.trust_read_findings({"resource_changes": [*(grants or self.GRANTS), resource]}),
                             [resource.get("address", "") + finding for finding in findings])

    def test_every_resource_is_covered(self):
        unresolved, uncovered = ": trust resource scope unresolved for plan-reader audit", ": plan identity has no read grant covering "
        self.assertEqual(inspector.trust_read_findings({}), [])
        for values, found in (({"id": "/V/Vault/x"}, []), ({"id": "/v/vault"}, []), ({"id": "/v/vault2"}, [uncovered + "/v/vault2"]), ({}, [unresolved]),
                              ({"parent_id": "/v/drill/x", "id": "/x"}, []), ({"resource_id": "/v/drill/x", "parent_id": "/x"}, []), ({"scope": "/v/vault"}, [unresolved])):
            for typ in ("azurerm_key_vault", "azapi_resource", "azapi_update_resource"):
                self.check(entry("r", typ, values), *found)
        for typ in ("azurerm_role_assignment", "azurerm_role_definition"):
            for values, found in (({"scope": "/v/other"}, []), ({"scope": "/w"}, [uncovered + "/w"]), ({"id": "/v/vault"}, [unresolved])):
                self.check(entry("r", typ, values), *found)
        for typ in ("azurerm_key_vault", "azurerm_role_assignment"):
            self.check({"type": typ}, unresolved)
        self.check(entry("r", "terraform_data"))
        self.check(entry("r", "azurerm_key_vault", mode="data"))
        self.check({})

    def test_a_resource_group_is_read_at_its_own_id(self):
        def group(name, kind="Microsoft.Resources/resourceGroups@2024"):
            return entry("r", "azapi_resource", {"type": kind, "parent_id": "/v", "name": name})
        for kind in ("Microsoft.Resources/resourceGroups@2024", "Microsoft.Storage/x@1"):
            covered = [": plan identity has no read grant covering /v/resourcegroups/b"] if "Groups@" in kind else [": plan identity has no read grant covering /v"]
            grants = [entry(role_address("plan", "alpha-Reader"), "azurerm_role_assignment", {"scope": "/v/resourceGroups/a"}), self.GRANTS[2]]
            self.check(group("b", kind), *covered, grants=grants)
        self.check(group("a"), grants=grants)

    def test_which_grants_count(self):
        def grant(address, scope="/x"):
            return entry(address, "azurerm_role_assignment", {"scope": scope})
        everywhere = grant(role_address("plan", "authorization_read"))
        for key, reads in (("vault_read", True), ("drill_read", True), ("trust_read", True), ("alpha-Reader", True), ("state_read", False),
                           ("x-SF Authorization Reader", False), ("alpha-Cost Management Reader ", False)):
            self.check(entry("r", "azurerm_key_vault", {"id": "/x"}), *[] if reads else [": plan identity has no read grant covering /x"],
                       grants=[everywhere, grant(role_address("plan", key))])
        for other in (grant(role_address("ops", "vault_read")), {**grant(role_address("plan", "vault_read")), "type": "terraform_data"},
                      {"address": role_address("plan", "vault_read"), "type": "terraform_data"}):
            self.check(entry("r", "azurerm_key_vault", {"id": "/x"}), ": plan identity has no read grant covering /x", grants=[other, everywhere])
        self.check(entry("r", "azurerm_role_definition", {"scope": "/x"}), grants=[grant(role_address("plan", "/x-SF Authorization Reader"))])
        # Resources that need no grant do not end the check, and a grant without a scope covers nothing.
        empty = {"address": role_address("plan", "vault_read"), "type": "azurerm_role_assignment"}
        self.assertEqual(inspector.trust_read_findings({"resource_changes": [
            {"type": "terraform_data"}, everywhere, empty, entry("d", "azurerm_x", mode="data"), entry("r", "azurerm_key_vault", {"id": "/x"})]}), [
            empty["address"] + ": trust resource scope unresolved for plan-reader audit", "r: plan identity has no read grant covering /x"])


class MainTests(unittest.TestCase):
    """main() reads the events of `terraform test -json -verbose` and chooses the checks of each run."""
    DISK = {**entry("d", "azurerm_managed_disk"), "change": {"actions": ["delete"], "before": {}, "after": None}}
    VM = {**DISK, "address": "v", "type": "azurerm_linux_virtual_machine"}

    def run_main(self, *events, text=None):
        """The exit code, the printed lines and what reader_findings got. The readers have their own tests."""
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "log"
            if text != "no file":
                log.write_text(text or "".join(json.dumps(event) + "\n" for event in events))
            with patch.object(sys, "argv", ["check-mock-plans.py", str(log)]), patch.object(inspector, "reader_findings", return_value=[]) as readers, \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                code = inspector.main()
        self.assertEqual(err.getvalue().startswith("mock plan inspection: "), code == 2)
        return code, out.getvalue().splitlines(), readers.call_args

    def event(self, run, *resources, file=None, kind="test_plan", **plan):
        return {"type": kind, "@testrun": run, **({"@testfile": file} if file else {}), kind: {"resource_changes": list(resources), **plan}}

    def lines(self, *events):
        code, lines, _ = self.run_main(*events)
        self.assertEqual(code, int(len(lines) > 1))
        return lines[:-1]

    def test_the_exit_code(self):
        self.assertEqual(self.run_main(self.event("x"))[:2], (0, ["mock plan inspection: 1 plan(s), 0 finding(s)"]))
        self.assertEqual(self.run_main({"type": "log"}, {})[:2], (1, ["no verbose mock plans found", "mock plan inspection: 0 plan(s), 1 finding(s)"]))
        bad = [entry(name, "azurerm_lb_template_deployment") for name in ("b", "a", "a")]
        self.assertEqual(self.run_main(self.event("x", *bad), self.event("y"))[:2], (1, [
            *(name + ": template deployments/stacks are forbidden" for name in "ab"), "mock plan inspection: 2 plan(s), 3 finding(s)"]))
        for text in ("no file", "not JSON", '{"type": "test_plan"}'):
            self.assertEqual(self.run_main(text=text)[:2], (2, []))

    def test_what_the_readers_get(self):
        state = {"root_module": {"resources": [{"address": "s"}], "child_modules": [{"resources": [{"address": "c"}]}]}}
        events = [self.event("first_host_plan", entry("p", "x"), file="tests/a.tftest.hcl", provider_schemas={}, output_changes={"x": 1}),
                  {"type": "test_state", "@testrun": "parked_host", "@testfile": "tests/b.tftest.hcl", "test_state": state},
                  {"type": "test_state", "@testrun": "other", "test_state": {}}]
        self.assertEqual(self.run_main(*events)[2].args, (
            {"p", "s", "c"}, {"first_host_plan": {"resource_changes": [entry("p", "x")], "output_changes": {"x": 1}}, "parked_host": state},
            {"tests/a.tftest.hcl", "tests/b.tftest.hcl", ""}))
        with patch.object(inspector, "tool_sources", return_value=[]):
            self.assertEqual(inspector.reader_findings(set(), {}, {""}), [])

    def test_the_file_name_selects_the_trust_rules(self):
        for file, found in (("tests/trust.tftest.hcl", True), ("tests/host.tftest.hcl", False), (None, False)):
            self.assertEqual(self.lines(self.event("x", entry("r", "x"), file=file)), ["r: trust resource outside allowlist (x, )"] * found)

    def test_checks_of_named_runs(self):
        vault = entry("r", "azurerm_key_vault")
        for run in ("trust_storage_and_authorization", "target_tenant_twins", "other"):
            self.assertEqual(self.lines(self.event(run, vault)), ["r: trust resource scope unresolved for plan-reader audit"] * (run != "other"))
        lost = self.lines(self.event("existing_credential_addresses_and_names"))
        self.assertEqual(len(lost), 18)
        self.assertTrue(all(line.startswith("existing credential address/name changed: ") for line in lost))

    def test_the_plan_guard_runs_on_the_lifecycle_plans(self):
        park, always_on, webhook = "park_guard_accepts_vm_and_state_only_patch_delete", inspector.ALWAYS_ON_RUN, inspector.WEBHOOK_OFF_RUN
        disk, vm = "d: protected resource delete/replace", "v: protected resource delete/replace"
        for run, found in ((park, [disk]), (always_on, [disk]), ("adding_lexically_first_target_preserves_trust_home", [disk]), (webhook, [disk, vm]), ("other", [])):
            with self.subTest(run):
                self.assertEqual([line for line in self.lines(self.event(run, self.DISK, self.VM)) if "protected" in line], found)
        patched = {**entry("x.this_os_disk_network_access", "azapi_update_resource"),
                   "change": {"actions": ["delete"], "before": {"type": "Microsoft.Compute/disks@1"}, "after": None}}
        missing = "park regression did not exercise AVM OS disk patch deletion"
        self.assertEqual(self.lines(self.event(park, {**entry("n", "x"), "change": {"actions": ["no-op"]}}, patched)), [])
        self.assertEqual(self.lines(self.event("adding_lexically_first_target_preserves_trust_home")), [])
        for change in ({"type": "x"}, {"address": "other"}, {"change": {"actions": ["no-op"]}}):
            self.assertIn(missing, self.lines(self.event(park, {**patched, **change})))

    def test_the_host_and_webhook_runs(self):
        changed = {**entry("r", "x"), "change": {"actions": ["update"], "before": {}, "after": {"a": 1}}}
        for run in ("unchanged_host_plans_no_change", "tool_tag_writes_change_only_the_vm", inspector.ALWAYS_ON_RUN, inspector.WEBHOOK_OFF_RUN):
            (line,) = self.lines(self.event(run, changed))
            self.assertTrue(line.startswith(run + ": "), line)
        self.assertEqual(self.lines(self.event("other", changed)), [])
        module_ = {"address": "module.guardrails.x", "mode": "managed"}
        for kind, run, found in (("test_state", "initialize_host_for_park", True), ("test_state", "other", False), ("test_plan", "initialize_host_for_park", False)):
            lines = self.lines(self.event("plan"), self.event(run, kind=kind, file="tests/x", root_module={"resources": [module_]}))
            self.assertEqual([line.startswith("tests/x: module.guardrails has ") for line in lines], [True] * found)
        (line,) = self.lines(self.event("plan"), self.event("initialize_host_for_park", kind="test_state", root_module={}))
        self.assertTrue(line.startswith(": module.guardrails has "), line)

    def test_the_tailnet_baseline(self):
        def policy(before="{}", after="{}"):
            return {"address": "a", "type": "tailscale_acl", "change": {"actions": ["no-op"], "before": {"acl": before}, "after": {"acl": after}}}
        settings = {"address": "s", "type": "tailscale_tailnet_settings", "change": {"actions": ["no-op"]}}
        self.assertEqual(self.lines(self.event("baseline_no_diff", settings, policy())), [])
        self.assertEqual(self.lines(self.event("other", settings, policy(after="x"))), [])
        self.assertEqual(self.lines(self.event("baseline_no_diff", settings, policy(after="x"))),
                         ["baseline plan does not preserve live policy", "baseline policy differs from the live policy"])
        self.assertEqual(self.lines(self.event("baseline_no_diff", policy())), ["baseline requires policy and settings in its no-diff plan"])


class ChangeRuleTests(unittest.TestCase):
    """Rules about what an existing host may change."""

    def change(self, address, *actions, before=None, after=None):
        return {"address": address, "change": {"actions": list(actions), "before": before, "after": after}}

    def test_a_second_change_is_seen_in_every_order(self):
        run, vm = "tool_tag_writes_change_only_the_vm", "module.host.module.vm[0].azapi_resource.this_linux_virtual_machine[0]"
        tags = self.change(vm, "update", before={"tags": 1}, after={"tags": 2})
        nic = self.change("nic", "update", before={"a": 1}, after={"a": 2})
        for changes, found in (([tags], []), ([self.change("x", "no-op"), nic, tags], ["nic a", vm + " tags"]), ([tags, nic], [vm + " tags", "nic a"])):
            self.assertEqual(inspector.host_tag_findings(run, {"resource_changes": changes}),
                             [f"{run}: expected changes {[vm + ' tags']}, planned {found}"] if found else [])

    def test_the_webhook_leaves_nothing_else_changed(self):
        run = inspector.WEBHOOK_OFF_RUN
        budgets, webhook = sorted(inspector.BUDGET_ADDRESSES), sorted(inspector.WEBHOOK_ADDRESSES)
        old = {"amount": 5, "notification": 1, "time_period": 1}

        def findings(changes):
            return inspector.webhook_off_findings({"resource_changes": [self.change("a", "read"), self.change("b", "no-op"), *changes.values()]})
        good = {address: self.change(address, "delete") for address in webhook}
        good |= {address: self.change(address, "update", before=old, after={"amount": 5}) for address in budgets}
        self.assertEqual(findings(good), [])
        # The addresses stay the same in both cases, only the action is wrong.
        for address, action in ((webhook[0], "forget"), (budgets[0], "create")):
            self.assertEqual(len(findings({**good, address: self.change(address, action, before=old, after=old)})), 1)
        self.assertEqual(findings({**good, budgets[1]: self.change(budgets[1], "update", before=old, after={})}), [f"{run}: {budgets[1]} changes amount"])

    def test_the_addresses_of_the_webhook(self):
        def findings(*extra, less=()):
            resources = [{"address": "module.guardrails." + address, "mode": "managed"} for address in
                         {*inspector.BUDGET_ADDRESSES, *inspector.WEBHOOK_ADDRESSES, 'module.action_group["email"].azapi_resource.this'} - {*less}]
            return inspector.webhook_address_findings("tests/x", {"root_module": {"resources": [*resources, *extra]}})
        self.assertEqual(findings({"address": "module.guardrails.data.x", "mode": "data"}, {"address": "module.host.x", "mode": "managed"}, {"address": "y"}), [])
        lost = min(inspector.WEBHOOK_ADDRESSES)
        self.assertEqual(findings(less=[lost]), [f"tests/x: module.guardrails has ['{lost}'] too much or too little"])


class ReaderCheckTests(unittest.TestCase):
    """The checks of the tools' readers alone. ToolReaderTests runs them through main()."""
    HOST = ["first plan: creates the VM", "first plan: the name of the new data disk", "first plan: custom_data", "first plan: agent digest",
            "host state: the VM's ID, type and tags", "host state: the VM's size", "host state: the data disk's ID",
            "host state: the VM holds no custom_data",
            "host state: the accepted custom_data", "host state: the VM's fingerprint refuses other custom_data", "park plan: deletes only",
            "park plan: no read waits for the apply", "parked state: only the data disk is left", "parked state: the accepted custom_data", "self-test 7"]
    TAILNET = ["self-tests 4, 5 and 6", "output join_key", "baseline: no diff", "baseline: the live policy, settings and MagicDNS"]

    def setUp(self):
        self.fixture = contract.ToolReaderTests()
        self.fixture.setUp()
        self.runs = self.fixture.runs

    def failed(self, checks, names):
        results = list(checks(self.runs))
        self.assertEqual([name for name, _ in results], names)
        return [name for name, passed in results if not passed]

    def host(self):
        return self.failed(inspector.host_reader_checks, self.HOST)

    def tailnet(self):
        return self.failed(inspector.tailnet_reader_checks, self.TAILNET)

    def test_the_fixture_passes(self):
        self.assertEqual((self.host(), self.tailnet()), ([], []))
        self.runs["park_guard_accepts_vm_and_state_only_patch_delete"]["resource_changes"].append(
            {"address": "data.x", "type": "azapi_resource", "change": {"actions": ["read"]}})
        self.assertEqual(self.host(), ["park plan: no read waits for the apply"])

    def test_the_tools_that_read_a_plan_are_searched(self):
        self.assertLess({"deploy.py", "tailnet.py", "teardown.py", "terraform.py", "plan-guard.py", "bootstrap.py"},
                        {path.name for path in inspector.tool_sources()})

    def test_an_address_is_not_the_start_of_a_longer_name(self):
        for name, found in (("module.host.vX", 1), ("module.host.v", 1), ("module.host.vX1", 0), ("module.host.vX1.a", 0), ("module.host.", 0)):
            with self.subTest(name), patch.object(inspector, "tool_addresses", return_value=[("tool.py", "host", name)]):
                self.assertEqual(len(inspector.address_findings({"module.host.vX1.a"}, {"host"}, [])), found)

    def test_every_stack_without_its_runs_is_named(self):
        self.assertEqual(inspector.reader_findings(set(), {}, {"tests/tailnet.tftest.hcl", "trust.tftest.hcl", "host-x.tftest.hcl"}, sources=[]), [
            f"tool readers of {stack}: no mocked run {', '.join(sorted(inspector.READER_RUNS[stack]))}" for stack in ("host", "tailnet", "trust")])

    def test_an_error_in_a_reader_names_the_line_of_the_check(self):
        del self.runs["parked_host"]["outputs"], self.runs["parked_host"]["root_module"]["child_modules"]
        try:
            list(inspector.host_reader_checks(self.runs))
        except contract.terraform.context.WorkflowError as error:
            lines = [frame.lineno for frame in traceback.extract_tb(error.__traceback__) if frame.filename == inspector.__file__]
        self.assertEqual(inspector.reader_findings({"module.host.x"}, self.runs, sources=[])[-1],
                         f"tool readers of host: WorkflowError at line {lines[-1]} of check-mock-plans.py")

    def test_the_fingerprint_check_changes_the_custom_data(self):
        accepted = self.runs["initialize_host_for_park"]["outputs"]["invariants"]["value"]["custom_data"]

        def stored(refusal):
            def read(state, **_):
                (value,) = [r["values"]["input"] for r in contract.terraform.state_resources(state) if r["address"] == host_state.INVARIANTS]
                if value != accepted + "AAAA":
                    return accepted
                if refusal:
                    raise refusal
            return patch.object(contract.terraform, "stored_custom_data", side_effect=read)
        for refusal in (None, contract.terraform.context.WorkflowError("invalid-state", "x")):
            with stored(refusal):
                self.assertEqual(self.host(), [])


if __name__ == "__main__":
    unittest.main()
