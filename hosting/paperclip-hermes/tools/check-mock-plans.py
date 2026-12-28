#!/usr/bin/env python3
"""Inspect verbose Terraform test JSON for secret resources and network/storage invariants."""

import argparse
import ast
import importlib.util
import json
import posixpath
import re
from pathlib import Path
import sys
import traceback
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))  # sfwf, for the tools' own readers
spec = importlib.util.spec_from_file_location("budget_alerts", Path(__file__).with_name("check-budget-alerts.py"))
budget_alerts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(budget_alerts)
spec = importlib.util.spec_from_file_location("policy_lint", Path(__file__).with_name("policy-lint.py"))
policy_lint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy_lint)

# ADR 0001's plane boundary is independent of the allowlist Terraform renders.
OPS_WORKFLOW_FILES = {"ph-ops.yml", "ph-power.yml", "ph-cost-guard.yml", "ph-backup-verify.yml"}
PRODUCTION_WORKFLOW_FILES = {
    "ph-deploy.yml", "ph-vault-move.yml", "ph-move.yml", "ph-teardown.yml",
    "ph-rotate-age.yml", "ph-selftest.yml", "ph-restore.yml",
}
IDENTITIES = {"plan", "mint", "deploy", "restore", "ops"}
FIC_KIND = "microsoft.managedidentity/userassignedidentities/federatedidentitycredentials"
FIC_ADDRESS = re.compile(
    r'module\.trust\.module\.(identities|target_identities)\["(plan|mint|deploy|restore|ops)"\]'
    r'\.azurerm_federated_identity_credential\.this\["[^"\]]+"\]')


# Closed inventory of terraform/modules/trust and its pinned AVMs, checked against
# all 30 rendered test_plan events in terraform/tests/trust.tftest.hcl. Each row
# binds Terraform type, ARM kind (case-insensitive, without API version), mode,
# and the complete address. New module resources require an explicit review here.
_IDENTITY_MODULE = (r'module\.trust\.module\.(?:identities\["(?:plan|mint|deploy|restore|ops)"\]'
                    r'|target_identities\["(?:plan|deploy|restore|ops)"\])')
_KEY = r'\["[^"\]]+"\]'
_SUBSCRIPTION_MODULE = r'module\.workload_rg_subscription_[0-9a-f]{8}(?:_[0-9a-f]{4}){3}_[0-9a-f]{12}'
_STORAGE_MODULE = r'module\.trust\.module\.(?:backups|staging|state)'
TRUST_RESOURCES = [
    # modules/trust/main.tf: direct resources (including optional tenant twins).
    ("azurerm_resource_group", "", "managed", r'module\.trust\.azurerm_resource_group\.(?:vault|drill|target_identities\[0\])'),
    ("azurerm_role_definition", "", "managed", r'module\.trust\.azurerm_role_definition\.target\["(?:host_operator|deallocator|authorization_reader|prerequisite_reader)"\]'),
    ("azurerm_role_definition", "", "managed", r'module\.trust\.azurerm_role_definition\.vault\["(?:backup_writer|delegation|vault_authorization_reader|drill_host_operator)"\]'),
    ("azurerm_role_definition", "", "managed", r'module\.trust\.azurerm_role_definition\.migration_writer'),
    ("azurerm_role_assignment", "", "managed", r'module\.trust\.azurerm_role_assignment\.operator\["(?:backups|staging)"\]'),
    ("terraform_data", "", "managed", r'module\.trust\.terraform_data\.(?:workload_rg_ready|trust_home|federation_contract)'),
    # modules/trust/main.tf: managedidentity-userassignedidentity AVM 0.6.0/main.tf.
    ("azurerm_user_assigned_identity", "", "managed", _IDENTITY_MODULE + r'\.azurerm_user_assigned_identity\.this'),
    ("azurerm_federated_identity_credential", "", "managed", _IDENTITY_MODULE + r'\.azurerm_federated_identity_credential\.this' + _KEY),
    ("azurerm_role_assignment", "", "managed", _IDENTITY_MODULE + r'\.azurerm_role_assignment\.this' + _KEY),
    # modules/trust/storage.tf: direct vault and optional container policy/action.
    ("azurerm_key_vault", "", "managed", r'module\.trust\.azurerm_key_vault\.this'),
    ("azapi_resource", "microsoft.storage/storageaccounts/blobservices/containers/immutabilitypolicies", "managed", r'module\.trust\.azapi_resource\.container_retention\[0\]'),
    ("azapi_resource_action", "microsoft.storage/storageaccounts/blobservices/containers/immutabilitypolicies", "managed", r'module\.trust\.azapi_resource_action\.lock_container_retention\[0\]'),
    # modules/trust/storage.tf: storage-storageaccount AVM 0.11.0, main*.tf
    # and modules/{blob_service,container,management_policy}/main.tf.
    ("azapi_resource", "microsoft.storage/storageaccounts", "managed", _STORAGE_MODULE + r'\.azapi_resource\.this'),
    ("azapi_resource", "microsoft.authorization/locks", "managed", _STORAGE_MODULE + r'\.azapi_resource\.lock\[0\]'),
    ("azapi_update_resource", "microsoft.storage/storageaccounts/blobservices", "managed", _STORAGE_MODULE + r'\.module\.blob_service\[0\]\.azapi_update_resource\.this'),
    ("azapi_resource", "microsoft.storage/storageaccounts/blobservices/containers", "managed", r'module\.trust\.module\.(?:backups\.module\.containers\["(?:backups|staging)"\]|staging\.module\.containers\["staging"\]|state\.module\.containers\["tfstate"\])\.azapi_resource\.this'),
    ("azapi_resource", "microsoft.storage/storageaccounts/managementpolicies", "managed", r'module\.trust\.module\.(?:backups|staging)\.module\.management_policy\[0\]\.azapi_resource\.this'),
    # tools/render-trust.py and modules/workload-rg/main.tf: resourcegroup AVM
    # 0.5.0/main.tf plus the host-owned RG read in the composition wrapper.
    ("azapi_resource", "microsoft.resources/resourcegroups", "managed", _SUBSCRIPTION_MODULE + r'\.module\.workload_rg' + _KEY + r'\.azapi_resource\.this\[0\]'),
    ("azapi_resource", "microsoft.resources/resourcegroups", "data", _SUBSCRIPTION_MODULE + r'\.data\.azapi_resource\.host_owned' + _KEY),
]
TRUST_RESOURCES = [(typ, kind, mode, re.compile(address)) for typ, kind, mode, address in TRUST_RESOURCES]


def planned_values(resource):
    change = resource.get("change") or {}
    return (change.get("after") if change.get("after") is not None else change.get("before")) or {}


