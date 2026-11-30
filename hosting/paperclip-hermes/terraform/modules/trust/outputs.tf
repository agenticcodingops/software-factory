output "resource_id" {
  description = "Vault resource group ID."
  value       = azurerm_resource_group.vault.id
}
output "identities" {
  description = "Vault identity resource outputs, no credentials."
  value       = { for k, v in module.identities : k => v.resource_id }
}
output "deallocator_role_id" {
  description = "Only role the deploy identity may assign."
  value       = azurerm_role_definition.target["deallocator"].role_definition_resource_id
}
output "authorization" {
  description = "Resolved least-privilege grants and exact subjects, used by acceptance tests."
  value       = { target = local.target_grants, vault = local.vault_grants, federations = local.federations, roles = local.roles, role_names = merge({ for k, v in azurerm_role_definition.target : "target_${k}" => v.name }, { for k, v in azurerm_role_definition.vault : "vault_${k}" => v.name }), role_assignable_scopes = merge({ for k, v in azurerm_role_definition.target : "target_${k}" => v.assignable_scopes }, { vault_drill_host_operator = azurerm_role_definition.vault["drill_host_operator"].assignable_scopes }), drill_role_scope = azurerm_role_definition.vault["drill_host_operator"].scope, condition = local.deallocator_condition, twins = keys(module.target_identities), migration_writer = azurerm_role_definition.migration_writer.permissions, migration_writer_name = azurerm_role_definition.migration_writer.name }
}
output "storage" {
  description = "Actual storage inputs and state settings for mocked invariant checks."
  value       = { backups = module.backups.resource, staging = module.staging.resource, state = module.state.resource, key_vault = azurerm_key_vault.this, container_retention = azapi_resource.container_retention, container_retention_locks = azapi_resource_action.lock_container_retention }
  sensitive   = true
}

output "mint_client_id" {
  description = "Vault-only production mint identity client ID."
  value       = module.identities["mint"].client_id
}
