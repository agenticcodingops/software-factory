"""ph-deploy's production job and ph-rotate-age (WF-ph-deploy, WF-ph-rotate-age, UPG-handoff).

One target per run (Decision 15). Guards run before anything touches the VM, a
credential or a tag; every exit path after the prepare step clears maintenance
(a 60-second lapse write, P-M) and restores the power state. Protocol tags are
written only through azure.set_protocol_tags, maintenance only through
azure.set_maintenance and the recipient tag only inside azure.pin_recipient.

The tailnet apply of an upgrade and the selftest plans use the private saved-plan
helpers plan.py already uses (terraform._saved_plan, terraform._guard,
terraform.tf): tailnet_plan always applies and demands a join key, and host_plan
needs a host job.

Interfaces and live assumptions:
https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command-managed
https://learn.microsoft.com/en-us/cli/azure/vm#az-vm-list-ip-addresses
https://learn.microsoft.com/en-us/cli/azure/disk#az-disk-list
https://nmap.org/book/man-port-specification.html (--top-ports picks among -p ports, so two scans)
https://nmap.org/book/man-host-discovery.html (-Pn)
https://nmap.org/book/output-formats-xml-output.html
https://docs.github.com/en/rest/git/refs#get-a-reference
https://docs.github.com/en/rest/git/tags#get-a-tag
https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands (job summary)
https://docs.python.org/3/library/signal.html
"""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
from types import SimpleNamespace
import urllib.parse
import xml.etree.ElementTree as ET

from . import alerts, azure, callers, config, context, cost, envelope, handoff, ops, plan
from . import receipts, runcmd, selfref, status, terraform, timeguard

NAME = r"[a-z0-9][a-z0-9-]{0,30}"
SHA = r"[0-9a-f]{40}"
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+"
BOOLEANS = ("allow_stale_backup", "override_replace", "override_cost", "finalize_handoff")
STACKS = ("tailnet", "host")
PHASES = ("pinned", "fetched", "delivered", "joined", "initialized", "backed-up")
NMAP = "/usr/bin/nmap"  # ci/install-host-tools.sh --only nmap (apt, pinned and cited there)
SCANS = ((("-Pn", "-sT", "--top-ports", "1000", "-oX", "-"), 1000),
         (("-Pn", "-sT", "-p", "22,443,9443", "-oX", "-"), 3))
LAPSE = timedelta(seconds=60)
FIRST_BACKUP_REASON = "nightly"  # kit/backup.sh: the scheduled full backup; pre-upgrade needs a previous release
PIN_POLLS = 45  # one a minute: on the first boot cloud-init may check the whole data disk
# The names sfctl configure-install may report as missing.
SECRETS = ("github-token", "openai-api-key", "azure-openai-api-key", "anthropic-api-key")
HEALTH_POLLS = 10  # 30 seconds apart, as long as the kit waits for its services (backup-restore.py restart_services)
# After a VM size change the host may not answer yet. These limits keep the change and its way back within MAINTENANCE_CAP each.
BOOT_WAIT, BOOT_COMMAND_SECONDS = timedelta(minutes=20), 300
RESIZE_ADVICE = ("Set vm_size back on main, or leave out the input vm_size. Or check the vCPU quota of the subscription and the free "
                 "capacity of the region, and dispatch ph-deploy again")
THEN_START = ("A host that is off when ph-deploy begins is off again when it ends. So when that run is green, start the host, if it is "
              "off: ")
SAS_MARGIN = timedelta(hours=72)  # a resumed first install delivers a new SAS when the last one ends sooner
ALERTS = {"deploy-failed": "deploy-failed", "port-scan-incomplete": "deploy-failed", "public-ip-unavailable": "deploy-failed",
          "join-key-encrypt-failed": "deploy-failed", "run-command-transport": "deploy-failed", "tags-changed": "deploy-failed",
          "port-scan-open": "port-scan-open", "rollback-failed": "rollback-failed", "recipient-mismatch": "recipient-mismatch",
          "recipient-unproven": "recipient-unproven", "agent-unavailable": "agent-unavailable",
          "host-uninitialized": "host-uninitialized", "credential-delivery-failed": "deploy-failed",
          "rollback-handoff-pending": "deploy-failed", "handoff-finalized": "deploy-failed",
          "tailnet-policy-unverified": "deploy-failed", "tailnet-join-receipt-unavailable": "deploy-failed",
          "reauthorize-release-mismatch": "deploy-failed", "install-settings-refused": "deploy-failed",
          "tailnet-hostname-unknown": "deploy-failed", "source-mismatch": "deploy-failed",
          "resize-failed": "deploy-failed"}
# Issue 83 P-E: only the verified ph-deploy deploy job ends an upgrade's rollback window (runcmd is caller-blind).
COMPLETION_JOBS = frozenset({("ph-deploy.yml", "deploy", "production")})
# Issue 83 P-F: how the applied tailnet policy is read back (Q-D live probe, tailscale provider 0.30.0). "bytes" requires
# before.acl to hash to the linted policy; "noop-and-committed-hash" (reviewed fallback if the provider normalises the
# HuJSON) requires a whole-stack no-op plan of the committed policy whose hash equals the linted one.
ACL_READBACK = "bytes"
ACL_ADDRESS = "module.tailnet.tailscale_acl.this"
# Issue 83 P-F: the host receipt path (kit join-receipt; /run is tmpfs) and the verified jobs that may ask for it.
JOIN_RECEIPT_PATH = "/run/paperclip-hermes/join-policy.json"
JOIN_RECEIPT_JOBS = frozenset(azure.PIN_JOBS)
# Issue 83 P-T: reviewed module constant, False in this release. True makes main's four ops caller entries the source of
# approval for writing sf-approved-sha on a restored VM (an operator decision; the restore.py text follows it too).
REAUTHORIZE_RESTORED = False
MESSAGING_OFF = "Messaging is off"  # the kit's refusal in kit-control.py start_services
POLICY_UNVERIFIED = "the tailnet policy read back from Tailscale does not match the linted policy on main; re-run the approved workflow (resumable)"


def now():
    return datetime.now(timezone.utc)


def sleep(seconds):
    time.sleep(seconds)


def refused(reason, guidance=""):
    return context.WorkflowError("refused", reason, guidance)


def reason_of(exc):
    """The named reason of a refusal: the reason for refused/invalid-*, else the outcome."""
    if exc.outcome in ("refused", "invalid-state", "invalid-request") and exc.reason:
        return exc.reason
    return exc.outcome


def cause_of(exc):
    """reason_of, and the part of a Terraform error that terraform._safe_cause lets through or the text of config.refuse_fenced."""
    told = exc.outcome == "terraform-failed" or exc.reason in ("target-fenced", "main-unreadable")
    return reason_of(exc) + (" (" + exc.guidance + ")" if told and exc.guidance else "")


def _sigterm(signum, frame):
    raise SystemExit(128 + signum)


def install_signal_handler():
    # SIGINT already raises KeyboardInterrupt; SIGTERM must reach the finally too.
    signal.signal(signal.SIGTERM, _sigterm)


# ---------------------------------------------------------------- inputs

def read_inputs():
    values = {}
    for key in BOOLEANS:
        value = ops.event_input(key)
        if value is None or value is False or value == "false":
            values[key] = False
        elif value is True or value == "true":
            values[key] = True
        else:
            raise refused("invalid-input", key)
    stacks = ops.event_input("stacks")
    stacks = "tailnet,host" if stacks is None else stacks
    parts = stacks.split(",") if isinstance(stacks, str) else [None]
    if not parts or any(part not in STACKS for part in parts) or len(set(parts)) != len(parts):
        raise refused("invalid-input", "stacks")
    values["stacks"] = tuple(stack for stack in STACKS if stack in parts)
    size = ops.event_input("vm_size")
    if size not in (None, ""):
        if not config.vm_size_valid(size):
            raise refused("invalid-input", "vm_size: " + config.VM_SIZE_FAMILIES)
        if values["finalize_handoff"] or "host" not in values["stacks"]:
            raise refused("invalid-input", "vm_size needs the stack host and no finalize_handoff")
    values["vm_size"] = size or ""
    return values


def host_size(values, vm, requested=""):
    """config.wanted_size, with a refusal that says whether the host file or the input is wrong."""
    live = None if vm is None else vm.get("vm_size")
    try:
        config.wanted_size(values, live)
    except config.ConfigError as exc:
        raise refused("vm-size-settings", str(exc)) from None
    try:
        return config.wanted_size(values, live, requested)
    except config.ConfigError as exc:
        raise refused("invalid-input", str(exc)) from None


def sized(values, vm, requested=""):
    """config.sized_variables for a job that plans the host stack while the target may have a VM."""
    try:
        return config.sized_variables(values, vm, requested)
    except config.ConfigError as exc:
        raise refused("vm-size-settings", str(exc)) from None


def resolve_size(target, value):
    """The input vm_size, checked by the resolve job before anyone approves the run, with what the new size costs.

    That job has no Azure login: it knows the configured size, not the size of the server now.
    """
    opts = read_inputs()
    if value != opts["vm_size"]:
        raise refused("invalid-input", "vm_size must be the input of the person who starts this run")
    if not value:
        return
    values = config.load_host_variables(target)
    size, reason = host_size(values, None, value)
    lines = [reason] + plan.size_costs(target, [("configured size", config.base_size(values)), ("requested size", size)],
                                       values.get("location"), always_on=config.always_on(target), host=values)
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
        stream.write("\n\n".join(lines) + "\n")


# ---------------------------------------------------------------- job state

class Job:
    wanted_size = None  # set by main when this run may change the size of the VM
    resizing, off_since, backed_up_before_resize = False, None, False  # the state of resize()
    start_retry = False  # start_on_wanted_size is at work: nothing ran before, so its stop needs no backup and no receipt
    started_on_wanted_size = False  # start_on_wanted_size changed the size, because the VM did not start without that

    def __init__(self, target, workflow):
        if not isinstance(target, str) or not re.fullmatch(NAME, target):
            raise context.WorkflowError("invalid-request", "target")
        self.target, self.workflow = target, workflow
        self.lines, self.maintenance, self.cancelled = [], False, False
        self.power, self.vm, self.proof, self.transport_failed = None, None, None, False
        self.sha = None
        self.unused_disk = None  # set by select_path (issue 137)
        self.renewed = False  # set by renew_expiry
        self.keep_stopped = False  # set by the ph-move fence: restore_power must not start the source's services
        self.alert_key = "deploy"
        # Issue 83 P-F evidence: set by policy_lint(job) and verify_applied_policy(job).
        self.policy_sha256, self.applied_policy_sha256 = None, None

    def line(self, text):
        self.lines.append(text)
        print(text)

    def stamp(self):
        run, attempt, _ = context.stamp()
        return run, attempt

    def alert(self, kind, text, *, key=None, reason=None):
        try:
            alerts.open_or_update(kind, self.target, key or self.alert_key, kind + ": " + self.target, text, reason=reason)
        except Exception:
            self.line("alert " + kind + ": notification write failed")

    def fail(self, exc):
        name = reason_of(exc)
        kind = ALERTS.get(name)
        if kind == "recipient-unproven":
            self.alert(kind, "Recipient pinning could not prove the host; nothing was delivered.", reason=exc.reason or name)
        elif kind:
            self.alert(kind, self.workflow + " stopped with " + name + (": " + exc.guidance if name == "resize-failed" else
                                                                       "; see the run's job summary."))
        self.line("refused: " + str(exc))

    def finish(self):
        text = "\n".join(self.lines) or "no output"
        try:
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as stream:
                    stream.write(plan.redact(text) + "\n")
        except OSError:
            pass
        try:
            status.update(self.workflow, self.target, plan.redact(text))
        except Exception:
            print("Status section write failed")


def run_job(job, body):
    """Run body with the bounded clean-up of 6.5 steps 12-13 on every exit path."""
    try:
        body(job)
    except (KeyboardInterrupt, SystemExit):
        job.cancelled = True
        raise
    except runcmd.RunCommandTransportError:
        job.transport_failed = True
        error = refused("run-command-transport", "managed run command failed; re-run the approved workflow")
        job.fail(error)
        raise error from None
    except context.WorkflowError as exc:
        job.fail(exc)
        raise
    finally:
        cleanup(job)
        job.finish()


def later_stop(target):
    """Who stops a VM that this run leaves running. ph-ops never stops an always_on host for its running time."""
    if config.always_on(target):
        return ("this always_on server stays on until its expiry date or a cost limit; if it must be off, stop it with ph-power "
                "action=stop")
    return "ph-ops stops the VM on its next run"


def cleanup(job):
    t, cleared = job.target, False
    if job.maintenance:
        try:
            azure.set_maintenance(t, now() + LAPSE, now=now())
            cleared = True
            job.line("maintenance cleared (60-second lapse)")
        except Exception:
            job.line("maintenance clear failed: the deadline lapses within its 2 h cap")
    if job.cancelled:
        run, attempt = job.stamp()
        try:
            alerts.open_or_update("host-run-cancelled", t, run + "-" + attempt, "host-run-cancelled: " + t,
                                  job.workflow + " was cancelled; " + (
                                      "maintenance was cleared. " if cleared else
                                      "maintenance was not cleared: if the run had set it, it ends by itself within 2 hours. ") + (
                                      "The run was changing the VM size, so the host may be off. NEXT: dispatch ph-deploy again with "
                                      "the same inputs. " + THEN_START + start_command(t) if job.resizing else
                                      "The run did not stop the VM (a cancelled step has seconds, not minutes). If the VM is on: "
                                      + later_stop(t) + "."))
        except Exception:
            job.line("host-run-cancelled notification failed")
        if job.resizing and not job.start_retry and job.off_since is not None:
            resize_stop_receipt(job)
        return
    if job.power in ("deallocated", "stopped") and job.vm is not None:
        try:
            restore_power(job)
        except Exception:
            job.line("power restore failed; " + later_stop(t))
            try:
                # Key "ops": ph-ops closes this alert on its first run that finds the VM deallocated.
                alerts.open_or_update("stop-outstanding", t, "ops", "stop-outstanding: " + t,
                                      job.workflow + " could not restore the deallocated state.")
            except Exception:
                pass