def indirect_resource_findings(plan):
    """Reject indirect writes and unknown AzAPI kinds in every stack."""
    errors = []
    for resource in plan.get("resource_changes", []):
        typ, address = resource.get("type", ""), resource.get("address", "")
        values = planned_values(resource)
        unknown = resource.get("change", {}).get("after_unknown") or {}
        kind = values.get("type")
        kind = kind.split("@", 1)[0].lower() if isinstance(kind, str) else ""
        if typ.startswith("azapi_") and (not kind or unknown is True or unknown.get("type")):
            errors.append(address + ": missing/unknown ARM resource type")
        if typ.endswith("_template_deployment") or (typ.startswith("azapi_") and kind in {
                "microsoft.resources/deployments", "microsoft.resources/deploymentstacks"}):
            errors.append(address + ": template deployments/stacks are forbidden")
        if typ.endswith("resource_action"):
            action = values.get("action")
            if not isinstance(action, str) or "/" in action or "." in action or unknown is True or unknown.get("action"):
                errors.append(address + ": resource action path is not reviewed")
            # AzAPI joins and cleans resource_id/action. Check all selectors as
            # well, so a later dot segment cannot hide the target API namespace.
            selectors = [kind, str(values.get("resource_id") or ""), str(action or "")]
            joined = posixpath.normpath("/".join(selectors)).lower()
            if any(re.search(r"(?:^|/)microsoft\.managedidentity(?:/|$)", path.lower())
                   for path in [*selectors, joined]):
                errors.append(address + ": resource action targets Microsoft.ManagedIdentity")
    return errors


def trust_resource_findings(plan):
    """Reject every trust resource outside the reviewed module inventory."""
    errors = []
    for resource in plan.get("resource_changes", []):
        typ, address = resource.get("type", ""), resource.get("address", "")
        change = resource.get("change") or {}
        values = planned_values(resource)
        unknown = change.get("after_unknown") or {}
        arm_type = values.get("type")
        kind = arm_type.split("@", 1)[0].lower() if isinstance(arm_type, str) else ""
        if not any(typ == allowed_type and (kind if typ.startswith("azapi_") else "") == allowed_kind and
                   resource.get("mode", "managed") == mode and pattern.fullmatch(address)
                   for allowed_type, allowed_kind, mode, pattern in TRUST_RESOURCES):
            errors.append(f"{address}: trust resource outside allowlist ({typ}, {kind})")
        # Only storage.tf's exact POST lock action may execute in this stack.
        # Paths, dot segments, alternate methods and unknown selectors fail closed.
        if typ == "azapi_resource_action" and (
                address != "module.trust.azapi_resource_action.lock_container_retention[0]" or
                values.get("method") != "POST" or values.get("action") != "lock" or
                values.get("when", "apply") != "apply" or unknown is True or
                any(unknown.get(key) for key in ("method", "action", "when"))):
            errors.append(f"{address}: trust resource outside allowlist ({typ} action/method)")
    return errors


# Reviewed grant policy from modules/trust/main.tf: target_roles, target_grants,
# vault_grants, target_identities.trust_read and operator. Do not read the
# authorization output: it is the Terraform expression this policy checks.
TARGET_ROLES = {
    "plan": ("Reader", "Cost Management Reader", "SF Authorization Reader"),
    "deploy": ("Contributor", "Cost Management Contributor", "Role Based Access Control Administrator", "SF Prerequisite Reader"),
    "ops": ("SF Host Operator", "Cost Management Reader"), "restore": ("SF Host Operator",), "mint": (),
}
CUSTOM_ROLES = {
    "SF Authorization Reader": ('target', 'authorization_reader'),
    "SF Prerequisite Reader": ('target', 'prerequisite_reader'),
    "SF Host Operator": ('target', 'host_operator'),
    "SF Drill Host Operator": ('vault', 'drill_host_operator'),
    "SF Backup Writer": ('vault', 'backup_writer'), "SF Delegation Key": ('vault', 'delegation'),
    "SF Vault Authorization Reader": ('vault', 'vault_authorization_reader'),
}


def trust_inputs(plan):
    # terraform test's verbose JSON omits variables. Partial plans with invalid
    # targets retain a separate vault-only output; target checks still fail
    # closed when the complete targets input is unavailable.
    inputs = {key: entry.get("value") for key, entry in plan.get("variables", {}).items()}
    if not inputs:
        outputs = plan.get("output_changes", {})
        inputs = dict(outputs.get("trust_audit_inputs", {}).get("after") or
                      outputs.get("trust_audit_vault_inputs", {}).get("after") or {})
        if inputs and "role_home_target" not in inputs:
            inputs["role_home_target"] = outputs.get("trust_audit_role_home_target", {}).get("after")
    return inputs


