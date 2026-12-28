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
https://docs.python.org/3/library/datetime.html
Pinned kit contract sources (read locally, never downloaded):
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/README.md
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/kit-control.py
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/backup-restore.py
"""

import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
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


def _utcnow():
    # Keep default clocks patchable so receipt windows and daily keys use fixture time.
    return datetime.now(timezone.utc)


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


# Only words: no digit, dot, slash or quote, so an ID, an address, a path, a URL or a token does not fit.
WORDS = re.compile(r"[A-Za-z]+(?:[ -][A-Za-z]+)*")


def cause(exc):
    """Why a duty failed, for Status: names from this code only, never host stderr, a credential or other remote text."""
    if isinstance(exc, context.WorkflowError):
        known = [text for text in (exc.outcome, exc.reason) if isinstance(text, str) and len(text) <= 60 and WORDS.fullmatch(text)]
        return ": ".join(known) or "no reason that can be shown"
    if isinstance(exc, urllib.error.HTTPError) and type(exc.code) is int:
        return f"HTTP {exc.code}"
    return type(exc).__name__


def host_state(status, health, vm_resource_id, vm_time_created):
    """Return immutable duty state and PR2's backup/restore proof, never health proof."""
    proof = runcmd.host_initialized(status, vm_resource_id, vm_time_created)
    return ("uninitialized" if proof is None else
            "healthy" if isinstance(health, dict) and health.get("healthy") is True else "unhealthy", proof)


def host_initialized(state):
    return state != "uninitialized"


def account(target=None):
    """The backups account this job writes and reads: the vault-move selector (config.vault_for purpose backups)."""
    return config.vault_for(target or os.environ["SF_TARGET"], purpose="backups")["account"]


def fence_pending(target):
    """6.3: while fencing, a target still selecting the source must not receive a fresh source SAS."""
    block = config.vault_move()
    return block is not None and block["state"] == "fencing" and config.vault_for(target, purpose="backups")["side"] == "source"


def fence_pending_guidance(target):
    return "commit config/receipts/vault-fence-" + target + ".json"


@contextmanager
def vault_session(target):
    """Validate the (ops, vault) session once for one receipt or blob traversal.

    PR2's azure._login_entry re-validates an environment-backed session on every
    CLI call, and each validation loads trusted configuration (a GitHub compare
    and a contents request). A 45-day history made over 1,000 such requests,
    above the GITHUB_TOKEN limit. The validated entry is kept in azure.LOGINS
    only inside this block and the previous value is restored afterwards, even
    on error. A missing or unsafe session is not cached, so the first CLI call
    still raises PR2's own error.
    https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
    https://docs.python.org/3/library/contextlib.html#contextlib.contextmanager
    """
    key = (target, "ops", "vault")
    missing = object()
    previous = azure.LOGINS.get(key, missing)
    try:
        entry = azure._login_entry(target, "ops", "vault")
    except Exception:
        entry = None
    if entry is not None:
        azure.LOGINS[key] = entry
    try:
        yield
    finally:
        if previous is missing:
            azure.LOGINS.pop(key, None)
        else:
            azure.LOGINS[key] = previous


def operation():
    return "-".join(context.stamp()[:2])


def write_receipt(target, kind, key, record):
    return azure.blob_write(target, account(target), "backups", receipts.naming(target, kind, key), record, identity="ops")


# A hung download costs 120 s and a horizon can hold over 200 receipts, but the host job has 285 minutes and
# ph-backup-verify has 30. After this many seconds, the receipts not read yet count as unreadable.
RECEIPT_SECONDS = 20 * 60
RECEIPT_BYTES = 65536

# deallocate() reads the power state ten times, 30 s apart. A hung read costs minutes instead, so after this many
# seconds no further read begins and the stop receipt or the alert is still written within the job.
STOP_SECONDS = 10 * 60


def _listed_at(item):
    props = item["properties"]
    return timeguard.instant(props.get("creationTime") or props.get("lastModified"))


