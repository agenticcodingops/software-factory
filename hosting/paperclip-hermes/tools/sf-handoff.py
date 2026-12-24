#!/usr/bin/env python3
"""Apply a ph-deploy handoff manifest to the four ops callers, or move ph-host-monitor; dry-run by default.

Runs outside GitHub Actions with the user's own gh login; never reads, prints or
passes a token. Every check prints `CHECK <id> ok`; the first failure prints
`REFUSED: <reason>: <text>` to stderr, exits 1 and writes nothing.

  python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo OWNER/NAME (--manifest FILE | --run-id ID) [--dry-run | --apply]
  python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo OWNER/NAME --target T [--dry-run | --apply]

https://cli.github.com/manual/gh_api
https://docs.github.com/en/rest/actions/workflow-runs
https://docs.github.com/en/rest/actions/workflow-runs#download-workflow-run-attempt-logs
https://docs.github.com/en/rest/git/blobs
https://docs.github.com/en/rest/git/trees
https://docs.github.com/en/rest/git/commits
https://docs.github.com/en/rest/git/refs
https://docs.github.com/en/rest/git/refs#get-a-reference
https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request
https://docs.github.com/en/rest/pulls/pulls#list-pull-requests
https://git-scm.com/book/en/v2/Git-Internals-Git-Objects (blob and tree object hashing)
"""

import argparse
import base64
import hashlib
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
from sfwf import callers, handoff  # noqa: E402

REPO = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
NAME = r"[a-z0-9][a-z0-9-]{0,30}"
SHA = r"[0-9a-f]{40}"
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+"
BRANCH = r"[A-Za-z0-9._/-]{1,255}"
MARKER = "SF_HANDOFF_MANIFEST="
TEXT = {
    "inside-actions": "sf-handoff.py runs only outside GitHub Actions, with your own gh login",
    "run-unbound": "the run is not one successful ph-deploy run on the default branch with exactly one manifest bound to its workflow SHA",
    "wrong-target": "the target is not exactly one entry in each of the four ops callers at main",
    "tag-sha-mismatch": "the release tag does not resolve to the manifest SHA",
    "caller-set": "the manifest callers are not exactly the four ops caller basenames",
    "caller-path": "a manifest caller is outside the four allow-listed files",
    "path-traversal": "a manifest key or value contains a path traversal or control character",
    "unknown-key": "the manifest has a key outside target, sha, tag and callers",
    "missing-key": "the manifest lacks a required key",
    "invalid-field": "a manifest or argument field fails its strict pattern",
    "manifest-noncanonical": "the manifest is not in canonical form",
    "manifest-mismatch": "the manifest lines differ from the recomputation over main's current head",
    "not-handed-off": "the target's four ops entries are not all at one SHA and tag on main",
    "monitor-line": "ph-host-monitor.yml must have exactly one canonical uses line",
    "github-unreadable": "a GitHub response was unreadable or malformed",
    "pr-mismatch": "an open PR from the branch has a different head",
}


class Refusal(Exception):
    def __init__(self, reason, text=None):
        super().__init__(reason)
        self.reason, self.text = reason, text or TEXT[reason]


def require(condition, reason, text=None):
    if not condition:
        raise Refusal(reason, text)


class GhClient:
    def request(self, method, path, body=None, *, binary=False):
        # Host override and stdin JSON: https://cli.github.com/manual/gh_api
        args = ["gh", "api", "--hostname", "github.com", "--method", method, path.lstrip("/")]
        if body is not None:
            args += ["--input", "-"]
        # Use the user's gh login, never an inherited token or alternate host.
        env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "XDG_CONFIG_HOME", "GH_CONFIG_DIR"}}
        result = subprocess.run(args, input=json.dumps(body).encode() if body is not None else None,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False)
        require(result.returncode == 0, "github-unreadable")
        return result.stdout if binary else json.loads(result.stdout)


def git_hash(kind, data):
    return hashlib.sha1(kind.encode() + b" " + str(len(data)).encode() + b"\0" + data).hexdigest()


def tree_hash(entries):
    """entries: dicts with path, mode, type, sha (one level)."""
    def key(entry):
        return entry["path"].encode() + (b"/" if entry["type"] == "tree" else b"")
    body = b""
    for entry in sorted(entries, key=key):
        body += str(int(entry["mode"])).encode() + b" " + entry["path"].encode() + b"\0" + bytes.fromhex(entry["sha"])
    return git_hash("tree", body)