def trust_grant_findings(plan):
    resources = plan.get("resource_changes", [])
    by_address = {r.get("address"): r for r in resources}
    inputs = trust_inputs(plan)
    prefix = inputs.get("prefix")
    subscription = "/subscriptions/" + str(inputs.get("vault_subscription_id"))
    vault = subscription + f"/resourceGroups/rg-{prefix}-vault"
    backups_account = vault + f"/providers/Microsoft.Storage/storageAccounts/{prefix}backups"
    backups = backups_account + "/blobServices/default/containers/backups"
    staging_account = vault + f"/providers/Microsoft.Storage/storageAccounts/{prefix}staging"
    staging = staging_account + "/blobServices/default/containers/restore-staging"
    state = vault + f'/providers/Microsoft.Storage/storageAccounts/{inputs.get("state_account_name")}/blobServices/default/containers/tfstate'
    drill = subscription + f"/resourceGroups/rg-{prefix}-drill"
    vault_grants = {
        "plan": {"authorization_read": ("SF Vault Authorization Reader", subscription), "drill_read": ("Reader", drill),
                 "vault_read": ("Reader", vault), "state_read": ("Storage Blob Data Reader", state)},
        "deploy": {"state_write": ("Storage Blob Data Contributor", state), "drill": ("Contributor", drill)},
        "ops": {"backup_write": ("SF Backup Writer", backups), "backup_read": ("Storage Blob Data Reader", backups),
                "delegation": ("SF Delegation Key", backups_account), "drill_host_operator": ("SF Drill Host Operator", drill)},
        "mint": {"backup_write": ("SF Backup Writer", backups), "backup_read": ("Storage Blob Data Reader", backups),
                 "delegation": ("SF Delegation Key", backups_account)},
        "restore": {"backup_read": ("Storage Blob Data Reader", backups), "staging_write": ("Storage Blob Data Contributor", staging),
                    "delegation": ("SF Delegation Key", staging_account), "drill_host_operator": ("SF Drill Host Operator", drill)},
    }
    if inputs.get("custody") == "vault":
        vault_grants["restore"]["key_read"] = ("Key Vault Secrets User", vault + f"/providers/Microsoft.KeyVault/vaults/kv-{prefix}")
    targets = inputs.get("targets") or {}
    target_grants = {identity: {} for identity in IDENTITIES}
    for identity, roles in TARGET_ROLES.items():
        for target_key, target in targets.items():
            sub = target["subscription_resource_id"]
            for role in roles:
                at_subscription = role.startswith("Cost Management") or role in {"SF Authorization Reader", "SF Prerequisite Reader"}
                key = (sub if at_subscription else target_key) + "-" + role
                scope = sub if at_subscription else sub + "/resourceGroups/" + target["resource_group_name"]
                target_grants[identity][key] = (role, scope)

    def definition(group, key):
        resource = by_address.get(f'module.trust.azurerm_role_definition.{group}["{key}"]', {})
        return planned_values(resource) if resource.get("type") == "azurerm_role_definition" else {}

    deallocator = definition("target", "deallocator").get("role_definition_resource_id")
    guid = deallocator.rsplit("/", 1)[-1] if isinstance(deallocator, str) else ""
    # The hosts' recorded deallocator roles (an earlier trust's role after a vault move) join the trust's own role.
    hosts = inputs.get("host_deallocator_role_ids") or []
    guids = ", ".join(dict.fromkeys([guid] + [str(role).rsplit("/", 1)[-1].lower() for role in hosts]))
    condition = (
        "((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR "
        f"(@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {{{guids}}} AND "
        "@Request[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'})) AND "
        "((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR "
        f"(@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {{{guids}}} AND "
        "@Resource[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {'ServicePrincipal'}))")
    errors = []
    for resource in resources:
        if resource.get("type") != "azurerm_role_assignment":
            continue
        address = resource.get("address", "")
        values = planned_values(resource)
        unknown = resource.get("change", {}).get("after_unknown") or {}
        def unresolved(field):
            return unknown is True or bool(unknown.get(field))
        def finding(reason):
            errors.append(address + ": trust grant " + reason)
        if re.search(r"/providers/microsoft\.managedidentity(?:/|$)", str(values.get("scope", "")).lower()):
            finding("scope under Microsoft.ManagedIdentity")
        match = re.fullmatch(_IDENTITY_MODULE + r'\.azurerm_role_assignment\.this' + _KEY, address)
        operator = re.fullmatch(r'module\.trust\.azurerm_role_assignment\.operator\["(backups|staging)"\]', address)
        expected = None
        principal = None
        if match:
            module_name, identity, key = re.fullmatch(
                r'module\.trust\.module\.(identities|target_identities)\["([^\"]+)"\]\.azurerm_role_assignment\.this\["([^\"]+)"\]', address).groups()
            grants = {}
            same_tenant = inputs.get("vault_tenant_id") == inputs.get("target_tenant_id")
            if module_name == "identities":
                grants.update(vault_grants[identity])
                if same_tenant:
                    grants.update(target_grants[identity])
            elif not same_tenant:
                grants.update(target_grants[identity])
                if identity == "plan":
                    home_sub = targets.get(inputs.get("role_home_target"), {}).get("subscription_resource_id")
                    grants["trust_read"] = ("Reader", f"{home_sub}/resourceGroups/rg-{prefix}-trust")
            expected = grants.get(key)
            # Only the boolean true, the default, keeps the writers. A barrier plan may still delete them.
            if (module_name == "identities" and identity in ("ops", "mint") and key in ("backup_write", "delegation")
                    and inputs.get("backup_writers_enabled", True) is not True and (resource.get("change") or {}).get("actions") != ["delete"]):
                expected = None
            identity_resource = by_address.get(f'module.trust.module.{module_name}["{identity}"].azurerm_user_assigned_identity.this', {})
            if identity_resource.get("type") == "azurerm_user_assigned_identity":
                principal = planned_values(identity_resource).get("principal_id")
        elif operator:
            expected = {"backups": ("Storage Blob Data Reader", backups), "staging": ("Storage Blob Data Contributor", staging)}[operator[1]]
            principal = inputs.get("operator_object_id")
        if not inputs:
            finding("audit inputs unresolved")
        if not expected:
            finding("key outside reviewed grants")
        if not principal or values.get("principal_id") != principal or unresolved("principal_id"):
            finding("principal differs from reviewed input/identity")
        role = values.get("role_definition_name")
        if expected:
            expected_role, expected_scope = expected
            if expected_role in CUSTOM_ROLES:
                group, key = CUSTOM_ROLES[expected_role]
                expected_id = definition(group, key).get("role_definition_resource_id")
                role_ok = (bool(expected_id) and values.get("role_definition_id") == expected_id and not unresolved("role_definition_id") and
                           (not role or role == f"{prefix} {expected_role}"))
            else:
                # AzureRM computes the unused selector. A known alternate ID is
                # rejected; an unknown computed ID with the exact name is normal.
                role_id = values.get("role_definition_id")
                resolved = [planned_values(r).get("name") for r in resources if r.get("type") == "azurerm_role_definition" and
                            planned_values(r).get("role_definition_resource_id") == role_id] if role_id else []
                role_ok = (role == expected_role and not unresolved("role_definition_name") and
                           (not role_id or resolved == [expected_role]))
            if not role_ok:
                finding("role differs from reviewed grant")
            if values.get("scope") != expected_scope or unresolved("scope"):
                finding("scope differs from reviewed grant")
            if expected_role == "Role Based Access Control Administrator":
                if (not guid or "".join(str(values.get("condition") or "").split()) != "".join(condition.split()) or
                        values.get("condition_version") != "2.0" or unresolved("condition") or unresolved("condition_version")):
                    finding("RBAC administrator requires reviewed condition")
            elif values.get("condition") or unresolved("condition") or values.get("condition_version"):
                finding("condition differs from reviewed grant")
        if role == "Role Based Access Control Administrator" and (not expected or expected[0] != role):
            finding("RBAC administrator requires reviewed condition")
        if values.get("delegated_managed_identity_resource_id") or unresolved("delegated_managed_identity_resource_id"):
            finding("delegated identity is not reviewed")
    return errors


HOST_OPERATOR_ACTIONS = {
    "Microsoft.Compute/virtualMachines/read",
    "Microsoft.Compute/virtualMachines/start/action",
    "Microsoft.Compute/virtualMachines/deallocate/action",
    "Microsoft.Compute/virtualMachines/runCommands/*",
}


