"""Exercise plan guard decisions for deployments, ARM actions and trust anchors."""

import unittest

from test_terraform_guards import plan


class ArmPlanTests(unittest.TestCase):
    def check_resource(self, typ, actions, *, address="fixture.resource", before=None,
                       after=None, unknown=None, findings=()):
        resource = {"address": address, "type": typ, "change": {
            "actions": actions, "before": before, "after": after, "after_unknown": unknown,
        }}
        self.assertEqual(
            plan.guard({"resource_changes": [resource]}, override_replace=True),
            [f"{address}: {finding}" for finding in findings],
        )

    def test_nested_deployments_allow_only_noop(self):
        finding = "nested deployment may change protected resources indirectly"
        for typ in (
            "azurerm_template_deployment", "azurerm_resource_group_template_deployment",
            "azurerm_subscription_template_deployment", "azurerm_management_group_template_deployment",
            "azurerm_tenant_template_deployment", "azapi_resource",
        ):
            values = {"type": "Microsoft.Resources/deployments@2025-04-01"}
            with self.subTest(resource_type=typ):
                self.check_resource(typ, ["no-op"], before=values, after=values)
                self.check_resource(typ, ["update"], before=values, after=values, findings=(finding,))

    def test_trust_anchor_allows_update_and_rejects_forget(self):
        for typ, address in (
            ("azurerm_role_definition", 'module.trust.azurerm_role_definition.target["operator"]'),
            ("azurerm_resource_group", "module.trust.azurerm_resource_group.target_identities[0]"),
            ("azurerm_user_assigned_identity", 'module.trust.module.target_identities["plan"].azurerm_user_assigned_identity.this'),
        ):
            with self.subTest(resource_type=typ):
                self.check_resource(typ, ["update"], address=address)
                findings = ("trust home roles/identities must not be replaced or removed",)
                if typ == "azurerm_resource_group":
                    findings = ("protected resource removed from Terraform ownership", *findings)
                self.check_resource(typ, ["forget"], address=address, findings=findings)

    def test_general_arm_actions_reject_delete_and_unknown_methods(self):
        finding = "unapproved mutating ARM action"
        kind = "Microsoft.Network/networkSecurityGroups@2024-01-01"
        for values, unknown, findings in (
            ({}, {}, ()),
            ({"method": "delete"}, {}, (finding,)),
            ({"method": "PATCH"}, {"method": True}, (finding,)),
            ({"method": "PATCH"}, {"body": True}, ()),
        ):
            with self.subTest(values=values, unknown=unknown):
                self.check_resource("azapi_resource_action", ["create"], after={"type": kind, **values},
                                    unknown=unknown, findings=findings)
        values = {"type": kind, "method": "DELETE"}
        self.check_resource("azapi_resource_action", ["no-op"], before=values, after=values)
        self.check_resource("azapi_resource_action", ["update"], before=values,
                            after={**values, "method": "PATCH"})

    def test_arm_action_state_removal_checks_when_destroy_is_requested(self):
        values = {"type": "Microsoft.Compute/disks@2024-03-02", "method": "POST"}
        self.check_resource("azapi_resource_action", ["delete"], before=values)
        self.check_resource("azapi_resource_action", ["delete"], before={**values, "when": "destroy"},
                            findings=("unapproved mutating ARM action", "protected resource delete/replace"))

    def test_only_expected_retention_lock_avoids_arm_action_finding(self):
        typ = "azapi_resource_action"
        address = "module.trust.azapi_resource_action.lock_container_retention[0]"
        values = {"type": "Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies@2024-03-02",
                  "action": "lock"}
        action_finding = "unapproved mutating ARM action"
        lifecycle_finding = "immutability/lifecycle changed"
        self.check_resource(typ, ["create"], address=address, after=values, findings=(lifecycle_finding,))
        self.check_resource(typ, ["create"], after=values, findings=(action_finding, lifecycle_finding))
        for changed, retention_findings in (
            ({"action": "other"}, (lifecycle_finding,)),
            ({"method": "PATCH"}, (lifecycle_finding,)),
            ({"when": "destroy"}, (lifecycle_finding,)),
            ({"type": "Microsoft.Storage/storageAccounts@2024-03-02"}, ()),
        ):
            with self.subTest(changed=changed):
                self.check_resource(typ, ["create"], address=address, after={**values, **changed},
                                    findings=(action_finding, *retention_findings))

    def test_vm_reference_alone_flags_indirect_mutations(self):
        finding = "indirect VM/tag mutation is forbidden"
        values = {"type": "Microsoft.Compute/virtualMachines/extensions@2024-07-01"}
        vm_id = "/fixture/providers/Microsoft.Compute/VirtualMachines/host"
        for typ in ("azapi_update_resource", "azapi_resource_action"):
            for key in ("resource_id", "parent_id"):
                for before, after in (({**values, key: vm_id}, values), (values, {**values, key: vm_id})):
                    with self.subTest(resource_type=typ, key=key, before=before):
                        self.check_resource(typ, ["update"], before=before, after=after, findings=(finding,))
                        self.check_resource(typ, ["no-op"], before=before, after=before)
            self.check_resource(typ, ["delete"], before={**values, "resource_id": vm_id})
            self.check_resource(typ, ["update"], before=values, after=values)
