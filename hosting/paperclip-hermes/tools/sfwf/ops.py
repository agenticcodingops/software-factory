"""Ops duties with one per-target SHA decision and an immutable host proof per run.

Later workflows may import host_state and host_initialized without changing them.
Kit health has no installed-service inventory; status last-backup/last-op proves
initialization (kit/kit-control.py status, kit/backup-restore.py publish_backup).
All credentials remain on encryption stdin; only Ciphertext reaches RunCommand.

Interfaces and live assumptions:
https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command-managed
https://learn.microsoft.com/en-us/rest/api/storageservices/create-user-delegation-sas
https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage
https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage
https://docs.github.com/en/rest/repos/contents#get-repository-content
https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event
https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations
https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#inputs-context
https://docs.python.org/3/library/tempfile.html
https://docs.python.org/3/library/zoneinfo.html
https://docs.python.org/3/library/inspect.html#inspect.signature
https://docs.python.org/3/library/datetime.html
Pinned kit contract sources (read locally, never downloaded):
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/README.md
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/kit-control.py
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/backup-restore.py
"""

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import inspect
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.parse
from zoneinfo import ZoneInfo

from . import alerts, azure, callers, config, context, cost, envelope, opscheck
from . import receipts, runcmd, selfref, status, timeguard

# kit/kit-control.py: RESOLVED_PHASES and RECOVERY_PHASES; ast-checked in tests.
RESOLVED_PHASES = {"complete", "rolled-back", "prepare-failed"}
RECOVERY_PHASES = {"installing", "healthy-awaiting-handoff", "rollback-failed", "creating-rollback-point",
                   "restored-services-started", "preparation-restarting"}
BACKUP_FIELDS = ("target", "vm_id", "blob", "sha256", "size", "backup_id", "completed_at",
                 "success", "data_backup", "stop_operation_id")


def gate_window_open():
    """PR3 owns the latch; absence and errors mean deallocate-only."""
    try:
        value = context.gate_window_open()
        return value if type(value) is bool else True
    except Exception:
        return True


def setting(target, key, *, default=None):
    values = config.instance()
    if key in values:
        return values[key]
    try:
        return config.load(f"config/host-{target}.tfvars.json").get(key, default)
    except config.ConfigError:
        return default


def number(value, *, positive=False):
    if type(value) not in (float, int) or not math.isfinite(value) or positive and value <= 0:
        raise ValueError("invalid numeric setting")
    return value


def configured(target, key, default):
    value = setting(target, key)
    return default if value is None else number(value, positive=True)


def event_input(key):
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return None
    try:
        value = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        return value.get("inputs", {}).get(key)
    except (OSError, ValueError, KeyError, AttributeError):
        return None


def host_state(status, health, vm_resource_id, vm_time_created):
    """Return immutable duty state and PR2's backup/restore proof, never health proof."""
    proof = runcmd.host_initialized(status, vm_resource_id, vm_time_created)
    return ("uninitialized" if proof is None else
            "healthy" if isinstance(health, dict) and health.get("healthy") is True else "unhealthy", proof)


def host_initialized(state):
    return state != "uninitialized"


def account():
    return config.instance()["prefix"] + "backups"


def operation():
    return "-".join(context.stamp()[:2])


def write_receipt(target, kind, key, record):
    return azure.blob_write(target, account(), "backups", receipts.naming(target, kind, key), record, identity="ops")


def read_receipts(target):
    """Download bounded JSON receipts only; listed names are untrusted data.

    CLI download output is a live-probe assumption. The transport consumes its
    JSON result; only the temporary file is parsed, never a backup archive.
    """
    prefix = f"receipts/{target}/"
    result = []
    def unparseable(name):
        if re.fullmatch(r"sas-[A-Za-z0-9_-]+\.json", name[len(prefix):]):
            result.append((name[len(prefix):], {}))
    for item in azure.blob_list(target, account(), "backups", prefix, identity="ops"):
        name = item.get("name", "")
        if not isinstance(name, str) or not name.startswith(prefix) or "/" in name[len(prefix):]:
            continue
        try:
            receipts.resolve(name)
            size = item["properties"]["contentLength"]
            if type(size) is not int or not 0 <= size <= 65536:
                unparseable(name)
                continue
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "receipt.json"
                azure.az("storage", "blob", "download", "--account-name", account(),
                         "--container-name", "backups", "--name", name, "--file", str(path),
                         "--auth-mode", "login", target=target, identity="ops", side="vault")
                if path.stat().st_size > 65536:
                    unparseable(name)
                    continue
                value = json.loads(path.read_bytes())
            if isinstance(value, dict):
                result.append((name[len(prefix):], value))
            else:
                unparseable(name)
        except (ValueError, KeyError, TypeError, OSError):
            unparseable(name)
            continue
    return result