def role_definition_findings(plan):
    """Pin the drill role's permissions and keep target roles in target subscriptions."""
    inputs = trust_inputs(plan)
    subscription = "/subscriptions/" + str(inputs.get("vault_subscription_id"))
    drill = subscription + f"/resourceGroups/rg-{inputs.get('prefix')}-drill"
    targets = inputs.get("targets") or {}
    target_scopes = {t["subscription_resource_id"] for t in targets.values()}
    resources = plan.get("resource_changes", [])
    drill_ids, errors = set(), []

    def has_unknown(value):
        if isinstance(value, dict):
            return any(has_unknown(v) for v in value.values())
        if isinstance(value, list):
            return any(has_unknown(v) for v in value)
        return bool(value)

    for resource in resources:
        if resource.get("type") != "azurerm_role_definition":
            continue
        address = resource.get("address", "")
        values = planned_values(resource)
        unknown = resource.get("change", {}).get("after_unknown") or {}

        def resolved(field):
            return field in values and values[field] is not None and unknown is not True and not has_unknown(unknown.get(field))

        scopes = values.get("assignable_scopes")
        if re.fullmatch(r'module\.trust\.azurerm_role_definition\.target\["[^"\]]+"\]', address):
            if (not targets or not resolved("assignable_scopes") or not isinstance(scopes, list) or
                    set(scopes) != target_scopes):
                errors.append(address + ": trust role target assignable scopes differ from target subscriptions or are unresolved")
        if address != 'module.trust.azurerm_role_definition.vault["drill_host_operator"]':
            continue
        if values.get("role_definition_resource_id"):
            drill_ids.add(values["role_definition_resource_id"])
        permissions = values.get("permissions")
        valid = (all(resolved(field) for field in ("name", "scope", "assignable_scopes", "permissions")) and
                 values.get("name") == f"{inputs.get('prefix')} SF Drill Host Operator" and
                 values.get("scope") == subscription and scopes == [subscription] and
                 isinstance(permissions, list) and len(permissions) == 1)
        if valid:
            permission = permissions[0]
            valid = (isinstance(permission, dict) and
                     isinstance(permission.get("actions"), list) and
                     all(field in permission and (permission[field] is None or isinstance(permission[field], list))
                         for field in ("data_actions", "not_actions", "not_data_actions")) and
                     set(permission["actions"]) == HOST_OPERATOR_ACTIONS and
                     all(not permission[field] for field in ("data_actions", "not_actions", "not_data_actions")))
        if not valid:
            errors.append(address + ": trust role drill definition differs from reviewed name, scopes or permissions, or is unresolved")
    for resource in resources:
        values = planned_values(resource)
        unknown = resource.get("change", {}).get("after_unknown") or {}
        if (resource.get("type") == "azurerm_role_assignment" and values.get("role_definition_id") in drill_ids and
                (values.get("scope") != drill or unknown is True or has_unknown(unknown.get("scope")))):
            errors.append(resource.get("address", "") + ": trust role drill assignment must use the drill resource group")
    return errors


def is_federated_credential(resource):
    typ = resource.get("type", "")
    after = resource.get("change", {}).get("after") or {}
    # Include resource_action (PUT/PATCH) and any other AzAPI resource that
    # targets the FIC API, rather than trusting a Terraform resource spelling.
    return (typ == "azurerm_federated_identity_credential" or
            (typ.startswith("azapi_") and str(after.get("type", "")).lower().startswith(FIC_KIND)) or
            (typ == "azapi_resource_action" and
             str(after.get("type", "")).split("@", 1)[0].lower() == FIC_KIND.rsplit("/", 1)[0] and
             str(after.get("action", "")).lower().startswith("federatedidentitycredentials/")))


def azapi_body(values):
    body = values.get("body") or {}
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return {}
    return body if isinstance(body, dict) else {}


def federated_credential_values(resource):
    after = resource.get("change", {}).get("after") or {}
    if resource.get("type") == "azurerm_federated_identity_credential":
        parent = after.get("parent_id")
        if parent is None:
            parent = after.get("user_assigned_identity_id")
        return {**after, "parent_id": parent}
    props = azapi_body(after).get("properties") or {}
    if not isinstance(props, dict):
        props = {}
    parent = after.get("parent_id")
    # Updates/actions can name the credential by resource_id instead of parent_id.
    if parent is None and isinstance(after.get("resource_id"), str):
        match = re.fullmatch(r'(.+)/federatedIdentityCredentials/[^/]+', after["resource_id"], re.IGNORECASE)
        parent = match[1] if match else after["resource_id"]
    return {"parent_id": parent, "issuer": props.get("issuer"),
            "subject": props.get("subject") or "", "audience": props.get("audiences") or []}


def state_resources(module):
    yield from module.get("resources", [])
    for child in module.get("child_modules", []):
        yield from state_resources(child)


# What the deployment tools read from a plan or a state must exist there. Their unit tests use fixtures, which can
# repeat a wrong address, so these checks use the mocked output of the pinned modules.
STACK_ADDRESS = re.compile(r"(?:-target=)?(module\.(host|guardrails|tailnet|trust)\.\S*)")
READER_RUNS = {
    "host": {"first_host_plan", "initialize_host_for_park", "park_guard_accepts_vm_and_state_only_patch_delete", "parked_host",
             "billing_month_and_override_budget"},
    "tailnet": {"hardened_tailnet", "baseline_no_diff"},
    "trust": {"trust_storage_and_authorization"},
}


def tool_sources():
    tools = Path(__file__).resolve().parent
    return [*sorted((tools / "sfwf").glob("*.py")), tools / "plan-guard.py", tools.parent / "bootstrap/bootstrap.py"]


def tool_addresses(sources):
    """(file name, stack module, address or prefix) of every Terraform address that is a literal in the tools."""
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            match = STACK_ADDRESS.fullmatch(node.value) if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
            if match:
                yield path.name, match[2], match[1]


def address_findings(addresses, stacks, sources):
    """A tool names an address, or the start of one, that no mocked plan or state of its stack has."""
    def exists(name):
        return any(address == name or address.startswith(name) and (name[-1] in ".[" or address[len(name)] in ".[")
                   for address in addresses)
    return [f"{file} names a Terraform address that the pinned modules do not have: {name}"
            for file, stack, name in tool_addresses(sources) if stack in stacks and not exists(name)]


def host_reader_checks(runs):
    from sfwf import deploy, selftest, teardown, terraform
    first, park = runs["first_host_plan"], runs["park_guard_accepts_vm_and_state_only_patch_delete"]
    host, parked = ({"values": runs[name]} for name in ("initialize_host_for_park", "parked_host"))
    invariants = terraform._invariants(SimpleNamespace(data=first))
    accepted = host["values"]["outputs"]["invariants"]["value"]["custom_data"]
    (vm,) = [r for r in terraform.state_resources(host) if r["address"] == terraform.VM_ADDRESS]
    (disk,) = [r["values"]["id"] for r in terraform.state_resources(host) if r["address"] == deploy.DATA_DISK]
    left = [r["address"] for r in terraform.state_resources(parked)]

    def other_vm(state):
        state = json.loads(json.dumps(state))
        for resource in terraform.state_resources(state):
            if resource["address"] == terraform.INVARIANTS_ADDRESS:
                resource["values"]["input"] += "AAAA"
        try:
            return terraform.stored_custom_data(state) is None
        except terraform.context.WorkflowError:
            return True
    yield "first plan: creates the VM", terraform._creates_vm(first)
    yield "first plan: the name of the new data disk", terraform._created_data_disk(first) == "fixture-data"
    yield "first plan: custom_data", bool(invariants["custom_data"]) and invariants["custom_data"] == terraform._planned_input(first)
    yield "first plan: agent digest", terraform.azure.agent_digest(invariants["custom_data"]) == invariants["agent_sha256"]
    yield "host state: the VM's ID, type and tags", terraform._vm_resource(vm) and vm["values"]["id"].startswith("/subscriptions/") and isinstance(vm["values"]["tags"], dict)
    yield "host state: the VM's size", bool(terraform.azure.live_size(vm["values"]["body"]["properties"]))
    yield "host state: the data disk's ID", disk.startswith("/subscriptions/")
    yield "host state: the VM holds no custom_data", accepted not in json.dumps(vm["values"])
    yield "host state: the accepted custom_data", terraform.stored_custom_data(host) == accepted
    yield "host state: the VM's fingerprint refuses other custom_data", other_vm(host)
    yield "park plan: deletes only", bool(teardown.inspect_park(park))
    # A read that waits for the apply makes its readers' inputs unknown. The real provider then plans an update, for example
    # for a write-only body, that the mocked provider does not show.
    yield "park plan: no read waits for the apply", all(r["change"]["actions"] != ["read"] for r in park["resource_changes"])
    yield "parked state: only the data disk is left", deploy.DATA_DISK in left and not any(a.startswith(teardown.PARK_DELETES) for a in left)
    yield "parked state: the accepted custom_data", terraform.stored_custom_data(parked, vm_required=False) == accepted
    yield "self-test 7", selftest.test7(SimpleNamespace(host_plan=lambda: runs["billing_month_and_override_budget"]))[0] == "pass"


