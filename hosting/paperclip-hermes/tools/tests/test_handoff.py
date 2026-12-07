"""Handoff manifest (sfwf/handoff.py) and PH/tools/sf-handoff.py (brief 7.B).

GitHub is an in-process fake of the git-data, contents, runs and pulls endpoints;
test_pushes_branch_and_opens_pr_with_user_gh runs the real GhClient against a stub
`gh` on PATH that forwards to the same fake over 127.0.0.1.
"""

import ast
import base64
import difflib
from contextlib import redirect_stderr
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse
import zipfile

from test_sfwf_stdlib import TOOLS, ROOT
from test_ref_bump_check import BumpFixture, bump, canonical, plain
from test_sfwf_gate import BASE
from sfwf import callers

# The repository guard test_no_workflow_references_sf_handoff must also run on a base
# without these modules (brief 7: regression guards are green on base and after); every
# other test fails there on the missing names.
try:
    from sfwf import handoff
    spec = importlib.util.spec_from_file_location("sf_handoff", TOOLS / "sf-handoff.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
except (ImportError, FileNotFoundError):
    handoff = tool = None

REPO = "example-org/example-instance"
SOURCE = callers.SOURCE
OLD, NEW, OTHER = "a" * 40, "b" * 40, "c" * 40
DEADLINE = "2026-12-01T12:00:00Z"
README = ROOT / "hosting/paperclip-hermes/bootstrap/README.md"
ADR = ROOT / "docs/adr/0001-azure-deployment.md"


def caller_text(caller, pins):
    """pins: ordered (target, sha, tag) entries of one canonical caller file."""
    text = ""
    for index, (target, sha, tag) in enumerate(pins):
        part = canonical(caller, target=target, sha=sha, tag=tag)
        text += part if index == 0 else part.split("jobs:\n", 1)[1]
    return text


def instance_files(pins=(("demo", OLD, "v0.1.0"), ("other", OLD, "v0.1.0")), monitor=(OLD, "v0.1.0")):
    files = {".github/workflows/" + caller: caller_text(caller, pins) for caller in callers.CALLERS}
    files[".github/workflows/ph-host-monitor.yml"] = plain("ph-host-monitor.yml", *monitor)
    files[".github/workflows/ph-deploy.yml"] = plain("ph-deploy.yml")
    files[".github/CODEOWNERS"] = ".github/** @example-owner\n"
    files["README.md"] = "instance\n"
    return files


def manifest_text(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"


def manifest_value(target="demo", sha=NEW, tag="v0.2.0", source=SOURCE):
    return {"target": target, "sha": sha, "tag": tag,
            "callers": {c: "    uses: " + source + "/.github/workflows/" + c + "@" + sha + " # " + tag for c in callers.CALLERS}}


class FakeGitHub:
    """Git objects hashed as git does, refs, contents, runs, run logs and pulls of one repository."""

    def __init__(self, files, *, tags=None):
        self.blobs, self.trees, self.tree_files, self.commits = {}, {}, {}, {}
        self.refs, self.pulls, self.log = {}, [], []
        self.tags = {"v0.2.0": NEW} if tags is None else tags
        self.runs, self.run_logs = {}, {}
        self.refs["refs/heads/main"] = self.commit(files, [], "initial")

    @property
    def head(self):
        return self.refs["refs/heads/main"]

    def build(self, files):
        nested = {}
        for path, text in files.items():
            node = nested
            parts = path.split("/")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = text

        def tree(node):
            entries = []
            for name, value in node.items():
                if isinstance(value, dict):
                    entries.append({"path": name, "mode": "040000", "type": "tree", "sha": tree(value)})
                else:
                    sha = tool.git_hash("blob", value.encode("ascii"))
                    self.blobs[sha] = value
                    entries.append({"path": name, "mode": "100644", "type": "blob", "sha": sha})
            sha = tool.tree_hash(entries)
            self.trees[sha] = entries
            return sha
        root = tree(nested)
        self.tree_files[root] = dict(files)
        return root

    def commit(self, files, parents, message):
        tree = self.build(files)
        return self.store(tree, parents, message)

    def store(self, tree, parents, message):
        body = "tree " + tree + "\n" + "".join("parent " + p + "\n" for p in parents) + "\n" + message
        sha = tool.git_hash("commit", body.encode())
        self.commits[sha] = {"tree": tree, "parents": list(parents)}
        return sha

    def files_at(self, sha):
        return dict(self.tree_files[self.commits[sha]["tree"]])

    def advance(self, files):
        self.refs["refs/heads/main"] = self.commit(files, [self.head], "advance")

    def merge(self, branch):
        """Fast-forward main to the branch's tree, as a merged PR would."""
        files = self.files_at(self.refs["refs/heads/" + branch])
        self.advance(files)
        for pr in self.pulls:
            if pr["head"]["ref"] == branch:
                pr["state"] = "closed"

    def posts(self):
        return [entry for entry in self.log if entry[0] != "GET"]

    def handle(self, method, path, body=None, binary=False):
        path = path.lstrip("/")
        self.log.append((method, path, body))
        route, _, query = path.partition("?")
        params = urllib.parse.parse_qs(query)
        root = "repos/" + REPO
        if method == "GET":
            if route == root:
                return {"default_branch": "main", "full_name": REPO}
            if route.startswith(root + "/git/ref/heads/"):
                name = "refs/heads/" + urllib.parse.unquote(route[len(root + "/git/ref/heads/"):])
                return {"ref": name, "object": {"type": "commit", "sha": self.refs[name]}}
            if route.startswith(root + "/git/commits/"):
                value = self.commits[route.rsplit("/", 1)[1]]
                return {"tree": {"sha": value["tree"]}, "parents": [{"sha": p} for p in value["parents"]]}
            if route.startswith(root + "/git/trees/"):
                return {"sha": route.rsplit("/", 1)[1], "tree": [dict(e) for e in self.trees[route.rsplit("/", 1)[1]]], "truncated": False}
            if route.startswith(root + "/contents/"):
                text = self.files_at(params["ref"][0])[route[len(root + "/contents/"):]]
                return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}
            if route.startswith(root + "/git/matching-refs/heads/"):
                prefix = "refs/heads/" + route[len(root + "/git/matching-refs/heads/"):]
                return [{"ref": ref, "object": {"sha": sha}} for ref, sha in sorted(self.refs.items()) if ref.startswith(prefix)]
            if route == root + "/pulls":
                head = params["head"][0].split(":", 1)[1]
                return [dict(number=pr["number"], head=dict(pr["head"], sha=self.refs["refs/heads/" + head]))
                        for pr in self.pulls if pr["state"] == "open" and pr["head"]["ref"] == head]
            if route.startswith("repos/" + SOURCE + "/git/ref/tags/"):
                return {"object": {"type": "commit", "sha": self.tags[route.rsplit("/", 1)[1]]}}
            match = re.fullmatch(re.escape(root) + r"/actions/runs/([0-9]+)", route)
            if match:
                return self.runs[int(match[1])]
            match = re.fullmatch(re.escape(root) + r"/actions/runs/([0-9]+)/attempts/([0-9]+)/logs", route)
            if match and binary:
                return self.run_logs[(int(match[1]), int(match[2]))]
        if method == "POST":
            if route == root + "/git/blobs":
                sha = tool.git_hash("blob", body["content"].encode())
                self.blobs[sha] = body["content"]
                return {"sha": sha}
            if route == root + "/git/trees":
                files = dict(self.tree_files[body["base_tree"]])
                for item in body["tree"]:
                    files[item["path"]] = self.blobs[item["sha"]]
                return {"sha": self.build(files)}
            if route == root + "/git/commits":
                return {"sha": self.store(body["tree"], body["parents"], body["message"])}
            if route == root + "/git/refs":
                self.refs[body["ref"]] = body["sha"]
                return {"ref": body["ref"], "object": {"sha": body["sha"]}}
            if route == root + "/pulls":
                number = 40 + len(self.pulls)
                self.pulls.append({"number": number, "state": "open", "head": {"ref": body["head"]}, "title": body["title"]})
                return {"number": number, "html_url": "https://github.com/" + REPO + "/pull/" + str(number)}
        raise LookupError("404 " + method + " " + path)

    def add_run(self, run_id, lines, **fields):
        run = {"id": run_id, "path": ".github/workflows/ph-deploy.yml", "conclusion": "success", "head_branch": "main",
               "event": "workflow_dispatch", "run_attempt": 1,
               "referenced_workflows": [{"path": SOURCE + "/.github/workflows/ph-deploy.yml@" + NEW, "sha": NEW}]}
        run.update(fields)
        self.runs[run_id] = run
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("deploy/9_CLI deploy.txt", "".join("2026-12-01T10:00:00.0000000Z " + line + "\n" for line in lines))
        self.run_logs[(run_id, run["run_attempt"])] = data.getvalue()


class InProcess:
    def __init__(self, fake):
        self.fake = fake

    def request(self, method, path, body=None, *, binary=False):
        return self.fake.handle(method, path, body, binary)


class HandoffToolTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.fake = FakeGitHub(instance_files())

    def manifest_file(self, text=None, name="manifest.json"):
        path = self.directory / name
        path.write_bytes((text if text is not None else handoff.manifest("demo", NEW, "v0.2.0", SOURCE).decode()).encode())
        return str(path)

    def run_tool(self, *argv, environ=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = tool.main(list(argv), client=InProcess(self.fake), environ={} if environ is None else environ, out=out)
        return code, out.getvalue(), err.getvalue()

    def handoff(self, *extra, manifest=None):
        return self.run_tool("handoff", "--repo", REPO, "--manifest", manifest or self.manifest_file(), *extra)

    def assert_refused(self, result, reason):
        code, _, err = result
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("REFUSED: " + reason + ": "), err)
        self.assertEqual(self.fake.posts(), [])

    def branch_files(self, branch):
        return self.fake.files_at(self.fake.refs["refs/heads/" + branch])


class ManifestTests(unittest.TestCase):
    def test_manifest_canonical_and_byte_identical(self):
        first = handoff.manifest("demo", NEW, "v0.2.0", SOURCE)
        second = handoff.manifest(source=SOURCE, tag="v0.2.0", sha=NEW, target="demo")
        self.assertEqual(first, second)
        self.assertEqual(first.decode("ascii"), manifest_text(manifest_value()))
        self.assertTrue(first.endswith(b"}\n"))
        self.assertEqual(handoff.load(first), {"target": "demo", "sha": NEW, "tag": "v0.2.0", "source": SOURCE})
        value = manifest_value()
        respaced = json.dumps(value, sort_keys=True, indent=2) + "\n"
        reordered = json.dumps({"target": value["target"], "tag": value["tag"], "sha": value["sha"], "callers": value["callers"]},
                               separators=(",", ":")) + "\n"
        for name, text in (("respaced", respaced), ("reordered", reordered), ("no-newline", first.decode()[:-1])):
            with self.subTest(variant=name), self.assertRaises(handoff.ManifestError) as caught:
                handoff.load(text)
            self.assertEqual(caught.exception.reason, "manifest-noncanonical")

    def test_apply_changes_only_target_uses_lines(self):
        files = {caller: caller_text(caller, (("demo", OLD, "v0.1.0"), ("other", OLD, "v0.1.0"))) for caller in callers.CALLERS}
        new = handoff.apply(files, "demo", NEW, "v0.2.0", SOURCE)
        pairs = []
        for caller in callers.CALLERS:
            diff = [line for line in difflib.unified_diff(files[caller].splitlines(), new[caller].splitlines(), lineterm="", n=0)
                    if line[:1] in "-+" and not line.startswith(("---", "+++"))]
            self.assertEqual(len(diff), 2, caller)
            self.assertEqual(diff[0], "-    uses: " + SOURCE + "/.github/workflows/" + caller + "@" + OLD + " # v0.1.0")
            self.assertEqual(diff[1], "+" + handoff.uses_line(caller, NEW, "v0.2.0", SOURCE))
            pairs.append(diff)
            other = [job for job in callers.parse(new[caller], caller) if job.target == "other"][0]
            self.assertTrue(other.uses.endswith("@" + OLD))
        self.assertEqual(len(pairs), 4)
        self.assertIn("      delegation_probe: ${{ inputs.delegation_probe == true }}\n", new["ph-backup-verify.yml"])
        self.assertIn("      action: ${{ inputs.action }}\n", new["ph-power.yml"])
        for caller, keep in (("ph-backup-verify.yml", "delegation_probe"), ("ph-power.yml", "      action: ")):
            self.assertEqual([l for l in files[caller].splitlines() if keep in l], [l for l in new[caller].splitlines() if keep in l])


class HandoffGateTestCase(BumpFixture, unittest.TestCase):
    """The merge gate's ref-bump-check verifies the files sf-handoff.py produces."""

    def two_targets(self, sha="a" * 40, tag="v0.1.0"):
        return {caller: caller_text(caller, (("demo", sha, tag), ("other", "a" * 40, "v0.1.0"))) for caller in callers.CALLERS}

    def test_gate_verifies_handoff_result(self):
        old = self.two_targets()
        new = handoff.apply(old, "demo", NEW, "v0.2.0", SOURCE)
        self.reset_files()
        for caller in callers.CALLERS:
            self.add_file(caller, old=old[caller], new=new[caller])
        self.assertEqual(self.reviews, [])
        self.assertEqual(self.verdict().kind, "bump-verified")
        self.ops_check.assert_any_call("demo", "ph-ops.yml", NEW)

    def monitor_move(self, handed_off):
        fake = FakeGitHub(instance_files(pins=(("demo", NEW, "v0.2.0"), ("other", OLD, "v0.1.0"))))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = tool.main(["monitor", "--repo", REPO, "--target", "demo", "--apply"], client=InProcess(fake), environ={}, out=out)
        self.assertEqual(code, 0, err.getvalue())
        new = fake.files_at(fake.refs["refs/heads/sf/monitor-ref-" + NEW])[".github/workflows/ph-host-monitor.yml"]
        for caller in callers.CALLERS:
            text = handoff.apply(self.two_targets(), "demo", NEW, "v0.2.0", SOURCE)[caller] if handed_off else self.two_targets()[caller]
            self.put(BASE, ".github/workflows/" + caller, text)
        self.reset_files()
        self.add_file("ph-host-monitor.yml", old=plain("ph-host-monitor.yml"), new=new)
        return self.verdict()

    def test_monitor_gate_verified_after_handoff_blocked_before(self):
        self.reviews = []
        before = self.monitor_move(handed_off=False)
        self.assertEqual(before.kind, "blocked")
        self.assertIn(bump.MONITOR_REASON, before.reasons)
        self.assertEqual(self.monitor_move(handed_off=True).kind, "bump-verified")


class RefusalTests(HandoffToolTestCase):
    def test_refusals_name_reason(self):
        value = manifest_value()
        extra = manifest_value(); extra["callers"]["ph-plan.yml"] = "    uses: " + SOURCE + "/.github/workflows/ph-plan.yml@" + NEW + " # v0.2.0"
        missing = manifest_value(); missing["callers"].pop("ph-power.yml")
        duplicate = manifest_text(value).replace('"callers":{', '"callers":{"ph-ops.yml":' + json.dumps(value["callers"]["ph-ops.yml"]) + ",", 1)
        dots = manifest_value(); dots["callers"]["../ph-ops.yml"] = dots["callers"].pop("ph-ops.yml")
        absolute = manifest_value(); absolute["callers"]["/ph-ops.yml"] = absolute["callers"].pop("ph-ops.yml")
        unknown = dict(manifest_value(), note="x")
        other_head = manifest_value(); other_head["sha"] = OTHER
        differing = manifest_value(); differing["callers"]["ph-power.yml"] = differing["callers"]["ph-power.yml"].replace("v0.2.0", "v0.1.9")
        cases = (
            ("wrong-target", manifest_text(manifest_value(target="absent")), None),
            ("tag-sha-mismatch", manifest_text(manifest_value(tag="v0.3.0")), None),
            ("caller-path", manifest_text(extra), None),
            ("caller-set", manifest_text(missing), None),
            ("caller-set", duplicate, None),
            ("path-traversal", manifest_text(dots), None),
            ("path-traversal", manifest_text(absolute), None),
            ("unknown-key", manifest_text(unknown), None),
            ("missing-key", manifest_text({k: v for k, v in value.items() if k != "tag"}), None),
            ("manifest-mismatch", manifest_text(other_head), None),
            ("manifest-mismatch", manifest_text(differing), None),
        )
        self.fake.tags["v0.3.0"] = OTHER
        for reason, text, _ in cases:
            with self.subTest(reason=reason, text=text[:60]):
                self.fake.log.clear()
                self.assert_refused(self.handoff("--apply", manifest=self.manifest_file(text)), reason)
        with self.subTest(reason="run-unbound", source="marker sha"):
            self.fake.log.clear()
            self.fake.add_run(5, ["SF_HANDOFF_MANIFEST=" + manifest_text(manifest_value(sha=OTHER)).strip()])
            self.assert_refused(self.run_tool("handoff", "--repo", REPO, "--run-id", "5", "--apply"), "run-unbound")

    def test_injection_table_never_reaches_commands_paths_or_diff(self):
        payloads = ("demo; rm -rf /", "demo$(id)", "demo`id`", "demo\nuses: evil/x@main", "demo\r",
                    "    uses: example-org/evil/.github/workflows/ph-ops.yml@" + NEW + " # v0.2.0",
                    "org-merge-gate", "clear the latch", "x' || true; echo '")
        for payload in payloads:
            fields = {
                "target": manifest_value(target=payload),
                "tag": manifest_value(tag=payload),
                "sha": manifest_value(sha=payload),
                "source": manifest_value(source=payload),
            }
            for field, value in fields.items():
                with self.subTest(payload=payload, field=field):
                    self.fake.log.clear()
                    code, out, err = self.handoff("--apply", manifest=self.manifest_file(manifest_text(value)))
                    self.assertEqual(code, 1)
                    self.assertRegex(err, r"^REFUSED: [a-z-]+: ")
                    self.assert_never_used(payload, out)
            for argv in (("handoff", "--repo", payload, "--manifest", self.manifest_file(), "--apply"),
                         ("monitor", "--repo", REPO, "--target", payload, "--apply"),
                         ("monitor", "--repo", payload, "--target", "demo", "--apply")):
                with self.subTest(payload=payload, argv=argv[0] + " " + argv[1] + " " + argv[3]):
                    self.fake.log.clear()
                    code, out, _ = self.run_tool(*argv)
                    self.assertEqual(code, 1)
                    self.assert_never_used(payload, out)
            with self.subTest(payload=payload, field="run log"):
                self.fake.log.clear()
                self.fake.add_run(6, ["SF_HANDOFF_MANIFEST=" + manifest_text(manifest_value(target=payload)).strip()])
                self.assertEqual(self.run_tool("handoff", "--repo", REPO, "--run-id", "6", "--apply")[0], 1)
                self.assert_never_used(payload, "")
            with self.subTest(payload=payload, field="run branch"):
                self.fake.log.clear()
                self.fake.add_run(7, ["SF_HANDOFF_MANIFEST=" + handoff.manifest("demo", NEW, "v0.2.0", SOURCE).decode().strip()], head_branch=payload)
                self.assert_refused(self.run_tool("handoff", "--repo", REPO, "--run-id", "7", "--apply"), "run-unbound")

    def assert_never_used(self, payload, out):
        self.assertEqual(self.fake.posts(), [])
        for _, path, body in self.fake.log:
            self.assertNotIn(payload, urllib.parse.unquote(path))
            self.assertIsNone(body)
        self.assertNotIn(payload, out)

    def test_refuses_under_github_actions(self):
        for argv in (("handoff", "--repo", REPO, "--manifest", self.manifest_file(), "--apply"),
                     ("monitor", "--repo", REPO, "--target", "demo", "--apply")):
            with self.subTest(mode=argv[0]):
                code, _, err = self.run_tool(*argv, environ={"GITHUB_ACTIONS": "true"})
                self.assertEqual(code, 1)
                self.assertTrue(err.startswith("REFUSED: inside-actions: "))
                self.assertEqual(self.fake.log, [])

    def test_manifest_mismatch_refused(self):
        value = manifest_value()
        value["callers"]["ph-cost-guard.yml"] = value["callers"]["ph-cost-guard.yml"].replace(NEW, OTHER)
        self.assert_refused(self.handoff("--apply", manifest=self.manifest_file(manifest_text(value))), "manifest-mismatch")


class PublishTests(HandoffToolTestCase):
    def test_dry_run_default_makes_no_write(self):
        code, out, err = self.handoff()
        self.assertEqual(code, 0, err)
        self.assertIn("DRY-RUN: would push and open a PR from sf/ops-ref-demo-" + NEW, out)
        self.assertEqual(self.fake.posts(), [])

    def test_pushes_branch_and_opens_pr_in_process(self):
        code, out, err = self.handoff("--apply")
        self.assertEqual(code, 0, err)
        branch = "sf/ops-ref-demo-" + NEW
        posts = self.fake.posts()
        self.assertEqual([p[1].split(REPO + "/", 1)[1] for p in posts],
                         ["git/blobs"] * 4 + ["git/trees", "git/commits", "git/refs", "pulls"])
        self.assertEqual(posts[6][2], {"ref": "refs/heads/" + branch, "sha": self.fake.refs["refs/heads/" + branch]})
        self.assertEqual(posts[7][2]["title"], "chore(ops): hand off demo to v0.2.0")
        self.assertIn("sf-approve.py", posts[7][2]["body"])
        self.assertIn("close and reopen", posts[7][2]["body"])
        self.assertEqual(posts[5][2]["message"], "chore(ops): hand off demo ops callers to v0.2.0")
        self.assertEqual(posts[5][2]["parents"], [self.fake.head])
        self.assertIn("PR 40 https://github.com/" + REPO + "/pull/40", out)
        files = self.branch_files(branch)
        expected = handoff.apply({c: self.fake.files_at(self.fake.head)[".github/workflows/" + c] for c in callers.CALLERS},
                                 "demo", NEW, "v0.2.0", SOURCE)
        for caller in callers.CALLERS:
            self.assertEqual(files[".github/workflows/" + caller], expected[caller])
        unchanged = {path for path in files if path.rsplit("/", 1)[-1] not in callers.CALLERS}
        self.assertEqual({p: files[p] for p in unchanged}, {p: self.fake.files_at(self.fake.head)[p] for p in unchanged})
        self.assertEqual(set(files), set(self.fake.files_at(self.fake.head)))
        self.assertEqual(tool.git_hash("blob", b"hello\n"), "ce013625030ba8dba906f756967f9e9ca394464a")
        self.assertEqual(tool.tree_hash([]), "4b825dc642cb6eb9a060e54bf8d69288fbee4904")

    def test_rerun_reports_existing_pr(self):
        self.assertEqual(self.handoff("--apply")[0], 0)
        before = len(self.fake.posts())
        for extra in ((), ("--apply",)):
            with self.subTest(extra=extra):
                code, out, _ = self.handoff(*extra)
                self.assertEqual(code, 0)
                self.assertIn("PR exists 40", out)
                self.assertEqual(len(self.fake.posts()), before)
        self.fake.merge("sf/ops-ref-demo-" + NEW)
        code, out, _ = self.handoff("--apply")
        self.assertEqual(code, 0)
        self.assertIn("already handed off: demo callers are at v0.2.0", out)
        self.assertEqual(len(self.fake.posts()), before)

    def test_refuses_foreign_branch(self):
        branch = "sf/ops-ref-demo-" + NEW
        files = self.fake.files_at(self.fake.head)
        files["README.md"] = "changed\n"
        self.fake.refs["refs/heads/" + branch] = self.fake.commit(files, [self.fake.head], "foreign")
        code, _, err = self.handoff("--apply")
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("REFUSED: foreign-branch: branch " + branch + " exists and does not reproduce"), err)
        self.assertIn("delete it", err)
        self.assertEqual(self.fake.posts(), [])

    def test_main_moved_refused_with_message(self):
        branch = "sf/ops-ref-demo-" + NEW
        self.assertEqual(self.handoff("--apply")[0], 0)
        self.fake.pulls[0]["state"] = "closed"
        files = self.fake.files_at(self.fake.head)
        files["README.md"] = "moved\n"
        self.fake.advance(files)
        before = len(self.fake.posts())
        code, _, err = self.handoff("--apply")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED: main-moved: branch " + branch, err)
        self.assertIn("delete it and re-run", err)
        self.assertIn("this is expected when main has moved", err)
        self.assertEqual(len(self.fake.posts()), before)
        bodies = json.dumps([entry[2] for entry in self.fake.log])
        self.assertNotIn("force", bodies)
        self.assertNotIn("force", (TOOLS / "sf-handoff.py").read_text().lower())

    def test_run_id_source_binds_attempt_and_marker(self):
        line = "SF_HANDOFF_MANIFEST=" + handoff.manifest("demo", NEW, "v0.2.0", SOURCE).decode().strip()
        echoed = 'print("SF_HANDOFF_MANIFEST=" + manifest.decode().strip())'
        other = "SF_HANDOFF_MANIFEST=" + handoff.manifest("other", NEW, "v0.2.0", SOURCE).decode().strip()
        with self.subTest(case="echoed line beside one valid line"):
            self.fake.add_run(11, [echoed, line, line], run_attempt=2)
            code, out, err = self.run_tool("handoff", "--repo", REPO, "--run-id", "11")
            self.assertEqual(code, 0, err)
            self.assertIn("DRY-RUN", out)
            self.assertIn(("GET", "repos/" + REPO + "/actions/runs/11/attempts/2/logs", None), self.fake.log)
        cases = {
            "two payloads": ([line, other], {}),
            "failed run": ([line], {"conclusion": "failure"}),
            "other workflow": ([line], {"path": ".github/workflows/ph-ops.yml"}),
            "marker sha differs": ([line], {"referenced_workflows": [{"path": SOURCE + "/.github/workflows/ph-deploy.yml@" + OTHER}]}),
            "no marker": ([echoed], {}),
            "feature branch": ([line], {"head_branch": "feature"}),
        }
        for number, (name, (lines, fields)) in enumerate(cases.items(), start=20):
            with self.subTest(case=name):
                self.fake.log.clear()
                self.fake.add_run(number, lines, **fields)
                self.assert_refused(self.run_tool("handoff", "--repo", REPO, "--run-id", str(number), "--apply"), "run-unbound")

    def test_never_reads_issues(self):
        self.fake.add_run(12, ["SF_HANDOFF_MANIFEST=" + handoff.manifest("demo", NEW, "v0.2.0", SOURCE).decode().strip()])
        self.assertEqual(self.run_tool("handoff", "--repo", REPO, "--run-id", "12", "--apply")[0], 0)
        self.assertEqual(self.run_tool("monitor", "--repo", REPO, "--target", "other", "--apply")[0], 1)
        self.assertTrue(self.fake.log)
        for _, path, _ in self.fake.log:
            self.assertNotIn("/issues", path)
            self.assertNotIn("/comments", path)