def restore_power(job):
    """Stop-correlated pre-stop backup (the ops.stop pattern, deploy run commands), then deallocate.

    No failure of the backup or its receipt prevents the deallocation. The stop receipt says whether this stop needed a
    backup, so that ph-ops reports a missing one, also when the host stopped answering.
    """
    t, vm = job.target, job.vm
    run, attempt = job.stamp()
    op = run + "-" + attempt
    backed = False
    if job.proof is not None and not job.transport_failed:
        try:
            if not job.keep_stopped:
                start_services(job, vm)  # the kit backs up a whole running stack only
        except Exception:
            job.line("host services: start failed")  # the VM must still be stopped
        try:
            result = runcmd.RunCommand(t, "sf-backup-pre-stop").run(
                ["backup.sh", "--reason", "pre-stop", "--stop-operation-id", op, "--target", t, "--vm-id", vm["id"]])
            record = (runcmd.kit_status(t) or {}).get("last-backup", {}) if result.exit_code == 0 else {}
            if (record.get("stop_operation_id") == op and record.get("success") is True and record.get("data_backup") is True
                    and record.get("vm_id") == vm["id"] and re.fullmatch(r"[0-9a-f]{32}", str(record.get("backup_id")))):
                receipt = {key: record[key] for key in ops.BACKUP_FIELDS}
                receipt["pre_stop"] = True
                write_record(t, "backup", op + "-" + receipt["backup_id"], receipt, create_only=True)
                backed = True
            else:
                job.line("pre-stop backup failed; deallocating anyway")
        except runcmd.RunCommandTransportError:
            job.line("pre-stop backup transport failed; deallocating anyway")
        except Exception:
            job.line("pre-stop backup or its receipt failed; deallocating anyway")
    before = None
    if job.proof is None:
        try:
            before = azure.power_state(t)
        except Exception:
            pass
    stop = SimpleNamespace(target=t, lines=[], sleep=sleep, now=now)
    stopped, stopped_at = ops.deallocate(stop)
    for text in stop.lines:
        job.line(text)
    if stopped is False:
        raise context.WorkflowError("stop-failed", "deallocation not confirmed")
    if stopped and before in (job.power, "deallocated"):
        # The start failed, or a step before it. Nothing ran, so a stop receipt would report a missing backup that no stop
        # needed. The request above is sent all the same: a start that timed out here can still be under way in Azure.
        job.line("power restored: the VM had not started; no stop receipt")
        return
    if stopped is None:
        job.line("stop: power state unreadable after the completed deallocation; the receipt relies on the request")
    initialized = job.proof is not None
    if not initialized:
        # A host that did not answer has no proof. Its receipts can still show that it holds data (ops.held_data).
        try:
            initialized = backup_since(t, vm, timeguard.instant(vm["timeCreated"]))
        except Exception:
            job.line("stop: backup receipts unavailable; the stop is recorded as of a host without data")
    write_record(t, "stop", op, dict(target=t, vm_id=vm["id"], stop_operation_id=op, stopped_at=stopped_at.isoformat(),
                                    initialized=initialized, mode="normal"), create_only=True)
    job.line("power restored: deallocated" + (" after a correlated pre-stop backup" if backed else ""))


def prepare(job, vm):
    """6.5 step 1 / 6.7: remember power, set maintenance, start if deallocated.

    The containers stay as the last stop left them: a run that needs them calls start_services after its refusals.
    """
    t = job.target
    job.vm = vm
    job.power = azure.power_state(t)
    job.maintenance = True  # before the write: it can reach Azure and lose its answer, and cleanup must then end it
    azure.set_maintenance(t, now() + timeguard.MAINTENANCE_CAP, now=now())
    if job.power in ("deallocated", "stopped"):
        try:
            azure.start(t)
        except context.WorkflowError as exc:
            if exc.reason == "target-fenced":
                raise
            # A VM that cannot start on its size could never reach resize(), which needs the host for its backup.
            if job.wanted_size is None or job.wanted_size.lower() == vm["vm_size"].lower():
                raise
            if not runs(t, start_failed=True):
                start_on_wanted_size(job, vm)


def start_services(job, vm, *, fenced=False, rolled_back=False):
    """Start what the last pre-stop backup stopped, as ph-power does (ops.start_services); the kit decides.

    Docker keeps those containers stopped after a boot. A running VM is asked too: an earlier run may have started it and
    stopped before this step. Nothing here refuses: a kit without the command, one that keeps its services stopped, or a
    host that does not answer must not block a deploy or a rollback. What follows decides.

    fenced: a restored host may have messaging off, and the kit then refuses. `messaging off` starts the whole stack and
    keeps it off. Never for a fenced ph-move source, which must not run beside its destination.

    rolled_back: the kit rollback of an earlier run is done, so no sfctl rollback follows that would start them.
    """
    t, tags = job.target, vm["tags"]
    if not rolled_back and job.sha is not None and job.sha == tags.get("sf-recovery-sha") != tags.get("sf-approved-sha"):
        return  # recovery mode (opscheck.decide): sfctl rollback starts the services
    try:
        if runcmd.host_initialized(runcmd.kit_status(t), vm["id"], vm["timeCreated"]) is None:
            return
        result = _run(t, "sf-start-services", ["sfctl", "start-services"])
        if fenced and result.exit_code == 1 and MESSAGING_OFF in result.stderr:
            result = _run(t, "sf-messaging-off", ["sfctl", "messaging", "off"])
    except runcmd.RunCommandTransportError:
        job.line("host services: not started; the host did not answer")
        return
    alerts.from_kit_stderr(t, result.stderr)
    if result.exit_code == 2:  # argparse: an unknown command, refused before the kit does anything
        job.line("host services: the installed kit has no start-services command")
    elif result.exit_code:
        job.line("host services: not started; the kit refused")


def host_guard(job, vm, *, allow_restore=True):
    """6.7: sfctl status and health, then ops.host_state; uninitialized refuses."""
    t = job.target
    status_value = runcmd.kit_status(t)
    health = runcmd.health(t)
    state, proof = ops.host_state(status_value, health, vm["id"], vm["timeCreated"])
    job.proof = proof
    if state == "uninitialized":
        job.line("host uninitialized: run the approved ph-restore phase=restore")
        raise refused("host-uninitialized", "ph-restore phase=restore")
    if proof == "restore" and not allow_restore:
        raise refused("host-uninitialized", "awaiting first ph-ops backup")
    return status_value or {}, health, state, proof


# ---------------------------------------------------------------- records (6.6)

def _prefix(target):
    return "receipts/" + target + "/"


def record_names(target):
    try:
        items = azure.blob_list(target, ops.account(target), "backups", _prefix(target), identity="mint")
        if not isinstance(items, list):
            raise ValueError()
        names = []
        for item in items:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str) or not name.startswith(_prefix(target)):
                raise ValueError()
            names.append(name[len(_prefix(target)):])
        return names
    except Exception:
        raise context.WorkflowError("invalid-state", "install-state-unreadable") from None


def download(target, name):
    """Download one receipt with mint (the ops.read_receipts pattern); data, never authority."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "receipt.json"
        azure.az("storage", "blob", "download", "--account-name", ops.account(target), "--container-name", "backups",
                 "--name", receipts.resolve(name, receipts.migration_map(target)), "--file", str(path), "--auth-mode", "login",
                 target=target, identity="mint", side="vault")
        if path.stat().st_size > 1048576:
            raise ValueError("oversized receipt")
        return json.loads(path.read_bytes())


def read_record(target, short):
    try:
        value = download(target, _prefix(target) + short)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except Exception:
        raise context.WorkflowError("invalid-state", "install-state-unreadable") from None


def write_record(target, kind, key, record, *, create_only=False, compare=None):
    """Check-then-write: an equal record is done; a different one disagrees."""
    name = receipts.naming(target, kind, key)
    short = name[len(_prefix(target)):]
    if not create_only and short in record_names(target):
        existing = read_record(target, short)
        fields = compare or tuple(record)
        if all(existing.get(field) == record.get(field) for field in fields):
            return False
        raise refused("install-records-disagree", "disagreement between records stops for recovery")
    azure.blob_write(target, ops.account(target), "backups", name, record, identity="mint")
    return True


def completed_installation(target):
    """host_apply callback: True when any install-complete record exists; never a default."""
    return any(name.startswith("install-complete-") for name in record_names(target))


def render_records(target):
    def read():
        return [read_record(target, name) for name in record_names(target) if re.fullmatch(r"render-[A-Za-z0-9_-]+\.json", name)]
    return read


def step3_receipt(target, vm_guid, names=None):
    names = record_names(target) if names is None else names
    short = "install-" + vm_guid + ".json"
    if short not in names:
        return None
    value = read_record(target, short)
    if not isinstance(value.get("custom_data"), str) or value.get("vm_id") != vm_guid:
        raise refused("install-records-disagree", "step-3 receipt malformed")
    return value


def phases_done(target, vm_guid, sha, names):
    done = set()
    for phase in PHASES:
        short = "install-phase-" + vm_guid + "-" + phase + ".json"
        if short in names:
            value = read_record(target, short)
            if value.get("sha") != sha:
                raise refused("install-sha-changed", "re-run the approved deployment at the recorded SHA; only if its "
                              "applications were never started, you can instead remove this host with ph-teardown mode=destroy "
                              "and install it again at this release")
            done.add(phase)
    return done


# Issue 133: the receipt kinds that can exist while a target never held application data. Receipts never expire (the
# storage lifecycle rules cover backups/ and restore-staging/ only). Any other name, known or not, counts as data.
# Matching names are necessary, not sufficient: a ph-restore rebuild joins without a receipt, so a destroy without a
# backup also needs the host's own evidence or the parked disk's ownership time (teardown.py).
_GUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
PRE_DATA_RECORD = re.compile(r"(?:(?:install|pin|tailnet-node)-" + _GUID + r"|install-phase-" + _GUID
                             + r"-(?:pinned|fetched|delivered)|(?:render|sas|start|stop|stop-observed|park|park-pending|destroy-auth|destroy)-"
                             r"[0-9]+-[0-9]+)\.json")


# Issue 159: people can reach a host from its join on, so these two count as data too, except for a VM that proved itself.
JOIN_RECORD = re.compile(r"install-(?:joining-(" + _GUID + r")|phase-(" + _GUID + r")-joined)\.json")


LISTING_CAP = 5000


def never_held_data(target, names, joined=()):
    """True only when no receipt of the target shows application data; an unreadable stop receipt raises.

    joined: the vmIds whose join receipts are no evidence, because an approved destroy asked, or now asks, that host itself.
    One az storage blob list call returns at most LISTING_CAP names, so a full listing may be cut short and proves nothing.
    """
    def harmless(name):
        join = JOIN_RECORD.fullmatch(name)
        return (join[1] or join[2]) in joined if join else PRE_DATA_RECORD.fullmatch(name) is not None
    return (len(names) < LISTING_CAP and all(map(harmless, names))
            and all(read_record(target, name).get("initialized") is False for name in names if name.startswith("stop-")))


def removal_proofs(target, names):
    """The proofs of approved destroys that a host never held data (teardown.uninitialized_proof)."""
    records = [read_record(target, name) for name in names if re.fullmatch(r"destroy-(?:auth-)?[0-9]+-[0-9]+\.json", name)]
    return [record["uninitialized"] for record in records if isinstance(record.get("uninitialized"), dict)]


def removed_after_join(target, names):
    """The vmIds of removed first installs whose host itself proved, after its join receipts, that it was never used."""
    return {proof.get("vm_guid") for proof in removal_proofs(target, names) if proof.get("join_receipt") is True}


def removed_uninitialized(target, names):
    """Issue 133: an approved destroy proved that every VM a first install recorded here held no data.

    An authorization counts even when its run stopped and the operator finished by hand: the caller still requires that
    the VM and the data disk are gone.
    """
    removed = {proof.get("vm_guid") for proof in removal_proofs(target, names)} - {None}
    installed = {match[1] for match in (re.fullmatch(r"install-(" + _GUID + r")\.json", name) for name in names) if match}
    return bool(removed) and installed <= removed and never_held_data(target, names, removed_after_join(target, names))


DATA_DISK = terraform.DATA_DISK_ADDRESS
state_resources = terraform.state_resources


def state_data_disk(directory, target):
    """The data disk's resource ID in host state, in lower case; None unless it is in the target's resource group."""
    host = config.host(target)
    prefix = ("/subscriptions/" + host["subscription_id"] + "/resourceGroups/" + host["resource_group_name"] + "/").lower()
    try:
        state = json.loads(terraform.tf(directory, "show", "-json", target=target, identity="deploy", side="target"))
        (value,) = [r["values"]["id"].lower() for r in state_resources(state) if r.get("address") == DATA_DISK]
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return value if value.startswith(prefix) else None


def host_disks(target):
    """az disk list of the host resource group; the login's default subscription can be another one."""
    host = config.host(target)
    values = azure.az("disk", "list", "--subscription", host["subscription_id"], "--resource-group", host["resource_group_name"],
                      target=target, identity="deploy")
    if not isinstance(values, list):
        raise context.WorkflowError("invalid-state", "disk list")
    return values


def data_disks(target):
    """{uniqueId: (resource ID, ownership time)} of the disks in the host resource group.

    Azure sets uniqueId once, when it creates a disk. LastOwnershipUpdateTime changes when the disk is attached or
    detached, or when its VM is started or deallocated; it is empty on a new disk.
    https://learn.microsoft.com/en-us/azure/virtual-machines/windows/find-unattached-disks
    """
    values = host_disks(target)
    if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in values):
        raise context.WorkflowError("invalid-state", "disk list")
    return {item["uniqueId"]: (item["id"], item.get("lastOwnershipUpdateTime") or item.get("LastOwnershipUpdateTime"))
            for item in values if isinstance(item.get("uniqueId"), str) and item["uniqueId"]}


def never_attached_disk(disks):
    """Issue 137: the uniqueId when the only disk is the empty data disk that no VM has ever attached, else None.

    A disk whose VM was deleted by hand keeps an ownership time, so it does not match.
    """
    try:
        (disk,) = disks
        if (disk["creationData"]["createOption"] == "Empty" and disk["diskState"] == "Unattached" and not disk.get("managedBy")
                and not disk.get("lastOwnershipUpdateTime") and not disk.get("LastOwnershipUpdateTime")
                and isinstance(disk["uniqueId"], str)):
            return disk["uniqueId"] or None
    except (KeyError, TypeError, ValueError):
        pass
    return None


def new_data_disk(job, result):
    """Issue 133: the uniqueId of the empty data disk that this apply created together with the VM, else None.

    A run that failed before the VM existed may have created the disk; select_path then proved it was never attached.
    Best effort: without it the install goes on, and only a destroy without a final backup is refused later.
    """
    if result.created_data_disk is None:
        try:
            return job.unused_disk if job.unused_disk in data_disks(job.target) else None
        except Exception:
            return None
    try:
        found = [unique for unique, (disk, _) in data_disks(job.target).items()
                 if disk.rsplit("/", 1)[-1].lower() == result.created_data_disk.lower()]
    except Exception:
        found = []
    if len(found) != 1:
        job.line("new data disk not recorded; a destroy of this host will need a final backup")
        return None
    return found[0]


def write_phase(job, vm_guid, phase):
    run, attempt = job.stamp()
    write_record(job.target, "install-phase", vm_guid + "-" + phase, dict(run_id=run, attempt=attempt, sha=job.sha), compare=("sha",))


# ---------------------------------------------------------------- reads at the trusted SHA