def tailnet_reader_checks(runs):
    from sfwf import deploy, plan, selftest, tailnet
    hardened, baseline = runs["hardened_tailnet"], runs["baseline_no_diff"]
    transport = SimpleNamespace(tailnet_plan=lambda **_: hardened)
    live = {address: tailnet._before(baseline, address) for address in tailnet.IMPORTS}
    acl, settings, dns = live.values()
    yield "self-tests 4, 5 and 6", all(test(transport)[0] == "pass" for test in (selftest.test4, selftest.test5, selftest.test6))
    yield "output join_key", "join_key" in hardened["output_changes"]
    yield "baseline: no diff", plan.no_diff(baseline)
    yield "baseline: the live policy, settings and MagicDNS", (isinstance(acl["acl"], str) and set(tailnet.SETTINGS) <= set(settings)
                                                               and type(dns["magic_dns"]) is bool and deploy.ACL_ADDRESS in live)


def trust_reader_checks(runs):
    plan = runs["trust_storage_and_authorization"]
    bootstrap = next(path for path in tool_sources() if path.name == "bootstrap.py").read_text(encoding="utf-8")
    outputs = set(re.findall(r'self\.tf\("trust", "output", "-json", "(\w+)"', bootstrap))
    roles = [r for r in plan["resource_changes"] if ".azurerm_role_assignment." in r["address"]]
    yield "bootstrap: the outputs", bool(outputs) and outputs <= set(plan["output_changes"])
    yield "bootstrap: the scope of every role assignment", bool(roles) and all(
        r["address"].startswith("module.trust.") and r["type"] == "azurerm_role_assignment" and r["change"]["after"]["scope"] for r in roles)


READER_CHECKS = {"host": host_reader_checks, "tailnet": tailnet_reader_checks, "trust": trust_reader_checks}


def reader_findings(addresses, runs, files=(), sources=None):
    """Run the tools' own readers on the mocked plans and states; a missing run fails too. No value is printed."""
    # The names of the test files count too: a stack whose root module got another name must not skip its checks.
    stacks = ({address.split(".")[1] for address in addresses if address.startswith("module.")}
              | {re.split(r"[.-]", Path(file).name)[0] for file in files}) - {""}
    if not stacks:  # a log without a resource and without a test file has nothing that a tool reads
        return []
    errors = address_findings(addresses, stacks, tool_sources() if sources is None else sources)
    for stack, checks in READER_CHECKS.items():
        if stack not in stacks:
            continue
        missing = READER_RUNS[stack] - set(runs)
        if missing:
            errors.append(f"tool readers of {stack}: no mocked run {', '.join(sorted(missing))}")
            continue
        try:
            errors.extend(f"tool readers of {stack}: {name}: failed" for name, passed in checks(runs) if not passed)
        except Exception as exc:  # any reader error is a finding; its text could hold values
            line = [frame.lineno for frame in traceback.extract_tb(exc.__traceback__) if frame.filename == __file__][-1]
            errors.append(f"tool readers of {stack}: {type(exc).__name__} at line {line} of {Path(__file__).name}")
    return errors


def credential_findings(resource, values):
    errors = []
    typ = resource.get("type")
    if typ in {"tls_private_key", "random_password", "azurerm_storage_account", "azurerm_storage_account_sas", "azurerm_storage_account_blob_container_sas"}:
        errors.append("forbidden secret resource/data source in mocked plan/state")
    if typ in {"azapi_resource_action", "azapi_data_plane_resource"} and str(values.get("action", "")).lower() in {"listkeys", "listaccountsas"}:
        errors.append("storage credential action in mocked plan/state")
    if any(key in json.dumps(values) for key in ("private_key_pem", "primary_access_key", "secondary_access_key", "primary_connection_string", "secondary_connection_string")):
        errors.append("private key or long-lived storage credential in mocked plan/state")
    return errors