class Session:
    def __init__(self, repo, client, out):
        require(isinstance(repo, str) and re.fullmatch(REPO, repo) is not None
                and all(part.strip(".") for part in repo.split("/")), "invalid-field")
        self.repo, self.client, self.out = repo, client, out
        self.root = "repos/" + repo

    def get(self, path, *, binary=False):
        try:
            return self.client.request("GET", path, binary=binary)
        except Refusal:
            raise
        except Exception:
            raise Refusal("github-unreadable") from None

    def post(self, path, body):
        try:
            return self.client.request("POST", path, body)
        except Exception:
            raise Refusal("github-unreadable") from None

    def ok(self, name):
        print("CHECK " + name + " ok", file=self.out)

    def default_branch(self):
        value = self.get(self.root)
        branch = value.get("default_branch") if isinstance(value, dict) else None
        require(isinstance(branch, str) and re.fullmatch(BRANCH, branch) is not None, "github-unreadable")
        return branch

    def head(self, default):
        value = self.get(self.root + "/git/ref/heads/" + urllib.parse.quote(default, safe=""))
        sha = value.get("object", {}).get("sha") if isinstance(value, dict) else None
        require(isinstance(sha, str) and re.fullmatch(SHA, sha) is not None, "github-unreadable")
        return sha

    def commit(self, sha):
        value = self.get(self.root + "/git/commits/" + sha)
        try:
            tree, parents = value["tree"]["sha"], [p["sha"] for p in value["parents"]]
            require(re.fullmatch(SHA, tree) is not None and all(re.fullmatch(SHA, p) for p in parents), "github-unreadable")
        except (KeyError, TypeError):
            raise Refusal("github-unreadable") from None
        return tree, parents

    def tree(self, sha):
        value = self.get(self.root + "/git/trees/" + sha)
        try:
            entries = value["tree"]
            require(value.get("truncated") is False and isinstance(entries, list), "github-unreadable")
            for entry in entries:
                require(isinstance(entry["path"], str) and re.fullmatch(SHA, entry["sha"]) is not None
                        and entry["type"] in ("blob", "tree", "commit") and re.fullmatch(r"[0-7]{5,6}", entry["mode"]) is not None,
                        "github-unreadable")
        except (KeyError, TypeError):
            raise Refusal("github-unreadable") from None
        return entries

    def file(self, path, ref):
        value = self.get(self.root + "/contents/" + path + "?ref=" + ref)
        try:
            return base64.b64decode(value["content"], validate=False).decode("ascii")
        except (KeyError, TypeError, ValueError, UnicodeDecodeError):
            raise Refusal("github-unreadable") from None

    def tag_commit(self, source, tag):
        def read():
            ref = self.get("repos/" + source + "/git/ref/tags/" + tag)["object"]
            if ref["type"] == "tag":
                ref = self.get("repos/" + source + "/git/tags/" + ref["sha"])["object"]
            return ref["sha"] if ref["type"] == "commit" else None
        try:
            return read()
        except Exception:
            raise Refusal("tag-sha-mismatch") from None

    def new_tree(self, head_tree, files):
        """Recompute the root tree with the given .github/workflows blobs replaced."""
        root = self.tree(head_tree)
        github = [e for e in root if e["path"] == ".github" and e["type"] == "tree"]
        require(len(github) == 1, "github-unreadable")
        middle = self.tree(github[0]["sha"])
        workflows = [e for e in middle if e["path"] == "workflows" and e["type"] == "tree"]
        require(len(workflows) == 1, "github-unreadable")
        leaves = self.tree(workflows[0]["sha"])
        blobs = {}
        for name, text in files.items():
            matches = [e for e in leaves if e["path"] == name and e["type"] == "blob"]
            require(len(matches) == 1, "github-unreadable")
            blobs[name] = git_hash("blob", text.encode("ascii"))
            matches[0]["sha"] = blobs[name]
        workflows[0]["sha"] = tree_hash(leaves)
        github[0]["sha"] = tree_hash(middle)
        return tree_hash(root), blobs

    def branch_tip(self, branch):
        value = self.get(self.root + "/git/matching-refs/heads/" + branch)
        require(isinstance(value, list), "github-unreadable")
        exact = [ref for ref in value if isinstance(ref, dict) and ref.get("ref") == "refs/heads/" + branch]
        if not exact:
            return None
        sha = exact[0].get("object", {}).get("sha")
        require(isinstance(sha, str) and re.fullmatch(SHA, sha) is not None, "github-unreadable")
        return sha

    def open_prs(self, branch, default):
        owner = self.repo.split("/")[0]
        value = self.get(self.root + "/pulls?state=open&head=" + urllib.parse.quote(owner + ":" + branch, safe="")
                         + "&base=" + urllib.parse.quote(default, safe=""))
        require(isinstance(value, list), "github-unreadable")
        result = []
        for pr in value:
            try:
                number, sha = pr["number"], pr["head"]["sha"]
                require(type(number) is int and number > 0 and re.fullmatch(SHA, sha) is not None, "github-unreadable")
                result.append((number, sha))
            except (KeyError, TypeError):
                raise Refusal("github-unreadable") from None
        return result


