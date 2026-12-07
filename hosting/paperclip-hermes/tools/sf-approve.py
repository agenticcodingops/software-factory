#!/usr/bin/env python3
"""Approve only a live gate-verified mechanical caller bump; dry-run by default."""

import argparse
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.parse
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_history
from sfwf import gate

gate.register_history(gate_history.gate_runs_cover)
LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
BEFORE_MERGE = "BEFORE MERGE: after a latch, clearance or ruleset change, re-run the gate or close and reopen the PR; after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA; merge only on a newer successful gate run"


class Refusal(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def read(fn, message):
    """Remote errors and malformed data never become diagnostic output."""
    try:
        return fn()
    except Exception:
        raise Refusal(message) from None


class GhClient:
    def request(self, method, path, body=None, *, headers=False, binary=False):
        # Host override and stdin JSON: https://cli.github.com/manual/gh_api
        args = ["gh", "api", "--hostname", "github.com", "--method", method, path.lstrip("/")]
        if headers:
            args.append("--include")
        if body is not None:
            args += ["--input", "-"]
        # Use the user's gh login, never an inherited token or alternate host.
        env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "XDG_CONFIG_HOME", "GH_CONFIG_DIR"}}
        result = subprocess.run(args, input=json.dumps(body).encode() if body is not None else None,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False)
        if headers:
            header, payload = re.split(rb"\r?\n\r?\n", result.stdout, maxsplit=1)
            status = re.match(rb"HTTP/\S+ ([0-9]{3})(?: |$)", header)
            require(status is not None, "authenticated user unreadable")
            fields = {}
            for line in header.splitlines()[1:]:
                key, value = line.split(b":", 1)
                fields[key.decode("ascii").lower()] = value.decode("ascii").strip()
            return int(status[1]), fields, json.loads(payload)
        require(result.returncode == 0, "GitHub read failed")
        return result.stdout if binary else json.loads(result.stdout)


def is_gate_run(run, gate_sha, head):
    """Only the exact source ref is evidence (undocumented P15 shapes)."""
    ref = f"{gate.SOURCE}/{gate.GATE_PATH}@{gate_sha}"
    entries = run.get("referenced_workflows", []) if isinstance(run, dict) else None
    return (isinstance(run, dict) and isinstance(entries, list) and run.get("event") == "pull_request"
            and run.get("head_sha") == head and (run.get("path") == ref or any(
                isinstance(entry, dict) and entry.get("path") == ref and entry.get("sha") == gate_sha for entry in entries)))


def deciding_run(root, gate_sha, head, get):
    # Every status/event matters, including queued re-runs of an existing run ID.
    # https://docs.github.com/en/rest/actions/workflow-runs
    def listing():
        runs, count = [], None
        for page in range(1, gate.PAGE_CAP + 1):
            value = get(root + f"/actions/runs?head_sha={head}&per_page=100&page={page}")
            total, batch = value["total_count"], value["workflow_runs"]
            if (type(total) is not int or total < 0 or count is not None and total != count
                    or not isinstance(batch, list) or len(batch) > 100 or any(not isinstance(r, dict) for r in batch)):
                raise ValueError
            count = total
            runs.extend(batch)
            if len(batch) < 100:
                require(len(runs) == count, "workflow run listing incomplete")
                return runs
        raise ValueError
    runs = read(listing, "workflow run listing incomplete")
    candidates = []
    for run in runs:
        real = read(lambda: is_gate_run(run, gate_sha, head), "suspect gate-named run on the head (P15)")
        named = [run.get("path", ""), run.get("name", "")]
        entries = run.get("referenced_workflows", [])
        require(isinstance(entries, list) and all(isinstance(e, dict) for e in entries), "workflow run listing incomplete")
        named.extend(e.get("path", "") for e in entries)
        require(all(isinstance(v, str) for v in named), "workflow run listing incomplete")
        require(real or not any("sf-merge-gate" in v for v in named), "suspect gate-named run on the head (P15)")
        if real:
            candidates.append(run)
    require(candidates, "no gate run on the head")
    require(all(r.get("status") == "completed" for r in candidates), "gate run not completed")
    require(all(gate.positive(r.get("id")) for r in candidates)
            and len({r["id"] for r in candidates}) == len(candidates), "workflow run listing incomplete")
    newest = max(candidates, key=lambda r: r["id"])
    require(newest.get("conclusion") == "success", "newest gate run did not succeed")
    return newest["id"]