def _newest_first(item):
    try:
        return _listed_at(item)
    except (KeyError, ValueError, TypeError, AttributeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def download_receipt(target, storage_account, name):
    """One receipt as a dictionary. ValueError when it is too large or no JSON object."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "receipt.json"
        azure.az("storage", "blob", "download", "--account-name", storage_account,
                 "--container-name", "backups", "--name", name, "--file", str(path),
                 "--auth-mode", "login", target=target, identity="ops", side="vault")
        if path.stat().st_size > RECEIPT_BYTES:
            raise ValueError("oversized receipt")
        value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("invalid receipt")
    return value


def read_receipts(target, *, now=None, days=47):
    """Filter listing metadata BEFORE downloading; receipts have no lifecycle.

    Only the duty horizon is read, including seven days of SAS receipts. Backup
    receipts are read one correlation window further back than stop receipts, so
    the oldest stop keeps its backup (the 5 minutes cover the receipt writes). Missing
    service timestamps fail closed without downloading an unbounded history.
    The newest are read first, because the current start and stop decide whether
    a host is due (issue 58), and all downloads together end at RECEIPT_SECONDS.
    The trust/vault owner may separately add receipts/ retention in Terraform.
    """
    now = timeguard.instant(now or _utcnow())
    prefix = f"receipts/{target}/"
    try:
        window = configured(target, "pre_stop_backup_window_minutes", 15)
    except Exception:
        window = 15
    result = []
    # After a vault switch, names resolve through the committed migration map (6.2 item 7); a bad map refuses here.
    mapping = receipts.migration_map(target)
    with vault_session(target):
        # Trusted configuration is fixed for the run; load the account once.
        storage_account = account(target)
        end = time.monotonic() + RECEIPT_SECONDS
        for item in sorted(azure.blob_list(target, storage_account, "backups", prefix, identity="ops"), key=_newest_first, reverse=True):
            name = item.get("name", "")
            if not isinstance(name, str) or not name.startswith(prefix):
                continue
            short = name[len(prefix):]
            if not re.fullmatch(r"(?:[0-9a-f]{32}|(?:sas|start|stop|backup)-[A-Za-z0-9_-]+)\.json", short):
                continue
            try:
                stored = receipts.resolve(name, mapping)
                props = item["properties"]
                created = _listed_at(item)
                horizon = timedelta(days=7 if short.startswith("sas-") else days)
                if not short.startswith(("sas-", "start-", "stop-")):
                    horizon += timedelta(minutes=window + 5)
                if created < now - horizon:
                    continue
                size = props["contentLength"]
                if created > now + timedelta(minutes=5) or type(size) is not int or not 0 <= size <= RECEIPT_BYTES:
                    raise ValueError("invalid listing")
                if time.monotonic() >= end:
                    raise ValueError("receipt download time used up")
                result.append((short, download_receipt(target, storage_account, stored)))
            except Exception:
                # Preserve unreadable start/stop/backup evidence as an invalid record;
                # one corrupt WORM object must not disable the rest of the duty.
                result.append((short, {}))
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


def receipt_groups(records, *, target, vm_id=None, now, invalid=None):
    """Validate every untrusted record independently, bound to its consumer."""
    backups, starts, stops = {}, [], []
    for name, value in records:
        try:
            if name.startswith("sas-"):
                continue
            if value.get("target") != target or vm_id is not None and value.get("vm_id") != vm_id:
                raise ValueError("receipt binding")
            if not isinstance(value.get("vm_id"), str) or not value["vm_id"]:
                raise ValueError("receipt VM")
            if re.fullmatch(r"[0-9a-f]{32}\.json|backup-[A-Za-z0-9_-]+-[0-9a-f]{32}\.json", name):
                if value.get("success") is not True or value.get("data_backup") is not True:
                    continue
                stamp = timeguard.instant(value["completed_at"])
                if not re.fullmatch(r"[0-9a-f]{32}", value["backup_id"]):
                    raise ValueError("backup id")
                record = normalized(value)
                if re.fullmatch(r"[0-9a-f]{32}\.json", name) and value.get("pre_stop") != "true":
                    record.pop("pre_stop", None)
                destination = backups
            elif re.fullmatch(r"start-[A-Za-z0-9_-]+\.json", name):
                stamp = timeguard.instant(value["started_at"])
                record, destination = value, starts
            elif re.fullmatch(r"stop-[A-Za-z0-9_-]+\.json", name):
                stamp = timeguard.instant(value["stopped_at"])
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", value["stop_operation_id"]):
                    raise ValueError("stop operation")
                record, destination = value, stops
            else:
                continue
            if stamp > now + timedelta(minutes=5):
                raise ValueError("future receipt")
            if destination is backups:
                # Ops' validated pre-stop wrapper takes precedence over kit data.
                if value["backup_id"] not in backups or name.startswith("backup-"):
                    backups[value["backup_id"]] = record
            else:
                destination.append(record)
        except (KeyError, ValueError, TypeError, AttributeError):
            if invalid is not None:
                invalid.append(name)
    return list(backups.values()), starts, stops


FAILED_AT = re.compile(r"Failed at ([0-9T:+-]+)\.")


class Notifications:
    """Cache existing notifications; their state never decides a duty.

    All writes stay in PR2's alerts helpers. Existing notifications use a single
    snapshot and skip closed/unchanged PATCHes. Creating a missing marker needs
    PR2's canonical lookup; a marker is created at most once in this run.
    """
    def __init__(self):
        self._snapshot = None
        self._created = set()

    def _matches(self, kind, target, key):
        marker = alerts._marker(kind, target, key)
        if self._snapshot is None:
            self._snapshot = alerts._issues()
        return marker, sorted((v for v in self._snapshot if alerts._owned_marker(v, marker)), key=lambda v:v["number"])

    def _patch(self, issue, payload):
        current = dict(issue)
        if isinstance(current.get("labels"), list):
            current["labels"] = [v.get("name") if isinstance(v, dict) else v for v in current["labels"]]
        if any(current.get(k) != v for k, v in payload.items()):
            alerts._patch(issue["number"], payload)
            issue.update(payload)

    def open(self, kind, target, key, title, text, *, reason=None):
        marker, matches = self._matches(kind, target, key)
        body = marker+"\n"+("reason: "+alerts._safe_text(reason)+"\n" if reason is not None else "")+alerts._safe_text(text)
        payload = dict(title=title, body=body, labels=["ops-alert"], state="open")
        if matches:
            self._patch(matches[0], payload)
        elif marker not in self._created:
            alerts.open_or_update(kind, target, key, title, text, reason=reason)
            self._created.add(marker)
        for issue in matches[1:]:
            if issue.get("state") != "closed":
                self._patch(issue, dict(state="closed", body=alerts.DUPLICATE))

    def resolve(self, kind, target, key, text="Resolved by the workflow's authoritative state check."):
        marker, matches = self._matches(kind, target, key)
        if marker in self._created:
            alerts.resolve(kind, target, key, text)
            self._created.remove(marker)
        for index, issue in enumerate(matches):
            if issue.get("state") != "closed":
                self._patch(issue, dict(state="closed", title=kind+": "+target, labels=["ops-alert"],
                    body=marker+"\n"+text if index == 0 else alerts.DUPLICATE))

    def overtake(self, kind, target, key, begin, end, text):
        """Close the open alert when its text says that it failed from begin on and before end (see backup_failed).

        A text without a readable time keeps it open. An alert that this run opened is not in the snapshot.
        """
        marker, matches = self._matches(kind, target, key)
        for issue in matches:
            found = FAILED_AT.search(issue.get("body") or "")
            try:
                over = found is not None and begin <= timeguard.instant(found[1]) < end
            except ValueError:
                over = False
            if over and issue.get("state") != "closed":
                self._patch(issue, dict(state="closed", title=kind+": "+target, body=marker+"\n"+text, labels=["ops-alert"]))

    def expire(self, kind, target, pattern, keep, text):
        """Close the open alerts of kind whose key matches pattern and is not in keep: nothing checks those keys again."""
        if self._snapshot is None:
            self._snapshot = alerts._issues()
        marker = re.compile(re.escape(f"<!-- sf-alert kind={kind} target={target} key=") + "(" + pattern + ") -->")
        for issue in self._snapshot:
            match = marker.fullmatch((issue.get("body") or "").split("\n", 1)[0])
            if match and match[1] not in keep and issue.get("state") != "closed" and alerts._owned_marker(issue, match[0]):
                self._patch(issue, dict(state="closed", title=kind+": "+target, body=match[0]+"\n"+text, labels=["ops-alert"]))


def job_deadline(target):
    """Use the current attempt's job start, never duty-start wall time.

    Job names for static reusable callers are a live-probe assumption. Run.long
    falls back to the earlier run-created timestamp when this lookup fails.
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
    clock: object = lambda: _utcnow()
    sleep: object = time.sleep
    deadline: object = None
    lines: list = field(default_factory=list)
    failed: bool = False
    vm: object = None
    vm_observed: bool = False
    mode: str = "refuse"
    power: object = None
    state: str = "uninitialized"
    proof: object = None
    kit: object = None
    kit_at: object = None  # when the host gave its first status of this run
    healthy: object = None  # True, False, or None when the host gave no answer
    gate: bool = True
    slots: int = 0
    transport_failed: bool = False
    receipt_cache: object = None
    receipts_valid: bool = False
    host_answered: bool = False
    notifications: object = field(default_factory=Notifications)
    always_on_cache: object = None
    recovered: bool = False

    def __post_init__(self):
        cost.waits = cost.Waits(self.now, self.sleep, lambda: self.deadline)

    @property
    def always_on(self):
        """config.always_on, read once, so that all duties of a run agree."""
        if self.always_on_cache is None:
            self.always_on_cache = config.always_on(self.target)
        return self.always_on_cache

    def records(self):
        if self.receipt_cache is None:
            try:
                hours = configured(self.target, "backup_runtime_threshold_hours", 24)
            except Exception:
                # The receipts also hold the start time that stop_due needs; dead_man reports the setting.
                hours = 24
            self.receipt_cache = read_receipts(self.target, now=self.now(), days=max(47, hours/24+2))
        return self.receipt_cache

    def save_receipt(self, kind, key, record):
        write_receipt(self.target, kind, key, record)
        if self.receipt_cache is not None:
            self.receipt_cache.append((kind+"-"+key+".json", record))

    def groups(self):
        invalid = []
        grouped = receipt_groups(self.records(), target=self.target,
            vm_id=self.vm["id"] if self.vm else None, now=self.now(), invalid=invalid)
        self.receipts_valid = not invalid
        if invalid:
            kind = "backup-verify-failed" if self.writer == "ph-backup-verify.yml" else "dead-man"
            self.duty("receipt validation", lambda: self.finding(kind,
                "Invalid or unreadable receipts ignored: " + str(len(invalid)), "receipts"))
        return grouped

    def now(self):
        return timeguard.instant(self.clock())

    def finding(self, kind, text, key="ops", **kwargs):
        self.lines.append(kind + ": " + text)
        if kind in ("dead-man", "backup-failed", "backup-verify-failed"):
            self.failed = True
        self.notifications.open(kind, self.target, key, kind + ": " + self.target, text, **kwargs)

    def clear(self, kind, key="ops", **kwargs):
        self.notifications.resolve(kind, self.target, key, **kwargs)

    def transport(self):
        self.transport_failed = True
        self.state, self.proof = "uninitialized", None
        self.kit = None
        self.failed = True
        self.duty("agent alert", lambda: self.finding("agent-unavailable", "Azure could not run a command on the server. What to do: docs/operator/alerts.md, agent-unavailable."))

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
                    self.finding("agent-unavailable", exc.reason + ". " + exc.guidance if exc.reason == runcmd.STATUS_CUT
                                 else "Host agent recipient unavailable; no credential delivered.")
                except Exception:
                    self.lines.append("agent alert: notification unavailable")
            self.lines.append(name + ": failed: " + cause(exc))

    def decide(self):
        self.gate = gate_window_open()
        self.mode, alert = opscheck.decide(selfref.verify()["workflow_sha"], self.vm["tags"], self.now(), gate_window_open=self.gate)
        if alert == "sha-mismatch":
            self.duty("SHA alert", lambda: self.finding(alert, "Workflow SHA is not authorized for this target.", "ops-"+self.writer.removesuffix(".yml")))
        elif alert == "merge-gate-missing":
            self.lines.append("merge gate window open: ops is deallocate-only")
        elif self.mode == "normal":
            self.duty("SHA alert resolution", lambda: self.clear("sha-mismatch", "ops-"+self.writer.removesuffix(".yml")))

    def observe_host(self):
        if self.power == "running" and self.mode != "refuse" and not self.transport_failed:
            try:
                self.kit, self.kit_at = runcmd.kit_status(self.target), self.now()
                health = runcmd.health(self.target, unhealthy=True)
                self.healthy = health.get("healthy") if isinstance(health, dict) else None
                self.state, self.proof = host_state(self.kit, health, self.vm["id"], self.vm["timeCreated"])
            except runcmd.RunCommandTransportError:
                self.transport()
                return
            self.host_answered = True
            if self.proof is None:
                self.finding("host-uninitialized", "No current-VM data backup or completed restore proof; approved restore required.")
            else:
                self.clear("host-uninitialized")

    def begin(self):
        def observe_vm():
            self.vm = azure.vm_show(self.target)
            self.vm_observed = True
        self.duty("VM observation", observe_vm)
        if self.vm is None:
            self.lines.append("no VM" if self.vm_observed else "VM observation unavailable")
            return False
        self.duty("power observation", lambda: setattr(self, "power", azure.power_state(self.target)))
        self.duty("authorization", self.decide)
        self.duty("host status", self.observe_host)
        return True

    def find_deadline(self, name):
        """Set the end of this job, once. False when it is not known."""
        if self.deadline is None:
            try:
                self.deadline = job_deadline(self.target)
            except Exception:
                try:
                    # Run creation predates job start, so this bound is conservative
                    # even after queueing; process-start time would extend the budget.
                    run_id = context.stamp()[0]
                    value = context.github(context.repo_path()+f"/actions/runs/{run_id}")
                    self.deadline = timeguard.instant(value["created_at"]) + timedelta(minutes=270)
                    self.lines.append(name + ": budget from run creation time")
                except Exception:
                    return False
        return True

    def affordable(self, name):
        """True while this run has a slot and the time for one more long host command; else a line says why not."""
        if not self.find_deadline(name):
            self.failed = True
            self.lines.append(name + ": deferred: job and run start metadata unavailable")
            return False
        # The 2 hours that a script may run, and the 20 minutes that RunCommand waits for Azure after it.
        if self.slots >= 2 or self.deadline - self.now() < timedelta(minutes=140):
            self.lines.append(name + ": deferred: per-run budget")
            return False
        return True

    def long(self, name, argv, *, protected=None, canary=False):
        if self.mode == "refuse":
            self.lines.append(name + ": skipped: refuse mode")
            return None
        if not self.affordable(name):
            return None
        if self.mode == "recovery":
            # The recovery window can end during a run, so each host command needs a decision on fresh tags. A failed
            # read raises: the caller then handles the command as failed.
            self.mode, _ = opscheck.decide(selfref.verify()["workflow_sha"], azure.vm_tags(self.target), self.now(),
                                           gate_window_open=self.gate)
            if self.mode == "refuse":
                self.failed = True
                self.lines.append(name + ": refused: the recovery authorization ended during this run")
                return None
        self.slots += 1
        result = runcmd.RunCommand(self.target, name, self.mode, identity="ops").run(argv, protected=protected, canary=canary)
        alerts.from_kit_stderr(self.target, result.stderr)
        return result

    def finish(self, *, park=False):
        # Not earlier: a later duty of the same run can still find the agent unavailable.
        if self.host_answered and not any(line.startswith("agent-unavailable: ") for line in self.lines):
            self.duty("agent alert resolution", lambda: self.clear("agent-unavailable"))
        self.lines.insert(0, f"mode: {self.mode}; state: {self.state}; power: {self.power}")
        try:
            status.update(self.writer, self.target, "\n".join(self.lines))
        except Exception:
            if not park:
                raise
            print("park dispatch pending: Status update unavailable")
        if self.failed and not park:
            raise context.WorkflowError("ops-failed", "one or more duties failed; see Status")


def sas_receipt_times(value, target, vm, now):
    """(minted, expiry) of a SAS receipt for this VM and its pinned recipient; raises for any other receipt."""
    minted, expiry = timeguard.instant(value["minted_at"]), timeguard.instant(value["expires_at"])
    if (value.get("target") != target or value.get("vm_id") != vm["id"] or value.get("vm_guid") != vm["vmId"]
            or value.get("recipient_fp") != envelope.fingerprint(vm["tags"]["sf-delivery-recipient"].split(";vm=", 1)[0])
            or minted > now+timedelta(minutes=5) or not minted < expiry <= minted+timedelta(days=7)):
        raise ValueError("SAS receipt binding")
    return minted, expiry


# ph-ops replaces a backup credential of 7 days that ends sooner than this. Self-test 8 uses the same limit.
REMINT_BELOW = timedelta(hours=72)


def remint(run, *, force=False):
    if not host_initialized(run.state) or run.power != "running" or run.mode == "refuse":
        run.lines.append("re-mint: skipped: host state or mode")
        return False
    if run.proof == "restore" and run.mode == "recovery":
        run.finding("host-first-backup-failed", "needs a run at the approved SHA")
        return False
    newest = []
    invalid_receipt = False
    for name, value in run.records():
        if re.fullmatch(r"sas-[A-Za-z0-9_-]+\.json", name):
            try:
                newest.append((sas_receipt_times(value, run.target, run.vm, run.now())[0], value))
            except (KeyError, ValueError, TypeError):
                invalid_receipt = True
    if invalid_receipt:
        run.lines.append("SAS receipt unparseable: re-mint required")
    pending = fence_pending(run.target)
    if not pending:
        run.clear("backup-failed", "vault-fence-pending")
    if newest and not force and not invalid_receipt:
        try:
            value = max(newest, key=lambda pair: pair[0])[1]
            if value.get("vm_id") == run.vm["id"] and timeguard.instant(value["expires_at"]) - run.now() >= REMINT_BELOW:
                run.lines.append("re-mint: not due")
                return True
        except (KeyError, ValueError, TypeError):
            pass
    if pending:
        # A fresh source SAS would undo a fence that already ran; stops keep the current credential until it expires.
        try:
            expiry = timeguard.instant(max(newest, key=lambda pair: pair[0])[1]["expires_at"]).isoformat() if newest else "unknown"
        except (KeyError, ValueError, TypeError):
            expiry = "unknown"
        guidance = fence_pending_guidance(run.target)
        run.lines.append("re-mint: deferred: vault fence pending for " + run.target + "; " + guidance)
        run.finding("backup-failed", "vault fence pending; SAS expires " + expiry + "; NEXT " + guidance, "vault-fence-pending")
        return False
    now = run.now()
    expires = now + timedelta(days=7)
    storage_account = account(run.target)
    sas = azure.user_delegation_sas(run.target, storage_account, "backups", expires=expires, now=now, permissions="cw", identity="ops")
    expires = azure.sas_expiry(sas)
    recipient = runcmd.agent(run.target, "recipient")
    try:
        envelope.check_recipient(run.vm["tags"].get("sf-delivery-recipient"), run.vm["vmId"], recipient)
    except envelope.RecipientMismatch:
        run.finding("recipient-mismatch", "Delivery recipient differs from the deployment pin; no credential delivered.")
        run.failed = True
        return False
    plain = ("BACKUP_AGE_RECIPIENT=" + config.instance()["age_recipient"] + "\n"
             "BACKUP_CONTAINER_SAS_URL=https://" + storage_account + ".blob.core.windows.net/backups?" + sas + "\n").encode()
    ciphertext = envelope.encrypt(plain, recipient, binary=str(Path(os.environ["RUNNER_TEMP"]) / "sf-bin/age"))
    canary = run.proof != "restore"
    result = run.long("sf-set-backup-credential", ["sfctl", "set-backup-credential"], protected=ciphertext, canary=canary)
    if result is None or result.exit_code:
        run.failed = True
        run.lines.append("re-mint: credential delivery failed or deferred")
        return False
    run.duty("SAS receipt", lambda: run.save_receipt("sas", operation(), dict(target=run.target,
        expires_at=expires.isoformat(), minted_at=now.isoformat(), vm_id=run.vm["id"], vm_guid=run.vm["vmId"],
        recipient_fp=envelope.fingerprint(recipient), run=context.stamp()[0], attempt=context.stamp()[1],
        # The delivery script runs backup.sh --canary after set-backup-credential under set -e: exit 0 proves the canary.
        writer="ph-ops", canary=canary)))
    # A delivered credential remains delivered when its bookkeeping upload fails.
    return True


def start_services(run):
    """Start what the last pre-stop backup stopped; the kit decides, and Docker keeps those containers stopped after a boot.

    Outside run.long: the kit bounds its own wait, and the two slots are the re-mint's and the catch-up backup's.
    """
    result = runcmd.RunCommand(run.target, "sf-start-services", run.mode, identity="ops").run(["sfctl", "start-services"])
    alerts.from_kit_stderr(run.target, result.stderr)
    if result.exit_code:
        raise context.WorkflowError("start-failed", "host services did not start")


def backup_failed(run, text):
    """The time is for overtake. It also makes each text new, so a second failure always rewrites the issue."""
    run.finding("backup-failed", text + " Failed at " + run.now().isoformat(timespec="seconds") + ".")


def nightly(run):
    if not host_initialized(run.state) or run.mode != "normal" or run.transport_failed:
        run.lines.append("nightly backup: skipped: host state or mode")
        return False
    result = run.long("sf-backup-nightly", ["backup.sh", "--reason", "nightly", "--target", run.target, "--vm-id", run.vm["id"]])
    if result is None or result.exit_code:
        run.failed = True
        text = "Data backup failed; re-run approved ph-restore phase=restore or arrange operator action."
        if run.proof == "restore":
            run.finding("host-first-backup-failed", text)
        else:
            backup_failed(run, text)
        return False
    if run.receipt_cache is not None:
        def remember_backup():
            record = (runcmd.kit_status(run.target) or {}).get("last-backup", {})
            name = record["backup_id"]+".json"
            valid, _, _ = receipt_groups([(name, record)], target=run.target,
                vm_id=run.vm["id"], now=run.now())
            if len(valid) != 1:
                raise ValueError("completed backup receipt unavailable")
            run.receipt_cache.append((name, record))
        run.duty("backup receipt observation", remember_backup)
    return True


def catch_up(run):
    """Take the missed nightly backup of an always_on host. True: taken. False: failed, with its alert. None: not tried.

    A restored host (proof "restore") has already had its first-sight backup in this run. The kit refuses a backup while
    another operation is unresolved, and an upgrade that waits for its finalize keeps its rollback point.
    """
    if not run.always_on or run.power != "running" or run.mode != "normal" or run.proof != "backup" or run.transport_failed:
        return None
    if (run.vm["tags"].get("sf-recovery-sha") or not isinstance(run.kit, dict) or service_unresolved(run.kit)
            or (run.kit.get("last-op") or {}).get("phase") in RECOVERY_PHASES or op_running(run.kit) and not backup_cut_off(run)):
        run.lines.append("catch-up backup: skipped: an operation on the host is not finished")
        return None
    if not run.affordable("catch-up backup"):
        return None
    run.lines.append("catch-up backup: the last data backup is too old; taking one now")
    try:
        return nightly(run)
    except runcmd.RunCommandTransportError:
        run.transport()
    except Exception as exc:
        run.failed = True
        run.lines.append("catch-up backup: failed: " + cause(exc))
        backup_failed(run, "Data backup failed. What to do: docs/operator/alerts.md, backup-failed.")
    return False


def service_unresolved(kit):
    """True for a backup or restore journal that is not complete (backup-restore.py require_no_service_operation)."""
    service = (kit or {}).get("service-op")
    return isinstance(service, dict) and service.get("phase") != "complete"


def op_running(kit):
    return ((kit or {}).get("last-op") or {}).get("phase") == "running"


# A backup ends within the 2 h 15 min of kit/systemd/paperclip-hermes-backup.service, or the 2 h of a run command.
BACKUP_LIMIT = timedelta(hours=2, minutes=30)


def backup_too_old(kit, now):
    """True when last-op says "running" for a backup that started longer ago than any backup can run."""
    op = (kit or {}).get("last-op") or {}
    try:
        return (op.get("operation") == "backup" and op.get("phase") == "running"
                and now - timeguard.instant(op.get("started_at")) > BACKUP_LIMIT)
    except (ValueError, TypeError):
        return False


def backup_cut_off(run):
    """True when last-op says "running" for a backup that cannot run any more, after a reset of the host for example.

    Only the next backup writes last-op again: sfctl recover closes service-op alone (kit-control.py
    recover_service_operation), and a host that dies during the upload leaves nothing to recover. Recover holds op.lock,
    so no backup ran while it did. If this is wrong, the kit refuses the new backup at op.lock. A stop has no such
    guard, so stop() uses backup_too_old alone: a backup can have started after the recover.
    """
    op = (run.kit or {}).get("last-op") or {}
    return (run.recovered and op.get("operation") == "backup" and op.get("phase") == "running"
            or backup_too_old(run.kit, run.now()))


def _waiting(run, tags, kit):
    try:
        maintenance = timedelta(0) < timeguard.instant(tags.get("sf-maintenance-until")) - run.now() <= timeguard.MAINTENANCE_CAP
    except (ValueError, TypeError):
        maintenance = False
    locked = host_initialized(run.state) and run.mode != "refuse" and isinstance(kit, dict) and (
        op_running(kit) and not backup_too_old(kit, run.now()) or service_unresolved(kit))
    return maintenance or locked


def deallocate(run):
    """Deallocate, send a failed request once more, and wait until ARM shows the VM deallocated.

    Returns (result, time of the stop). True: confirmed. None: the request completed, but no power state could be
    read. False: the VM is not stopped. az vm deallocate returns after the operation unless --no-wait is given, so a
    completed request is evidence of the stop. A failed one is no evidence that the VM still runs: the CLI call can
    time out before ARM ends. The second request is sent however long the first one took.
    https://learn.microsoft.com/en-us/cli/azure/vm#az-vm-deallocate
    """
    completed, state = None, None
    end = time.monotonic() + STOP_SECONDS
    for attempt in range(10):
        if attempt > 1 and time.monotonic() >= end:
            run.lines.append("stop: time for reading the power state used up")
            break
        if attempt:
            run.sleep(30)
        if completed is None and attempt < 2:
            try:
                azure.deallocate(run.target)
                completed = run.now()
            except Exception:
                run.lines.append(f"stop: deallocation request {attempt + 1} of 2 failed")
        try:
            state = azure.power_state(run.target)
        except Exception:
            continue
        if state == "deallocated":
            return True, completed or run.now()
    return None if completed is not None and state is None else False, completed


def held_data(run):
    """True when this VM has a data backup receipt since its creation, whatever its host answers now."""
    backups, _, _ = run.groups()
    return any(timeguard.instant(v["completed_at"]) >= timeguard.instant(run.vm["timeCreated"]) for v in backups)


def stop(run, reason="pre-stop"):
    """ARM stop survives backup/transport errors; maintenance has a bounded wait."""
    if run.power == "deallocated":
        run.lines.append("stop: already deallocated")
        run.duty("stop alert resolution", lambda: run.clear("stop-outstanding"))
        return
    end = run.now() + timedelta(minutes=20)
    # transport() resets the state, but a host that was initialized still needs a backup for this stop.
    initialized = host_initialized(run.state) and run.mode != "refuse"
    tags, kit = run.vm["tags"], run.kit
    for _ in range(21):
        if not _waiting(run, tags, kit):
            break
        if run.now() >= end:
            # sfctl status exposes journals, not the actual flock. A running
            # journal can survive a reboot; recover acquires op.lock itself.
            if _waiting(run, tags, None):
                run.finding("stop-outstanding", "Stop skipped: maintenance after 20 minutes.")
                run.failed = True
                return
            recovered = []
            run.kit = kit
            run.duty("recover before stop", lambda: recovered.append(recover(run)))
            if recovered != [True] and op_running(kit) and not backup_too_old(kit, run.now()):
                run.finding("stop-outstanding", "Stop skipped: op.lock unresolved after 20 minutes.")
                run.failed = True
                return
            if recovered != [True]:
                # A left-over backup or restore journal alone never keeps a due host running.
                run.failed = True
                run.lines.append("stop: interrupted service operation not recovered; stopping anyway")
            break
        run.sleep(min(60, max(0, (end - run.now()).total_seconds())))
        try:
            tags = azure.vm_tags(run.target)
        except Exception:
            tags = {}  # Missing maintenance evidence must not suppress ARM stop.
            run.failed = True
            run.lines.append("stop: tag refresh unavailable")
        if host_initialized(run.state) and run.mode != "refuse" and not run.transport_failed:
            try:
                kit = runcmd.kit_status(run.target)
            except runcmd.RunCommandTransportError:
                run.transport()
                kit = None
            except Exception:
                run.failed = True
                run.lines.append("stop: kit refresh unavailable; retaining last journal")
    else:
        run.finding("stop-outstanding", "Stop skipped: bounded maintenance wait.")
        run.failed = True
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
        if attempt == 2 and (not backups or run.now() - timeguard.instant(backups[-1]["completed_at"]) <= timedelta(minutes=max(0, window-5))):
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
            run.save_receipt("backup", op + "-" + receipt["backup_id"], receipt)
            backups.append(receipt)
        except Exception as exc:
            if isinstance(exc, runcmd.RunCommandTransportError):
                run.transport()
            run.failed = True
            # Alert or receipt failure must not prevent the ARM stop either.
            run.duty("backup failure notification", lambda: backup_failed(run, "Pre-stop data backup failed; deallocation will continue."))
            run.duty("backup failure receipt", lambda: write_receipt(run.target, "backup-failed", f"{op}-{attempt}",
                dict(target=run.target, vm_id=run.vm["id"], stop_operation_id=op, success=False)))
            break
    stopped, stopped_at = deallocate(run)
    if stopped is False:
        run.duty("stop alert", lambda: run.finding("stop-outstanding", "The VM is not deallocated"
            + (", and its application writers are stopped since the pre-stop backup" if backups else "")
            + ". NEXT: dispatch ph-power stop again, or ph-power start to bring the applications back."))
        raise context.WorkflowError("stop-failed", "deallocation not confirmed")
    run.power = "deallocated"
    run.lines.append("stop: deallocated: " + reason)
    if stopped is None:
        run.failed = True
        run.lines.append("stop: power state unreadable after the completed deallocation; the receipt relies on the request")
    else:
        run.duty("stop alert resolution", lambda: run.clear("stop-outstanding"))
    if not initialized and run.mode != "refuse":
        # A host that did not answer looks uninitialized. Its receipts can still show that this stop needed a backup.
        try:
            initialized = held_data(run)
        except Exception:
            run.failed = True
            run.lines.append("stop: backup receipts unavailable; the stop is recorded as of a host without data")
    record = dict(target=run.target, vm_id=run.vm["id"], stop_operation_id=op, stopped_at=stopped_at.isoformat(),
                  initialized=initialized, mode=run.mode)
    run.save_receipt("stop", op, record)
    if record["initialized"] and not any(correlate(backup, record, window) for backup in backups):
        run.finding("dead-man", "Stop has no correlated data backup.", "stop-" + op)


def intervals(starts, stops, now, current=None):
    """Pair start receipts with the next stop; merge overlap with current ARM start."""
    values = []
    for start in starts:
        begin = timeguard.instant(start["started_at"])
        ends = [timeguard.instant(stop["stopped_at"]) for stop in stops if timeguard.instant(stop["stopped_at"]) >= begin]
        # A receipt may be stamped up to five minutes ahead of this runner's clock (issue 58).
        values.append((begin, min(ends) if ends else max(now, begin)))
    if current is not None:
        values.append((timeguard.instant(current), max(now, timeguard.instant(current))))
    merged = []
    for begin, end in sorted(values):
        if end < begin:
            raise ValueError("negative runtime")
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    return merged


def runtime_threshold(run):
    """The running hours without a data backup that dead_man accepts.

    An always_on host has only its nightly backup: every 24 hours, and 25 when the clock goes back in autumn.
    """
    hours = configured(run.target, "backup_runtime_threshold_hours", 24)
    return max(26, hours) if run.always_on else hours


def observe_stop(run, starts, stops):
    """Record that the VM is off or gone when no workflow recorded the stop. Else its last start would count as running for ever.

    The time is that of this run. Nobody knows when the VM really stopped, and a guess could hide a day without a backup.
    """
    newest = max(starts, key=lambda v: timeguard.instant(v["started_at"]), default=None)
    if (run.vm is None or run.power == "deallocated") and newest and (not stops or timeguard.instant(newest["started_at"]) > max(timeguard.instant(v["stopped_at"]) for v in stops)):
        observed = dict(target=run.target, vm_id=run.vm["id"] if run.vm else newest["vm_id"], stop_operation_id="observed-" + operation(),
                        stopped_at=run.now().isoformat(), initialized=False, mode=run.mode)
        run.save_receipt("stop", observed["stop_operation_id"], observed)
        stops.append(observed)


def dead_man(run, *, may_catch_up=False):
    if run.vm is None:
        run.failed = True
        run.lines.append("dead-man: current VM identity unavailable; no receipt trusted")
        return None
    backups, starts, stops = run.groups()
    # After a vault switch the evidence is the destination's (the selector); archive names resolve through the map.
    mapping = receipts.migration_map(run.target)
    if mapping is not None:
        backups = [dict(b, blob=receipts.resolve(b["blob"], mapping)) if isinstance(b.get("blob"), str) and _resolvable(b["blob"]) else b
                   for b in backups]
    now = run.now()
    observe_stop(run, starts, stops)
    current = running_start(run, starts, stops) if run.power == "running" else None
    running = intervals(starts, stops, now, current)
    window = configured(run.target, "pre_stop_backup_window_minutes", 15)
    adapted = [normalized(b) if any(receipts.correlate(normalized(b), s, window_minutes=window) for s in stops) else correlation_record(b) for b in backups]
    result = receipts.dead_man(adapted, stops, running,
        threshold_hours=runtime_threshold(run), window_minutes=window)
    taken = catch_up(run) if result["runtime_exceeded"] and may_catch_up else None
    if taken:
        run.clear("backup-failed")
        return dead_man(run)
    # A backup that failed just now has its own alert. A second one would say the same.
    if result["runtime_exceeded"] and taken is None:
        run.finding("dead-man", "Runtime since latest successful data backup exceeds threshold.", "runtime")
    elif not result["runtime_exceeded"] and (run.power == "deallocated" or current is not None or starts):
        run.clear("dead-man", "runtime")
    matched = [s for s in stops if any(correlate(b, s, window) for b in backups)]
    covered = [s["stopped_at"] for s in matched]
    if run.always_on:
        # The disk outlives a stop, so a later backup holds the data. This host may never have a later stop with a backup.
        covered += [b["completed_at"] for b in backups]
    latest = max(map(timeguard.instant, covered), default=None)
    for s in stops:
        key = "stop-" + s["stop_operation_id"]
        if s.get("initialized") is False and not s["stop_operation_id"].startswith("observed-"):
            run.clear("dead-man", key)
            continue
        if s in result["unmatched_stops"] and (latest is None or timeguard.instant(s["stopped_at"]) > latest):
            run.finding("dead-man", "Stop has no correlated data backup.", key)
        else:
            if s in result["unmatched_stops"]:
                if "dead-man history: older unmatched stops superseded" not in run.lines:
                    run.lines.append("dead-man history: older unmatched stops superseded")
            run.clear("dead-man", key)
    if run.receipts_valid:
        run.clear("dead-man", "receipts")
        if latest is not None and latest > now - timedelta(days=47):
            # The receipt of a stop is read for at least 47 days. After that, the loop above does not see its alert any more.
            run.notifications.expire("dead-man", run.target, "stop-[A-Za-z0-9_-]+", {"stop-" + s["stop_operation_id"] for s in stops},
                                     "Closed: this stop is older than the records that ph-ops reads, and there is a later backup.")
    newest = max((timeguard.instant(b["completed_at"]) for b in backups), default=None)
    if newest is not None:
        # A new VM can have the same vm_id, so a failure from before this VM was created stays open.
        run.notifications.overtake("backup-failed", run.target, "ops", timeguard.instant(run.vm["timeCreated"]), newest,
                                   "Closed: this server has a newer data backup, from " + newest.isoformat(timespec="seconds") + ".")
    return result


def _resolvable(name):
    try:
        receipts.resolve(name)
        return True
    except ValueError:
        return False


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


def known_start(run, starts=None, stops=None):
    """The start of the running VM from ARM, else from its receipts, else None."""
    try:
        return azure.start_time(run.target)
    except Exception:
        if starts is None:
            _, starts, stops = run.groups()
        record = newest_start(open_starts(run, starts, stops))
        if record is not None:
            run.lines.append("uptime: using newest current-VM start receipt")
            return timeguard.instant(record["started_at"])
        return None


def running_start(run, starts=None, stops=None):
    started = known_start(run, starts, stops)
    if started is None:
        run.failed = True
        run.lines.append("uptime unavailable: no ARM time or current start receipt; unmatched stops still checked")
    return started


def open_starts(run, starts, stops):
    """The start receipts of this VM that no stop receipt follows."""
    stopped = max((timeguard.instant(v["stopped_at"]) for v in stops), default=None)
    return [v for v in starts if of_this_vm(run, v) and (stopped is None or timeguard.instant(v["started_at"]) > stopped)]


def running_since(start):
    """The start of the run that a receipt belongs to: an observed one can name an earlier start (observe_start)."""
    begin = timeguard.instant(start["started_at"])
    try:
        return min(begin, timeguard.instant(start["running_since"])) if start.get("observed") is True else begin
    except (KeyError, ValueError, TypeError):
        return begin


def newest_start(starts):
    """The newest ph-power start, else the earliest observed one, else None.

    observe_start writes a receipt only while no other one can be read, or on an
    always_on host while the newest is over 30 days old, so an observed start
    never replaces an earlier clock and never postpones a stop.
    """
    opened = [v for v in starts if v.get("observed") is not True]
    return (max if opened else min)(opened or starts, key=lambda v: timeguard.instant(v["started_at"]), default=None)


def session_hours(run):
    """The hours from a start to the stop_due_at of its receipt. An always_on host gets a date only to keep the format."""
    return timeguard.EXPIRY / timedelta(hours=1) if run.always_on else min(14, configured(run.target, "daily_run_hours", 14))


def observe_start(run):
    """Give a running VM with no known start one start receipt, so that its runtime limits apply (issue 58).

    ARM may give no start time (the sample response has none for PowerState/running), and a VM that ph-power did
    not start has no receipt. The clock then begins at first sight. Later passes find this receipt and write no
    other. Its name has the ph-power form, which deploy.PRE_DATA_RECORD accepts for a target that never held data.

    An always_on host also gets one when ARM gives the start, and again 30 days after its newest: receipts older than
    47 days are not read (read_receipts), and ph-backup-verify knows the days that a host ran only from them.
    https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/instance-view
    """
    if run.power != "running":
        return
    if not run.always_on:
        try:
            azure.start_time(run.target)
            return
        except Exception:
            pass
    _, starts, stops = run.groups()
    begin = run.now()
    opened = open_starts(run, starts, stops)
    if opened and not (run.always_on and begin - max(timeguard.instant(v["started_at"]) for v in opened) > timeguard.EXPIRY):
        return
    try:
        hours = session_hours(run)
    except Exception:
        hours = 14
    receipt = dict(target=run.target, vm_id=run.vm["id"], started_at=begin.isoformat(),
                   stop_due_at=(begin + timedelta(hours=hours)).isoformat(), observed=True)
    if opened:
        # The older receipts leave the horizon before the backups of their days leave the weekly check.
        receipt["running_since"] = min(map(running_since, opened)).isoformat()
    run.save_receipt("start", operation(), receipt)
    run.lines.append("uptime: start receipt written: always-on, and the newest one was missing or over 30 days old" if run.always_on else
                     "uptime: start receipt written at first sight; the runtime limits count from now")


def named_starts(run):
    """Validated current-VM start receipts with their names (start-<run id>-<attempt>.json)."""
    now, result = run.now(), []
    for name, value in run.records():
        if re.fullmatch(r"start-[A-Za-z0-9_-]+\.json", name):
            _, starts, _ = receipt_groups([(name, value)], target=run.target, vm_id=run.vm["id"], now=now)
            result.extend((name, start) for start in starts)
    return result


def of_this_vm(run, start):
    """False for a start of an earlier VM: a rebuild keeps the ARM resource ID, and a park writes no stop receipt."""
    return timeguard.instant(start["started_at"]) >= timeguard.instant(run.vm["timeCreated"])


def latest_stop(run):
    _, _, stops = receipt_groups(run.records(), target=run.target, vm_id=run.vm["id"], now=run.now())
    return max((timeguard.instant(v["stopped_at"]) for v in stops), default=None)


def current_start(run, started):
    """Return this boot's start receipt, or None.

    Only a start receipt of this VM (of_this_vm) that is newer than every stop
    receipt and within the ten-minute start wait of the ARM start time belongs
    to this boot, so an older boot's deadline never stops a new one. The ARM
    start time to start-receipt gap is an assumption for live probes.
    """
    stopped = latest_stop(run)
    return newest_start([v for _, v in named_starts(run) if of_this_vm(run, v)
                         and (stopped is None or timeguard.instant(v["started_at"]) > stopped)
                         and (started is None or abs(timeguard.instant(v["started_at"]) - started) <= timedelta(minutes=10))])


def unreadable(run):
    """True when a start or stop receipt is unreadable or invalid and can belong to this VM."""
    invalid = []
    receipt_groups(run.records(), target=run.target, vm_id=run.vm["id"], now=run.now(), invalid=invalid)
    return any(name in invalid and name.startswith(("start-", "stop-")) and value.get("vm_id", run.vm["id"]) == run.vm["id"]
               for name, value in run.records())


def running_session(run, hours):
    """Return (started_at, stop_due_at) of a VM that already runs, for the receipt of a repeated start (issue 58).

    The newest start receipt of this VM that no stop receipt follows owns the
    host, as in session_state, also after a restart outside ph-power; without
    one, the ARM start counts. None: no session is open and ARM has no start
    time, so a new clock supersedes nothing. Raises when a start or stop
    receipt is unreadable, because it can belong to an open session.
    """
    if unreadable(run):
        raise ValueError("unreadable start or stop receipt")
    _, starts, stops = receipt_groups(run.records(), target=run.target, vm_id=run.vm["id"], now=run.now())
    record = newest_start(open_starts(run, starts, stops))
    if record is not None:
        return timeguard.instant(record["started_at"]), timeguard.instant(record["stop_due_at"])
    try:
        started = timeguard.instant(azure.start_time(run.target))
    except Exception:
        return None
    return started, started + timedelta(hours=hours)


def recorded_deadline(run, started):
    """Return stop_due_at from this boot's start receipt, or None (current_start)."""
    found = current_start(run, started)
    return None if found is None else timeguard.instant(found["stop_due_at"])


DRILL_CAP = timedelta(hours=3)


def drill_valid(name):
    """P-B: the instance drill_target, is_drill true, active, the vault subscription and rg-<prefix>-drill.

    One predicate for ph-move (move.drill_valid) and the ph-ops drill cap (stop_due).
    """
    value = config.instance()
    if name != value.get("drill_target", "drill"):
        return False
    entry = config.target(name)
    vault, prefix = value.get("vault_subscription_id"), value.get("prefix")
    return (entry.get("is_drill") is True and entry.get("status") == "active" and isinstance(vault, str)
            and isinstance(prefix, str) and isinstance(entry.get("subscription_resource_id"), str)
            and entry["subscription_resource_id"].lower() == ("/subscriptions/" + vault).lower()
            and entry.get("resource_group_name") == "rg-" + prefix + "-drill")


def expired(run):
    """True from the date in the expires tag; an absent or unreadable date is no limit here (expires raises its alert)."""
    try:
        return timeguard.instant(azure.expires(run.vm["tags"])) <= run.now()
    except (ValueError, TypeError):
        return False


def stop_due(run):
    """Due at the recorded start deadline, the daily runtime or the 14 h cap; a drill target also at 3 h.

    The drill cap (ADR "Moving subscriptions", Drill): when drill_valid(run.target) (the full drill record, not
    only the drill_target name) and the observed start is known, the VM is due at that start plus DRILL_CAP; a
    None start leaves the other limits, and an unreadable drill record leaves them too. ops.stop's pre-stop
    backup rule (host_initialized(run.state), from host_state) is unchanged for a drill.
    Each limit is due at equality. This is a predicate, not a scheduler:
    ph-host-monitor dispatches the scheduled ph-power stop and ph-ops is the
    backstop. ph-ops runs at 07:00-23:00 UTC every two hours (callers.SCHEDULES),
    so the backstop stops a VM up to two hours after its limit inside that span
    and up to eight hours after it between 23:00 and 07:00 UTC, plus job start,
    the bounded maintenance wait, the pre-stop backups and ARM deallocation.
    The expires tag and the ARM uptime come first: a VM that is due by them
    stops without a receipt download, which can fail or take long.
    An always_on host (config.always_on, never a drill) has only the expires date.
    """
    if run.power != "running":
        return False
    if expired(run):
        return True
    if run.always_on:
        return False
    due = False
    started = running_start(run)
    if started is not None:
        uptime = run.now()-started
        due = uptime >= timedelta(hours=14)
        try:
            due |= uptime >= timedelta(hours=configured(run.target, "daily_run_hours", 14))
        except Exception:
            run.failed = True
            run.lines.append("stop due: invalid daily_run_hours; hard cap remains active")
        try:
            due |= uptime >= DRILL_CAP and drill_valid(run.target)
        except Exception:
            run.lines.append("stop due: drill check unavailable; other limits remain active")
    if due:
        return True
    try:
        deadline = recorded_deadline(run, started)
        return deadline is not None and deadline <= run.now()
    except Exception:
        run.lines.append("stop due: recorded start deadline unavailable; uptime limits remain active")
        return False


# Issue 107: an automatic ph-power stop names its session, the GitHub run id of
# the ph-power start run; that start's receipt is start-<session>-<attempt>.json.
SESSION = re.compile(r"[1-9][0-9]{0,19}")
SESSION_GRACE = timedelta(minutes=15)


def session_state(run, session):
    """Classify an automatic stop's session inside the host concurrency group.

    Returns (state, deadline, attempt), deadline the stop_due_at of the session's
    newest receipt and attempt the run attempt of the start that wrote it.
    "superseded": the session's start receipt exists but a stop receipt or
    another session's start receipt follows it, or it belongs to an earlier VM
    (of_this_vm), so the session is over and the stop must not touch the host. "live": the receipt belongs to the
    current boot (a start on a VM that was already running keeps the boot).
    "restarted": the ARM start is more than the ten-minute start wait after
    the receipt but no ph-power receipt follows it (a portal or CLI restart,
    Azure service healing or a redeploy); the session still owns the host and
    its own deadline applies, because stop_due's boot-bound deadline and
    uptime restart with the ARM start. "unopened": every start and stop receipt
    is readable and none names the session, so its start failed before it wrote
    one and owns no session. "unverified": a receipt that can matter is
    unreadable or invalid. For both, the caller falls back to stop_due.
    """
    try:
        pattern = re.compile(r"start-" + session + r"-([1-9][0-9]{0,9})\.json")
        starts = named_starts(run)
        mine = [(int(match[1]), record) for name, record in starts if (match := pattern.fullmatch(name))]
        if not mine:
            named = any(pattern.fullmatch(name) for name, _ in run.records())
            return "unverified" if named or unreadable(run) else "unopened", None, 0
        attempt, record = max(mine, key=lambda item: item[0])
        begin = timeguard.instant(record["started_at"])
        deadline = timeguard.instant(record["stop_due_at"])
        stopped = latest_stop(run)
        # An observed start (observe_start) opens no session.
        newer = any(timeguard.instant(value["started_at"]) > begin for name, value in starts
                    if not pattern.fullmatch(name) and value.get("observed") is not True)
        rebuilt = not of_this_vm(run, record)
    except Exception:
        return "unverified", None, 0
    if rebuilt or newer or stopped is not None and stopped >= begin:
        return "superseded", deadline, attempt
    try:
        started = azure.start_time(run.target)
    except Exception:
        started = None
    if started is not None and timeguard.instant(started) - begin > timedelta(minutes=10):
        return "restarted", deadline, attempt
    return "live", deadline, attempt


def due_within(run, delta, deadline=None):
    """stop_due, or the session deadline, evaluated delta later; a probe only, it never stops."""
    clock = run.clock
    run.clock = lambda: timeguard.instant(clock()) + delta
    try:
        return stop_due(run) or deadline is not None and deadline <= run.now()
    finally:
        run.clock = clock


def session_stop(run, session):
    """Stop only a host whose session is live and due; ADR 0001 decision 15.

    ph-power holds sf-host-<target> here, so no start or deploy interleaves.
    Success means ARM confirmed deallocation, or the session is provably over
    or was never opened and the host is not due, or a repeated attempt of its
    start opened it later and has its own stop request.
    On an always_on host no session is ever due: only the expires date stops it.
    """
    if run.power == "deallocated":
        stop(run)
        return
    if run.always_on:
        if expired(run):
            stop(run, "expires")
        else:
            run.lines.append("stop: skipped: always-on")
        return
    state, deadline, attempt = session_state(run, session)
    if state == "superseded":
        run.lines.append(f"stop: skipped: session-superseded ({session})")
        return
    if state == "restarted":
        run.lines.append(f"stop: session {session} host restarted outside ph-power; its deadline applies")
    if run.power is None:
        run.failed = True
        run.lines.append(f"stop: skipped: session-{state}: power state unavailable")
        return
    if run.power != "running" or due_within(run, timedelta(0), deadline):
        stop(run, f"session {session} due")
        return
    if state in ("live", "restarted", "unopened") and due_within(run, SESSION_GRACE, deadline):
        end = run.now() + SESSION_GRACE
        while run.now() < end:
            run.sleep(min(60, max(1, (end - run.now()).total_seconds())))
            if due_within(run, timedelta(0), deadline):
                stop(run, f"session {session} due")
                return
    # A deadline this close can belong to this start: its boot can be later than its job, and its receipt can
    # be lost. Then fail, because the monitor's three attempts still reach the deadline and a success ends them.
    if not due_within(run, 3 * SESSION_GRACE, deadline):
        if state == "unopened":
            run.lines.append(f"stop: skipped: session-unopened ({session}): its start wrote no receipt and owns no session; the host is not due")
            return
        # All attempts of a start share its run id. This stop can be the one of an earlier attempt that
        # opened no session; the monitor asks again at the deadline of the newest.
        if state in ("live", "restarted") and attempt > 1:
            run.lines.append(f"stop: skipped: session-repeated ({session}): attempt {attempt} of its start owns the session; the host is not due")
            return
    run.failed = True
    run.lines.append("stop: skipped: " + ("session-unverified" if state == "unverified" else "session-not-due") + f" ({session})")


def recover(run):
    op = (run.kit or {}).get("last-op") or {}
    # A backup or restore is unresolved while the kit's service-op journal is
    # not complete (backup-restore.py require_no_service_operation), whatever
    # last-op says: main() can mark last-op failed while service-op is still
    # running. kit-control.py recover_service_operation() handles that journal
    # first and returns without touching an upgrade, so it also precedes the
    # handoff report; with no unresolved journal, recover only handles upgrades.
    unresolved = service_unresolved(run.kit)
    interrupted = (unresolved or op.get("operation") == "upgrade"
                   and op.get("phase") in RECOVERY_PHASES - {"healthy-awaiting-handoff"})
    if op.get("phase") == "healthy-awaiting-handoff" and not unresolved:
        run.lines.append("recover: healthy-awaiting-handoff; awaiting reviewed caller handoff, then ph-deploy finalize_handoff=true")
    elif interrupted and host_initialized(run.state) and opscheck.allowed(run.mode, "recover"):
        result = run.long("sf-recover", ["sfctl", "recover"])
        if result is None or result.exit_code:
            run.failed = True
            return False
        return True
    else:
        run.lines.append("recover: skipped: no eligible initialized interrupted operation")


def recover_and_refresh(run):
    """recover, then the new journals, which decide whether catch_up may take a backup."""
    if recover(run) and run.always_on:
        run.recovered = True
        run.kit = runcmd.kit_status(run.target)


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
    """Alert from three days before the date in the expires tag, and for a date that no deployment wrote."""
    try:
        until = timeguard.instant(azure.expires(run.vm["tags"]))
        left = until - run.now()
    except (ValueError, TypeError):
        state = "The server has no readable expiry date (the VM tag expires), so no date limits how long it stays in use."
    else:
        if timedelta(days=3) < left <= timeguard.EXPIRY:
            run.clear("expires")
            return
        day = until.strftime("%Y-%m-%d %H:%M UTC")
        state = (f"The server's expiry date, {day}, is later than any deployment sets." if left > timedelta(days=3) else
                 f"The server expires on {day}. After that, every ph-ops run stops it." if left > timedelta(0) else
                 f"The server expired on {day}. Every ph-ops run now stops it.")
    run.finding("expires", state + " Nothing is deleted. NEXT: run this command, then approve the run in GitHub:\n\n"
                "gh workflow run ph-deploy.yml --repo " + os.environ["GITHUB_REPOSITORY"] + " --ref main -f target=" + run.target
                + "\n\nIf nothing changed on main, the run deploys the same release again. It starts the server if it is off, sets the date "
                "to 30 days later and closes this issue. Renew the worker's GitHub token at the same time: it also lasts 30 days "
                "(docs/operator/first-deploy.md, \"Renew the server's expiry date\").")


def host_off(run, stopped=None):
    """Alert while an always_on host is off. It never starts the host. An unreadable power state changes nothing."""
    if run.vm is None or not run.always_on or run.power == "running":
        run.clear("host-off")
        return
    if run.power not in ("deallocated", "stopped"):
        return
    why = {"expires": "This ph-ops run stopped it, because its expiry date has passed. ",
           "cost": "This ph-ops run stopped it, because the cost forecast is too high. "}.get(stopped) or (
        "Its expiry date has passed, so ph-ops stops it at every run. " if expired(run) else "")
    run.finding("host-off", "This server is set to run 24 hours a day (always_on), but it is off. " + why
                + "The usual reasons are: the expiry date has passed, the cost forecast is too high, an Azure budget stopped it, "
                "a person stopped it, or Azure had a problem. Where to look: the open issues expires, cost-forecast and "
                "stop-outstanding of this target, the last runs of ph-ops, ph-cost-guard and ph-power under Actions, and the "
                "Activity log of the VM in the Azure portal. No workflow starts the server again. "
                "NEXT: solve the reason first (after the expiry date: renew it with the command in the issue expires), then start the "
                "server with this command:\n\n"
                "gh workflow run ph-power.yml --repo " + os.environ["GITHUB_REPOSITORY"] + " --ref main -f target=" + run.target
                + " -f action=start\n\nThe next ph-ops run closes this issue when the server runs.")


MEMORY_NAMES = {"paperclip": "Paperclip", "hermes": "Hermes", "other": "outside the two applications"}
MEMORY_TOP = 10**7  # A larger count or limit (in MiB) is no real value.


def memory(run):
    """Show the memory report of the kit, and alert while it counts processes that Linux stopped in the last 7 days.

    The host is not trusted: only whole numbers in range leave this function. A count that is null, missing or wrong neither
    opens nor closes the alert, and a VM that is gone closes it. This is no duty, because it must not fail the run, also when
    GitHub refuses the alert.
    """
    if run.vm is None:
        memory_alert(run, dict.fromkeys(MEMORY_NAMES, 0))
        return
    if run.kit is None:
        if run.power == "running":
            run.lines.append("memory: no status from the host")
        return
    report = run.kit.get("memory")
    if report is None:
        run.lines.append("memory: not reported by the kit")
        return
    parts = {name: report.get(name) if isinstance(report, dict) else None for name in MEMORY_NAMES}
    parts = {name: part if isinstance(part, dict) else {} for name, part in parts.items()}
    def number(name, key):
        value = parts[name].get(key)
        return value if type(value) is int and 0 <= value <= MEMORY_TOP else None
    killed = {name: number(name, "killed_7d") for name in MEMORY_NAMES}
    def limit(name):
        value = number(name, "limit_mib")
        # The kit sends null when there is no limit, and also when no container of the application runs.
        return f"{value} MiB" if value is not None else "none or not running" if parts[name].get("limit_mib", "") is None else "unknown"
    run.lines.append("memory: processes stopped in the last 7 days: "
                     + ", ".join(f"{name} {'unknown' if count is None else count}" for name, count in killed.items())
                     + "; limit: " + ", ".join(f"{name} {limit(name)}" for name in ("paperclip", "hermes")))
    memory_alert(run, killed)


def memory_alert(run, killed):
    try:
        if any(killed.values()):
            run.finding("memory-kill", memory_text(killed))
        elif None not in killed.values():
            run.clear("memory-kill")
    except Exception:
        run.lines.append("memory alert: notification unavailable; the next run tries again")


def memory_text(counts):
    killed = {name: count for name, count in counts.items() if count}
    text = ("Linux stopped processes on this server in the last 7 days, because they needed too much memory: "
            + ", ".join(f"{MEMORY_NAMES[name]} {count}" for name, count in killed.items()) + ".\n\n")
    if set(killed) & {"paperclip", "hermes"}:
        text += ("In an application: a job of that application was stopped, for example a build. The application reached its memory "
                 "limit, or the whole server was full. There is a limit only when both applications are installed.")
        if list(counts.values()).count(0) == 2:  # An unknown count is no 0, and "other" can contain an application too (see below).
            text += " The other application, if it is installed, kept running."
        text += "\n\n"
    if "other" in killed:
        text += ("Outside the two applications: the whole server ran out of memory. Linux stopped something else on it, for example "
                 "the database, so both applications can have had a problem. In the first 7 days after the upgrade that brought the memory "
                 "limits, this number can also contain processes of the two applications from before the upgrade.\n\n")
    return text + ("NEXT: check that the applications open, and start the stopped job again. If it happens again, run fewer jobs at the "
                   "same time, or give the server more memory (docs/operator/first-deploy.md, \"Change the size\"). More about this "
                   "alert: docs/operator/alerts.md, memory-kill.\n\nYou do not have to close this issue. A ph-ops run closes it when "
                   "Linux stopped nothing for 7 days. If you close it earlier, the next run opens it again.")


UPDATE_AGE = timedelta(days=14)
UPDATE_START = timedelta(hours=2)  # after a start of the server, its update has ended by then


def updates(run):
    """Show the update report of the kit (Docker, Tailscale, Ubuntu), and alert when an update went wrong or none works.

    As for memory: only known words and dates of the host leave this function, and it is no duty.
    """
    if run.vm is None:
        update_alert(run, "")
        return
    report = (run.kit or {}).get("updates")
    if not isinstance(report, dict):
        if run.kit is not None:
            run.lines.append("updates: not reported by the kit")
        return
    def date(key):
        try:
            return timeguard.instant(report[key])
        except (KeyError, ValueError):
            return None
    def word(key, yes, no):
        return yes if report.get(key) is True else no if report.get(key) is False else "unknown"
    last, current, held = date("at"), date("current_at"), report.get("held")
    since = current or date("first_at")  # while no run was complete, the 14 days count from the first run
    result = report.get("result")
    if result not in ("ok", "postponed", "running", "failed", "unhealthy") or last is None:
        result = None
    def day(value):
        return "never" if value is None else value.strftime("%Y-%m-%d %H:%M UTC")
    run.lines.append(f"updates: last complete run for Docker and Tailscale: {day(current)}; last run: {result or 'none'}"
                     + (f" at {day(last)}" if result else "") + f"; Docker updates: {word('docker', 'on', 'off')}; held packages: "
                     + (str(held) if type(held) is int and 0 <= held <= 99 else "unknown") + "; security updates of Ubuntu: "
                     + word("security_updates", "on", "OFF") + "; restart: " + word("reboot_waits", "waiting", "not needed"))
    if result == "failed":
        problem = "The update did not end well."
    elif result == "running":
        if (run.kit_at or run.now()) - last < timedelta(hours=1):
            return  # It still ran when the host answered. This run can be much longer.
        problem = "The update was cut off, for example because the server stopped."
    elif result == "unhealthy" and run.healthy is not True:
        if run.healthy is not False:
            return  # Nobody knows if it is healthy again.
        problem = "The health check failed after the update, and the server is still not healthy."
    elif result is None:
        return
    elif since is None or run.now() - since > UPDATE_AGE:
        # Also after "ok": then the update does not run any more. A server that was off for long first gets time for it.
        try:
            started = known_start(run)
        except Exception:
            started = None
        if started is None or run.now() - started < UPDATE_START:
            return
        problem = "No update worked in the last 14 days or longer." if since else "No update was complete on this server yet."
    else:
        problem = ""
    update_alert(run, problem and f"Docker and Tailscale on this server update by themselves. The last run was at {day(last)}. " + problem)


def update_alert(run, text):
    try:
        if text:
            run.finding("host-update", text + " The next run tries again: at night, or at the next start of the server.\n\n"
                        "NEXT: check that the applications open. Then follow docs/operator/first-deploy.md, \"If an update of Docker or "
                        "Tailscale fails\".\n\nYou do not have to close this issue. A ph-ops run closes it when the server is good again.")
        else:
            run.clear("host-update")
    except Exception:
        run.lines.append("update alert: notification unavailable; the next run tries again")


SCAN_EVERY, SCAN_LATE = timedelta(days=7), timedelta(days=14)
SCAN_TIME = timedelta(minutes=30)  # more than the installation of nmap (5 minutes) and the two scans need together
SCAN_LIMIT = ("--host-timeout", "10m")  # for each scan; a scan that reaches it is incomplete


def last_scan(run):
    """When ph-ops or ph-deploy last stored a scan of this VM without an open port, or None. The time is that of the storage service."""
    prefix = receipts.naming(run.target, "port-scan", run.vm["vmId"]).removesuffix(".json") + "-"
    with vault_session(run.target):
        return max(map(_listed_at, azure.blob_list(run.target, account(run.target), "backups", prefix, identity="ops")), default=None)


def scan_overdue(run, since):
    """Make the run red after 14 days without a complete scan. since is None when the records could not be read."""
    if since is not None and run.now() - since > SCAN_LATE:
        run.failed = True
        run.lines.append("port scan: there is no record of a complete scan in the last 14 days")


def port_scan(run):
    """Repeat the port scan of ph-deploy once a week, from this runner, while the server is on.

    It comes last and is no duty, so it delays no backup, renewal or stop of this run. The address is the tag that only the
    deploy identity can write: the server cannot send the scan to another address. Only a complete scan without an open port
    is stored, so every other result is tried again by the next run. A scan that is due and does not run also counts for the 14 days.
    """
    if run.vm is None:
        return
    address, since = run.vm["tags"].get("sf-public-ip"), None
    if run.power != "running":
        run.lines.append("port scan: did not run: the server is not on (Azure says: " + str(run.power) + ")")
        return
    if address is None:
        # Normal while the upgrade is not finalized, or not started (then the mode is not normal). After that, a write of the tag failed.
        if run.mode != "normal" or any(key in run.vm["tags"] for key in azure.RECOVERY_TAGS):
            run.lines.append("port scan: did not run: the address is not known; it is stored when the upgrade is finalized, or by a ph-deploy run at the approved release")
            return
        run.lines.append("port scan: did not run: the address is not known; dispatch ph-deploy again, which stores it")
    try:
        last = last_scan(run)
        since = last or timeguard.instant(run.vm["timeCreated"])
        if address is None:
            scan_overdue(run, since)
            return
        if last is not None and run.now() - last < SCAN_EVERY:
            run.lines.append("port scan: not due; the last one, without an open port: " + last.date().isoformat())
            return
        skipped = None
        if not run.find_deadline("port scan"):
            skipped = "the end of this job is not known"
        elif due_within(run, SCAN_TIME) or run.deadline - run.now() < SCAN_TIME:
            skipped = "a stop or the end of this job is near"
        if skipped:
            run.lines.append("port scan: did not run: " + skipped + "; the next run tries again")
            scan_overdue(run, since)
            return
        from . import deploy, install  # deploy imports this module.
        install.install("nmap", timeout=300)
        try:
            deploy.port_scan(str(ipaddress.ip_address(address)), *SCAN_LIMIT)
        except context.WorkflowError as exc:
            if exc.reason != "port-scan-open":
                raise
            run.failed = True
            run.finding("port-scan-open", port_scan_text(run.target, exc.guidance))
            return
        if azure.power_state(run.target) != "running":
            raise ValueError("a server that is off has no open port")
        run.clear("port-scan-open")
        write_receipt(run.target, "port-scan", run.vm["vmId"] + "-" + operation(),
                      dict(target=run.target, vm_id=run.vm["id"], scanned_at=run.now().isoformat()))
        run.lines.append("port scan: no open port")
    except Exception:
        run.lines.append("port scan: NOT complete, so it says nothing about the ports; the next run tries again")
        scan_overdue(run, since)


def port_scan_text(target, ports):
    return ("A scan from the internet reached this server: " + ports + ". No port may be open, because you reach the server only "
            "through Tailscale. NEXT: stop the server with this command, then report the ports:\n\n"
            "gh workflow run ph-power.yml --repo " + os.environ["GITHUB_REPOSITORY"] + " --ref main -f target=" + target
            + " -f action=stop\n\nYou do not have to close this issue. While the server is on, each ph-ops run scans it again, and closes "
            "this issue when no port is open.")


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


def old_trust(run):
    """6.10: old-trust-destroy only after switch, a valid verify manifest and the 30-day retention after barrier_at."""
    block = config.vault_move()
    if block is None or block["state"] != "switched":
        return
    if block.get("old_trust_destroyed") is True:
        run.clear("old-trust-destroy", "vault-move")
        run.lines.append("old trust: destroyed")
        return
    from . import vaultmove
    line = vaultmove.old_trust_status(block, run.now())
    if line is not None:
        run.lines.append(line)
        return
    run.finding("old-trust-destroy", "Restore verification and the backups retention allow retiring the source vault, but "
                "this release cannot do it. Confirm a successful ph-deploy for each repointed active host (this alert reads "
                "only the committed host input) and run the post-switch source check. Then stop: keep the old trust, leave "
                "this issue open and do not set vault_move.old_trust_destroyed. PH/bootstrap/README.md section "
                "\"Vault migration\", step 10, says why.", "vault-move")


def handoff(run):
    tags = run.vm["tags"]
    # Contents is authoritative for handoff; issue state is never an input.
    unresolved = bool(tags.get("sf-recovery-sha"))
    for file in callers.CALLERS:
        path = context.repo_path()+"/contents/.github/workflows/"+file+"?"+urllib.parse.urlencode({"ref":context.trusted_config_sha()})
        value = context.github(path)
        text = base64.b64decode(value["content"], validate=False).decode("ascii")
        jobs = callers.parse(text, file, source=selfref.verify()["workflow_repository"])
        entry = next((job for job in jobs if job.target == run.target), None)
        unresolved |= entry is None or entry.uses.rsplit("@",1)[1] != tags.get("sf-approved-sha")
    kinds = ("handoff-pending", "handoff-expiring", "handoff-expired")
    if not unresolved:
        for kind in kinds:
            run.clear(kind)
        return
    if not tags.get("sf-recovery-until"):
        run.finding("handoff-pending", "Per-target reviewed caller handoff is incomplete; Owner action required.")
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


def ignored_setting(run):
    try:
        if "always_on" in config.instance():
            run.lines.append(config.ALWAYS_ON_IGNORED)
    except config.ConfigError:
        pass  # The duties that need this file report it.


def fenced(target):
    """None, which is no yes, when the configuration cannot be read: a server in use must not lose the stop that is due."""
    try:
        return config.target(target).get("status") == "fenced"
    except config.ConfigError:
        return None


# The alerts that ask for a server in use. For a fenced target nothing checks them any more.
FENCED_CLOSES = (("expires", "ops"), ("host-off", "ops"), ("token-expiry", "ops"), ("handoff-pending", "ops"),
                 ("handoff-expiring", "ops"), ("handoff-expired", "ops"))
# These can still say something about a server that runs, so they close only when it is off or gone.
FENCED_OFF_CLOSES = (("cost-forecast", "ops"), ("cost-forecast", "ph-ops"), ("cost-authz", "ops"),
                     ("cost-authz", "ph-ops"), ("memory-kill", "ops"), ("host-update", "ops"), ("agent-unavailable", "ops"),
                     ("port-scan-open", "ops"),
                     ("host-uninitialized", "ops"), ("sha-mismatch", "ops-ph-ops"), ("sha-mismatch", "ops-ph-power"),
                     ("sha-mismatch", "ops-ph-cost-guard"))


def fenced_ops(run):
    """A fenced server must stay off. This run only looks: it sends no command to the host, and it does not stop the VM.

    dead-man, backup-failed and host-first-backup-failed stay open: the newest data can be only on the disk of this server.
    """
    run.mode = "fenced"

    def observe():
        run.vm = azure.vm_show(run.target)
        run.power = azure.power_state(run.target) if run.vm else None
        run.vm_observed = True

    text = "Closed: this target is fenced, so its server must stay off and nothing checks this any more."

    def close(kinds):
        for kind, key in kinds:
            run.clear(kind, key, text=text)

    def record_stop():
        _, starts, stops = run.groups()
        observe_stop(run, starts, stops)
        if run.receipts_valid:
            run.clear("dead-man", "receipts")

    run.duty("VM observation", observe)
    run.duty("alerts of a server in use", lambda: close(FENCED_CLOSES))
    if run.vm_observed and (run.vm is None or run.power == "deallocated"):
        run.lines.append("fenced: the server is " + ("off" if run.vm else "gone") + ", as it must be")
        run.duty("alerts of a server that runs", lambda: close(FENCED_OFF_CLOSES))
        # Every key: ph-host-monitor has one for each session and each workflow, and it does not look at a fenced target.
        run.duty("stop alert resolution", lambda: run.notifications.expire("stop-outstanding", run.target, "[^ ]+", set(), text))
        run.duty("fenced alert", lambda: run.clear("fenced-running"))
        run.duty("stop observation", record_stop)
    elif run.vm_observed and run.power != "deallocating":
        run.duty("fenced alert", lambda: run.finding("fenced-running",
            "This server is fenced: its status in config/targets/" + run.target + ".json is fenced, so another server does its work, or "
            "will do it. But it is not off (Azure says: " + str(run.power) + "). Both servers can then do the same jobs and answer the same "
            "messages, and you pay for it. ph-ops does not stop it by itself. NEXT: stop it with this command:\n\n"
            "gh workflow run ph-power.yml --repo " + os.environ["GITHUB_REPOSITORY"] + " --ref main -f target=" + run.target
            + " -f action=stop\n\nIf the run is red and the VM already has a lock, delete the lock first: it can also block the stop. Afterwards "
            "lock the VM again, because only a lock stops a start in the Azure portal: docs/operator/restore.md, \"Cases 1 and 2: "
            "make a replacement server\", step 2. The next ph-ops run closes this issue when the server is off."))
    for name, callback in (("WORM", worm), ("old trust", old_trust)):
        run.duty(name, lambda callback=callback: callback(run))
    run.finish()
    return run


def ops(target=None, *, clock=None, sleep=time.sleep, deadline=None):
    target = target or os.environ["SF_TARGET"]
    context.require_host(target)
    run = Run(target, "ph-ops.yml", clock or _utcnow, sleep, deadline)
    off = fenced(target)
    if off:
        return fenced_ops(run)
    try:
        run.begin()
        ignored_setting(run)
        absent = run.vm is None and run.vm_observed
        stopped = None
        if run.vm is not None:
            inside = duty_window(run)
            due_values = []
            run.duty("stop due", lambda: due_values.append(stop_due(run)))
            if run.power == "deallocated":
                # A deallocation that was not confirmed in time can still end, or the operator stopped the VM.
                run.duty("stop alert resolution", lambda: run.clear("stop-outstanding"))
            excess = []
            if due_values != [True] and run.power not in (None, "deallocated"):
                run.duty("cost forecast", lambda: excess.extend(forecast_excess(run)))
            due = due_values == [True] or bool(excess)
            delivered = []
            if run.proof == "restore" and run.mode == "recovery" and (due or not inside):
                run.duty("first-sight backup", lambda: run.finding("host-first-backup-failed", "needs a run at the approved SHA"))
            if due:
                run.lines.append("re-mint, first-sight backup, recover: deferred: stop due")
            elif inside and host_initialized(run.state) and run.mode != "refuse":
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
                stopped = "cost" if excess else "expires"
                run.duty("stop", lambda: stop(run, "cost forecast" if excess else "expires" if run.always_on else
                                              "uptime cap, daily runtime or expires"))
                if excess:
                    run.duty("cost alert", lambda: forecast_alert(run, *excess))
            else:
                run.lines.append("stop: not due")
                run.duty("start observation", lambda: observe_start(run))
            def recovery():
                if not due and inside and run.proof != "restore":
                    run.duty("recover", lambda: recover_and_refresh(run))
                elif not due:
                    run.lines.append("recover: skipped: window or first-sight backup priority")
            if run.always_on:
                recovery()  # First: the kit refuses the catch-up backup while a backup that was cut off is unresolved.
            # A backup needs the credential, so none is tried after a re-mint that failed or was deferred.
            run.duty("dead-man", lambda: dead_man(run, may_catch_up=not due and inside and delivered == [True]))
            if not run.always_on:
                recovery()
            run.lines.append("disk usage: not reported by the kit")
            memory(run)
            updates(run)
        elif absent:
            memory(run)
            updates(run)
            run.duty("port scan alert", lambda: run.clear("port-scan-open"))
        else:
            run.duty("dead-man", lambda: dead_man(run))
        if run.vm_observed:
            run.duty("host-off", lambda: host_off(run, stopped))
        for name, callback in (("token expiry", token_expiry), ("expires", expires), ("WORM", worm), ("old trust", old_trust), ("handoff", handoff)):
            if absent and callback not in (worm, old_trust):
                continue  # These two read only configuration, so they also hold for a parked target.
            run.duty(name, lambda callback=callback: callback(run))
    except Exception as exc:
        if isinstance(exc, runcmd.RunCommandTransportError):
            run.transport()
        run.failed = True
        run.lines.append("host observation: failed")
    if off is False:
        run.duty("fenced alert", lambda: run.clear("fenced-running", text="Closed: this target is not fenced any more."))
    port_scan(run)
    run.finish()
    return run


def ops_decommission(target=None):
    target = target or os.environ["SF_TARGET"]
    if config.target(target).get("status") != "decommissioning":
        return
    today = _utcnow().date().isoformat()
    text = "Decommissioning target is unreachable by active-target ops; request a new approved destroy run."
    alerts.open_or_update("decommission-unreachable", target, today, "Decommission requires approval", text)
    status.update("ph-ops.yml", target, text)


def power(target=None, *, clock=None, sleep=time.sleep, deadline=None):
    target = target or os.environ["SF_TARGET"]
    context.require_host(target)
    action = event_input("action")
    if action not in ("start", "stop"):
        raise context.WorkflowError("invalid-request", "action must be start or stop from workflow_dispatch")
    # Issue 107: an absent or empty session is the operator stop, unchanged.
    session = event_input("session")
    if session in (None, ""):
        session = None
    elif type(session) is not str or not SESSION.fullmatch(session) or action != "stop":
        raise context.WorkflowError("invalid-request", "session")
    run = Run(target, "ph-power.yml", clock or _utcnow, sleep, deadline)
    run.vm = azure.vm_show(target)
    if run.vm is None:
        if session is not None:
            run.lines.append(f"stop: skipped: no VM ({session})")
            run.finish()
            return run
        raise context.WorkflowError("invalid-request", "no VM")
    if action == "start":
        config.refuse_fenced(target)  # before the first host command: a fenced VM can already run
        run.duty("authorization", run.decide)
        if not opscheck.allowed(run.mode, "start"):
            run.failed = True
            run.lines.append("start: refused: command outside the authorized mode" + (
                "; the handoff after an upgrade is not complete: finish it (docs/operator/upgrade.md, step 6), then start again"
                if run.vm["tags"].get("sf-recovery-sha") else ""))
            run.finish()
        try:
            hours = session_hours(run)
        except Exception:
            hours = 14
            run.failed = True
            run.lines.append("start: invalid daily_run_hours; using 14 h hard cap")
        # Issue 58: starting a VM that already runs must not restart its runtime clock. The receipt then repeats the
        # running session's start and deadline, so a stop bound to this start also finds the original limit. A power
        # state that cannot be read counts as running. When the receipts cannot be read, no receipt is written: a new
        # one would supersede the open session and postpone its stop.
        started, session_clock, unproven = [], None, False
        try:
            before = azure.power_state(target)
        except Exception:
            before = None
        if before in (None, "running"):
            try:
                session_clock = running_session(run, hours)
            except Exception:
                unproven = True
        def start_and_wait():
            azure.start(target)
            started.append(run.now())
            end = run.now() + timedelta(minutes=10)
            for _ in range(61):
                observed = []
                run.duty("start power observation", lambda: observed.append(azure.power_state(target)))
                if observed == ["running"]:
                    run.power = "running"
                    return
                if run.now() >= end:
                    break
                run.sleep(10)
            raise context.WorkflowError("start-failed", "VM did not become running")
        run.duty("start", start_and_wait)
        if started and unproven:
            run.failed = True
            run.lines.append("start receipt: not written: the VM may already have been running and its receipts are "
                             "unreadable; an earlier scheduled stop stays in force")
        elif started:
            if session_clock is not None:
                run.lines.append("start: the VM was already running; its runtime clock is unchanged" if before else
                                 "start: power state before the start unavailable; the open session's runtime clock is unchanged")
            begin, due = session_clock or (started[0], started[0] + timedelta(hours=hours))
            run.duty("start receipt", lambda: write_receipt(target, "start", operation(), dict(target=target,
                vm_id=run.vm["id"], started_at=begin.isoformat(), stop_due_at=due.isoformat())))
        run.duty("power observation", lambda: setattr(run, "power", azure.power_state(target)))
        run.duty("host status", run.observe_host)
        if host_initialized(run.state):
            run.duty("host services", lambda: start_services(run))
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
        run.duty("power observation", lambda: setattr(run, "power", azure.power_state(target)))
        run.duty("authorization", run.decide)
        run.duty("host status", run.observe_host)
        run.duty("stop", lambda: stop(run) if session is None else session_stop(run, session))
    run.finish()
    return run


def amount(value, *, forecast=False):
    properties = value["properties"]
    if properties.get("nextLink") or forecast and not properties["rows"]:
        raise ValueError("incomplete cost data")
    columns = [i for i, col in enumerate(properties["columns"]) if col["name"].lower() in ("cost", "totalcost", "pretaxcost")]
    if len(columns) != 1:
        raise ValueError("exactly one cost amount column required")
    return number(sum(number(row[columns[0]]) for row in properties["rows"]))


def cost_settings(target, now, read=None):
    """(start, end, monthly_credit, budget of the host). read replaces setting, for the values of a pull request."""
    read = read or setting
    day = read(target, "billing_period_start_day")
    if type(day) is not int or not 1 <= day <= 28:
        raise ValueError("billing period day")
    credit = number(read(target, "monthly_credit"), positive=True)
    cap = number(read(target, "pilot_monthly_cap"), positive=True)
    headroom = number(read(target, "headroom"))
    override = read(target, "override_cost", default=False)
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


def park_reversible():
    """True when this release can bring a parked host back into service.

    That needs both flags: without restore.STAGED_FETCH ph-restore cannot restore the data, and without
    deploy.REAUTHORIZE_RESTORED the restored VM gets no sf-approved-sha, so ph-power and ph-deploy refuse it.
    """
    from . import deploy, restore  # Both import this module.
    return restore.STAGED_FETCH is True and deploy.REAUTHORIZE_RESTORED is True


def has_forecast(value):
    """False when every row is marked as cost so far: with includeActualCost such an answer looks low, but forecasts nothing.

    An answer without the documented CostStatus column gives no such evidence and is accepted.
    https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage
    """
    index = next((i for i, col in enumerate(value["properties"]["columns"]) if col["name"].lower() == "coststatus"), None)
    return index is None or any(str(row[index]).lower() == "forecast" for row in value["properties"]["rows"])


class NoForecast(ValueError):
    """Azure answered that it cannot forecast the subscription. The text says what to do."""

    def __init__(self):
        super().__init__("Azure has no cost forecast for this subscription. The usual cause is too little cost history: a "
                         "forecast needs one week after the first charges")


def forecast_body(start, end):
    # Forecast GranularityType is Daily or Monthly, unlike Query's None.
    # https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage
    return {"type":"Usage", "timeframe":"Custom", "includeActualCost":True,
        "timePeriod":{"from":start.isoformat(), "to":end.isoformat()},
        "dataset":{"granularity":"Daily", "aggregation":{"totalCost":{"name":"Cost", "function":"Sum"}}}}


def forecast(target, start, end, credit):
    """The cost of the subscription at the end of the billing period. Raises for every answer that is not a forecast."""
    try:
        value = cost.forecast(target, forecast_body(start, end))
    except urllib.error.HTTPError as exc:
        # FailedDependency: https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/cost-management-error-codes
        if exc.code == 424 or b"FailedDependency" in exc.read(65536):
            raise NoForecast() from None
        raise
    if value is None or value["properties"]["rows"] == []:  # None: HTTP 204
        raise NoForecast()
    projected = amount(value, forecast=True)
    if not over_forecast(projected, credit) and not has_forecast(value):
        raise NoForecast()
    return projected


def projected_cost(run, start, end, credit, key="ops"):
    """The forecast to the end of the billing period, or None after an alert that fails the run: unreadable is never low.

    Any readable forecast closes the alerts of ph-ops, so that they do not outlive its last run with a VM that is on.
    """
    try:
        projected = forecast(run.target, start, end, credit)
    except cost.CostAuthz:
        run.failed = True
        run.finding("cost-authz", "Forecast authorization failed; evaluation failed closed.", key)
    except NoForecast as exc:
        run.failed = True
        run.finding("cost-forecast", str(exc) + ". Evaluation failed closed.", key)
    except Exception as exc:
        run.failed = True
        run.lines.append("why the cost forecast failed: " + cause(exc))
        run.finding("cost-forecast", "Forecast malformed or unavailable; evaluation failed closed.", key)
    else:
        for kind in ("cost-forecast", "cost-authz"):
            run.duty("ph-ops cost alert resolution", lambda kind=kind: run.clear(kind, "ph-ops"))
        return projected
    return None


def over_forecast(projected, credit):
    return projected > .95 * credit


def forecast_excess(run):
    """ph-ops: (forecast, credit) when a host that is on must stop for its cost, else ().

    ph-cost-guard runs once a day, at an hour when the host is normally off. While a park cannot be undone, the VM
    stays and can be started again, so ph-ops repeats the forecast check for a VM that is on. Its own alert key
    keeps the findings of ph-cost-guard, which alone closes them.
    """
    if park_reversible() or config.is_drill(run.target):
        return ()
    try:
        start, end, credit, _ = cost_settings(run.target, run.now())
    except Exception:
        run.failed = True
        run.finding("cost-forecast", "Missing or invalid cost configuration; evaluation failed closed.", "ph-ops", reason="cost configuration")
        return ()
    projected = projected_cost(run, start, end, credit, "ph-ops")
    return (projected, credit) if projected is not None and over_forecast(projected, credit) else ()


def forecast_alert(run, projected, credit):
    run.finding("cost-forecast",
        f"The cost forecast for this billing period is {projected:.2f}. That is above 95 % of monthly_credit ({credit:.2f}). "
        + ("The VM is stopped to save cost. " if run.power == "deallocated" else
           "The VM must stop, but it is NOT confirmed stopped: dispatch ph-power with action=stop now. ph-ops also tries again. ")
        + "Nothing was deleted: your data is still on the data disk. The disks and the public IP address still cost money. "
        "If you start the VM while the forecast is this high, the next ph-ops run stops it again (every two hours, 07:00-23:00 UTC). "
        "NEXT: lower the other costs in this subscription, or wait until the forecast falls or the next billing period starts. "
        "Only if the subscription really has more credit, raise monthly_credit in config/instance.tfvars.json through a reviewed PR. "
        "Do not run ph-teardown mode=park: this release cannot bring a parked host back. "
        "The daily ph-cost-guard run closes this issue when the forecast is low enough.")


def park_dispatch(target):
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        body = {"ref": event["repository"]["default_branch"], "inputs": {
            "target": target, "mode": "park", "confirm": config.host(target)["resource_group_name"]}}
        context.github(context.repo_path() + "/actions/workflows/ph-teardown.yml/dispatches", "POST", body)
    except Exception:
        try:
            alerts.open_or_update("cost-forecast", target, "ops", "Park dispatch failed", "park dispatch failed")
        except Exception:
            pass  # Registered dispatch token has no issues:write; retain outcome.
        raise context.WorkflowError("park-dispatch-failed", "park dispatch failed") from None


def cost_dispatch():
    park_dispatch(os.environ["SF_TARGET"])


def cost_guard(target=None, *, clock=None, sleep=time.sleep, deadline=None):
    target = target or os.environ["SF_TARGET"]
    context.require_host(target)
    # GitHub step outputs are consumed only by the registered hostless dispatch job.
    # https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands#setting-an-output-parameter
    def park_output(value):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as output:
            output.write("park=" + value + "\n")
    park_output("false")
    run = Run(target, "ph-cost-guard.yml", clock or _utcnow, sleep, deadline)
    if config.is_drill(target):
        run.lines.append("drill: cost checks skipped")
        run.finish()
        return run
    if fenced(target):
        run.mode = "fenced"
        run.lines.append("fenced: cost checks skipped: ph-ops reports a fenced server that is not off")
        run.finish()
        return run
    park = []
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
        except cost.CostAuthz:
            run.finding("cost-authz", "Cost Management authorization failed; evaluation failed closed.")
            run.failed = True
            return
        except Exception as exc:
            run.lines.append("why the cost could not be read: " + cause(exc))
            run.finding("cost-forecast", "Cost response malformed or unavailable; evaluation failed closed.")
            run.failed = True
            return
        run.duty("cost authorization alert resolution", lambda: run.clear("cost-authz"))
        hits = thresholds(subscription, rg, credit, budget, (run.now() - start).total_seconds() / 86400)
        run.lines.append("cost thresholds: " + json.dumps(hits, sort_keys=True))
        if any(hits.values()) and run.vm is not None:
            run.duty("stop", lambda: stop(run, "cost threshold"))
        projected = projected_cost(run, start, end, credit)
        if projected is None:
            return
        if over_forecast(projected, credit) and not park_reversible():
            if run.vm is not None and not any(hits.values()):  # A threshold hit has already asked for this stop.
                run.duty("stop", lambda: stop(run, "cost forecast"))
            run.duty("cost alert", lambda: forecast_alert(run, projected, credit))
        elif over_forecast(projected, credit):
            text = "park requested; dispatch pending: ph-teardown mode=park confirm=" + config.host(target)["resource_group_name"]
            if run.gate:
                text += "; park is blocked by merge-gate-missing"
            park_output("true")
            park.append(True)
            run.finding("cost-forecast", text)
        else:
            run.clear("cost-forecast")
    run.duty("host observation", run.begin)
    if run.vm is None and run.vm_observed:
        for kind in ("cost-forecast", "cost-authz"):
            for key in ("ops", "ph-ops"):
                run.duty("cost alert resolution", lambda kind=kind, key=key: run.clear(kind, key,
                    text="Closed: this target has no VM, so the cost check has nothing to stop. The cost was not read."))
        run.finish()
        return run
    run.duty("cost evaluation", evaluate)
    if park:
        # PR2 registers an if-form with implicit success(). Preserve that shape:
        # Status keeps every failure; a valid park request must reach dispatch.
        run.lines.append("park dispatch pending: host completion preserved despite duty failures" if run.failed else "park dispatch pending")
    run.finish(park=bool(park))
    return run
