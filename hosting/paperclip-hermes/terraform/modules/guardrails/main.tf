# The budgets and the mails. guardrails-mail links to this file: there the same budgets only send mails.
# webhook.tf, or mail.tf in guardrails-mail, sets local.action_groups, local.webhook_receivers and local.webhook_ready.
locals {
  rg_budget = max(5, floor(var.override_cost ? var.pilot_monthly_cap : min(var.pilot_monthly_cap, var.headroom)))
  # The stop itself is silent, so every notification that stops the VM also mails the operator (#186).
  contact_groups = { for action, groups in { email = ["email"], deallocate = local.action_groups } : action => [for group in groups : module.action_group[group].resource_id] }
}
module "action_group" {
  #checkov:skip=CKV_TF_1:ADR 0001 requires exact registry releases; test_terraform_contract.py verifies every source/version.
  for_each          = toset(local.action_groups)
  source            = "Azure/avm-res-insights-actiongroup/azurerm"
  version           = "0.3.0"
  parent_id         = var.resource_group_id
  location          = "global"
  name              = "${var.name}-${each.key}"
  short_name        = each.key
  email_receivers   = each.key == "email" ? { operator = { name = "operator", email_address = var.operator_email } } : {}
  webhook_receivers = each.key == "deallocate" ? local.webhook_receivers : {}
  enable_telemetry  = false
}
resource "azurerm_consumption_budget_resource_group" "pilot" {
  depends_on        = [local.webhook_ready]
  name              = "${var.name}-rg"
  resource_group_id = var.resource_group_id
  amount            = local.rg_budget
  time_grain        = "Monthly"
  time_period { start_date = formatdate("YYYY-MM-01'T'00:00:00Z", timestamp()) }
  # Keep the original period on refresh; replacement computes the current month during apply.
  lifecycle { ignore_changes = [time_period[0].start_date] }
  dynamic "notification" {
    for_each = { actual50 = { threshold = 50, type = "Actual", action = "email" }, actual80 = { threshold = 80, type = "Actual", action = "deallocate" }, actual100 = { threshold = 100, type = "Actual", action = "deallocate" }, forecast100 = { threshold = 100, type = "Forecasted", action = "email" } }
    content {
      enabled        = true
      threshold      = notification.value.threshold
      threshold_type = notification.value.type
      operator       = "GreaterThanOrEqualTo"
      contact_groups = local.contact_groups[notification.value.action]
    }
  }
}
resource "azurerm_consumption_budget_subscription" "credit" {
  depends_on      = [local.webhook_ready]
  name            = "${var.name}-subscription"
  subscription_id = var.subscription_resource_id
  amount          = var.monthly_credit
  time_grain      = var.billing_month_verified ? "BillingMonth" : "Monthly"
  time_period { start_date = formatdate("YYYY-MM-01'T'00:00:00Z", timestamp()) }
  # Keep the original period on refresh; replacement computes the current month during apply.
  lifecycle { ignore_changes = [time_period[0].start_date] }
  dynamic "notification" {
    for_each = { actual70 = { threshold = 70, type = "Actual", action = "email" }, actual85 = { threshold = 85, type = "Actual", action = var.billing_month_verified ? "deallocate" : "email" }, actual100 = { threshold = 100, type = "Actual", action = var.billing_month_verified ? "deallocate" : "email" }, forecast100 = { threshold = 100, type = "Forecasted", action = "email" } }
    content {
      enabled        = true
      threshold      = notification.value.threshold
      threshold_type = notification.value.type
      operator       = "GreaterThanOrEqualTo"
      contact_groups = local.contact_groups[notification.value.action]
    }
  }
}
