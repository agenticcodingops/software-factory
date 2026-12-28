"""Hostless ciphertext metadata and 64-byte age header verification; no decryption.

Kit/backup-restore.py publish_backup defines the metadata and receipt fields.
https://learn.microsoft.com/en-us/rest/api/storageservices/get-blob-properties
https://learn.microsoft.com/en-us/rest/api/storageservices/specifying-the-range-header-for-blob-service-operations
https://docs.python.org/3/library/tempfile.html
Pinned kit contract sources (read locally, never downloaded):
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/backup-restore.py
"""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import tempfile
import time

from . import azure, context, ops, receipts, timeguard

# kit_modified is not required: a backup of v0.11.0 or earlier does not have it.
METADATA = frozenset("kit_commit image_digests image_count schema schema_count recipient_fp target vm_id backup_id completed_at reason".split())


def preflight():
    """Runs before any login. The delegation probe (amendment 1) is implemented; its flag only selects probe()."""
    return delegation_probe()


def delegation_probe():
    # P-D: the caller's workflow_dispatch event file is the only channel for the flag (ops.event_input).
    value = ops.event_input("delegation_probe")
    return value is True or value == "true"


def probe(target):
    """6.9: one Get User Delegation Key call on the source account as ops; one SF_BARRIER_PROBE line; no writes."""
    from . import config, vaultmove
    vault = config.vault_for(target, purpose="backups")
    if vault["side"] != "source":
        raise context.WorkflowError("invalid-state", "receipt-account-mismatch")
    configured = os.environ.get("SF_RECEIPT_ACCOUNT")
    if configured and configured != vault["account"]:
        raise context.WorkflowError("invalid-state", "receipt-account-mismatch")
    os.environ["SF_RECEIPT_ACCOUNT"] = vault["account"]
    return vaultmove.probe_line(target, "ops")


def header(target, name, storage_account=None):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "header"
        azure.az("storage", "blob", "download", "--account-name", storage_account or ops.account(target), "--container-name", "backups",
                 "--name", name, "--start-range", "0", "--end-range", "63", "--file", str(path),
                 "--auth-mode", "login", target=target, identity="ops", side="vault")
        return path.stat().st_size <= 64 and path.read_bytes().startswith(b"age-encryption.org/v1\n")


def running_days(starts, stops, now):
    """The UTC days the VM ran in the 45-day backup lifecycle window; a receipt can name a much older start."""
    result, oldest = set(), now - timedelta(days=45)
    # Pair every start with its own stop first: a start that is moved into the window can meet a later stop.
    for begin, end in ops.intervals([dict(v, started_at=ops.running_since(v).isoformat()) for v in starts], stops, now):
        if end <= oldest:
            continue
        day = max(begin, oldest).date()
        while day <= end.date():
            # A stop at exactly midnight contributes no runtime to the next day.
            if datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) < end:
                result.add(day)
            day += timedelta(days=1)
    return result


def backup_around(day, stamps, now, hours):
    """True when a backup is dated on this UTC day, or the two around it are at most hours apart.

    An always_on host has only its nightly backup, at a local time. When the clock goes back, two of them are 25 hours
    apart, and close to midnight UTC a day between them has none.
    """
    begin = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
    before = max((stamp for stamp in stamps if stamp < begin), default=None)
    after = min((stamp for stamp in stamps if stamp >= begin), default=now)
    return after.date() == day or before is not None and after - before <= timedelta(hours=hours)


# ops.catch_up needs at most this much longer than the dead-man limit: ph-ops runs every two hours from 07:00 to 23:00 UTC
# and takes a backup from 07:00 to 23:00 local time, so east of UTC the two leave up to 16 hours a day without a try.
# Self-test 8 allows the same time for the renewal of the backup credential, which has the same two windows.
CATCH_UP = timedelta(hours=18)
# Without a catch-up, two nightly backups around a missed one are 48 hours apart, and 47 when the clock goes forward.
UNREPAIRED = timedelta(hours=46)


def caught_up(day, stamps, hours):
    """The hours between the backups around a missed one, when ph-ops took the second as its catch-up; else None."""
    begin = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
    before = max((stamp for stamp in stamps if stamp < begin), default=None)
    after = min((stamp for stamp in stamps if stamp >= begin), default=None)
    if before is None or after is None or after - before > min(timedelta(hours=hours) + CATCH_UP, UNREPAIRED):
        return None
    return round((after - before) / timedelta(hours=1))


