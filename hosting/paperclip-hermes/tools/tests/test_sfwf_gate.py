"""Local REST evidence for the required workflow and append-only clearance latch."""

import ast
import base64
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock
import urllib.parse

from test_sfwf_config import FakeAPITestCase
from test_sfwf_stdlib import TOOLS
from sfwf import callers, claims, context, gate
import gate_history

INSTANCE = "example-org/example-instance"
BASE, HEAD, ANCHOR, PIN, COMMIT = (char * 40 for char in "b9dce")

HISTORY_ROOT = "/repos/" + INSTANCE


class GateHistoryIntervalTests(unittest.TestCase):
    def setUp(self):
        self.interval = [dict(sha=f"{number:040x}") for number in range(1, 101)] + [dict(sha=BASE)]
        self.old = [dict(sha=f"{number:040x}") for number in range(10000, 20101)]
        self.old_shas = {entry["sha"] for entry in self.old}
        self.calls = []
        self.change = lambda page: page

    def get(self, path):
        self.calls.append(path)
        parsed = urllib.parse.urlsplit(path)
        query = urllib.parse.parse_qs(parsed.query)
        page = int(query.get("page", ["1"])[0])
        offset = (page - 1) * 100
        if parsed.path == HISTORY_ROOT:
            return dict(default_branch="main")
        if parsed.path.startswith(HISTORY_ROOT + "/compare/"):
            head = parsed.path.rsplit("...", 1)[1]
            if head in self.old_shas:
                return dict(status="behind")
            return self.change(dict(status="ahead", ahead_by=len(self.interval), behind_by=0,
                merge_base_commit=dict(sha=ANCHOR), commits=self.interval[offset:offset + 100]))
        if parsed.path == HISTORY_ROOT + "/commits":
            # The old path traversal has more than PAGE_CAP pages of cleared history.
            return self.old[offset:offset + 100]
        if parsed.path.startswith(HISTORY_ROOT + "/commits/"):
            return dict(files=[dict(filename="docs/readme.md")])
        raise AssertionError(path)

    def cover(self, ref=BASE):
        return gate_history.gate_runs_cover(INSTANCE, ANCHOR, ref, PIN, self.get)

    def test_fresh_clearance_ignores_more_than_page_cap_old_history(self):
        self.assertGreater(len(self.old), gate.PAGE_CAP * 100)
        self.assertTrue(self.cover(ref=ANCHOR))
        self.assertLessEqual(len(self.calls), 1)

    def test_small_interval_ignores_long_pre_anchor_history(self):
        self.interval = self.interval[-1:]
        self.assertTrue(self.cover())
        self.assertLessEqual(len(self.calls), 4)
        self.assertFalse(any("/commits?" in path for path in self.calls))

    def test_unreachable_anchor_refuses(self):
        # Refusal is decided by the anchor comparison alone, never by walking prehistory.
        for status in ("behind", "diverged", "identical"):
            with self.subTest(status=status):
                self.calls.clear()
                self.change = lambda page: dict(page, status=status)
                self.assertFalse(self.cover())
                self.assertLessEqual(len(self.calls), 2)
        self.calls.clear()
        self.change = lambda page: dict(page, merge_base_commit=dict(sha=PIN))
        self.assertFalse(self.cover())
        self.assertLessEqual(len(self.calls), 2)
        with mock.patch.object(self, "get", side_effect=ValueError("missing anchor")):
            self.assertFalse(self.cover())

    def test_post_anchor_interval_over_cap_refuses(self):
        self.interval = [dict(sha=f"{number:040x}") for number in range(1, 202)]
        with mock.patch.object(gate, "PAGE_CAP", 2):
            self.assertFalse(self.cover())
        self.assertLessEqual(len(self.calls), 3)

    def test_complete_interval_at_cap_passes(self):
        with mock.patch.object(gate, "PAGE_CAP", 2):
            self.assertTrue(self.cover())
        comparisons = [path for path in self.calls if "/compare/" in path]
        self.assertEqual(len(comparisons), 2)
        self.assertIn("page=2", comparisons[-1])

    def test_full_last_page_at_cap_passes(self):
        self.interval = [dict(sha=f"{number:040x}") for number in range(1, 200)] + [dict(sha=BASE)]
        with mock.patch.object(gate, "PAGE_CAP", 2):
            self.assertTrue(self.cover())
        self.assertEqual(len([path for path in self.calls if "/compare/" in path]), 2)

    def test_interval_missing_ref_refuses(self):
        self.interval[-1] = dict(sha=PIN)
        self.assertFalse(self.cover())

    def test_invalid_comparison_body_refuses(self):
        for body in (None, [], {}, dict(status="ahead")):
            with self.subTest(body=body):
                self.change = lambda page: body
                self.assertFalse(self.cover())

    def test_malformed_or_incomplete_interval_refuses(self):
        for changes in (dict(commits=None), dict(commits={}), dict(commits=[{}]),
                        dict(commits=[dict(sha="bad")]), dict(commits=[None]), dict(commits=[dict(sha=ANCHOR)]),
                        dict(commits=self.interval[:1] * 100), dict(commits=[]),
                        dict(commits=self.interval), dict(ahead_by=True), dict(ahead_by=-1),
                        dict(ahead_by=0), dict(behind_by=1), dict(merge_base_commit={})):
            with self.subTest(changes=changes):
                self.change = lambda page: dict(page, **changes)
                self.assertFalse(self.cover())

    def test_later_page_must_match_interval_metadata(self):
        def change(page):
            if len(page["commits"]) < 100:
                return dict(page, ahead_by=102)
            return page
        self.change = change
        self.assertFalse(self.cover())

    def test_invalid_shas_refuse_without_requests(self):
        for anchor, ref, pin in (("bad", BASE, PIN), (ANCHOR, "bad", PIN), (ANCHOR, ANCHOR, "bad")):
            with self.subTest(anchor=anchor, ref=ref, pin=pin):
                self.assertFalse(gate_history.gate_runs_cover(INSTANCE, anchor, ref, pin, self.get))
        self.assertEqual(self.calls, [])


