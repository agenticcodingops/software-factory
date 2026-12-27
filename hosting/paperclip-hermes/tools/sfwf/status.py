"""One pinned Status notification, with independently rewritten writer sections."""

import re

from . import alerts, context

MARKER = "<!-- sf-status -->"
WRITERS = frozenset("ph-" + name + ".yml" for name in ("plan", "deploy", "ops", "power", "cost-guard", "backup-verify", "host-monitor", "restore", "move", "vault-move", "teardown", "tailnet-import", "rotate-age", "selftest")) | {
    "sf-merge-gate.yml", "ph-selftest-production.yml", "ph-selftest-plan.yml"}  # ph-selftest has one section for each job
SECTION = re.compile(r"^<!-- sf-status writer=([a-z-]+\.yml) target=([a-z0-9-]+) -->\n", re.M)


ATTEMPTS = 3


def update(writer, target, text):
    """Write one section, then read the issue again and merge once more if another writer's update removed it.

    The issues API has no compare-and-swap, so an update that lands after this check can still remove the section.
    """
    if writer not in WRITERS or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}|all", target) or "<!-- sf-status" in text or "<!-- /sf-status -->" in text:
        raise ValueError("invalid Status section")
    matches = _matches()
    for _ in range(ATTEMPTS):
        _write(matches, writer, target, text)
        try:
            matches = _matches()
        except Exception:
            return  # the section was written; only the check failed
        # A new issue can be missing from the listing for a moment; writing again would create a second one.
        if not matches or _sections(matches[0].get("body") or "").get((writer, target)) == text.rstrip("\n"):
            return


def _matches():
    return sorted((issue for issue in alerts._issues() if alerts._owned_marker(issue, MARKER)), key=lambda issue: issue["number"])


def _sections(old):
    sections = {}
    markers = list(SECTION.finditer(old))
    for index, match in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(old)
        if match[1] in WRITERS and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}|all", match[2]):
            # Each section has an explicit terminator to discard injected outside text.
            content = old[match.end():end].split("<!-- /sf-status -->", 1)[0]
            if "<!-- /sf-status -->" in old[match.end():end]:
                sections[(match[1], match[2])] = content.rstrip("\n")
    return sections


def _write(matches, writer, target, text):
    sections = _sections(matches[0].get("body") or "") if matches else {}
    sections[(writer, target)] = text.rstrip("\n")
    body = MARKER + "\n" + "".join(f"<!-- sf-status writer={w} target={t} -->\n{value}\n<!-- /sf-status -->\n" for (w, t), value in sorted(sections.items()))
    for issue in matches[1:]:
        alerts._patch(issue["number"], {"state": "closed", "body": alerts.DUPLICATE})
    payload = {"title": "Status", "body": body, "state": "open"}
    if matches:
        issue = matches[0]
        alerts._patch(issue["number"], payload)
    else:
        issue = context.github(context.repo_path() + "/issues", "POST", payload)
    # https://docs.github.com/en/graphql/reference/mutations#pinissue
    try:
        result = context.github("/graphql", "POST", {"query": "mutation($id: ID!) { pinIssue(input: {issueId: $id}) { issue { id } } }", "variables": {"id": issue["node_id"]}})
        if result.get("errors") or not result.get("data", {}).get("pinIssue", {}).get("issue", {}).get("id"):
            raise ValueError()
    except Exception:
        alerts._patch(issue["number"], {"body": body + "Pin refusal: GitHub refused to pin the Status issue.\n"})