def normalized(record):
    value = dict(record)
    value.pop("pre_stop", None)
    if record.get("pre_stop") == "true" or record.get("pre_stop") is True:
        value["pre_stop"] = True
    return value


def correlation_record(record):
    # The exact base accepts the kit string; public callers also retain booleans.
    # No receipt or authority is changed at this compatibility boundary.
    value = normalized(record)
    if value.get("pre_stop") is True:
        value["pre_stop"] = "true"
    return value


def correlate(backup, stop, window):
    return (receipts.correlate(normalized(backup), stop, window_minutes=window)
            or receipts.correlate(correlation_record(backup), stop, window_minutes=window))


def receipt_groups(records):
    backups, starts, stops = {}, [], []
    for name, value in records:
        if re.fullmatch(r"[0-9a-f]{32}\.json|backup-[A-Za-z0-9_-]+-[0-9a-f]{32}\.json", name):
            if value.get("success") is True and value.get("data_backup") is True:
                timeguard.instant(value["completed_at"])
                record = normalized(value)
                if re.fullmatch(r"[0-9a-f]{32}\.json", name) and value.get("pre_stop") != "true":
                    record.pop("pre_stop", None)
                backups[value["backup_id"]] = record
        elif re.fullmatch(r"start-[A-Za-z0-9_-]+\.json", name):
            timeguard.instant(value["started_at"])
            starts.append(value)
        elif re.fullmatch(r"stop-[A-Za-z0-9_-]+\.json", name):
            timeguard.instant(value["stopped_at"])
            stops.append(value)
    return list(backups.values()), starts, stops


def job_deadline(target):
    """Use the current attempt's job start, never duty-start wall time.

    Job names for static reusable callers are a live-probe assumption; absence,
    ambiguity or API failure defers long commands while ARM stop remains usable.
    https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt
    """
    run, attempt, _ = context.stamp()
    expected = "target-" + target + " / " + os.environ["GITHUB_JOB"]
    matches = []
    for page in range(1, 101):
        value = context.github(context.repo_path() + f"/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100&page={page}")
        jobs = value["jobs"]
        if not isinstance(jobs, list):
            raise ValueError("job metadata unavailable")
        matches.extend(job for job in jobs if job.get("name") == expected)
        if len(jobs) < 100:
            break
    else:
        raise ValueError("job metadata truncated")
    if len(matches) != 1:
        raise ValueError("current job start ambiguous")
    return timeguard.instant(matches[0]["started_at"]) + timedelta(minutes=270)


