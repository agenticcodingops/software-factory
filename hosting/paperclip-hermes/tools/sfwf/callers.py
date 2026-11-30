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


def run_name(caller):
    if caller not in CALLERS:
        raise ValueError("unsupported caller")
    return (f"{caller[:-4]} ${{{{ inputs.target || 'all' }}}} "
            + ("${{ inputs.action }}" if caller == "ph-power.yml" else "run"))


def header(caller):
    text = (f"name: {caller[:-4]}\nrun-name: {run_name(caller)}"
            + "\non:\n  workflow_dispatch:\n    inputs:\n      target:\n        required: false\n        type: string\n")
    if caller == "ph-power.yml":
        text += "      action:\n        required: true\n        type: choice\n        options:\n          - start\n          - stop\n"
    if caller == "ph-backup-verify.yml":
        text += "      delegation_probe:\n        required: false\n        type: boolean\n        default: false\n"
    return text + "permissions: {}\njobs:\n"


@dataclass(frozen=True)
class CallerJob:
    target: str
    uses: str
    permissions: dict
    start: int
    end: int


def parse(text, caller):
    """Return CallerJob entries with zero-based, half-open line spans."""
    prefix = header(caller)
    if not text.isascii() or any(char in text for char in ("\r", "\t")) or not text.startswith(prefix) or not text.endswith("\n"):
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
        match = re.fullmatch(r"    uses: (" + re.escape(SOURCE) + r"/\.github/workflows/" + re.escape(caller) + r"@[0-9a-f]{40}) # v[0-9]+\.[0-9]+\.[0-9]+\n", lines[index])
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