def mint_boundary_findings(plan):
    resources = plan.get("resource_changes", [])
    if not any(is_federated_credential(r) or
               '["mint"]' in r.get("address", "") for r in resources):
        return []
    fixture = json.loads((Path(__file__).parent / "tests/fixtures/mint-boundary.json").read_text())
    allow = json.loads((Path(__file__).resolve().parents[1] / "terraform/modules/trust/federation-allowlist.json").read_text())
    errors = []
    definitions = {}
    role_names = {}
    permissions = {}
    variables = plan.get("variables", fixture["plan_variables"])
    prefix = variables["prefix"]["value"]
    vault_subscription = variables["vault_subscription_id"]["value"]
    if "variables" not in plan:
        # Verbose test_plan events omit input variables. Read the independent
        # vault declarations, never a mint assignment's role or scope.
        for resource in resources:
            after = resource.get("change", {}).get("after") or {}
            if resource.get("address") == "module.trust.azurerm_resource_group.vault":
                name = re.fullmatch(r"rg-([a-z0-9]{1,17})-vault", after.get("name", ""))
                if name:
                    prefix = name[1]
                else:
                    errors.append("mint vault resource group name unresolved")
            if resource.get("address") == 'module.trust.azurerm_role_definition.vault["backup_writer"]':
                scope = re.fullmatch(r"/subscriptions/([^/]+)", after.get("scope", ""))
                if scope:
                    vault_subscription = scope[1]
                else:
                    errors.append("mint vault subscription unresolved")
    backup_account = (f"/subscriptions/{vault_subscription}/resourceGroups/rg-{prefix}-vault"
                      f"/providers/Microsoft.Storage/storageAccounts/{prefix}backups")
    expected_roles = {"backup_write": prefix + " SF Backup Writer", "backup_read": "Storage Blob Data Reader",
                      "delegation": prefix + " SF Delegation Key"}
    allowed_permissions = {
        "backup_write": {"actions": set(), "data_actions": {
            "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/add/action",
            "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write"}},
        "backup_read": {"actions": {
            "Microsoft.Storage/storageAccounts/blobServices/containers/read",
            "Microsoft.Storage/storageAccounts/blobServices/generateUserDelegationKey/action"},
            "data_actions": {"Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read"}},
        "delegation": {"actions": {
            "Microsoft.Storage/storageAccounts/blobServices/generateUserDelegationKey/action"}, "data_actions": set()},
    }
    for resource in resources:
        after = resource.get("change", {}).get("after") or {}
        if resource.get("type") == "azurerm_role_definition":
            actions = [a for p in after.get("permissions", []) for field in ("actions", "data_actions") for a in p.get(field, [])]
            role_id = after.get("role_definition_resource_id")
            definitions.setdefault(role_id, []).extend(actions)
            role_names.setdefault(role_id, set()).add(after.get("name"))
            permissions.setdefault(role_id, []).extend(after.get("permissions", []))
    for resource in resources:
        after = resource.get("change", {}).get("after") or {}
        address = resource.get("address", "")
        if address.startswith('module.trust.module.target_identities["mint"].'):
            errors.append("mint must have no tenant twin")
        if is_federated_credential(resource):
            credential = federated_credential_values(resource)
            location = FIC_ADDRESS.fullmatch(address)
            if not location or (location[1] == "target_identities" and location[2] == "mint"):
                errors.append("mint boundary: credential at unexpected address " + address)
            address_identity = re.search(r'\.module\.(?:identities|target_identities)\["([^\"]+)"\]\.', address)
            parent = credential.get("parent_id")
            parent_identity = re.search(r'/userAssignedIdentities/id-sf-([^/]+)$', parent, re.IGNORECASE) if isinstance(parent, str) else None
            identity = parent_identity[1].lower() if parent_identity and parent_identity[1].lower() in IDENTITIES else None
            if identity and address_identity and identity != address_identity[1]:
                errors.append("mint boundary: credential identity disagrees with address at " + address)
            if not identity and not isinstance(parent, str) and address_identity and address_identity[1] in IDENTITIES:
                identity = address_identity[1]
            if not identity:
                errors.append("mint boundary: credential identity unresolved at " + address)
            subject = re.fullmatch(r'.+:environment:([^:]+):job_workflow_ref:[^@]+/([^/@]+)@[0-9a-f]{40}',
                                   credential.get("subject") or "")
            if identity and (not subject or subject[1] not in allow["identities"].get(identity, {}).get(subject[2], [])):
                errors.append("mint boundary: workflow/environment not allowed for identity at " + address)
            if subject:
                environment, file = subject[1], subject[2]
                if ((identity in {"mint", "deploy", "restore"} and
                     (environment == "ops" or file in OPS_WORKFLOW_FILES)) or
                        (identity == "ops" and (environment != "ops" or file in PRODUCTION_WORKFLOW_FILES))):
                    errors.append("mint boundary: ops/production plane separation violated at " + address)
            for case in fixture["cases"]:
                if (identity in case["identities"] and
                        credential.get("issuer") == fixture["issuer"] and fixture["audience"] in (credential.get("audience") or []) and
                        credential.get("subject") == case["subject"]):
                    errors.append("mint boundary: forbidden subject can exchange " + address)
        if (resource.get("type") == "azurerm_role_assignment" and
                address.startswith('module.trust.module.identities["mint"].')):
            key = re.search(r'\.azurerm_role_assignment\.this\["([^\"]+)"\]$', address)
            grant = key[1] if key else None
            if grant not in {"backup_write", "backup_read", "delegation"}:
                errors.append("mint has forbidden grant key at " + address)
            scope = after.get("scope", "")
            expected_scope = backup_account if grant == "delegation" else backup_account + "/blobServices/default/containers/backups"
            if grant in expected_roles:
                if scope != expected_scope:
                    errors.append("mint grant must use the backups container/account at " + address)
                role_id = after.get("role_definition_id")
                # Custom assignments resolve by ID; AzureRM can also compute an arbitrary name.
                # An ambiguous mocked ID cannot prove that a grant has exactly its required role.
                resolved = role_names.get(role_id, {after.get("role_definition_name")})
                if resolved != {expected_roles[grant]}:
                    errors.append(f"mint grant {grant} must use {expected_roles[grant]} at " + address)
                if role_id in permissions:
                    actual_permissions = {field: {action for p in permissions[role_id] for action in p.get(field, [])}
                                          for field in ("actions", "data_actions")}
                    if (actual_permissions != allowed_permissions[grant] or
                            any(p.get("not_actions") or p.get("not_data_actions") for p in permissions[role_id])):
                        errors.append(f"mint grant {grant} has permissions outside its allowed action sets at " + address)
            # Built-in reader/contributor roles have Compute rights even if mocked IDs collide.
            name = after.get("role_definition_name")
            role_id = after.get("role_definition_id")
            if ((role_id not in definitions and name != "Storage Blob Data Reader") or
                    any(a.lower().startswith("microsoft.compute/") or a == "*" for a in definitions.get(role_id, []))):
                errors.append("mint has Microsoft.Compute or non-backup rights at " + str(after.get("scope")))
    return errors


def credential_address_findings(plan):
    fixture = json.loads((Path(__file__).resolve().parents[1] / "terraform/modules/trust/federation-allowlist.json").read_text())
    resources = {r["address"]: r for r in plan["resource_changes"]}
    errors = []
    for identity in ("plan", "deploy", "ops", "restore"):
        for file in fixture["identities"][identity]:
            key = file.removesuffix(".yml").replace("-", "_")
            address = f'module.trust.module.identities["{identity}"].azurerm_federated_identity_credential.this["{key}"]'
            if resources.get(address, {}).get("change", {}).get("after", {}).get("name") != "github-" + key:
                errors.append("existing credential address/name changed: " + address)
    return errors