@dataclass
class Run:
    target: str
    writer: str
    clock: object = lambda: datetime.now(timezone.utc)
    sleep: object = time.sleep
    deadline: object = None
    lines: list = field(default_factory=list)
    failed: bool = False
    vm: object = None
    mode: str = "refuse"
    power: object = None
    state: str = "uninitialized"
    proof: object = None
    kit: object = None
    gate: bool = True
    slots: int = 0
    transport_failed: bool = False

    def now(self):
        return timeguard.instant(self.clock())

    def finding(self, kind, text, key="ops", **kwargs):
        self.lines.append(kind + ": " + text)
        if kind in alerts.KINDS:
            alerts.open_or_update(kind, self.target, key, kind + ": " + self.target, text, **kwargs)
        else:
            self.failed = True

    def clear(self, kind, key="ops"):
        if kind in alerts.KINDS:
            alerts.resolve(kind, self.target, key)

    def transport(self):
        self.transport_failed = True
        self.state, self.proof = "uninitialized", None
        self.kit = None
        self.failed = True
        self.duty("agent alert", lambda: self.finding("agent-unavailable", "Host managed Run Command unavailable; inspect the private host journal."))

    def duty(self, name, callback):
        try:
            callback()
            self.lines.append(name + ": checked")
        except runcmd.RunCommandTransportError:
            self.transport()
            self.lines.append(name + ": transport unavailable")
        except Exception as exc:
            self.failed = True
            if isinstance(exc, context.WorkflowError) and exc.outcome == "agent-unavailable":
                try:
                    self.finding("agent-unavailable", "Host agent recipient unavailable; no credential delivered.")
                except Exception:
                    self.lines.append("agent alert: notification unavailable")
            # No host stderr, credentials, arbitrary exception or remote text in Status.
            self.lines.append(name + ": failed; inspect the private run journal")

    def decide(self):
        self.gate = gate_window_open()
        self.mode, alert = opscheck.decide(selfref.verify()["workflow_sha"], self.vm["tags"], self.now(), gate_window_open=self.gate)
        if alert == "sha-mismatch":
            self.duty("SHA alert", lambda: self.finding(alert, "Workflow SHA is not authorized for this target."))
        elif alert == "merge-gate-missing":
            self.lines.append("merge gate window open: ops is deallocate-only")
        elif self.mode == "normal":
            self.duty("SHA alert resolution", lambda: self.clear("sha-mismatch"))

    def observe_host(self):
        if self.power == "running" and self.mode != "refuse" and not self.transport_failed:
            try:
                self.kit = runcmd.kit_status(self.target)
                health = runcmd.health(self.target)
                self.state, self.proof = host_state(self.kit, health, self.vm["id"], self.vm["timeCreated"])
            except runcmd.RunCommandTransportError:
                self.transport()
            if self.proof is None:
                self.finding("host-uninitialized", "No current-VM data backup or completed restore proof; approved restore required.")
            else:
                self.clear("host-uninitialized")

    def begin(self):
        self.vm = azure.vm_show(self.target)
        if self.vm is None:
            self.lines.append("no VM")
            return False
        self.power = azure.power_state(self.target)
        self.duty("authorization", self.decide)
        self.duty("host status", self.observe_host)
        return True

    def long(self, name, argv, *, protected=None, canary=False):
        if self.mode == "refuse":
            self.lines.append(name + ": skipped: refuse mode")
            return None
        if self.deadline is None:
            try:
                self.deadline = job_deadline(self.target)
            except Exception:
                self.failed = True
                self.lines.append(name + ": deferred: job start metadata unavailable")
                return None
        if self.slots >= 2 or self.deadline - self.now() < timedelta(minutes=125):
            self.lines.append(name + ": deferred: per-run budget")
            return None
        self.slots += 1
        result = runcmd.RunCommand(self.target, name, self.mode, identity="ops").run(argv, protected=protected, canary=canary)
        alerts.from_kit_stderr(self.target, result.stderr)
        return result

    def finish(self):
        self.lines.insert(0, f"mode: {self.mode}; state: {self.state}; power: {self.power}")
        status.update(self.writer, self.target, "\n".join(self.lines))
        if self.failed:
            raise context.WorkflowError("ops-failed", "one or more duties failed; see Status")


def remint(run, *, force=False):
    if not host_initialized(run.state) or run.power != "running" or run.mode == "refuse":
        run.lines.append("re-mint: skipped: host state or mode")
        return False
    if run.proof == "restore" and run.mode == "recovery":
        run.finding("host-first-backup-failed", "needs a run at the approved SHA")
        return False
    newest = []
    invalid_receipt = False
    for name, value in read_receipts(run.target):
        if re.fullmatch(r"sas-[A-Za-z0-9_-]+\.json", name):
            try:
                newest.append((timeguard.instant(value["minted_at"]), value))
            except (KeyError, ValueError, TypeError):
                invalid_receipt = True
    if invalid_receipt:
        run.lines.append("SAS receipt unparseable: re-mint required")
    if newest and not force and not invalid_receipt:
        try:
            value = max(newest, key=lambda pair: pair[0])[1]
            if value.get("vm_id") == run.vm["id"] and timeguard.instant(value["expires_at"]) - run.now() >= timedelta(hours=72):
                run.lines.append("re-mint: not due")
                return True
        except (KeyError, ValueError, TypeError):
            pass
    now = run.now()
    expires = now + timedelta(days=7)
    try:
        sas = azure.user_delegation_sas(run.target, account(), "backups", expires=expires, now=now, permissions="cw", identity="ops")
    except ValueError:
        run.lines.append("SAS re-mint blocked: runtime lacks sp=cw (owner PR2)")
        run.failed = True
        return False
    recipient = runcmd.agent(run.target, "recipient")
    try:
        envelope.check_recipient(run.vm["tags"].get("sf-delivery-recipient"), run.vm["vmId"], recipient)
    except envelope.RecipientMismatch:
        run.finding("recipient-mismatch", "Delivery recipient differs from the deployment pin; no credential delivered.")
        run.failed = True
        return False
    plain = ("BACKUP_AGE_RECIPIENT=" + config.instance()["age_recipient"] + "\n"
             "BACKUP_CONTAINER_SAS_URL=https://" + account() + ".blob.core.windows.net/backups?" + sas + "\n").encode()
    ciphertext = envelope.encrypt(plain, recipient, binary=str(Path(os.environ["RUNNER_TEMP"]) / "sf-bin/age"))
    result = run.long("sf-set-backup-credential", ["sfctl", "set-backup-credential"], protected=ciphertext, canary=run.proof != "restore")
    if result is None or result.exit_code:
        run.failed = True
        run.lines.append("re-mint: credential delivery failed or deferred")
        return False
    write_receipt(run.target, "sas", operation(), dict(expires_at=expires.isoformat(), minted_at=now.isoformat(),
        vm_id=run.vm["id"], vm_guid=run.vm["vmId"], recipient_fp=envelope.fingerprint(recipient),
        run=context.stamp()[0], attempt=context.stamp()[1]))
    return True


