# ci/check-terraform.sh runs this file and host-lifecycle.tftest.hcl after terraform init with budget_webhook = false.

mock_provider "azurerm" {
  override_during = plan
  mock_resource "azurerm_managed_disk" { defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Compute/disks/fixture-data" } }
  mock_resource "azurerm_user_assigned_identity" { defaults = { principal_id = "00000000-0000-0000-0000-000000000000", client_id = "00000000-0000-0000-0000-000000000000", tenant_id = "00000000-0000-0000-0000-000000000000" } }
  mock_resource "azurerm_role_definition" { defaults = { role_definition_resource_id = "/subscriptions/00000000-0000-0000-0000-000000000000/providers/Microsoft.Authorization/roleDefinitions/00000000-0000-0000-0000-000000000000" } }
  mock_data "azurerm_role_definition" { defaults = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/providers/Microsoft.Authorization/roleDefinitions/00000000-0000-0000-0000-000000000000", role_definition_id = "00000000-0000-0000-0000-000000000000" } }
}
mock_provider "azapi" {
  override_during = plan
  mock_data "azapi_resource" { defaults = { output = { properties = { accessEndpoint = "https://example.test/workflows/fixture" } } } }
  mock_resource "azapi_resource" {
    defaults = {
      id     = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture"
      output = { properties = { vmId = "00000000-0000-0000-0000-000000000000", storageProfile = { osDisk = { managedDisk = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Compute/disks/os" } } } }, identity = { principalId = "00000000-0000-0000-0000-000000000000", tenantId = "00000000-0000-0000-0000-000000000000" } }
    }
  }
}
mock_provider "time" {
  override_during = plan
}
mock_provider "random" {}

mock_provider "tls" {}
variables {
  name                     = "fixture"
  resource_group_name      = "rg-fixture"
  subscription_resource_id = "/subscriptions/00000000-0000-0000-0000-000000000000"
  location                 = "uksouth"
  ssh_public_key           = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBERERERERERERERERERERERERERERERERERERERERER"
  bootstrap_custom_data    = "I2Nsb3VkLWNvbmZpZ1xucGFja2FnZXM6IFtdCg=="
  deallocator_role_id      = "/subscriptions/00000000-0000-0000-0000-000000000000/providers/Microsoft.Authorization/roleDefinitions/00000000-0000-0000-0000-000000000000"
  operator_email           = "operator@example.com"
  tenant_id                = "00000000-0000-0000-0000-000000000000"
  headroom                 = 0
  monthly_credit           = 100
}
run "billing_month_and_override_budget" {
  command = plan
  variables {
    billing_month_verified = true
    override_cost          = true
    pilot_monthly_cap      = 40
  }
  assert {
    condition     = output.guardrails.logic_app == null && output.guardrails.assignment == null && keys(output.guardrails.action_groups) == ["email"]
    error_message = "Without the webhook there is no Logic App, no role assignment and no action group that calls it."
  }
  assert {
    condition     = output.guardrails.rg_budget.amount == 40 && output.guardrails.subscription_budget.time_grain == "BillingMonth" && length(output.guardrails.rg_budget.notification) == 4 && length(output.guardrails.subscription_budget.notification) == 4
    error_message = "Both budgets stay as they are with the webhook."
  }
  assert {
    condition     = alltrue([for n in concat(tolist(output.guardrails.rg_budget.notification), tolist(output.guardrails.subscription_budget.notification)) : n.enabled && n.contact_groups == tolist([output.guardrails.action_groups.email])])
    error_message = "Every threshold of both budgets still sends its mail."
  }
}
# The bootstrap applies only this resource group before the first deploy.
run "subscription_scope" {
  command = plan
  variables {
    rg_managed_by = "host"
    headroom      = 50
  }
  assert {
    condition     = output.guardrails.rg_budget.amount == 35 && output.guardrails.logic_app == null
    error_message = "A host that owns its resource group can leave out the webhook too."
  }
}

override_resource {
  target          = module.guardrails.module.action_group["email"].azapi_resource.this
  values          = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Insights/actionGroups/fixture-email" }
  override_during = plan
}
override_resource {
  target          = module.host.module.network[0].azapi_resource.vnet
  values          = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Network/virtualNetworks/fixture-vnet" }
  override_during = plan
}

override_resource {
  target          = module.host.module.public_ip[0].azapi_resource.this
  values          = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Network/publicIPAddresses/fixture-egress" }
  override_during = plan
}

override_resource {
  target          = module.host.module.nsg[0].azapi_resource.this
  values          = { id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-fixture/providers/Microsoft.Network/networkSecurityGroups/fixture-nsg" }
  override_during = plan
}
