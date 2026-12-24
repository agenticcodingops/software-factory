"""Fail-closed organisation gate, clearance and append-only latch primitives."""

import base64
from datetime import datetime
import json
import os
from pathlib import Path
import re
import textwrap
import urllib.parse

from . import callers, context

SOURCE = callers.SOURCE
GATE_PATH = ".github/workflows/sf-merge-gate.yml"
CLEARANCE_VARIABLE = "SF_MERGE_GATE_CLEARANCE"
LATCH_CONTEXT = "sf/merge-gate-latch"
CARVE_OUT_LINE = ".github/workflows/ph-*.yml"
RULESET_STEMS = frozenset({"public-repo", "org-merge-gate", "instance-repo", "org-release-notes-gate", "public-release-tags"})
HISTORY = None
PAGE_CAP = 100


class GateError(ValueError):
    pass


class AlteredGateError(GateError):
    """A complete readback in which the organization's gate rule follows a movable ref."""


def register_history(fn):
    global HISTORY
    HISTORY = fn


def rest_get(path):
    return context.github(path)


def valid_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def positive(value):
    return type(value) is int and value > 0


def pages(path, get, *, key=None):
    """Read the complete collection or reject it, including a full last page."""
    values = []
    for number in range(1, PAGE_CAP + 1):
        page = get(path + ("&" if "?" in path else "?") + f"per_page=100&page={number}")
        if key is not None:
            if not isinstance(page, dict):
                raise GateError("malformed page")
            page = page[key]
        if not isinstance(page, list) or len(page) > 100 or any(not isinstance(item, dict) for item in page):
            raise GateError("malformed page")
        values.extend(page)
        if len(page) < 100:
            return values
    raise GateError("incomplete pagination")


def trusted_base_sha():
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        return context.trusted_config_sha()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    base = event["pull_request"]["base"]
    if (not isinstance(base["ref"], str) or not base["ref"]
            or base["ref"] != event["repository"]["default_branch"] or not valid_sha(base["sha"])):
        raise GateError("untrusted base")
    return base["sha"]


def blob_entry(instance, sha, path, get):
    if not valid_sha(sha):
        raise GateError("invalid tree SHA")
    tree = get(f"/repos/{instance}/git/trees/{sha}?recursive=1")
    if not isinstance(tree, dict) or tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise GateError("incomplete tree")
    entries = [entry for entry in tree["tree"] if isinstance(entry, dict) and entry.get("path") == path]
    if len(entries) != 1 or entries[0].get("type") != "blob" or not valid_sha(entries[0].get("sha")):
        raise GateError("missing or ambiguous blob")
    return entries[0]


def read_blob(instance, sha, path, get):
    try:
        entry = blob_entry(instance, sha, path, get)
        blob = get(f"/repos/{instance}/git/blobs/{entry['sha']}")
        if blob["encoding"] != "base64" or not isinstance(blob["content"], str):
            raise GateError("invalid blob encoding")
        return base64.b64decode(blob["content"].replace("\n", ""), validate=True)
    except Exception:
        raise GateError("file unavailable or malformed") from None


def load_receipt(value):
    if (not isinstance(value, dict) or set(value) - {"gate_sha", "source_repository_id", "rulesets", "solo_operator"}
            or not valid_sha(value.get("gate_sha")) or not positive(value.get("source_repository_id"))):
        raise GateError("invalid ruleset receipt")
    if "rulesets" in value:
        rules = value["rulesets"]
        if not isinstance(rules, dict) or set(rules) - RULESET_STEMS or any(not positive(v) for v in rules.values()):
            raise GateError("invalid ruleset stems or IDs")
    # rulesets --solo-operator: the account ID of the one bypass actor. It never goes with the merge gate.
    if "solo_operator" in value and (not positive(value["solo_operator"]) or set(value.get("rulesets", {})) != {"instance-repo"}):
        raise GateError("invalid solo operator")
    return value


def read_receipt(instance, sha, get):
    return load_receipt(json.loads(read_blob(instance, sha, "config/receipts/rulesets.json", get)))


