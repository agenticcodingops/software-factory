locals {
  # HuJSON is consumed unchanged by the provider. Render tests as a reviewed patch output;
  # the operator merges it into the imported policy before enforcing apply.
  hardened = var.mode == "hardening"
  rendered_tests = {
    tagOwners = { "tag:pc-deployer" = [var.operator_login], "tag:pcpilot" = ["tag:pc-deployer"] }
    grants    = [{ src = [var.operator_login], dst = ["tag:pcpilot"], ip = ["tcp:22", "tcp:443", "tcp:9443"] }]
    ssh       = [{ action = "check", src = [var.operator_login], dst = ["tag:pcpilot"], users = ["admin"] }]
    tests = concat([
      { src = var.operator_login, accept = ["tag:pcpilot:22", "tag:pcpilot:443", "tag:pcpilot:9443"], deny = [] }
    ], var.non_operator_login == null ? [] : [{ src = var.non_operator_login, accept = [], deny = ["tag:pcpilot:22", "tag:pcpilot:443", "tag:pcpilot:9443"] }], [{ src = "tag:pcpilot", accept = [], deny = var.isolation_destinations }])
    sshTests = [{ src = var.operator_login, dst = ["tag:pcpilot"], check = ["admin"] }]
  }
}
resource "tailscale_acl" "this" {
  # Never set reset_acl_on_destroy: unset already means no reset, and the provider imports it as null,
  # so even false gives the imported baseline a diff.
  acl = var.policy
}
resource "tailscale_tailnet_settings" "this" {
  # acls_external_link: a tailnet without a link reads back as "", which the provider refuses as input. Null keeps the live value.
  acls_externally_managed_on                  = local.hardened ? true : var.settings.acls_externally_managed_on
  acls_external_link                          = var.settings.acls_external_link == "" ? null : var.settings.acls_external_link
  devices_approval_on                         = var.settings.devices_approval_on
  devices_auto_updates_on                     = var.settings.devices_auto_updates_on
  devices_key_duration_days                   = var.settings.devices_key_duration_days
  users_approval_on                           = var.settings.users_approval_on
  users_role_allowed_to_join_external_tailnet = var.settings.users_role_allowed_to_join_external_tailnet
  posture_identity_collection_on              = var.settings.posture_identity_collection_on
  https_enabled                               = local.hardened ? true : var.settings.https_enabled
  network_flow_logging_on                     = var.settings.network_flow_logging_on
  route_selection                             = var.settings.route_selection
}
resource "tailscale_dns_preferences" "this" {
  magic_dns = var.magic_dns
}
resource "terraform_data" "join_generation" {
  # A valid baseline creates no marker. Keep the trigger address available for the
  # key's precondition to reject an attempted baseline join before any apply.
  count            = local.hardened || var.issue_join_key ? 1 : 0
  triggers_replace = var.join_generation
}
moved {
  from = terraform_data.join_generation
  to   = terraform_data.join_generation[0]
}
resource "tailscale_tailnet_key" "join" {
  count               = var.issue_join_key ? 1 : 0
  reusable            = false
  ephemeral           = false
  preauthorized       = true
  expiry              = 3600
  tags                = ["tag:pcpilot"]
  recreate_if_invalid = "never"
  lifecycle {
    replace_triggered_by = [terraform_data.join_generation]
    precondition {
      condition     = local.hardened && var.hardening_applied
      error_message = "Baseline/report-only cannot authorize a host join; applied enforcing hardening is required."
    }
  }
}
