"""Strict, line-based parser for the four static ops caller files."""

from dataclasses import dataclass
import re

CALLERS = ("ph-ops.yml", "ph-power.yml", "ph-cost-guard.yml", "ph-backup-verify.yml")
WITH = {
    "ph-ops.yml": (), "ph-cost-guard.yml": (),
    "ph-power.yml": (("action", "${{ inputs.action }}"),),
    "ph-backup-verify.yml": (("delegation_probe", "${{ inputs.delegation_probe == true }}"),),
}
SOURCE = "agenticcodingops/software-factory"
# ADR 0001:407 (07:00-23:00 every 2 h), :409 (daily), :410 (weekly).
# The ADR gives no daily/weekly time: use 07:00 UTC, Sunday for weekly.
SCHEDULES = {"ph-ops.yml": "0 7-23/2 * * *", "ph-cost-guard.yml": "0 7 * * *",
             "ph-backup-verify.yml": "0 7 * * 0"}


# Issue 107: an automatic ph-power stop carries the originating start run id
# as its session. The title suffix lets ph-host-monitor bind a stop run to its
# session from display_title alone (the runs API does not expose inputs); an
# operator stop without a session keeps the legacy title.
SESSION_SUFFIX = "${{ inputs.session && format(' session-{0}', inputs.session) || '' }}"


def run_name(caller, *, legacy=False):
    if caller not in CALLERS:
        raise ValueError("unsupported caller")
    if caller != "ph-power.yml":
        return f"{caller[:-4]} ${{{{ inputs.target || 'all' }}}} run"
    return f"{caller[:-4]} ${{{{ inputs.target || 'all' }}}} ${{{{ inputs.action }}}}" + ("" if legacy else SESSION_SUFFIX)


def header(caller, *, legacy=False):
    text = (f"name: {caller[:-4]}\nrun-name: {run_name(caller, legacy=legacy)}"
            + "\non:\n  workflow_dispatch:\n    inputs:\n      target:\n        required: false\n        type: string\n")
    if caller == "ph-power.yml":
        text += "      action:\n        required: true\n        type: choice\n        options:\n          - start\n          - stop\n"
        if not legacy:
            text += "      session:\n        required: false\n        type: string\n"
    if caller == "ph-backup-verify.yml":
        text += "      delegation_probe:\n        required: false\n        type: boolean\n        default: false\n"
    if caller in SCHEDULES:
        text += "  schedule:\n    - cron: '" + SCHEDULES[caller] + "'\n"
    return text + "permissions: {}\njobs:\n"


# Headers accepted until bootstrap restages them (CODEOWNER review): the
# pre-session ph-power header. Its stops are dispatched without a session.
LEGACY_HEADERS = {"ph-power.yml": (header("ph-power.yml", legacy=True),)}
LEGACY_RUN_NAMES = {"ph-power.yml": (run_name("ph-power.yml", legacy=True),)}


def binds_session(text):
    """True only for a ph-power caller with the current, session-binding header."""
    return isinstance(text, str) and text.startswith(header("ph-power.yml"))


@dataclass(frozen=True)
class CallerJob:
    target: str
    uses: str
    permissions: dict
    start: int
    end: int


def parse(text, caller, *, source=SOURCE):
    """Return CallerJob entries with zero-based, half-open line spans."""
    if (not isinstance(source, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source)
            or not all(component.strip(".") for component in source.split("/"))):
        raise ValueError("invalid caller source repository")
    prefix = next((value for value in (header(caller), *LEGACY_HEADERS.get(caller, ())) if text.startswith(value)), None)
    if not text.isascii() or any(char in text for char in ("\r", "\t")) or prefix is None or not text.endswith("\n"):
        raise ValueError("noncanonical caller header or encoding")
    lines = text.splitlines(keepends=True)
    index = len(prefix.splitlines())
    jobs, names = [], set()
    while index < len(lines):
        start = index
        match = re.fullmatch(r"  target-([a-z0-9][a-z0-9-]{0,30}):\n", lines[index])
        if not match or match[1] in names:
            raise ValueError("noncanonical or duplicate caller job")
        name = match[1]
        names.add(name)
        index += 1
        expected = f"    if: inputs.target == '' || inputs.target == '{name}'\n    permissions:\n"
        if "".join(lines[index:index + 2]) != expected:
            raise ValueError("noncanonical caller condition/key order")
        index += 2
        permissions = {}
        while index < len(lines) and lines[index].startswith("      "):
            entry = re.fullmatch(r"      ([a-z-]+): (read|write|none)\n", lines[index])
            if not entry or entry[1] in permissions:
                raise ValueError("noncanonical permissions")
            permissions[entry[1]] = entry[2]
            index += 1
        if not permissions or list(permissions) != sorted(permissions) or index >= len(lines):
            raise ValueError("explicit permissions required")
        match = re.fullmatch(r"    uses: (" + re.escape(source) + r"/\.github/workflows/" + re.escape(caller) + r"@[0-9a-f]{40}) # v[0-9]+\.[0-9]+\.[0-9]+\n", lines[index])
        if not match:
            raise ValueError("noncanonical pinned caller reference")
        uses = match[1]
        index += 1
        expected = "    with:\n" + f"      target: {name}\n" + "".join(f"      {key}: {value}\n" for key, value in WITH[caller])
        size = len(expected.splitlines())
        if "".join(lines[index:index + size]) != expected:
            raise ValueError("noncanonical with keys or values")
        index += size
        jobs.append(CallerJob(name, uses, permissions, start, index))
    if not jobs:
        raise ValueError("caller jobs required")
    return jobs
