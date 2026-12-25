"""Accept observed workflow bytes by shape, never by concurrency substrings.

Concurrency is repository-wide and a branch runs its own workflow content:
https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency
All observed content is data. This module has no write transport.
"""

import re
import urllib.parse
from pathlib import Path, PurePosixPath

from . import callers

# Kept equal to ref-bump-check.BUMP; a working-tree test prevents grammar drift.
USES = re.compile(r"^( *)uses: (" + re.escape(callers.SOURCE) + r"/\.github/workflows/(ph-[a-z-]+\.ya?ml))@([0-9a-f]{40}) # (v[0-9]+\.[0-9]+\.[0-9]+)$")


# The callers of a release, and the generator's own text of the probe caller (Bootstrap.dispatch_probe).
TEMPLATES = Path(__file__).resolve().parents[4] / "templates/instance/.github/workflows"
PROBE = ".github/workflows/sf-bootstrap-probe.yml"
PROBE_HEADER = "name: Bootstrap OIDC probe\non: workflow_dispatch\npermissions: {}\njobs:\n"
PROBE_JOB = re.compile(
    r"  ([a-z]+-[A-Za-z][A-Za-z0-9_-]*):\n    permissions:\n(?:      [a-z-]+: (?:read|write|none)\n)+"
    r"    uses: ([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/\.github/workflows/(?:ph-[a-z-]+|sf-oidc-probe)\.yml@([0-9a-f]{40}) # v1\.0\.0\n"
    r"    with:\n      environment: (?:plan|ops|production|restore)\n      probe_only: true\n"
    r"      nonce: [0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\n(?:      (?:target: 'probe'|fingerprint: '0{64}')\n)*")


def _on_default_branch(source, sha, api):
    # https://docs.github.com/en/rest/repos/repos#get-a-repository
    path = f"/repos/{source}"
    branch = api(path)["default_branch"]
    if not isinstance(branch, str) or not branch:
        return False
    # https://docs.github.com/en/rest/commits/commits#compare-two-commits
    path = f"/repos/{source}/compare/{sha}...{urllib.parse.quote(branch, safe='')}"
    return api(path).get("status") in ("ahead", "identical")


def _binding(match, api):
    # SOURCE only: the rulesets receipt carries source_repository_id, no name.
    return _on_default_branch(callers.SOURCE, match[4], api)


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


def staged(path, head_bytes, default_bytes_or_None, job, api):
    """True only for a workflow file exactly as bootstrap stages it, whatever the base branch holds.

    A new template caller must equal the caller of the release that runs this
    check (job is its verified SF_JOB_CONTEXT), pinned to that very commit. The
    probe caller must follow the text of its generator line by line, and every
    pin must be this release or an earlier commit of the same source. Neither
    text has room for a concurrency group, so neither can join a host group.
    ph-plan asks this for pull requests. The monitor does not: bootstrap starts
    no run of these files from a branch.
    """
    try:
        source, own = job["workflow_repository"], job["workflow_sha"]
        text = head_bytes.decode("ascii")
        if path == PROBE:
            position, names, pins = len(PROBE_HEADER), set(), set()
            if not text.startswith(PROBE_HEADER) or position == len(text):
                return False
            while position < len(text):
                match = PROBE_JOB.match(text, position)
                if not match or match[1] in names or match[2] != source:
                    return False
                names.add(match[1])
                pins.add(match[3])
                position = match.end()
            return all(pin == own or _on_default_branch(source, pin, api) for pin in pins)
        name = PurePosixPath(path).name
        if default_bytes_or_None is not None or path != ".github/workflows/" + name or not re.fullmatch(r"ph-[a-z-]+\.yml", name):
            return False
        uses = f"uses: {source}/.github/workflows/{name}@{own} # "
        tag = re.search(re.escape(uses) + r"(v[0-9]+\.[0-9]+\.[0-9]+)\n", text)
        placeholder = f"uses: {callers.SOURCE}/.github/workflows/{name}@{'0' * 40} # v0.0.0"
        return tag is not None and text == (TEMPLATES / name).read_bytes().decode("ascii").replace(placeholder, uses + tag[1])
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
