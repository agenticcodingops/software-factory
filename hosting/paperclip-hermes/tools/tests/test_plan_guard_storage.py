"""Check that Terraform plans preserve storage protection and retention settings."""

import unittest

from test_terraform_guards import plan


ACCOUNT = "Microsoft.Storage/storageAccounts"
BLOB_SERVICE = f"{ACCOUNT}/blobServices"
CONTAINER = f"{BLOB_SERVICE}/containers"
ADDRESS = "module.backups.storage.fixture"


def arm(kind, properties):
    return {"type": f"{kind}@2025-08-01", "body": {"properties": properties}}


class PlanGuardStorageTests(unittest.TestCase):
    def assert_findings(self, typ, before, after, *findings, actions=("update",), unknown=None):
        resource = {"type": typ, "address": ADDRESS, "change": {
            "before": before, "after": after, "actions": list(actions), "after_unknown": unknown,
        }}
        self.assertEqual(plan.guard({"resource_changes": [resource]}), [f"{ADDRESS}: {text}" for text in findings])

    def test_lifecycle_and_immutability_resources_require_known_unchanged_configuration(self):
        for typ, kind in (
            ("azurerm_storage_management_policy", None),
            ("azurerm_storage_container_immutability_policy", None),
            ("azapi_resource", f"{ACCOUNT}/managementPolicies"),
            ("azapi_resource", f"{CONTAINER}/immutabilityPolicies"),
        ):
            with self.subTest(typ=typ, kind=kind):
                before = arm(kind, {"enabled": True}) if kind else {"enabled": True}
                after = arm(kind, {"enabled": False}) if kind else {"enabled": False}
                self.assert_findings(typ, before, before, actions=("no-op",))
                self.assert_findings(typ, before, after, "immutability/lifecycle changed")
                self.assert_findings(typ, before, before, "immutability/lifecycle changed", unknown={"body": True})
                known = {"body": {"properties": {"policy": {"rules": [{"definition": {"filters": {"blobTypes": [False]}}}]}}}}
                self.assert_findings(typ, before, before, unknown=known)
                self.assert_findings(typ, before, before, "immutability/lifecycle changed", unknown={**known, "output": True})

    def test_azurerm_account_protection_must_stay_known_and_unchanged(self):
        typ = "azurerm_storage_account"
        for key, value in (
            ("immutability_policy", {"state": "Locked"}),
            ("blob_properties", {"versioning_enabled": True}),
            ("shared_access_key_enabled", False),
        ):
            with self.subTest(key=key):
                before = {"name": "fixture", key: value}
                finding = f"storage protection changed: {key}"
                self.assert_findings(typ, before, before)
                self.assert_findings(typ, before, {"name": "fixture"}, finding)
                self.assert_findings(typ, before, before, finding, unknown={key: True})
                self.assert_findings(typ, before, before, unknown={key: [{"container_delete_retention_policy": [{}]}]})
                self.assert_findings(typ, before, before, finding, unknown={key: [{"container_delete_retention_policy": [{"days": True}]}]})

    def test_arm_account_protection_must_stay_known_and_unchanged(self):
        for key, value in (("immutableStorageWithVersioning", {"enabled": True}), ("allowSharedKeyAccess", False)):
            with self.subTest(key=key):
                before = arm(ACCOUNT, {key: value})
                finding = f"storage protection changed: {key}"
                self.assert_findings("azapi_resource", before, before)
                self.assert_findings("azapi_resource", before, arm(ACCOUNT, {}), finding)
                self.assert_findings("azapi_resource", before, before, finding, unknown={"body": {"properties": {key: True}}})

    def test_arm_child_retention_must_stay_known_and_unchanged(self):
        for kind, properties in (
            (BLOB_SERVICE, {
                "isVersioningEnabled": True, "deleteRetentionPolicy": {"enabled": True},
                "containerDeleteRetentionPolicy": {"enabled": True}, "restorePolicy": {"enabled": True},
                "changeFeed": {"enabled": True},
            }),
            (CONTAINER, {"immutableStorageWithVersioning": {"enabled": True}}),
        ):
            for key, value in properties.items():
                with self.subTest(kind=kind, key=key):
                    before = arm(kind, {key: value})
                    finding = f"storage retention changed/unknown: {key}"
                    self.assert_findings("azapi_resource", before, before)
                    self.assert_findings("azapi_resource", before, arm(kind, {}), finding)
                    self.assert_findings("azapi_resource", before, before, finding, unknown={"body": {"properties": {key: True}}})
                    self.assert_findings("azapi_resource", before, before, unknown={"body": {"properties": {key: {"allowed": [False]}}}})
                    self.assert_findings("azapi_resource", before, before, finding, unknown={"body": {"properties": {key: {"days": True}}}})

    def test_unchanged_omitted_arm_storage_settings_are_allowed(self):
        for kind in (ACCOUNT, BLOB_SERVICE, CONTAINER):
            without_body = {"type": f"{kind}@2025-08-01"}
            for configuration in (without_body, {**without_body, "body": {}}, arm(kind, {})):
                with self.subTest(kind=kind, configuration=configuration):
                    self.assert_findings("azapi_resource", configuration, configuration)
                    self.assert_findings("azapi_resource", None, configuration, actions=("create",))

    def test_new_arm_child_needs_known_retention_but_state_only_removal_does_not(self):
        for kind in (BLOB_SERVICE, CONTAINER):
            with self.subTest(kind=kind):
                child = arm(kind, {})
                self.assert_findings("azapi_resource", None, child, actions=("create",), unknown={"id": True})
                self.assert_findings("azapi_resource", None, child, "storage retention is unknown", actions=("create",), unknown={"body": True})
                self.assert_findings("azapi_resource", None, child, actions=("create",), unknown={"body": {"properties": {"deleteRetentionPolicy": {}}}})
                self.assert_findings("azapi_update_resource", child, None, actions=("delete",), unknown={"body": True})

    def test_new_arm_account_cannot_initialize_a_locked_policy(self):
        typ = "azapi_resource"
        finding = "initialize new account policy as Unlocked before transitioning to Locked"
        locked = arm(ACCOUNT, {"immutableStorageWithVersioning": {"immutabilityPolicy": {"state": "Locked"}}})
        unlocked = arm(ACCOUNT, {"immutableStorageWithVersioning": {"immutabilityPolicy": {"state": "Unlocked"}}})
        self.assert_findings(typ, None, locked, finding, actions=("create",))
        self.assert_findings(typ, None, unlocked, actions=("create",))
        self.assert_findings(typ, locked, locked, actions=("no-op",))
        self.assert_findings(typ, None, arm(ACCOUNT, {"immutableStorageWithVersioning": {"enabled": True}}), actions=("create",))

    def test_unrelated_arm_changes_do_not_require_known_storage_settings(self):
        configuration = arm("Microsoft.Network/networkSecurityGroups", {})
        self.assert_findings("azapi_resource", configuration, configuration, unknown={"body": True})
