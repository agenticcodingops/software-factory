"""Read caller configuration exclusively through the contents API at a trusted SHA."""

import os
import re
import time
import urllib.error
import urllib.parse
import uuid

from . import context


class ConfigError(ValueError):
    pass


class ConfigMissing(ConfigError):
    """The file is absent at the trusted SHA (the contents API answered 404). Every other failure, such as a timeout,
    a rate limit or a server error, stays a plain ConfigError, so a caller can treat only absence as "no file"."""


def load(path):
    # https://docs.github.com/en/rest/repos/contents#get-repository-content
    unavailable = "configuration unavailable or malformed: " + path
    try:
        url = context.repo_path() + "/contents/" + path + "?" + urllib.parse.urlencode({"ref": context.trusted_config_sha()})
    except Exception:
        raise ConfigError(unavailable) from None
    try:
        value = context.github(url, raw=True)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ConfigMissing("configuration absent: " + path) from None
        raise ConfigError(unavailable) from None
    except Exception:
        raise ConfigError(unavailable) from None
    if not isinstance(value, dict):
        raise ConfigError(unavailable)
    return value


def instance():
    return load("config/instance.tfvars.json")


def target(name=None):
    name = name or os.environ.get("SF_TARGET", "")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name):
        raise ConfigError("invalid target")
    return load("config/targets/" + name + ".json")


def inactive(name, status, *, on_main=False):
    """The refusal of a run for a target whose status is not active. It says what the operator can do.

    on_main: the status is from status_on_main. Every other caller reads the file at the commit of the run, and a re-run
    keeps that commit.
    """
    where = "config/targets/" + name + ".json " + ("on main" if on_main else "at the commit of this run")
    again = "" if on_main else ". If main says active now, dispatch a new run: a re-run reads the old commit again"
    if status == "fenced":
        return context.WorkflowError("refused", "target-fenced", where + " says fenced: this server must stay off, so this "
                                     "workflow does not act on it. If the server runs, stop it with ph-power action=stop. To use it "
                                     "again: docs/operator/restore.md, \"Go back to the old server\"" + again)
    known = isinstance(status, str) and re.fullmatch(r"[a-z-]{1,30}", status)
    return context.WorkflowError("refused", "target-not-active", "the status in " + where + " is "
                                 + (status if known else "missing or unknown") + ". This workflow acts only on an active target" + again)


def status_on_main(name):
    """The status of the target on the default branch as it is now, or None when GitHub does not give it.

    Every other read of this file is at the commit of the run. A run that waited for its approval, or a re-run, still
    sees the old status there. No ref in the URL means the default branch.
    https://docs.github.com/en/rest/repos/contents#get-repository-content
    """
    for wait in (0, 5, 15):
        time.sleep(wait)
        try:
            return context.github(context.repo_path() + "/contents/config/targets/" + name + ".json", raw=True).get("status")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
        except OSError:
            pass
        except Exception:
            return None
    return None


def refuse_fenced(name, *, creates=False):
    """Refuse to start or to create the VM of a target that main calls fenced now, also when this run began before.

    When main cannot be read, a start goes on: the commit of the run says active, a server must not stay off because GitHub
    does not answer, and the lock in Azure still holds a fenced server. A new VM has no such lock and nothing is off
    without it, so its creation refuses.
    """
    if (os.environ.get("SF_WORKFLOW"), os.environ.get("GITHUB_JOB")) == ("ph-move.yml", "decommission"):
        return  # starts the fenced source once, for its last backup before the destroy
    status = status_on_main(name)
    if status == "fenced":
        raise inactive(name, status, on_main=True)
    if status is None and creates:
        raise context.WorkflowError("refused", "main-unreadable", "GitHub did not give config/targets/" + name + ".json on main, so this "
                                    "run cannot tell whether the server must stay off. No VM was created. Run it again")
    if status is None:
        print("target status on main: not readable; the start goes on, because the commit of this run says that the target is active")


def active_targets():
    names = instance().get("targets")
    if not isinstance(names, dict):
        raise ConfigError("targets mapping required")
    return [name for name in sorted(names) if target(name).get("status") == "active"]


