# The budget webhook: the Logic App that stops the VM. The host stack leaves this file out with budget_webhook = false.
locals {
  # Unsigned URL: the secure webhook authenticates with Entra, never a SAS in state.
  callback_url = "${data.azapi_resource.endpoint.output.properties.accessEndpoint}/triggers/manual/paths/invoke?api-version=2016-10-01"
  # Azure's noncommon monetary budget schema reports amounts, including numeric strings.
  # Half a penny plus floating-point slack tolerates rounded monetary notifications.
  threshold_ratio = "div(add(float(triggerBody()?['data']?['NotificationThresholdAmount']), 0.005000001), float(triggerBody()?['data']?['Budget']))"
  hard_ratio      = "div(float(triggerBody()?['data']?['NotificationThresholdAmount']), float(triggerBody()?['data']?['Budget']))"
  deallocate = {
    type     = "Http"
    inputs   = { method = "POST", uri = "https://management.azure.com${var.vm_resource_id}/deallocate?api-version=2024-07-01", authentication = { type = "ManagedServiceIdentity", audience = "https://management.azure.com/" }, retryPolicy = { type = "none" } }
    runAfter = {}
  }
  action_groups = ["deallocate", "email"]
  webhook_receivers = { deallocator = {
    name           = "deallocator"
    service_uri    = local.callback_url
    use_aad_auth   = true
    object_id      = var.alert_application.object_id
    identifier_uri = var.alert_application.identifier_uri
    tenant_id      = var.tenant_id
  } }
  # The budgets wait for this: the first alert must find a Logic App that may stop the VM.
  webhook_ready = azurerm_role_assignment.deallocator.id
}
module "deallocator" {
  #checkov:skip=CKV_TF_1:ADR 0001 requires exact registry releases; test_terraform_contract.py verifies every source/version.
  source              = "Azure/avm-res-logic-workflow/azurerm"
  version             = "0.2.0"
  name                = "${var.name}-deallocator"
  location            = var.location
  resource_group_id   = var.resource_group_id
  resource_group_name = var.resource_group_name
  managed_identities  = { system_assigned = true }
  access_control = {
    triggers = { openAuthenticationPolicies = { policies = {
      monitor = { type = "AAD", claims = [
        { name = "iss", value = "https://sts.windows.net/${var.tenant_id}/" },
        { name = "aud", value = var.alert_application.identifier_uri },
        { name = "appid", value = var.alert_application.monitor_application_id }
      ] }
    } } }
  }
  logic_app_definition = {
    "$schema"      = "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#"
    contentVersion = "1.0.0.0"
    parameters     = {}
    triggers       = { manual = { type = "Request", kind = "Http", inputs = { schema = { type = "object" } } } }
    actions = {
      Read_VM = {
        type     = "Http"
        inputs   = { method = "GET", uri = "https://management.azure.com${var.vm_resource_id}?api-version=2024-07-01", authentication = { type = "ManagedServiceIdentity", audience = "https://management.azure.com/" } }
        runAfter = {}
      }
      Threshold_and_maintenance = {
        type       = "If"
        expression = "@and(equals(triggerBody()?['schemaId'], 'AIP Budget Notification'), equals(triggerBody()?['data']?['SubscriptionId'], '${split("/", var.subscription_resource_id)[2]}'), or(and(equals(triggerBody()?['data']?['BudgetName'], '${var.name}-rg'), greaterOrEquals(${local.threshold_ratio}, 0.8)), and(${var.billing_month_verified}, equals(triggerBody()?['data']?['BudgetName'], '${var.name}-subscription'), greaterOrEquals(${local.threshold_ratio}, 0.85))))"
        actions = {
          Recheck_VM = {
            type     = "Http"
            inputs   = { method = "GET", uri = "https://management.azure.com${var.vm_resource_id}?api-version=2024-07-01", authentication = { type = "ManagedServiceIdentity", audience = "https://management.azure.com/" } }
            runAfter = {}
          }
          Hard_threshold = {
            type = "If"
            # A malformed maintenance value is never evaluated on the hard-threshold path.
            expression = "@greaterOrEquals(${local.hard_ratio}, 1)"
            actions    = { Deallocate_hard = local.deallocate }
            else = { actions = {
              Parse_maintenance = {
                type = "Scope"
                actions = {
                  Maintenance_active = {
                    type     = "Compose"
                    inputs   = "@and(greater(ticks(coalesce(body('Recheck_VM')?['tags']?['sf-maintenance-until'], '1970-01-01T00:00:00Z')), ticks(utcNow())), lessOrEquals(ticks(coalesce(body('Recheck_VM')?['tags']?['sf-maintenance-until'], '1970-01-01T00:00:00Z')), ticks(addHours(utcNow(), 2))))"
                    runAfter = {}
                  }
                }
                runAfter = {}
              }
              # ticks() failure is handled as no maintenance, never as a reason to skip.
              Maintenance_decision = {
                type       = "If"
                expression = "@equals(outputs('Maintenance_active'), false)"
                actions    = { Deallocate_expired = local.deallocate }
                else       = { actions = {} }
                runAfter   = { Parse_maintenance = ["Succeeded"] }
              }
              Deallocate_invalid = merge(local.deallocate, { runAfter = { Parse_maintenance = ["Failed", "TimedOut"] } })
            } }
            runAfter = { Recheck_VM = ["Succeeded"] }
          }
        }
        else     = { actions = {} }
        runAfter = { Read_VM = ["Succeeded"] }
      }
    }
    outputs = {}
  }
  enable_telemetry = false
}
resource "azurerm_role_assignment" "deallocator" {
  scope              = var.resource_group_id
  role_definition_id = var.deallocator_role_id
  principal_id       = module.deallocator.resource.identity[0].principal_id
  principal_type     = "ServicePrincipal"
}

# Read the unsigned runtime endpoint, never listCallbackUrl (which returns a SAS).
data "azapi_resource" "endpoint" {
  type                   = "Microsoft.Logic/workflows@2019-05-01"
  resource_id            = module.deallocator.resource_id
  response_export_values = ["properties.accessEndpoint"]
}