class MonitorTests(HandoffToolTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeGitHub(instance_files(pins=(("demo", NEW, "v0.2.0"), ("other", OLD, "v0.1.0"))))

    def monitor(self, *extra, target="demo"):
        return self.run_tool("monitor", "--repo", REPO, "--target", target, *extra)

    def test_monitor_changes_exactly_one_line(self):
        code, out, err = self.monitor("--apply")
        self.assertEqual(code, 0, err)
        branch = "sf/monitor-ref-" + NEW
        old = self.fake.files_at(self.fake.head)[".github/workflows/ph-host-monitor.yml"].splitlines()
        new = self.branch_files(branch)[".github/workflows/ph-host-monitor.yml"].splitlines()
        changed = [(a, b) for a, b in zip(old, new) if a != b]
        self.assertEqual(len(old), len(new))
        self.assertEqual(changed, [("    uses: " + SOURCE + "/.github/workflows/ph-host-monitor.yml@" + OLD + " # v0.1.0",
                                    "    uses: " + SOURCE + "/.github/workflows/ph-host-monitor.yml@" + NEW + " # v0.2.0")])
        blobs = [p for p in self.fake.posts() if p[1].endswith("/git/blobs")]
        self.assertEqual(len(blobs), 1)
        pulls = [p for p in self.fake.posts() if p[1].endswith("/pulls")]
        self.assertEqual(pulls[0][2]["title"], "chore(ops): move ph-host-monitor to v0.2.0")
        self.assertEqual({k: v for k, v in self.branch_files(branch).items() if not k.endswith("ph-host-monitor.yml")},
                         {k: v for k, v in self.fake.files_at(self.fake.head).items() if not k.endswith("ph-host-monitor.yml")})

    def test_monitor_idempotent(self):
        self.assertEqual(self.monitor("--apply")[0], 0)
        before = len(self.fake.posts())
        code, out, _ = self.monitor("--apply")
        self.assertEqual(code, 0)
        self.assertIn("PR exists 40", out)
        self.fake.merge("sf/monitor-ref-" + NEW)
        code, out, _ = self.monitor("--apply")
        self.assertEqual(code, 0)
        self.assertIn("ph-host-monitor already at v0.2.0", out)
        self.assertEqual(len(self.fake.posts()), before)

    def test_monitor_refuses_under_github_actions(self):
        code, _, err = self.run_tool("monitor", "--repo", REPO, "--target", "demo", "--apply", environ={"GITHUB_ACTIONS": "true"})
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("REFUSED: inside-actions: "))
        self.assertEqual(self.fake.log, [])

    def test_monitor_refuses_unhanded_target(self):
        with self.subTest(case="target absent"):
            self.assert_refused(self.monitor("--apply", target="absent"), "not-handed-off")
        with self.subTest(case="entries at two SHAs"):
            files = self.fake.files_at(self.fake.head)
            files[".github/workflows/ph-power.yml"] = caller_text("ph-power.yml", (("demo", OLD, "v0.1.0"), ("other", OLD, "v0.1.0")))
            self.fake.advance(files)
            self.fake.log.clear()
            self.assert_refused(self.monitor("--apply"), "not-handed-off")