class GateFixture(FakeAPITestCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.event = dict(number=7, repository=dict(default_branch="main"), pull_request={
            "head": {"sha": HEAD}, "base": {"ref": "main", "sha": BASE}})
        self.event_path = self.directory / "event"
        self.write_event()
        self.receipt = dict(gate_sha=PIN, source_repository_id=23, rulesets={"org-merge-gate": 42})
        self.rules = [dict(type="workflows", ruleset_source_type="Organization", ruleset_source="example-org", ruleset_id=42,
            parameters={"workflows": [dict(path=gate.GATE_PATH, repository_id=23, sha=PIN)]})]
        self.files, self.blobs, self.modes = {}, {}, {}
        self.statuses, self.overrides, self.commits = {}, {}, {}
        self.history_interval = None
        self.commit_files = [{"filename": ".github/workflows/ph-ops.yml", "status": "modified"}]
        self.associated = [dict(merged_at="2026-01-01T00:00:00Z", base={"ref": "main"}, merge_commit_sha=COMMIT, head={"sha": HEAD})]
        self.runs = [dict(id=9, head_sha=HEAD, event="pull_request", conclusion="success",
            referenced_workflows=[dict(path=f"{callers.SOURCE}/{gate.GATE_PATH}@{PIN}")])]
        self.jobs = [dict(name="gate", conclusion="success")]
        self.source_name = callers.SOURCE
        self.post_code = 201
        self.put(BASE, ".github/CODEOWNERS", ".github/** @owner\nconfig/** @owner\n" + gate.CARVE_OUT_LINE + "\n")
        self.put(BASE, "config/receipts/rulesets.json", json.dumps(self.receipt))
        self.respond = self.serve
        patch = mock.patch.dict(os.environ, GITHUB_EVENT_PATH=str(self.event_path), GITHUB_EVENT_NAME="pull_request",
            GITHUB_SHA="f" * 40, GITHUB_REF="refs/pull/7/merge", SF_WORKFLOW="sf-merge-gate.yml", SF_JOB_KIND="hostless",
            SF_IDENTITIES="plan", GITHUB_RUN_ID="9", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="gate",
            GITHUB_SERVER_URL="https://github.com", GITHUB_OUTPUT=str(self.directory / "output"),
            GITHUB_ENV=str(self.directory / "env"), SF_GATE_CLEARANCE=self.clearance(), SF_GATE_SHA=PIN,
            SF_JOB_CONTEXT=json.dumps(self.job_context()))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(gate, "HISTORY", gate_history.gate_runs_cover)
        patch.start()
        self.addCleanup(patch.stop)

    def write_event(self):
        self.event_path.write_text(json.dumps(self.event))

    def job_context(self):
        return dict(workflow_repository=callers.SOURCE, workflow_sha=PIN, workflow_file_path=gate.GATE_PATH,
            workflow_ref=callers.SOURCE + "/" + gate.GATE_PATH + "@refs/pull/7/merge")

    def clearance(self, *, mode="carve-out", anchor=ANCHOR, ruleset_id=42, gate_sha=PIN):
        return gate.format_clearance(mode=mode, anchor=anchor, ruleset_id=ruleset_id if mode == "carve-out" else None,
            gate_sha=gate_sha if mode == "carve-out" else None, cleared_at="2026-01-01T00:00:00Z")

    def put(self, sha, path, text, mode="100644"):
        data = text.encode() if isinstance(text, str) else text
        digest = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        self.files.setdefault(sha, {})[path] = digest
        self.blobs[digest] = data
        self.modes[(sha, path)] = mode

    def serve(self, method, path, body):
        parsed = urllib.parse.urlsplit(path)
        route, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if path in self.overrides or route in self.overrides:
            return self.overrides.get(path, self.overrides.get(route))
        def page(values):
            offset = (int(query.get("page", ["1"])[0]) - 1) * 100
            return values[offset:offset + 100]
        root = "/repos/" + INSTANCE
        if method == "POST" and route.startswith(root + "/statuses/"):
            if self.post_code == 201:
                self.statuses.setdefault(route.rsplit("/", 1)[1], []).append(body)
            return self.post_code, {}
        if method != "GET":
            return 405, {}
        if route == root:
            return 200, dict(default_branch="main")
        if route == "/repositories/23":
            return 200, dict(full_name=self.source_name)
        if "/rules/branches/" in route:
            return 200, page(self.rules)
        if "/git/trees/" in route:
            sha = route.rsplit("/", 1)[1]
            return 200, dict(truncated=False, tree=[dict(path=p, mode=self.modes[(sha, p)], type="blob", sha=s)
                for p, s in self.files.get(sha, {}).items()])
        if "/git/blobs/" in route:
            data = self.blobs.get(route.rsplit("/", 1)[1])
            return (404, {}) if data is None else (200, dict(encoding="base64", content=base64.b64encode(data).decode()))
        if "/contents/" in route:
            name = route.split("/contents/", 1)[1]
            digest = self.files.get(query.get("ref", [""])[0], {}).get(name)
            return (404, {}) if digest is None else (200, json.loads(self.blobs[digest]))
        if route.endswith("/statuses"):
            return 200, page(self.statuses.get(route.split("/commits/", 1)[1].split("/")[0], []))
        if route == root + "/compare/main..." + BASE:
            return 200, dict(status="behind", merge_base_commit={"sha": BASE})
        if "/compare/" in route:
            if query:
                comparison_anchor, comparison_ref = route.rsplit("/", 1)[1].split("...")
                interval = self.history_interval
                if interval is None:
                    interval = []
                    for entries in self.commits.values():
                        for entry in entries:
                            sha = entry["sha"]
                            status = self.overrides.get(root + f"/compare/{comparison_anchor}...{sha}",
                                (200, dict(status="ahead")))[1]["status"]
                            if status == "diverged":
                                return 200, dict(status=status)
                            if sha != comparison_anchor and status == "ahead":
                                interval.append(entry)
                    interval.append(dict(sha=comparison_ref))
                return 200, dict(status="ahead", ahead_by=len(interval), behind_by=0,
                    merge_base_commit=dict(sha=comparison_anchor), commits=page(interval))
            return 200, dict(status="ahead", merge_base_commit={"sha": ANCHOR})
        if route == root + "/commits":
            return 200, page(self.commits.get(query["path"][0], []))
        if route.endswith("/pulls"):
            return 200, page(self.associated)
        if route.startswith(root + "/commits/"):
            sha = route.rsplit("/", 1)[1]
            files = self.commit_files if sha == COMMIT else [dict(filename=path)
                for path, entries in self.commits.items() if any(entry["sha"] == sha for entry in entries)]
            return 200, dict(files=page(files))
        if route == root + "/actions/runs":
            return 200, dict(workflow_runs=page(self.runs))
        if route.endswith("/jobs"):
            return 200, dict(jobs=page(self.jobs))
        return 404, {}

    def is_latched(self, clearance=None, history=gate_history.gate_runs_cover):
        return gate.latched(INSTANCE, clearance or self.clearance(), self.receipt, gate.rest_get, ref=BASE, history=history)

    def step(self, run, **extra):
        for name in ("output", "env"):
            (self.directory / name).write_text("")
        env = dict(os.environ, **extra)
        result = subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True)
        return result, (self.directory / "output").read_text(), (self.directory / "env").read_text()