def backed_up_before(target, storage_account):
    """True when the vault has the receipt of a good backup of this target, of any age: receipts have no lifecycle.

    A workflow writes backup-<stop>-<backup id>.json only after a good data backup before a stop, so its name is enough. The
    kit's own <backup id>.json is also there for a nightly backup, but it can be of a canary, which holds no data: read it.
    """
    prefix = "receipts/" + target + "/"
    listed = {item.get("name", "").removeprefix(prefix): item for item in
              azure.blob_list(target, storage_account, "backups", prefix, identity="ops")}
    if any(re.fullmatch(r"backup-[A-Za-z0-9_-]+-[0-9a-f]{32}\.json", name) for name in listed):
        return True
    end = time.monotonic() + ops.RECEIPT_SECONDS
    for name, item in listed.items():
        size = item.get("properties", {}).get("contentLength")
        if not re.fullmatch(r"[0-9a-f]{32}\.json", name) or type(size) is not int or size > ops.RECEIPT_BYTES:
            continue
        if time.monotonic() >= end:
            raise context.WorkflowError("ops-failed", "receipt download time used up")
        try:
            value = ops.download_receipt(target, storage_account, prefix + name)
        except ValueError:
            continue
        if value.get("target") == target and value.get("success") is True and value.get("data_backup") is True:
            return True
    return False