def nightly(run):
    if not host_initialized(run.state) or run.mode != "normal" or run.transport_failed:
        run.lines.append("nightly backup: skipped: host state or mode")
        return False
    result = run.long("sf-backup-nightly", ["backup.sh", "--reason", "nightly", "--target", run.target, "--vm-id", run.vm["id"]])
    if result is None or result.exit_code:
        run.failed = True
        run.finding("host-first-backup-failed" if run.proof == "restore" else "backup-failed",
                    "Data backup failed; re-run approved ph-restore phase=restore or arrange operator action.")
        return False
    return True


def _waiting(run, tags, kit):
    try:
        maintenance = timedelta(0) < timeguard.instant(tags.get("sf-maintenance-until")) - run.now() <= timeguard.MAINTENANCE_CAP
    except (ValueError, TypeError):
        maintenance = False
    locked = host_initialized(run.state) and run.mode != "refuse" and isinstance(kit, dict) and (kit.get("last-op") or {}).get("phase") == "running"
    return maintenance or locked


def stop(run, reason="pre-stop"):
    """ARM stop survives backup/transport errors; maintenance has a bounded wait."""
    end = run.now() + timedelta(minutes=20)
    tags, kit = run.vm["tags"], run.kit
    for _ in range(21):
        if not _waiting(run, tags, kit):
            break
        if run.now() >= end:
            run.lines.append("stop: skipped: maintenance or op.lock after 20 minutes")
            return
        run.sleep(min(60, max(0, (end - run.now()).total_seconds())))
        tags = azure.vm_tags(run.target)
        if host_initialized(run.state) and run.mode != "refuse" and not run.transport_failed:
            try:
                kit = runcmd.kit_status(run.target)
            except runcmd.RunCommandTransportError:
                run.transport()
                kit = None
    else:
        run.lines.append("stop: skipped: bounded maintenance wait")
        return
    op, backups = operation(), []
    try:
        window = configured(run.target, "pre_stop_backup_window_minutes", 15)
    except Exception:
        window = 15
        run.failed = True
        run.lines.append("stop: invalid backup window; default 15 minutes")
    for attempt in (1, 2):
        if not host_initialized(run.state) or run.transport_failed or not opscheck.allowed(run.mode, "backup-pre-stop"):
            break
        if attempt == 2 and (not backups or run.now() - timeguard.instant(backups[-1]["completed_at"]) <= timedelta(minutes=window)):
            break
        try:
            result = run.long("sf-backup-pre-stop", ["backup.sh", "--reason", "pre-stop", "--stop-operation-id", op,
                              "--target", run.target, "--vm-id", run.vm["id"]])
            if result is None:
                break
            if result.exit_code:
                raise ValueError("backup failed")
            record = (runcmd.kit_status(run.target) or {}).get("last-backup", {})
            expected = dict(target=run.target, vm_id=run.vm["id"], stop_operation_id=op)
            if (any(record.get(key) != value for key, value in expected.items()) or
                    record.get("success") is not True or record.get("data_backup") is not True or record.get("pre_stop") != "true"):
                raise ValueError("backup proof invalid")
            receipt = {key: record[key] for key in BACKUP_FIELDS}
            if not re.fullmatch(r"[0-9a-f]{32}", receipt["backup_id"]):
                raise ValueError("backup id invalid")
            timeguard.instant(receipt["completed_at"])
            receipt["pre_stop"] = True
            write_receipt(run.target, "backup", op + "-" + receipt["backup_id"], receipt)
            backups.append(receipt)
        except Exception as exc:
            if isinstance(exc, runcmd.RunCommandTransportError):
                run.transport()
            run.failed = True
            # Alert or receipt failure must not prevent the ARM stop either.
            run.duty("backup failure notification", lambda: run.finding("backup-failed", "Pre-stop data backup failed; deallocation will continue."))
            run.duty("backup failure receipt", lambda: write_receipt(run.target, "backup-failed", f"{op}-{attempt}",
                dict(target=run.target, vm_id=run.vm["id"], stop_operation_id=op, success=False)))
            break
    azure.deallocate(run.target)
    if azure.power_state(run.target) != "deallocated":
        raise context.WorkflowError("stop-failed", "deallocation not confirmed")
    run.power = "deallocated"
    record = dict(target=run.target, vm_id=run.vm["id"], stop_operation_id=op, stopped_at=run.now().isoformat(),
                  initialized=host_initialized(run.state) and run.mode != "refuse" and not run.transport_failed, mode=run.mode)
    write_receipt(run.target, "stop", op, record)
    run.lines.append("stop: deallocated: " + reason)
    if not any(correlate(backup, record, window) for backup in backups):
        run.finding("dead-man", "Stop has no correlated data backup.", "stop-" + op)


