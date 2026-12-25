"""Timezone-aware deadlines; naive timestamps always refuse."""

from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

WINDOW = timedelta(minutes=150)
MAINTENANCE_CAP = timedelta(hours=2)
RECOVERY_CAP = timedelta(hours=24)
EXPIRY = timedelta(days=30)  # the first date is the same: 720h in terraform/modules/host/main.tf


def instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("timezone-aware timestamp required")
    try:
        return value.astimezone(timezone.utc)
    except OverflowError:  # such as year 9999 with an offset; callers handle an unreadable date as ValueError
        raise ValueError("timestamp out of range") from None


def not_before(value, *, now):
    if instant(now) < instant(value):
        raise ValueError("not-before")


def capped(value, cap, *, now):
    value, now = instant(value), instant(now)
    if not timedelta(0) < value - now <= cap:
        raise ValueError("deadline exceeds cap")
    return value.isoformat()


def maintenance(value, *, now):
    return capped(value, MAINTENANCE_CAP, now=now)


def recovery(value, *, now):
    return capped(value, RECOVERY_CAP, now=now)


class ShutdownTooClose(ValueError):
    """The settings are valid, and the shutdown is within WINDOW."""


def instance_window(shutdown, timezone_name, *, now):
    if not isinstance(shutdown, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", shutdown):
        raise ValueError("shutdown HHMM required")
    local = instant(now).astimezone(ZoneInfo(timezone_name))
    stop = local.replace(hour=int(shutdown[:2]), minute=int(shutdown[2:]), second=0, microsecond=0)
    if stop < local:
        stop += timedelta(days=1)
    if stop.astimezone(timezone.utc) - local.astimezone(timezone.utc) <= WINDOW:
        raise ShutdownTooClose("within 150-minute shutdown window")
    return stop
