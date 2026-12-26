# The two sources of module.guardrails, one after the other on the same state. A test cannot change budget_webhook between
# its runs, because terraform init has already used it.
mock_provider "azurerm" {
  override_during = apply
}
mock_provider "azapi" {
  override_during = apply
  mock_data "azapi_resource" {
    override_during = plan
    defaults        = { output = { properties = { accessEndpoint = "https://example.test/workflows/fixture" } } }
  }
}
variables {
  name                     = "fixture"
  resource_group_id        = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture"
  resource_group_name      = "rg-fixture"
  vm_resource_id           = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Compute/virtualMachines/fixture"
  subscription_resource_id = "/subscriptions/00000000-0000-0000-0000-000000000000"
  location                 = "uksouth"
  deallocator_role_id      = "/subscriptions/00000000-0000-0000-0000-000000000000/providers/Microsoft.Authorization/roleDefinitions/00000000-0000-0000-0000-000000000000"
  operator_email           = "operator@example.com"
  tenant_id                = "00000000-0000-0000-0000-000000000000"
  alert_application        = { object_id = "00000000-0000-0000-0000-000000000000", identifier_uri = "api://sf-fixture-alerts", monitor_application_id = "00000000-0000-0000-0000-000000000000" }
  billing_month_verified   = true
  headroom                 = 50
  monthly_credit           = 100
}
run "guardrails_with_the_webhook" {
  command   = apply
  state_key = "guardrails"
  module { source = "../../modules/guardrails" }
}
# check-mock-plans.py reads the changes of the next plan and gives it to plan-guard.
run "webhook_off_removes_only_the_webhook" {
  command   = apply
  state_key = "guardrails"
  module { source = "../../modules/guardrails-mail" }
  variables { alert_application = null }
  assert {
    condition     = output.invariants.logic_app == null && output.invariants.assignment == null && keys(output.invariants.action_groups) == ["email"]
    error_message = "Only the action group of the mails stays."
  }
  assert {
    condition     = alltrue([for n in concat(tolist(output.invariants.rg_budget.notification), tolist(output.invariants.subscription_budget.notification)) : n.enabled && n.contact_groups == tolist([output.invariants.action_groups.email])])
    error_message = "Every threshold of both budgets still sends its mail."
  }
}
run "webhook_on_again" {
  command   = plan
  state_key = "guardrails"
  module { source = "../../modules/guardrails" }
}

override_resource {
  target          = module.deallocator.azapi_resource.this
  values          = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Logic/workflows/fixture-deallocator", identity = { type = "SystemAssigned", principal_id = "00000000-0000-0000-0000-000000000000", tenant_id = "00000000-0000-0000-0000-000000000000", identity_ids = [] } }
  override_during = apply
}
override_resource {
  target          = module.action_group["email"].azapi_resource.this
  values          = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Insights/actionGroups/fixture-email" }
  override_during = apply
}
override_resource {
  target          = module.action_group["deallocate"].azapi_resource.this
  values          = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Insights/actionGroups/fixture-deallocate" }
  override_during = apply
}