def intervals(starts, stops, now, current=None):
    """Pair start receipts with the next stop; merge overlap with current ARM start."""
    values = []
    for start in starts:
        begin = timeguard.instant(start["started_at"])
        ends = [timeguard.instant(stop["stopped_at"]) for stop in stops if timeguard.instant(stop["stopped_at"]) >= begin]
        values.append((begin, min(ends) if ends else now))
    if current is not None:
        values.append((timeguard.instant(current), now))
    merged = []
    for begin, end in sorted(values):
        if end < begin:
            raise ValueError("negative runtime")
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    return merged


def dead_man(run):
    backups, starts, stops = receipt_groups(read_receipts(run.target))
    now = run.now()
    if run.power == "deallocated" and starts and (not stops or max(timeguard.instant(v["started_at"]) for v in starts) > max(timeguard.instant(v["stopped_at"]) for v in stops)):
        observed = dict(target=run.target, vm_id=run.vm["id"], stop_operation_id="observed-" + operation(),
                        stopped_at=now.isoformat(), initialized=False, mode=run.mode)
        write_receipt(run.target, "stop", observed["stop_operation_id"], observed)
        stops.append(observed)
    running = intervals(starts, stops, now, azure.start_time(run.target) if run.power == "running" else None)
    window = configured(run.target, "pre_stop_backup_window_minutes", 15)
    adapted = [normalized(b) if any(receipts.correlate(normalized(b), s, window_minutes=window) for s in stops) else correlation_record(b) for b in backups]
    result = receipts.dead_man(adapted, stops, running,
        threshold_hours=configured(run.target, "backup_runtime_threshold_hours", 24), window_minutes=window)
    if result["runtime_exceeded"]:
        run.finding("dead-man", "Runtime since latest successful data backup exceeds threshold.", "runtime")
    else:
        run.clear("dead-man", "runtime")
    matched = [s for s in stops if any(correlate(b, s, window) for b in backups)]
    latest = max((timeguard.instant(s["stopped_at"]) for s in matched), default=None)
    for s in stops:
        key = "stop-" + s["stop_operation_id"]
        if s in result["unmatched_stops"] and (latest is None or timeguard.instant(s["stopped_at"]) > latest):
            run.finding("dead-man", "Stop has no correlated data backup.", key)
        else:
            if s in result["unmatched_stops"]:
                run.lines.append("dead-man history: " + key)
            run.clear("dead-man", key)
    return result


def duty_window(run):
    try:
        local = run.now().astimezone(ZoneInfo(setting(run.target, "timezone")))
        inside = 7 <= local.hour < 23
        run.lines.append("duty window: " + ("open" if inside else "outside 07:00-23:00"))
        return inside
    except Exception:
        run.failed = True
        run.lines.append("duty window: missing or invalid timezone; closed")
        return False