def verify(target=None, *, clock=None):
    probing = preflight()
    target = target or os.environ["SF_TARGET"]
    if probing:
        return probe(target)
    run = ops.Run(target, "ph-backup-verify.yml", clock or ops._utcnow)
    def check():
        # Trusted configuration is fixed for the run; load the account once.
        storage_account = ops.account(target)
        failed, passed = set(), {"retention", "transport", "receipts", "name", "ops"}
        def finding(text, key):
            failed.add(key)
            run.finding("backup-verify-failed", text, key)
        backups, starts, stops = run.groups()
        if run.failed:
            finding("Invalid or unreadable receipt records were ignored.", "receipts")
        backups.sort(key=lambda value: timeguard.instant(value["completed_at"]))
        # Lifecycle applies to backups/, never to receipts/. Retention therefore
        # measures service timestamps of blobs that still exist, not old receipts.
        listed = azure.blob_list(target, storage_account, "backups", "backups/", identity="ops")
        # A vault switch gave each older archive a new name; its receipt keeps the old one. Without a switch this is empty.
        mapping = receipts.migration_map(target) or {}
        names = set()
        for blob in listed:
            name = blob.get("name", "")
            names.add(name)
            try:
                props = blob["properties"]
                created = timeguard.instant(props.get("creationTime") or props.get("lastModified"))
                if run.now()-created >= timedelta(days=47):
                    finding("Oldest backup is not younger than 47 days.", "retention")
            except (KeyError, ValueError, TypeError):
                finding("Stored backup creation timestamp unavailable.", "retention")
        # Stop correlation uses every validated receipt in the receipt horizon:
        # lifecycle deletes a backup blob after 45 days, but its stop receipt
        # is still read for up to 47, and a receipt proves the backup happened.
        history = list(backups)
        backups = [v for v in backups if mapping.get(v.get("blob"), v.get("blob")) in names or
                   run.now()-timeguard.instant(v["completed_at"]) <= timedelta(days=45)]
        days, previous = set(), None
        if not backups and run.receipts_valid and ops.fenced(target) and backed_up_before(target, storage_account):
            # Nothing makes a new backup of a server that stays off. An alert from before it was fenced stays open.
            passed.discard("ops")
            run.lines.append("fenced: no backup from the last 45 days is left. There was a good one before: Azure deletes each backup "
                             "45 days after it was made")
        elif not backups:
            finding("No successful data backup receipts found in the verification window.", "ops")
        for backup in backups:
            key = backup["backup_id"]
            passed.add(key)
            days.add(timeguard.instant(backup["completed_at"]).date())
            def blob_check(backup=backup, key=key):
                nonlocal previous
                name = backup.get("blob", "")
                if not re.fullmatch(r"backups/paperclip-hermes-[A-Za-z0-9_-]+-[0-9a-f]+\.tar\.age", name):
                    finding("Invalid backup blob name.", "name")
                    return
                name = receipts.resolve(name, mapping)
                props = azure.blob_properties(target, storage_account, "backups", name, identity="ops")
                metadata = props.get("metadata") or {}
                if any(k not in metadata or metadata[k] is None or metadata[k] == "" for k in METADATA):
                    finding("Required backup metadata missing.", key)
                if metadata.get("target") != target or metadata.get("vm_id") != backup.get("vm_id"):
                    finding("Backup metadata target or VM identity differs from its receipt.", key)
                size = props.get("properties", {}).get("contentLength")
                if type(size) is not int or size <= 0:
                    finding("Invalid blob size.", key)
                else:
                    if previous is not None and size < previous*.80:
                        finding("The backup is more than 20 percent smaller than the one before it.", key)
                    elif previous is not None and size > previous*1.20:
                        # Normal use, above all in the first weeks: a note, not an alert.
                        run.lines.append("backup size: " + key + " is more than 20 percent larger than the one before it")
                    previous = size
                if not header(target, name, storage_account):
                    finding("Invalid age ciphertext header.", key)
            try:
                blob_check()
            except Exception as exc:
                passed.discard(key)
                run.lines.append("why a backup file could not be checked: " + ops.cause(exc))
                finding("Blob metadata or header verification could not be completed.", "transport")
        # Restrict daily coverage to the backup lifecycle window.
        oldest_day = (run.now()-timedelta(days=45)).date()
        # The current UTC day is unfinished and its backup may still arrive, so
        # only completed days are required; the next weekly run covers today.
        expected = {day for day in running_days(starts, stops, run.now()) if day < run.now().date()}
        missing = expected - days
        if missing and run.always_on:
            # From the receipts: the lifecycle can have deleted the blob of the first day of the window already.
            stamps, hours = [timeguard.instant(v["completed_at"]) for v in history], ops.runtime_threshold(run)
            missing = {day for day in missing if not backup_around(day, stamps, run.now(), hours)}
            for day in sorted(missing):
                gap = caught_up(day, stamps, hours)
                if gap is not None:
                    # ph-ops has repaired it. A finding would open again every week until the day is 45 days old.
                    missing.discard(day)
                    run.lines.append(f"missed backup: none is dated {day.isoformat()}; the next one came {gap} hours after the last one")
        for day in sorted(expected | days):
            key = "day-"+day.isoformat()
            if day < oldest_day:
                continue
            passed.add(key)
            if day in missing:
                finding("No data backup for a day the VM ran: "+day.isoformat(), key)
        window = ops.configured(target, "pre_stop_backup_window_minutes", 15)
        for stopped in stops:
            key = "stop-"+stopped["stop_operation_id"]
            passed.add(key)
            if stopped.get("initialized") is True and not stopped["stop_operation_id"].startswith("observed-"):
                if not any(ops.correlate(backup, stopped, window) for backup in history):
                    finding("Stop receipt has no correlated data backup.", key)
        for key in sorted(passed-failed):
            run.clear("backup-verify-failed", key)
        if run.receipts_valid:
            run.notifications.expire("backup-verify-failed", target, "[0-9a-f]{32}", {backup["backup_id"] for backup in backups},
                                     "Closed: this backup is older than the 45 days that the weekly check reads.")
            window_days = {"day-"+(oldest_day+timedelta(days=age)).isoformat() for age in range(46)}
            run.notifications.expire("backup-verify-failed", target, "day-[0-9]{4}-[0-9]{2}-[0-9]{2}", window_days,
                                     "Closed: this day is older than the 45 days that the weekly check reads. "
                                     "This does not mean that a backup of that day was found.")
            run.notifications.expire("backup-verify-failed", target, "stop-[A-Za-z0-9_-]+", {"stop-"+v["stop_operation_id"] for v in stops},
                                     "Closed: this stop is older than the records that the weekly check reads. "
                                     "This does not mean that a backup before that stop was found.")
    def guarded_check():
        try:
            # One validated vault session for the whole metadata/header loop.
            with ops.vault_session(target):
                check()
        except Exception as exc:
            run.failed = True
            run.lines.append("why the backup check failed: " + ops.cause(exc))
            run.finding("backup-verify-failed", "Receipt verification could not be completed.", "receipts")
    run.duty("backup verification", guarded_check)
    run.finish()
    return run
