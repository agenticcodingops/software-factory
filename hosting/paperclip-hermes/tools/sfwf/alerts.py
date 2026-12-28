"""Issues are write-only notifications. No public function returns issue state."""

import re

from . import context

KINDS = frozenset("""trust-drift post-deploy-failed rollback-failed cost-forecast cost-authz decommission-unreachable old-trust-destroy
recipient-mismatch recipient-unproven agent-unavailable sha-mismatch host-uninitialized host-first-backup-failed
handoff-pending handoff-expiring handoff-expired owner-trust-step disk token-expiry expires worm-unlocked
host-run-cancelled approval-hold-cancelled queue-overflow stop-outstanding merge-gate-missing latch-write-failed
barrier-leak group-squat-suspect monitor-report-only dead-man backup-failed backup-verify-failed
push-target-ambiguous deploy-failed port-scan-open selftest-failed restore-failed restore-pending teardown-failed
disk-unprotected kit-soak-failed host-off memory-kill host-update fenced-running repository-rules""".split())
DUPLICATE = "Duplicate notification; the lowest-numbered matching issue is canonical."


def _marker(kind, target, key):
    if kind not in KINDS or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}|all", target) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,255}", key):
        raise ValueError("invalid alert marker")
    return f"<!-- sf-alert kind={kind} target={target} key={key} -->"


def _issues():
    values = []
    page = 1
    while True:
        batch = context.github(context.repo_path() + f"/issues?state=all&per_page=100&page={page}")
        if not isinstance(batch, list):
            raise ValueError("malformed issue listing")
        values.extend(issue for issue in batch if "pull_request" not in issue)
        if len(batch) < 100:
            return values
        page += 1
        if page > 10000:
            raise ValueError("issue listing truncated")


def _patch(number, body):
    context.github(context.repo_path() + "/issues/" + str(number), "PATCH", body)


def _owned_marker(issue, marker):
    return (issue.get("user", {}).get("login") == "github-actions[bot]"
            and (issue.get("body") or "").split("\n", 1)[0] == marker)


def _safe_text(text):
    if not isinstance(text, str):
        raise ValueError("notification text required")
    return text.replace("<!--", "&lt;!--")


def _canonical(marker, title, body, labels):
    matches = sorted((issue for issue in _issues() if _owned_marker(issue, marker)), key=lambda issue: issue["number"])
    payload = {"title": title, "body": body, "labels": labels, "state": "open"}
    if matches:
        _patch(matches[0]["number"], payload)
    else:
        context.github(context.repo_path() + "/issues", "POST", payload)
    for issue in matches[1:]:
        _patch(issue["number"], {"state": "closed", "body": DUPLICATE})


def open_or_update(kind, target, key, title, text, *, reason=None):
    marker = _marker(kind, target, key)
    if kind == "recipient-unproven" and not isinstance(reason, str):
        raise ValueError("recipient-unproven reason required")
    body = marker + "\n" + ("reason: " + _safe_text(reason) + "\n" if reason is not None else "") + _safe_text(text)
    _canonical(marker, title, body, ["ops-alert"])


def resolve(kind, target, key, text="Resolved by the workflow's authoritative state check."):
    marker = _marker(kind, target, key)
    matches = sorted((issue for issue in _issues() if _owned_marker(issue, marker)), key=lambda issue: issue["number"])
    for index, issue in enumerate(matches):
        _patch(issue["number"], {"state": "closed", "title": kind + ": " + target,
               "body": marker + "\n" + _safe_text(text) if index == 0 else DUPLICATE, "labels": ["ops-alert"]})


def resolve_superseded(kind, target, prefix, *keep, text="Resolved: a later session superseded this one."):
    """Close every open alert of kind and target whose key is prefix<digits>, except the keep keys.

    One issue listing serves all keys, so the caller need not know which
    earlier keys ever opened an alert.
    """
    for key in keep:
        _marker(kind, target, key)
    pattern = re.compile(re.escape(f"<!-- sf-alert kind={kind} target={target} key={prefix}") + r"([1-9][0-9]{0,19}) -->")
    for issue in _issues():
        line = (issue.get("body") or "").split("\n", 1)[0]
        match = pattern.fullmatch(line)
        if (match and prefix + match[1] not in keep and issue.get("state") == "open"
                and issue.get("user", {}).get("login") == "github-actions[bot]"):
            _patch(issue["number"], {"state": "closed", "title": kind + ": " + target,
                   "body": line + "\n" + _safe_text(text), "labels": ["ops-alert"]})


def from_kit_stderr(target, stderr, *, key="kit"):
    if isinstance(stderr, str) and any(line.startswith("ops-alert:") for line in stderr.splitlines()):
        # Host stderr may contain secret material; use a fixed notification body.
        open_or_update("rollback-failed", target, key, "Host kit requires operator attention",
                       "The kit reported an ops-alert. What to do: docs/operator/alerts.md, rollback-failed.")
