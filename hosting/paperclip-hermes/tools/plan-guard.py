#!/usr/bin/env python3
"""Reject destructive Terraform plans and immutable host/protocol changes."""

import argparse
import json
from pathlib import Path
import sys

PROTOCOL = ("sf-approved-sha", "sf-recovery-sha", "sf-recovery-until", "sf-delivery-recipient")
LIVE_TAGS = (*PROTOCOL, "sf-maintenance-until", "sf-public-ip")
PROTECTED = {"azurerm_subscription", "azurerm_resource_group", "azurerm_linux_virtual_machine", "azurerm_windows_virtual_machine", "azurerm_virtual_machine", "azurerm_managed_disk", "azurerm_storage_account", "azurerm_storage_container", "azurerm_storage_blob", "azurerm_key_vault", "azurerm_key_vault_secret", "tailscale_acl"}


def has_unknown(value):
    # Terraform reports a known list as [false, false] and a known object as {} or {"a": {}}: look for a true inside.
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return any(has_unknown(item) for item in value)
    return bool(value)


def unknown_at(value, *path):
    for key in path:
        if value is True:
            return True
        if not isinstance(value, dict):
            return False
        value = value.get(key, False)
    return has_unknown(value)


def live_tag(tags, name):
    # Azure tag names are case-insensitive: return every spelling of the name.
    return {key: value for key, value in (tags or {}).items() if key.casefold() == name}


def unknown_tag(unknown, name):
    tags = unknown.get("tags") if isinstance(unknown, dict) else unknown
    return tags is True or any(unknown_at(value) for value in live_tag(tags, name).values())


def azapi_kind(resource, before, after):
    if not resource.get("type", "").startswith("azapi_"):
        return ""
    return str(before.get("type") or after.get("type", "")).split("@", 1)[0].lower()


def retention_settings(kind):
    if kind == "microsoft.storage/storageaccounts/blobservices":
        return ("isVersioningEnabled", "deleteRetentionPolicy", "containerDeleteRetentionPolicy", "restorePolicy", "changeFeed")
    if kind == "microsoft.storage/storageaccounts/blobservices/containers":
        return ("immutableStorageWithVersioning",)
    return ()


def arm_properties(values):
    return (values.get("body") or {}).get("properties") or {}


def turned_off(setting):
    return setting is False or isinstance(setting, dict) and setting.get("enabled") is False


def left_out(resource, properties, setting):
    # azapi_update_resource merges its body into the service: a setting that the body leaves out stays as it is, but a
    # null removes it. azapi_resource sends only its own body.
    return resource["type"] == "azapi_update_resource" and setting not in properties


def other_managers(changes, resource, kind, after):
    """Yield each other resource in the plan that manages the service of `after`, and its present settings."""
    def arm_id(values):
        known = values.get("resource_id") or values.get("id")
        if not known and values.get("parent_id") and values.get("name"):
            # The provider fills in the ID only during the apply when the configuration gives the parent and the name.
            known = "/".join((values["parent_id"], Path(kind).name, values["name"]))
        return (known or "").casefold()
    target = arm_id(after)
    for other in changes:
        before = other["change"].get("before") or {}
        if other is not resource and azapi_kind(other, before, {}) == kind:
            # Without a known ID, the new resource can manage any service that another address gives up in this plan.
            if arm_id(before) == target or not target and "delete" in other["change"]["actions"]:
                yield other, arm_properties(before)


def unknown_disk_deletion(value):
    for key in ("body", "properties", "storageProfile", "dataDisks"):
        if value is True:
            return True
        if not isinstance(value, dict):
            return False
        value = value.get(key, False)
    if value is True:
        return True
    # Disk IDs may legitimately be unknown on first apply; only deletion semantics matter.
    return isinstance(value, list) and any(item is True or isinstance(item, dict) and item.get("deleteOption") is True for item in value)


