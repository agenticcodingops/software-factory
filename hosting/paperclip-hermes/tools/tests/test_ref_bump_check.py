"""Offline ref, review and Azure provenance tests through a local REST fake."""

import ast
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
import unittest
from unittest import mock
import urllib.parse
import uuid

from test_sfwf_stdlib import TOOLS
from test_sfwf_gate import GateFixture, INSTANCE, BASE, HEAD, ANCHOR, PIN
from sfwf import azure, callers, claims, context, gate
import gate_history

spec = importlib.util.spec_from_file_location("ref_bump_check", TOOLS / "ref-bump-check.py")
bump = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bump
spec.loader.exec_module(bump)
OLD, NEW = "a" * 40, "b" * 40
FIXTURES = TOOLS / "tests/fixtures/ref-bump"


def guid(number):
    return str(uuid.UUID(int=number))


def canonical(caller, target="demo", sha=OLD, tag="v0.1.0"):
    text = (FIXTURES / caller).read_text()
    return text.replace("demo", target).replace(OLD, sha).replace("v0.1.0", tag)


def plain(caller, sha=OLD, tag="v0.1.0"):
    return f"name: {caller[:-4]}\non: workflow_dispatch\npermissions: {{}}\njobs:\n  call:\n    uses: {callers.SOURCE}/.github/workflows/{caller}@{sha} # {tag}\n    with:\n      target: demo\n"


class BumpFixture(GateFixture):
    def setUp(self):
        super().setUp()
        self.pr_files, self.reviews = [], []
        self.pr = dict(self.event["pull_request"], state="open", changed_files=0)
        self.pr_reads, self.move_head = 0, False
        self.tag_object = dict(object=dict(type="commit", sha=NEW))
        self.release = dict(draft=False, prerelease=False, tag_name="v0.2.0")
        self.main_status = "ahead"
        self.merge_base = BASE
        self.permissions = {"owner": "write"}
        self.respond = self.bump_serve
        self.ops_check = mock.Mock(return_value=True)
        self.put(BASE, ".github/CODEOWNERS", ".github/** @earlier\n.github/** @owner\nconfig/** @owner\n" + gate.CARVE_OUT_LINE + "\n")
        for caller in callers.CALLERS:
            self.put(BASE, ".github/workflows/" + caller, canonical(caller))
        self.add_file("ph-plan.yml")

    def bump_serve(self, method, path, body):
        parsed = urllib.parse.urlsplit(path)
        route, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if route in self.overrides or path in self.overrides:
            return self.serve(method, path, body)
        def page(values):
            start = (int(query.get("page", ["1"])[0]) - 1) * 100
            return values[start:start + 100]
        root = f"/repos/{INSTANCE}/pulls/7"
        if route == root:
            self.pr_reads += 1
            pr = copy.deepcopy(self.pr)
            if self.move_head and self.pr_reads > 1: pr["head"]["sha"] = PIN
            return 200, pr
        if route == root + "/files": return 200, page(self.pr_files)
        if route == root + "/reviews": return 200, page(self.reviews)
        if route.startswith(f"/repos/{INSTANCE}/collaborators/") and route.endswith("/permission"):
            return 200, dict(permission=self.permissions.get(route.split("/")[-2], "read"))
        if route == f"/repos/{INSTANCE}/compare/{BASE}...{HEAD}":
            return 200, dict(status="diverged", merge_base_commit=dict(sha=self.merge_base))
        source = f"/repos/{callers.SOURCE}"
        if route == source + "/git/ref/heads/main": return 200, dict(object=dict(type="commit", sha=PIN))
        if route.startswith(source + "/git/ref/tags/"): return 200, self.tag_object
        if route.startswith(source + "/git/tags/"): return 200, dict(object=dict(type="commit", sha=NEW))
        if route.startswith(source + "/releases/tags/"): return 200, self.release
        if route.startswith(source + "/compare/"): return 200, dict(status=self.main_status)
        return self.serve(method, path, body)

    def add_file(self, caller, old=None, new=None):
        path = ".github/workflows/" + caller
        old = old if old is not None else canonical(caller) if caller in callers.CALLERS else plain(caller)
        # Apply the actual Renovate replacement template to the base line.
        if new is None:
            template = json.loads((TOOLS.parents[2] / "renovate/instance.json").read_text())["customManagers"][0]["autoReplaceStringTemplate"]
            def replace(match):
                return template.replace("{{{depName}}}", match[1]).replace("{{{newDigest}}}", NEW).replace("{{{newValue}}}", "v0.2.0")
            new = re.sub(r"uses: ([^@\n]+)@[a-f0-9]{40} # v[0-9]+\.[0-9]+\.[0-9]+", replace, old)
        self.put(BASE, path, old)
        self.put(HEAD, path, new)
        self.pr_files.append(dict(filename=path, status="modified"))
        self.pr["changed_files"] = len(self.pr_files)
        return path, old, new

    def reset_files(self):
        self.pr_files = []
        self.pr["changed_files"] = 0
        self.pr_reads = 0

    def approve(self, *, head=HEAD, state="APPROVED", login="OwNeR", time="2026-01-02T00:00:00Z"):
        self.reviews.append(dict(user=dict(login=login), state=state, commit_id=head, submitted_at=time))

    def verdict(self, *, check="stub", event_name="pull_request"):
        self.pr_reads = 0
        return bump.evaluate(event_name, self.event, gate.rest_get, instance=INSTANCE,
            clearance_text=self.clearance(), ops_check=self.ops_check if check == "stub" else None)

    def needs_owner(self):
        self.reviews = []
        self.assertEqual(self.verdict().kind, "blocked")
        self.approve()
        self.assertEqual(self.verdict().kind, "codeowner-approved")
        self.reviews = []

    def azure_config(self):
        target = dict(status="active", tenant=guid(2), subscription_resource_id="/subscriptions/" + guid(1),
            resource_group_name="rg-demo", client_ids={"target": {"plan": guid(3)}, "vault": {"plan": guid(4)}})
        variables = dict(prefix="demo", vault_subscription_id=guid(5), vault_tenant_id=guid(6), role_home_target="home")
        self.put(BASE, "config/targets/demo.json", json.dumps(target))
        self.put(BASE, "config/targets/home.json", json.dumps(dict(subscription_resource_id="/subscriptions/" + guid(7))))
        self.put(BASE, "config/instance.tfvars.json", json.dumps(variables))
        self.put(BASE, "config/receipts/oidc.json", json.dumps(dict(sub_claim_prefix="repo:example-org@1/example-instance@2")))
        vm_path = target["subscription_resource_id"] + "/resourceGroups/rg-demo/providers/Microsoft.Compute/virtualMachines/demo"
        self.vm = dict(id=vm_path, location="ukwest", properties=dict(vmId=guid(8), timeCreated="2026-01-01T00:00:00Z"), tags={"sf-approved-sha": NEW})
        self.credential_changes = {}
        self.missing_side = None
        self.arm_calls = []
        def az(*args, **kwargs):
            self.arm_calls.append((args, kwargs))
            if "virtualMachines?" in args[args.index("--url") + 1]: return dict(value=[self.vm])
            properties = dict(subject=f"repo:example-org@1/example-instance@2:environment:ops:job_workflow_ref:{callers.SOURCE}/.github/workflows/ph-ops.yml@{NEW}",
                issuer="https://token.actions.githubusercontent.com", audiences=["api://AzureADTokenExchange"])
            properties.update(self.credential_changes)
            return dict(value=[] if kwargs["side"] == self.missing_side else [dict(properties=properties)])
        self.fake_az = az
        return target


