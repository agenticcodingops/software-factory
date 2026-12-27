module "guardrails" {
  # Another source, not count: count would give every existing resource a new address.
  # https://developer.hashicorp.com/terraform/language/block/module#source
  source   = var.budget_webhook ? "../../modules/guardrails" : "../../modules/guardrails-mail"
  name     = var.name
  location = var.location
  # This reference orders the guardrails after the resource group. depends_on = [module.host] would also delay the read of
  # the deallocator's endpoint in every plan that changes the host. The action group would then update with an unknown
  # webhook, and a park plan may only delete.
  # https://developer.hashicorp.com/terraform/language/block/data#depends_on
  resource_group_id        = module.host.resource_group_id
  resource_group_name      = var.resource_group_name
  vm_resource_id           = "${var.subscription_resource_id}/resourceGroups/${var.resource_group_name}/providers/Microsoft.Compute/virtualMachines/${var.name}"
  subscription_resource_id = var.subscription_resource_id
  deallocator_role_id      = var.deallocator_role_id
  operator_email           = var.operator_email
  tenant_id                = var.tenant_id
  alert_application        = var.alert_application
  pilot_monthly_cap        = var.pilot_monthly_cap
  headroom                 = var.headroom
  override_cost            = var.override_cost
  monthly_credit           = var.monthly_credit
  billing_month_verified   = var.billing_month_verified
}
output "guardrails" {
  description = "Budget and deallocator assertions."
  value       = module.guardrails.invariants
}