def successful_job(root, run_id, get):
    # https://docs.github.com/en/rest/actions/workflow-jobs
    def jobs():
        matches = [j for j in gate.pages(root + f"/actions/runs/{run_id}/jobs", get, key="jobs") if j.get("name") == "gate"]
        require(len(matches) == 1 and matches[0].get("conclusion") == "success", "gate job missing or not successful")
    read(jobs, "gate job missing or not successful")


def verdict_payload(data):
    # Do not extract members; logs and echoed scripts are data, never instructions.
    # https://docs.github.com/en/rest/actions/workflow-runs#download-workflow-run-logs
    def scan():
        found = set()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in archive.infolist():
                for line in archive.read(member).decode("utf-8").splitlines():
                    if "SF_GATE_VERDICT=" not in line:
                        continue
                    text = line.split("SF_GATE_VERDICT=", 1)[1].rstrip()
                    if text.startswith("{"):
                        try:
                            value = json.loads(text)
                        except ValueError:
                            continue
                        if isinstance(value, dict):
                            found.add(json.dumps(value, sort_keys=True, separators=(",", ":")))
        return found
    found = read(scan, "gate verdict unreadable")
    require(len(found) == 1, "expected exactly one SF_GATE_VERDICT")
    return json.loads(found.pop())


def uses_only(old_bytes, new_bytes, filename):
    old, new = old_bytes.decode("ascii"), new_bytes.decode("ascii")
    if "\r" in old + new:
        return False
    before, after = old.split("\n"), new.split("\n")
    if len(before) != len(after):
        return False
    block = re.compile(r":\s*[|>][-+0-9]*\s*(#.*)?$|^\s*-\s+[|>]")
    for text in (before, after):
        for line in text:
            if (block.search(line) or line.count('"') % 2 or line.count("'") % 2
                    or line.count("{") != line.count("}") or line.count("[") != line.count("]")):
                return False
    pattern = re.compile(r"^    uses: " + re.escape(gate.SOURCE) + r"/\.github/workflows/"
                         + re.escape(filename.rsplit("/", 1)[1]) + r"@([0-9a-f]{40}) # (v[0-9]+\.[0-9]+\.[0-9]+)$")
    changed = False
    for index, (a, b) in enumerate(zip(before, after)):
        if a == b:
            continue
        changed = True
        if not pattern.fullmatch(a) or not pattern.fullmatch(b):
            return False
        for lines in (before, after):
            preceding = [v for v in lines[:index] if v.strip() and not v.lstrip().startswith("#")]
            less = next((v for v in reversed(preceding) if len(v) - len(v.lstrip(" ")) < 4), "")
            top = next((v for v in reversed(preceding) if not v.startswith(" ")), "")
            if not re.fullmatch(r"  [A-Za-z0-9_-]+:", less) or top != "jobs:":
                return False
    return changed


