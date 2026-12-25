output "resource_id" {
  description = "Host ID, null when parked."
  value       = var.parked ? null : module.vm[0].resource_id
}
output "resource_group_id" {
  description = "Resource group ID, known at plan time. Whoever uses it waits for the group, not for the host."
  value       = local.rg_id
  depends_on  = [module.workload_rg, data.azurerm_resource_group.workload]
}
output "disk" {
  description = "Retained data disk. Its address never changes when rendering protection."
  value       = { resource_id = azurerm_managed_disk.data.id, protection_enabled = !local.disk_destroy_enabled }
}
output "invariants" {
  description = "Actual AVM resources used by mock-provider assertions, plus the bootstrap custom_data and agent_sha256. agent_sha256 is the digest of the agent embedded in freshly rendered custom data, and null when receipt bytes are reused (use the receipt's recorded digest)."
  sensitive   = true
  value = {
    vm                    = var.parked ? null : module.vm[0].resource
    nic                   = var.parked ? {} : module.vm[0].network_interfaces_azapi
    nsg                   = var.parked ? null : module.nsg[0].security_rules
    public_ip             = var.parked ? null : module.public_ip[0].resource_id
    custom_data           = local.bootstrap_custom_data
    agent_sha256          = local.agent_sha256
    tags                  = local.vm_tags
    expires_offset_days   = time_offset.expires.offset_days
    expires_base          = time_static.created.rfc3339
    shutdown              = var.shutdown_time
    shutdown_timezone     = local.shutdown_timezone
    backup                = var.backup_time
    generated_private_key = var.parked ? null : module.vm[0].admin_generated_ssh_private_key
  }
}