def stop_due(run):
    if run.power != "running":
        return False
    due = False
    try:
        uptime = run.now() - azure.start_time(run.target)
        due = uptime > timedelta(hours=14)
        try:
            due |= uptime > timedelta(hours=configured(run.target, "daily_run_hours", 14))
        except Exception:
            run.failed = True
            run.lines.append("stop due: invalid daily_run_hours; hard cap remains active")
    except Exception:
        run.failed = True
        run.lines.append("stop due: uptime unavailable")
    try:
        due |= timeguard.instant(run.vm["tags"].get("expires")) <= run.now()
    except (ValueError, TypeError):
        pass
    return due


def recover(run):
    op = (run.kit or {}).get("last-op") or {}
    interrupted = (op.get("operation") == "upgrade" and op.get("phase") in RECOVERY_PHASES - {"healthy-awaiting-handoff"}
                   or op.get("operation") in ("backup", "restore") and op.get("phase") == "running")
    if op.get("phase") == "healthy-awaiting-handoff":
        run.lines.append("recover: healthy-awaiting-handoff; awaiting reviewed caller handoff")
    elif interrupted and host_initialized(run.state) and opscheck.allowed(run.mode, "recover"):
        result = run.long("sf-recover", ["sfctl", "recover"])
        if result is None or result.exit_code:
            run.failed = True
    else:
        run.lines.append("recover: skipped: no eligible initialized interrupted operation")


def token_expiry(run):
    record = (run.kit or {}).get("github-token")
    if record is None:
        return
    text = record.get("expires_at")
    expiry = datetime.strptime(text, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc) if text is not None else None
    if expiry is None or expiry - run.now() <= timedelta(days=7):
        run.finding("token-expiry", "Worker token expires within seven days or no longer matches the recorded token.")
    else:
        run.clear("token-expiry")


def expires(run):
    value = run.vm["tags"].get("expires")
    if value is None:
        return
    if timeguard.instant(value) - run.now() <= timedelta(days=3):
        run.finding("expires", "VM expires within three days; renew through an approved deployment.")
    else:
        run.clear("expires")


def worm(run):
    value = config.instance().get("pilot_end_date")
    if value is None or timeguard.instant(value) > run.now():
        return
    try:
        receipt = config.load("config/receipts/pilot-closure.json")
    except config.ConfigError:
        receipt = {}
    if not all(receipt.get(k) is True for k in ("inventory_verified", "temporary_roles_removed")):
        run.finding("worm-unlocked", "Pilot ended without verified inventory and temporary-role removal; run approved pilot closure.")
    else:
        run.clear("worm-unlocked")


def handoff(run):
    tags = run.vm["tags"]
    # Contents API's base64 JSON representation; never issue state.
    path = context.repo_path() + "/contents/.github/workflows/ph-ops.yml?" + urllib.parse.urlencode({"ref": context.trusted_config_sha()})
    value = context.github(path)
    text = base64.b64decode(value["content"], validate=False).decode("ascii")
    kwargs = {"source": selfref.verify()["workflow_repository"]} if "source" in inspect.signature(callers.parse).parameters else {}
    jobs = callers.parse(text, "ph-ops.yml", **kwargs)
    entry = next((job for job in jobs if job.target == run.target), None)
    unresolved = bool(tags.get("sf-recovery-sha")) or entry is None or entry.uses.rsplit("@", 1)[1] != tags.get("sf-approved-sha")
    kinds = ("handoff-pending", "handoff-expiring", "handoff-expired")
    if not unresolved:
        for kind in kinds:
            run.clear(kind)
        return
    until = timeguard.instant(tags.get("sf-recovery-until"))
    age = run.now() - (until - timedelta(hours=24))
    selected = ("handoff-expired" if run.now() >= until else
                "handoff-expiring" if until - run.now() <= timedelta(hours=2) else
                "handoff-pending" if age >= timedelta(hours=1) else None)
    for kind in kinds:
        if kind == selected:
            run.finding(kind, "Per-target reviewed caller handoff is incomplete; Owner action required.")
        else:
            run.clear(kind)