def changed_lines_only(old, new, allowed):
    a, b = old.splitlines(keepends=True), new.splitlines(keepends=True)
    if len(a) != len(b):
        return False
    changed = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    return len(changed) <= 1 and all(allowed(b[i]) for i in changed)


def publish(session, *, default, head, branch, files, title, message, body, apply, kind):
    """Branch reuse, idempotence and writes, each preceded by a fresh read (rule 18)."""
    head_tree, _ = session.commit(head)
    expected_tree, blobs = session.new_tree(head_tree, files)
    tip = session.branch_tip(branch)
    if tip is not None:
        tree, parents = session.commit(tip)
        if len(parents) == 1 and parents[0] != head:
            raise Refusal("main-moved", "branch " + branch + " was built on an older main; delete it and re-run "
                          "(this is expected when main has moved)")
        if parents != [head] or tree != expected_tree:
            raise Refusal("foreign-branch", "branch " + branch + " exists and does not reproduce this " + kind + "; delete it "
                          "(this is expected when main has moved)")
        session.ok("branch-reusable")
        prs = session.open_prs(branch, default)
        require(all(sha == tip for _, sha in prs), "pr-mismatch")
        if prs:
            print("PR exists " + str(prs[0][0]), file=session.out)
            return 0
    if not apply:
        print("DRY-RUN: would " + ("open a PR from existing " if tip else "push and open a PR from ") + branch, file=session.out)
        return 0
    if tip is None:
        require(session.head(default) == head and session.branch_tip(branch) is None, "manifest-mismatch")
        for name, text in files.items():
            created = session.post(session.root + "/git/blobs", {"content": text, "encoding": "utf-8"})
            require(created.get("sha") == blobs[name], "github-unreadable")
        tree = session.post(session.root + "/git/trees", {"base_tree": head_tree, "tree": [
            {"path": ".github/workflows/" + name, "mode": "100644", "type": "blob", "sha": blobs[name]} for name in sorted(files)]})
        require(tree.get("sha") == expected_tree, "manifest-mismatch")
        commit = session.post(session.root + "/git/commits", {"message": message, "tree": expected_tree, "parents": [head]})
        sha = commit.get("sha")
        require(isinstance(sha, str) and re.fullmatch(SHA, sha) is not None, "github-unreadable")
        require(session.head(default) == head and session.branch_tip(branch) is None, "manifest-mismatch")
        session.post(session.root + "/git/refs", {"ref": "refs/heads/" + branch, "sha": sha})
        tip = sha
    require(session.branch_tip(branch) == tip and not session.open_prs(branch, default), "pr-mismatch")
    pr = session.post(session.root + "/pulls", {"title": title, "head": branch, "base": default, "body": body})
    number, url = pr.get("number"), pr.get("html_url")
    require(type(number) is int and number > 0 and isinstance(url, str)
            and url == "https://github.com/" + session.repo + "/pull/" + str(number), "github-unreadable")
    print("PR " + str(number) + " " + url, file=session.out)
    return 0


PAIRING = ("Pairing: under last-push approval the account that pushed cannot approve. Either the machine user pushes "
           "this branch with sf-handoff.py and the Owner approves, or the Owner pushes and the machine user approves "
           "through sf-approve.py. An Owner who works alone (rulesets --solo-operator) merges it without an approval. After this merges, start a fresh pull_request event on other open PRs (close and "
           "reopen, or push): a gate re-run keeps the original event's base SHA.")


