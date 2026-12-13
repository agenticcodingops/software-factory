"""Non-authoritative receipts and stop correlation; pin/render records are data."""

from datetime import timedelta
import os
import re

from . import config, context, timeguard


def naming(target, kind, key):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", target) or not re.fullmatch(r"[a-z-]+", kind) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", key):
        raise ValueError("receipt name refused")
    return f"receipts/{target}/{kind}-{key}.json"


def render_name(target):
    run, attempt, _ = context.stamp()
    return naming(target, "render", run + "-" + attempt)


def pin_name(target, vm_id):
    return naming(target, "pin", config.guid(vm_id))


def _write(target, name, record):
    from . import azure
    # The caller chooses the mint session; receipts grant no host authority. The vault-move selector names the
    # account; SF_RECEIPT_ACCOUNT only has to agree with the receipt account of this state (source until switched).
    vault = config.vault_for(target, purpose="backups")
    configured = os.environ.get("SF_RECEIPT_ACCOUNT")
    if configured and configured != vault["receipt_account"]:
        raise context.WorkflowError("invalid-state", "receipt-account-mismatch",
                                    "set SF_RECEIPT_ACCOUNT to " + vault["receipt_account"])
    azure.blob_write(target, vault["account"], vault["container"], name, record)


MAP_PATH = "config/migration/map.json"


def migration_map(target):
    """The committed migration map's entries after a vault switch, else None (6.2 item 7).

    A missing or malformed map while switched refuses: a migrated name must never fall back to the source.
    """
    block = config.vault_move()
    if block is None or block["state"] != "switched":
        return None
    try:
        value = config.load(MAP_PATH)
        entries = value["entries"]
        if not isinstance(entries, dict) or not entries:
            raise ValueError()
        for name, destination in entries.items():
            resolve(name)
            if resolve(destination) != destination or not (destination.startswith("backups/migrated/") or destination == name):
                raise ValueError()
    except (config.ConfigError, KeyError, TypeError, ValueError):
        raise context.WorkflowError("refused", "vault-move-map-invalid", "commit a valid " + MAP_PATH) from None
    return entries


def write_render(target, record):
    run, attempt, _ = context.stamp()
    _write(target, render_name(target), dict(record, run_id=run, attempt=attempt))


def write_pin(target, vm_id, record):
    _write(target, pin_name(target, vm_id), record)


def correlate(backup, stop, *, window_minutes=15):
    try:
        return (backup.get("success") is True and backup.get("data_backup") is True
                # kit/backup-restore.py publish_backup copies this metadata string into JSON.
                and backup.get("pre_stop") == "true" and all(backup.get(k) and backup[k] == stop.get(k) for k in ("target", "vm_id", "stop_operation_id"))
                and timedelta(0) <= timeguard.instant(stop["stopped_at"]) - timeguard.instant(backup["completed_at"]) <= timedelta(minutes=window_minutes))
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def dead_man(backups, stops, running_intervals, *, threshold_hours=24, window_minutes=15):
    """Single-target evidence and running intervals only; mixed targets refuse.

    Invalid successful data-backup timestamps are excluded and returned in
    invalid_backups. They cannot reset the runtime clock or match a stop.
    """
    backups, stops = list(backups), list(stops)
    targets = set()
    for record in backups + stops:
        target = record.get("target") if isinstance(record, dict) else None
        if not isinstance(target, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", target):
            raise ValueError("single-target evidence required")
        targets.add(target)
    if len(targets) > 1:
        raise ValueError("single-target evidence required")
    unmatched = [stop for stop in stops if not any(correlate(backup, stop, window_minutes=window_minutes) for backup in backups)]
    valid, invalid = [], []
    for backup in backups:
        if backup.get("success") is True and backup.get("data_backup") is True:
            try:
                valid.append(timeguard.instant(backup["completed_at"]))
            except (KeyError, ValueError, TypeError):
                invalid.append(backup)
    latest = max(valid) if valid else None
    runtime = timedelta(0)
    for start, end in running_intervals:
        start, end = timeguard.instant(start), timeguard.instant(end)
        if end < start:
            raise ValueError("negative running interval")
        if latest is None or end > latest:
            runtime += end - max(start, latest) if latest else end - start
    return {"unmatched_stops": unmatched, "runtime_exceeded": runtime > timedelta(hours=threshold_hours), "invalid_backups": invalid}


def resolve(name, migration_map=None):
    if not isinstance(name, str) or not re.fullmatch(r"(?:receipts|backups)/[A-Za-z0-9_./-]+", name) or any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("receipt path refused")
    if migration_map is None:
        return name
    value = migration_map.get(name, name)
    if not isinstance(value, str):
        raise ValueError("malformed migration map")
    return resolve(value)
