"""Check that Terraform plans preserve storage protection and retention settings."""

import unittest

from test_terraform_guards import plan


ACCOUNT = "Microsoft.Storage/storageAccounts"
BLOB_SERVICE = f"{ACCOUNT}/blobServices"
CONTAINER = f"{BLOB_SERVICE}/containers"
ADDRESS = "module.backups.storage.fixture"


def arm(kind, properties):
    return {"type": f"{kind}@2025-08-01", "body": {"properties": properties}}


SERVICE_ID = "/subscriptions/fixture/resourceGroups/fixture/providers/Microsoft.Storage/storageAccounts/backups/blobServices/default"
OTHER_SERVICE_ID = SERVICE_ID.replace("backups", "staging")
WEEK, DAY = ({"deleteRetentionPolicy": {"enabled": True, "days": days}} for days in (7, 1))


def change(address, before, after, *actions, unknown=None, typ="azapi_update_resource"):
    return {"type": typ, "address": address, "change": {
        "before": before, "after": after, "actions": list(actions), "after_unknown": unknown or {},
    }}


def moved(old, new, old_id={"resource_id": SERVICE_ID}, new_id={"resource_id": SERVICE_ID}, typ="azapi_update_resource"):
    """Return the findings for a blob service that gets a new address without a `moved` block."""
    return plan.guard({"resource_changes": [
        change("new", None, {**arm(BLOB_SERVICE, new), **new_id}, "create", typ=typ),
        change("old", {**arm(BLOB_SERVICE, old), **old_id}, None, "delete"),
    ]})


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

    def test_new_arm_child_cannot_turn_retention_off(self):
        for kind, keys in (
            (BLOB_SERVICE, ("isVersioningEnabled", "deleteRetentionPolicy", "containerDeleteRetentionPolicy", "restorePolicy", "changeFeed")),
            (CONTAINER, ("immutableStorageWithVersioning",)),
        ):
            for key in keys:
                for value, accepted in ((True, True), (None, True), ({}, True), ({"days": 7}, True), ({"enabled": True, "days": 7}, True),
                                        (False, False), ({"enabled": False}, False), ({"enabled": False, "days": 7}, False)):
                    with self.subTest(kind=kind, key=key, value=value):
                        findings = () if accepted else (f"storage retention turned off: {key}",)
                        self.assert_findings("azapi_update_resource", None, arm(kind, {key: value}), *findings, actions=("create",))
        # A setting that does not protect data, and a resource without any setting, are not findings.
        self.assert_findings("azapi_update_resource", None, arm(BLOB_SERVICE, {"automaticSnapshotPolicyEnabled": False}), actions=("create",))
        for body in (None, {"properties": None}):
            with self.subTest(body=body):
                self.assert_findings("azapi_update_resource", None, {"type": f"{BLOB_SERVICE}@2025-06-01", "body": body}, actions=("create",))

    def test_first_create_of_the_storage_accounts_is_accepted(self):
        # The settings that the trust module sets today. The blob service of the staging account has versioning only.
        soft_delete = {"days": 7, "enabled": True}
        full = {"isVersioningEnabled": True, "deleteRetentionPolicy": soft_delete, "containerDeleteRetentionPolicy": soft_delete}
        container = {"metadata": {}, "publicAccess": "None", "denyEncryptionScopeOverride": False}
        resources = [change(f"{account}.blob_service", None, arm(BLOB_SERVICE, properties), "create", unknown={"id": True, "resource_id": True})
                     for account, properties in (("backups", full), ("staging", {"isVersioningEnabled": True}), ("state", full))]
        resources += [change(f"{name}.container", None, arm(CONTAINER, {**container, "immutableStorageWithVersioning": value}), "create")
                      for name, value in (("backups", {"enabled": True}), ("restore-staging", None), ("tfstate", None))]
        self.assertEqual(plan.guard({"resource_changes": resources}), [])

    def test_blob_service_at_a_new_address_keeps_its_retention(self):
        old = {"isVersioningEnabled": True, "deleteRetentionPolicy": {"enabled": True, "days": 7}, "containerDeleteRetentionPolicy": {"enabled": True, "days": 7},
               "restorePolicy": {"enabled": True, "days": 6}, "changeFeed": {"enabled": True}}
        self.assertEqual(moved(old, old), [])
        differs = [f"new: storage retention differs from old: {key}" for key in old]
        self.assertEqual(moved(old, dict.fromkeys(old)), differs)
        # azapi_update_resource keeps a setting that its body leaves out. azapi_resource sends only its own body.
        self.assertEqual(moved(old, {}), [])
        self.assertEqual(moved(old, {}, typ="azapi_resource"), differs)
        self.assertEqual(moved(old, old, typ="azapi_resource"), [])
        self.assertEqual(moved(old, {**old, "isVersioningEnabled": False}),
                         ["new: storage retention turned off: isVersioningEnabled", "new: storage retention differs from old: isVersioningEnabled"])
        for key in ("deleteRetentionPolicy", "containerDeleteRetentionPolicy"):
            with self.subTest(key=key):
                self.assertEqual(moved(old, {**old, key: {"enabled": True, "days": 1}}), [f"new: storage retention differs from old: {key}"])
        self.assertEqual(moved(old, {**old, "defaultServiceVersion": "2020-06-12"}), [])

    def test_blob_service_is_recognized_by_its_resource_id(self):
        old, new = WEEK, DAY
        finding = ["new: storage retention differs from old: deleteRetentionPolicy"]
        account, name = SERVICE_ID.removesuffix("/blobServices/default"), {"name": "default"}
        for old_id, new_id, findings in (
            ({"resource_id": SERVICE_ID}, {"resource_id": SERVICE_ID.upper()}, finding),
            ({"id": SERVICE_ID}, {"resource_id": SERVICE_ID}, finding),
            ({"resource_id": SERVICE_ID, "id": "other"}, {"resource_id": SERVICE_ID}, finding),
            ({"resource_id": SERVICE_ID}, {"resource_id": OTHER_SERVICE_ID}, []),
            ({"resource_id": SERVICE_ID}, {"parent_id": account.upper(), **name}, finding),
            ({"resource_id": SERVICE_ID}, {"parent_id": account.replace("backups", "staging"), **name}, []),
            # The ID wins, and a parent or a name alone does not make an ID.
            ({"resource_id": SERVICE_ID}, {"id": SERVICE_ID, "parent_id": "other", **name}, finding),
            ({"resource_id": SERVICE_ID}, {"parent_id": "other"}, finding),
            ({"resource_id": SERVICE_ID}, name, finding),
            # Nothing shows that the new resource manages a different service.
            ({"resource_id": SERVICE_ID}, {}, finding),
            ({}, {}, finding),
        ):
            with self.subTest(old_id=old_id, new_id=new_id):
                self.assertEqual(moved(old, new, old_id=old_id, new_id=new_id), findings)
        # Another kind of resource with the same ID does not manage the blob service.
        self.assertEqual(plan.guard({"resource_changes": [
            change("old", {**arm("Microsoft.Network/networkSecurityGroups", old), "resource_id": SERVICE_ID}, None, "delete"),
            change("new", None, {**arm(BLOB_SERVICE, new), "resource_id": SERVICE_ID}, "create"),
        ]}), [])

    def test_second_address_for_a_blob_service_keeps_its_retention(self):
        old = {**arm(BLOB_SERVICE, WEEK), "resource_id": SERVICE_ID}
        new = arm(BLOB_SERVICE, DAY)
        unchanged = change("old", old, old, "no-op")
        finding = ["new: storage retention differs from old: deleteRetentionPolicy"]
        self.assertEqual(plan.guard({"resource_changes": [change("new", None, {**new, "resource_id": SERVICE_ID}, "create"), unchanged]}), finding)
        # With a parent and a name in the configuration, the provider plans an unknown ID.
        by_name = {**new, "parent_id": SERVICE_ID.removesuffix("/blobServices/default"), "name": "default"}
        self.assertEqual(plan.guard({"resource_changes": [change("new", None, by_name, "create", unknown={"id": True, "resource_id": True}), unchanged]}), finding)
        container = {**arm(CONTAINER, {"immutableStorageWithVersioning": {"enabled": True}}), "resource_id": f"{SERVICE_ID}/containers/backups"}
        by_name = {**arm(CONTAINER, {"immutableStorageWithVersioning": None}), "parent_id": SERVICE_ID, "name": "backups"}
        self.assertEqual(plan.guard({"resource_changes": [change("new", None, by_name, "create"), change("old", container, container, "no-op")]}),
                         ["new: storage retention differs from old: immutableStorageWithVersioning"])
        # The static website submodule of AVM patches the same blob service, and its body has no retention setting.
        website = {**arm(BLOB_SERVICE, {"staticWebsite": {"enabled": True}}), "resource_id": SERVICE_ID}
        self.assertEqual(plan.guard({"resource_changes": [change("website", None, website, "create"), unchanged]}), [])
        # That patch does not know the retention either, so it is no reason to refuse a move of the settings.
        beside = change("website", website, website, "no-op")
        moving = [change("old", old, None, "delete"), change("new", None, old, "create"), beside]
        self.assertEqual(plan.guard({"resource_changes": moving}), [])
        # But azapi_resource sends its whole body, so what it leaves out is not set.
        beside["type"] = "azapi_resource"
        self.assertIn("new: storage retention differs from website: deleteRetentionPolicy", plan.guard({"resource_changes": moving}))
        # The blob service of a new account has no ID yet. The services that stay at their address do not matter for it.
        self.assertEqual(plan.guard({"resource_changes": [change("new", None, new, "create", unknown={"resource_id": True}), unchanged]}), [])
        # A replacement can also point an existing address at another service.
        staging = {**new, "resource_id": OTHER_SERVICE_ID}
        for actions in (("delete", "create"), ("create", "delete")):
            with self.subTest(actions=actions):
                self.assertEqual(plan.guard({"resource_changes": [change("new", staging, {**new, "resource_id": SERVICE_ID}, *actions), unchanged]}), finding)
        self.assertEqual(plan.guard({"resource_changes": [change("new", staging, staging, "update"), unchanged]}), [])

    def test_replacement_is_checked_like_a_new_blob_service(self):
        file_service = {**arm(f"{ACCOUNT}/fileServices", {}), "resource_id": SERVICE_ID.replace("blobServices", "fileServices")}
        weaker = {**arm(BLOB_SERVICE, {"isVersioningEnabled": False, **DAY}), "resource_id": SERVICE_ID}
        old = change("old", {**arm(BLOB_SERVICE, {"isVersioningEnabled": True, **WEEK}), "resource_id": SERVICE_ID}, None, "delete")
        off = "new: storage retention turned off: isVersioningEnabled"
        differs = [f"new: storage retention differs from old: {key}" for key in ("isVersioningEnabled", "deleteRetentionPolicy")]
        # The other account has the same weak settings, so nothing changes at the address itself.
        staging = {**weaker, "resource_id": OTHER_SERVICE_ID}
        for actions in (("delete", "create"), ("create", "delete")):
            for before in (file_service, staging):
                with self.subTest(actions=actions, before=before["type"]):
                    self.assertEqual(plan.guard({"resource_changes": [change("new", before, weaker, *actions)]}), [off])
                    self.assertEqual(plan.guard({"resource_changes": [change("new", before, weaker, *actions), old]}), [off, *differs])
            with self.subTest(actions=actions):
                self.assertEqual(plan.guard({"resource_changes": [change("new", file_service, arm(BLOB_SERVICE, {}), *actions, unknown={"body": True})]}),
                                 ["new: storage retention is unknown"])
        # The guard does not compare a replaced resource with itself: the first message already names the difference.
        week, day = ({**arm(BLOB_SERVICE, days), "resource_id": SERVICE_ID} for days in (WEEK, DAY))
        self.assertEqual(plan.guard({"resource_changes": [change("new", week, day, "delete", "create")]}),
                         ["new: storage retention changed/unknown: deleteRetentionPolicy"])
        # An update stays at the same service, and a resource that stops managing the blob service writes nothing to it.
        self.assertEqual(plan.guard({"resource_changes": [change("new", staging, staging, "update")]}), [])
        self.assertEqual(plan.guard({"resource_changes": [change("new", arm(BLOB_SERVICE, {}), file_service, "delete", "create")]}), [])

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