class StubGhTestCase(HandoffToolTestCase):
    """The real GhClient against a stub gh that forwards to the fake on 127.0.0.1."""

    def setUp(self):
        super().setUp()
        self.calls, self.peers = [], []
        fake, calls, peers = self.fake, self.calls, self.peers

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                peers.append(self.client_address[0])
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(request)
                argv = request["argv"]
                method, path = argv[argv.index("--method") + 1], argv[5]
                body = json.loads(request["stdin"]) if request["stdin"] else None
                try:
                    value = fake.handle(method, path, body, binary=path.endswith("/logs"))
                    data, status = (value if isinstance(value, bytes) else json.dumps(value).encode()), 200
                except LookupError:
                    data, status = b"{}", 404
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        home = self.directory / "home"
        home.mkdir()
        (home / "port").write_text(str(self.server.server_address[1]))
        stub = self.directory / "bin"
        stub.mkdir()
        (stub / "gh").write_text("#!" + sys.executable + " -I\n" + STUB_GH)
        (stub / "gh").chmod(0o755)
        patch = mock.patch.dict(os.environ, {"HOME": str(home), "PATH": str(stub) + os.pathsep + os.environ.get("PATH", ""),
                                             "GH_TOKEN": "fixture-token", "GITHUB_TOKEN": "fixture-token", "GH_HOST": "example.invalid"})
        patch.start()
        self.addCleanup(patch.stop)

    def test_pushes_branch_and_opens_pr_with_user_gh(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = tool.main(["handoff", "--repo", REPO, "--manifest", self.manifest_file()], environ={}, out=out)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("DRY-RUN", out.getvalue())
        self.assertEqual(self.fake.posts(), [])
        with redirect_stderr(err):
            code = tool.main(["handoff", "--repo", REPO, "--manifest", self.manifest_file(), "--apply"], environ={}, out=out)
        self.assertEqual(code, 0, err.getvalue())
        self.assertTrue(self.calls)
        for call in self.calls:
            self.assertEqual(call["argv"][:4], ["api", "--hostname", "github.com", "--method"])
            self.assertIn(call["argv"][4], ("GET", "POST"))
            self.assertEqual(call["argv"][6:], ["--input", "-"] if call["argv"][4] == "POST" else [])
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_ENTERPRISE_TOKEN"):
                self.assertNotIn(name, call["env"])
        refs = [p for p in self.fake.posts() if p[1].endswith("/git/refs")]
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0][2]["ref"], "refs/heads/sf/ops-ref-demo-" + NEW)
        self.assertEqual(len([p for p in self.fake.posts() if p[1].endswith("/pulls")]), 1)
        self.assertEqual(set(self.peers), {"127.0.0.1"})


