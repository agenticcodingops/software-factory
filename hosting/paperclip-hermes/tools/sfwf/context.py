"""Trusted caller configuration and event policy shared by all identities."""

import json
import os
from pathlib import Path
import re
import urllib.parse
import urllib.request

TABLE = {
    "ph-plan.yml": {"plan": ("pull_request", "schedule", "workflow_dispatch")},
    "sf-merge-gate.yml": {"plan": ("pull_request",)},
    "ph-tailnet-import.yml": {"plan": ("workflow_dispatch",)},
    "*": {"*": ("schedule", "workflow_dispatch", "push")},
}


class WorkflowError(RuntimeError):
    def __init__(self, outcome, reason="", guidance=""):
        self.outcome, self.reason, self.guidance = outcome, reason, guidance
        super().__init__(": ".join(part for part in (outcome, reason, guidance) if part))


def github(path, method="GET", body=None, *, raw=False):
    """REST uses only the caller job's GITHUB_TOKEN; never a personal token."""
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("relative GitHub API path required")
    headers = {"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
               "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    data = None if body is None else json.dumps(body).encode()
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read()
    return json.loads(data) if data else None


def repo_path():
    repo = os.environ["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise WorkflowError("invalid-request", "repository")
    return "/repos/" + repo


def _event_sha(identity, workflow):
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    default = event["repository"]["default_branch"]
    name = os.environ["GITHUB_EVENT_NAME"]
    sha = os.environ["GITHUB_SHA"]
    allowed = TABLE.get(workflow, TABLE["*"])
    events = allowed.get(identity, allowed.get("*", ()))
    if name not in events or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise WorkflowError("untrusted-context", "event or SHA")
    if name == "pull_request":
        base = event.get("pull_request", {}).get("base", {})
        sha = base.get("sha")
        if base.get("ref") != default or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise WorkflowError("untrusted-context", "PR base")
    elif os.environ.get("GITHUB_REF") != "refs/heads/" + default:
        raise WorkflowError("untrusted-context", "default branch required")
    # https://docs.github.com/en/rest/commits/commits#compare-two-commits
    comparison = github(repo_path() + "/compare/" + urllib.parse.quote(default, safe="") + "..." + sha)
    if comparison.get("status") not in ("identical", "behind") or comparison.get("merge_base_commit", {}).get("sha") != sha:
        raise WorkflowError("untrusted-context", "unreachable SHA")
    return sha


def trusted(identity, workflow):
    from . import gate, selfref
    if workflow == "sf-merge-gate.yml":
        gate.verify_self()
    else:
        verified = selfref.verify()
        if workflow != verified["workflow"]:
            raise WorkflowError("untrusted-context", "workflow")
    sha = _event_sha(identity, workflow)
    if identity != "ops" and gate.refuses_login(os.environ["GITHUB_REPOSITORY"], gate.rest_get,
            ref=gate.trusted_base_sha(), clearance_text=gate_clearance_text(), history=gate.HISTORY) is not None:
        raise WorkflowError("untrusted-context", "merge-gate-missing",
            "only the Owner's sf-bootstrap.sh gate-clear lifts the latch")
    return sha


def trusted_config_sha():
    # Resolve is hostless with contents:read only; its event is checked without OIDC.
    workflow = os.environ["SF_WORKFLOW"]
    identity = "plan" if workflow in TABLE else None
    sha = _event_sha(identity, workflow)
    if workflow == "sf-merge-gate.yml" and os.environ.get("GITHUB_EVENT_NAME") == "pull_request":
        from . import gate
        return gate.trusted_base_sha()
    return sha


def gate_window_open():
    from . import gate
    try:
        return gate.refuses_login(os.environ["GITHUB_REPOSITORY"], gate.rest_get,
            ref=gate.trusted_base_sha(), clearance_text=gate_clearance_text(), history=gate.HISTORY) is not None
    except Exception:
        return True


def job():
    from . import claims, selfref
    value = claims.decode(claims.request_token())
    verified = selfref.verify(value)
    environment = value.get("environment")
    job_id = os.environ.get("GITHUB_JOB")
    if not isinstance(environment, str) or not job_id:
        raise WorkflowError("invalid-request", "verified job required")
    return verified["workflow"], job_id, environment


def gate_clearance_text():
    return os.environ.get("SF_GATE_CLEARANCE", "")


def require_host(target):
    if os.environ.get("SF_JOB_KIND") != "host" or target != os.environ.get("SF_TARGET"):
        raise WorkflowError("invalid-request", "host target guard")


def stamp():
    result = tuple(os.environ.get(key, "") for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB"))
    if not all(result):
        raise WorkflowError("invalid-request", "job stamp required")
    return result
