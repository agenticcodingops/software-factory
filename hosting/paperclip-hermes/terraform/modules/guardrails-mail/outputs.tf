output "invariants" {
  description = "Actual budgets. There is no deallocator and no assignment."
  value       = { rg_budget = azurerm_consumption_budget_resource_group.pilot, subscription_budget = azurerm_consumption_budget_subscription.credit, logic_app = null, assignment = null, action_groups = { for k, v in module.action_group : k => v.resource_id } }
}
