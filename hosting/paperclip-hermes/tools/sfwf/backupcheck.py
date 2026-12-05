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

from . import azure, context, ops, timeguard

METADATA = frozenset("kit_commit image_digests image_count schema schema_count recipient_fp target vm_id backup_id completed_at reason".split())


def preflight():
    value = ops.event_input("delegation_probe")
    if value is True or value == "true":
        raise context.WorkflowError("invalid-request", "delegation probe not implemented")


def header(target, name):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "header"
        azure.az("storage", "blob", "download", "--account-name", ops.account(), "--container-name", "backups",
                 "--name", name, "--start-range", "0", "--end-range", "63", "--file", str(path),
                 "--auth-mode", "login", target=target, identity="ops", side="vault")
        return path.stat().st_size <= 64 and path.read_bytes().startswith(b"age-encryption.org/v1\n")


def running_days(starts, stops, now):
    result = set()
    for begin, end in ops.intervals(starts, stops, now):
        day = begin.date()
        while day <= end.date():
            # A stop at exactly midnight contributes no runtime to the next day.
            if datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) < end:
                result.add(day)
            day += timedelta(days=1)
    return result


def verify(target=None, *, clock=None):
    preflight()
    target = target or os.environ["SF_TARGET"]
    run = ops.Run(target, "ph-backup-verify.yml", clock or (lambda: datetime.now(timezone.utc)))
    def check():
        backups, starts, stops = ops.receipt_groups(ops.read_receipts(target))
        backups.sort(key=lambda value: timeguard.instant(value["completed_at"]))
        days, previous = set(), None
        if not backups:
            run.finding("backup-verify-failed", "No successful data backup receipts found.")
        elif run.now() - timeguard.instant(backups[0]["completed_at"]) >= timedelta(days=47):
            run.finding("backup-verify-failed", "Oldest backup is not younger than 47 days.", "retention")
        for backup in backups:
            def blob_check(backup=backup):
                nonlocal previous
                name = backup.get("blob", "")
                if not re.fullmatch(r"backups/paperclip-hermes-[A-Za-z0-9_-]+-[0-9a-f]+\.tar\.age", name):
                    run.finding("backup-verify-failed", "Invalid backup blob name.", "name")
                    return
                props = azure.blob_properties(target, ops.account(), "backups", name, identity="ops")
                metadata = props.get("metadata") or {}
                key = backup["backup_id"]
                if any(k not in metadata or metadata[k] is None or metadata[k] == "" for k in METADATA):
                    run.finding("backup-verify-failed", "Required backup metadata missing.", key)
                if metadata.get("target") != target or metadata.get("vm_id") != backup.get("vm_id"):
                    run.finding("backup-verify-failed", "Backup metadata target or VM identity differs from its receipt.", key)
                size = props.get("properties", {}).get("contentLength")
                if type(size) is not int or size <= 0:
                    run.finding("backup-verify-failed", "Invalid blob size.", key)
                else:
                    if previous is not None and abs(size - previous) > previous * .20:
                        run.finding("backup-verify-failed", "Backup size changed by more than 20 percent.", key)
                    previous = size
                if not header(target, name):
                    run.finding("backup-verify-failed", "Invalid age ciphertext header.", key)
                days.add(timeguard.instant(backup["completed_at"]).date())
            def guarded_blob_check():
                try:
                    blob_check()
                except Exception:
                    run.failed = True
                    run.finding("backup-verify-failed", "Blob metadata or header verification could not be completed.", "transport")
            run.duty("blob verification", guarded_blob_check)
        for day in sorted(running_days(starts, stops, run.now()) - days):
            run.finding("backup-verify-failed", "No data backup for a day the VM ran: " + day.isoformat(), "day-" + day.isoformat())
        window = ops.configured(target, "pre_stop_backup_window_minutes", 15)
        for stopped in stops:
            if not any(ops.correlate(backup, stopped, window) for backup in backups):
                run.finding("backup-verify-failed", "Stop receipt has no correlated data backup.", "stop-" + stopped["stop_operation_id"])
    def guarded_check():
        try:
            check()
        except Exception:
            run.failed = True
            run.finding("backup-verify-failed", "Receipt verification could not be completed.", "receipts")
    run.duty("backup verification", guarded_check)
    run.finish()
    return run