def vault_for(name, *, purpose="state"):
    """The vault for a job: "state" for Terraform backends and logins, "backups" for archives and receipts.

    purpose="state" returns today's two keys unchanged. purpose="backups" applies the vault-move selector (ADR
    "Moving the vault"): the source vault with no vault_move block or state none, the destination when switched,
    and while fencing the side this job's (SF_WORKFLOW, GITHUB_JOB) and the committed fence manifest decide.
    """
    if purpose == "backups":
        return _backups_vault(name)
    if purpose != "state":
        raise ConfigError("vault purpose refused")
    target(name)  # Refuse unknown targets; vault values live in instance tfvars.
    value = instance()
    required = ("vault_subscription_id", "vault_tenant_id")
    for key in required:
        if not isinstance(value.get(key), str) or not value[key]:
            raise ConfigError(key + " required in config/instance.tfvars.json")
    return {key: value[key] for key in required}


VAULT_STATES = ("none", "fencing", "switched")
ACCOUNT = r"[a-z0-9]{3,24}"
IDENTITIES = ("plan", "ops", "deploy", "restore", "mint")
CROSS_TENANT = "vault move across tenants needs a login change (follow-up)"
INVALID = "vault_move configuration invalid"
# One decision per process, target and job: the selection must not change between a login and the calls using it.
SELECTIONS = {}
_RUN = r"[1-9][0-9]{0,19}"
_SHA = r"[0-9a-f]{40}"
_TIME = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:\+00:00|Z)"
_VM_ID = r"/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[A-Za-z0-9_.-]{1,90}/providers/Microsoft\.Compute/virtualMachines/[A-Za-z0-9_.-]{1,64}"
FENCE_KEYS = frozenset(("target", "destination_account", "blob", "fenced_at", "run_id", "attempt", "workflow_sha", "vm_id"))


def source_accounts(value=None):
    value = instance() if value is None else value
    prefix = value.get("prefix")
    if not isinstance(prefix, str) or not re.fullmatch(r"[a-z0-9]{1,17}", prefix):
        raise ConfigError("instance prefix required")
    return prefix + "backups", prefix + "staging"


def vault_move(value=None):
    """The validated vault_move block, or None when the instance has none."""
    value = instance() if value is None else value
    if "vault_move" not in value:
        return None
    block = value["vault_move"]
    try:
        backups, staging = source_accounts(value)
        destination = block["destination"]
        state, limit = block["state"], block["barrier_probe_limit_hours"]
        ok = (set(block) <= {"state", "destination", "barrier_probe_limit_hours", "old_trust_destroyed"}
              and state in VAULT_STATES and type(limit) is int and 1 <= limit <= 24
              and isinstance(block.get("old_trust_destroyed", False), bool)
              and set(destination) == {"subscription_id", "tenant_id", "account", "container", "state_account_name", "staging_account", "client_ids"}
              and destination["container"] == "backups"
              and all(isinstance(destination[key], str) and re.fullmatch(ACCOUNT, destination[key]) for key in ("account", "staging_account", "state_account_name"))
              # The template's placeholders may equal an "example" instance's own accounts while the state is none.
              and (state == "none" or (destination["account"] not in (backups, staging) and destination["staging_account"] not in (backups, staging)))
              and set(destination["client_ids"]) == set(IDENTITIES))
        if ok:
            for key in ("subscription_id", "tenant_id"):
                guid(destination[key])
            for identity in IDENTITIES:
                guid(destination["client_ids"][identity])
    except (KeyError, TypeError, AttributeError, ConfigError):
        ok = False
    if not ok:
        raise ConfigError(INVALID)
    if state == "fencing" and guid(destination["tenant_id"]) != _instance_tenant(value):
        raise ConfigError(CROSS_TENANT)
    return block


def _instance_tenant(value):
    try:
        return guid(value.get("vault_tenant_id"))
    except ConfigError:
        raise ConfigError(INVALID) from None