class GateTests(GateFixture):
    def test_self_sha_is_rules_readback_sha(self):
        self.assertEqual(gate.self_sha(INSTANCE, "main", gate.rest_get), PIN)
        for variant in ("name", "duplicate", "ref", "sha", "id", "repository-rule"):
            with self.subTest(variant=variant):
                rules, source = copy.deepcopy(self.rules), self.source_name
                if variant == "name":
                    self.source_name = INSTANCE
                elif variant == "duplicate":
                    self.rules *= 2
                elif variant == "repository-rule":
                    self.rules[0]["ruleset_source_type"] = "Repository"
                else:
                    self.rules[0]["parameters"]["workflows"][0][{"ref": "ref", "sha": "sha", "id": "repository_id"}[variant]] = {"ref": "main", "sha": "x", "id": True}[variant]
                with self.assertRaises((gate.GateError, ValueError)):
                    gate.self_sha(INSTANCE, "main", gate.rest_get)
                self.rules, self.source_name = rules, source

    def test_context_or_claim_naming_source_with_other_sha_blocks(self):
        value = dict(job_workflow_ref=f"{callers.SOURCE}/{gate.GATE_PATH}@refs/heads/main", job_workflow_sha=PIN)
        with mock.patch.object(claims, "request_token", return_value="fixture"), mock.patch.object(claims, "decode", return_value=value):
            for variant in ("good", "context", "claim", "other"):
                with self.subTest(variant=variant):
                    job, claim = self.job_context(), dict(value)
                    if variant == "context":
                        job["workflow_sha"] = HEAD
                    if variant == "claim":
                        value["job_workflow_sha"] = HEAD
                    if variant == "other":
                        value["job_workflow_ref"] = INSTANCE + "/" + gate.GATE_PATH + "@main"
                        value["job_workflow_sha"] = HEAD
                    with mock.patch.dict(os.environ, SF_JOB_CONTEXT=json.dumps(job)), redirect_stdout(io.StringIO()) as output:
                        if variant in ("context", "claim"):
                            with self.assertRaises(gate.GateError):
                                gate.verify_self()
                        else:
                            gate.verify_self()
                            line = output.getvalue().strip()
                            self.assertTrue(line.startswith("SF_GATE_SELF="))
                            self.assertEqual(json.loads(line.split("=", 1)[1])["self_sha"], PIN)
                    value.clear(); value.update(claim)

    def test_rule_active(self):
        self.assertTrue(gate.rule_active(INSTANCE, self.receipt, gate.rest_get))
        for variant in ("missing", "ruleset", "receipt", "sha", "repository", "error", "raising"):
            with self.subTest(variant=variant):
                receipt, rules = copy.deepcopy(self.receipt), copy.deepcopy(self.rules)
                get = gate.rest_get
                if variant == "missing": self.rules = []
                if variant == "ruleset": self.receipt["rulesets"]["org-merge-gate"] = 43
                if variant == "receipt": self.receipt.pop("rulesets")
                if variant == "sha": self.receipt["gate_sha"] = HEAD
                if variant == "repository": self.receipt["source_repository_id"] = 24
                if variant == "error": self.overrides["/repos/" + INSTANCE] = (500, {})
                if variant == "raising": get = mock.Mock(side_effect=RuntimeError("fixture"))
                self.assertFalse(gate.rule_active(INSTANCE, self.receipt, get))
                self.receipt, self.rules = receipt, rules
                self.overrides.clear()

    def test_receipt_keyed_by_ruleset_name_rejected(self):
        for changes in ({"rulesets": {"software-factory-instance-merge-gate": 42}}, {"rulesets": {"unknown": 1}},
                        {"rulesets": {"org-merge-gate": True}}, {"rulesets": {"org-merge-gate": 0}},
                        {"rulesets": {"org-merge-gate": -1}}, {"source_repository_id": True}, {"extra": 1}):
            with self.subTest(changes=changes), self.assertRaises(gate.GateError):
                gate.load_receipt(dict(self.receipt, **changes))

    def test_solo_operator_receipt(self):
        alone = dict(self.receipt, rulesets={"instance-repo": 7})
        self.assertEqual(gate.load_receipt(dict(alone, solo_operator=1))["solo_operator"], 1)
        for value in (True, False, None, 0, -1, "1"):
            with self.subTest(value=value), self.assertRaises(gate.GateError):
                gate.load_receipt(dict(alone, solo_operator=value))
        for rulesets in ({"instance-repo": 7, "org-merge-gate": 42}, {"org-merge-gate": 42}, {}):
            with self.subTest(rulesets=rulesets), self.assertRaises(gate.GateError):
                gate.load_receipt(dict(self.receipt, rulesets=rulesets, solo_operator=1))
        with self.assertRaises(gate.GateError):
            gate.load_receipt({k: v for k, v in dict(alone, solo_operator=1).items() if k != "rulesets"})

    def test_classify(self):
        for suffix in ("refs/pull/7/merge", "refs/heads/main"):
            job = dict(self.job_context(), workflow_repository=INSTANCE, workflow_ref=INSTANCE + "/" + gate.GATE_PATH + "@" + suffix)
            with self.subTest(suffix=suffix):
                self.rules = []
                result, output, _ = self.step(gate.CLASSIFY_RUN, SF_JOB_CONTEXT=json.dumps(job))
                self.assertEqual((result.returncode, output), (0, "kind=source\n"), result.stderr)
                self.rules = [dict(type="workflows", parameters={"workflows": [dict(path=gate.GATE_PATH)]})]
                self.assertEqual(self.step(gate.CLASSIFY_RUN, SF_JOB_CONTEXT=json.dumps(job))[1], "kind=instance\n")
        self.rules = []
        valid = dict(self.job_context(), workflow_repository=INSTANCE)
        with self.subTest(source_base="feature/slash"):
            self.event["pull_request"]["base"]["ref"] = "feature/slash"
            self.write_event()
            result, output, _ = self.step(gate.CLASSIFY_RUN, SF_JOB_CONTEXT=json.dumps(valid))
            self.assertEqual((result.returncode, output), (0, "kind=source\n"))
            self.assertTrue(any("/rules/branches/feature%2Fslash?" in path for _, path, _, _ in self.calls))
            self.event["pull_request"]["base"]["ref"] = "main"
            self.write_event()
        variants = ["", "broken", "null", "[]", "{}", json.dumps(self.job_context())]
        variants += [json.dumps({key: value for key, value in valid.items() if key != missing}) for missing in valid]
        for value in variants:
            with self.subTest(value=value):
                result, output, _ = self.step(gate.CLASSIFY_RUN, SF_JOB_CONTEXT=value)
                self.assertEqual((result.returncode, output), (0, "kind=instance\n"))
        route = "/repos/" + INSTANCE + "/rules/branches/main"
        for response in ((403, {}), (404, {}), (500, {}), (200, b"bad json"), (200, [dict(type="other")] * 100)):
            with self.subTest(response=response[0:1]):
                self.overrides[route] = response
                result, output, _ = self.step(gate.CLASSIFY_RUN, SF_JOB_CONTEXT=json.dumps(valid))
                self.assertEqual((result.returncode, output), (0, "kind=instance\n"))
        self.overrides.clear()
        env = dict(os.environ); env.pop("SF_JOB_CONTEXT")
        result = subprocess.run(["bash", "-c", gate.CLASSIFY_RUN], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("SF_JOB_CONTEXT=", result.stdout)

    def test_gate_self_step(self):
        clearance = "first\nSF_INJECT=not-an-env-record\nlast"
        result, output, persisted = self.step(gate.GATE_SELF_RUN, SF_GATE_CLEARANCE=clearance)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, f"repo={callers.SOURCE}\nsha={PIN}\n")
        first, *lines = persisted.splitlines()
        self.assertEqual(first, "SF_GATE_SHA=" + PIN)
        delimiter = lines[1].split("<<")[1]
        self.assertEqual(lines[2:-1], clearance.splitlines())
        self.assertEqual(lines[-1], delimiter)
        _, _, second = self.step(gate.GATE_SELF_RUN, SF_GATE_CLEARANCE=clearance)
        self.assertNotEqual(second.splitlines()[2], lines[1])
        for variant in ("missing", "duplicate", "name", "branch"):
            with self.subTest(variant=variant):
                saved = copy.deepcopy(self.rules)
                if variant == "missing": self.rules = []
                if variant == "duplicate": self.rules *= 2
                if variant == "name": self.source_name = INSTANCE
                if variant == "branch":
                    self.event["pull_request"]["base"]["ref"] = "other"; self.write_event()
                self.assertNotEqual(self.step(gate.GATE_SELF_RUN)[0].returncode, 0)
                self.rules, self.source_name = saved, callers.SOURCE

    def test_classify_output_failure_fails_workflow(self):
        for source in (False, True):
            with self.subTest(source=source):
                if source: self.rules = []
                job = dict(self.job_context(), workflow_repository=INSTANCE)
                result, _, _ = self.step(gate.CLASSIFY_RUN, SF_JOB_CONTEXT=json.dumps(job),
                    GITHUB_OUTPUT=str(self.directory))
                self.assertNotEqual(result.returncode, 0)

    def test_clearance_parse(self):
        text = self.clearance()
        self.assertEqual(gate.parse_clearance(text)["anchor"], ANCHOR)
        good = json.loads(text)
        variants = [None, "", "bad", "{}", json.dumps(good), json.dumps(dict(reversed(list(good.items()))), separators=(",", ":"))]
        for changes in ({"extra": 1}, {"v": True}, {"ruleset_id": True}, {"mode": "bad"}, {"ruleset_id": None},
                        {"anchor": "abc"}, {"gate_sha": "A" * 40}, {"cleared_at": "2026-02-30T00:00:00Z"},
                        {"cleared_at": "2026-01-01"}, {"mode": "operator-only"}):
            variants.append(json.dumps(dict(good, **changes), separators=(",", ":")))
        for value in variants:
            with self.subTest(value=value): self.assertIsNone(gate.parse_clearance(value))
        self.assertIsNotNone(gate.parse_clearance(self.clearance(mode="operator-only")))
        for changes in ({"anchor": "bad"}, {"anchor": object()}, {"mode": object()}, {"ruleset_id": True}):
            with self.subTest(changes=changes), self.assertRaises(gate.GateError):
                self.clearance(**changes)

    def test_latch_survives_rule_restore(self):
        rules = copy.deepcopy(self.rules)
        self.rules = []
        self.assertTrue(gate.window_open(INSTANCE, gate.rest_get, ref=BASE))
        self.assertTrue(gate.mark_latched(INSTANCE, self.clearance(), "https://example.test/run", lambda p, b: context.github(p, "POST", b)))
        self.rules = rules
        for issue_state in ("closed", "deleted"):
            with self.subTest(issue_state=issue_state):
                self.overrides["/repos/" + INSTANCE + "/issues/1"] = (404 if issue_state == "deleted" else 200, {"state": issue_state})
                self.assertEqual(gate.refuses_login(INSTANCE, gate.rest_get, ref=BASE, clearance_text=self.clearance(), history=gate.HISTORY), "merge-gate-missing")
                for identity, workflow in (("plan", "sf-merge-gate.yml"), ("deploy", "ph-deploy.yml")):
                    with mock.patch.object(gate, "verify_self"), mock.patch("sfwf.selfref.verify", return_value={"workflow": workflow}), mock.patch.object(context, "_event_sha", return_value=BASE):
                        with self.assertRaises(context.WorkflowError): context.trusted(identity, workflow)
        self.assertFalse(self.is_latched(self.clearance(anchor=HEAD)))
        self.assertFalse(any("/issues" in path for _, path, _, _ in self.calls))

    def test_any_latch_status_latches(self):
        entries = [dict(context="other", state="success")] * 100
        latch = dict(context=gate.LATCH_CONTEXT, state="success", creator={"login": "foreign"})
        self.statuses[ANCHOR] = [latch] + entries + [latch]
        self.assertEqual(len(gate.latch_statuses(INSTANCE, ANCHOR, gate.rest_get)), 2)
        self.assertTrue(self.is_latched())
        self.statuses[ANCHOR] = entries + [latch]
        self.assertTrue(self.is_latched())
        route = f"/repos/{INSTANCE}/commits/{ANCHOR}/statuses"
        for response in ((403, {}), (500, {}), (200, b"bad"), (200, entries)):
            with self.subTest(response=response[0:1]), mock.patch.object(gate, "PAGE_CAP", 1):
                self.overrides[route] = response
                with self.assertRaises(gate.GateError): gate.latch_statuses(INSTANCE, ANCHOR, gate.rest_get)

    def test_clearance_mode_mismatch_latched(self):
        self.assertTrue(self.is_latched(self.clearance(mode="operator-only")))

    def test_repin_relatches(self):
        for changes in (dict(gate_sha=HEAD), dict(ruleset_id=43)):
            with self.subTest(changes=changes): self.assertTrue(self.is_latched(self.clearance(**changes)))

    def test_fresh_clearance_restores_login_with_long_history(self):
        self.commits[".github/workflows"] = [dict(sha=ANCHOR)] * 201
        self.overrides[f"/repos/{INSTANCE}/compare/{BASE}...{ANCHOR}"] = (200, dict(status="behind"))
        with mock.patch.object(gate, "PAGE_CAP", 2):
            self.assertIsNone(gate.refuses_login(INSTANCE, gate.rest_get, ref=BASE,
                clearance_text=self.clearance(anchor=BASE), history=gate_history.gate_runs_cover))
        self.assertLessEqual(len(self.calls), 20)
        self.assertFalse(any("/commits?" in path for _, path, _, _ in self.calls))

    def test_anchor_unreachable_latched(self):
        route = f"/repos/{INSTANCE}/compare/{ANCHOR}...{BASE}"
        for response in ((200, dict(status="diverged")), (200, dict(status="behind")), (404, {})):
            with self.subTest(response=response):
                self.overrides[route] = response
                self.assertTrue(self.is_latched())

    def test_statuses_read_error_latched(self):
        route = f"/repos/{INSTANCE}/commits/{ANCHOR}/statuses"
        for response in ((403, {}), (500, {}), (200, b"bad"), (200, [dict(context="other")] * 100)):
            with self.subTest(response=response[0:1]), mock.patch.object(gate, "PAGE_CAP", 1):
                self.overrides[route] = response
                self.assertTrue(self.is_latched())

    def test_mark_latched_never_raises(self):
        post = mock.Mock(side_effect=RuntimeError("private fixture"))
        self.assertFalse(gate.mark_latched(INSTANCE, self.clearance(), "url", post))
        for bad in (None, "", "{}", "bad"):
            post.reset_mock()
            self.assertFalse(gate.mark_latched(INSTANCE, bad, "url", post))
            post.assert_not_called()

    def test_decision_11_gate_runs_required(self):
        self.commits[".github/workflows"] = [dict(sha=COMMIT)]
        self.assertFalse(self.is_latched())
        saved = copy.deepcopy((self.associated, self.runs, self.jobs))
        for variant in ("no-pr", "two-prs", "unmerged", "merge-sha", "no-run", "failed-run", "gate-pin", "skipped", "failed-job", "direct", "runs-403", "pr-403"):
            with self.subTest(variant=variant):
                self.associated, self.runs, self.jobs = copy.deepcopy(saved)
                if variant in ("no-pr", "direct"): self.associated = []
                if variant == "two-prs": self.associated *= 2
                if variant == "unmerged": self.associated[0]["merged_at"] = None
                if variant == "merge-sha": self.associated[0]["merge_commit_sha"] = HEAD
                if variant == "no-run": self.runs = []
                if variant == "failed-run": self.runs[0]["conclusion"] = "failure"
                if variant == "gate-pin": self.runs[0]["referenced_workflows"][0]["path"] = f"{callers.SOURCE}/{gate.GATE_PATH}@{HEAD}"
                if variant in ("skipped", "failed-job"): self.jobs[0]["conclusion"] = "skipped" if variant == "skipped" else "failure"
                if variant == "runs-403": self.overrides[f"/repos/{INSTANCE}/actions/runs"] = (403, {})
                if variant == "pr-403": self.overrides[f"/repos/{INSTANCE}/commits/{COMMIT}/pulls"] = (403, {})
                self.assertTrue(self.is_latched())
                self.overrides.clear()
        self.associated, self.runs, self.jobs = saved
        self.commit_files = [{"filename": ".github/workflows/unrelated.yml"}]
        self.runs = []
        self.assertFalse(self.is_latched())
        self.commit_files = [{"filename": ".github/workflows/ph-ops.yml"}]
        for status in ("identical", "behind"):
            with self.subTest(status=status):
                self.overrides[f"/repos/{INSTANCE}/compare/{ANCHOR}...{COMMIT}"] = (200, dict(status=status))
                self.assertFalse(self.is_latched())
        self.overrides[f"/repos/{INSTANCE}/compare/{ANCHOR}...{COMMIT}"] = (200, dict(status="ahead"))
        self.assertTrue(self.is_latched())
        self.put(BASE, ".github/CODEOWNERS", ".github/** @owner\n")
        self.assertFalse(self.is_latched(self.clearance(mode="operator-only"), history=mock.Mock(side_effect=AssertionError("must not run"))))

    def test_history_covers_all_carved_out_names_and_renames(self):
        self.commits[".github/workflows"] = [dict(sha=COMMIT)]
        for name in ("ph-x1.yml", "ph-plan2.yml", "ph-Evil.yml", "ph-X.yml", "ph-a_b.yml", "ph-a.b.yml", "ph-x1.yaml"):
            for renamed in (False, True):
                with self.subTest(name=name, renamed=renamed):
                    path = ".github/workflows/" + name
                    self.commit_files = [dict(filename="docs/moved.yml", previous_filename=path) if renamed else dict(filename=path)]
                    runs = self.runs
                    self.runs = []
                    self.assertTrue(self.is_latched())
                    self.runs = runs
                    self.assertFalse(self.is_latched())

    def test_history_scans_past_ancestors_on_later_pages(self):
        self.commits[".github/workflows"] = [dict(sha=ANCHOR)] * 100 + [dict(sha=COMMIT)]
        # Path listings can place old commits before newer topology. The interval
        # comparison must still cover an unreviewed touching commit on page two.
        self.history_interval = [dict(sha=f"{number:040x}") for number in range(100)] + [dict(sha=COMMIT), dict(sha=BASE)]
        self.runs = []
        route = f"/repos/{INSTANCE}/compare/{ANCHOR}...{ANCHOR}"
        for status in ("identical", "behind"):
            with self.subTest(status=status):
                self.overrides[route] = (200, dict(status=status))
                self.calls.clear()
                self.assertTrue(self.is_latched())
                self.assertTrue(any("page=2" in path and "/compare/" in path for _, path, _, _ in self.calls))
                self.assertTrue(any(f"/commits/{COMMIT}/pulls?" in path for _, path, _, _ in self.calls))
                self.assertTrue(any("/actions/runs?" in path for _, path, _, _ in self.calls))

    def test_gate_history_is_get_only(self):
        tree = ast.parse((TOOLS / "gate_history.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn(node.value.upper(), ("POST", "PATCH", "PUT", "DELETE"))
                self.assertNotIn("graphql", node.value.lower())
            if isinstance(node, ast.Call): self.assertNotIn("method", [key.arg for key in node.keywords])

    def test_no_issue_read_in_gate(self):
        for path in (TOOLS / "sfwf/gate.py", TOOLS / "sfwf/context.py", TOOLS / "gate_history.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str): self.assertNotIn("/issues", node.value)

    def test_gate_latch_cli(self):
        route = f"/repos/{INSTANCE}/actions/runs"
        self.overrides[route] = (403, {})
        self.overrides[f"/repos/{INSTANCE}/commits/{COMMIT}/pulls"] = (403, {})
        self.commits[".github/workflows"] = [dict(sha=COMMIT)]
        for scenario, expected in (("post", (0, True, True, True)), ("failed", (1, True, True, False)),
                                   ("bad-clearance", (0, True, False, False)), ("closed", (0, False, True, False))):
            with self.subTest(scenario=scenario):
                rules = copy.deepcopy(self.rules)
                self.statuses.clear()
                self.post_code = 500 if scenario == "failed" else 201
                if scenario != "closed": self.rules = []
                self.calls.clear()
                (self.directory / "output").write_text("")
                result = subprocess.run([sys.executable, "-I", str(TOOLS / "sf-workflow.py"), "gate-latch"],
                    env=dict(os.environ, SF_GATE_CLEARANCE="bad" if scenario == "bad-clearance" else self.clearance()), capture_output=True, text=True)
                self.assertEqual(result.returncode, expected[0], result.stderr)
                value = json.loads(result.stdout.split("SF_GATE_LATCH=", 1)[1])
                self.assertEqual(list(value), ["window_open", "clearance_valid", "latched", "posted"])
                self.assertEqual((value["window_open"], value["clearance_valid"], value["posted"]), expected[1:])
                self.assertEqual(value["latched"], scenario != "closed")
                self.assertEqual((self.directory / "output").read_text(), "".join(k + "=" + str(v).lower() + "\n" for k, v in value.items()))
                self.assertFalse(any("/actions/" in path or path.endswith("/pulls") for _, path, _, _ in self.calls))
                self.rules = rules
        tree = ast.parse((TOOLS / "sfwf/context.py").read_text())
        self.assertFalse(any(isinstance(node, ast.Attribute) and node.attr == "latched_without_history" for node in ast.walk(tree)))

    def latch_cli(self, **extra):
        result = subprocess.run([sys.executable, "-I", str(TOOLS / "sf-workflow.py"), "gate-latch"],
            env=dict(os.environ, **extra), capture_output=True, text=True)
        value = json.loads(result.stdout.split("SF_GATE_LATCH=", 1)[1])
        return result, value

    def test_latch_read_errors_never_post_permanent_status(self):
        for route, response in ((f"/repos/{INSTANCE}/rules/branches/main", (502, {})),
                                (f"/repos/{INSTANCE}/rules/branches/main", (403, {})),
                                (f"/repos/{INSTANCE}/git/trees/{BASE}", (500, {}))):
            with self.subTest(route=route, status=response[0]):
                self.overrides = {route: response}
                self.calls.clear()
                self.assertEqual(gate.refuses_login(INSTANCE, gate.rest_get, ref=BASE,
                    clearance_text=self.clearance(), history=gate.HISTORY), "merge-gate-missing")
                result, value = self.latch_cli()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(value, dict(window_open=True, clearance_valid=True, latched=True, posted=False))
                self.assertFalse(any(method == "POST" for method, _, _, _ in self.calls))
                self.assertEqual(self.statuses, {})
        self.overrides.clear()
        self.put(BASE, ".github/CODEOWNERS", b"# invalid UTF-8: \xff\n.github/** @owner\n")
        result, value = self.latch_cli()
        self.assertEqual(result.returncode, 2)
        self.assertTrue(value["window_open"])
        self.assertFalse(value["posted"])
        self.assertEqual(self.statuses, {})

    def test_utf8_codeowners_comments_preserve_mode_and_login(self):
        for mode in ("operator-only", "carve-out"):
            with self.subTest(mode=mode):
                text = "# caf\u00e9\n.github/** @owner\n"
                if mode == "carve-out": text += gate.CARVE_OUT_LINE + "\n"
                self.put(BASE, ".github/CODEOWNERS", text)
                clearance = self.clearance(mode=mode)
                self.assertFalse(gate.window_open(INSTANCE, gate.rest_get, ref=BASE))
                self.assertFalse(self.is_latched(clearance))
                self.assertIsNone(gate.refuses_login(INSTANCE, gate.rest_get, ref=BASE,
                    clearance_text=clearance, history=gate.HISTORY))
                result, value = self.latch_cli(SF_GATE_CLEARANCE=clearance)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(value, dict(window_open=False, clearance_valid=True, latched=False, posted=False))
                self.assertEqual(self.statuses, {})

    def test_latch_is_idempotent_when_anchor_already_latched(self):
        self.rules = []
        self.statuses[ANCHOR] = [dict(context=gate.LATCH_CONTEXT, state="failure")] * 1000
        self.post_code = 422
        result, value = self.latch_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(value, dict(window_open=True, clearance_valid=True, latched=True, posted=True))
        self.assertFalse(any(method == "POST" for method, _, _, _ in self.calls))
        self.assertEqual(len(self.statuses[ANCHOR]), 1000)

    def test_latch_evaluation_errors_report_distinct_exit(self):
        active_rules = copy.deepcopy(self.rules)
        for scenario in ("non-default-base", "bad-event", "missing-repository", "bad-output", "missing-run-id"):
            with self.subTest(scenario=scenario):
                self.rules = []
                self.calls.clear()
                self.write_event()
                env = dict(os.environ)
                if scenario == "non-default-base":
                    event = copy.deepcopy(self.event)
                    event["pull_request"]["base"]["ref"] = "other"
                    self.event_path.write_text(json.dumps(event))
                if scenario == "bad-event": self.event_path.write_text("{")
                if scenario == "missing-repository": env.pop("GITHUB_REPOSITORY")
                if scenario == "bad-output":
                    self.rules = copy.deepcopy(active_rules)
                    env["GITHUB_OUTPUT"] = str(self.directory)
                if scenario == "missing-run-id": env.pop("GITHUB_RUN_ID")
                result = subprocess.run([sys.executable, "-I", str(TOOLS / "sf-workflow.py"), "gate-latch"],
                    env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                value = json.loads(result.stdout.split("SF_GATE_LATCH=", 1)[1])
                self.assertTrue(value["clearance_valid"])
                self.assertFalse(value["posted"])
                self.assertFalse(any(method == "POST" for method, _, _, _ in self.calls))

    def test_latch_positive_rule_mismatch_posts(self):
        self.rules[0]["parameters"]["workflows"][0]["sha"] = HEAD
        result, value = self.latch_cli()
        self.assertEqual(result.returncode, 0)
        self.assertTrue(value["posted"])
        self.assertEqual(len(self.statuses[ANCHOR]), 1)

    def test_latch_rule_following_a_ref_posts(self):
        workflow = self.rules[0]["parameters"]["workflows"][0]
        pinned = copy.deepcopy(self.rules[0])
        for variant in ("ref-and-sha", "ref-only", "null-sha"):
            with self.subTest(variant=variant):
                self.statuses.clear()
                workflow.update(ref="refs/heads/main", sha=PIN)
                if variant == "ref-only": workflow.pop("sha")
                if variant == "null-sha": workflow["sha"] = None
                self.assertTrue(gate.gate_missing(INSTANCE, gate.rest_get, ref=BASE))
                result, value = self.latch_cli()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(value, dict(window_open=True, clearance_valid=True, latched=True, posted=True))
                self.assertEqual(len(self.statuses[ANCHOR]), 1)
        self.statuses.clear()
        for changes in (dict(ref=None), dict(ref=1), dict(ref=""), dict(sha="bad"), dict(repository_id=True), "source-type", "later-malformed", "beside-pinned"):
            with self.subTest(changes=changes):
                workflow.clear()
                workflow.update(path=gate.GATE_PATH, repository_id=23, sha=PIN, ref="refs/heads/main")
                rules = [copy.deepcopy(self.rules[0])]
                if isinstance(changes, dict): rules[0]["parameters"]["workflows"][0].update(changes)
                if changes == "source-type": rules[0]["ruleset_source_type"] = "Repository"
                if changes == "later-malformed": rules.append(dict(type="workflows", parameters=dict(workflows={})))
                if changes == "beside-pinned": rules.append(pinned)
                self.overrides[f"/repos/{INSTANCE}/rules/branches/main"] = (200, rules)
                result, value = self.latch_cli()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(value, dict(window_open=True, clearance_valid=True, latched=True, posted=False))
                self.assertEqual(self.statuses, {})

    def test_receipt_and_clearance_share_one_rule_read(self):
        # The receipt pins PIN and the clearance pins HEAD: no single rule can satisfy both.
        other = copy.deepcopy(self.rules)
        other[0]["parameters"]["workflows"][0]["sha"] = HEAD
        reads = []
        def get(path):
            if "/rules/branches/" in path:
                reads.append(path)
                return other if len(reads) == 1 else self.rules
            return gate.rest_get(path)
        self.assertTrue(gate.latched(INSTANCE, self.clearance(gate_sha=HEAD), self.receipt, get, ref=BASE, history=lambda *args: True))
        self.assertEqual(len(reads), 1)

    def test_history_run_listing_pull_requests_must_name_this_one(self):
        self.commits[".github/workflows"] = [dict(sha=COMMIT)]
        self.associated[0]["number"] = 7
        this, other = dict(number=7, base=dict(ref="main")), dict(number=8, base=dict(ref="main"))
        for listed, expected in (([], False), (None, False), ([other, this], False), ([other], True),
                                 ([dict(number=7, base=dict(ref="other"))], True), ({}, True), ([{}], True)):
            with self.subTest(listed=listed):
                self.runs[0]["pull_requests"] = listed
                self.assertEqual(self.is_latched(), expected)
        self.associated[0].pop("number")
        self.runs[0]["pull_requests"] = [this]
        self.assertTrue(self.is_latched())

    def test_malformed_blobs_and_incomplete_history_refuse(self):
        tree = f"/repos/{INSTANCE}/git/trees/{BASE}"
        for value in (dict(truncated=True, tree=[]), dict(tree=[]), dict(truncated=False, tree=[])):
            with self.subTest(value=value):
                self.overrides[tree] = (200, value)
                with self.assertRaises(gate.GateError): gate.read_blob(INSTANCE, BASE, ".github/CODEOWNERS", gate.rest_get)
                self.assertTrue(gate.window_open(INSTANCE, gate.rest_get, ref=BASE))
        self.overrides.clear()
        self.commits[".github/CODEOWNERS"] = [dict(sha=COMMIT)] * 100
        with mock.patch.object(gate, "PAGE_CAP", 1): self.assertTrue(self.is_latched())

    def test_history_rename_limits_and_pagination(self):
        self.commits[".github/workflows"] = [dict(sha=COMMIT)]
        self.commit_files = [dict(filename="docs/moved.yml", previous_filename=".github/workflows/ph-ops.yml")]
        self.runs = [dict(id=n + 10, head_sha=HEAD, event="pull_request", conclusion="failure", referenced_workflows=[]) for n in range(100)] + self.runs
        self.assertFalse(self.is_latched())
        self.assertTrue(any("page=2" in path and "/actions/runs?" in path for _, path, _, _ in self.calls))
        self.overrides[f"/repos/{INSTANCE}/compare/{ANCHOR}...{COMMIT}"] = (200, dict(status="diverged"))
        self.assertTrue(self.is_latched())
        self.overrides.clear()
        self.commit_files *= 3000
        self.assertTrue(self.is_latched())
        self.commit_files = [dict(filename=".github/workflows/ph-ops.yml")]
        self.commits = {".github/CODEOWNERS": [dict(sha=f"{number:040x}") for number in range(201)]}
        self.assertTrue(self.is_latched())
        self.assertTrue(any("page=3" in path and "/compare/" in path for _, path, _, _ in self.calls))

    def test_missing_receipt_and_config_base_fail_closed(self):
        self.receipt.pop("rulesets")
        self.put(BASE, "config/receipts/rulesets.json", json.dumps(self.receipt))
        self.assertTrue(gate.window_open(INSTANCE, gate.rest_get, ref=BASE))
        self.files[BASE].pop("config/receipts/rulesets.json")
        self.assertTrue(gate.window_open(INSTANCE, gate.rest_get, ref=BASE))
        self.assertEqual(gate.refuses_login(INSTANCE, gate.rest_get, ref=BASE, clearance_text=self.clearance(), history=None), "merge-gate-missing")
        self.assertEqual(gate.trusted_base_sha(), BASE)
        self.assertEqual(context.trusted_config_sha(), BASE)
        self.event["pull_request"]["base"]["sha"] = "short"
        self.write_event()
        with self.assertRaises(gate.GateError): gate.trusted_base_sha()
