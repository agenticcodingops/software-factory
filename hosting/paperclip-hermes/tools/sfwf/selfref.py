"""Canonical pre-checkout code. Job fields remain a hosted live-probe assumption."""

import json
import os

# https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context
# https://docs.python.org/3/using/cmdline.html#cmdoption-I
CHECK = """python3 -I <<'PY'
import json
import os
import re
import uuid
context = json.loads(os.environ["SF_JOB_CONTEXT"])
repo = context.get("workflow_repository", "")
sha = context.get("workflow_sha", "")
path = context.get("workflow_file_path", "")
ref = context.get("workflow_ref", "")
workflow = os.environ["SF_WORKFLOW"]
if not (isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
        and all(component.strip(".") for component in repo.split("/"))
        and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
        and path == ".github/workflows/" + workflow
        and ref == repo + "/" + path + "@" + sha):
    raise SystemExit("unverified job workflow context")
with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as output:
    output.write("repo=" + repo + "\\nsha=" + sha + "\\n")
# Persist only validated fields; step env does not carry into later steps.
with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as output:
    fields = ("workflow_repository", "workflow_sha", "workflow_file_path", "workflow_ref")
    output.write("SF_JOB_CONTEXT=" + json.dumps({key: context[key] for key in fields}, separators=(",", ":")) + "\\n")
    clearance = os.environ["SF_GATE_CLEARANCE"]
    delimiter = uuid.uuid4().hex
    while delimiter in clearance.splitlines():
        delimiter = uuid.uuid4().hex
    output.write("SF_GATE_CLEARANCE<<" + delimiter + "\\n" + clearance + "\\n" + delimiter + "\\n")
PY
"""
FIELDS = ("workflow_repository", "workflow_sha", "workflow_file_path", "workflow_ref")


def print_context():
    value = json.loads(os.environ["SF_JOB_CONTEXT"])
    print("SF_JOB_CONTEXT=" + json.dumps({key: value[key] for key in FIELDS}, separators=(",", ":")))


def verify(value=None):
    from . import claims
    verified = claims.self_ref(value)
    context = json.loads(os.environ["SF_JOB_CONTEXT"])
    if any(context.get(key) != verified[key] for key in FIELDS):
        raise ValueError("OIDC job context mismatch")
    if verified["workflow"] != os.environ["SF_WORKFLOW"]:
        raise ValueError("workflow basename mismatch")
    return verified