def _contents(path):
    url = context.repo_path() + "/contents/" + path + "?" + urllib.parse.urlencode({"ref": context.trusted_config_sha()})
    value = context.github(url)
    return base64.b64decode(value["content"], validate=False).decode("ascii")


def caller_entries(target, source):
    """SHA of the target's entry in each ops caller at the dispatch commit (the trusted event SHA); None when absent."""
    result = {}
    try:
        for caller in callers.CALLERS:
            jobs = [job for job in callers.parse(_contents(".github/workflows/" + caller), caller, source=source) if job.target == target]
            result[caller] = jobs[0].uses.rsplit("@", 1)[1] if len(jobs) == 1 else None
    except Exception:
        raise refused("callers-unreadable", "ops caller files at the dispatch commit") from None
    return result


def _main_sha():
    value = context.github(context.repo_path() + "/git/ref/heads/main")
    sha = value["object"]["sha"]
    if value["object"]["type"] != "commit" or not re.fullmatch(SHA, sha):
        raise ValueError()
    return sha


def _contents_at(path, ref):
    url = context.repo_path() + "/contents/" + path + "?" + urllib.parse.urlencode({"ref": ref})
    return base64.b64decode(context.github(url)["content"], validate=False).decode("ascii")


def main_callers(target, source):
    """{caller: SHA or None} of the target's entry in each ops caller at main's head (not the event SHA).

    One freshly resolved main commit serves all four reads, so a change merged after the dispatch is seen.
    """
    try:
        ref = _main_sha()
        result = {}
        for caller in callers.CALLERS:
            jobs = [job for job in callers.parse(_contents_at(".github/workflows/" + caller, ref), caller, source=source)
                    if job.target == target]
            sha = jobs[0].uses.rsplit("@", 1)[1] if len(jobs) == 1 else None
            if sha is not None and not re.fullmatch(SHA, sha):
                raise ValueError()
            result[caller] = sha
        return result
    except Exception:
        raise refused("callers-unreadable", "ops caller files at main") from None


def unresolved(tags, entries):
    """6.8 predicate from tags and main only; issues are never read."""
    approved = tags.get("sf-approved-sha")
    if tags.get("sf-recovery-sha"):
        return True
    return bool(approved) and any(value != approved for value in entries.values())


def release_tag(sha, source):
    """The tag on the instance's ph-deploy caller line at main, proven against the source repository."""
    try:
        text = _contents(".github/workflows/ph-deploy.yml")
        pattern = (r"^\s*uses: " + re.escape(source) + r"/\.github/workflows/ph-deploy\.yml@(" + SHA + r") # (" + TAG + r")$")
        tags = {match[2] for match in re.finditer(pattern, text, re.M) if match[1] == sha}
        if len(tags) != 1:
            raise ValueError()
        tag = tags.pop()
        ref = context.github("/repos/" + source + "/git/ref/tags/" + tag)["object"]
        if ref["type"] == "tag":
            ref = context.github("/repos/" + source + "/git/tags/" + ref["sha"])["object"]
        if ref["type"] != "commit" or ref["sha"] != sha:
            raise ValueError()
        return tag
    except Exception:
        raise refused("release-tag-unavailable", "the instance's ph-deploy caller must pin this SHA with its release tag") from None


# ---------------------------------------------------------------- Terraform sessions

def _init(directory, backend_name, target, side):
    """plan.init with the deploy identity (plan.init hard-codes plan)."""
    backend = plan.backend_settings(backend_name, target, side)
    # https://developer.hashicorp.com/terraform/language/backend/azurerm
    terraform.tf(directory, "init", "-input=false",
                 "-backend-config=storage_account_name=" + backend["storage_account_name"],
                 "-backend-config=resource_group_name=" + backend["resource_group_name"],
                 "-backend-config=container_name=tfstate", "-backend-config=key=" + backend["key"],
                 target=target, identity="deploy", side=side)


@contextmanager
def host_stack(target):
    plan.terraform_path()
    with plan.stack_copy("host") as directory:
        _init(directory, "host-" + target, target, "target")
        yield directory


def tailnet_federation():
    """Production federation matcher (plan.tailnet_environment matches the plan environment only): (client_id, audience)."""
    verified = selfref.verify()["workflow_ref"]
    try:
        values = config.load("config/tailnet/federation.json")
        matches = [v for v in values.values() if isinstance(v, dict) and v.get("environment") == "production" and v.get("job_workflow_ref") == verified]
        if len(matches) != 1 or any(not isinstance(matches[0].get(k), str) or not matches[0][k] for k in ("client_id", "audience")):
            raise ValueError()
    except (config.ConfigError, ValueError, AttributeError):
        raise context.WorkflowError("instance-setting-missing", "tailnet.federation") from None
    return matches[0]["client_id"], matches[0]["audience"]


@contextmanager
def tailnet_environment():
    client_id, audience = tailnet_federation()
    # https://registry.terraform.io/providers/tailscale/tailscale/0.30.0/docs
    with plan.environment(TAILSCALE_OAUTH_CLIENT_ID=client_id, TAILSCALE_AUDIENCE=audience):
        yield


def tailnet_variables(*, issue_join_key):
    from . import tailnet
    sha = context.trusted_config_sha()
    manifest = json.loads(plan.read_file(sha, "config/tailnet/import.json"))
    variables = plan.tailnet_variables()
    variables.update(issue_join_key=issue_join_key, policy=plan.read_file(sha, "config/tailnet/policy.hujson").decode("ascii"),
                     settings=manifest["settings"], magic_dns=manifest["magic_dns"])
    return variables, tailnet.render_imports(manifest)


@contextmanager
def tailnet_stack(target, imports):
    plan.terraform_path()
    with plan.stack_copy("tailnet") as directory:
        (directory / "imports.tf").write_text(imports, encoding="ascii")
        _init(directory, "tailnet", target, "vault")
        yield directory


def apply_tailnet(job, *, first_install=False):
    """6.5 step 5: plan, guard and apply with issue_join_key false (private helpers, recorded deviation)."""
    t = job.target
    variables, imports = tailnet_variables(issue_join_key=False)
    if first_install and (variables.get("mode") != "hardening" or variables.get("hardening_applied") is not True):
        raise refused("tailnet-not-hardened", "apply tailnet hardening before the first install")
    try:
        with tailnet_environment(), tailnet_stack(t, imports) as directory:
            saved = terraform._saved_plan(directory, variables, target=t, identity="deploy", side="vault")
            try:
                terraform._guard(saved)
                terraform.tf(directory, "apply", "-input=false", str(saved.path), target=t, identity="deploy", side="vault")
            finally:
                saved.close()
    except context.WorkflowError as exc:
        raise refused("deploy-failed", "tailnet apply: " + cause_of(exc)) from None
    job.line("tailnet applied")
    if first_install:
        # Issue 83 P-F: outside the try above, which would rewrite the reason to deploy-failed.
        verify_applied_policy(job)


