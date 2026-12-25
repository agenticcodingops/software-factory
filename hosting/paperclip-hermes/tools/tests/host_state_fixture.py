"""Host state as `terraform show -json` prints it with the pinned modules.

The addresses are literals on purpose: a constant from the tools would repeat the tools' own mistake. check-mock-plans.py
proves the tools' addresses against the mocked output of the real modules.
"""

import hashlib

VM = "module.host.module.vm[0].azapi_resource.this_linux_virtual_machine[0]"
INVARIANTS = "module.host.terraform_data.invariants"
DATA_DISK = "module.host.azurerm_managed_disk.data"
VM_TYPE = "Microsoft.Compute/virtualMachines@2024-11-01"


def fingerprint(custom_data):
    """AVM 0.22.1 replace_triggers_external_values[0] for a VM without a password."""
    return hashlib.sha256(("|" + custom_data).encode()).hexdigest()


def vm(custom_data, **values):
    """The VM never holds custom_data: AVM sends it in the write-only sensitive_body."""
    return {"address": VM, "type": "azapi_resource",
            "values": {"type": VM_TYPE, "sensitive_body": None, "replace_triggers_external_values": [fingerprint(custom_data), "example"], **values}}


def invariants(custom_data):
    return {"address": INVARIANTS, "type": "terraform_data", "values": {"input": custom_data, "output": custom_data}}


def state(*resources):
    return {"values": {"root_module": {"child_modules": [{"address": "module.host", "resources": list(resources)}]}}}