def fence_manifest_valid(name, manifest, destination_account):
    """6.5 step 11: exactly the manifest keys, this target, this destination, the blob the naming rule gives."""
    from . import receipts, timeguard
    try:
        if not isinstance(manifest, dict) or set(manifest) != FENCE_KEYS or manifest["target"] != name:
            return False
        if manifest["destination_account"] != destination_account:
            return False
        run, attempt = manifest["run_id"], manifest["attempt"]
        if not all(isinstance(manifest[key], str) for key in FENCE_KEYS):
            return False
        if not (re.fullmatch(_RUN, run) and re.fullmatch(_RUN, attempt) and re.fullmatch(_SHA, manifest["workflow_sha"])
                and re.fullmatch(_TIME, manifest["fenced_at"]) and re.fullmatch(_VM_ID, manifest["vm_id"])):
            return False
        timeguard.instant(manifest["fenced_at"])
        return manifest["blob"] == receipts.naming(name, "vault-fence", run + "-" + attempt)
    except (KeyError, TypeError, ValueError):
        return False


def fence_manifest(name, destination_account):
    """True only for a committed, valid config/receipts/vault-fence-<name>.json (read through the contents API)."""
    try:
        manifest = load("config/receipts/vault-fence-" + name + ".json")
    except ConfigError:
        return False
    return fence_manifest_valid(name, manifest, destination_account)


def _fencing_side(name, block):
    import json
    import os
    from . import context as _context, ops
    workflow, job = os.environ.get("SF_WORKFLOW", ""), os.environ.get("GITHUB_JOB", "")
    probe = workflow == "ph-backup-verify.yml" and job == "verify" and ops.event_input("delegation_probe") in (True, "true")
    key = (name, workflow, job, probe, json.dumps(block, sort_keys=True))
    if key in SELECTIONS:
        return SELECTIONS[key]
    if workflow == "ph-vault-move.yml" and job == "fence":
        side = "destination"
    elif workflow == "ph-vault-move.yml" and job in ("barrier-check", "switch"):
        side = "source"
    elif workflow == "ph-vault-move.yml" and job == "verify":
        raise _context.WorkflowError("refused", "vault-move-not-switched", "verify runs after the switch branch merges")
    elif probe or workflow == "ph-restore.yml":
        side = "source"
    else:
        side = "destination" if fence_manifest(name, block["destination"]["account"]) else "source"
    SELECTIONS[key] = side
    return side


def _backups_vault(name):
    target(name)
    value = instance()
    block = vault_move(value)
    backups, staging = source_accounts(value)
    state = "none" if block is None else block["state"]
    side = {"none": "source", "switched": "destination"}.get(state) or _fencing_side(name, block)
    if side == "source":
        result = {"side": "source", "account": backups, "container": "backups", "subscription_id": value.get("vault_subscription_id"),
                  "tenant_id": value.get("vault_tenant_id"), "staging_account": staging}
    else:
        destination = block["destination"]
        result = {"side": "destination", "account": destination["account"], "container": destination["container"],
                  "subscription_id": guid(destination["subscription_id"]), "tenant_id": guid(destination["tenant_id"]),
                  "staging_account": destination["staging_account"]}
    result["receipt_account"] = result["account"] if state == "switched" else backups
    return result


def is_drill(name=None):
    value = instance()
    return (name or value.get("default_target")) == value.get("drill_target", "drill")


ALWAYS_ON_IGNORED = "always_on in config/instance.tfvars.json is ignored; set it in config/host-<target>.tfvars.json"


def always_on_value(host, name, instance, entry):
    """True only for a JSON true in the host file of a target that is not a drill. Everything else keeps the daily stop.

    The one decision for the tools and for Terraform. entry is config/targets/<name>.json, which holds is_drill.
    """
    return (all(isinstance(value, dict) for value in (host, instance, entry)) and host.get("always_on") is True
            and name != instance.get("drill_target", "drill") and entry.get("is_drill", False) is False)


def always_on(name):
    """always_on_value at the trusted SHA; False when a file cannot be read."""
    try:
        host = load("config/host-" + name + ".tfvars.json")
        return host.get("always_on") is True and always_on_value(host, name, instance(), target(name))
    except ConfigError:
        return False


