"""Deterministic per-target ops caller handoff manifest (ADR decision 3).

ph-deploy emits the manifest; an agent with its own credentials applies it with
PH/tools/sf-handoff.py. This module only builds, validates and applies text.
"""

import json
import re

from . import callers

NAME = r"[a-z0-9][a-z0-9-]{0,30}"
SHA = r"[0-9a-f]{40}"
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+"
SOURCE = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
KEYS = ("callers", "sha", "tag", "target")


class ManifestError(ValueError):
    """reason is one of the fixed refusal names; never remote text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _source(source):
    if (not isinstance(source, str) or not re.fullmatch(SOURCE, source)
            or not all(part.strip(".") for part in source.split("/"))):
        raise ManifestError("invalid-field")
    return source


def _fields(target, sha, tag, source):
    if not isinstance(target, str) or not re.fullmatch(NAME, target):
        raise ManifestError("invalid-field")
    if not isinstance(sha, str) or not re.fullmatch(SHA, sha):
        raise ManifestError("invalid-field")
    if not isinstance(tag, str) or not re.fullmatch(TAG, tag):
        raise ManifestError("invalid-field")
    _source(source)


def uses_line(caller, sha, tag, source):
    if caller not in callers.CALLERS:
        raise ManifestError("caller-path")
    _fields("x", sha, tag, source)
    return "    uses: " + source + "/.github/workflows/" + caller + "@" + sha + " # " + tag


def _serialize(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"


def manifest(target, sha, tag, source):
    _fields(target, sha, tag, source)
    value = {"target": target, "sha": sha, "tag": tag,
             "callers": {caller: uses_line(caller, sha, tag, source) for caller in callers.CALLERS}}
    return _serialize(value).encode("ascii")


def _unsafe(text):
    return (".." in text or text.startswith("/") or "\\" in text
            or any(ord(char) < 32 or ord(char) == 127 for char in text))


def load(text):
    """Parse a manifest and refuse anything but its own canonical bytes.

    Returns dict(target, sha, tag, source). Reasons: unknown-key, missing-key,
    caller-set, caller-path, path-traversal, invalid-field, manifest-noncanonical,
    manifest-mismatch.
    """
    if isinstance(text, bytes):
        try:
            text = text.decode("ascii")
        except UnicodeDecodeError:
            raise ManifestError("invalid-field") from None
    if not isinstance(text, str):
        raise ManifestError("invalid-field")
    pairs = []
    try:
        value = json.loads(text, object_pairs_hook=lambda items: pairs.append(items) or dict(items))
    except ValueError:
        raise ManifestError("invalid-field") from None
    if not isinstance(value, dict):
        raise ManifestError("invalid-field")
    for items in pairs:
        names = [key for key, _ in items]
        if len(names) != len(set(names)):
            raise ManifestError("caller-set")
    unknown = set(value) - set(KEYS)
    if unknown:
        raise ManifestError("unknown-key")
    if set(KEYS) - set(value):
        raise ManifestError("missing-key")
    lines = value["callers"]
    if not isinstance(lines, dict):
        raise ManifestError("invalid-field")
    for key, line in lines.items():
        if not isinstance(key, str) or not isinstance(line, str) or _unsafe(key) or _unsafe(line.removeprefix("    ")):
            raise ManifestError("path-traversal")
    if any(key not in callers.CALLERS for key in lines):
        raise ManifestError("caller-path")
    if set(lines) != set(callers.CALLERS):
        raise ManifestError("caller-set")
    match = re.fullmatch(r"    uses: (" + SOURCE + r")/\.github/workflows/ph-ops\.yml@" + SHA + " # " + TAG, lines["ph-ops.yml"])
    if not match:
        raise ManifestError("invalid-field")
    source = _source(match[1])
    _fields(value["target"], value["sha"], value["tag"], source)
    if any(line != uses_line(caller, value["sha"], value["tag"], source) for caller, line in lines.items()):
        raise ManifestError("manifest-mismatch")
    if manifest(value["target"], value["sha"], value["tag"], source).decode("ascii") != text:
        raise ManifestError("manifest-noncanonical")
    return {"target": value["target"], "sha": value["sha"], "tag": value["tag"], "source": source}


def apply(files, target, sha, tag, source):
    """Replace only the target's `uses:` line in each of the four caller files."""
    if set(files) != set(callers.CALLERS):
        raise ManifestError("caller-set")
    result = {}
    for caller in callers.CALLERS:
        text = files[caller]
        try:
            jobs = callers.parse(text, caller, source=source)
        except ValueError:
            raise ManifestError("wrong-target") from None
        matches = [job for job in jobs if job.target == target]
        if len(matches) != 1:
            raise ManifestError("wrong-target")
        lines = text.splitlines(keepends=True)
        job = matches[0]
        index = [i for i in range(job.start, job.end) if lines[i].startswith("    uses: ")]
        if len(index) != 1:
            raise ManifestError("wrong-target")
        lines[index[0]] = uses_line(caller, sha, tag, source) + "\n"
        new = "".join(lines)
        try:
            after = [entry for entry in callers.parse(new, caller, source=source) if entry.target == target]
        except ValueError:
            raise ManifestError("manifest-mismatch") from None
        if len(after) != 1 or after[0].uses != source + "/.github/workflows/" + caller + "@" + sha:
            raise ManifestError("manifest-mismatch")
        result[caller] = new
    return result