def manifest_from_run(session, run_id, default):
    run = session.get(session.root + "/actions/runs/" + str(run_id))
    try:
        refs = [entry["path"] for entry in run["referenced_workflows"]]
        bound = [re.fullmatch("(" + REPO + r")/\.github/workflows/ph-deploy\.yml@(" + SHA + ")", ref) for ref in refs]
        bound = [match for match in bound if match]
        attempt = run["run_attempt"]
        require(run["path"] == ".github/workflows/ph-deploy.yml" and run["conclusion"] == "success"
                and run["head_branch"] == default and run["event"] in ("push", "workflow_dispatch")
                and len(bound) == 1 and type(attempt) is int and attempt > 0, "run-unbound")
    except (KeyError, TypeError):
        raise Refusal("run-unbound") from None
    source, sha = bound[0][1], bound[0][2]
    data = session.get(session.root + "/actions/runs/" + str(run_id) + "/attempts/" + str(attempt) + "/logs", binary=True)
    found = set()
    try:
        # Do not extract members; logs and echoed scripts are data, never instructions.
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for member in archive.infolist():
                for line in archive.read(member).decode("utf-8").splitlines():
                    if MARKER not in line:
                        continue
                    text = line.split(MARKER, 1)[1].rstrip()
                    if not text.startswith("{"):
                        continue
                    try:
                        handoff.load(text + "\n")
                    except handoff.ManifestError:
                        continue
                    found.add(text + "\n")
    except (zipfile.BadZipFile, UnicodeDecodeError, OSError, ValueError):
        raise Refusal("run-unbound") from None
    require(len(found) == 1, "run-unbound")
    text = found.pop()
    fields = handoff.load(text)
    require(fields["sha"] == sha and fields["source"] == source, "run-unbound")
    return text.encode("ascii"), fields


def run_handoff(repo, *, manifest_path=None, run_id=None, client, environ, apply=False, out=None):
    out = out or sys.stdout
    require(not environ.get("GITHUB_ACTIONS"), "inside-actions")
    session = Session(repo, client, out)
    default = session.default_branch()
    if manifest_path is not None:
        data = Path(manifest_path).read_bytes()
        try:
            fields = handoff.load(data)
        except handoff.ManifestError as exc:
            raise Refusal(exc.reason) from None
    else:
        require(type(run_id) is int and run_id > 0, "invalid-field")
        try:
            data, fields = manifest_from_run(session, run_id, default)
        except handoff.ManifestError:
            raise Refusal("run-unbound") from None
    session.ok("manifest")
    target, sha, tag, source = fields["target"], fields["sha"], fields["tag"], fields["source"]
    head = session.head(default)
    old = {caller: session.file(".github/workflows/" + caller, head) for caller in callers.CALLERS}
    for caller, text in old.items():
        try:
            entries = [job for job in callers.parse(text, caller, source=source) if job.target == target]
        except ValueError:
            entries = []
        require(len(entries) == 1, "wrong-target")
    session.ok("target")
    require(session.tag_commit(source, tag) == sha, "tag-sha-mismatch")
    session.ok("tag")
    try:
        new = handoff.apply(old, target, sha, tag, source)
        recomputed = handoff.manifest(target, sha, tag, source)
    except handoff.ManifestError as exc:
        raise Refusal(exc.reason if exc.reason in TEXT else "manifest-mismatch") from None
    require(recomputed == data, "manifest-mismatch")
    lines = set(json.loads(data)["callers"].values())
    require(all(changed_lines_only(old[c], new[c], lambda line: line.rstrip("\n") in lines) for c in callers.CALLERS), "manifest-mismatch")
    session.ok("recomputed")
    if new == old:
        print("already handed off: " + target + " callers are at " + tag, file=out)
        return 0
    branch = "sf/ops-ref-" + target + "-" + sha
    body = ("Hand off the ops callers of " + target + " to " + tag + " (" + sha + "), as emitted by ph-deploy.\n\n"
            + PAIRING + "\n\nThe Owner's trust step comes first: authorize the four ops refs at " + sha
            + " with sf-bootstrap.sh trust within the 24 h recovery window.\n")
    return publish(session, default=default, head=head, branch=branch, files=new, apply=apply, kind="handoff",
                   title="chore(ops): hand off " + target + " to " + tag,
                   message="chore(ops): hand off " + target + " ops callers to " + tag, body=body)


