# The budgets of ../guardrails without the webhook: no Logic App, no role assignment, and no budget stops the VM.
locals {
  action_groups     = ["email"]
  webhook_receivers = {}
  webhook_ready     = true
}