class RefBumpTests(BumpFixture, unittest.TestCase):
    def generated_codeowners(self):
        spec = importlib.util.spec_from_file_location("carveout_bootstrap", TOOLS.parent / "bootstrap/bootstrap.py")
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        self.put(BASE, ".github/CODEOWNERS", bootstrap.codeowners_text("@owner", "carve-out"))

    def test_carveout_codeowners_still_requires_github_owner_for_non_bump(self):
        self.generated_codeowners()
        self.reset_files()
        self.add_file("ph-plan.yml", new=plain("ph-plan.yml").replace("target: demo", "target: other"))
        self.needs_owner()

    def test_carveout_bump_needs_no_codeowner_verdict(self):
        self.generated_codeowners()
        self.assertEqual(self.reviews, [])
        self.assertEqual(self.verdict().kind, "bump-verified")

    def test_fixtures_match_canonical_headers_and_stanzas(self):
        stanzas = (TOOLS / "tests/fixtures/policy/ops-caller-stanza.yml").read_text()
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                stanza = stanzas.split("# " + caller + "\n", 1)[1].split("\n# ", 1)[0].rstrip() + "\n"
                expected = callers.header(caller) + stanza
                self.assertEqual((FIXTURES / caller).read_text(), expected)
                self.assertEqual(canonical(caller), expected)
                self.assertTrue(callers.parse(expected, caller, source=callers.SOURCE))

    def test_renovate_shaped_bump_is_verified(self):
        with self.subTest(grouped=False):
            self.assertEqual(self.verdict().kind, "bump-verified")
        with self.subTest(grouped=True):
            self.add_file("ph-deploy.yml")
            self.assertEqual(self.verdict().kind, "bump-verified")

    def test_other_github_change_is_blocked_without_codeowner(self):
        for variant in ("with", "if", "job", "codeowners", "non-ph", "mixed", "docs", "config"):
            with self.subTest(variant=variant):
                self.reset_files()
                caller = "ph-ops.yml"
                old = canonical(caller)
                new = old.replace(OLD, NEW).replace("v0.1.0", "v0.2.0")
                if variant == "with": new = new.replace("target: demo", "target: other")
                if variant == "if": new = new.replace("inputs.target == '' || ", "")
                if variant == "job": new += canonical(caller, target="other").split("jobs:\n")[1]
                self.add_file(caller, old, new)
                if variant in ("codeowners", "non-ph", "mixed", "docs", "config"):
                    path = {"codeowners": ".github/CODEOWNERS", "non-ph": ".github/other.yml", "mixed": ".github/other.yml", "docs": "docs/guide.md", "config": "config/targets/demo.json"}[variant]
                    self.pr_files.append(dict(filename=path, status="modified")); self.pr["changed_files"] += 1
                self.needs_owner()
        # The last matching line with owners decides, despite the carve-out.
        self.reviews = []; self.approve(login="earlier")
        self.assertEqual(self.verdict().kind, "blocked")

    def test_ops_bump_to_unapproved_sha_rejected(self):
        self.reset_files(); self.add_file("ph-ops.yml")
        target = self.azure_config()
        check = bump.ops_checker(INSTANCE, BASE, gate.rest_get)
        for variant in ("approved", "unapproved", "recovery", "tag", "target", "credential-vault", "credential-target", "login", "environment", "prefix", "issuer", "audience"):
            with self.subTest(variant=variant):
                self.vm["tags"] = {"sf-approved-sha": NEW if variant == "approved" else OLD}
                self.credential_changes = {}; self.missing_side = None
                if variant not in ("unapproved", "recovery"): self.vm["tags"]["sf-approved-sha"] = NEW
                if variant == "recovery": self.vm["tags"].update({"sf-recovery-sha": NEW, "sf-recovery-until": "2099-01-01T00:00:00Z"})
                if variant == "tag": self.overrides[f"/repos/{callers.SOURCE}/git/ref/tags/v0.2.0"] = (404, {})
                if variant == "target": self.files[BASE].pop("config/targets/demo.json")
                if variant.startswith("credential-"): self.missing_side = variant.removeprefix("credential-")
                if variant in ("environment", "prefix"):
                    subject = f"repo:example-org@1/example-instance@2:environment:ops:job_workflow_ref:{callers.SOURCE}/.github/workflows/ph-ops.yml@{NEW}"
                    self.credential_changes["subject"] = subject.replace(":ops:", ":plan:") if variant == "environment" else subject.replace("@1/", "@9/")
                if variant == "issuer": self.credential_changes["issuer"] = "https://example.test"
                if variant == "audience": self.credential_changes["audiences"] = ["wrong"]
                with mock.patch.object(azure, "login", side_effect=RuntimeError("fixture") if variant == "login" else None), mock.patch.object(azure, "az", side_effect=self.fake_az), mock.patch.object(self, "ops_check", check):
                    verdict = self.verdict()
                    self.assertEqual(verdict.kind, "bump-verified" if variant == "approved" else "blocked")
                    if variant == "approved":
                        self.assertEqual({kwargs['side'] for _, kwargs in self.arm_calls}, {"target", "vault"})
                    else:
                        self.approve(); self.assertEqual(self.verdict().kind, "codeowner-approved"); self.reviews = []
                self.overrides.clear(); self.put(BASE, "config/targets/demo.json", json.dumps(target))
        self.assertNotIn("SF_TARGET", os.environ)

    def test_tag_must_peel_to_sha(self):
        for kind, sha, expected in (("commit", NEW, "bump-verified"), ("tag", PIN, "bump-verified"), ("commit", OLD, "blocked"), ("tag", PIN, "blocked")):
            with self.subTest(kind=kind, expected=expected):
                self.tag_object = dict(object=dict(type=kind, sha=sha))
                if kind == "tag" and expected == "blocked": self.overrides[f"/repos/{callers.SOURCE}/git/tags/{PIN}"] = (200, dict(object=dict(type="commit", sha=OLD)))
                self.assertEqual(self.verdict().kind, expected)
                self.overrides.clear()

    def test_draft_or_prerelease_blocked(self):
        for key in ("draft", "prerelease"):
            with self.subTest(key=key):
                self.release[key] = True; self.needs_owner(); self.release[key] = False

    def test_off_main_sha_blocked(self):
        for state in ("behind", "diverged", "unknown"):
            with self.subTest(state=state): self.main_status = state; self.needs_owner()

    def test_downgrade_needs_codeowner(self):
        for tag in ("v0.3.0", "v0.2.0"):
            with self.subTest(old_tag=tag):
                self.reset_files()
                self.add_file("ph-plan.yml", old=plain("ph-plan.yml", tag=tag))
                self.needs_owner()

    def test_ops_rollback_equal_to_approved_verified(self):
        self.reset_files(); self.add_file("ph-ops.yml", old=canonical("ph-ops.yml", tag="v0.3.0"))
        self.assertEqual(self.verdict().kind, "bump-verified")
        self.ops_check.assert_called_with("demo", "ph-ops.yml", NEW)

    def test_head_moved_blocked(self):
        self.move_head = True
        self.assertEqual(self.verdict().kind, "blocked")
        self.assertEqual(self.pr_reads, 2)

    def test_non_pull_request_event_fails(self):
        self.assertEqual(self.verdict(event_name="push").kind, "blocked")
        with mock.patch.dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_STEP_SUMMARY=str(self.directory / "summary")):
            result = subprocess.run([sys.executable, "-I", str(TOOLS / "ref-bump-check.py")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout.split("SF_GATE_VERDICT=", 1)[1])["verdict"], "blocked")

    def test_stale_head_approval_ignored(self):
        self.ops_check.return_value = False; self.reset_files(); self.add_file("ph-ops.yml")
        self.approve(head=OLD)
        self.assertEqual(self.verdict().kind, "blocked")
        for state in ("CHANGES_REQUESTED", "DISMISSED"):
            with self.subTest(state=state):
                self.reviews = []; self.approve(); self.approve(state=state, time="2026-01-03T00:00:00Z")
                self.assertEqual(self.verdict().kind, "blocked")

    def test_files_listing_truncated_fails_closed(self):
        self.pr["changed_files"] = 2
        self.assertEqual(self.verdict().kind, "blocked")
        self.pr_files = [dict(filename=f"docs/{number}.md", status="modified") for number in range(3000)]
        self.pr["changed_files"] = 3000
        self.assertEqual(self.verdict().kind, "blocked")
        self.overrides[f"/repos/{INSTANCE}/pulls/7/files"] = (500, {})
        self.assertEqual(self.verdict().kind, "blocked")

    def test_team_owner_fails_closed(self):
        for owner in ("@example-org/team", "operator@example.com"):
            with self.subTest(owner=owner):
                self.put(BASE, ".github/CODEOWNERS", ".github/** " + owner + "\n")
                self.ops_check.return_value = False; self.reset_files(); self.add_file("ph-ops.yml")
                self.approve(); self.assertEqual(self.verdict().kind, "blocked")

    def test_base_not_default_branch_refused(self):
        self.event["pull_request"]["base"]["ref"] = "other"
        self.assertEqual(self.verdict().kind, "blocked")

    def test_cr_or_non_ascii_blocked(self):
        for variant in ("cr", "nonascii"):
            with self.subTest(variant=variant):
                self.reset_files()
                text = plain("ph-plan.yml", NEW, "v0.2.0")
                self.add_file("ph-plan.yml", new=text.replace("\n", "\r\n") if variant == "cr" else text + chr(233))
                self.needs_owner()

    def test_depname_change_blocked(self):
        for variant in ("depname", "indentation", "wrong-basename"):
            with self.subTest(variant=variant):
                self.reset_files()
                old, new = plain("ph-plan.yml"), plain("ph-plan.yml", NEW, "v0.2.0")
                if variant == "depname": new = new.replace("workflows/ph-plan.yml@", "workflows/ph-deploy.yml@")
                if variant == "indentation": new = new.replace("    uses:", "      uses:")
                if variant == "wrong-basename":
                    old = old.replace("workflows/ph-plan.yml@", "workflows/ph-deploy.yml@")
                    new = new.replace("workflows/ph-plan.yml@", "workflows/ph-deploy.yml@")
                self.add_file("ph-plan.yml", old=old, new=new)
                self.needs_owner()

    def test_added_or_removed_ops_entry_needs_codeowner(self):
        for variant in ("added", "removed"):
            with self.subTest(variant=variant):
                self.reset_files(); first = canonical("ph-ops.yml")
                second = canonical("ph-ops.yml", target="other").split("jobs:\n", 1)[1]
                self.add_file("ph-ops.yml", old=first if variant == "added" else first + second, new=first + second if variant == "added" else first)
                self.needs_owner()

    def test_ops_entry_target_input_change_needs_codeowner(self):
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                self.reset_files(); old = canonical(caller)
                self.add_file(caller, old, old.replace(OLD, NEW).replace("v0.1.0", "v0.2.0").replace("target: demo", "target: other"))
                self.needs_owner()

    def test_noncanonical_caller_fails_closed(self):
        for edit in (lambda s: s.replace("inputs.target == '' || ", ""), lambda s: s.replace("permissions: {}", "permissions: {contents: read}"), lambda s: s.replace("with:\n", "extra: true\n    with:\n")):
            with self.subTest(edit=edit):
                self.reset_files(); old = edit(canonical("ph-ops.yml"))
                self.add_file("ph-ops.yml", old); self.needs_owner()

    def test_backup_verify_entry_by_basename(self):
        caller = "ph-backup-verify.yml"
        self.reset_files(); self.add_file(caller)
        self.assertEqual(self.verdict().kind, "bump-verified")
        self.ops_check.assert_called_with("demo", caller, NEW)
        for variant in ("removed", "changed"):
            with self.subTest(variant=variant):
                self.reset_files(); text = canonical(caller).replace(OLD, NEW).replace("v0.1.0", "v0.2.0")
                line = "      delegation_probe: ${{ inputs.delegation_probe == true }}\n"
                self.add_file(caller, new=text.replace(line, "" if variant == "removed" else "      delegation_probe: false\n"))
                self.needs_owner()

    def test_monitor_reason_names_the_step_that_works(self):
        # A re-run keeps the base commit of the first event, so it can never see the merged handoff.
        self.assertIn("close and reopen the PR", bump.MONITOR_REASON)
        self.assertNotIn("re-run this job", bump.MONITOR_REASON)

    def test_monitor_bump_requires_handed_off_sha(self):
        self.reset_files(); self.add_file("ph-host-monitor.yml")
        self.assertEqual(self.verdict().kind, "blocked")
        self.assertIn(bump.MONITOR_REASON, self.verdict().reasons)
        for caller in callers.CALLERS:
            self.put(BASE, ".github/workflows/" + caller, canonical(caller, target="a", sha=NEW, tag="v0.2.0"))
        self.assertEqual(self.verdict().kind, "bump-verified")
        self.reset_files()
        self.release["tag_name"] = "v0.3.0"
        self.add_file("ph-host-monitor.yml", new=plain("ph-host-monitor.yml", NEW, "v0.3.0"))
        self.assertEqual(self.verdict().kind, "blocked")
        self.release["tag_name"] = "v0.2.0"
        self.reset_files(); self.add_file("ph-host-monitor.yml")
        self.add_file("ph-deploy.yml"); self.needs_owner()
        self.reset_files(); self.add_file("ph-host-monitor.yml", old=plain("ph-host-monitor.yml", tag="v0.3.0"))
        self.assertEqual(self.verdict().kind, "bump-verified")
        for caller in callers.CALLERS:
            self.put(BASE, ".github/workflows/" + caller, canonical(caller, target="a", sha=PIN, tag="v0.3.0"))
        self.assertEqual(self.verdict().kind, "blocked")
        for variant in ("unreadable", "with", "permissions", "job"):
            with self.subTest(variant=variant):
                for caller in callers.CALLERS:
                    self.put(BASE, ".github/workflows/" + caller, canonical(caller, sha=NEW, tag="v0.2.0"))
                self.reset_files(); text = plain("ph-host-monitor.yml", NEW, "v0.2.0")
                if variant == "with": text = text.replace("target: demo", "target: other")
                if variant == "permissions": text = text.replace("permissions: {}", "permissions: {contents: read}")
                if variant == "job": text = text.replace("  call:", "  renamed:")
                if variant == "unreadable": self.files[BASE].pop(".github/workflows/ph-power.yml")
                self.add_file("ph-host-monitor.yml", new=text); self.needs_owner()
        self.reviews = []
        with mock.patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.directory / "summary")), redirect_stdout(io.StringIO()):
            self.assertEqual(bump.main(), 1)
        self.assertIn("sf-handoff.py monitor", (self.directory / "summary").read_text())
        self.ops_check.assert_not_called()

    def test_latch_disables_bump_path(self):
        with mock.patch.object(gate, "refuses_login", return_value="merge-gate-missing"):
            verdict = self.verdict(); self.assertEqual(verdict.kind, "blocked")
            self.assertIn("merge-gate-missing", verdict.reasons)
            self.approve(); self.assertEqual(self.verdict().kind, "codeowner-approved")

    def test_mechanical_diff_uses_merge_base_not_base_tip(self):
        self.merge_base = ANCHOR
        path = ".github/workflows/ph-plan.yml"
        initial = plain("ph-plan.yml")
        tip = initial.replace("target: demo", "target: other")
        self.put(ANCHOR, path, initial)
        self.reset_files()
        self.add_file("ph-plan.yml", old=tip)
        self.needs_owner()
        # A genuine bump on the PR branch remains mechanical even if main has
        # since gained an unrelated change to this same file.
        self.put(HEAD, path, plain("ph-plan.yml", NEW, "v0.2.0"))
        self.assertEqual(self.verdict().kind, "bump-verified")

    def test_unreadable_merge_base_needs_owner(self):
        route = f"/repos/{INSTANCE}/compare/{BASE}...{HEAD}"
        for response in ((502, {}), (200, {}), (200, dict(merge_base_commit=dict(sha="bad")))):
            with self.subTest(response=response):
                self.overrides[route] = response
                self.needs_owner()

    def test_codeowner_needs_current_write_permission(self):
        self.reset_files(); self.add_file("ph-ops.yml")
        self.ops_check.return_value = False
        self.approve()
        for permission in ("read", "triage", "none", None, "write", "maintain", "admin"):
            with self.subTest(permission=permission):
                self.permissions["owner"] = permission
                self.assertEqual(self.verdict().kind,
                    "codeowner-approved" if permission in ("write", "maintain", "admin") else "blocked")
        self.permissions["owner"] = "write"
        route = f"/repos/{INSTANCE}/collaborators/owner/permission"
        for response in ((403, {}), (502, {}), (200, {})):
            with self.subTest(response=response):
                self.overrides[route] = response
                self.assertEqual(self.verdict().kind, "blocked")

    def test_utf8_codeowners_comment_allows_current_owner(self):
        self.reset_files(); self.add_file("ph-ops.yml")
        self.ops_check.return_value = False
        self.put(BASE, ".github/CODEOWNERS", "# caf\u00e9\n.github/** @owner\n" + gate.CARVE_OUT_LINE + "\n")
        self.needs_owner()

    def test_main_tag_cannot_replace_source_branch(self):
        source = f"/repos/{callers.SOURCE}"
        # The fake models a colliding tag that would make the bare-ref compare
        # succeed, while the resolved branch commit excludes the release.
        self.overrides[source + "/git/ref/tags/main"] = (200, dict(object=dict(type="commit", sha=NEW)))
        self.overrides[source + f"/compare/{NEW}...main"] = (200, dict(status="ahead"))
        self.overrides[source + f"/compare/{NEW}...{PIN}"] = (200, dict(status="diverged"))
        self.needs_owner()
        self.assertTrue(any(path == source + "/git/ref/heads/main" for _, path, _, _ in self.calls))

    def test_pin_outside_a_job_uses_key_needs_codeowner(self):
        line = f"uses: {callers.SOURCE}/.github/workflows/ph-plan.yml@{OLD} # v0.1.0\n"
        real = plain("ph-plan.yml")
        for name, text in (("block scalar", real.replace("permissions: {}\n", "permissions: {}\nenv:\n  NOTE: |\n    " + line)),
                           ("quoted scalar", real.replace("jobs:\n", 'env:\n  NOTE: "\n    ' + line + '    "\njobs:\n')),
                           ("escaped quotes", real.replace("    uses:", '    name: "a \\"\n    uses:') + '    b \\""\n    ' + line),
                           ("other key", real + "      " + line)):
            with self.subTest(name=name):
                self.assertNotEqual(text, real)
                self.reset_files(); self.add_file("ph-plan.yml", old=text)
                self.needs_owner()

    def test_every_template_caller_bump_is_a_uses_change(self):
        paths = sorted((TOOLS.parents[2] / "templates/instance/.github/workflows").glob("ph-*.yml"))
        self.assertEqual({path.name for path in paths}, set(bump.NON_OPS))
        for path in paths:
            with self.subTest(caller=path.name):
                old = path.read_text()
                new = old.replace("0" * 40, NEW).replace("v0.0.0", "v0.2.0")
                self.assertTrue(callers.uses_only(old.encode(), new.encode(), path.as_posix()))

    def test_other_codeowners_locations_use_the_effective_files_owner(self):
        for carve_out in (True, False):
            for path in ("CODEOWNERS", "docs/CODEOWNERS"):
                with self.subTest(path=path, carve_out=carve_out):
                    self.put(BASE, ".github/CODEOWNERS", ".github/** @owner\ndocs/** @earlier\nconfig/** @owner\n"
                             + (gate.CARVE_OUT_LINE + "\n" if carve_out else ""))
                    self.permissions["earlier"] = "write"
                    self.pr_files = [dict(filename=path, status="added")]
                    self.pr["changed_files"] = 1
                    self.needs_owner()
                    self.approve(login="earlier")
                    self.assertEqual(self.verdict().kind, "blocked")

    def test_vm_read_again_after_credentials(self):
        self.azure_config()
        def replace(**changes):
            return dict(self.vm, **changes)
        cases = {"unchanged": ([self.vm], True), "tag": ([replace(tags={"sf-approved-sha": OLD})], False),
                 "recreated": ([replace(properties=dict(self.vm["properties"], vmId=guid(9)))], False), "gone": ([], False)}
        for name, (second, expected) in cases.items():
            with self.subTest(name=name):
                order = []
                def az(*args, **kwargs):
                    machines = "virtualMachines?" in args[args.index("--url") + 1]
                    order.append("vm" if machines else "credential")
                    return dict(value=second) if machines and "credential" in order else self.fake_az(*args, **kwargs)
                with mock.patch.object(azure, "login"), mock.patch.object(azure, "az", side_effect=az):
                    self.assertIs(bump.ops_checker(INSTANCE, BASE, gate.rest_get)("demo", "ph-ops.yml", NEW), expected)
                self.assertEqual(order, ["vm", "credential", "credential", "vm"])

    def run_main(self, **env):
        summary = self.directory / "summary"
        summary.write_text("")
        with mock.patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary), **env), redirect_stdout(io.StringIO()) as output:
            code = bump.main()
        return code, json.loads(output.getvalue().split("SF_GATE_VERDICT=", 1)[1]), summary.read_text()

    def test_repin_during_the_run_is_blocked(self):
        code, value, summary = self.run_main(SF_GATE_SHA=HEAD)
        self.assertEqual((code, value["verdict"], value["self_sha"]), (1, "blocked", HEAD))
        self.assertIn(bump.REPIN_REASON, summary)
        for bad in ("", "main"):
            with self.subTest(bad=bad):
                code, value, _ = self.run_main(SF_GATE_SHA=bad)
                self.assertEqual((code, value["verdict"], value["self_sha"]), (1, "blocked", None))
        self.assertEqual(self.run_main()[:2], (0, dict(verdict="bump-verified", head_sha=HEAD, self_sha=PIN, pr=7)))

    def test_history_is_scanned_once_per_process(self):
        reasons = []
        def evaluate(name, event, get, **kwargs):
            for _ in range(3):
                reasons.append(gate.refuses_login(INSTANCE, get, ref=BASE, clearance_text=self.clearance(), history=gate.HISTORY))
            return bump.Verdict("bump-verified", ())
        with mock.patch.object(gate_history, "gate_runs_cover", return_value=True) as scan, mock.patch.object(bump, "evaluate", evaluate):
            self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(reasons, [None] * 3)
        scan.assert_called_once()

    def test_verdict_line_and_summary(self):
        for kind, code in (("not-gated", 0), ("bump-verified", 0), ("codeowner-approved", 0), ("blocked", 1)):
            with self.subTest(kind=kind), mock.patch.object(bump, "evaluate", return_value=bump.Verdict(kind, ("fixed reason",))), mock.patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.directory / "summary")), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(bump.main(), code)
                lines = output.getvalue().splitlines(); self.assertEqual(len(lines), 1)
                value = json.loads(lines[0].split("SF_GATE_VERDICT=", 1)[1])
                self.assertEqual(list(value), ["verdict", "head_sha", "self_sha", "pr"])
                self.assertEqual(value, dict(verdict=kind, head_sha=HEAD, self_sha=PIN, pr=7))
                summary = (self.directory / "summary").read_text()
                self.assertIn(bump.RERUN, summary); self.assertIn("fixed reason", summary)

    def test_reads_use_event_shas_only(self):
        self.assertEqual(self.verdict().kind, "bump-verified")
        self.reset_files(); self.add_file("ph-ops.yml")
        target = self.azure_config()
        malicious = dict(target, tenant=guid(90), client_ids={"target": {"plan": guid(91)}, "vault": {"plan": guid(92)}})
        self.put("f" * 40, "config/targets/demo.json", json.dumps(malicious))
        self.put(HEAD, "config/targets/demo.json", json.dumps(malicious))
        self.pr_files.append(dict(filename="config/targets/demo.json", status="modified")); self.pr["changed_files"] += 1
        self.approve()
        # Mixed changes must use the human path. Exercise the real checker separately
        # on the same event so the malicious merge config cannot supply login inputs.
        logins = []
        def process(args, **kwargs):
            if args[:2] == ["az", "login"]:
                logins.append(args)
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            url = args[args.index("--url") + 1]
            side = "vault" if "rg-demo-vault/" in url else "target"
            response = self.fake_az("rest", "--method", "get", "--url", url, side=side, target="demo", identity="plan")
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(response), stderr="")
        azure.LOGINS.clear(); self.addCleanup(azure.LOGINS.clear)
        token = dict(job_workflow_ref=f"{callers.SOURCE}/{gate.GATE_PATH}@refs/heads/main", job_workflow_sha=PIN)
        with mock.patch.object(azure.subprocess, "run", side_effect=process), mock.patch.object(claims, "request_token", return_value="fixture"), mock.patch.object(claims, "decode", return_value=token), redirect_stdout(io.StringIO()):
            self.assertTrue(bump.ops_checker(INSTANCE, BASE, gate.rest_get)("demo", "ph-ops.yml", NEW))
            self.assertEqual(self.verdict(check="real").kind, "codeowner-approved")
        self.assertEqual({args[args.index("--username") + 1] for args in logins}, {guid(3), guid(4)})
        self.assertEqual({args[args.index("--tenant") + 1] for args in logins}, {guid(2), guid(6)})
        self.assertEqual(self.verdict().kind, "codeowner-approved")
        for _, path, _, _ in self.calls:
            if "/git/trees/" in path: self.assertIn(path.split("/git/trees/")[1].split("?")[0], (BASE, HEAD))
            if "/contents/" in path: self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["ref"], [BASE])
        self.assertTrue(logins)

    def test_ref_checker_is_get_only_and_unsupported_owners_refuse(self):
        for node in ast.walk(ast.parse((TOOLS / "ref-bump-check.py").read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str): self.assertNotIn(node.value.upper(), ("POST", "PATCH", "PUT", "DELETE"))
        self.reset_files(); self.add_file("ph-ops.yml"); self.ops_check.return_value = False
        for pattern in ("**", "/.github/**", "/*.json", "*.yml", ".github/[ab]", ".github/**/x"):
            with self.subTest(pattern=pattern):
                self.put(BASE, ".github/CODEOWNERS", ".github/** @owner\n" + pattern + " @owner\n")
                self.reviews = []; self.approve(); self.assertEqual(self.verdict().kind, "blocked")
        self.put(BASE, ".github/CODEOWNERS", ".github/** @owner\n")
        self.pr_files[0].update(status="renamed", previous_filename="CODEOWNERS")
        self.reviews = []; self.assertEqual(self.verdict().kind, "blocked")

    def test_only_known_regular_callers_qualify(self):
        for caller, mode in (("ph-unknown.yml", "100644"), ("ph-plan.yaml", "100644"), ("ph-plan.yml", "100755"), ("ph-plan.yml", "120000")):
            with self.subTest(caller=caller, mode=mode):
                self.reset_files(); path, _, _ = self.add_file(caller)
                self.modes[(HEAD, path)] = mode
                self.needs_owner()

    def test_actual_monitor_rollback_handoff_and_paginated_reviews(self):
        # Two target handoffs can coexist; the old tag qualifies while target-b
        # retains it, then stops qualifying when the last target leaves it.
        self.reset_files()
        self.release["tag_name"] = "v0.1.0"
        self.tag_object = dict(object=dict(type="commit", sha=OLD))
        for caller in callers.CALLERS:
            one = canonical(caller, target="a", sha=NEW, tag="v0.2.0")
            two = canonical(caller, target="b", sha=OLD).split("jobs:\n", 1)[1]
            self.put(BASE, ".github/workflows/" + caller, one + two)
        self.add_file("ph-host-monitor.yml", old=plain("ph-host-monitor.yml", NEW, "v0.2.0"), new=plain("ph-host-monitor.yml", OLD, "v0.1.0"))
        self.assertEqual(self.verdict().kind, "bump-verified")
        for caller in callers.CALLERS:
            self.put(BASE, ".github/workflows/" + caller, canonical(caller, target="a", sha=NEW, tag="v0.2.0"))
        self.assertEqual(self.verdict().kind, "blocked")
        for number in range(100):
            self.approve(login="user" + str(number), head=OLD)
        self.approve()
        self.assertEqual(self.verdict().kind, "codeowner-approved")


    def test_ops_check_requires_explicit_true(self):
        self.reset_files(); self.add_file("ph-ops.yml")
        for result in (None, False, 1, "yes"):
            with self.subTest(result=result):
                self.ops_check.return_value = result
                self.needs_owner()
        self.ops_check.return_value = True
        self.assertEqual(self.verdict().kind, "bump-verified")