def run_monitor(repo, target, *, client, environ, apply=False, out=None):
    out = out or sys.stdout
    require(not environ.get("GITHUB_ACTIONS"), "inside-actions")
    require(isinstance(target, str) and re.fullmatch(NAME, target) is not None, "invalid-field")
    session = Session(repo, client, out)
    default = session.default_branch()
    head = session.head(default)
    monitor = session.file(".github/workflows/ph-host-monitor.yml", head)
    pattern = re.compile(r"^( *)uses: (" + REPO + r")/\.github/workflows/ph-host-monitor\.yml@(" + SHA + r") # (" + TAG + r")$")
    lines = monitor.splitlines(keepends=True)
    matches = [(i, pattern.fullmatch(line.rstrip("\n"))) for i, line in enumerate(lines) if "/.github/workflows/ph-host-monitor.yml@" in line]
    require(len(matches) == 1 and matches[0][1] is not None, "monitor-line")
    index, match = matches[0]
    source = match[2]
    pins = set()
    for caller in callers.CALLERS:
        text = session.file(".github/workflows/" + caller, head)
        try:
            entries = [job for job in callers.parse(text, caller, source=source) if job.target == target]
        except ValueError:
            entries = []
        require(len(entries) == 1, "not-handed-off")
        line = [l for l in text.splitlines()[entries[0].start:entries[0].end] if l.startswith("    uses: ")]
        tag = re.fullmatch(r"    uses: \S+@(" + SHA + ") # (" + TAG + ")", line[0]) if len(line) == 1 else None
        require(tag is not None, "not-handed-off")
        pins.add((tag[1], tag[2]))
    require(len(pins) == 1, "not-handed-off")
    sha, tag = pins.pop()
    session.ok("handed-off")
    require(session.tag_commit(source, tag) == sha, "tag-sha-mismatch")
    session.ok("tag")
    if (match[3], match[4]) == (sha, tag):
        print("ph-host-monitor already at " + tag, file=out)
        return 0
    lines[index] = match[1] + "uses: " + source + "/.github/workflows/ph-host-monitor.yml@" + sha + " # " + tag + "\n"
    new = "".join(lines)
    require(changed_lines_only(monitor, new, lambda line: pattern.fullmatch(line.rstrip("\n")) is not None), "manifest-mismatch")
    session.ok("recomputed")
    branch = "sf/monitor-ref-" + sha
    body = ("Move ph-host-monitor to " + tag + " (" + sha + ") after the ops handoff of " + target + " merged.\n\n" + PAIRING + "\n")
    return publish(session, default=default, head=head, branch=branch, files={"ph-host-monitor.yml": new}, apply=apply,
                   kind="monitor move", title="chore(ops): move ph-host-monitor to " + tag,
                   message="chore(ops): move ph-host-monitor to " + tag, body=body)


def parser():
    value = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    modes = value.add_subparsers(dest="mode", required=True)
    first = modes.add_parser("handoff")
    first.add_argument("--repo", required=True)
    source = first.add_mutually_exclusive_group(required=True)
    source.add_argument("--manifest")
    source.add_argument("--run-id", type=int)
    second = modes.add_parser("monitor")
    second.add_argument("--repo", required=True)
    second.add_argument("--target", required=True)
    for mode in (first, second):
        action = mode.add_mutually_exclusive_group()
        action.add_argument("--apply", action="store_true")
        action.add_argument("--dry-run", action="store_true")
    return value


def main(argv=None, *, client=None, environ=None, out=None):
    args = parser().parse_args(argv)
    client = client or GhClient()
    environ = os.environ if environ is None else environ
    try:
        if args.mode == "handoff":
            return run_handoff(args.repo, manifest_path=args.manifest, run_id=args.run_id, client=client,
                               environ=environ, apply=args.apply, out=out)
        return run_monitor(args.repo, args.target, client=client, environ=environ, apply=args.apply, out=out)
    except Refusal as exc:
        print("REFUSED: " + exc.reason + ": " + exc.text, file=sys.stderr)
        return 1
    except Exception:
        print("REFUSED: github-unreadable: " + TEXT["github-unreadable"], file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
