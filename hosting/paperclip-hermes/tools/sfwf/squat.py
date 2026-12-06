"""Accept observed workflow bytes by shape, never by concurrency substrings.

Concurrency is repository-wide and a branch runs its own workflow content:
https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency
All observed content is data. This module has no write transport.
"""

import re
import urllib.parse
from pathlib import PurePosixPath

from . import callers

# Kept equal to ref-bump-check.BUMP; a working-tree test prevents grammar drift.
USES = re.compile(r"^( *)uses: (" + re.escape(callers.SOURCE) + r"/\.github/workflows/(ph-[a-z-]+\.ya?ml))@([0-9a-f]{40}) # (v[0-9]+\.[0-9]+\.[0-9]+)$")


def _binding(match, api):
    # SOURCE only: the rulesets receipt carries source_repository_id, no name.
    # https://docs.github.com/en/rest/repos/repos#get-a-repository
    path = f"/repos/{callers.SOURCE}"
    branch = api(path)["default_branch"]
    if not isinstance(branch, str) or not branch:
        return False
    # https://docs.github.com/en/rest/commits/commits#compare-two-commits
    path = f"/repos/{callers.SOURCE}/compare/{match[4]}...{urllib.parse.quote(branch, safe='')}"
    return api(path).get("status") in ("ahead", "identical")


def _printable(value):
    return isinstance(value, bytes) and all(byte == 10 or 32 <= byte <= 126 for byte in value)


def accepted(path, head_bytes, default_bytes_or_None, api):
    """Fail closed on unreadable bytes, noncanonical shape or ancestry evidence."""
    try:
        if not isinstance(head_bytes, bytes):
            return False
        if default_bytes_or_None is not None and head_bytes == default_bytes_or_None:
            return True
        basename = PurePosixPath(path).name
        if basename in callers.CALLERS:
            entries = callers.parse(head_bytes.decode("ascii"), basename)
            lines = head_bytes.decode("ascii").splitlines()
            matches = [USES.fullmatch(line) for line in lines if line.startswith("    uses:")]
            return len(matches) == len(entries) and all(match and _binding(match, api) for match in matches)
        if not _printable(head_bytes) or not _printable(default_bytes_or_None):
            return False
        old, new = default_bytes_or_None.decode("ascii").split("\n"), head_bytes.decode("ascii").split("\n")
        if len(old) != len(new):
            return False
        for before, after in zip(old, new):
            if before == after:
                continue
            left, right = USES.fullmatch(before), USES.fullmatch(after)
            if not left or not right or left.groups()[:3] != right.groups()[:3] or not _binding(right, api):
                return False
        return True
    except Exception:
        return False


def diagnostics(head_bytes):
    """Display-only hints; YAML escapes, aliases and flow syntax are not decoded."""
    value = head_bytes if isinstance(head_bytes, bytes) else b""
    notes = [label for needle, label in ((b"sf-host-", "contains sf-host-"),
             (b"concurrency", "contains concurrency"), (b"\t", "contains tab"), (b"\r", "contains CR")) if needle in value]
    names = re.findall(rb"^  ([A-Za-z0-9_-]+):", value, re.M)
    extra = [name.decode("ascii") for name in names if not re.fullmatch(rb"run|target-[a-z0-9-]+", name)]
    if extra:
        notes.append("other job IDs: " + ", ".join(extra))
    return "; ".join(notes) or "no substring hints (shape still required)"