STUB_GH = '''import json, os, sys, urllib.request
home = os.environ["HOME"]
with open(os.path.join(home, "port")) as stream:
    port = stream.read().strip()
data = sys.stdin.buffer.read() if "--input" in sys.argv else b""
request = json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ), "stdin": data.decode()}).encode()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    response = opener.open(urllib.request.Request("http://127.0.0.1:" + port + "/", data=request), timeout=30)
except Exception:
    sys.exit(1)
sys.stdout.buffer.write(response.read())
'''


class RepositoryTests(unittest.TestCase):
    def test_no_workflow_references_sf_handoff(self):
        roots = [ROOT / ".github/workflows", ROOT / "hosting/paperclip-hermes/workflows", ROOT / "templates"]
        checked = 0
        for root in roots:
            for path in sorted(p for p in root.rglob("*") if p.is_file()):
                checked += 1
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertNotIn("sf-handoff", path.read_text(errors="replace"))
        self.assertGreater(checked, 10)

    def test_sf_handoff_is_stdlib(self):
        tree = ast.parse((TOOLS / "sf-handoff.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)) and not getattr(node, "level", 0):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
                for name in names:
                    with self.subTest(module=name):
                        self.assertIn(name.split(".")[0], sys.stdlib_module_names | {"sfwf"})

    def test_doc_command_examples_parse(self):
        manifest = handoff.manifest("demo", NEW, "v0.2.0", SOURCE)
        sources = {"bootstrap README": README.read_text(), "ADR": ADR.read_text(),
                   "alert text": handoff.summary(manifest, DEADLINE, repo=REPO, run_id=5),
                   "rollback alert text": handoff.summary(manifest, DEADLINE, repo=REPO, run_id=None)}
        substitutions = (("OWNER/NAME", REPO), ("<owner>/<name>", REPO), ("<repo>", REPO), ("RUN_ID", "5"), ("<run-id>", "5"),
                         ("<target>", "demo"), ("<t>", "demo"), ("FILE", "manifest.json"))
        found = {}
        for name, text in sources.items():
            commands = re.findall(r"sf-handoff\.py ((?:handoff|monitor) [^`\n]*)", text)
            found[name] = commands
            for command in commands:
                for old, new in substitutions:
                    command = command.replace(old, new)
                command = re.sub(r"--run-id ID\b", "--run-id 5", command)
                command = re.sub(r"--target T\b", "--target demo", command)
                command = command.replace("[--apply]", "--apply").replace("[--dry-run | --apply]", "--apply")
                with self.subTest(source=name, command=command):
                    self.assertNotRegex(command, r"[\[\]<>|]")
                    args = tool.parser().parse_args(shlex.split(command))
                    self.assertIn(args.mode, ("handoff", "monitor"))
                    self.assertEqual(args.repo, REPO)
        for name in sources:
            with self.subTest(source=name):
                self.assertTrue([c for c in found[name] if c.startswith("handoff --repo")], name)
                self.assertTrue([c for c in found[name] if c.startswith("monitor --repo") and "--target" in c], name)

    def test_finalize_handoff_documented(self):
        text = README.read_text()
        self.assertIn("finalize_handoff=true", text)
        section = text.split("## Deploy handoff", 1)[1].split("\n## ", 1)[0]
        self.assertIn("finalize_handoff=true", section)
        self.assertIn("P-E", section)
        self.assertIn("close and reopen", section)
        self.assertIn("sf-approve.py", section)


if __name__ == "__main__":
    unittest.main()
