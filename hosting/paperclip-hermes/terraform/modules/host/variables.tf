variable "name" {
  type        = string
  description = "Target host name."
}

variable "resource_group_name" {
  type        = string
  description = "Workload resource group."
}

variable "subscription_resource_id" {
  type        = string
  description = "Target subscription resource ID."
}

variable "location" {
  type        = string
  description = "Target region."
}

variable "rg_managed_by" {
  type        = string
  description = "trust references the pre-created RG; host creates it in subscription scope."
  default     = "trust"
}

variable "ssh_public_key" {
  type        = string
  description = "Operator public SSH key; a private key is never generated."
  validation {
    condition     = can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+) [A-Za-z0-9+/=]+", var.ssh_public_key))
    error_message = "Supply the operator public SSH key; private keys and generated credentials are forbidden."
  }

}

variable "bootstrap_custom_data" {
  type        = string
  description = "Receipt base64 cloud-init, reused byte for byte. Null renders the template and is allowed only for a new VM."
  default     = null
  nullable    = true
}

variable "bootstrap_render_for_new_vm" {
  type        = bool
  description = "True only after ARM confirms no VM exists; existing VMs must reuse receipt bytes."
  default     = false
}

variable "source_repository" {
  type        = string
  description = "Repository, as owner/name, that a new host fetches its kit from. The workflows always set it to the repository they run from."
  default     = "agenticcodingops/software-factory"
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]{1,39}/[A-Za-z0-9_.-]{1,100}$", var.source_repository)) && alltrue([for part in split("/", var.source_repository) : trim(part, ".") != ""])
    error_message = "source_repository must be a GitHub repository as owner/name."
  }
}

variable "protocol_tags" {
  type        = map(string)
  description = "Current protocol tags, sf-maintenance-until, expires and sf-public-ip read from ARM; absent on a new VM."
  default     = {}
}

variable "apps" {
  type        = set(string)
  description = "Installed app profiles."
  default     = ["paperclip", "hermes"]
}

variable "vm_size" {
  type        = string
  description = "Optional per-target size override."
  default     = null
  # tools/sfwf/config.py and the host schema have the same pattern. These families are x64 and have a SCSI data disk:
  # https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/basv2-series
  # https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv5-series
  # https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/easv5-series
  # https://learn.microsoft.com/en-us/azure/virtual-machines/nvme-overview
  validation {
    condition     = var.vm_size == null || can(regex("^Standard_(B(2|4|8|16|32)as_v2|D(2|4|8|16|32|48|64|96)as_v5|E(2|4|8|16|20|32|48|64|96)as_v5)$", var.vm_size))
    error_message = "vm_size must be a Basv2, Dasv5 or Easv5 size, for example Standard_B4as_v2."
  }
}

variable "shutdown_time" {
  type        = string
  description = "Local shutdown HHMM."
  default     = "2200"
}

variable "always_on" {
  type        = bool
  description = "Run 24 hours a day: turn Azure's daily shutdown off."
  default     = false
  nullable    = false
}

variable "backup_time" {
  type        = string
  description = "Local backup HHMM, at least 45 minutes before shutdown."
  default     = "2115"
}

variable "timezone" {
  type        = string
  description = "IANA time zone of the shutdown and backup times, for example Europe/London."
  default     = "UTC"
  validation {
    condition     = contains(keys(jsondecode(file("${path.module}/windows-zones.json"))), var.timezone)
    error_message = "timezone must be an IANA name listed in modules/host/windows-zones.json, for example Europe/London."
  }
}

variable "allow_disk_destroy" {
  type        = bool
  description = "Only a reviewed temporary rendered destroy configuration may enable this."
  default     = false
}

variable "parked" {
  type        = bool
  description = "Retain only the protected data disk when parked."
  default     = false
}

variable "tags" {
  type        = map(string)
  description = "Non-protocol resource tags."
  default     = {}
}

resource "terraform_data" "invariants" {
  input = local.bootstrap_custom_data
  lifecycle {
    precondition {
      condition     = var.bootstrap_custom_data != null || var.bootstrap_render_for_new_vm
      error_message = "Null bootstrap requires ARM-confirmed new VM rendering."
    }
    precondition {
      condition     = !var.bootstrap_render_for_new_vm || (var.bootstrap_custom_data == null && length(var.protocol_tags) == 0)
      error_message = "Existing VMs reuse the receipt bootstrap byte for byte"
    }
    precondition {
      condition     = length(regexall(local.forbidden_pattern, file("${path.module}/bootstrap/sf-host-agent"))) == 0 && length(regexall(local.forbidden_pattern, local.rendered_template)) == 0
      error_message = "Bootstrap source and rendered template must contain no secrets or release SHA."
    }
    precondition {
      condition     = length(local.rendered_custom_data) <= 65536
      error_message = "Rendered base64 custom_data exceeds Azure's 64 KiB limit."
    }
    precondition {
      condition     = contains(["trust", "host"], var.rg_managed_by)
      error_message = "rg_managed_by must be trust or host."
    }
    precondition {
      condition     = alltrue([for key in keys(var.protocol_tags) : contains(["sf-approved-sha", "sf-recovery-sha", "sf-recovery-until", "sf-delivery-recipient", "sf-maintenance-until", "expires", "sf-public-ip"], lower(key))]) && length(setintersection(toset([for key in keys(var.tags) : lower(key)]), toset(["sf-approved-sha", "sf-recovery-sha", "sf-recovery-until", "sf-delivery-recipient", "sf-maintenance-until", "expires", "sf-public-ip"]))) == 0
      error_message = "Protocol tags must come only from the current ARM pass-through, never ordinary tags."
    }
    precondition {
      condition     = can(regex("^([01][0-9]|2[0-3])[0-5][0-9]$", var.shutdown_time)) && can(regex("^([01][0-9]|2[0-3])[0-5][0-9]$", var.backup_time)) && ((tonumber(substr(var.shutdown_time, 0, 2)) * 60 + tonumber(substr(var.shutdown_time, 2, 2)) - tonumber(substr(var.backup_time, 0, 2)) * 60 - tonumber(substr(var.backup_time, 2, 2)) + 1440) % 1440 >= 45)
      error_message = "Shutdown must be at least 45 minutes after backup."
    }
    precondition {
      condition     = length(var.apps) > 0 && length(setsubtract(var.apps, toset(["paperclip", "hermes"]))) == 0
      error_message = "Select paperclip, hermes or both."
    }
    precondition {
      condition     = can(base64decode(local.bootstrap_custom_data)) && length(regexall(local.forbidden_pattern, try(base64decode(local.bootstrap_custom_data), ""))) == 0
      error_message = "Creation-time cloud-init must contain neither secrets nor a release SHA."
    }
  }
}
