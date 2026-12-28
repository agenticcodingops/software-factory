"""ph-teardown: park and destroy (WF-ph-teardown).

mode=probe-device only reads: it is the live probe that DEVICE_DELETE needs first
(issue 125). mode=park deletes the VM, its OS disk, NIC, public IP, NSG and network and keeps
the protected data disk, after a final backup when the host is initialized.
mode=destroy also deletes the data disk, only after a typed confirmation, a
fresh verified final backup, a zero-delete preparatory apply in a tree rendered
by the merged render-host.py, and a durable disk-unprotected marker. A first
install that stopped before the host held data has nothing to back up: destroy
removes it on the install journal's evidence instead (issue 133), also after the
join when the host itself proves that nobody ever used it (issue 159). Neither
mode writes configuration: the destroy emits the config/receipts manifest for
the operator to commit through review (P-C; workflow_policy rules d and i allow
no push job after a host job).

run_destroy_protocol(target, receipt, *, confirm, confirm_destroy) is the
public entry the ph-move decommission job calls (Decision 7): terraform.host_plan
accepts that job for the disk destroy path, and the protocol then reports its
status section and alerts under ph-move.yml with the same refusals and steps.

deploy.restore_power writes stop and backup records and takes a second backup,
so job.power is cleared right after deploy.prepare (6.6 step 8).

Interfaces and live assumptions:
https://developer.hashicorp.com/terraform/cli/commands/plan (-destroy, -out, -var-file)
https://developer.hashicorp.com/terraform/cli/commands/apply (saved plan)
https://developer.hashicorp.com/terraform/cli/commands/state/list
https://developer.hashicorp.com/terraform/internals/json-format (resource_changes actions)
https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle (prevent_destroy)
https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-list (--include mv: show has no --version-id)
https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-download (--version-id)
https://learn.microsoft.com/en-us/cli/azure/disk#az-disk-list
https://learn.microsoft.com/en-us/cli/azure/vm#az-vm-deallocate
https://tailscale.com/docs/features/access-control/device-management/how-to/remove (the Machines page)
https://docs.python.org/3/library/hashlib.html
https://docs.python.org/3/library/importlib.html#importing-a-source-file-directly
https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands (job summary)
"""

from datetime import timedelta
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

from . import alerts, config, context, deploy, ops, receipts, restore, runcmd, selfref, tailscale, terraform, timeguard
from . import vaultmove

WORKFLOW = "ph-teardown.yml"
PROBE = "probe-device"
MODES = ("park", "destroy", PROBE)
DESTROY_JOBS = (("ph-teardown.yml", "host", "production"), ("ph-move.yml", "decommission", "production"))
BACKUP_ID = restore.BACKUP_ID
DIGEST = restore.DIGEST
VERSION = restore.VERSION
BLOB = restore.BLOB
CHUNK = 1048576
FRESHNESS = timedelta(hours=24)
DATA_DISK = deploy.DATA_DISK
# The four count = var.parked ? 0 : 1 modules of modules/host/main.tf, under stacks/host's module "host".
# The NIC and the OS disk (delete_option Delete) live inside module.vm, the virtual network in module.network.
PARK_DELETES = ("module.host.module.vm[0].", "module.host.module.nsg[0].", "module.host.module.network[0].",
                "module.host.module.public_ip[0].")
VM_PREFIX, PUBLIC_IP_PREFIX = PARK_DELETES[0], PARK_DELETES[3]
# The rendered tree changes only a lifecycle meta-argument, a precondition and an output. The one resource whose
# planned value can still differ is the bootstrap record when a parked target has no step-3 receipt and its
# custom_data comes from the job-SHA render (modules/host/variables.tf terraform_data.invariants).
PREPARATORY_UPDATES = (terraform.INVARIANTS_ADDRESS,)
ALERTS = {"agent-unavailable": "agent-unavailable"}
TRUST_LINE = ("sf-bootstrap.sh trust --vault-subscription VAULT --target {t} --subscription TARGET --resource-group RG "
              "--location REGION --remove-target --role-home-target HOME --apply")
URGENT = ("URGENT: a destroy of {t} is in progress or was interrupted; its data disk may be unprotected; ordinary "
          "operations must not run until an approved ph-teardown re-applies protection or resumes the destroy")
NOTICE = "NOTICE URGENT: the data disk of {t} may be unprotected"
APPLYING = ("{notice}, or already deleted: the run was cancelled while Azure deleted the host. Look for the data disk {disk} "
            "in the Azure portal. If it is there, follow the notice. If it is gone, this is what is left: {gone}")
UNINITIALIZED = ("restore the latest backup to a fenced host with ph-restore, then run ph-teardown mode=destroy so it "
                 "takes a fresh final backup; for a first install that never finished see docs/operator/teardown.md")
LOG_POLLS, LOG_INTERVAL = 40, 30
LOG_UNPROVEN = ("Azure's Activity Log did not show within 20 minutes that only the workflows used the host; the VM is "
                "stopped and nothing was deleted; dispatch the destroy again")
# The Activity Log keeps 90 days and can lag behind an operation by some minutes (the bounds of move.py).
LOG_RETENTION, LOG_LAG = timedelta(days=89), timedelta(minutes=30)
DETACH_LAG = timedelta(minutes=2)  # between the logged deletion of a VM and the ownership time that Azure gives its data disk
STOPS = ("microsoft.compute/virtualmachines/deallocate/action", "microsoft.compute/virtualmachines/poweroff/action")
PARKED = ("a parked target needs the backup_receipt of its park's final backup, under 24 h; if its park stopped before the "
          "receipt was written, dispatch mode=park again first; otherwise restore it to a fenced host to make a fresh one")
RECEIPT_LOST = ("the VM is deleted and the data disk is retained, but the park receipt was not written; dispatch mode=park "
                "again after 30 minutes to complete it")
MACHINES = "Machines page of the Tailscale admin console (https://console.tailscale.com/admin/machines): "
MOVE_JOB = ("ph-move.yml", "decommission", "production")
# No workflow resumes a destroy once the data disk is gone: a re-run refuses (no VM and no park receipt, or no data
# disk in state), so the alert names the operator's steps instead (follow-up: a resume from the destroy-auth record).
DISK_GONE = ("destroy interrupted after the data disk was deleted; no workflow can resume it and no destroy receipt or "
             "manifest was written. Operator: remove the remaining host resources of {t}{device} by hand, "
             "then record the outcome for review with the authorization receipts/{t}/destroy-auth-{key}.json")
DEVICE_GONE = " (the tailnet device of its deleted VM is already gone)"
NO_RECEIPT = ("{t} is destroyed, but writing its destroy receipt failed or was cut off, and no later run can write it. The "
              "authorization is receipts/{t}/destroy-auth-{key}.json. Do not dispatch the destroy again: follow the lines below")