def summary(manifest_bytes, deadline, *, repo="OWNER/NAME", run_id="RUN_ID", rollback=False):
    """Markdown for the job summary and the owner-trust-step alert (6.5 step 11).

    run_id None: the emitting run ends refused (a rollback run ends refused
    rollback-handoff-pending while the forward handoff is merged), and sf-handoff.py
    --run-id accepts only a successful run, so the text names the saved manifest
    (--manifest FILE) instead.

    rollback True: the last step is a plain ph-deploy dispatch at the recovery SHA;
    finalize_handoff refuses a rolled-back journal (issue 83 P-L).
    """
    fields = load(manifest_bytes)
    target, tag = fields["target"], fields["tag"]
    if (not re.fullmatch(SOURCE, repo) and repo != "OWNER/NAME"
            or run_id is not None and not re.fullmatch(r"[1-9][0-9]*", str(run_id)) and run_id != "RUN_ID"):
        raise ManifestError("invalid-field")
    if run_id is None:
        command = ("Save the manifest (this job's `SF_HANDOFF_MANIFEST=` value, or its job summary JSON block) as FILE: "
                   "this run ends refused, and sf-handoff.py reads a run's manifest only from a successful run.\n\n"
                   "`python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo " + repo + " --manifest FILE --apply`\n\n")
    else:
        command = ("`python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo " + repo + " --run-id " + str(run_id)
                   + " --apply`\n\n")
    if rollback:
        final_step = ("Then dispatch `ph-deploy` with `target=" + target + "` (no finalize_handoff); the run at the "
                      "recovery SHA removes the recovery tags, also after the deadline.\n\n")
    else:
        final_step = "Then dispatch `ph-deploy` with `target=" + target + " finalize_handoff=true`.\n\n"
    # Written as "<path> at <sha>": the text carries no at-sign, so it can never form a mention.
    refs = "\n".join("- `" + fields["source"] + "/.github/workflows/" + caller + "` at `" + fields["sha"] + "` (" + tag + ")"
                     for caller in callers.CALLERS)
    return (
        "### Ops caller handoff for " + target + " to " + tag + "\n\n"
        "Recovery deadline: " + deadline + " (24 h). Before it, the Owner authorizes these four ops refs with "
        "`sf-bootstrap.sh trust` (add them, run `sf-bootstrap.sh oidc-probe`, then `sf-bootstrap.sh trust --apply`):\n\n"
        + refs + "\n\n"
        "Then hand off the callers, outside Actions, with your own `gh` login:\n\n"
        + command +
        "Pairing: the machine user pushes the branch with `sf-handoff.py` and the Owner approves, or the Owner pushes "
        "and the machine user approves through `sf-approve.py`. After the handoff PR merges, start a fresh "
        "pull_request event on other open PRs (close and reopen, or push): a gate re-run keeps the original event's "
        "base SHA.\n\n"
        "After the handoff PR merges:\n\n"
        "`python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo " + repo + " --target " + target + " --apply`\n\n"
        + final_step +
        "The manifest is the job's `SF_HANDOFF_MANIFEST=` log line and its job summary block.\n")