def gate_rule(instance, branch, get):
    try:
        if not isinstance(branch, str) or not branch:
            raise GateError("invalid branch")
        rules = pages(f"/repos/{instance}/rules/branches/" + urllib.parse.quote(branch, safe=""), get)
        matches, altered = [], False
        for rule in rules:
            if rule.get("type") != "workflows":
                continue
            workflows = rule["parameters"]["workflows"]
            if not isinstance(workflows, list) or any(not isinstance(w, dict) for w in workflows):
                raise GateError("malformed workflows rule")
            for workflow in workflows:
                if workflow.get("path") != GATE_PATH:
                    continue
                if (rule.get("ruleset_source_type") == "Organization" and isinstance(workflow.get("ref"), str) and workflow["ref"]
                        and (workflow.get("sha") is None or valid_sha(workflow["sha"]))
                        and positive(workflow.get("repository_id")) and positive(rule.get("ruleset_id"))):
                    altered = True
                    continue
                if (rule.get("ruleset_source_type") != "Organization" or "ref" in workflow
                        or not valid_sha(workflow.get("sha")) or not positive(workflow.get("repository_id"))
                        or not positive(rule.get("ruleset_id"))):
                    raise GateError("untrusted gate rule")
                matches.append({"ruleset_id": rule["ruleset_id"], "repository_id": workflow["repository_id"], "sha": workflow["sha"]})
        # A pinned rule beside the altered one still enforces the gate: refuse, but it is no evidence for a latch.
        if altered and not matches:
            raise AlteredGateError("gate rule follows a ref")
        if altered or len(matches) > 1:
            raise GateError("ambiguous gate rules")
        return matches[0] if matches else None
    except AlteredGateError:
        raise
    except Exception:
        raise GateError("gate rules unavailable or malformed") from None


def self_sha(instance, branch, get):
    rule = gate_rule(instance, branch, get)
    if rule is None or get(f"/repositories/{rule['repository_id']}").get("full_name") != SOURCE:
        raise GateError("untrusted source repository")
    return rule["sha"]


def _receipt_rule(rule, receipt):
    return (rule is not None and rule["ruleset_id"] == receipt.get("rulesets", {}).get("org-merge-gate")
            and rule["sha"] == receipt["gate_sha"] and rule["repository_id"] == receipt["source_repository_id"])


def rule_active(instance, receipt, get):
    try:
        receipt = load_receipt(receipt)
        branch = get(f"/repos/{instance}")["default_branch"]
        return _receipt_rule(gate_rule(instance, branch, get), receipt)
    except Exception:
        return False


def codeowners_mode(text):
    return "carve-out" if any(line.rstrip() == CARVE_OUT_LINE for line in text.splitlines()) else "operator-only"


def gate_missing(instance, get, *, ref):
    """Positive evidence only; unreadable evidence raises instead of latching."""
    mode = codeowners_mode(read_blob(instance, ref, ".github/CODEOWNERS", get).decode("utf-8"))
    if mode != "carve-out":
        return False
    receipt = read_receipt(instance, ref, get)
    branch = get(f"/repos/{instance}")["default_branch"]
    try:
        return not _receipt_rule(gate_rule(instance, branch, get), receipt)
    except AlteredGateError:
        return True


def window_open(instance, get, *, ref):
    try:
        return gate_missing(instance, get, ref=ref)
    except Exception:
        return True