def _sha256(text):
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _hex64(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def verify_applied_policy(job):
    """Issue 83 P-F: a second, never-applied tailnet plan proves the live policy is the linted one (no diff anywhere)."""
    t = job.target
    job.applied_policy_sha256 = None
    try:
        variables, imports = tailnet_variables(issue_join_key=False)
        with tailnet_environment(), tailnet_stack(t, imports) as directory:
            saved = terraform._saved_plan(directory, variables, target=t, identity="deploy", side="vault")
            try:
                terraform._guard(saved)
                data = saved.data
            finally:
                saved.close()
        committed = variables.get("policy")
        if not isinstance(committed, str) or not committed.isascii() or not plan.no_diff(data):
            raise ValueError("diff or committed policy")
        matches = [r for r in data["resource_changes"] if isinstance(r, dict) and r.get("address") == ACL_ADDRESS]
        if len(matches) != 1 or not isinstance(matches[0].get("change"), dict):
            raise ValueError("acl resource")
        change = matches[0]["change"]
        before = change.get("before")
        if change.get("before_unknown") or not isinstance(before, dict):
            raise ValueError("acl before")
        live = before.get("acl")
        if not isinstance(live, str) or not live.isascii():
            raise ValueError("acl value")
        expected = job.policy_sha256
        if not _hex64(expected) or _sha256(committed) != expected:
            raise ValueError("lint hash")
        if ACL_READBACK == "bytes":
            if _sha256(live) != expected:
                raise ValueError("acl bytes")
            applied = _sha256(live)
        elif ACL_READBACK == "noop-and-committed-hash":
            applied = _sha256(committed)
        else:
            raise ValueError("readback mode")
    except Exception:
        raise refused("tailnet-policy-unverified", POLICY_UNVERIFIED) from None
    job.applied_policy_sha256 = applied
    job.line("tailnet policy verified (" + ACL_READBACK + ")")


def join_key(job, recipient):
    """First install: the one tailnet_plan call, which applies and encrypts the join key."""
    t = job.target
    variables, imports = tailnet_variables(issue_join_key=True)
    try:
        with tailnet_environment(), tailnet_stack(t, imports) as directory:
            return terraform.tailnet_plan(target=t, identity="deploy", side="vault", working_dir=directory,
                                          variables=variables, recipient=recipient, age_binary=age_binary())
    except context.WorkflowError as exc:
        raise refused("deploy-failed", "join key: " + cause_of(exc)) from None
    except Exception:
        # A retry re-runs tailnet_plan, which reads the committed key from state and encrypts again.
        raise refused("join-key-encrypt-failed", "re-run the approved deployment; the key is read from state again") from None


# ---------------------------------------------------------------- guards (6.4)

def _positive(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("positive setting required")
    return value


def costs(target):
    """(headroom, lines) as ph-plan computes and formats them; headroom None when unavailable."""
    try:
        day = ops.setting(target, "billing_period_start_day")
        if type(day) is not int or not 1 <= day <= 28:
            raise ValueError()
        credit = _positive(ops.setting(target, "monthly_credit"))
        current = now()
        start = current.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
        if start > current:
            start = (start.replace(day=1) - timedelta(days=1)).replace(day=day)
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=day)
        body = {"type": "ActualCost", "timeframe": "Custom", "timePeriod": {"from": start.isoformat(), "to": current.isoformat()},
                "dataset": {"granularity": "None", "aggregation": {"totalCost": {"name": "PreTaxCost", "function": "Sum"}}}}
        # https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage
        projected = ops.forecast(target, start, end, credit)
        spent = ops.amount(cost.query(target, body))  # 0 while the period has no cost yet: Azure then returns no row
        value = cost.headroom(credit, projected)
        rate = spent / max(1, (current - start).total_seconds() / 86400)
        date = (start + timedelta(days=credit / rate)).date().isoformat() if rate > 0 else "unavailable: daily run rate"
        return value, [f"{target}: headroom {value:.2f}", target + ": projected spending-limit date " + date]
    except cost.CostAuthz:
        return None, [target + ": headroom/projected spending-limit date unavailable: cost-authz"]
    except ops.NoForecast as exc:
        return None, [target + ": headroom/projected spending-limit date unavailable: " + str(exc)]
    except Exception:
        return None, [target + ": headroom/projected spending-limit date unavailable: cost read"]


def policy_lint(job):
    """Lint the committed policy; issue 83 P-F: a pass records the SHA-256 of the linted bytes on the job."""
    job.policy_sha256 = None
    # Issue 130: a missing or malformed tailnet_operator_login is a configuration gap, not a policy defect.
    operator = plan.tailnet_operator()
    try:
        policy = plan.read_file(context.trusted_config_sha(), "config/tailnet/policy.hujson").decode("ascii")
        with tempfile.TemporaryDirectory(prefix="sf-policy-") as directory:
            path = Path(directory) / "policy.hujson"
            path.write_text(policy, encoding="ascii")
            result = terraform.policy_lint("enforcing", policy=path, operator=operator)
    except Exception:
        raise refused("policy-lint-failed", "fix config/tailnet/policy.hujson on main") from None
    job.policy_sha256 = _sha256(policy)
    return result


def guards(job, opts):
    """Guards 1-4 of 6.4; returns the cost lines guard 6 prints."""
    t = job.target
    policy_lint(job)
    job.line("policy-lint: enforcing passed")
    instance = config.instance()
    if "not_before" in instance:
        try:
            timeguard.not_before(instance["not_before"], now=now())
        except (ValueError, TypeError):
            raise refused("not-before", "wait until the instance not_before time") from None
    try:
        config.host(t)  # costs() reads this file too, and would report a wrong setting in it as a failed cost query
    except config.ConfigError as exc:
        raise context.WorkflowError("instance-setting-missing", str(exc)) from None
    value, lines = costs(t)
    refusal = None
    try:
        threshold = _positive(ops.setting(t, "headroom"))
    except (ValueError, TypeError):
        refusal, cause = refused("cost-authz", "headroom setting required"), "the setting headroom is missing or wrong"
    else:
        if value is None:
            refusal = refused("cost-authz", lines[-1] + "; see B4 of docs/operator/first-deploy.md; override_cost=true skips only this guard")
            cause = "there is no usable cost forecast, see the line above"
        elif value < threshold:
            refusal = refused("headroom", "forecast headroom below the configured threshold")
            cause = f"the forecast headroom {value:.2f} is below the setting headroom {threshold:.2f}"
    if opts["override_cost"]:
        lines.append(t + ": override_cost=true " + (f"skipped the refusal {refusal.reason}: {cause}" if refusal else
                     f"was not needed: the forecast headroom {value:.2f} is not below the setting headroom {threshold:.2f}"))
    elif refusal:
        raise refusal
    try:
        timeguard.instance_window(ops.setting(t, "shutdown_time"), ops.setting(t, "timezone"), now=now())
    except timeguard.ShutdownTooClose:
        raise refused("shutdown-window", "within 150 minutes of shutdown_time; this always_on host does not stop then, but its nightly "
                      "backup starts 45 minutes before that time" if config.always_on(t) else
                      "within 150 minutes of the instance shutdown") from None
    except (ValueError, TypeError, KeyError, OSError):  # ZoneInfo raises each of these for a name it cannot use
        raise refused("shutdown-settings", "set shutdown_time (HHMM) and timezone (for example Europe/London) in the settings") from None
    return lines


def guard_always_on(target, variables):
    """The settings that always_on needs, checked on the values that this run applies."""
    problem = config.always_on_refusal(variables, target)
    if problem is not None:
        raise refused("always-on-settings", problem)


def guard_always_on_ready(target, variables, path, source):
    """Without Azure's daily shutdown, only the ops workflows and the budget stop a VM: they must know this target first.

    A first install ends before the handoff of its callers, and can stop earlier with the VM on.
    """
    if variables.get("always_on") is True and (path in ("fresh", "resume") or None in caller_entries(target, source).values()):
        raise refused("always-on-too-early", "remove always_on from config/host-" + target + ".tfvars.json until the first install and "
                      "the handoff of its ops callers are complete; until then only Azure's daily shutdown stops the server")


def keep_daily_stop(job, variables):
    """The variables for a VM that a restore or a move makes: ph-ops may be paused, and only a later ph-deploy approves it."""
    if variables.get("always_on") is not True:
        return variables
    job.line("always_on: not for this VM yet; Azure stops it at shutdown_time until a ph-deploy run of the approved server applies the setting")
    return dict(variables, always_on=False)


def guard_plan(job, opts, vm, names, directory, variables, path):
    """Guard 5: a non-applying host plan through prerequisites and plan-guard."""
    t = job.target
    if vm is None:
        custom, render = None, True
    else:
        receipt = step3_receipt(t, vm["vmId"], names)
        custom, render = (receipt or {}).get("custom_data"), False
        if custom is None:
            try:
                custom = terraform.stored_custom_data(json.loads(terraform.tf(directory, "show", "-json", target=t, identity="deploy", side="target")))
            except (context.WorkflowError, ValueError):
                custom = None
        if custom is None:
            if path == "resume":
                job.line("guard 5: no recorded custom_data; host_apply's candidate plans, each through plan-guard, take its place")
                return
            raise context.WorkflowError("invalid-state", "host state custom_data unavailable")
    try:
        saved = terraform.host_plan(t, env="production", apply=False, override_replace=opts["override_replace"],
                                    working_dir=directory, variables=variables, custom_data=custom, render_for_new_vm=render)
    except context.WorkflowError as exc:
        if exc.outcome == "prerequisites-failed":
            raise refused(exc.outcome, (exc.reason + " in the target subscription" if exc.reason else "the check of the Azure "
                          "providers did not finish; dispatch again once, and only if it fails again") + ": run the trust command of "
                          "first-install.md, A8, again with --apply, it registers the providers, then dispatch again") from None
        if exc.outcome == "plan-refused":
            # Only a VM without its step-3 receipt can be one that Azure failed to create: no run delivered anything to it.
            unproven = path == "resume" and "install-" + vm["vmId"] + ".json" not in names
            raise refused(exc.outcome, "the plan would delete, replace or change something protected; " +
                          ("if Azure shows the VM as Failed, follow B4 of docs/operator/first-deploy.md, otherwise " if unproven else "") +
                          "do not dispatch again and report it") from None
        raise
    saved.close()
    job.line("host plan: plan-guard passed")


# ---------------------------------------------------------------- shared host steps

def age_binary():
    return str(Path(os.environ["RUNNER_TEMP"]) / "sf-bin/age")


def deliver(job, vm, *, canary):
    """Mint (id-sf-mint), check the live pin against the agent, encrypt, deliver. Returns delivery facts."""
    t = job.target
    if ops.fence_pending(t):
        # 6.3: a fresh source SAS would undo a fence that already ran; refuse before any mint.
        raise refused("vault-fence-pending", ops.fence_pending_guidance(t))
    minted = now()
    expires = minted + timedelta(days=7)
    # One account value mints the SAS and builds the envelope URL (the vault-move selector).
    storage_account = ops.account(t)
    sas = azure.user_delegation_sas(t, storage_account, "backups", expires=expires, now=minted, permissions="cw", identity="mint")
    expires = azure.sas_expiry(sas)
    recipient = runcmd.agent(t, "recipient")
    live = azure.vm_show(t) or {}
    try:
        envelope.check_recipient(live.get("tags", {}).get("sf-delivery-recipient"), vm["vmId"], recipient)
    except envelope.RecipientMismatch:
        raise refused("recipient-mismatch", "approved rebuild required") from None
    plain = ("BACKUP_AGE_RECIPIENT=" + config.instance()["age_recipient"] + "\n"
             "BACKUP_CONTAINER_SAS_URL=https://" + storage_account + ".blob.core.windows.net/backups?" + sas + "\n").encode()
    ciphertext = envelope.encrypt(plain, recipient, binary=age_binary())
    result = runcmd.RunCommand(t, "sf-set-backup-credential").run(["sfctl", "set-backup-credential"], protected=ciphertext, canary=canary)
    if result.exit_code:
        raise refused("credential-delivery-failed", "re-run the approved workflow")
    return dict(recipient=recipient, expires=expires, minted=minted)


def sas_receipt(job, vm, facts):
    run, attempt = job.stamp()
    write_record(job.target, "sas", run + "-" + attempt, dict(
        target=job.target, expires_at=facts["expires"].isoformat(), minted_at=facts["minted"].isoformat(),
        vm_id=vm["id"], vm_guid=vm["vmId"], recipient_fp=envelope.fingerprint(facts["recipient"]), run=run, attempt=attempt),
        create_only=True)


def _run(target, name, argv, **kwargs):
    if argv[:2] == ["sfctl", "upgrade"]:
        runcmd.require_source(target)  # the upgrade fetches the candidate kit
    return runcmd.RunCommand(target, name).run(argv, **kwargs)


def public_ip(target, vm):
    """The one public address of the VM, read in its resource group.

    `az vm list-ip-addresses` lists every network interface and address of the subscription, where the deploy identity has
    no network rights: https://github.com/Azure/azure-cli/blob/azure-cli-2.93.0/src/azure-cli/azure/cli/command_modules/vm/custom.py
    """
    host = config.host(target)
    group = ("--subscription", host["subscription_id"], "--resource-group", host["resource_group_name"])
    try:
        used = [entry["publicIPAddress"]["id"].lower() for nic in azure.az("network", "nic", "list", *group, target=target)
                if ((nic.get("virtualMachine") or {}).get("id") or "").lower() == vm["id"].lower()
                for entry in nic["ipConfigurations"] if entry.get("publicIPAddress")]
        addresses = [entry["ipAddress"] for entry in azure.az("network", "public-ip", "list", *group, target=target)
                     if entry["id"].lower() in used]
        if len(used) != 1 or len(addresses) != 1:
            raise ValueError()
        return str(ipaddress.ip_address(addresses[0]))
    except context.WorkflowError:
        raise
    except Exception:
        raise refused("public-ip-unavailable", "the NIC must have exactly one public IP") from None


def _nmap(argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=3600)


def port_scan(ip, *options):
    """Two connect scans; any open port fails, any other shortfall is incomplete (6.5 step 8, selftest test 9)."""
    found_open = []
    for args, expected in SCANS:
        try:
            result = _nmap([NMAP, *args, *options, ip])
            if result.returncode:
                raise ValueError()
            root = ET.fromstring(result.stdout)
            info = root.findall("scaninfo")
            hosts = root.findall("host")
            if len(info) != 1 or info[0].get("numservices") != str(expected) or len(hosts) != 1:
                raise ValueError()
            host = hosts[0]
            addresses = [a.get("addr") for a in host.findall("address")]
            state = host.find("status")
            ports = host.find("ports")
            if addresses.count(ip) != 1 or state is None or state.get("state") != "up" or ports is None:
                raise ValueError()
            entries = ports.findall("port")
            extras = sum(int(item.get("count", "x")) for item in ports.findall("extraports"))
            if len(entries) + extras != expected:
                raise ValueError()
            for entry in entries:
                port_state = entry.find("state")
                if port_state is None:
                    raise ValueError()
                if port_state.get("state") == "open":
                    found_open.append(int(entry.get("portid")))
        except (ValueError, TypeError, ET.ParseError, OSError, subprocess.SubprocessError):
            if not found_open:
                raise refused("port-scan-incomplete", "re-run; the scan must cover every requested port") from None
    if found_open:
        raise refused("port-scan-open", "open public ports: " + ",".join(str(port) for port in sorted(set(found_open))))
    return "port scan: no open port"


def scan_host(job, vm):
    """The port scan. ph-ops repeats it (ops.port_scan), so its date goes to a receipt, best effort. store_address has the address."""
    job.line(port_scan(public_ip(job.target, vm)))
    try:
        if azure.power_state(job.target) != "running":
            raise ValueError("a server that is off has no open port")
        # First the issue that ph-ops opened: with the receipt, its next scan is 7 days away.
        alerts.resolve("port-scan-open", job.target, "ops")
        write_record(job.target, "port-scan", vm["vmId"] + "-" + "-".join(job.stamp()),
                     dict(target=job.target, vm_id=vm["id"], scanned_at=now().isoformat()), create_only=True)
    except Exception:
        job.line("port scan: its date was not stored, so ph-ops scans again in its next run")


def store_address(job, vm):
    """Write the address that ph-ops scans to the tag sf-public-ip, best effort.

    Call it only when no rollback to an older release is possible any more, so never in upgrade, resume or ph-move
    authorize. A release that does not know the tag plans to remove it. Then ph-deploy up to v0.11.0 stops with
    plan-refused in every mode, also in a rollback, and ph-teardown destroy up to v0.12.0 stops with preparatory-plan-deletes.
    """
    try:
        address = public_ip(job.target, vm)
        if vm["tags"].get("sf-public-ip") != address:
            azure.set_public_ip(job.target, address)
    except Exception:
        job.line("port scan: the address was not stored, so ph-ops may not repeat the scan; the next ph-deploy run at this release tries again")


def tag_readback(target, expected):
    tags = azure.vm_tags(target)
    if any(tags.get(key) != value for key, value in expected.items()):
        raise refused("deploy-failed", "tag readback mismatch")
    return tags


def renew_expiry(job):
    """Move the expires tag to 30 days from now: the last step of an approved run that leaves the host in order.

    Runs that emit a manifest or an install-complete record call it just before that, so that a failed write ends the run
    where a new dispatch repeats it. main() covers every other end. A refused run, ph-rotate-age, ph-move and ph-restore
    never renew; a VM that ph-move or ph-restore creates starts with its own 30 days.
    """
    if job.renewed:
        return
    t = job.target
    try:
        until = azure.set_expires(t, now=now())
        if azure.expires(azure.vm_tags(t)) != until:
            raise refused("deploy-failed", "tag readback mismatch")
    except Exception:
        raise refused("deploy-failed", "the VM's expires tag was not renewed; dispatch ph-deploy again at the same release") from None
    job.renewed = True
    job.line("expires: renewed to " + until[:10] + "; ph-ops stops the host after that day unless ph-deploy runs again")
    try:
        alerts.resolve("expires", t, "ops")
    except Exception:
        job.line("the expires issue may still be open; the next ph-ops run closes it")


def emit_manifest(job, sha, tag, source, deadline, *, run_bound=True, rollback=False):
    """run_bound False: this run ends refused, so the handoff reads the saved manifest (--run-id needs a successful run).

    rollback True: the summary's last step is a plain dispatch at the recovery SHA, not finalize_handoff.
    """
    manifest = handoff.manifest(job.target, sha, tag, source)
    text = manifest.decode("ascii").rstrip("\n")
    print("SF_HANDOFF_MANIFEST=" + text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="ascii") as stream:
            stream.write("Handoff manifest:\n\n```json\n" + text + "\n```\n")
    run, _ = job.stamp()
    body = handoff.summary(manifest, deadline, repo=os.environ["GITHUB_REPOSITORY"], run_id=run if run_bound else None,
                           rollback=rollback)
    if summary:
        with open(summary, "a", encoding="ascii") as stream:
            stream.write("\n" + body)
    alerts.open_or_update("owner-trust-step", job.target, sha, "owner-trust-step: " + job.target, body)
    job.line("handoff manifest emitted; owner-trust-step raised")
    return manifest


def live_recovery_until(tags, *, rs):
    try:
        until = timeguard.instant(tags.get("sf-recovery-until"))
    except (ValueError, TypeError):
        raise refused("recovery-expired", "no valid recovery deadline") from None
    if tags.get("sf-recovery-sha") != rs or until <= now():
        raise refused("recovery-expired", "no indefinite recovery authorization")
    return until


# ---------------------------------------------------------------- upgrade, resume, rollback, finalize

def decide(job, opts, tags, entries, last):
    """Return the mode for an existing approved target (6.5 resume rule, 6.8)."""
    sha = job.sha
    approved, rs = tags.get("sf-approved-sha"), tags.get("sf-recovery-sha")
    if opts["finalize_handoff"]:
        if sha != approved:
            raise refused("handoff-unresolved", "finalize_handoff runs at the current sf-approved-sha")
        return "finalize"
    if rs and sha == rs:
        # Issue 83 P-E: finalize removes the recovery tags before it completes the journal, so a completed
        # journal for the approved SHA beside a recovery tag is unexpected; sfctl rollback would die in
        # read_operation as rollback-failed.
        if (last.get("operation") == "upgrade" and last.get("phase") == "complete"
                and last.get("candidate_sha") == approved):
            raise refused("handoff-finalized", "the upgrade to sf-approved-sha is already complete; no rollback")
        return "rollback"
    if (last.get("operation") == "upgrade" and last.get("phase") == "healthy-awaiting-handoff"
            and last.get("candidate_sha") == sha):
        previous = last.get("previous_sha")
        if approved == previous and not rs and not tags.get("sf-recovery-until"):
            return "resume"
        if rs == previous and approved == previous:
            live_recovery_until(tags, rs=previous)
            return "resume"
        if approved == sha and rs == previous:
            return "resume"
    if unresolved(tags, entries):
        raise refused("handoff-unresolved", "finish the previous release's handoff first (finalize_handoff, resume or rollback)")
    if last.get("operation") == "upgrade" and last.get("phase") not in ops.RESOLVED_PHASES:
        if (last.get("phase") == "healthy-awaiting-handoff" and last.get("candidate_sha") == approved and approved
                and not rs and not tags.get("sf-recovery-until") and all(value == approved for value in entries.values())):
            raise refused("previous-upgrade-unresolved",
                          "the handoff to " + approved + " is merged but not finalized: dispatch ph-deploy "
                          "finalize_handoff=true at " + approved)
        raise refused("previous-upgrade-unresolved", "Resolve the previous upgrade/handoff before another upgrade")
    return "reapply" if approved == sha else "upgrade"


def existing(job, opts, vm, names, directory, variables, source, tag):
    t, sha = job.target, job.sha
    tags = vm["tags"]
    approved, rs = tags.get("sf-approved-sha"), tags.get("sf-recovery-sha")
    entries, live = caller_entries(t, source), main_callers(t, source)
    requested = opts.get("vm_size", "")
    if requested and rs and sha == rs:
        raise refused("invalid-input", "vm_size is refused at the recovery SHA: this run can only roll back")
    if (not opts["finalize_handoff"] and rs and sha == rs
            and not (approved == rs and all(value == rs for value in live.values()))):
        # Before any run command. With sf-approved-sha and every caller entry on main back at the recovery SHA, the run
        # may only remove authority, which is allowed after expiry; rollback() checks the journal (issue 83 P-L).
        live_recovery_until(tags, rs=rs)
    prepare(job, vm)
    if job.started_on_wanted_size:
        requested = ""  # the input has done its work, so no mode refuses it any more
    status_value, health, state, proof = host_guard(job, vm)
    if proof == "restore" and opts["allow_stale_backup"]:
        raise refused("invalid-input", "allow_stale_backup is refused for a restored host")
    last = status_value.get("last-op") or {}
    if interrupted_install(job, vm, names, status_value, proof):
        if all(value == sha for value in entries.values()):
            record_complete(job, vm)  # the handoff is merged: only the record is missing, so this run goes on
        elif requested:
            raise refused("invalid-input", "vm_size: the first install is not finished; dispatch ph-deploy without vm_size first")
        elif not opts["finalize_handoff"]:
            return finish_install(job, vm, names, source, tag)
    mode = decide(job, opts, tags, entries, last)
    # As well as decide's check of the dispatch commit, never instead of it: that one stops a run which waited while a later
    # release was installed and handed over.
    if mode in ("upgrade", "reapply") and unresolved(tags, live):
        raise refused("handoff-unresolved", "an ops caller entry changed on main after this run was started; dispatch ph-deploy again")
    job.line("mode: " + mode)
    if requested and mode not in ("upgrade", "reapply"):
        raise refused("invalid-input", "vm_size is refused in the mode " + mode + "; dispatch ph-deploy without it first")
    if mode == "finalize":
        return finalize(job, entries, approved, source)
    if mode == "rollback":
        return rollback(job, opts, vm, live, source, tag, last)
    if mode == "upgrade":
        runcmd.require_source(t)  # before anything changes; _run checks again just before the fetch
    start_services(job, vm)
    if mode in ("upgrade", "reapply"):
        facts = deliver(job, vm, canary=proof != "restore")
        sas_receipt(job, vm, facts)
        job.line("backup credential delivered")
        pre_upgrade_backup(job, opts, vm, proof)
        if "tailnet" in opts["stacks"]:
            apply_tailnet(job)
        if "host" in opts["stacks"]:
            if job.wanted_size is not None and job.wanted_size.lower() != vm["vm_size"].lower():
                resize(job, vm, upgrade=mode == "upgrade")
            receipt = step3_receipt(t, vm["vmId"])
            try:
                terraform.host_apply(t, receipt_custom_data=(receipt or {}).get("custom_data"), render_records=render_records(t),
                                     holds_mint=True, override_replace=opts["override_replace"], working_dir=directory,
                                     variables=variables, completed_installation=completed_installation)
            except context.WorkflowError as exc:
                raise refused("deploy-failed", "host apply: " + cause_of(exc)) from None
            job.line("host applied")
    if mode == "upgrade":
        refresh_maintenance(job)
        run, attempt = job.stamp()
        result = _run(t, "sf-upgrade", ["sfctl", "upgrade", sha, "--run-id", run + "-" + attempt])
        alerts.from_kit_stderr(t, result.stderr, key=sha)
        check_health(job, failed=bool(result.exit_code))
    elif mode == "reapply":
        # A host apply can restart the VM, and its services then need some minutes.
        if "host" in opts["stacks"] and settled_health(t):
            job.line("health: healthy")
        else:
            check_health(job)
    elif not settled_health(t):  # resume: the run that upgraded the host may have stopped before its check
        if rs:
            live_recovery_until(tags, rs=rs)  # after the window a run at the recovery SHA is refused too
        # Only with the recovery tags does a run at the recovery SHA roll back (decide).
        raise refused("deploy-failed", "the upgraded host is not healthy, so this run approves and hands over nothing; " + (
            "dispatch ph-deploy again, or roll back with ph-deploy at the recovery SHA " + rs if rs else
            "dispatch ph-deploy again, or go back by hand: run on the host: sudo " + runcmd.KIT + "/sfctl rollback"))
    scan_host(job, vm)
    if mode == "reapply":
        store_address(job, vm)  # decide: no recovery SHA and no open upgrade
        if (not any(key in tags for key in azure.RECOVERY_TAGS) and all(value == sha for value in entries.values())
                and rolled_back_to(last, sha)):
            close_rollback_alerts(job, sha, last)  # a rollback stopped after its tag removal
        job.line("re-apply at the approved SHA: no upgrade and no change of the approval tags")
        if REAUTHORIZE_RESTORED is True:
            names = record_names(t)
            guid = vm["vmId"]
            if any(name.startswith("reauthorize-" + guid + "-") for name in names):
                # A stop after the re-authorization tag write: before its install-complete record, or between that
                # record and the alert resolution. The VM carries sf-approved-sha (only a re-authorization writes it
                # on this VM), so finish at the approved SHA even when an upgrade has moved it past the SHA the record
                # names; an existing install-complete record is kept, and the alert is resolved either way.
                reauthorized(job, guid, record="install-complete-" + guid + ".json" not in names)
        return
    journal = (runcmd.kit_status(t) or {}).get("last-op") or {}
    if journal.get("operation") != "upgrade" or journal.get("phase") != "healthy-awaiting-handoff" or journal.get("candidate_sha") != sha:
        raise refused("deploy-failed", "journal is not healthy-awaiting-handoff for this SHA")
    previous = journal.get("previous_sha")
    if not isinstance(previous, str) or not re.fullmatch(SHA, previous):
        raise refused("deploy-failed", "journal previous SHA")
    until = publish_tags(job, previous, source)
    renew_expiry(job)
    emit_manifest(job, sha, tag, source, until.isoformat())


def refresh_maintenance(job):
    # Issue 58: a deadline checked once per run is not enough; renew within the 2 h cap.
    azure.set_maintenance(job.target, now() + timeguard.MAINTENANCE_CAP, now=now())


def power_off(job):
    """Deallocate the VM and confirm it."""
    stop = SimpleNamespace(target=job.target, lines=[], sleep=sleep, now=now)
    stopped, at = ops.deallocate(stop)
    for text in stop.lines:
        job.line(text)
    if stopped is not True:
        raise context.WorkflowError("stop-failed", "deallocation not confirmed")
    job.off_since = at


def power_on(job):
    """Start the VM and wait until Azure shows that it runs.

    As in ops.deallocate, a failed request is no evidence: the CLI call can time out before Azure has started the VM.
    """
    job.off_since, failed = None, False
    try:
        azure.start(job.target)
    except context.WorkflowError as exc:
        if exc.reason == "target-fenced":
            raise
        failed = True
    if not runs(job.target, start_failed=failed):
        raise context.WorkflowError("start-failed", "the VM does not run")
    job.backed_up_before_resize = False  # from now on the apps can write, so the backup of this run covers no later stop


def runs(target, *, start_failed=False):
    """True when Azure shows the VM running within five minutes. After a failed start request, a VM that is still off at
    the second look or later is not starting."""
    for attempt in range(HEALTH_POLLS):
        if attempt:
            sleep(30)
        try:
            state = azure.power_state(target)
        except context.WorkflowError:
            continue
        if state == "running":
            return True
        if start_failed and attempt and state in ("deallocated", "stopped"):
            break
    return False


def error_line(job, exc):
    job.line("VM size: " + (str(exc) if isinstance(exc, context.WorkflowError) else type(exc).__name__))


def start_command(target):
    return "gh workflow run ph-power.yml --repo " + os.environ["GITHUB_REPOSITORY"] + " --ref main -f target=" + target + " -f action=start"


def resize(job, vm, *, upgrade):
    """Give the VM its new size while it is deallocated, or bring the host back on the old one and refuse.

    Runs after the pre-upgrade backup. Azure restarts a VM for a new size anyway, and some sizes need a deallocated VM.
    https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/resize-vm
    A run that is cancelled in here leaves the VM on the old or the new size, on or off: the next run starts it and goes on.
    """
    t, old, wanted = job.target, vm["vm_size"], job.wanted_size
    # The upgrade can be the repair, so an unhealthy host gets it first. In a re-apply the new size itself can be the repair.
    was_well = settled_health(t)
    if upgrade and not was_well:
        raise refused("resize-failed", "the host was not healthy before the size change, so this run did not change the size "
                      + old + " and did not switch the host off. Do the upgrade first, without a size change: "
                      "leave out the input vm_size, or set vm_size on main to " + old)
    refresh_maintenance(job)
    job.line("VM size: changing " + old + " to " + wanted + "; the host is off for some minutes")
    job.resizing, written, done = True, False, False
    cause = "Azure did not confirm that the server is off"
    try:
        power_off(job)
        cause = "Azure did not tell which sizes this server can use"
        if wanted.lower() in {size.lower() for size in azure.resize_options(t)}:
            cause, written = "Azure refused the size " + wanted, True
            azure.set_size(t, wanted)
            cause = "the server did not start with the size " + wanted
            power_on(job)
            cause = "the host was not healthy with the size " + wanted + ("" if was_well else ", and it was not healthy before the change")
            done = settled_health(t, booting=True)
        else:
            cause = "Azure does not offer the size " + wanted + " for this server now"
    except Exception as exc:
        error_line(job, exc)
    if not done:
        go_back(job, old, written, cause)
    vm["vm_size"], job.resizing = wanted, False
    refresh_maintenance(job)
    job.line("VM size: " + wanted + "; the host is healthy")


def go_back(job, old, written, cause):
    """Always refuses: the host runs on the old size again, or it is off and the refusal, which is also the alert, says so."""
    t, on = job.target, False
    job.line("VM size: " + cause + "; going back to " + old)
    try:
        refresh_maintenance(job)
    except Exception:
        job.line("maintenance not renewed")
    try:
        if written:
            # Azure can show the new size after a change that failed, so the old one is written again whatever it shows.
            power_off(job)
            azure.set_size(t, old)
        power_on(job)
        on = True
        well = settled_health(t, booting=True)
    except Exception as exc:
        error_line(job, exc)
        well = False
    if not on:
        left_off(job, cause + ", and going back to the size " + old + " failed too")
    job.resizing = False
    text = cause + ". The host runs on the old size " + old + (". " if well else
        ", but it is not healthy: to see why, run on the host: sudo " + runcmd.KIT + "/sfctl health. ")
    if job.power in ("deallocated", "stopped"):
        text += "It was off before this run, so the run stops it again. "
    raise refused("resize-failed", text + RESIZE_ADVICE)


def left_off(job, cause, *, receipt=True):
    """Refuse with the host off: the size that Azure shows, and the command that starts the host again."""
    t, size, known = job.target, None, True
    try:
        if job.off_since is None:
            power_off(job)
    except Exception:
        known = False
    if receipt and job.off_since is not None:
        resize_stop_receipt(job)
        job.power = None  # the host is off and its stop is recorded: nothing is left for restore_power
    try:
        size = (azure.vm_show(t) or {}).get("vm_size")
    except Exception:
        pass
    job.resizing = False
    raise refused("resize-failed", cause + (". THE HOST IS OFF." if known else ". THE HOST DOES NOT RUN, and Azure did not confirm that it is off.")
                  + " Azure shows the size " + (size or "unknown") + " for it. The data disk was not touched. "
                  "NEXT: check the vCPU quota of the subscription and the free capacity of the region. Then start the host: "
                  + start_command(t) + " . "
                  "If it does not start, dispatch ph-deploy with another size in the input vm_size, or change vm_size on main if the "
                  "host file has no allowed_vm_sizes. " + THEN_START + "use the same command")


def resize_stop_receipt(job):
    """Record the stop of a resize that ended with the host off. Without a receipt, ph-ops would report a stop without a
    backup, although the pre-upgrade backup of this run ended just before. When the VM has run again since that backup,
    the receipt asks for one, and ph-ops reports that it is missing. A resize that brings the host back writes none:
    the session of the last ph-power start goes on, with its deadline (ops.session_state, "restarted").
    """
    t = job.target
    op = "-".join(job.stamp())
    try:
        write_record(t, "stop", op, dict(target=t, vm_id=job.vm["id"], stop_operation_id=op, stopped_at=job.off_since.isoformat(),
                                         initialized=not job.backed_up_before_resize, mode="normal"), create_only=True)
    except Exception:
        job.line("stop: the receipt was not written")


def start_on_wanted_size(job, vm):
    """The VM did not start on the size that it has. Try the size that this run wants, once. The data disk is not touched."""
    t, old, wanted = job.target, vm["vm_size"], job.wanted_size
    job.line("VM size: the server did not start with the size " + old + "; trying " + wanted + " once")
    job.resizing = job.start_retry = True
    try:
        power_off(job)
        azure.set_size(t, wanted)
        power_on(job)
    except Exception as exc:
        error_line(job, exc)
        started = False
    else:
        started = True
    if not started:
        try:
            power_off(job)
            azure.set_size(t, old)
        except Exception:
            job.line("VM size: the old size " + old + " was not written again")
        left_off(job, "the server did not start with the size " + old + " and not with the size " + wanted, receipt=False)
    job.resizing = job.start_retry = False
    vm["vm_size"], job.started_on_wanted_size = wanted, True
    job.line("VM size: " + wanted + "; the server started")


def check_health(job, *, failed=False):
    health = runcmd.health(job.target)
    if not failed and isinstance(health, dict) and health.get("healthy") is True:
        job.line("health: healthy")
        return
    last = (runcmd.kit_status(job.target) or {}).get("last-op") or {}
    if last.get("phase") == "rollback-failed":
        raise refused("rollback-failed", "the kit's rollback failed; operator recovery required")
    look = "; to see why, run on the host: sudo " + runcmd.KIT + "/sfctl health"
    if not failed:  # only sfctl upgrade rolls back, and it did not fail here
        raise refused("deploy-failed", "the host is not healthy, and nothing was rolled back" + look)
    if last.get("phase") == "rolled-back" and last.get("candidate_sha") == job.sha:
        raise refused("deploy-failed", "upgrade failed; the kit rolled back")
    raise refused("deploy-failed", "upgrade failed, and the kit recorded no rollback of it" + look)


def pre_upgrade_backup(job, opts, vm, proof):
    t = job.target
    refresh_maintenance(job)
    result = _run(t, "sf-backup-pre-upgrade", ["backup.sh", "--reason", "pre-upgrade", "--target", t, "--vm-id", vm["id"]])
    if result.exit_code == 0:
        if proof == "restore":
            again = runcmd.kit_status(t)
            if runcmd.host_initialized(again, vm["id"], vm["timeCreated"]) != "backup":
                raise refused("deploy-failed", "restored host is not backed up")
            job.proof = "backup"
        job.backed_up_before_resize = True
        job.line("pre-upgrade backup: ok")
        return
    if not opts["allow_stale_backup"] or proof == "restore" or not recent_backup(t, vm):
        raise refused("deploy-failed", "pre-upgrade backup failed")
    job.line("pre-upgrade backup failed; allow_stale_backup with an off-site backup younger than 24 h")


def recent_backup(target, vm):
    return backup_since(target, vm, now() - timedelta(hours=24))


def backup_since(target, vm, start):
    """True when the kit's own receipts show a data backup of this VM that ended at or after start."""
    for name in record_names(target):
        if re.fullmatch(r"[0-9a-f]{32}\.json", name):
            value = read_record(target, name)
            try:
                if (value.get("target") == target and value.get("vm_id") == vm["id"] and value.get("success") is True
                        and value.get("data_backup") is True and start <= timeguard.instant(value["completed_at"]) <= now()):
                    return True
            except (KeyError, ValueError, TypeError):
                continue
    return False


def publish_tags(job, previous, source):
    """6.5 step 10: recovery tags first, then the approved tag; each re-checked and read back."""
    t, sha = job.target, job.sha
    entries = main_callers(t, source)
    tags = azure.vm_tags(t)
    if any(value != previous for value in entries.values()):
        raise refused("tags-changed", "the ops callers moved before the tag write")
    if tags.get("sf-approved-sha") == sha and tags.get("sf-recovery-sha") == previous:
        job.line("tags already published")
        # The host is healthy and approved, and this run writes no authority. Only the handoff is missing, and without
        # its manifest nothing else could finish the upgrade after the deadline. A rollback still needs a live deadline.
        try:
            until = timeguard.instant(tags.get("sf-recovery-until"))
        except (ValueError, TypeError):
            raise refused("recovery-expired", "no valid recovery deadline") from None
        if until <= now():
            job.line("the recovery deadline " + until.isoformat() + " has passed: finish the handoff; a rollback is refused")
        return until
    if tags.get("sf-approved-sha") != previous:
        raise refused("tags-changed", "sf-approved-sha changed before the tag write")
    if tags.get("sf-recovery-sha") is None and tags.get("sf-recovery-until") is None:
        until = now() + timeguard.RECOVERY_CAP
        azure.set_protocol_tags(t, {"sf-recovery-sha": previous, "sf-recovery-until": until.isoformat()})
        tags = tag_readback(t, {"sf-recovery-sha": previous, "sf-recovery-until": until.isoformat()})
    elif tags.get("sf-recovery-sha") != previous:
        raise refused("tags-changed", "a different recovery SHA is present")
    until = live_recovery_until(tags, rs=previous)  # keep an existing deadline; never extend it
    entries = main_callers(t, source)
    tags = azure.vm_tags(t)
    if (any(value != previous for value in entries.values()) or tags.get("sf-approved-sha") != previous
            or tags.get("sf-recovery-sha") != previous):
        raise refused("tags-changed", "state changed before the approved-tag write")
    live_recovery_until(tags, rs=previous)
    azure.set_protocol_tags(t, {"sf-approved-sha": sha})
    tag_readback(t, {"sf-approved-sha": sha, "sf-recovery-sha": previous})
    job.line("tags: sf-recovery-sha, sf-recovery-until and sf-approved-sha published")
    return until


def healthy(health):
    return isinstance(health, dict) and health.get("healthy") is True


def settled_health(target, *, booting=False):
    """Healthy now or within five minutes. Docker starts the services of an unresolved upgrade with the VM, because the kit
    takes no pre-stop backup then, and nothing waits for them.

    booting: the VM has just started, so a look without an answer, from the host or from Azure, counts as not healthy yet,
    within BOOT_WAIT."""
    end = now() + BOOT_WAIT
    for attempt in range(HEALTH_POLLS):
        if attempt:
            sleep(30)
        if not booting:
            if healthy(runcmd.health(target)):
                return True
            continue
        try:
            with runcmd.limited(lambda seconds: min(seconds, BOOT_COMMAND_SECONDS)):
                if healthy(runcmd.health(target)):
                    return True
        except (runcmd.RunCommandTransportError, context.WorkflowError):
            pass
        if now() >= end:
            break
    return False


def clear_recovery(job, approved, recovery_sha, source, *, unhealthy="finalize-unverified"):
    """Issue 83 P-L: remove sf-recovery-sha and sf-recovery-until through the writer-checked azure.py remover.

    Re-reads the tags, the four caller entries at main's head (not the dispatch commit: a queued run must see a
    rollback manifest merged after its dispatch) and the host health immediately before the delete (PR8 rule 18).
    `unhealthy` is the caller's refusal for an unhealthy host: finalize-unverified for finalize, rollback-failed
    (an alerted reason) for the rollback cleanup.
    """
    t = job.target
    tags = azure.vm_tags(t)
    entries = main_callers(t, source)
    if not healthy(runcmd.health(t)):
        raise refused(unhealthy, "the host must be healthy before the recovery tags are removed")
    if any(value != approved for value in entries.values()) or tags.get("sf-approved-sha") != approved:
        raise refused("tags-changed", "state changed before the recovery tag removal")
    # The remover compares only the recovery keys present; an absent sf-recovery-until needs no deadline.
    until = tags.get("sf-recovery-until") if "sf-recovery-until" in tags else now().isoformat()
    try:
        outcome = azure.clear_recovery_tags(t, approved=approved, recovery_sha=recovery_sha, recovery_until=until)
    except context.WorkflowError as exc:
        raise refused("deploy-failed", "recovery tag removal: " + reason_of(exc)) from None
    job.line("tags: sf-recovery-sha and sf-recovery-until " + ("removed" if outcome == "removed" else "already absent"))
    # Pre-PR14 runs opened this key when they stopped at the missing remover.
    alerts.resolve("deploy-failed", t, "recovery-tags-" + approved)


def complete_journal(job, sha, operation_id):
    """Issue 83 P-E: sfctl complete-upgrade ends the rollback window; read back the completed journal."""
    t = job.target
    if context.job() not in COMPLETION_JOBS:
        raise context.WorkflowError("invalid-request", "journal completion job")
    if not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{64}", operation_id) or not re.fullmatch(SHA, sha):
        raise refused("finalize-unverified", "the journal awaiting handoff has no valid operation identity")
    result = _run(t, "sf-complete-upgrade", ["sfctl", "complete-upgrade", sha, "--operation-id", operation_id])
    alerts.from_kit_stderr(t, result.stderr, key=sha)
    if result.exit_code:
        raise refused("deploy-failed", "journal completion failed")
    last = (runcmd.kit_status(t) or {}).get("last-op") or {}
    if (last.get("operation") != "upgrade" or last.get("phase") != "complete" or last.get("candidate_sha") != sha
            or last.get("operation_id") != operation_id):
        raise refused("deploy-failed", "journal completion readback")
    job.line("journal: upgrade to " + sha + " complete")


def finalize(job, entries, approved, source):
    """6.8 finalize_handoff (issue 83 P-E and P-L): verify, remove the recovery tags, then complete the journal.

    Tags go first: after `complete`, a dispatch at sf-recovery-sha would still route to rollback and sfctl rollback
    would fail in read_operation. A stop between the two steps leaves no tags and a journal still awaiting handoff for
    the approved SHA; a rerun completes it. Alerts are resolved only at the end, so a failed finalize keeps them open.
    """
    t = job.target
    if any(value != approved for value in entries.values()):
        raise refused("handoff-unresolved", "the four ops caller entries are not all at sf-approved-sha on main")
    start_services(job, job.vm)
    status_value = runcmd.kit_status(t)
    if not isinstance(status_value, dict):
        # An unreadable status is not "no upgrade journal": that branch would report success over a journal still
        # awaiting handoff once the recovery tags are gone.
        raise refused("finalize-unverified", "kit status unreadable")
    last = status_value.get("last-op") or {}
    health = runcmd.health(t)
    tags = azure.vm_tags(t)
    recovery = any(key in tags for key in azure.RECOVERY_TAGS)
    if last.get("operation") == "upgrade":
        if (not healthy(health) or last.get("candidate_sha") != approved
                or last.get("phase") not in ("healthy-awaiting-handoff", "complete")):
            raise refused("finalize-unverified", "the host must be healthy at the approved SHA")
    else:
        # First install, or a backup or restore overwrote a completed journal: the agent proves the active kit.
        agent_status, _ = runcmd.agent(t, "status")
        if recovery or not healthy(health) or agent_status.get("current") != approved:
            raise refused("finalize-unverified", "no upgrade journal for the approved SHA")
    job.line("finalize_handoff: callers and host verified")
    if recovery:
        # A partial state (only sf-recovery-until, e.g. one lost delete) is removed too: the remover compares only
        # the keys present, and removing them only removes authority.
        previous = last.get("previous_sha")
        if (last.get("phase") != "healthy-awaiting-handoff" or not isinstance(previous, str) or not re.fullmatch(SHA, previous)
                or ("sf-recovery-sha" in tags and tags.get("sf-recovery-sha") != previous)):
            raise refused("finalize-unverified", "the recovery tags do not match the journal awaiting handoff")
        clear_recovery(job, approved, previous, source)
    # Every path re-reads main, not only clear_recovery: a rerun after the tag removal (or a finalize with no upgrade
    # journal) must not complete the journal or close the handoff alerts once main names another SHA.
    if any(value != approved for value in main_callers(t, source).values()):
        raise refused("tags-changed", "the four ops caller entries at main are not all at sf-approved-sha")
    if last.get("operation") == "upgrade" and last.get("phase") == "healthy-awaiting-handoff":
        complete_journal(job, approved, last.get("operation_id"))
    alerts.resolve("owner-trust-step", t, approved)
    # Job.fail keys a refused finalize's alert "finalize-" + job.sha, and decide() holds job.sha at sf-approved-sha.
    alerts.resolve("deploy-failed", t, "finalize-" + approved)
    # The pre-PR14 key: clear_recovery closes it too, but a stop after the tag removal leaves no tags to clear.
    alerts.resolve("deploy-failed", t, "recovery-tags-" + approved)
    for kind in ("handoff-pending", "handoff-expiring", "handoff-expired"):
        alerts.resolve(kind, t, "ops")
    store_address(job, job.vm)  # last: the recovery tags are gone and the journal is complete, so nothing can roll back
    job.line("finalize_handoff: complete")


def rollback(job, opts, vm, entries, source, tag, last):
    t, sha = job.target, job.sha
    tags = azure.vm_tags(t)
    approved = tags.get("sf-approved-sha")
    # The approved tag alone does not prove the kit rolled back: a stop between the
    # recovery-tag and approved-tag writes leaves approved == recovery SHA while the
    # host still runs the candidate (journal unresolved for another SHA).
    on_candidate = (last.get("operation") == "upgrade" and last.get("phase") not in ops.RESOLVED_PHASES
                    and last.get("candidate_sha") != sha)
    needs_recovery = (tags.get("sf-approved-sha") != sha or on_candidate
                      or last.get("operation") == "upgrade" and last.get("phase") not in ops.RESOLVED_PHASES)
    if needs_recovery:
        # Recovery authority is needed; an expired deadline refuses before sfctl rollback.
        live_recovery_until(tags, rs=sha)
    if tags.get("sf-approved-sha") != sha or on_candidate:
        if kit_rolled_back(t, last, sha, approved):
            job.line("rollback: the kit rollback already ran; checking the host")
            start_services(job, vm, rolled_back=True)
            if not settled_health(t):
                raise refused("rollback-failed", "the kit is rolled back but the host is not healthy; to see why, run on the "
                              "host: sudo " + runcmd.KIT + "/sfctl health, then dispatch ph-deploy again")
        else:
            result = _run(t, "sf-rollback", ["sfctl", "rollback"])
            alerts.from_kit_stderr(t, result.stderr, key=sha)
            health = runcmd.health(t)
            if result.exit_code or not healthy(health):
                raise refused("rollback-failed", "sfctl rollback did not return a healthy host")
        tags = azure.vm_tags(t)
        if tags.get("sf-recovery-sha") != sha or main_callers(t, source) != entries:
            raise refused("tags-changed", "state changed before the approved-tag restore")
        live_recovery_until(tags, rs=sha)
        if tags.get("sf-approved-sha") != sha:
            azure.set_protocol_tags(t, {"sf-approved-sha": sha})
            tag_readback(t, {"sf-approved-sha": sha})
            job.line("rollback: sf-approved-sha restored to the recovery SHA")
        else:
            job.line("rollback: host rolled back; sf-approved-sha was already the recovery SHA (no second write)")
    else:
        job.line("rollback: the kit rollback and sf-approved-sha restore already ran; continuing at the manifest step")
    if any(value != sha for value in entries.values()):
        # Tags stay: with approved at the recovery SHA and entries at the candidate, only rollback mode can finish.
        until = live_recovery_until(azure.vm_tags(t), rs=sha)
        emit_manifest(job, sha, tag, source, until.isoformat(), run_bound=False, rollback=True)
        raise refused("rollback-handoff-pending",
                      "merge the rollback manifest via sf-handoff.py --manifest FILE, then re-dispatch ph-deploy at the "
                      "recovery SHA to clear the recovery tags (allowed after sf-recovery-until because it only removes "
                      "authority)")
    start_services(job, vm)
    clear_recovery(job, sha, sha, source, unhealthy="rollback-failed")
    close_rollback_alerts(job, sha, (runcmd.kit_status(t) or {}).get("last-op") or {})
    if approved and approved != sha:
        alerts.resolve("owner-trust-step", t, approved)  # the same alert when a backup replaced the journal
    job.line("rollback: complete")


def rolled_back_to(last, sha):
    return (last.get("operation") == "upgrade" and last.get("phase") == "rolled-back"
            and last.get("previous_sha") == sha)


def kit_rolled_back(target, last, sha, approved):
    """True when an earlier run, or sfctl rollback typed on the host, did the kit part but not the tag write.

    The kit refuses a second rollback (kit-control.py read_operation). Every later backup replaces its finished journal,
    also the pre-stop backup of the run that stopped. The kit takes no backup while an upgrade is unresolved
    (backup-restore.py require_resolved_upgrade), so the agent's active kit is the proof then, as in finalize().
    """
    if last.get("operation") == "backup":
        agent_status, _ = runcmd.agent(target, "status")
        return agent_status.get("current") == sha
    return rolled_back_to(last, sha) and last.get("candidate_sha") == approved


def close_rollback_alerts(job, sha, last):
    """The rollback manifest is merged and the tags are gone: close what the rollback-handoff-pending run opened.

    Idempotent from state: a redispatch at the recovery SHA after a stop between the tag removal and these closes
    runs reapply, which calls this again (issue 83 P-L).
    """
    t = job.target
    alerts.resolve("owner-trust-step", t, sha)
    alerts.resolve("deploy-failed", t, sha)
    alerts.resolve("rollback-failed", t, sha)  # opened by Job.fail (key job.sha) if the cleanup found the host unhealthy
    candidate = last.get("candidate_sha")
    if rolled_back_to(last, sha) and isinstance(candidate, str) and re.fullmatch(SHA, candidate) and candidate != sha:
        alerts.resolve("owner-trust-step", t, candidate)  # the forward handoff that will not happen


# ---------------------------------------------------------------- first install (6.6)

def select_path(job, vm, directory):
    """6.6 path selection; reads only."""
    t = job.target
    if vm is not None and "sf-approved-sha" in vm["tags"]:
        return "upgrade", record_names(t)
    guidance = "approved ph-restore or recovery; first install never runs over retained data"
    try:
        active = config.target(t).get("status") == "active"
    except config.ConfigError:
        active = False
    names = record_names(t)
    complete = any(name.startswith("install-complete-") for name in names)
    # Backup evidence: ph-ops/ph-deploy backup-* receipts and the kit's own <backup_id>.json receipts
    # (kit/backup-restore.py; the names ops.read_receipts reads).
    backups = any(name.startswith("backup-") or re.fullmatch(r"[0-9a-f]{32}\.json", name) for name in names)
    if (REAUTHORIZE_RESTORED is True and vm is not None and active and complete
            and not any(key in vm["tags"] for key in ("sf-approved-sha", *azure.RECOVERY_TAGS))
            and "install-complete-" + vm["vmId"] + ".json" not in names):
        # Issue 83 P-T: an approved installation whose VM was rebuilt and restored.
        return "reauthorize", names
    if not active or complete:
        raise refused("restore-required", guidance)
    if vm is None:
        if (backups or any(name.startswith(("stop-", "start-", "sas-", "install-")) for name in names)
                and not removed_uninitialized(t, names)):
            raise refused("restore-required", guidance)
        addresses = terraform.tf(directory, "state", "list", target=t, identity="deploy", side="target").splitlines()
        in_state = any("azurerm_managed_disk.data" in address for address in addresses)
        disks = host_disks(t)
        if in_state or disks:
            # Issue 137: a host apply that failed before the VM existed leaves its render record and at most the empty disk.
            job.unused_disk = never_attached_disk(disks)
            state_disk = state_data_disk(directory, t) if in_state else None
            if not (state_disk and (job.unused_disk and str(disks[0].get("id")).lower() == state_disk or not disks)
                    and never_held_data(t, names, removed_after_join(t, names))
                    and any(re.fullmatch(r"render-[0-9]+-[0-9]+\.json", name) for name in names)):
                raise refused("restore-required", guidance)
            job.line("first install: continuing after a host apply that created no VM; the data disk "
                     + ("was never attached" if disks else "is gone"))
        return "fresh", names
    guid = vm["vmId"]
    # A joined record of this VM means this install wrote the backups: the nightly timer runs from bootstrap.sh on, and a
    # run can stop between the first backup and its backed-up record.
    if backups and not any("install-phase-" + guid + "-" + phase + ".json" in names for phase in ("joined", "backed-up")):
        raise refused("restore-required", guidance)
    if "install-" + guid + ".json" in names or any(re.fullmatch(r"render-[A-Za-z0-9_-]+\.json", name) for name in names):
        return "resume", names
    raise refused("restore-required", guidance)


def pin(job, result, digest):
    """require_agent then pin_recipient; retry-later from either (cloud-init still running, agent busy) is polled."""
    t = job.target
    for attempt in range(PIN_POLLS):
        try:
            runcmd.require_agent(t, digest)
            return azure.pin_recipient(t, result, now=now())
        except context.WorkflowError as exc:
            if exc.outcome != "retry-later":
                raise
            if attempt == PIN_POLLS - 1:
                raise refused("retry-later", "re-run the approved deployment; the install is resumable") from None
            sleep(60)


def join_receipt(job):
    """Issue 83 P-F: re-verify the applied policy, then have the host write its single-use join-tailnet policy receipt.

    Returns the receipt path, or None when this job may not ask for one or the host writer fails (the caller refuses
    tailnet-join-receipt-unavailable before any join key is minted). A failed readback raises tailnet-policy-unverified.
    """
    t = job.target
    if context.job() not in JOIN_RECEIPT_JOBS:
        return None
    verify_applied_policy(job)  # rule 18: an install can spend an hour between the apply and the join
    h = job.policy_sha256
    if not _hex64(h) or job.applied_policy_sha256 != h:
        return None
    run, attempt = job.stamp()
    try:
        result = _run(t, "sf-join-receipt", ["sfctl", "join-receipt", "--policy-sha256", h, "--applied-policy-sha256", h,
                                             "--run-id", run + "-" + attempt])
    except runcmd.RunCommandTransportError:
        job.transport_failed = True
        return None
    except (context.WorkflowError, ValueError):
        return None
    if runcmd.json_line(result) != {"path": JOIN_RECEIPT_PATH, "policy_sha256": h}:
        return None
    job.line("join-tailnet policy receipt written")
    return JOIN_RECEIPT_PATH


# Issue 83 P-U: the joined node, as sfctl join-tailnet reports it (best effort); teardown deletes only recorded nodes.
TAILNET_NODE_ID = r"[A-Za-z0-9_-]{1,64}"
TAILNET_DNS_NAME = r"[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net"


def record_tailnet_node(job, vm, result):
    """Record the tailnet node of this VM with mint, best effort: it runs after the joined phase and never stops the install.

    An absent or invalid node line, a failed write or a conflicting record records nothing; a destroy then leaves the
    device to the operator (teardown.delete_device reports operator-pending without this VM's record).
    """
    line = runcmd.json_line(result)
    if (line is None or set(line) != {"tailnet_node_id", "dns_name"}
            or not isinstance(line["tailnet_node_id"], str) or not re.fullmatch(TAILNET_NODE_ID, line["tailnet_node_id"])
            or not isinstance(line["dns_name"], str) or not re.fullmatch(TAILNET_DNS_NAME, line["dns_name"])):
        job.line("tailnet node: unrecorded")
        return False
    run, attempt = job.stamp()
    guid = vm["vmId"]
    try:
        write_record(job.target, "tailnet-node", guid, dict(vm_id=guid, node_id=line["tailnet_node_id"], dns_name=line["dns_name"],
                                                            run_id=run, attempt=attempt), compare=("vm_id", "node_id"))
    except Exception:
        job.line("tailnet node: unrecorded (the record write failed)")
        return False
    job.line("tailnet node: recorded")
    return True


def record_rebuilt_node(job, guid):
    """Issue 128: the rebuild job holds no mint, so the re-authorization of the restored VM records its node, best effort."""
    try:
        if "tailnet-node-" + guid + ".json" in record_names(job.target):
            return
        result = _run(job.target, "sf-tailnet-node", ["sfctl", "tailnet-node"])
    except Exception:
        job.line("tailnet node: unrecorded (the host did not answer)")
        return
    record_tailnet_node(job, {"vmId": guid}, result)


def install_settings(target, variables):
    """The configure-install flags that come from configuration, checked before anything changes in Azure.

    apps and the schedule are the host variables, with the defaults of terraform/stacks/host/variables.tf. The fixture
    repository, the model and the provider of Hermes are in the instance file only: Terraform does not know them.
    """
    instance = config.instance()
    apps, shutdown, zone = (variables.get(key, default) for key, default in
                            (("apps", ["paperclip", "hermes"]), ("shutdown_time", "2200"), ("timezone", "UTC")))
    values = {"--timezone": zone,
              "--shutdown-time": shutdown[:2] + ":" + shutdown[2:] if isinstance(shutdown, str) else None,
              # Reversed: the allowlist takes paperclip,hermes in this order only.
              "--apps": ",".join(sorted(set(map(str, apps)), reverse=True)) if isinstance(apps, list) else None,
              "--fixture-repository": instance.get("fixture_repository"), "--hermes-model": instance.get("hermes_model")}
    for flag, value in values.items():
        if not isinstance(value, str) or not re.fullmatch(runcmd.INSTALL_SETTINGS[flag], value):
            raise context.WorkflowError("instance-setting-missing", flag[2:].replace("-", "_"))
    provider, resource = instance.get("hermes_provider", "openai"), instance.get("hermes_azure_resource")
    chosen = {"--hermes-provider": provider}
    if provider == "azure-openai" or resource is not None:
        chosen["--hermes-azure-resource"] = resource
    for flag, value in chosen.items():
        if (not isinstance(value, str) or not re.fullmatch(runcmd.INSTALL_PROVIDER_SETTINGS[flag], value)
                or flag == "--hermes-azure-resource" and provider != "azure-openai"):
            raise context.WorkflowError("instance-setting-missing", flag[2:].replace("-", "_"))
    if provider != "openai":
        values.update(chosen)
    # Azure and the host follow the host file; the guards and ph-ops read the instance file first.
    if (ops.setting(target, "shutdown_time", default="2200"), ops.setting(target, "timezone", default="UTC")) != (shutdown, zone):
        raise refused("schedule-mismatch", "shutdown_time and timezone must be the same in config/instance.tfvars.json and "
                      "config/host-" + target + ".tfvars.json")
    return values


def configure_install(job, vm, settings):
    """Write the host settings (safe to repeat). Returns {"hostname": the tailnet name or None, "missing": secret names}.

    None proves that the host is not logged in to a tailnet. On any other unusable Tailscale status the host refuses, so
    that no second join key is made.
    """
    argv = ["sfctl", "configure-install", "--target", job.target, "--vm-id", vm["id"]]
    for flag, value in settings.items():
        argv += [flag, value]
    line = runcmd.json_line(_run(job.target, "sf-configure-install", argv))
    if (line is None or set(line) != {"hostname", "missing"}
            or line["hostname"] is not None and not (isinstance(line["hostname"], str) and re.fullmatch(TAILNET_DNS_NAME, line["hostname"]))
            or not isinstance(line["missing"], list) or any(name not in SECRETS for name in line["missing"])):
        raise refused("install-settings-refused", "the host did not accept its settings; close any open sfctl secret set prompt, "
                      "run sfctl recover on the host if sfctl status shows a backup that was cut off, "
                      "check that Ubuntu knows the timezone name, that HTTPS certificates are on in the tailnet and that a "
                      "joined host shows as connected with tag:pcpilot in the Tailscale admin console, then re-run the "
                      "approved deployment")
    if line["hostname"] is not None:
        job.power = "running"  # joined: it stays on (first_install)
    return line


def sas_due(target, vm, names):
    """True unless the newest valid SAS receipt of this VM (the checks of ph-ops) lasts longer than SAS_MARGIN."""
    valid = []
    for name in names:
        if name.startswith("sas-"):
            try:
                valid.append(ops.sas_receipt_times(read_record(target, name), target, vm, now()))
            except (context.WorkflowError, KeyError, ValueError, TypeError):
                continue
    return not valid or max(valid)[1] <= now() + SAS_MARGIN


def require_operator_input(job, host):
    """The planned stop of a first install: a person sets the secrets on the joined host, then dispatches again."""
    if host["hostname"] is None:
        raise refused("tailnet-hostname-unknown", "the host joined earlier but is logged out of the tailnet now; check it in "
                      "the Tailscale admin console, then re-run the approved deployment")
    if not host["missing"]:
        return
    renew_expiry(job)  # a planned stop that leaves the VM on: an old date must not stop it before the person is done
    job.line("The host is ready for its secrets. Run these commands on a computer in the tailnet, then approve the new run:")
    for name in host["missing"]:
        job.line("tailscale ssh admin@" + host["hostname"] + " -t sudo " + runcmd.KIT + "/sfctl secret set " + name)
    job.line("gh workflow run " + job.workflow + " --repo " + os.environ["GITHUB_REPOSITORY"] + " --ref main -f target=" + job.target)
    raise refused("operator-secrets-required", "set " + " and ".join(host["missing"]) + " on the host, then dispatch again; "
                  "this stop is planned and the VM stays on")


def first_install(job, opts, vm, names, directory, variables, source, tag, path, settings):
    t, sha = job.target, job.sha
    if opts["stacks"] != STACKS:
        raise refused("invalid-input", "first install requires stacks=tailnet,host")
    if vm is not None:
        phases_done(t, vm["vmId"], sha, names)  # an install at another release refuses before anything changes
        try:
            prepare(job, vm)
        finally:
            if "install-phase-" + vm["vmId"] + "-joined.json" in names:
                # The operator needs a joined host on, and ph-power refuses it until it is approved: whatever stops this
                # run, leave it on until the daily shutdown, also when this run started it or its start takes too long.
                job.power = "running"
    pre = vm
    job.line("first install: " + path + "; VM " + ("absent" if pre is None else "present"))
    apply_tailnet(job, first_install=True)
    receipt = step3_receipt(t, pre["vmId"]) if pre else None
    try:
        result = terraform.host_apply(t, receipt_custom_data=(receipt or {}).get("custom_data"), render_records=render_records(t),
                                      holds_mint=True, override_replace=opts["override_replace"], working_dir=directory,
                                      variables=variables, completed_installation=completed_installation)
    except context.WorkflowError as exc:
        if reason_of(exc) == "orphan-vm":
            raise
        raise refused("deploy-failed", "host apply: " + cause_of(exc)) from None
    vm = azure.vm_show(t)
    if vm is None or vm["vmId"] != result.apply_vm_id:
        raise context.WorkflowError("invalid-state", "post-apply VM identity mismatch")
    if not job.maintenance:
        job.vm, job.power = vm, "running"  # a fresh VM's previous power counts as running
        job.maintenance = True  # before the write, as in prepare
        azure.set_maintenance(t, now() + timeguard.MAINTENANCE_CAP, now=now())
    job.vm = vm
    guid = vm["vmId"]
    digest = result.rendered_agent_sha256 if result.custom_data_source == "fresh-render" else result.derived_agent_sha256
    run, attempt = job.stamp()
    write_record(t, "install", guid, dict(vm_id=guid, custom_data=result.custom_data, agent_sha256=digest,
                                         source=result.custom_data_source, run_id=run, attempt=attempt,
                                         new_data_disk=new_data_disk(job, result)),
                 compare=("vm_id", "custom_data", "agent_sha256"))
    job.line("step-3 receipt recorded")
    outcome = pin(job, result, digest)
    job.line("recipient pin: " + outcome["outcome"])
    refresh_maintenance(job)  # the pin may have waited for most of an hour
    names = record_names(t)
    done = phases_done(t, guid, sha, names)
    if "pinned" not in done:
        write_phase(job, guid, "pinned")
    if "fetched" in done:
        agent_status, _ = runcmd.agent(t, "status")
        if agent_status.get("current") != sha:
            raise refused("install-records-disagree", "fetched phase recorded but the host is not at this SHA")
    else:
        fetched = runcmd.agent(t, "fetch", sha, "--prepare-only")
        if fetched.get("prepared") is not True:
            raise refused("deploy-failed", "fetch --prepare-only did not prepare")
        write_phase(job, guid, "fetched")
    # Before the SAS and the join key exist: a host that refuses its settings gets neither. In every run, because the
    # settings on main can change between two runs; bootstrap.sh below applies them.
    host = configure_install(job, vm, settings)
    if "delivered" not in done or sas_due(t, vm, names):
        facts = deliver(job, vm, canary=False)
        sas_receipt(job, vm, facts)
        if "delivered" not in done:
            write_phase(job, guid, "delivered")
    recipient = runcmd.agent(t, "recipient")
    live = azure.vm_show(t) or {}
    try:
        envelope.check_recipient(live.get("tags", {}).get("sf-delivery-recipient"), guid, recipient)
    except envelope.RecipientMismatch:
        raise refused("recipient-mismatch", "approved rebuild required") from None
    joining = dict(vm_guid=guid, sha=sha, run_id=run, attempt=attempt)
    if "joined" not in done and host["hostname"] is not None:
        # An earlier run joined this host and stopped before its record: no new key.
        write_record(t, "install-joining", guid, joining, compare=("vm_guid",))
        write_phase(job, guid, "joined")
        record_rebuilt_node(job, guid)
    elif "joined" not in done:
        # Issue 83 P-F: the receipt before the key, so a failed writer leaves no unusable preauthorized key in state.
        receipt_path = join_receipt(job)
        if receipt_path is None:
            raise refused("tailnet-join-receipt-unavailable", "the host receipt writer failed; the install is resumable")
        # Issue 133: from here on the host can be reached and used even if this run dies before the joined checkpoint.
        write_record(t, "install-joining", guid, joining, compare=("vm_guid",))
        key = join_key(job, recipient)
        result_join = _run(t, "sf-join-tailnet", ["sfctl", "join-tailnet", "--policy-receipt", receipt_path], protected=key)
        if result_join.exit_code:
            raise refused("deploy-failed", "join-tailnet failed")
        job.power = "running"
        write_phase(job, guid, "joined")  # the joined checkpoint never waits on the best-effort node record
        record_tailnet_node(job, vm, result_join)
        host = configure_install(job, vm, settings)  # stores the tailnet name
    require_operator_input(job, host)
    refresh_maintenance(job)
    result_init = _run(t, "sf-bootstrap", ["bash", runcmd.KIT + "/bootstrap.sh", "--non-interactive", "/data"])
    if result_init.exit_code:
        raise refused("deploy-failed", "kit bootstrap failed; to see the error, run on the host: sudo bash " + runcmd.KIT
                      + "/bootstrap.sh --non-interactive /data")
    if "initialized" not in done:
        write_phase(job, guid, "initialized")
    refresh_maintenance(job)  # the bootstrap, and Azure's delay after each command, may have used most of it
    start_services(job, vm)
    check_health(job)
    scan_host(job, vm)
    # In every run: a backup of an earlier run may hold older settings.
    result_backup = _run(t, "sf-backup-first", ["backup.sh", "--reason", FIRST_BACKUP_REASON, "--target", t, "--vm-id", vm["id"]])
    if result_backup.exit_code:
        raise refused("deploy-failed", "first backup failed")
    job.proof = "backup"
    if "backed-up" not in done:
        write_phase(job, guid, "backed-up")
    tags = azure.vm_tags(t)
    if "sf-approved-sha" in tags or any(key in tags for key in ("sf-recovery-sha", "sf-recovery-until")):
        raise refused("tags-changed", "protocol tags appeared during the first install")
    azure.set_protocol_tags(t, {"sf-approved-sha": sha})
    tag_readback(t, {"sf-approved-sha": sha})
    complete_install(job, vm, source, tag)


def complete_install(job, vm, source, tag):
    """The last steps of a first install. The record comes last: without it, the next run repeats them (finish_install)."""
    store_address(job, vm)
    renew_expiry(job)
    emit_manifest(job, job.sha, tag, source, (now() + timeguard.RECOVERY_CAP).isoformat())
    record_complete(job, vm)


def record_complete(job, vm):
    run, attempt = job.stamp()
    write_record(job.target, "install-complete", vm["vmId"], dict(sha=job.sha, run_id=run, attempt=attempt), compare=("sha",))
    job.line("installation complete")


def interrupted_install(job, vm, names, status_value, proof):
    """True only for a first install that stopped between its approval tag and its install-complete record.

    Every phase record names this VM and this SHA, which no restored or moved VM has. A host that was ever upgraded,
    restored in place or fenced is not one either; each pre-upgrade backup leaves a receipt, also after a rollback.
    """
    t, guid, tags = job.target, vm["vmId"], vm["tags"]
    phases = ["install-phase-" + guid + "-" + phase + ".json" for phase in PHASES]
    if (tags.get("sf-approved-sha") != job.sha or any(key in tags for key in azure.RECOVERY_TAGS) or proof != "backup"
            or "install-complete-" + guid + ".json" in names or not {"install-" + guid + ".json", *phases} <= set(names)
            or any(name.startswith(("move-fence-", "reauthorize-")) for name in names)
            or (status_value.get("last-op") or {}).get("operation") in ("upgrade", "restore") or status_value.get("last-restore")):
        return False
    return (all(read_record(t, name).get("sha") == job.sha for name in phases)
            and all(read_record(t, name).get("reason") != "pre-upgrade" for name in names if re.fullmatch(r"[0-9a-f]{32}\.json", name)))


def finish_install(job, vm, names, source, tag):
    """Repeat the last checks and steps of an interrupted first install; every step is safe to repeat."""
    t, sha = job.target, job.sha
    job.line("first install: finishing after its approval tag; it applies no merged configuration change")
    job.power = "running"  # as first_install: ph-power cannot start this host before the handoff
    start_services(job, vm)
    if sas_due(t, vm, names):
        sas_receipt(job, vm, deliver(job, vm, canary=True))  # no backup follows that would prove the new SAS
        job.line("backup credential delivered")
    check_health(job)
    scan_host(job, vm)
    tags = azure.vm_tags(t)
    if tags.get("sf-approved-sha") != sha or any(key in tags for key in azure.RECOVERY_TAGS):
        raise refused("tags-changed", "protocol tags changed before the first install was finished")
    complete_install(job, vm, source, tag)


# ---------------------------------------------------------------- restored-VM re-authorization (issue 83 P-T)

def reauthorize(job, opts, vm, names, source, tag):
    """Write sf-approved-sha on a restored VM at the release main's four ops caller entries name.

    Read-only gates first; then the first data backup (ADR: tag only after the first off-site backup), the kit at
    job.sha with its journal completed before the tag write (no recovery tags exist, so nothing can roll back and a
    rerun stays idempotent), the port scan, and a re-check immediately before the write. No recovery tags, no
    manifest and no owner-trust step.
    """
    t, sha, guid = job.target, job.sha, vm["vmId"]
    # main_callers (main's head, not the dispatch commit): the approval is what main names now, here and before the write.
    if any(value != sha for value in main_callers(t, source).values()):
        raise refused("reauthorize-release-mismatch", "all four ops caller entries on main must name this release's SHA")
    prepare(job, vm)  # the restored VM is usually deallocated; the agent answers only on a running VM
    recipient = runcmd.agent(t, "recipient")
    live = azure.vm_show(t) or {}
    try:
        envelope.check_recipient(live.get("tags", {}).get("sf-delivery-recipient"), guid, recipient)
    except envelope.RecipientMismatch:
        raise refused("recipient-mismatch", "approved rebuild required") from None
    status_value, _, _, proof = host_guard(job, vm)
    last = status_value.get("last-op") or {}
    own = (last.get("operation") == "upgrade" and last.get("phase") == "healthy-awaiting-handoff"
           and last.get("candidate_sha") == sha)
    if not own and last.get("phase") not in ops.RESOLVED_PHASES:
        raise refused("previous-upgrade-unresolved", "the restored host's last operation is unresolved")
    if proof not in ("restore", "backup") or (own and proof != "backup"):
        raise refused("deploy-failed", "the restored host has no restore or backup proof for this VM")
    agent_status, _ = runcmd.agent(t, "status")
    current = agent_status.get("current")
    if current is None:
        raise refused("deploy-failed", "the agent reports no active kit")
    if not own and current != sha:
        runcmd.require_source(t)  # before a credential, a backup or the upgrade; _run checks again just before the fetch
    job.line("re-authorize: callers, recipient and restored host verified")
    start_services(job, vm, fenced=True)
    if not own:
        facts = deliver(job, vm, canary=False)
        sas_receipt(job, vm, facts)
        job.line("backup credential delivered")
        pre_upgrade_backup(job, {"allow_stale_backup": False}, vm, proof)
    if own or current != sha:
        if not own:
            refresh_maintenance(job)
            run, attempt = job.stamp()
            result = _run(t, "sf-upgrade", ["sfctl", "upgrade", sha, "--run-id", run + "-" + attempt])
            alerts.from_kit_stderr(t, result.stderr, key=sha)
            check_health(job, failed=bool(result.exit_code))
        else:
            check_health(job)
        journal = (runcmd.kit_status(t) or {}).get("last-op") or {}
        if (journal.get("operation") != "upgrade" or journal.get("phase") != "healthy-awaiting-handoff"
                or journal.get("candidate_sha") != sha):
            raise refused("deploy-failed", "journal is not healthy-awaiting-handoff for this SHA")
        complete_journal(job, sha, journal.get("operation_id"))
    else:
        check_health(job)
    scan_host(job, vm)
    tags = azure.vm_tags(t)
    entries = main_callers(t, source)
    if (tags.get("sf-approved-sha") not in (None, sha) or any(key in tags for key in azure.RECOVERY_TAGS)
            or any(value != sha for value in entries.values())):
        raise refused("tags-changed", "state changed before the re-authorization tag write")
    run, attempt = job.stamp()
    # Keyed by SHA: the write-once record precedes the tag write, so one left by a stop before the tag at an earlier
    # release must not block this one.
    write_record(t, "reauthorize", guid + "-" + sha, dict(sha=sha, vm_id=guid, run_id=run, attempt=attempt),
                 compare=("sha",))
    azure.set_protocol_tags(t, {"sf-approved-sha": sha})
    tag_readback(t, {"sf-approved-sha": sha})
    job.line("tags: sf-approved-sha published for the restored VM")
    store_address(job, vm)
    reauthorized(job, guid)


def reauthorized(job, guid, *, record=True):
    """The last two re-authorization steps; existing() repeats them after a stop between the tag write and the alert.

    record=False when the install-complete record already exists: it is kept as written, and only the alert is resolved.
    """
    t = job.target
    if record:
        run, attempt = job.stamp()
        write_record(t, "install-complete", guid, dict(sha=job.sha, run_id=run, attempt=attempt), compare=("sha",))
    record_rebuilt_node(job, guid)
    alerts.resolve("restore-pending", t, "restore-" + guid)
    job.line("re-authorization complete")


# ---------------------------------------------------------------- entry points

def check_receipt_account():
    # P-E: the variable holds the source account until the switch branch merges, then the destination account.
    expected = config.vault_for(os.environ.get("SF_TARGET", ""), purpose="backups")["receipt_account"]
    if os.environ.get("SF_RECEIPT_ACCOUNT") != expected:
        raise context.WorkflowError("invalid-state", "receipt-account-mismatch", "set SF_RECEIPT_ACCOUNT to " + expected)


def main():
    install_signal_handler()
    job = Job(os.environ.get("SF_TARGET", ""), "ph-deploy.yml")

    def body(job):
        context.require_host(job.target)
        opts = read_inputs()
        verified = selfref.verify()
        job.sha, source = verified["workflow_sha"], verified["workflow_repository"]
        # A finalize run keys its alerts apart from the other runs at the same SHA, so that its success closes only
        # its own deploy-failed alerts, never a reapply's host-apply or port-scan failure.
        job.alert_key = ("finalize-" if opts["finalize_handoff"] else "") + job.sha
        lines = guards(job, opts)
        check_receipt_account()
        variables = config.load_host_variables(job.target)
        guard_always_on(job.target, variables)
        with host_stack(job.target) as directory:
            vm = azure.vm_show(job.target)
            path, names = select_path(job, vm, directory)
            if path != "upgrade" and opts["finalize_handoff"]:
                raise refused("handoff-unresolved", "finalize_handoff needs an approved installation")
            if path == "reauthorize" and opts["allow_stale_backup"]:
                raise refused("invalid-input", "allow_stale_backup is refused for a restored host")
            if path not in ("upgrade", "reauthorize") and opts["stacks"] != STACKS:
                raise refused("invalid-input", "first install requires stacks=tailnet,host")
            size, reason = host_size(variables, vm, opts["vm_size"])
            if opts["vm_size"] and path != "upgrade":
                raise refused("invalid-input", "vm_size is only for a host that is installed and approved; here the host file sets the size")
            variables = sized(variables, vm, opts["vm_size"])
            if path == "upgrade" and "host" in opts["stacks"] and not opts["finalize_handoff"]:
                if "vm_size" not in vm:
                    raise context.WorkflowError("invalid-state", "VM size", "Azure did not return the size of the server; dispatch again")
                job.wanted_size = size
            if reason:
                job.line(reason)
            guard_always_on_ready(job.target, variables, path, source)
            settings = install_settings(job.target, variables) if path in ("fresh", "resume") else None
            guard_plan(job, opts, vm, names, directory, variables, path)
            for line in lines:
                job.line(line)
            tag = None if opts["finalize_handoff"] else release_tag(job.sha, source)
            if path == "upgrade":
                existing(job, opts, vm, names, directory, variables, source, tag)
            elif path == "reauthorize":
                reauthorize(job, opts, vm, names, source, tag)
                if variables.get("always_on") is True:
                    job.line("always_on: this run did not change Azure's daily shutdown; dispatch ph-deploy once more to turn it off")
            else:
                first_install(job, opts, vm, names, directory, variables, source, tag, path, settings)
            renew_expiry(job)
    run_job(job, body)


def rotate_age():
    install_signal_handler()
    job = Job(os.environ.get("SF_TARGET", ""), "ph-rotate-age.yml")

    def body(job):
        t = job.target
        context.require_host(t)
        fingerprint = ops.event_input("fingerprint")
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise refused("invalid-input", "fingerprint")
        instance = config.instance()
        recipient, configured = instance.get("age_recipient"), instance.get("age_fingerprint")
        if not recipient or not configured:
            raise refused("fingerprint-missing", "age_recipient and age_fingerprint are required")
        try:
            merged = configured == fingerprint and envelope.fingerprint(recipient) == fingerprint
        except ValueError:
            merged = False
        if not merged:
            raise refused("rotation-config-not-merged", "merge the instance configuration carrying the new recipient to main, then dispatch ph-rotate-age again")
        check_receipt_account()
        vm = azure.vm_show(t)
        if vm is None:
            raise context.WorkflowError("invalid-state", "vm-absent")
        job.alert_key = "rotate-" + fingerprint[:16]
        prepare(job, vm)
        host_guard(job, vm, allow_restore=False)
        facts = deliver(job, vm, canary=True)
        run, attempt = job.stamp()
        write_record(t, "age-rotation", fingerprint + "-" + run + "-" + attempt, dict(
            target=t, fingerprint=fingerprint, vm_id=vm["id"], vm_guid=vm["vmId"],
            recipient_fp=envelope.fingerprint(facts["recipient"]), run=run, attempt=attempt,
            completed_at=now().isoformat()), create_only=True)
        job.line("age recipient rotated; canary passed; receipt written")
    run_job(job, body)
