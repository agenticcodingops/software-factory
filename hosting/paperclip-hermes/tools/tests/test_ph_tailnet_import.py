"""Read live imports without mutation, with summary delivery and library push seam."""

import copy
import hashlib
import json
import os
from pathlib import Path
import re
from unittest import mock

from test_ph_plan import BASE, HEAD, LIVE, ReadonlyTestCase, check_shape
from test_sfwf_stdlib import TOOLS
from sfwf import context, plan, tailnet


class TailnetImportTests(ReadonlyTestCase):
    def setUp(self):
        super().setUp()
        self.job_context("ph-tailnet-import.yml")

    def test_workflow_shapes(self):
        check_shape(self, "ph-tailnet-import.yml", "import", 30)

    def test_refused_events(self):
        for event in ("pull_request", "workflow_dispatch"):
            with self.subTest(event=event):
                self.reset()
                self.event_name(event)
                os.environ["GITHUB_REF"] = "refs/heads/feature"
                self.assertEqual(self.run_cli("tailnet-import"), 1)
                self.assertEqual(self.records(), [])
                self.assertEqual(self.issues, [])
                self.assertFalse(any("oidc" in path for _, path, _, _ in self.calls))

    def test_manifest(self):
        manifest = self.value("config/tailnet/import.json")
        rendered = tailnet.render_imports(manifest)
        self.assertEqual(rendered.count("import {"), 3)
        for address, identity in tailnet.IMPORTS.items():
            self.assertIn("to = " + address, rendered)
            self.assertIn('id = "' + identity + '"', rendered)
        changes = [lambda m: m["imports"].update({"module.unknown.this": "acl"}),
                   lambda m: m.update(unknown="fixture"), lambda m: m.pop("magic_dns"),
                   lambda m: m["imports"].update({"module.tailnet.tailscale_acl.this": "other"}),
                   lambda m: m["settings"].pop("route_selection"), lambda m: m["settings"].update(route_selection=chr(128)),
                   lambda m: m.update(version=True), lambda m: m.update(magic_dns="true")]
        for index, change in enumerate(changes):
            with self.subTest(variant=index):
                value = copy.deepcopy(manifest)
                change(value)
                with self.assertRaises(context.WorkflowError):tailnet.render_imports(value)
                self.assertEqual(self.records(), [])

    def test_no_instance_hcl(self):
        self.put(BASE, "config/tailnet/main.tf", 'resource "malicious" "data" {}')
        self.assertEqual(self.run_cli("tailnet-import"), 0, self.error)
        plans = [r for r in self.records("terraform") if "variables" in r]
        self.assertEqual(len(plans), 2)
        self.assertEqual(len({r["directory"] for r in plans}), 2)
        expected = {str(p.relative_to(plan.SOURCE_TREE)): hashlib.sha256(p.read_bytes()).hexdigest() for p in plan.SOURCE_TREE.rglob("*") if p.is_file() and ".terraform" not in p.parts and not p.name.endswith(".tfstate")}
        for record in plans:
            with self.subTest(directory=record["directory"]):
                self.assertEqual(Path(record["directory"]).parts[-2:], ("stacks", "tailnet"))
                files = dict(record["files"])
                self.assertIn("modules/tailnet/main.tf", files)
                files.pop("stacks/tailnet/imports.tf")
                self.assertEqual(files, expected)
                self.assertIn("-lock=false", record["argv"])
                self.assertFalse(record["variables"]["issue_join_key"])
                self.assertEqual(record["binary"], str(self.bin / "terraform"))
        self.assertNotIn("TAILSCALE_AUDIENCE", os.environ)
        self.assertFalse(any(set(r["argv"]) & {"apply", "state", "import"} for r in self.records("terraform")))

    def test_no_diff_required(self):
        for action in (["update"], ["create"], ["delete"], ["no-op"]):
            with self.subTest(action=action):
                self.reset()
                self.live["policy"] = '{"acls":[{"action":"accept","src":["*"],"dst":["*:*"]}]}\n'
                with mock.patch.dict(os.environ, PLAN_ACTIONS=json.dumps({"tailnet": action}), LIVE=json.dumps(self.live)):
                    self.assertEqual(self.run_cli("tailnet-import"), 0 if action == ["no-op"] else 1, self.error)
                if action == ["no-op"]:
                    self.assertIn(self.live["policy"], self.output)
                    self.assertIn(hashlib.sha256(self.live["policy"].encode()).hexdigest(), self.output)
                    self.assertIn("report-only", self.output)
                    self.assertIn("Create branch sf/tailnet-import with exactly these two files", self.output)
                    self.assertEqual(len(self.records("az")), 1)
                    self.assertFalse(any("/git/refs" in path for _, path, _, _ in self.calls))
                else:
                    self.assertNotIn("Create branch", self.output)
        self.reset()
        # A Markdown closer allows indentation and trailing whitespace. Live
        # policy remains data even when a HuJSON comment contains such a line.
        self.live["policy"] = "/*\n   ```   \n*/\n" + LIVE["policy"]
        with mock.patch.dict(os.environ, LIVE=json.dumps(self.live)):
            self.assertEqual(self.run_cli("tailnet-import"), 0, self.error)
        self.assertIn("\n````\n", self.output)
        # Missing known live before values cannot become a fabricated baseline.
        self.reset()
        live = copy.deepcopy(self.live)
        live["settings"].pop("route_selection")
        with mock.patch.dict(os.environ, LIVE=json.dumps(live)):
            self.assertEqual(self.run_cli("tailnet-import"), 1)

    def test_second_pass_must_be_no_diff(self):
        for action in (["update"], ["create"], ["delete"], ["delete", "create"], ["no-op"]):
            with self.subTest(action=action), mock.patch.dict(os.environ, PASS2_ACTIONS=json.dumps(action)):
                self.reset()
                self.assertEqual(self.run_cli("tailnet-import"), 0 if action == ["no-op"] else 1, self.error)
                plans = [r for r in self.records("terraform") if r["argv"][0] == "plan"]
                self.assertEqual(len(plans), 2)
                self.assertEqual(plans[0]["variables"]["policy"], "{}\n")
                self.assertEqual(plans[1]["variables"]["policy"], self.live["policy"])
                if action != ["no-op"]:
                    self.assertNotIn("Create branch", self.output)

    def test_receipt_required_in_operator_only_mode(self):
        self.files[BASE].pop("config/receipts/rulesets.json")
        self.assertEqual(self.run_cli("tailnet-import"), 1)
        self.assertEqual(self.records(), [])
        self.assertNotIn("Create branch", self.output)

    def test_push_files(self):
        files = {"config/tailnet/policy.hujson": LIVE["policy"], "config/tailnet/import.json": "{}\n"}
        root = "/repos/example-org/example-instance"
        self.overrides[root + "/git/matching-refs/heads/sf/tailnet-import"] = (200, [dict(ref="refs/heads/sf/tailnet-import", object=dict(sha=HEAD))])
        self.overrides[root + "/git/commits/" + BASE] = (200, dict(tree=dict(sha=BASE)))
        self.overrides[root + "/git/trees"] = (201, dict(sha=HEAD))
        self.overrides[root + "/git/commits"] = (201, dict(sha=HEAD))
        self.overrides[root + "/git/refs/heads/sf/tailnet-import"] = (200, {})
        with self.assertRaisesRegex(ValueError, "refresh"):tailnet.push_files(files, refresh=False)
        self.assertFalse(any(method != "GET" for method, _, _, _ in self.calls))
        tailnet.push_files(files, refresh=True)
        self.assertTrue(any(method == "PATCH" and path.endswith("/sf/tailnet-import") for method, path, _, _ in self.calls))
        self.calls.clear()
        with self.assertRaises(context.WorkflowError):tailnet.push_files(dict(files, extra="fixture"), refresh=True)
        self.assertEqual(self.calls, [])
        forbidden = "/" + "pull" + "s"
        self.assertFalse(any(forbidden in path for _, path, _, _ in self.calls))

    def test_summary_recreates_files_by_documented_steps(self):
        # Issue 106: the operator or an agent rebuilds the branch from the summary,
        # taking the lines between the fences; only the policy may lack a final newline.
        for policy in ('{"grants": []}', "/*\n   ```   \n*/\n" + LIVE["policy"]):
            with self.subTest(policy=policy):
                self.reset()
                self.live["policy"] = policy
                with mock.patch.dict(os.environ, LIVE=json.dumps(self.live)):
                    self.assertEqual(self.run_cli("tailnet-import"), 0, self.error)
                found = {}
                for path, digest, _, text in re.findall(r"^(config/tailnet/[a-z.]+) SHA-256 ([0-9a-f]{64})\n\n(`{3,})\n(.*?)\n\3\n", self.output, re.M | re.S):
                    body = text + "\n"
                    if hashlib.sha256(body.encode("ascii")).hexdigest() != digest and path.endswith("policy.hujson"):
                        body = text
                    self.assertEqual(hashlib.sha256(body.encode("ascii")).hexdigest(), digest, path)
                    found[path] = body
                self.assertEqual(set(found), tailnet.FILES)
                self.assertEqual(found["config/tailnet/policy.hujson"], policy)
                self.assertTrue(found["config/tailnet/import.json"].endswith("}\n"))
                tailnet.render_imports(json.loads(found["config/tailnet/import.json"]))

    def test_docs_assign_baseline_pr_from_summary(self):
        # Issue 106: no workflow pushes sf/tailnet-import; docs must not claim it does.
        repo = TOOLS.parents[2]
        adr = (repo / "docs/adr/0001-azure-deployment.md").read_text(encoding="utf-8")
        template = (repo / "templates/instance/README.md").read_text(encoding="utf-8")
        bootstrap = (TOOLS.parent / "bootstrap/README.md").read_text(encoding="utf-8")
        for path in sorted(repo.rglob("*.md")):
            if ".git" in path.parts or "node_modules" in path.parts or path.name == "CHANGELOG.md":
                continue
            with self.subTest(path=str(path.relative_to(repo))):
                text = path.read_text(encoding="utf-8")
                self.assertNotRegex(text, r"(?i)pushes the read-only baseline branch")
                self.assertNotIn("The `ph-tailnet-import` PR", text)
        row = next(line for line in adr.splitlines() if line.startswith("| `ph-tailnet-import`"))
        for phrase in ("Pushes no branch", "job summary", "SHA-256", "operator or an agent", "`sf/tailnet-import`", "#importing-the-tailnet-baseline"):
            self.assertIn(phrase, row)
        plan_row = next(line for line in adr.splitlines() if line.startswith("| `ph-plan`"))
        self.assertIn("head branch `sf/tailnet-import`", plan_row)
        tailscale = adr.split("\n## Tailscale\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("reads the live tailnet again on the PR", tailscale)
        self.assertIn("no host may join until that hardened policy is applied", tailscale)
        section = template.split("\n## Importing the tailnet baseline\n", 1)[1].split("\n## ", 1)[0]
        for phrase in ("pushes no branch", "git switch -c sf/tailnet-import origin/main",
                       "git show HEAD:config/tailnet/import.json | sha256sum",
                       "git show HEAD:config/tailnet/policy.hujson | sha256sum",
                       "git diff --name-only origin/main HEAD", "truncate -s -1 config/tailnet/policy.hujson",
                       "`ph-plan` on the PR is the authority", "reads the live tailnet again",
                       "enforcing mode", "before any host joins"):
            self.assertIn(phrase, section)
        self.assertIn("Importing the tailnet baseline", bootstrap)
        self.assertTrue(section.isascii())
