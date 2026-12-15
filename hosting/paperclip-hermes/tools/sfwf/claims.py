"""OIDC transport and public claims; never log the bearer token."""

import base64
import json
import os
import re
import urllib.parse
import urllib.request

AUDIENCE = "api://AzureADTokenExchange"


def request_token(audience=AUDIENCE):
    # https://docs.github.com/en/actions/reference/security/oidc
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    separator = "&" if "?" in url else "?"
    request = urllib.request.Request(url + separator + urllib.parse.urlencode({"audience": audience}),
        headers={"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            token = json.load(response)["value"]
        if not isinstance(token, str) or len(token.split(".")) != 3:
            raise ValueError()
        return token
    except Exception:
        raise ValueError("OIDC request failed; token diagnostics suppressed") from None


def decode(token):
    try:
        payload = token.split(".")[1]
        value = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(value, dict) or value.get("aud") != AUDIENCE:
            raise ValueError()
        return value
    except Exception:
        raise ValueError("invalid OIDC claims") from None


def self_ref(value=None):
    value = decode(request_token()) if value is None else value
    ref = value.get("job_workflow_ref", "")
    match = re.fullmatch(r"([\w.-]+/[\w.-]+)/(.github/workflows/([\w.-]+\.yml))@([0-9a-f]{40})", ref)
    if not match:
        raise ValueError("immutable job_workflow_ref required")
    repo, path, workflow, sha = match.groups()
    if value.get("job_workflow_sha") != sha:
        raise ValueError("job_workflow_sha mismatch")
    return {"workflow_repository": repo, "workflow_file_path": path,
            "workflow_sha": sha, "workflow_ref": ref, "workflow": workflow}


def print_claims():
    value = decode(request_token())
    public = {key: value[key] for key in ("iss", "aud", "sub", "job_workflow_ref")}
    public.update(environment=value.get("environment"), nonce=os.environ.get("SF_NONCE", ""))
    print("SF_OIDC_CLAIMS=" + json.dumps(public, separators=(",", ":")))