def guard(plan, override_replace=False):
    if not isinstance(plan, dict):
        raise ValueError("plan must be a JSON object")
    issues = []
    if plan.get("errored") or plan.get("deferred_changes") or plan.get("complete") is False:
        issues.append("plan is incomplete or errored")
    if "resource_changes" not in plan or not isinstance(plan["resource_changes"], list):
        return ["plan has no resource_changes array"]
    for resource in plan["resource_changes"]:
        if not isinstance(resource, dict) or not isinstance(resource.get("change"), dict):
            raise ValueError("malformed resource change")
        change = resource["change"]
        actions = change.get("actions", [])
        before = change.get("before") or {}
        after = change.get("after") or {}
        unknown = change.get("after_unknown") or {}
        kind = azapi_kind(resource, before, after)
        kinds = {kind, azapi_kind(resource, {}, after)}
        typ = resource.get("type", "")
        addr = resource.get("address", typ)
        vm = typ in {"azurerm_linux_virtual_machine", "azurerm_windows_virtual_machine", "azurerm_virtual_machine"} or "microsoft.compute/virtualmachines" in kinds
        protected = typ in PROTECTED or any(k.startswith(("microsoft.compute/disks", "microsoft.storage/storageaccounts", "microsoft.keyvault/vaults")) or k in {"microsoft.resources/resourcegroups", "microsoft.subscription/aliases", "microsoft.resources/subscriptions"} for k in kinds) or vm
        if typ.startswith("azapi_") and (not kind or unknown_at(unknown, "type")):
            issues.append(f"{addr}: missing/unknown ARM resource type")
        # Nested ARM templates can delete children without individual resource changes
        # (Complete mode, or AzureRM deployment teardown). These stacks do not use them.
        deployment = typ in {"azurerm_template_deployment", "azurerm_resource_group_template_deployment", "azurerm_subscription_template_deployment", "azurerm_management_group_template_deployment", "azurerm_tenant_template_deployment"} or "microsoft.resources/deployments" in kinds
        if deployment and actions != ["no-op"]:
            issues.append(f"{addr}: nested deployment may change protected resources indirectly")
        if "forget" in actions and protected:
            issues.append(f"{addr}: protected resource removed from Terraform ownership")
        # Preservation applies to VMs left behind. An approved delete-only plan has no successor.
        authorized_delete = override_replace and vm and actions == ["delete"] and change.get("after") is None
        state_only_delete = typ == "azapi_update_resource" or typ == "azapi_resource_action" and before.get("when", "apply") != "destroy"
        changing = actions != ["no-op"]
        trust_anchor = addr.startswith(('module.trust.azurerm_role_definition.target[', 'module.trust.azurerm_resource_group.target_identities[')) or (addr.startswith('module.trust.module.target_identities[') and typ == 'azurerm_user_assigned_identity')
        if trust_anchor and any(action in actions for action in ("delete", "forget")):
            issues.append(f"{addr}: trust home roles/identities must not be replaced or removed")
        if changing and typ == "azapi_resource_action" and (actions != ["delete"] or before.get("when", "apply") == "destroy"):
            action_values = after or before
            method = str(action_values.get("method", "POST")).upper()
            retention_lock = (addr == "module.trust.azapi_resource_action.lock_container_retention[0]"
                              and action_values.get("action") == "lock" and method == "POST"
                              and action_values.get("when", "apply") == "apply"
                              and kind.endswith("/immutabilitypolicies"))
            if method == "DELETE" or unknown_at(unknown, "method") or ((protected or vm) and not retention_lock):
                issues.append(f"{addr}: unapproved mutating ARM action")
        # Tag-extension PUTs and VM patches bypass top-level VM tag comparisons.
        vm_reference = any("/providers/microsoft.compute/virtualmachines/" in str(value.get(key, "")).lower()
                           for value in (before, after) for key in ("parent_id", "resource_id"))
        if changing and ("microsoft.resources/tags" in kinds or
                         typ in {"azapi_update_resource", "azapi_resource_action"} and (vm or vm_reference)):
            # Delete-only state removal of a patch/action does not execute an ARM write.
            if actions != ["delete"] or not state_only_delete:
                issues.append(f"{addr}: indirect VM/tag mutation is forbidden")
        if "delete" in actions and protected and not authorized_delete and not state_only_delete:
            issues.append(f"{addr}: protected resource delete/replace")
        if vm and (after or authorized_delete):
            # A later VM-only delete must never cascade to the separately protected data disk.
            configuration = before if authorized_delete else after
            disks = configuration.get("body", {}).get("properties", {}).get("storageProfile", {}).get("dataDisks", [])
            if any(disk.get("deleteOption", "Detach") != "Detach" for disk in disks) or configuration.get("delete_data_disks_on_termination") is True or unknown_at(unknown, "delete_data_disks_on_termination") or unknown_disk_deletion(unknown):
                issues.append(f"{addr}: VM may delete protected data disks indirectly")
        if vm and not before:
            if any(live_tag(after.get("tags"), tag) or unknown_tag(unknown, tag) for tag in LIVE_TAGS):
                issues.append(f"{addr}: new VM must not receive protocol tags before health approval")
        if vm and before and not authorized_delete:
            for tag in LIVE_TAGS:
                old, new = live_tag(before.get("tags"), tag), live_tag(after.get("tags"), tag)
                if old != new or len(new) > 1 or unknown_tag(unknown, tag):
                    issues.append(f"{addr}: protocol tag changed/unknown: {tag}")
            # The tools renew this date. A plan may only give a first one to a VM that has none.
            old, new = live_tag(before.get("tags"), "expires"), live_tag(after.get("tags"), "expires")
            if old and old != new or len(new) > 1 or unknown_tag(unknown, "expires"):
                issues.append(f"{addr}: protocol tag changed/unknown: expires")
            for path in (("custom_data",), ("body", "properties", "osProfile", "customData")):
                old, new = before, after
                for key in path:
                    old = old.get(key) if isinstance(old, dict) else None
                    new = new.get(key) if isinstance(new, dict) else None
                if old != new or unknown_at(unknown, *path):
                    issues.append(f"{addr}: custom_data changed/unknown")
            # AVM 0.22.1 puts customData in a write-only sensitive_body. Its first replacement
            # trigger is the password/customData fingerprint; passwords are forbidden by the module.
            if kind == "microsoft.compute/virtualmachines":
                old = before.get("replace_triggers_external_values")
                new = after.get("replace_triggers_external_values")
                def fingerprint(value):
                    if isinstance(value, str):
                        value = json.loads(value)
                    return value[0] if isinstance(value, list) and value else None
                if fingerprint(old) != fingerprint(new) or unknown_at(unknown, "replace_triggers_external_values") or unknown_at(unknown, "sensitive_body"):
                    issues.append(f"{addr}: AVM custom_data fingerprint changed/unknown")
        retention = typ in {"azurerm_storage_management_policy", "azurerm_storage_container_immutability_policy"} or "immutabilitypolicies" in kind or "managementpolicies" in kind
        if retention and (before != after or has_unknown(unknown)):
            issues.append(f"{addr}: immutability/lifecycle changed")
        if before and (typ == "azurerm_storage_account" or kind == "microsoft.storage/storageaccounts"):
            for key in ("immutability_policy", "blob_properties", "shared_access_key_enabled"):
                if before.get(key) != after.get(key) or unknown_at(unknown, key):
                    issues.append(f"{addr}: storage protection changed: {key}")
            old_props = before.get("body", {}).get("properties", {})
            new_props = after.get("body", {}).get("properties", {})
            for key in ("immutableStorageWithVersioning", "allowSharedKeyAccess"):
                if old_props.get(key) != new_props.get(key) or unknown_at(unknown, "body", "properties", key):
                    issues.append(f"{addr}: storage protection changed: {key}")
        if before and after:
            for key in retention_settings(kind):
                old = before.get("body", {}).get("properties", {}).get(key)
                new = after.get("body", {}).get("properties", {}).get(key)
                if old != new or unknown_at(unknown, "body", "properties", key):
                    issues.append(f"{addr}: storage retention changed/unknown: {key}")
        # A replacement can point an address at another service, and can also change the type. Then `before` does not
        # show the settings of the service that the new resource writes to, so check a replacement like a new resource.
        new_kind = azapi_kind(resource, {}, after)
        new_keys = retention_settings(new_kind) if "create" in actions else ()
        if new_keys:
            new = arm_properties(after)
            if unknown_at(unknown, "body"):
                issues.append(f"{addr}: storage retention is unknown")
            for key in new_keys:
                if turned_off(new.get(key)):
                    issues.append(f"{addr}: storage retention turned off: {key}")
            # The blob service exists with its account. A "create" of azapi_update_resource writes to it, so the old
            # settings are not in this change, but in the change of the address that managed the service until now.
            for other, old in other_managers(plan["resource_changes"], resource, new_kind, after):
                for key in new_keys:
                    if not left_out(resource, new, key) and not left_out(other, old, key) and old.get(key) != new.get(key):
                        issues.append(f"{addr}: storage retention differs from {other['address']}: {key}")
        if not before and kind == "microsoft.storage/storageaccounts":
            policy = after.get("body", {}).get("properties", {}).get("immutableStorageWithVersioning") or {}
            if policy.get("immutabilityPolicy", {}).get("state") == "Locked":
                issues.append(f"{addr}: initialize new account policy as Unlocked before transitioning to Locked")
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--override-replace", action="store_true")
    args = parser.parse_args()
    try:
        issues = guard(json.loads(args.plan.read_text()), args.override_replace)
        for issue in issues:
            print(issue)
        print(f"plan-guard: {len(issues)} finding(s)")
        return int(bool(issues))
    except (AttributeError, KeyError, OSError, ValueError, TypeError) as exc:
        print(f"plan-guard: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