def no_shadow(root, get):
    # https://docs.github.com/en/rest/deployments/environments#list-environments
    # https://docs.github.com/en/actions/reference/workflows-and-actions/variables
    def inventory(path, key):
        value = get(path + "?per_page=100")
        total, values = value["total_count"], value[key]
        if (type(total) is not int or not 0 <= total < 100 or not isinstance(values, list)
                or len(values) != total or any(not isinstance(v.get("name"), str) for v in values)
                or len({v["name"].casefold() for v in values}) != total):
            raise ValueError
        return values
    envs = read(lambda: inventory(root + "/environments", "environments"), "merge-gate clearance unreadable")
    for env in envs:
        path = root + "/environments/" + urllib.parse.quote(env["name"], safe="") + "/variables"
        values = read(lambda: inventory(path, "variables"), "merge-gate clearance unreadable")
        require(not any(v["name"].casefold() == gate.CLEARANCE_VARIABLE.casefold() for v in values),
                "an environment defines SF_MERGE_GATE_CLEARANCE")


def approve(repo, number, *, client, environ, apply=False, out=None):
    out = sys.stdout if out is None else out
    require(isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            and all(component.strip(".") for component in repo.split("/")) and gate.positive(number), "invalid repository or pull request")
    root = f"/repos/{repo}"
    get = lambda path: client.request("GET", path)
    def ok(name):
        print("CHECK " + name + " ok", file=out)
    require(not environ.get("GITHUB_ACTIONS"), "sf-approve runs only outside GitHub Actions")
    ok("actions")
    # https://docs.github.com/en/rest/users/users#get-the-authenticated-user
    # https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps
    def identity():
        status, headers, user = client.request("GET", "/user", headers=True)
        require(type(status) is int and isinstance(headers, dict) and all(isinstance(k, str) for k in headers)
                and isinstance(user, dict), "authenticated user unreadable")
        return status, headers, user
    status, headers, user = read(identity, "authenticated user unreadable")
    require(not any(k.casefold() == "x-oauth-scopes" for k in headers),
            "classic token refused: use the machine user's fine-grained token (decision 12, P23)")
    login = user.get("login") if isinstance(user, dict) else None
    require(status == 200 and user.get("type") == "User" and isinstance(login, str) and re.fullmatch(LOGIN, login), "authenticated user unreadable")
    ok("token")
    # https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user
    role = read(lambda: get(root + f"/collaborators/{login}/permission").get("role_name"), "machine user role must be below maintain (decision 12)")
    require(role in ("read", "triage", "write"), "machine user role must be below maintain (decision 12)")
    ok("role")
    # https://docs.github.com/en/rest/repos/repos#get-a-repository
    # https://docs.github.com/en/rest/pulls/pulls#get-a-pull-request
    message = "pull request is not open against the default branch"
    default = read(lambda: get(root)["default_branch"], message)
    pr = read(lambda: get(root + f"/pulls/{number}"), message)
    def valid_pr(value):
        return (value["state"] == "open" and value["base"]["ref"] == default
                and gate.valid_sha(value["head"]["sha"]) and type(value["number"]) is int and value["number"] == number)
    require(read(lambda: valid_pr(pr), message), message)
    head = pr["head"]["sha"]
    ref = read(lambda: get(root + "/git/ref/heads/" + urllib.parse.quote(default, safe=""))["object"]["sha"], message)
    require(gate.valid_sha(ref) and gate.valid_sha(pr["base"].get("sha")), message)
    ok("pr")
    receipt = read(lambda: gate.read_receipt(repo, ref, get), "rulesets receipt missing or invalid")
    require({"org-merge-gate", "public-release-tags"} <= receipt.get("rulesets", {}).keys(), "rulesets receipt lacks org-merge-gate or public-release-tags")
    ok("receipt")
    source = read(lambda: get(f"/repositories/{receipt['source_repository_id']}").get("full_name"), "gate source repository unresolved")
    require(source == gate.SOURCE, "gate source repository unresolved")
    ok("source")
    require(gate.rule_active(repo, receipt, get), "org merge-gate rule inactive or not the receipt's")
    ok("rule")
    mode = read(lambda: gate.codeowners_mode(gate.read_blob(repo, ref, ".github/CODEOWNERS", get).decode("utf-8")), "CODEOWNERS is not in carve-out mode")
    require(mode == "carve-out", "CODEOWNERS is not in carve-out mode")
    ok("mode")
    run_id = deciding_run(root, receipt["gate_sha"], head, get)
    ok("runs")
    successful_job(root, run_id, get)
    ok("jobs")
    data = read(lambda: client.request("GET", root + f"/actions/runs/{run_id}/logs", binary=True), "gate verdict unreadable")
    value = verdict_payload(data)
    require(set(value) == {"verdict", "head_sha", "self_sha", "pr"} and value.get("verdict") == "bump-verified"
            and value.get("head_sha") == head and value.get("self_sha") == receipt["gate_sha"]
            and type(value.get("pr")) is int and value["pr"] == number,
            "gate verdict is not bump-verified for this head, PR and gate SHA")
    ok("verdict")
    # https://docs.github.com/en/rest/pulls/pulls#list-pull-requests-files
    message = "PR files are not only modified ph-*.yml callers"
    files = read(lambda: gate.pages(root + f"/pulls/{number}/files", get), message)
    require(0 < len(files) < 3000 and len({v.get("filename") for v in files if isinstance(v.get("filename"), str)}) == len(files)
            and type(pr.get("changed_files")) is int and len(files) == pr["changed_files"]
            and all(v.get("status") == "modified" and "previous_filename" not in v
                and isinstance(v.get("filename"), str) and re.fullmatch(r"\.github/workflows/ph-[a-z-]+\.ya?ml", v["filename"]) for v in files), message)
    ok("files")
    message = "changed line is not a job-level uses key"
    def uses():
        merge_base = get(root + f"/compare/{pr['base']['sha']}...{head}")["merge_base_commit"]["sha"]
        require(gate.valid_sha(merge_base), message)
        for entry in files:
            path = entry["filename"]
            require(uses_only(gate.read_blob(repo, merge_base, path, get), gate.read_blob(repo, head, path, get), path), message)
    read(uses, message)
    ok("uses")
    def login_check():
        # https://docs.github.com/en/rest/actions/variables
        value = read(lambda: get(root + "/actions/variables/" + gate.CLEARANCE_VARIABLE)["value"], "merge-gate clearance unreadable")
        no_shadow(root, get)
        require(gate.refuses_login(repo, get, ref=ref, clearance_text=value, history=gate_history.gate_runs_cover) is None,
                "login predicate refuses: merge-gate-missing")
    login_check()
    ok("login")
    current = read(lambda: get(root + f"/pulls/{number}"), "PR head moved during evaluation")
    require(read(lambda: valid_pr(current) and current["head"]["sha"] == head
                 and current["base"] == pr["base"], "PR head moved during evaluation"), "PR head moved during evaluation")
    newest = deciding_run(root, receipt["gate_sha"], head, get)
    require(newest == run_id, "newest gate run did not succeed")
    successful_job(root, run_id, get)
    ok("head")
    # Close the interval occupied by the final PR/run reads as well.
    login_check()
    if apply:
        # https://docs.github.com/en/rest/pulls/reviews#create-a-review-for-a-pull-request
        message = "approval POST or readback failed"
        result = read(lambda: client.request("POST", root + f"/pulls/{number}/reviews", {
            "commit_id": head, "event": "APPROVE", "body": "sf-approve: gate-verified mechanical bump"}), message)
        require(read(lambda: type(result.get("id")) is int and result.get("state") == "APPROVED" and result.get("commit_id") == head, message), message)
        print(f"APPROVED {number} at {head}", file=out)
    else:
        print(f"DRY-RUN: would approve {number} at {head}", file=out)
    print(BEFORE_MERGE, file=out)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true")
    action.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        return approve(args.repo, args.pr, client=GhClient(), environ=os.environ, apply=args.apply)
    except Refusal as exc:
        print("REFUSED: " + str(exc), file=sys.stderr)
        return 1
    except Exception:
        print("REFUSED: GitHub response unreadable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