def inspect_plan(plan, trust_plan=None):
    if trust_plan is None:
        trust_plan = any(r.get("address", "").startswith(("module.trust.", "module.workload_rg_subscription_"))
                         for r in plan.get("resource_changes", []))
    errors = indirect_resource_findings(plan)
    if trust_plan:
        errors.extend(trust_resource_findings(plan))
        errors.extend(trust_grant_findings(plan))
        errors.extend(role_definition_findings(plan))
    errors.extend(mint_boundary_findings(plan))
    ops_credentials = []
    kinds = []
    for resource in state_resources(plan.get("prior_state", {}).get("values", {}).get("root_module", {})):
        errors.extend(credential_findings(resource, resource.get("values") or {}))
    for resource in plan.get("resource_changes", []):
        typ = resource["type"]
        after = resource.get("change", {}).get("after") or {}
        errors.extend(credential_findings(resource, after))
        if resource.get("mode") == "data":
            continue
        if typ in {"azurerm_lb", "azurerm_lb_nat_rule", "azurerm_lb_nat_pool", "azurerm_bastion_host", "azurerm_nat_gateway"}:
            errors.append("unexpected inbound/network intermediary")
        if any(key in json.dumps(after) for key in ("private_key_pem", "primary_access_key", "secondary_access_key", "primary_connection_string")):
            errors.append("private key or long-lived storage credential in mocked plan")
        if is_federated_credential(resource):
            credential = federated_credential_values(resource)
            subject = credential.get("subject") or ""
            if not re.search(r":job_workflow_ref:[^@]+@[0-9a-f]{40}$", subject):
                errors.append("federation is not bound to an exact workflow identity")
            if ':environment:ops' in subject:
                ops_credentials.append(credential)
        if typ == "azurerm_role_assignment":
            address, scope = resource.get("address", ""), after.get("scope") or ""
            if '["delegation"]' in address and ("/blobServices/" in scope or "/providers/Microsoft.Storage/storageAccounts/" not in scope):
                errors.append("delegation grant must be at storage-account scope")
            if any(f'["{name}"]' in address for name in ("backup_write", "backup_read", "staging_write", "state_write", "state_read")) and "/blobServices/default/containers/" not in scope:
                errors.append("data role must be container scoped")
            if '["ops"]' in address and "Cost Management" in str(after.get("role_definition_name")) and after.get("role_definition_name") != "Cost Management Reader":
                errors.append("ops received cost writes")
        if typ != "azapi_resource" or is_federated_credential(resource):
            continue
        kind = str(after.get("type") or "").split("@", 1)[0].lower()
        if "type" in after and not isinstance(after["type"], str):
            errors.append(resource.get("address", typ) + ": missing/unknown ARM resource type")
        kinds.append(kind)
        body = after.get("body") or {}
        if not isinstance(body, dict):
            errors.append("non-object AzAPI body at " + resource.get("address", typ))
            continue
        props = body.get("properties") or {}
        if kind == "microsoft.network/publicipaddresses":
            if props.get("publicIPAllocationMethod") != "Static" or props.get("publicIPAddressVersion") != "IPv4":
                errors.append("public IP must be static IPv4")
            if body.get("zones"):
                errors.append("public IP must name no zones: a region without zones refuses them")
        if any(part in kind for part in ("loadbalancers", "bastionhosts", "inboundnatrules", "natgateways")):
            errors.append("unexpected inbound/network intermediary")
        if kind == "microsoft.network/networksecuritygroups/securityrules":
            if props.get("direction") == "Inbound" and props.get("access") == "Allow":
                errors.append("inbound allow rule")
        if kind == "microsoft.compute/virtualmachines":
            identity = body.get("identity") or (after.get("identity") or [None])[0]
            if identity and identity.get("type") not in (None, "None"):
                errors.append("VM managed identity")
        if kind == "microsoft.logic/workflows":
            definition = props["definition"]
            expression = definition["actions"]["Threshold_and_maintenance"]["expression"]
            # Mock host runs cover both the verified BillingMonth and email-only fallback.
            verified = "and(true," in expression
            errors.extend(budget_alerts.findings(definition, verified))
            def http_actions(actions):
                for action in actions.values():
                    if action.get("type") == "Http":
                        yield action
                    yield from http_actions(action.get("actions", {}))
                    yield from http_actions(action.get("else", {}).get("actions", {}))
            for action in http_actions(definition["actions"]):
                if action["inputs"].get("authentication") != {"type": "ManagedServiceIdentity", "audience": "https://management.azure.com/"}:
                    errors.append("Logic App HTTP action must authenticate to the ARM audience")
        if kind == "microsoft.storage/storageaccounts/managementpolicies":
            rules = {rule["name"]: rule for rule in props["policy"]["rules"]}
            required = (("expire-staging", 1, "restore-staging/"),) if after["parent_id"].endswith("staging") else (("expire-backups", 45, "backups/backups/"), ("expire-staging", 1, "restore-staging/"))
            for name, days, prefix in required:
                rule = rules.get(name, {})
                definition = rule.get("definition", {})
                actions = definition.get("actions", {})
                if not rule.get("enabled") or prefix not in definition.get("filters", {}).get("prefixMatch", []) or actions.get("baseBlob", {}).get("delete", {}).get("daysAfterModificationGreaterThan") != days or actions.get("version", {}).get("delete", {}).get("daysAfterCreationGreaterThan") != days:
                    errors.append(f"missing {name} base/version delete and prefix")
    if "microsoft.compute/virtualmachines" in kinds:
        if kinds.count("microsoft.network/publicipaddresses") != 1 or kinds.count("microsoft.network/networkinterfaces") != 1:
            errors.append("host must have exactly one NIC and one public IP")
    if ops_credentials:
        fixture = json.loads((Path(__file__).parent / "tests/fixtures/ops-unapproved-release.json").read_text())
        for candidate in fixture["subjects"]:
            if any(c.get("issuer") == fixture["issuer"] and fixture["audience"] in c.get("audience", []) and c.get("subject") == candidate for c in ops_credentials):
                errors.append("unapproved release can exchange an ops credential")
    return errors


def trust_read_findings(plan):
    """Check every ARM scope in the resolved trust plan against plan's read grants."""
    resources = plan.get("resource_changes", [])
    readers, authorization = [], []
    for resource in resources:
        address = resource.get("address", "")
        if resource.get("type") != "azurerm_role_assignment" or '["plan"]' not in address:
            continue
        values = resource.get("change", {}).get("after") or {}
        scope = values.get("scope", "").lower()
        if 'authorization_read' in address or 'SF Authorization Reader' in address:
            authorization.append(scope)
        elif any(key in address for key in ('vault_read', 'drill_read', 'trust_read', '-Reader"')):
            readers.append(scope)
    errors = []
    for resource in resources:
        if resource.get("mode") == "data":
            continue
        values = resource.get("change", {}).get("after") or {}
        typ, address = resource.get("type", ""), resource.get("address", "")
        if not typ.startswith(("azurerm_", "azapi_")):
            continue
        # The role API refreshes at scope; other ARM resources refresh at their ID.
        scope = values.get("scope") if typ in {"azurerm_role_assignment", "azurerm_role_definition"} else values.get("resource_id") or values.get("parent_id") or values.get("id")
        if typ == "azapi_resource" and str(values.get("type", "")).lower().startswith("microsoft.resources/resourcegroups@"):
            scope = f"{values['parent_id']}/resourceGroups/{values['name']}"
        if not scope:
            errors.append(f"{address}: trust resource scope unresolved for plan-reader audit")
            continue
        scope = scope.lower()
        grants = authorization if typ in {"azurerm_role_assignment", "azurerm_role_definition"} else readers
        if not any(scope == grant or scope.startswith(grant + "/") for grant in grants if grant):
            errors.append(f"{address}: plan identity has no read grant covering {scope}")
    return errors


ALWAYS_ON_RUN = "always_on_only_disables_the_daily_shutdown"