WEBHOOK_OFF = ("budget_webhook is false: no Azure budget stops the server, the budgets only send mails. A stop because of cost then "
               "depends on GitHub Actions alone")


def webhook_variables(values):
    """The values of a host file with budget_webhook as a bool: only a JSON false turns the webhook off."""
    return dict(values, budget_webhook=values["budget_webhook"] is not False) if "budget_webhook" in values else dict(values)


def host_variables(values, name, instance, entry):
    """The values of a host file as input of the host stack: a present always_on becomes the decision above.

    Terraform converts the string "true" to a bool, so the raw value could switch Azure's daily shutdown off on a host
    that the tools still treat as a daily-stop host.
    https://developer.hashicorp.com/terraform/language/expressions/types#type-conversion
    """
    values = webhook_variables(values)
    return dict(values, always_on=always_on_value(values, name, instance, entry)) if "always_on" in values else values


def load_host_variables(name):
    """host_variables at the trusted SHA. Every workflow that plans or applies the host stack starts here."""
    values = load("config/host-" + name + ".tfvars.json")
    return host_variables(values, name, instance(), target(name)) if "always_on" in values else webhook_variables(values)


# The sizes that this host can run on: AMD x64 with a SCSI disk controller and at least 8 GiB, without a local disk. The host
# schema and the vm_size validations of the host stack and the host module hold the same pattern.
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/basv2-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv5-series
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/memory-optimized/easv5-series
VM_SIZE = "^Standard_(B(2|4|8|16|32)as_v2|D(2|4|8|16|32|48|64|96)as_v5|E(2|4|8|16|20|32|48|64|96)as_v5)$"
VM_SIZE_FAMILIES = ("allowed are the families Basv2 (such as Standard_B4as_v2), Dasv5 (such as Standard_D4as_v5) and Easv5 "
                    "(such as Standard_E4as_v5)")


def vm_size_valid(value):
    return isinstance(value, str) and re.fullmatch(VM_SIZE, value) is not None


def base_size(values):
    """The size without a live VM or an input: vm_size, else the default of modules/host/main.tf for the selected apps."""
    size = values.get("vm_size")
    if size is None:
        apps = values.get("apps")
        return "Standard_B4as_v2" if apps is None or isinstance(apps, list) and len(set(map(str, apps))) == 2 else "Standard_B2as_v2"
    if not vm_size_valid(size):
        raise ConfigError("vm_size in the host file is not a size that this host can use: " + VM_SIZE_FAMILIES)
    return size


def allowed_sizes(values):
    """allowed_vm_sizes of the host file, or None when the file has no such list."""
    if "allowed_vm_sizes" not in values:
        return None
    allowed = values["allowed_vm_sizes"]
    if not isinstance(allowed, list) or not allowed or not all(map(vm_size_valid, allowed)):
        raise ConfigError("allowed_vm_sizes in the host file must be a list with at least one VM size: " + VM_SIZE_FAMILIES)
    return allowed


def wanted_size(values, live=None, requested=""):
    """(size, reason): the one decision about the VM size for every plan and apply of the host stack.

    values is the host file, live the size of the VM now or None without a VM, requested the vm_size input of a ph-deploy
    run. reason is one line for the run log, or "" when there is nothing to say.
    """
    base, allowed = base_size(values), allowed_sizes(values)
    if requested:
        if not vm_size_valid(requested):
            raise ConfigError("the input vm_size is not a size that this host can use: " + VM_SIZE_FAMILIES)
        if allowed is None or requested not in allowed:
            raise ConfigError("the input vm_size is not in allowed_vm_sizes of the host file on main")
        return requested, "VM size: " + requested + ", from the input vm_size of this run"
    if live is None:
        return base, ""
    # The same name in another spelling is not another size.
    kept = next((size for size in allowed or () if size.lower() == live.lower()), None)
    if kept is not None:
        return kept, "" if kept == base else (
            "VM size: " + kept + " is kept, because the server has it now and allowed_vm_sizes lists it; the configured size is " + base)
    if live.lower() == base.lower():
        return base, ""
    return base, "VM size: the server has " + live + (", which is not in allowed_vm_sizes" if allowed else "") + (
        "; ph-deploy changes it to the configured size " + base)