def ops(target=None, *, clock=None, sleep=time.sleep, deadline=None):
    target = target or os.environ["SF_TARGET"]
    context.require_host(target)
    run = Run(target, "ph-ops.yml", clock or (lambda: datetime.now(timezone.utc)), sleep, deadline)
    try:
        if run.begin():
            inside = duty_window(run)
            due = stop_due(run)
            if run.proof == "restore" and run.mode == "recovery" and (due or not inside):
                run.duty("first-sight backup", lambda: run.finding("host-first-backup-failed", "needs a run at the approved SHA"))
            if due:
                run.lines.append("re-mint, first-sight backup, recover: deferred: stop due")
            elif inside and host_initialized(run.state) and run.mode != "refuse":
                delivered = []
                run.duty("re-mint", lambda: delivered.append(remint(run, force=run.proof == "restore")))
                if run.proof == "restore":
                    if run.mode == "normal" and delivered == [True]:
                        run.duty("first-sight backup", lambda: nightly(run))
                    else:
                        run.duty("first-sight backup", lambda: run.finding("host-first-backup-failed",
                            "needs a run at the approved SHA" if run.mode == "recovery" else
                            "Credential delivery failed; re-run approved ph-restore phase=restore or arrange operator action."))
            else:
                run.lines.append("re-mint, first-sight backup: skipped: duty window, host state or mode")
            if due:
                run.duty("stop", lambda: stop(run, "uptime cap, daily runtime or expires"))
            else:
                run.lines.append("stop: not due")
            run.duty("dead-man", lambda: dead_man(run))
            if not due and inside and run.proof != "restore":
                run.duty("recover", lambda: recover(run))
            elif not due:
                run.lines.append("recover: skipped: window or first-sight backup priority")
            run.lines.append("disk usage: not reported by the kit")
            for name, callback in (("token expiry", token_expiry), ("expires", expires), ("WORM", worm), ("handoff", handoff)):
                run.duty(name, lambda callback=callback: callback(run))
    except Exception as exc:
        if isinstance(exc, runcmd.RunCommandTransportError):
            run.transport()
        run.failed = True
        run.lines.append("host observation: failed")
    run.finish()
    return run


def ops_decommission(target=None):
    target = target or os.environ["SF_TARGET"]
    if config.target(target).get("status") != "decommissioning":
        return
    today = datetime.now(timezone.utc).date().isoformat()
    text = "Decommissioning target is unreachable by active-target ops; request a new approved destroy run."
    alerts.open_or_update("decommission-unreachable", target, today, "Decommission requires approval", text)
    status.update("ph-ops.yml", target, text)


def power(target=None, *, clock=None, sleep=time.sleep, deadline=None):
    target = target or os.environ["SF_TARGET"]
    context.require_host(target)
    action = event_input("action")
    if action not in ("start", "stop"):
        raise context.WorkflowError("invalid-request", "action must be start or stop from workflow_dispatch")
    run = Run(target, "ph-power.yml", clock or (lambda: datetime.now(timezone.utc)), sleep, deadline)
    run.vm = azure.vm_show(target)
    if run.vm is None:
        raise context.WorkflowError("invalid-request", "no VM")
    if action == "start":
        run.duty("authorization", run.decide)
        if not opscheck.allowed(run.mode, "start"):
            run.failed = True
            run.lines.append("start: refused: command outside the authorized mode")
            run.finish()
        azure.start(target)
        end = run.now() + timedelta(minutes=10)
        for _ in range(61):
            if azure.power_state(target) == "running":
                break
            if run.now() >= end:
                raise context.WorkflowError("start-failed", "VM did not become running")
            run.sleep(10)
        else:
            raise context.WorkflowError("start-failed", "bounded start wait exhausted")
        started = run.now()
        write_receipt(target, "start", operation(), dict(target=target, vm_id=run.vm["id"], started_at=started.isoformat(),
            stop_due_at=(started + timedelta(hours=configured(target, "daily_run_hours", 14))).isoformat()))
        run.power = azure.power_state(target)
        run.duty("host status", run.observe_host)
        if host_initialized(run.state):
            delivered = []
            run.duty("re-mint", lambda: delivered.append(remint(run, force=run.proof == "restore")))
            if delivered == [True]:
                run.duty("catch-up backup", lambda: nightly(run))
            else:
                run.lines.append("catch-up backup: skipped: credential delivery failed")
                if run.proof == "restore":
                    run.duty("first-sight backup", lambda: run.finding("host-first-backup-failed", "needs a run at the approved SHA"))
            if not run.transport_failed:
                run.duty("health", lambda: runcmd.health(target))
    else:
        run.power = azure.power_state(target)
        run.duty("authorization", run.decide)
        run.duty("host status", run.observe_host)
        run.duty("stop", lambda: stop(run))
    run.finish()
    return run


def amount(value):
    properties = value["properties"]
    columns = [i for i, col in enumerate(properties["columns"]) if col["name"].lower() in ("cost", "totalcost", "pretaxcost")]
    if len(columns) != 1:
        raise ValueError("exactly one cost amount column required")
    return number(sum(number(row[columns[0]]) for row in properties["rows"]))