def host_tag_findings(run, plan):
    """An unchanged host plans no new value, also no new expires date, a tag of the tools reaches only the VM, and
    always_on reaches only Azure's daily shutdown."""
    vm = "module.host.module.vm[0].azapi_resource.this_linux_virtual_machine[0]"
    expected = [] if run == "unchanged_host_plans_no_change" else [vm + " tags"]
    if run == ALWAYS_ON_RUN:
        schedule = 'module.host.module.vm[0].azapi_resource.this_shutdown_schedule["daily"]'
        expected = [schedule + " body"]
        change = next((r["change"] for r in plan["resource_changes"] if r["address"] == schedule), {})
        before, after = (((change.get(side) or {}).get("body") or {}).get("properties") or {} for side in ("before", "after"))
        if change.get("actions") != ["update"] or before.get("status") != "Enabled" or after != before | {"status": "Disabled"}:
            return [f"{run}: the plan must update only the status of the daily shutdown, from Enabled to Disabled"]
    found = []
    for resource in plan["resource_changes"]:
        change = resource["change"]
        if change["actions"] in (["no-op"], ["read"]):
            continue
        # The mock state keeps no sensitivity marks, so Terraform calls the VM an update without any new value.
        before, after, unknown = change.get("before") or {}, change.get("after") or {}, change.get("after_unknown") or {}
        found += [resource["address"] + " " + key for key in sorted({*before, *after, *unknown})
                  if before.get(key) != after.get(key) or unknown.get(key)]
    return [] if found == expected else [f"{run}: expected changes {expected}, planned {found}"]


# What module.guardrails has only with the budget webhook. A host that exists has these addresses in its state, so a
# change here replaces or moves resources of every installation.
WEBHOOK_ADDRESSES = {"azurerm_role_assignment.deallocator", "module.deallocator.azapi_resource.this",
                     'module.action_group["deallocate"].azapi_resource.this'}
BUDGET_ADDRESSES = {"azurerm_consumption_budget_resource_group.pilot", "azurerm_consumption_budget_subscription.credit"}
WEBHOOK_OFF_RUN = "webhook_off_removes_only_the_webhook"


def webhook_off_findings(plan):
    """Without the webhook, an existing host loses exactly its webhook. Its budgets change only the receivers of the alerts."""
    changes = {r["address"]: r["change"] for r in plan["resource_changes"] if r["change"]["actions"] not in (["no-op"], ["read"])}
    if ({address for address, change in changes.items() if change["actions"] == ["delete"]} != WEBHOOK_ADDRESSES
            or {address for address, change in changes.items() if change["actions"] == ["update"]} != BUDGET_ADDRESSES
            or changes.keys() != WEBHOOK_ADDRESSES | BUDGET_ADDRESSES):
        return [f"{WEBHOOK_OFF_RUN}: planned {sorted((address, change['actions']) for address, change in changes.items())}"]
    # The mocked provider makes the computed end date unknown in every update.
    return [f"{WEBHOOK_OFF_RUN}: {address} changes {key}" for address in sorted(BUDGET_ADDRESSES) for before, after in
            [(changes[address]["before"], changes[address]["after"])] for key in before
            if key not in ("notification", "time_period") and before[key] != after.get(key)]


def webhook_address_findings(file, data):
    """The first install of the host with the webhook has its addresses, and the one without it has none of them."""
    prefix = "module.guardrails."
    found = {r["address"].removeprefix(prefix) for r in state_resources(data["root_module"])
             if r.get("mode") == "managed" and r["address"].startswith(prefix)}
    expected = BUDGET_ADDRESSES | {'module.action_group["email"].azapi_resource.this'}
    if "no-webhook" not in Path(file).parent.name:
        expected |= WEBHOOK_ADDRESSES
    return [] if found == expected else [f"{file}: module.guardrails has {sorted(found ^ expected)} too much or too little"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    plans, errors = 0, []
    addresses, runs, files = set(), {}, set()
    try:
        for line in args.log.read_text().splitlines():
            event = json.loads(line)
            if event.get("type") in ("test_plan", "test_state"):
                data = {key: value for key, value in event[event["type"]].items() if key != "provider_schemas"}
                files.add(event.get("@testfile", ""))
                addresses |= {r["address"] for r in [*data.get("resource_changes", []), *state_resources(data.get("root_module", {}))]}
                if any(event.get("@testrun") in names for names in READER_RUNS.values()):
                    runs[event["@testrun"]] = data
                if event.get("@testrun") == "initialize_host_for_park" and event["type"] == "test_state":
                    errors.extend(webhook_address_findings(event.get("@testfile", ""), data))
            if event.get("type") == "test_plan":
                plans += 1
                if event.get("@testrun") == "existing_credential_addresses_and_names":
                    errors.extend(credential_address_findings(event["test_plan"]))
                # Select the stack from test-file metadata even if every resource
                # is renamed or replaced with an unrecognized Terraform type.
                trust_plan = True if Path(event.get("@testfile", "")).name == "trust.tftest.hcl" else None
                errors.extend(inspect_plan(event["test_plan"], trust_plan=trust_plan))
                if event.get("@testrun") in {"trust_storage_and_authorization", "target_tenant_twins"}:
                    errors.extend(trust_read_findings(event["test_plan"]))
                # The general guard refuses initial immutability/lifecycle setup
                # in trust's create plans. Keep it on the existing lifecycle deltas;
                # trust_resource_findings audits every trust test_plan above.
                if event.get("@testrun") in {"park_guard_accepts_vm_and_state_only_patch_delete", "adding_lexically_first_target_preserves_trust_home", ALWAYS_ON_RUN, WEBHOOK_OFF_RUN}:
                    spec = importlib.util.spec_from_file_location("plan_guard", Path(__file__).with_name("plan-guard.py"))
                    plan_guard = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(plan_guard)
                    errors.extend(plan_guard.guard(event["test_plan"], override_replace=event["@testrun"] != WEBHOOK_OFF_RUN))
                    changes = event["test_plan"]["resource_changes"]
                    if event.get("@testrun") == "park_guard_accepts_vm_and_state_only_patch_delete" and not any(r["type"] == "azapi_update_resource" and "this_os_disk_network_access" in r["address"] and r["change"]["actions"] == ["delete"] for r in changes):
                        errors.append("park regression did not exercise AVM OS disk patch deletion")
                if event.get("@testrun") == WEBHOOK_OFF_RUN:
                    errors.extend(webhook_off_findings(event["test_plan"]))
                if event.get("@testrun") in {"unchanged_host_plans_no_change", "tool_tag_writes_change_only_the_vm", ALWAYS_ON_RUN}:
                    errors.extend(host_tag_findings(event["@testrun"], event["test_plan"]))
                if event.get("@testrun") == "baseline_no_diff":
                    # Use the full generated plan, including local Terraform resources.
                    baseline = event["test_plan"]
                    acl = next(r["change"] for r in baseline["resource_changes"] if r["type"] == "tailscale_acl")
                    errors.extend(policy_lint.baseline_findings(baseline, acl["after"]["acl"], acl["before"]["acl"]))
        errors.extend(reader_findings(addresses, runs, files))
        if not plans:
            errors.append("no verbose mock plans found")
        for error in sorted(set(errors)):
            print(error)
        print(f"mock plan inspection: {plans} plan(s), {len(errors)} finding(s)")
        return int(bool(errors))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"mock plan inspection: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