def sized_variables(values, vm, requested=""):
    """The host variables with the decided size, for a plan of a target whose VM is vm (azure.vm_show) or None.

    Without allowed_vm_sizes and without an input they stay as they are, and vm_size alone decides. allowed_vm_sizes is no
    Terraform variable. Like every other undeclared key of the host file, Terraform reports it with a warning only.
    https://developer.hashicorp.com/terraform/language/values/variables#undeclared-variables
    """
    if "allowed_vm_sizes" not in values and not requested:
        return values
    live = None if vm is None else vm.get("vm_size")
    if vm is not None and live is None:
        raise ConfigError("Azure did not return the size of the VM")
    return dict(values, vm_size=wanted_size(values, live, requested)[0])


PLACEHOLDER = re.compile(r"[<>]|0{8}-0{4}-0{4}-0{4}-0{12}|example|placeholder|change-?me|replace|todo", re.I)


def always_on_refusal(values, name):
    """Why an always_on host may not be planned or deployed, or None. values are the variables from host_variables.

    Without the daily shutdown, the Azure budget mails and the budget webhook are the only checks outside GitHub Actions.
    """
    if values.get("always_on") is not True:
        return None
    if values.get("budget_webhook") is False:
        return ("always_on needs the budget webhook: remove budget_webhook or always_on from config/host-" + name + ".tfvars.json. "
                "Only the webhook still stops this server when GitHub Actions does not run")
    email, application = values.get("operator_email"), values.get("alert_application")
    missing = [] if isinstance(email, str) and re.fullmatch(r"[^@\s<>]+@[^@\s<>]+", email) else ["operator_email"]
    for key in ("object_id", "identifier_uri", "monitor_application_id"):
        value = application.get(key) if isinstance(application, dict) else None
        if not isinstance(value, str) or not value.strip() or PLACEHOLDER.search(value):
            missing.append("alert_application." + key)
    return ("always_on needs " + ", ".join(missing) + " in config/host-" + name + ".tfvars.json: the Azure budget mails and the "
            "budget webhook still work when GitHub Actions does not run") if missing else None


def guid(value):
    if not isinstance(value, str):
        raise ConfigError("GUID required")
    try:
        if str(uuid.UUID(value)) != value.lower():
            raise ValueError()
    except ValueError:
        raise ConfigError("malformed GUID") from None
    return value.lower()


def host(name):
    value = target(name)
    sub = value.get("subscription_resource_id")
    rg, location = value.get("resource_group_name"), value.get("location")
    required = f" required in config/targets/{name}.json"
    if not isinstance(sub, str) or not re.fullmatch(r"/subscriptions/[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", sub):
        raise ConfigError("subscription_resource_id" + required)
    # Azure also allows parentheses. The kit refuses them in the VM ID, so refuse them here, before a VM exists.
    if not isinstance(rg, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,90}", rg) or rg.endswith("."):
        raise ConfigError("resource_group_name" + required + ": at most 90 letters, digits, hyphens, underscores and periods, "
                          "no parentheses, no period at the end")
    if not isinstance(location, str) or not re.fullmatch(r"[a-z][a-z0-9]+", location):
        raise ConfigError("location" + required)
    return {"subscription_id": guid(sub.split("/")[2]), "resource_group_name": rg, "location": location}


def client_id(name, identity, side):
    if side not in ("vault", "target") or identity not in IDENTITIES or (identity, side) == ("mint", "target"):
        raise ConfigError("identity side refused")
    if side == "vault" and identity in ("mint", "ops"):
        # While fencing, a destination decision logs mint and ops in with the destination trust's clients (P-B).
        value = instance()
        block = vault_move(value)
        if block is not None and block["state"] == "fencing" and _backups_vault(name)["side"] == "destination":
            return guid(block["destination"]["client_ids"][identity])
    try:
        return guid(target(name)["client_ids"][side][identity])
    except (KeyError, TypeError):
        raise ConfigError("missing client ID") from None