def parse_clearance(text):
    try:
        value = json.loads(text)
        keys = ("v", "mode", "anchor", "ruleset_id", "gate_sha", "cleared_at")
        if not isinstance(value, dict) or tuple(value) != keys or type(value["v"]) is not int or value["v"] != 1:
            return None
        if value["mode"] not in ("carve-out", "operator-only") or not valid_sha(value["anchor"]):
            return None
        if value["mode"] == "carve-out":
            if not positive(value["ruleset_id"]) or not valid_sha(value["gate_sha"]):
                return None
        elif value["ruleset_id"] is not None or value["gate_sha"] is not None:
            return None
        timestamp = value["cleared_at"]
        if not isinstance(timestamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", timestamp):
            return None
        datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
        return value if json.dumps(value, separators=(",", ":")) == text else None
    except Exception:
        return None


def format_clearance(*, mode, anchor, ruleset_id, gate_sha, cleared_at):
    value = dict(v=1, mode=mode, anchor=anchor, ruleset_id=ruleset_id, gate_sha=gate_sha, cleared_at=cleared_at)
    try:
        text = json.dumps(value, separators=(",", ":"))
        if parse_clearance(text) is None:
            raise GateError("invalid clearance")
        return text
    except Exception:
        raise GateError("invalid clearance") from None


def latch_statuses(instance, sha, get):
    try:
        if not valid_sha(sha):
            raise GateError("invalid status anchor")
        statuses = pages(f"/repos/{instance}/commits/{sha}/statuses", get)
        if any(not isinstance(status.get("context"), str) for status in statuses):
            raise GateError("malformed status")
        return [status for status in statuses if status["context"] == LATCH_CONTEXT]
    except Exception:
        raise GateError("latch status read incomplete") from None


def _latched(instance, clearance_text, receipt, get, *, ref, history, check_history):
    try:
        clearance = parse_clearance(clearance_text)
        if clearance is None:
            return True
        mode = codeowners_mode(read_blob(instance, ref, ".github/CODEOWNERS", get).decode("utf-8"))
        if clearance["mode"] != mode:
            return True
        if mode == "carve-out":
            receipt = load_receipt(receipt)
            branch = get(f"/repos/{instance}")["default_branch"]
            rule = gate_rule(instance, branch, get)
            # One read: the receipt and the clearance must name the same rule.
            if (not _receipt_rule(rule, receipt)
                    or rule["ruleset_id"] != clearance["ruleset_id"] or rule["sha"] != clearance["gate_sha"]):
                return True
        comparison = get(f"/repos/{instance}/compare/{clearance['anchor']}...{ref}")
        if comparison.get("status") not in ("ahead", "identical"):
            return True
        if latch_statuses(instance, clearance["anchor"], get):
            return True
        if check_history and mode == "carve-out":
            return history is None or history(instance, clearance["anchor"], ref, clearance["gate_sha"], get) is not True
        return False
    except Exception:
        return True


def latched(instance, clearance_text, receipt, get, *, ref, history):
    return _latched(instance, clearance_text, receipt, get, ref=ref, history=history, check_history=True)


def latched_without_history(instance, clearance_text, receipt, get, *, ref):
    """Status-writing jobs lack evidence-read permissions; never use for login."""
    return _latched(instance, clearance_text, receipt, get, ref=ref, history=None, check_history=False)


def mark_latched(instance, clearance_text, run_url, post):
    try:
        clearance = parse_clearance(clearance_text)
        if clearance is None:
            return False
        post(f"/repos/{instance}/statuses/{clearance['anchor']}", {
            "state": "failure", "context": LATCH_CONTEXT,
            "description": "merge gate missing; Owner must run sf-bootstrap.sh gate-clear", "target_url": run_url})
        return True
    except Exception:
        return False


def refuses_login(instance, get, *, ref, clearance_text, history=None):
    if window_open(instance, get, ref=ref):
        return "merge-gate-missing"
    try:
        receipt = read_receipt(instance, ref, get)
    except Exception:
        return "merge-gate-missing"
    return "merge-gate-missing" if latched(instance, clearance_text, receipt, get, ref=ref, history=history) else None


def verify_self():
    from . import claims
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    branch = event["pull_request"]["base"]["ref"]
    if branch != event["repository"]["default_branch"]:
        raise GateError("untrusted base branch")
    sha = self_sha(os.environ["GITHUB_REPOSITORY"], branch, rest_get)
    job = json.loads(os.environ["SF_JOB_CONTEXT"])
    if job.get("workflow_repository") == SOURCE and job.get("workflow_sha") != sha:
        raise GateError("job SHA mismatch")
    claim = claims.decode(claims.request_token())
    ref = claim.get("job_workflow_ref", "")
    if not isinstance(ref, str) or (ref.startswith(SOURCE + "/") and claim.get("job_workflow_sha") != sha):
        raise GateError("claim SHA mismatch")
    print("SF_GATE_SELF=" + json.dumps(dict(self_sha=sha, workflow_ref=job.get("workflow_ref"),
        job_workflow_ref=ref, job_workflow_sha=claim.get("job_workflow_sha")), separators=(",", ":")))


# The pre-checkout steps are self-contained: there is no trusted runtime yet.
_INLINE = '''import json
import os
import re
import urllib.parse
import urllib.request
import uuid
FIELDS = ("workflow_repository", "workflow_sha", "workflow_file_path", "workflow_ref")
GATE_PATH = ".github/workflows/sf-merge-gate.yml"
def get(path):
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    request = urllib.request.Request(base + path, headers={
        "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)
def rules(require_default=False):
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        event = json.load(stream)
    branch = event["pull_request"]["base"]["ref"]
    if (not isinstance(branch, str) or not branch
            or require_default and branch != event["repository"]["default_branch"]):
        raise ValueError("untrusted base")
    values = []
    for page in range(1, 101):
        batch = get("/repos/" + os.environ["GITHUB_REPOSITORY"] + "/rules/branches/" +
                    urllib.parse.quote(branch, safe="") + "?per_page=100&page=" + str(page))
        if not isinstance(batch, list) or len(batch) > 100 or any(not isinstance(item, dict) for item in batch):
            raise ValueError("malformed rules")
        values.extend(batch)
        if len(batch) < 100:
            return values
    raise ValueError("incomplete rules")
def listed(rule):
    if rule.get("type") != "workflows":
        return []
    entries = rule["parameters"]["workflows"]
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise ValueError("malformed workflows")
    return [item for item in entries if item.get("path") == GATE_PATH]
'''
CLASSIFY_RUN = "python3 -I <<'PY'\n" + _INLINE + '''kind = "instance"
job = {}
try:
    job = json.loads(os.environ["SF_JOB_CONTEXT"])
    if not isinstance(job, dict) or any(not isinstance(job.get(key), str) or not job[key] for key in FIELDS):
        raise ValueError("missing job fields")
    if (job["workflow_repository"] == os.environ["GITHUB_REPOSITORY"]
            and job["workflow_file_path"] == GATE_PATH
            and re.fullmatch(r"[0-9a-f]{40}", job["workflow_sha"])
            and not any(listed(rule) for rule in rules())):
        kind = "source"
except Exception:
    pass
try:
    print("SF_JOB_CONTEXT=" + json.dumps({key: job.get(key) for key in FIELDS}, separators=(",", ":")))
except Exception:
    print("SF_JOB_CONTEXT={}")
with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as stream:
    stream.write("kind=" + kind + "\\n")
PY
'''
GATE_SELF_RUN = "python3 -I <<'PY'\n" + _INLINE + "SOURCE = " + repr(SOURCE) + "\n" + '''try:
    matches = []
    for rule in rules(require_default=True):
        for workflow in listed(rule):
            if (rule.get("ruleset_source_type") != "Organization" or "ref" in workflow
                    or type(rule.get("ruleset_id")) is not int or rule["ruleset_id"] <= 0
                    or type(workflow.get("repository_id")) is not int or workflow["repository_id"] <= 0
                    or not isinstance(workflow.get("sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", workflow["sha"])):
                raise ValueError("invalid gate rule")
            matches.append(workflow)
    if len(matches) != 1 or get("/repositories/" + str(matches[0]["repository_id"]))["full_name"] != SOURCE:
        raise ValueError("untrusted gate source")
    job = json.loads(os.environ["SF_JOB_CONTEXT"])
    if not isinstance(job, dict) or any(not isinstance(job.get(key), str) for key in FIELDS):
        raise ValueError("missing context")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as stream:
        stream.write("repo=" + SOURCE + "\\nsha=" + matches[0]["sha"] + "\\n")
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as stream:
        stream.write("SF_GATE_SHA=" + matches[0]["sha"] + "\\n")
        stream.write("SF_JOB_CONTEXT=" + json.dumps({key: job[key] for key in FIELDS}, separators=(",", ":")) + "\\n")
        clearance = os.environ["SF_GATE_CLEARANCE"]
        delimiter = uuid.uuid4().hex
        while delimiter in clearance.splitlines():
            delimiter = uuid.uuid4().hex
        stream.write("SF_GATE_CLEARANCE<<" + delimiter + "\\n" + clearance + "\\n" + delimiter + "\\n")
except Exception:
    raise SystemExit("unverified gate source") from None
PY
'''
REF_BUMP_RUN = 'cd "$RUNNER_TEMP" && python3 -I "$GITHUB_WORKSPACE/sf/hosting/paperclip-hermes/tools/ref-bump-check.py"\n'


def _step(step_id, run, *, clearance=False):
    env = "      SF_JOB_CONTEXT: ${{ toJSON(job) }}\n"
    if clearance:
        env += "      SF_GATE_CLEARANCE: ${{ vars.SF_MERGE_GATE_CLEARANCE }}\n"
    return f"  - id: {step_id}\n    env:\n" + env + "    run: |\n" + textwrap.indent(run, "      ")


def classify_opening():
    return _step("classify", CLASSIFY_RUN)


def gate_opening(fragment_text):
    start = fragment_text.index("  - uses:")
    end = fragment_text.index("  - run:", start)
    return _step("self", GATE_SELF_RUN, clearance=True) + fragment_text[start:end]