def _load_render():
    spec = importlib.util.spec_from_file_location("sf_render_host", Path(__file__).resolve().parents[1] / "render-host.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RENDER = _load_render()
TERRAFORM_SOURCE = Path(__file__).resolve().parents[2] / "terraform"


def now():
    return deploy.datetime.now(deploy.timezone.utc)


def sleep(seconds):
    time.sleep(seconds)


# Issue 83 P-U: the recorded device delete stays off until the operator runs live probe Q-F under the production
# Tailscale credential; a reviewed PR flips it. A module constant, not an instance setting, because it changes who
# deletes tailnet devices.
DEVICE_DELETE = False


def delete_device(target, vm_guid):
    """P-U seam: (outcome, DNS names that are gone). The outcome is None while DEVICE_DELETE is off (the operator
    deletes the device).

    Otherwise "deleted" or one fixed tailscale.REASONS value. It never raises: after the destroy apply an exception
    would reach protect() and its disk-gone branch.
    """
    if DEVICE_DELETE is not True:
        return None, ()
    try:
        outcome, deleted = tailscale.delete_recorded(target, vm_guid)
        return outcome, tuple(name for name in deleted if re.fullmatch(deploy.TAILNET_DNS_NAME, name))
    except Exception:
        return "helper-failed", ()


def device_name(target, vm_guid):
    """How the operator finds this VM's tailnet device: its recorded name and node ID. It never raises, like delete_device."""
    try:
        node = deploy.read_record(target, "tailnet-node-" + vm_guid + ".json")
        if (node["vm_id"] == vm_guid and re.fullmatch(deploy.TAILNET_NODE_ID, node["node_id"])
                and re.fullmatch(deploy.TAILNET_DNS_NAME, node["dns_name"])):
            return node["dns_name"] + " (node ID " + node["node_id"] + ")"
    except Exception:
        pass
    return "the offline machine of this host with tag:pcpilot, if there is one (its name was not recorded)"


class TeardownJob(deploy.Job):
    def __init__(self, target):
        super().__init__(target, WORKFLOW)
        self.alert_key = "teardown"
        self.backed_up = None  # (id, vmId) of the VM whose final backup this run took
        self.started = False

    def fail(self, exc):
        name = deploy.reason_of(exc)
        kind = ALERTS.get(name, "teardown-failed")
        prefix = "ph-teardown" if self.workflow == WORKFLOW else "ph-move phase=decommission"
        self.alert(kind, prefix + " stopped with " + name + "; see the run's job summary."
                   + (" The probe only reads: nothing was changed." if self.alert_key == PROBE else ""))
        self.line("refused: " + str(exc))


def guarded(job, body):
    """deploy.run_job, with any unexpected exception turned into a fixed named refusal."""
    def run(job):
        try:
            body(job)
        except (context.WorkflowError, runcmd.RunCommandTransportError, KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            # Arbitrary exceptions may carry request data; print a fixed reason.
            raise deploy.refused("unexpected-failure", "see the run log") from None
    deploy.run_job(job, run)


def resource_group(target):
    return config.host(target)["resource_group_name"]


def text_input(key):
    value = ops.event_input(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise deploy.refused("invalid-input", key)
    return value


def check_confirm(target, confirm):
    if not isinstance(confirm, str) or confirm != resource_group(target):
        raise deploy.refused("invalid-input", "confirm")


def prepare(job, vm):
    """deploy.prepare, then clear job.power at once so cleanup never runs restore_power (6.6 step 2)."""
    job.started = True
    try:
        deploy.prepare(job, vm)
    finally:
        initial, job.power = job.power, None
    if initial in ("deallocated", "stopped"):
        restore.wait_ready(job.target, sleep, "re-run the approved teardown")
    return initial


state_resources = deploy.state_resources


def disk_id(directory, target):
    """The data disk's resource ID from host state (6.7 step 4)."""
    try:
        state = json.loads(terraform.tf(directory, "show", "-json", target=target, identity="deploy"))
        matches = [r for r in state_resources(state) if r.get("address") == DATA_DISK]
        value = matches[0]["values"]["id"] if len(matches) == 1 else None
        if not isinstance(value, str) or not value.startswith("/subscriptions/"):
            raise ValueError()
        return value, state
    except (KeyError, TypeError, ValueError, AttributeError):
        raise context.WorkflowError("invalid-state", "data disk absent from host state") from None


def state_list(directory, target):
    return terraform.tf(directory, "state", "list", target=target, identity="deploy").splitlines()


def disks(target):
    host = config.host(target)
    values = deploy.azure.az("disk", "list", "--subscription", host["subscription_id"], "--resource-group",
                             host["resource_group_name"], target=target)
    if not isinstance(values, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in values):
        raise context.WorkflowError("invalid-state", "disk list")
    return [item["id"].lower() for item in values]  # Azure's list and Terraform state can differ in letter case


# ---------------------------------------------------------------- final backup (6.6 step 3)

def host_proof(job, vm):
    """('initialized', status) when the kit records a backup or restore; ('uninitialized', status) only when proved."""
    t = job.target
    status = runcmd.kit_status(t)
    state, _ = ops.host_state(status, runcmd.health(t), vm["id"], vm["timeCreated"])
    if ops.host_initialized(state):
        return "initialized", status
    if isinstance(status, dict) and {"last-backup", "last-op"} <= set(status):
        return "uninitialized", status
    if status is None:
        try:
            agent, _ = runcmd.agent(t, "status")
        except context.WorkflowError:
            agent = None
        if isinstance(agent, dict) and "current" in agent and agent["current"] is None:
            return "uninitialized", None
    raise deploy.refused("host-status-unavailable", "the kit's status is unreadable; nothing was planned or deleted")


def final_backup(job, vm):
    """backup.sh --reason final through the kit's own credential (decision 6); no retry (issue 56).

    Issue 159: when an earlier teardown stopped after its final backup, start_services starts nothing and the kit reads
    the stopped services again.
    """
    t = job.target
    run, attempt = job.stamp()
    op = run + "-" + attempt
    deploy.refresh_maintenance(job)
    deploy.start_services(job, vm)  # the kit backs up a whole running stack only
    try:
        result = deploy._run(t, "sf-backup-final", ["backup.sh", "--reason", "final", "--stop-operation-id", op,
                                                    "--target", t, "--vm-id", vm["id"]])
        record = (runcmd.kit_status(t) or {}).get("last-backup") if result.exit_code == 0 else None
        if not isinstance(record, dict):
            raise ValueError()
        fields = ("stop_operation_id", "success", "data_backup", "vm_id", "backup_id")
        if (record.get("stop_operation_id") != op or record.get("success") is not True or record.get("data_backup") is not True
                or record.get("vm_id") != vm["id"] or not isinstance(record.get("backup_id"), str)
                or not re.fullmatch(BACKUP_ID, record["backup_id"])):
            raise ValueError()
        job.backed_up = (vm["id"], vm["vmId"])
        receipt = deploy.read_record(t, record["backup_id"] + ".json")
        if any(receipt.get(field) != record[field] for field in fields):
            raise ValueError()
    except runcmd.RunCommandTransportError:
        raise
    except (context.WorkflowError, KeyError, TypeError, ValueError, AttributeError):
        raise deploy.refused("final-backup-failed", "nothing was deleted; dispatch ph-teardown again") from None
    job.line("final backup " + record["backup_id"] + " (stop operation " + op + ")")
    return receipt


def deallocate(job):
    deploy.azure.deallocate(job.target)
    if deploy.azure.power_state(job.target) != "deallocated":
        raise context.WorkflowError("stop-failed", "deallocation not confirmed")


def after_failure(job):
    """6.6 step 8: after a final backup, deallocate without another backup; before it, leave power as is."""
    if job.backed_up:
        try:
            vm = deploy.azure.vm_show(job.target)
            if vm is not None and (vm["id"], vm["vmId"]) != job.backed_up:
                job.line("power left as is: this VM is not the one of the final backup")
            elif vm is not None and deploy.azure.power_state(job.target) != "deallocated":
                deallocate(job)
                job.line("deallocated after the final backup; no further backup")
        except Exception:
            job.line("deallocation after the final backup failed; " + deploy.later_stop(job.target))
    elif job.started:
        job.line("power left as is; " + deploy.later_stop(job.target))


# ---------------------------------------------------------------- custom_data (6.6 step 4)

def custom_data_bytes(target, vm_guid, directory, variables, state):
    if vm_guid is not None:
        receipt = deploy.step3_receipt(target, vm_guid)
        if receipt is not None:
            return receipt["custom_data"], "step-3 receipt"
    try:
        # The bytes the last host apply stored (a rebuilt VM has no step-3 receipt); reusing them keeps the
        # unconditional invariants resource unchanged, which inspect_park requires.
        return terraform.stored_custom_data(state, vm_required=False), "host invariants"
    except context.WorkflowError:
        if any(terraform._vm_resource(resource) for resource in state_resources(state)):
            # A render would be a guess about a VM that exists.
            raise deploy.refused("park-custom-data-unavailable", "no step-3 receipt, and host state does not hold this VM's custom_data") from None
    try:
        # Private helper: the job-SHA render (recorded deviation).
        return terraform._speculative_render(directory, dict(variables), target=target, identity="deploy", side="target"), "job-SHA render"
    except context.WorkflowError:
        raise deploy.refused("park-custom-data-unavailable", "no step-3 receipt, host invariants or render") from None


# ---------------------------------------------------------------- plan inspection

def changes(data):
    for entry in data.get("resource_changes", []):
        actions = entry.get("change", {}).get("actions")
        address = entry.get("address")
        if not isinstance(actions, list) or not isinstance(address, str):
            raise ValueError()
        yield address, actions, entry


def inspect_park(data, recorded=None):
    """{address: resource ID} of what the park plan deletes.

    recorded: the same map from the pending record of an interrupted park. The plan that finishes it may delete less, never
    anything else.
    """
    try:
        deletes, disk = {}, None
        for address, actions, entry in changes(data):
            if address == DATA_DISK:
                disk = actions
            if "create" in actions:
                raise ValueError()
            if actions in (["no-op"], ["read"]):
                continue
            if actions != ["delete"] or not address.startswith(PARK_DELETES):
                raise ValueError()
            deletes[address] = (entry["change"].get("before") or {}).get("id")
        if disk != ["no-op"]:
            raise ValueError()
        if recorded is None:
            if terraform.VM_ADDRESS not in deletes or not any(a.startswith(PUBLIC_IP_PREFIX) for a in deletes):
                raise ValueError()
        elif not deletes.items() <= recorded.items():
            raise ValueError()
        return deletes
    except (ValueError, AttributeError, TypeError):
        if recorded is not None:
            raise deploy.refused("park-plan-unexpected", "the plan must delete only what the interrupted park planned to delete; "
                                 "nothing was deleted") from None
        raise deploy.refused("park-plan-unexpected", "the park plan must delete only the VM, OS disk, NIC, public IP, NSG and network") from None


def inspect_preparatory(data):
    try:
        for address, actions, _ in changes(data):
            if "delete" in actions or "create" in actions:
                raise ValueError()
            if actions in (["no-op"], ["read"]):
                continue
            if actions != ["update"] or address not in PREPARATORY_UPDATES:
                raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise deploy.refused("preparatory-plan-deletes", "the preparatory plan must change no protected resource") from None


def inspect_destroy(data, disk):
    try:
        found = False
        for address, actions, entry in changes(data):
            if actions == ["read"]:
                continue
            if actions != ["delete"]:
                raise ValueError()
            if address == DATA_DISK:
                found = (entry["change"].get("before") or {}).get("id") == disk
        if not found:
            raise ValueError()
    except (ValueError, AttributeError, TypeError, KeyError):
        raise deploy.refused("destroy-plan-unexpected", "the destroy plan must only delete, including the authorized data disk") from None


# ---------------------------------------------------------------- park (6.6)

def check_parked(directory, target, disk):
    """After the park apply, and again on a retry: only the data disk is left, in state and in the resource group."""
    addresses = state_list(directory, target)
    if any(address.startswith(PARK_DELETES) for address in addresses) or DATA_DISK not in addresses:
        raise context.WorkflowError("invalid-state", "park state unexpected")
    if disks(target) != [disk.lower()]:
        raise context.WorkflowError("invalid-state", "the resource group must hold only the data disk")


def write_park(job, record, empty, **source):
    """The park receipt; record names the parked VM and its final backup, or None when it has none."""
    run, attempt = job.stamp()
    deploy.write_record(job.target, "park", run + "-" + attempt, dict(
        target=job.target, vm_id=record["vm_id"], vm_guid=record["vm_guid"], backup_id=record["backup_id"],
        **({} if record["backup_id"] else {"empty_disk": empty}), run_id=run, attempt=attempt, sha=job.sha,
        parked_at=now().isoformat(), **source), create_only=True)


def unproven_park(target, pending, disk):
    """Why the pending park record does not prove that nothing used the data disk since, else None.

    The record was written after the VM was stopped, so any later write needs a start or a new VM (a ph-restore rebuild
    writes no receipt). The Activity Log shows both, some minutes late, and Azure's ownership time shows at once when the
    disk was last attached, detached, started or stopped: once that is older than the lag, the log covers it.
    The log is this resource group's only. A VM of another group that attached the disk shows only in the ownership time.
    So that time must belong to the logged deletion of the parked VM itself, not just be old.
    """
    try:
        since, end = timeguard.instant(pending["recorded_at"]), now()
        if (pending.get("target") != target or pending["disk"].lower() != disk.lower()
                or not all(isinstance(pending.get(key), str) and pending[key] for key in ("vm_id", "vm_guid"))
                or pending["backup_id"] is not None and not re.fullmatch(BACKUP_ID, pending["backup_id"])
                or type(pending["never_used"]) is not bool or not timedelta(0) <= end - since < LOG_RETENTION):
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        return "the pending park record is malformed, for another disk or older than Azure's Activity Log"
    try:
        host = config.host(target)
        events = deploy.azure.activity_log(host["subscription_id"], host["resource_group_name"], since, end)
        fields = [deploy.azure._event_fields(event) for event in events]
        # Read after the log: a disk that is attached in between shows a newer time.
        (owned,) = [owned for name, owned in deploy.data_disks(target).values() if name.lower() == disk.lower()]
        changed = timeguard.instant(owned)
    except (context.WorkflowError, config.ConfigError, KeyError, TypeError, ValueError):
        return "Azure's Activity Log or the disk's ownership time cannot be read; dispatch mode=park again"
    # Any status counts: a VM whose creation failed may still have run.
    if any(operation.startswith("microsoft.compute/virtualmachines/") and operation not in STOPS and not operation.endswith("/delete")
           for operation, *_ in fields):
        return "a VM was created, started or changed in the resource group after the park stopped the old one"
    if end - changed < LOG_LAG:
        return "the disk was in use less than 30 minutes ago, and Azure's Activity Log can be late; dispatch mode=park again after 30 minutes"
    deleted = [timestamp for operation, status, _, resource, timestamp, _ in fields
               if operation == "microsoft.compute/virtualmachines/delete" and status == "succeeded" and resource == pending["vm_id"].lower()]
    if not deleted:
        return "Azure's Activity Log does not show the deletion of the parked VM; dispatch mode=park again after 30 minutes"
    if changed - max(deleted) > DETACH_LAG:
        return "the disk was attached or detached after the park deleted the VM"
    return None


def unfinished_park(target, names):
    """The newest pending park record when its VM has no park receipt, else None."""
    pending = newest_record(target, names, "park-pending", "recorded_at")
    if pending is None or any(deploy.read_record(target, name).get("vm_guid") == pending.get("vm_guid") for name in names
                              if re.fullmatch(r"park-[0-9]+-[0-9]+\.json", name)):
        return None
    return pending


def complete_park(job, disk):
    """Issue 90: write the receipt of a park that stopped after its apply, from its pending record and Azure's evidence."""
    t = job.target
    pending = unfinished_park(t, deploy.record_names(t))
    if pending is None:
        return
    reason = unproven_park(t, pending, disk)
    if reason is not None:
        raise deploy.refused("park-receipt-incomplete", "the last park wrote no receipt, and none can be made now: " + reason)
    write_park(job, pending, untouched_disk(job, disk) if pending["never_used"] else None,
               pending=str(pending.get("run_id")) + "-" + str(pending.get("attempt")))
    job.line("park receipt completed from the record of the interrupted park: "
             + ("final backup " + pending["backup_id"] if pending["backup_id"] else "no final backup"))


def finish_park(job, directory, disk, state):
    """Issue 196: delete the rest of a park that stopped after Azure deleted the VM.

    Only the pending record of that park allows it. Any other leftover stays, and check_parked then refuses. This writes no
    pending record of its own: if it is interrupted too, the first record still names everything that is left.
    """
    t = job.target
    if not any(address.startswith(PARK_DELETES) for address in state_list(directory, t)):
        return
    pending = unfinished_park(t, deploy.record_names(t))
    if pending is None or disks(t) != [disk.lower()]:
        return
    reason = unproven_park(t, pending, disk)
    if reason is not None:
        raise deploy.refused("park-receipt-incomplete", "the last park did not finish, and this run deleted nothing: " + reason)
    variables = config.load_host_variables(t)
    data, source = custom_data_bytes(t, pending["vm_guid"], directory, variables, state)
    job.line("park custom_data: " + source)
    # Without override_replace, plan-guard also refuses to delete a VM: Azure has none, so the plan must not have one.
    saved = terraform.host_plan(t, env="production", apply=True, override_replace=False, working_dir=directory,
                                variables=dict(variables, parked=True), custom_data=data)
    try:
        deletes = inspect_park(saved.data, pending.get("deletes") or {})
        # Also without deletes: a run that was cut off can leave deleted resources in the state, and the apply removes them.
        terraform.tf(directory, "apply", "-input=false", str(saved.path), target=t, identity="deploy")
    finally:
        saved.close()
    job.line("interrupted park finished: " + str(len(deletes)) + " deletes")


def park(job):
    t = job.target
    run, attempt = job.stamp()
    vm = deploy.azure.vm_show(t)
    if vm is None:
        job.line("already parked: no VM")
        with deploy.host_stack(t) as directory:
            disk, state = disk_id(directory, t)
            finish_park(job, directory, disk, state)
            check_parked(directory, t, disk)
        job.line("the data disk is retained and protected")
        complete_park(job, disk)
        return
    try:
        _park(job, vm, run, attempt)
    except Exception:
        after_failure(job)
        raise


def same_vm(target, vm):
    live = deploy.azure.vm_show(target)
    if live is None or live["id"] != vm["id"] or live["vmId"] != vm["vmId"]:
        raise context.WorkflowError("invalid-state", "VM identity changed")


def _park(job, vm, run, attempt):
    t = job.target
    prepare(job, vm)
    proof, status = host_proof(job, vm)
    backup = empty = None
    unused = False
    if proof == "initialized":
        backup = final_backup(job, vm)
    else:
        job.line("final backup skipped: host uninitialized")
        unused = never_used(t, vm, status)
        if unused and status is None:
            since = now()
            deallocate(job)
            job.started = False
            unused = log_shows_stop(job, vm, since)
        if not unused:
            job.line("the host may hold data: the parked disk is not recorded as empty")
    variables = config.load_host_variables(t)
    with deploy.host_stack(t) as directory:
        disk, state = disk_id(directory, t)
        data, source = custom_data_bytes(t, vm["vmId"], directory, variables, state)
        job.line("park custom_data: " + source)
        if job.started:
            # From here on a write to the data disk needs a start, which the Activity Log shows (unproven_park).
            same_vm(t, vm)
            deallocate(job)
            job.started = False
            job.line("deallocated before the park")
        # Rule 18: the VM identity and the maintenance deadline are re-checked immediately before the plan.
        same_vm(t, vm)
        deploy.refresh_maintenance(job)
        saved = terraform.host_plan(t, env="production", apply=True, override_replace=True, working_dir=directory,
                                    variables=dict(variables, parked=True), custom_data=data)
        try:
            deletes = inspect_park(saved.data)
            record = dict(target=t, vm_id=vm["id"], vm_guid=vm["vmId"], backup_id=backup["backup_id"] if backup else None,
                          never_used=unused, disk=disk, deletes=deletes, run_id=run, attempt=attempt, sha=job.sha,
                          recorded_at=now().isoformat())
            try:
                deploy.write_record(t, "park-pending", run + "-" + attempt, record, create_only=True)
            except Exception:
                raise deploy.refused("park-record-failed", "nothing was deleted; dispatch mode=park again") from None
            terraform.tf(directory, "apply", "-input=false", str(saved.path), target=t, identity="deploy")
        finally:
            saved.close()
        job.line("park plan applied: " + str(len(deletes)) + " deletes")
        if deploy.azure.vm_show(t) is not None:
            raise context.WorkflowError("invalid-state", "VM still present after park")
        check_parked(directory, t, disk)
        if unused:
            empty = untouched_disk(job, disk)
    # P-M: the VM is gone, so no maintenance tag remains to lapse.
    job.maintenance, job.vm = False, None
    job.backed_up = None
    try:
        write_park(job, record, empty)
    except Exception:
        raise deploy.refused("park-receipt-failed", RECEIPT_LOST) from None
    blob = backup["blob"] if backup and isinstance(backup.get("blob"), str) and re.fullmatch(BLOB, backup["blob"]) else "<blob>"
    job.line("parked: " + t + "; the data disk is retained and protected; restore with ph-restore phase=rebuild target=" + t
             + ", then phase=restore target=" + t + " blob=" + blob)


# ---------------------------------------------------------------- destroy (6.7)

def check_kit_receipt(target, value, vm_id, at):
    try:
        completed = timeguard.instant(value["completed_at"])
        size = value["size"]
        ok = (value.get("success") is True and value.get("data_backup") is True and value.get("reason") == "final"
              and isinstance(value.get("stop_operation_id"), str) and value["stop_operation_id"]
              and value.get("target") == target and value.get("vm_id") == vm_id
              and timedelta(0) <= at - completed <= FRESHNESS
              and isinstance(value.get("blob"), str) and re.fullmatch(BLOB, value["blob"])
              and isinstance(value.get("version"), str) and re.fullmatch(VERSION, value["version"])
              and type(size) is int and size > 0
              and isinstance(value.get("sha256"), str) and re.fullmatch(DIGEST, value["sha256"])
              and isinstance(value.get("recipient_fp"), str) and re.fullmatch(DIGEST, value["recipient_fp"])
              and isinstance(value.get("backup_id"), str) and re.fullmatch(BACKUP_ID, value["backup_id"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        ok = False
    if not ok:
        raise deploy.refused("backup-receipt-invalid", "the final backup receipt is incomplete, stale or for another VM")
    return completed


def newest_record(target, names, kind, field):
    records = [deploy.read_record(target, name) for name in names if re.fullmatch(kind + r"-[0-9]+-[0-9]+\.json", name)]
    try:
        return max(records, key=lambda item: timeguard.instant(item[field])) if records else None
    except (KeyError, TypeError, ValueError):
        raise deploy.refused("backup-receipt-invalid", "a " + kind + " receipt is malformed") from None


def newest_park(target):
    return newest_record(target, deploy.record_names(target), "park", "parked_at")


def check_expected(expected_vm, vm_id, vm_guid):
    """ph-move decommission: the VM must be the fenced instance; a VM rebuilt under the same name keeps its ID only."""
    if expected_vm is not None and (vm_id, vm_guid) != tuple(expected_vm):
        raise deploy.refused("vm-identity-changed", "the VM is not the instance the move fenced; nothing was changed")


# Records of the kit on the data disk. Each one means that data was, or may have been, written: the kit journals a
# restore before its first change, so one that failed or was cut off counts too.
HOST_RECORDS = ("last-op", "last-backup", "service-op", "last-restore", "join-started")


def never_used(target, vm, status, *, joining=False, joined=False):
    """The host proves that nobody restored, started or joined it, also by hand; a missing key proves nothing.

    joining, joined: the receipts say that the install went on to the join, or completed it (issue 159). The host's own
    join record is then expected, and after a completed join its absence means that this is not the disk of that install.
    Such a host must answer: people reach it over the tailnet, which the Activity Log does not show.
    docker-volumes covers a stack that was started without a record: all application data is in Docker volumes.
    Without a kit to ask (status None) the Activity Log must prove it: the caller then stops the VM and also needs
    log_shows_stop, because the log read here may be some minutes old.
    """
    if status is None:
        return not joining and clean_log(target, vm) is not None
    if joined and not isinstance(status.get("join-started"), dict):
        return False
    return (all(name in status and (status[name] is None or joining and name == "join-started") for name in HOST_RECORDS)
            and status.get("docker-volumes") is False)


def clean_log(target, vm):
    """The Activity Log since the VM's creation, or None unless it shows no command or change by a person on the VM
    (serial console too).

    The restore identity counts as a person here: it can import a backup and writes no receipt. An unreadable log, or
    one that no longer holds the creation (Azure keeps 90 days), proves nothing.
    """
    try:
        host = config.host(target)
        workflows = {identity: config.client_id(target, identity, "target") for identity in ("deploy", "ops")}
        events = deploy.azure.activity_log(host["subscription_id"], host["resource_group_name"],
                                           timeguard.instant(vm["timeCreated"]) - timedelta(minutes=5), now())
        # op "rebuild" accepts Run Commands of the ops identity, which never starts or restores the stack.
        clean, _ = deploy.azure.provenance(events, vm, dict(workflows, restore=workflows["ops"]), "rebuild")
        return events if clean else None
    except (context.WorkflowError, config.ConfigError, KeyError, TypeError, ValueError):
        return None


def log_shows_stop(job, vm, since):
    """Wait until the Activity Log holds this run's stop of the VM and is still clean; False when it never does.

    Azure publishes events some minutes late. Nothing runs on a stopped VM, so a log that holds the stop also holds
    what was done before it. That Azure publishes in order is an assumption, so fresh() reads the log again.
    """
    job.line("deallocated; waiting up to 20 minutes for Azure's Activity Log to show it")
    deploy_id = config.client_id(job.target, "deploy", "target")
    for attempt in range(LOG_POLLS):
        events = clean_log(job.target, vm)
        if events is None:
            return False
        for event in events:
            operation, status, _, resource, timestamp, caller = deploy.azure._event_fields(event)
            if (operation == "microsoft.compute/virtualmachines/deallocate/action" and status == "succeeded"
                    and resource == vm["id"].lower() and caller == deploy_id and timestamp >= since):
                return True
        if attempt < LOG_POLLS - 1:
            sleep(LOG_INTERVAL)
    return False


def uninitialized_proof(target, vm_id, guid, names, unique, disk, owned_at=None, *, joining=False, join_started=False):
    prefix = "install-phase-" + guid + "-"
    return dict(target=target, vm_id=vm_id, vm_guid=guid, verified=True, writers_stopped=True, checked_at=now().isoformat(),
                data_disk=disk, data_disk_unique_id=unique, data_disk_owned_at=owned_at,
                join_receipt=joining, join_started=join_started,
                install_phases=[phase for phase in deploy.PHASES if prefix + phase + ".json" in names])


def untouched_disk(job, disk):
    """Park without a backup: the disk's identity and ownership time now that the VM is gone, else None.

    A later rebuild attaches the disk and so changes the time, even though that job can write no receipt.
    """
    try:
        found = [(unique, owned) for unique, (name, owned) in deploy.data_disks(job.target).items()
                 if name.lower() == disk.lower() and owned]
    except context.WorkflowError:
        found = []
    if len(found) != 1:
        job.line("parked disk not recorded as empty; a destroy will need a final backup")
        return None
    return {"unique_id": found[0][0], "owned_at": found[0][1], "never_used": True}


def no_data_receipts(target, guid, names, joining):
    """deploy.never_held_data, where the join receipts of this VM are allowed only when its host answers for them."""
    return deploy.never_held_data(target, names, deploy.removed_after_join(target, names) - {guid} | ({guid} if joining else set()))


def fresh_install(target, guid, names, joining=False):
    """The uniqueId of the empty data disk that a first install created together with this VM, else None.

    A resumed install did not create the disk and records None. Rebuilt, restored and moved VMs have no step-3 receipt.
    """
    short = "install-" + guid + ".json"
    if short not in names or not no_data_receipts(target, guid, names, joining):
        return None
    return deploy.read_record(target, short).get("new_data_disk") or None


def live_uninitialized(target, vm, proof, status):
    """Issue 133: the proof that this VM is a first install that never held data, else None.

    The host must also prove that it was never used. Only a host whose agent was never pinned may be silent: no
    workflow has run the kit on it, and the Activity Log must show that no person did.
    Issue 159: an install that went on to the join qualifies too, when its receipts are complete and the host agrees.
    """
    names, guid = deploy.record_names(target), vm["vmId"]
    receipt = "install-joining-" + guid + ".json"
    joining = receipt in names
    if joining and deploy.read_record(target, receipt).get("vm_guid") != guid:
        return None
    unique = None if "sf-approved-sha" in vm["tags"] else fresh_install(target, guid, names, joining)
    disk, _ = deploy.data_disks(target).get(unique, (None, None))
    if unique is None or disk is None:
        return None
    value = uninitialized_proof(target, vm["id"], guid, names, unique, disk, joining=joining,
                                join_started=(status or {}).get("join-started") is not None)
    if joining and "delivered" not in value["install_phases"]:
        return None  # ph-deploy records the delivery before every join
    if proof is None and (value["install_phases"] or "sf-delivery-recipient" in vm["tags"]):
        return None
    if status is None:
        value["activity_log_since"] = vm["timeCreated"]
    return value if never_used(target, vm, status, joining=joining, joined="joined" in value["install_phases"]) else None


def parked_uninitialized(target):
    """The same proof for a parked host: its park recorded the empty disk, and nothing has attached the disk since.

    A park by v0.9.0 checked less and recorded no never_used, so it proves nothing.
    A destroy that was interrupted after it deleted the VM leaves no such record, so it is finished by hand.
    """
    park, names = newest_park(target), deploy.record_names(target)
    empty = (park or {}).get("empty_disk")
    if (not isinstance(empty, dict) or park.get("target") != target or park.get("backup_id", "") is not None
            or not isinstance(park.get("vm_id"), str) or not isinstance(park.get("vm_guid"), str) or not empty.get("owned_at")
            or empty.get("never_used") is not True):
        return None
    unique = fresh_install(target, park["vm_guid"], names)
    disk, owned_at = deploy.data_disks(target).get(unique, (None, None))
    if unique is None or disk is None or (unique, owned_at) != (empty.get("unique_id"), empty["owned_at"]):
        return None
    return uninitialized_proof(target, park["vm_id"], park["vm_guid"], names, unique, disk, owned_at)


def evidence(job, receipt, expected_vm=None):
    """6.7 step 2: the final backup and the writers-stopped evidence.

    Returns (kit receipt, vm, vm_id, vm_guid, None), or (None, vm, vm_id, vm_guid, proof) for a host that never held data.
    """
    t = job.target
    vm = deploy.azure.vm_show(t)
    if vm is not None:
        check_expected(expected_vm, vm.get("id"), vm.get("vmId"))
        if receipt is not None:
            raise deploy.refused("backup-receipt-invalid", "a live VM takes its own final backup")
        proof, status, unready = None, None, None
        try:
            prepare(job, vm)
        except runcmd.RunCommandTransportError as exc:
            unready = exc
        except context.WorkflowError as exc:
            if deploy.reason_of(exc) not in ("retry-later", "agent-unavailable"):
                raise
            unready = exc
        if unready is None:
            try:
                proof, status = host_proof(job, vm)
            except runcmd.RunCommandTransportError as exc:
                unready = exc
            except context.WorkflowError as exc:
                if deploy.reason_of(exc) != "host-status-unavailable":
                    raise
        if proof != "initialized":
            never = live_uninitialized(t, vm, proof, status) if expected_vm is None else None
            if never is None:
                raise unready or deploy.refused("backup-receipt-required", UNINITIALIZED)
            if never["join_started"]:
                # People can reach this host: record its device while it answers, then ask it again just before the stop.
                deploy.record_rebuilt_node(job, vm["vmId"])
                never = live_uninitialized(t, vm, proof, runcmd.kit_status(t))
                if never is None:
                    raise deploy.refused("backup-receipt-required", UNINITIALIZED)
            since = now()
            deallocate(job)
            job.started = False
            if status is None and not log_shows_stop(job, vm, since):
                raise deploy.refused("backup-receipt-required", LOG_UNPROVEN)
            job.line("deallocated; no final backup: the first install stopped " + (
                "after the join, and its applications were never started" if never["join_started"] else "before the join"))
            return None, vm, vm["id"], vm["vmId"], never
        kit = final_backup(job, vm)
        # backup.sh --reason final leaves the writers stopped; deallocation keeps anything from restarting them.
        deallocate(job)
        job.started = False
        job.line("deallocated after the final backup")
        run, attempt = job.stamp()
        try:
            if kit.get("stop_operation_id") != run + "-" + attempt or timeguard.instant(kit["completed_at"]) < timeguard.instant(vm["timeCreated"]):
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise deploy.refused("backup-receipt-invalid", "the final backup is not this run's") from None
        return kit, vm, vm["id"], vm["vmId"], None
    if receipt is None:
        never = parked_uninitialized(t) if expected_vm is None else None
        if never is None:
            raise deploy.refused("backup-receipt-required", PARKED)
        job.line("no final backup: the first install stopped before the join")
        return None, None, never["vm_id"], never["vm_guid"], never
    park_receipt = newest_park(t)
    if expected_vm is not None:
        check_expected(expected_vm, *((park_receipt.get("vm_id"), park_receipt.get("vm_guid")) if park_receipt else (None, None)))
    try:
        if (park_receipt is None or park_receipt.get("target") != t or park_receipt.get("backup_id") is None
                or park_receipt["backup_id"] != receipt
                # The receipt of a later park was lost: this one is about an older VM, and its backup misses the data since.
                or unfinished_park(t, deploy.record_names(t)) is not None):
            raise ValueError()
        kit = deploy.read_record(t, receipt + ".json")
        if timeguard.instant(kit["completed_at"]) > timeguard.instant(park_receipt["parked_at"]):
            raise ValueError()
    except (context.WorkflowError, KeyError, TypeError, ValueError):
        raise deploy.refused("backup-receipt-invalid", "backup_receipt must be the newest park's final backup; if that park "
                             "stopped before its receipt was written, dispatch mode=park again first") from None
    # The VM being gone since that park is the writers-stopped evidence.
    return kit, None, park_receipt.get("vm_id"), park_receipt.get("vm_guid"), None


def blob_sha256(target, blob, version):
    """Download that exact version to RUNNER_TEMP and hash it in 1 MiB chunks; the file is always removed."""
    directory = tempfile.mkdtemp(prefix="sf-teardown-", dir=os.environ["RUNNER_TEMP"])
    try:
        path = Path(directory) / "backup.age"
        deploy.azure.az("storage", "blob", "download", "--account-name", ops.account(target), "--container-name", "backups",
                        "--name", blob, "--version-id", version, "--file", str(path), "--auth-mode", "login",
                        target=target, side="vault", identity="mint", timeout=3600)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(CHUNK), b""):
                digest.update(chunk)
        return digest.hexdigest()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def stored_backup(target, kit):
    """(blob, version) of the final backup in the vault that this job reads.

    A vault switch copies each archive to a new name, and the copy has its own version: the committed migration map has
    the name, and the committed receipt of the copy has the version and the hash, which must be the kit receipt's.
    """
    mapping = receipts.migration_map(target)
    if mapping is None or kit["blob"] not in mapping:
        return kit["blob"], kit["version"]
    blob = receipts.resolve(kit["blob"], mapping)
    (copy,) = [value for value in config.load(vaultmove.RECEIPT_PATH)["blobs"].values()
               if isinstance(value, dict) and value.get("name") == blob]
    if copy["sha256"] != kit["sha256"] or not isinstance(copy["version"], str) or not re.fullmatch(VERSION, copy["version"]):
        raise ValueError()
    return blob, copy["version"]


def verify_blob(target, kit):
    """6.7 step 3: the exact version's size, recipient and ciphertext hash (azure.blob_properties has no version).

    Returns the blob and the version that were verified.
    """
    try:
        blob, version = stored_backup(target, kit)
        listed = deploy.azure.az("storage", "blob", "list", "--account-name", ops.account(target), "--container-name", "backups",
                                 "--prefix", blob, "--include", "mv", "--num-results", "*", "--auth-mode", "login",
                                 target=target, side="vault", identity="mint")
        (value,) = [item for item in listed if item["name"] == blob and item["versionId"] == version]
        if (value["properties"]["contentLength"] != kit["size"] or value["metadata"]["recipient_fp"] != kit["recipient_fp"]
                or blob_sha256(target, blob, version) != kit["sha256"]):
            raise ValueError()
    except (context.WorkflowError, KeyError, TypeError, ValueError, AttributeError, OSError):
        raise deploy.refused("backup-hash-mismatch", "the backup version does not match its receipt") from None
    return blob, version


def fresh(target, kit, disk, authorization):
    """Rule 18, before each apply: the backup is still fresh, or the target still shows no data on the same new disk."""
    if kit is None:
        proof = authorization["uninitialized"]
        live, owned_at = deploy.data_disks(target).get(proof["data_disk_unique_id"], (None, None))
        since = proof.get("activity_log_since")
        if (live is None or live.lower() != disk.lower()
                or proof["data_disk_owned_at"] is not None and owned_at != proof["data_disk_owned_at"]
                # No ownership time: the VM exists, and the proof holds only while it stays stopped.
                or proof["data_disk_owned_at"] is None and deploy.azure.power_state(target) != "deallocated"
                or not no_data_receipts(target, proof["vm_guid"], deploy.record_names(target), proof["join_receipt"])
                or since is not None and clean_log(target, {"id": proof["vm_id"], "timeCreated": since}) is None):
            raise deploy.refused("backup-receipt-required", UNINITIALIZED)
        return
    if not timedelta(0) <= now() - timeguard.instant(kit["completed_at"]) <= FRESHNESS:
        raise deploy.refused("backup-receipt-invalid", "the final backup is older than 24 h")


def run_destroy_protocol(target, receipt, *, confirm, confirm_destroy, expected_vm=None):
    """Public destroy entry (Decision 7); it never reads dispatch inputs.

    Under the ph-move decommission job the status section and alerts name ph-move.yml; destroy() still checks the job.
    expected_vm, (vm_id, vm_guid) of the fenced VM, refuses vm-identity-changed before any backup or deallocation when
    the live VM, or the newest park receipt's VM, is another instance. ph-teardown passes None.
    """
    job = TeardownJob(target)
    try:
        if context.job() == MOVE_JOB:
            job.workflow = MOVE_JOB[0]
    except Exception:
        pass  # destroy() refuses an unverified job inside the guarded run
    guarded(job, lambda job: destroy(job, receipt, confirm=confirm, confirm_destroy=confirm_destroy, expected_vm=expected_vm))


def destroy(job, receipt, *, confirm, confirm_destroy, expected_vm=None):
    t = job.target
    if context.job() not in DESTROY_JOBS:
        raise context.WorkflowError("invalid-request", "teardown job")
    check_confirm(t, confirm)
    # Step 1: exact, no stripping, no case folding.
    if not isinstance(confirm_destroy, str) or confirm_destroy != "DESTROY " + t:
        raise deploy.refused("invalid-input", "confirm_destroy")
    context.require_host(t)
    if receipt is not None and (not isinstance(receipt, str) or not re.fullmatch(BACKUP_ID, receipt)):
        raise deploy.refused("invalid-input", "backup_receipt")
    if job.sha is None:
        job.sha = selfref.verify()["workflow_sha"]
    try:
        _destroy(job, receipt, confirm_destroy, expected_vm)
    except Exception:
        after_failure(job)
        raise


def _destroy(job, receipt, confirm_destroy, expected_vm=None):
    t = job.target
    run, attempt = job.stamp()
    key = run + "-" + attempt
    # Step 2.
    kit, vm, vm_id, guid, never = evidence(job, receipt, expected_vm)
    # Step 3.
    if kit is not None:
        check_kit_receipt(t, kit, vm_id, now())
        blob, version = verify_blob(t, kit)
    job.backed_up = None  # the VM is deallocated or absent; no failure path deallocates again
    # Step 4.
    authorization = {"target": t, "run_id": run, "environment": "production", "approved": context.job()[2] == "production",
                     "confirm_destroy": confirm_destroy}
    if kit is None:
        authorization["uninitialized"] = never
        basis = "the host never held data (install phases: " + (", ".join(never["install_phases"]) or "none") + ")"
    else:
        authorization["backup"] = {
            "vm_id": kit["vm_id"], "blob": blob, "version": version, "ciphertext_sha256": kit["sha256"],
            "recipient_fp": kit["recipient_fp"], "size": kit["size"], "target": t, "verified": True,
            "successful": True, "reason": "final", "writers_stopped": True, "completed_at": kit["completed_at"]}
        basis = "verified backup " + kit["backup_id"] + " " + blob + " version " + version
    try:
        RENDER.authorize(authorization, t, run)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise deploy.refused("backup-receipt-invalid", "render-host refused the authorization") from None
    variables = config.load_host_variables(t)
    if vm is not None:
        variables = deploy.sized(variables, vm)  # the preparatory apply keeps this VM until the destroy
    with deploy.host_stack(t) as directory:
        disk, state = disk_id(directory, t)
        data, source = custom_data_bytes(t, guid, directory, variables, state)
    deploy.write_record(t, "destroy-auth", key, authorization, create_only=True)
    job.line("destroy authorized: " + t + "; data disk " + disk + "; " + basis + "; custom_data from " + source)
    device = None if kit is None and not never["join_started"] else device_name(t, guid)  # read before the marker opens
    # Step 5: the durable marker exists before any Terraform call of step 6.
    try:
        alerts.open_or_update("disk-unprotected", t, key, "disk-unprotected: " + t, URGENT.format(t=t))
    except Exception:
        raise deploy.refused("urgent-marker-unavailable", "the disk-unprotected marker could not be written. Nothing was deleted, but the "
                             "VM, if there still is one, is off; dispatch again") from None
    progress = {"applied": False, "destroying": False, "destroyed": False, "device_name": device,
                "device": " (it never joined the tailnet, so it has no device there)" if device is None else
                " and the tailnet device of its deleted VM (vmId " + str(guid) + ")"}
    try:
        device = window(job, kit, vm, guid, disk, variables, data, authorization, run, progress)
    except (KeyboardInterrupt, SystemExit):
        # A cancelled runner has seconds: no Terraform at all; the approved recovery run re-applies protection.
        notice = disk_gone(t, key, progress) if progress["destroyed"] else NOTICE.format(t=t)
        if progress["destroying"] and not progress["destroyed"]:
            notice = APPLYING.format(notice=notice, disk=disk, gone=disk_gone(t, key, progress))
        print(notice, flush=True)
        job.lines.append(notice)
        raise
    except Exception:
        protect(job, key, variables, data, disk, progress)
        raise
    authorized = "receipts/" + t + "/destroy-auth-" + key + ".json"
    try:
        settle_marker(job, key, "close it after checking the destroy receipt")
        resolve_earlier_markers(job, key)
        # Step 12.
        deploy.write_record(t, "destroy", key, dict(
            target=t, destroyed=True, run_id=run, attempt=attempt, sha=job.sha, completed_at=now().isoformat(),
            authorization=authorized, tailnet_device=device,
            **({"uninitialized": never} if kit is None else
               {"backup": {field: authorization["backup"][field] for field in ("vm_id", "blob", "version", "ciphertext_sha256",
                                                                             "recipient_fp", "size", "completed_at")}})),
            create_only=True)
    except BaseException as exc:
        # A failed write or a cancelled run: the authorization is the only receipt, so the manifest names it.
        text = NO_RECEIPT.format(t=t, key=key)
        job.line(text)
        destroyed_lines(job, authorized, kit)
        if not isinstance(exc, Exception):
            raise
        job.alert("teardown-failed", text + " in the run's job summary.", key=key)
        raise deploy.refused("destroy-record-failed", "the target is destroyed; its authorization is " + authorized) from None
    destroyed_lines(job, "receipts/" + t + "/destroy-" + key + ".json", kit)


def destroyed_lines(job, receipt, kit):
    """The manifest that the operator commits, and what follows it."""
    t = job.target
    manifest = json.dumps({"destroyed": True, "receipt": receipt, "run_id": job.stamp()[0], "target": t}, sort_keys=True,
                          separators=(",", ":"))
    job.line("destroyed: " + t + "; commit this exact content as config/receipts/destroy-" + t + ".json through review:")
    job.line(manifest)
    job.line("then run: " + TRUST_LINE.format(t=t))
    if kit is None:
        job.line("to install " + t + " again instead, skip that commit and command and dispatch ph-deploy")


def settle_marker(job, key, otherwise):
    """Close this run's disk-unprotected marker; a failed notification never hides what follows it."""
    try:
        alerts.resolve("disk-unprotected", job.target, key)
    except Exception:
        job.line("disk-unprotected marker resolution failed; " + otherwise)


def disk_gone(target, key, progress):
    text = DISK_GONE.format(t=target, key=key, device=progress["device"])
    if progress["device_name"] is not None:
        still = "Another device still needs removal. It" if progress["device"] == DEVICE_GONE else "The device"
        text += ". " + still + " is on the " + MACHINES + progress["device_name"]
    return text


def resolve_earlier_markers(job, key):
    """Issue 133: the disk is gone, so the markers that interrupted destroys of this target left open are settled too."""
    try:
        for name in deploy.record_names(job.target):
            match = re.fullmatch(r"destroy-auth-([0-9]+-[0-9]+)\.json", name)
            if match and match[1] != key:
                alerts.resolve("disk-unprotected", job.target, match[1])
    except Exception:
        job.line("an earlier disk-unprotected marker may still be open; close it after checking the destroy receipt")


def window(job, kit, vm, guid, disk, variables, data, authorization, run, progress):
    """Steps 6-11, inside the disk-unprotected window."""
    t = job.target
    workspace = tempfile.mkdtemp(prefix="sf-destroy-", dir=os.environ["RUNNER_TEMP"])
    try:
        # Step 6.
        rendered = RENDER.render(TERRAFORM_SOURCE, Path(workspace) / "terraform", True, authorization, t, run)
        deploy._init(rendered, "host-" + t, t, "target")  # private helper (recorded deviation)
        fresh(t, kit, disk, authorization)
        live = deploy.azure.vm_show(t)
        if (live is None) != (vm is None) or vm is not None and (live["id"] != vm["id"] or live["vmId"] != vm["vmId"]):
            raise context.WorkflowError("invalid-state", "VM identity changed")
        if vm is not None:
            deploy.refresh_maintenance(job)
        prep = terraform.host_plan(t, env="production", apply=True, override_replace=False, destroy_path=True,
                                   working_dir=rendered, variables=dict(variables, parked=vm is None), custom_data=data)
        try:
            inspect_preparatory(prep.data)
            fresh(t, kit, disk, authorization)  # rule 18: immediately before the preparatory apply
            progress["applied"] = True
            terraform.tf(rendered, "apply", "-input=false", str(prep.path), target=t, identity="deploy")
            destroy_variables = dict(prep.variables, allow_disk_destroy=True)
        finally:
            prep.close()
        job.line("preparatory apply: no deletes; protection rendered off")
        # Step 7.
        fresh(t, kit, disk, authorization)
        path, var_file = Path(workspace) / "destroy.tfplan", Path(workspace) / "destroy-variables.json"
        var_file.write_text(json.dumps(destroy_variables))
        # Not passed to plan-guard: it refuses protected deletes by design (recorded).
        terraform.tf(rendered, "plan", "-destroy", "-input=false", "-out=" + str(path), "-var-file=" + str(var_file),
                     target=t, identity="deploy")
        inspect_destroy(json.loads(terraform.tf(rendered, "show", "-json", str(path), target=t, identity="deploy")), disk)
        # Step 8.
        fresh(t, kit, disk, authorization)  # rule 18: immediately before the destroy apply
        progress["destroying"] = True
        terraform.tf(rendered, "apply", "-input=false", str(path), target=t, identity="deploy")
        progress["destroyed"] = True
        job.line("destroy applied")
        # Step 10.
        deploy.apply_tailnet(job)
        if progress["device_name"] is None:
            # Issue 133: no join ever started, so no device exists. Asking for its deletion could later hit a reinstall.
            outcome, gone, device = None, (), "never-joined"
        else:
            outcome, gone = delete_device(t, guid)  # the destroyed VM's own node must be among the deleted
            device = "deleted" if outcome == "deleted" else "operator-pending"
        if device == "operator-pending":
            reason = outcome if outcome in tailscale.REASONS else None
            run_id, attempt = job.stamp()
            own = any(progress["device_name"].startswith(name + " ") for name in gone)
            if own:
                progress.update(device=DEVICE_GONE, device_name="an older machine of this host with tag:pcpilot; the "
                                "tailnet-node records in receipts/" + t + "/ name it")
            find = "It is on the " + MACHINES + progress["device_name"]
            told = ""
            if reason == "no-node-record":
                told = " The device of the destroyed VM has no record of its own and still needs a check."
            if gone:
                told += " Already gone, do not look for: " + ", ".join(gone)
            find += "." + told if told else ""
            if reason is None:
                print("NOTICE the tailnet device of " + t + " needs deletion by the operator (P-U follow-up)", flush=True)
                job.alert("teardown-failed", "The tailnet device of " + t + " was not deleted: no device-delete helper exists "
                          "(P-U). Remove it by hand. " + find, key="device-" + run_id + "-" + attempt)
            else:
                print("NOTICE the tailnet device of " + t + " needs deletion by the operator (device delete: " + reason + ")"
                      + ("." + told if told else ""), flush=True)
                job.alert("teardown-failed", "The tailnet device of " + t + " was not deleted: the recorded device delete "
                          "stopped (" + reason + "). Remove it by hand. " + find, key="device-" + run_id + "-" + attempt)
            job.line("remove the tailnet device by hand. " + find)
        elif device == "deleted":
            progress.update(device_name=None, device=DEVICE_GONE)
        job.line("tailnet device: " + device)
        # Step 11.
        if deploy.azure.vm_show(t) is not None:
            raise context.WorkflowError("invalid-state", "VM still present after destroy")
        if any(address.startswith("module.host.") for address in state_list(rendered, t)) or disk.lower() in disks(t):
            raise context.WorkflowError("invalid-state", "host resources remain after destroy")
        job.maintenance, job.vm = False, None
        return device
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def protect(job, key, variables, data, disk, progress):
    """6.7 step 9: re-apply protection on the unrendered stack, or keep the urgent marker open."""
    t = job.target
    if not progress["applied"]:
        # Nothing was applied in the window: protection is unchanged and step 9 is not needed.
        settle_marker(job, key, "protection is unchanged")
        job.alert("teardown-failed", "destroy stopped before any change; protection unchanged", key=key)
        return
    try:
        with deploy.host_stack(t) as directory:
            present = DATA_DISK in state_list(directory, t)
            if not present:
                try:
                    present = disk.lower() in disks(t)
                except context.WorkflowError:
                    present = True
            if not present:
                settle_marker(job, key, "the data disk is gone, so close it")
                gone = disk_gone(t, key, progress)
                job.alert("teardown-failed", gone, key=key)
                job.line(gone)
                return
            parked = deploy.azure.vm_show(t) is None
            saved = terraform.host_plan(t, env="production", apply=True, override_replace=False, working_dir=directory,
                                        variables=dict(variables, parked=parked), custom_data=data)
            try:
                if any("create" in actions for _, actions, _ in changes(saved.data)):
                    raise ValueError()
                terraform.tf(directory, "apply", "-input=false", str(saved.path), target=t, identity="deploy")
            finally:
                saved.close()
            again = terraform.host_plan(t, env="production", apply=True, override_replace=False, working_dir=directory,
                                        variables=dict(variables, parked=parked), custom_data=data)
            try:
                if any(actions not in (["no-op"], ["read"]) for _, actions, _ in changes(again.data)):
                    raise ValueError()
            finally:
                again.close()
    except Exception:
        try:
            alerts.open_or_update("disk-unprotected", t, key, "disk-unprotected: " + t, URGENT.format(t=t))
        except Exception:
            pass
        print(NOTICE.format(t=t), flush=True)
        job.lines.append(NOTICE.format(t=t))
        return
    settle_marker(job, key, "protection is restored, so close it")
    job.alert("teardown-failed", "destroy interrupted; protection restored", key=key)
    job.line("destroy interrupted; protection restored")


# ---------------------------------------------------------------- entry point

def main():
    deploy.install_signal_handler()
    job = TeardownJob(os.environ.get("SF_TARGET", ""))
    guarded(job, _main)


def _main(job):
    t = job.target
    context.require_host(t)
    deploy.check_receipt_account()
    mode = text_input("mode")
    if mode not in MODES:
        raise deploy.refused("invalid-input", "mode")
    if mode == PROBE:
        job.alert_key = PROBE  # its own issue: a failed probe never replaces the text of a failed park or destroy
    confirm = text_input("confirm")
    check_confirm(t, confirm)
    confirm_destroy, backup_receipt = text_input("confirm_destroy"), text_input("backup_receipt")
    if mode != "destroy" and (confirm_destroy or backup_receipt):
        raise deploy.refused("invalid-input", mode + " takes no confirm_destroy or backup_receipt")
    job.sha = selfref.verify()["workflow_sha"]
    if mode == PROBE:
        vm = deploy.azure.vm_show(t)
        tailscale.probe(t, vm["vmId"] if vm else None, job.line)
        return
    if mode == "park":
        park(job)
        return
    # The same body as run_destroy_protocol, inside this job's run_job.
    destroy(job, backup_receipt or None, confirm=confirm, confirm_destroy=confirm_destroy)