def cost_settings(target, now):
    day = setting(target, "billing_period_start_day")
    if type(day) is not int or not 1 <= day <= 28:
        raise ValueError("billing period day")
    credit = number(setting(target, "monthly_credit"), positive=True)
    cap = number(setting(target, "pilot_monthly_cap"), positive=True)
    headroom = number(setting(target, "headroom"))
    override = setting(target, "override_cost", default=False)
    if type(override) is not bool:
        raise ValueError("override_cost")
    start = now.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
    if start > now:
        start = (start.replace(day=1) - timedelta(days=1)).replace(day=day)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=day)
    return start, end, credit, cap if override else max(5, math.floor(min(cap, headroom)))


def thresholds(subscription, rg, credit, budget, days):
    rate = subscription / max(1, days)
    return {name: actual + 0.005 + 1e-9 >= fraction * limit - 4 * rate
            for name, actual, fraction, limit in (("rg80", rg, .80, budget), ("rg100", rg, 1, budget),
                ("subscription85", subscription, .85, credit), ("subscription100", subscription, 1, credit))}


def park_dispatch(target):
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        body = {"ref": event["repository"]["default_branch"], "inputs": {
            "target": target, "mode": "park", "confirm": config.host(target)["resource_group_name"]}}
        context.github(context.repo_path() + "/actions/workflows/ph-teardown.yml/dispatches", "POST", body)
    except Exception:
        alerts.open_or_update("cost-forecast", target, "ops", "Park dispatch failed", "park dispatch failed")
        raise context.WorkflowError("park-dispatch-failed", "park dispatch failed") from None


def cost_dispatch():
    park_dispatch(os.environ["SF_TARGET"])


def cost_guard(target=None, *, clock=None, sleep=time.sleep, deadline=None):
    target = target or os.environ["SF_TARGET"]
    context.require_host(target)
    run = Run(target, "ph-cost-guard.yml", clock or (lambda: datetime.now(timezone.utc)), sleep, deadline)
    if config.is_drill(target):
        run.lines.append("drill: cost checks skipped")
        run.finish()
        return run
    def evaluate():
        try:
            start, end, credit, budget = cost_settings(target, run.now())
        except Exception:
            run.finding("cost-forecast", "Missing or invalid cost configuration; evaluation failed closed.", reason="cost configuration")
            run.failed = True
            return
        # billing_month_verified gates Logic App time grain only; never read here.
        body = {"type": "ActualCost", "timeframe": "Custom", "timePeriod": {"from": start.isoformat(), "to": run.now().isoformat()},
                "dataset": {"granularity": "None", "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}}}}
        try:
            subscription = amount(cost.query(target, body))
            rg_body = dict(body, dataset=dict(body["dataset"], filter={"dimensions": {"name": "ResourceGroupName", "operator": "In", "values": [config.host(target)["resource_group_name"]]}}))
            rg = amount(cost.query(target, rg_body))
            forecast_body = dict(body, type="Usage", timePeriod={"from": start.isoformat(), "to": end.isoformat()}, includeActualCost=True)
            projected = amount(cost.forecast(target, forecast_body))
        except cost.CostAuthz:
            run.finding("cost-authz", "Cost Management authorization failed; evaluation failed closed.")
            run.failed = True
            return
        except Exception:
            run.finding("cost-forecast", "Cost response malformed or unavailable; evaluation failed closed.")
            run.failed = True
            return
        run.clear("cost-authz")
        hits = thresholds(subscription, rg, credit, budget, (run.now() - start).total_seconds() / 86400)
        run.lines.append("cost thresholds: " + json.dumps(hits, sort_keys=True))
        if any(hits.values()):
            run.duty("stop", lambda: stop(run, "cost threshold"))
        if projected > .95 * credit:
            text = ("park required: dispatch ph-teardown mode=park confirm=" + config.host(target)["resource_group_name"]
                    + " (automatic dispatch blocked by workflow policy rule d)")
            if run.gate:
                text += "; park is blocked by merge-gate-missing"
            run.finding("cost-forecast", text)
        else:
            run.clear("cost-forecast")
    observations = []
    run.duty("host observation", lambda: observations.append(run.begin()))
    if observations == [False]:
        run.finish()
        return run
    run.duty("cost evaluation", evaluate)
    run.finish()
    return run
