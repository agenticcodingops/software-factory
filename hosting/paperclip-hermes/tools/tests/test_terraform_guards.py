"""Exercise the isolation boundary and destructive-plan guards without credentials."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).with_name("fixtures")


def module(name):
    # Mutmut matches functions to tests using the module name derived from the repository path.
    spec = importlib.util.spec_from_file_location(f"hosting.paperclip-hermes.tools.{name}", TOOLS / f"{name}.py")
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


policy = module("policy-lint")
plan = module("plan-guard")


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


class PolicyTests(unittest.TestCase):
    def test_accept_operator_only(self):
        self.assertEqual(policy.findings(fixture("policy-good.json"), "operator@example.com"), [])

    def test_release_blocking_fixtures(self):
        for name in ("allow-all", "tagged", "pilot-source"):
            with self.subTest(name=name):
                run = subprocess.run([sys.executable, TOOLS / "policy-lint.py", FIXTURES / f"policy-{name}.json", "--operator", "operator@example.com"], capture_output=True, text=True)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("finding(s)", run.stdout)

    def test_operator_must_be_a_tailscale_login(self):
        """Issue 130: a bare GitHub login (or any non name@domain value) refuses in every mode, before any finding."""
        live = FIXTURES / "policy-good.json"
        run = subprocess.run([sys.executable, TOOLS / "policy-lint.py", live, "--operator", "operator@example.com"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / "plan.json"
            plan.write_text(json.dumps({"resource_changes": [], "complete": True}))
            for operator in ("octocat", "", "*@example.com", "a@b@c", "user:user@example.com", "operator @example.com", "user@example.com:22"):
                for extra in ([], ["--mode", "report-only", "--baseline-plan", str(plan), "--live-policy", str(live)]):
                    with self.subTest(operator=operator, mode=extra[1:2]):
                        run = subprocess.run([sys.executable, TOOLS / "policy-lint.py", live, "--operator", operator, *extra], capture_output=True, text=True)
                        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                        self.assertIn("name@domain", run.stderr)
                        self.assertNotIn("finding(s)", run.stdout)

    def test_expand_aliases_and_groups_and_acl_ports(self):
        for section in ("grants", "acls"):
            for source in ("tag:pcpilot", "*", "autogroup:tagged", "0.0.0.0/0", "::/0"):
                p = {"hosts": {"pilot-alias": source}, "groups": {"group:alias": ["pilot-alias"]}, section: [{"src": ["group:alias"], "dst": ["tag:other:443" if section == "acls" else "tag:other"]}]}
                self.assertTrue(policy.findings(p, "operator@example.com"))
            p = {"groups": {"group:operator": ["operator@example.com"]}, "hosts": {"pilot-alias": "tag:pcpilot"}, section: [{"src": ["group:operator"], "dst": ["pilot-alias:443" if section == "acls" else "pilot-alias"]}]}
            self.assertFalse(policy.findings(p, "operator@example.com"))
            p[section][0]["src"] = ["autogroup:member"]
            self.assertTrue(policy.findings(p, "operator@example.com"))

    def test_member_selectors_do_not_cover_tagged_pilot(self):
        for section in ("grants", "acls", "ssh"):
            for member in ("autogroup:member", "autogroup:members", "autogroup:internet"):
                with self.subTest(section=section, member=member):
                    p = {"grants": [], "hosts": {"members": member}, "groups": {"group:members": ["members"]}, section: [{
                        "src": ["group:members"], "dst": ["tag:unrelated:443" if section == "acls" else "tag:unrelated"],
                        "ip": ["tcp:443"], "action": "accept", "users": ["admin"],
                    }]}
                    if section != "ssh":
                        del p[section][0]["users"]
                    self.assertFalse(policy.findings(p, "operator@example.com"))
                    p[section][0]["dst"] = ["tag:pcpilot:443" if section == "acls" else "tag:pcpilot"]
                    self.assertTrue(policy.findings(p, "operator@example.com"))

    def test_member_destination_does_not_cover_tagged_pilot(self):
        for section in ("grants", "acls", "ssh"):
            p = {"grants": [], section: [{"src": ["another@" + "example.com"], "dst": ["autogroup:member:443" if section == "acls" else "autogroup:member"]}]}
            self.assertFalse(policy.findings(p, "operator@example.com"))

    def test_tailnet_cidr_overlap_sources_and_destinations(self):
        overlapping = ("100.64.0.0/10", "100.0.0.0/8", "100.100.0.0/16", "100.64.0.1/32",
                       "fd7a:115c:a1e0::/48", "fd7a:115c::/32", "fd7a:115c:a1e0:1::/64", "fd7a:115c:a1e0::1/128",
                       "::ffff:100.64.0.1/128", "::ffff:0:0/96")
        unrelated = ("100.0.0.0/10", "100.128.0.0/10", "10.0.0.0/8", "fd7a:115c:a1df::/48", "fd7a:115c:a1e1::/48", "::ffff:10.0.0.1/128")
        for section in ("grants", "acls"):
            for cidr in (*overlapping, *unrelated):
                for side in ("src", "dst"):
                    with self.subTest(section=section, cidr=cidr, side=side):
                        # Exercise expansion as well as IPv6 ACL destination/port parsing.
                        p = {"hosts": {"range": cidr}, "groups": {"group:range": ["range"]}, section: [{
                            "src": ["group:range" if side == "src" else "autogroup:member"],
                            "dst": ["range:443" if section == "acls" else "range"] if side == "dst" else ["tag:unrelated:443" if section == "acls" else "tag:unrelated"],
                            "ip": ["*"], "action": "accept",
                        }]}
                        self.assertEqual(bool(policy.findings(p, "operator@example.com")), cidr in overlapping)
                        if side == "dst":
                            p[section][0]["src"] = ["operator@example.com"]
                            self.assertFalse(policy.findings(p, "operator@example.com"))
            for cidr in overlapping:
                dst = f"[{cidr}]:443" if section == "acls" and ":" in cidr else f"{cidr}:443" if section == "acls" else cidr
                self.assertTrue(policy.findings({section: [{"src": ["autogroup:member"], "dst": [dst]}]}, "operator@example.com"))
        for cidr in overlapping:
            self.assertTrue(policy.findings({"ssh": [{"src": ["autogroup:member"], "dst": [cidr], "action": "accept", "users": ["admin"]}]}, "operator@example.com"))

    def test_group_mixing_and_cycles(self):
        p = {"groups": {"group:both": ["operator@example.com", "autogroup:member"]}, "grants": [{"src": ["group:both"], "dst": ["tag:pcpilot"]}]}
        self.assertTrue(policy.findings(p, "operator@example.com"))
        p["groups"]["group:both"] = ["group:both"]
        with self.assertRaises(ValueError):
            policy.findings(p, "operator@example.com")

    def test_ssh_requires_check_and_admin(self):
        p = fixture("policy-good.json")
        p["ssh"][0]["action"] = "accept"
        self.assertTrue(policy.findings(p, "operator@example.com"))

    def test_every_copy_of_the_ssh_rule_passes_as_written(self):
        """Issue 154: the operator copies the rule by hand. Without a checkPeriod it works on every Tailscale plan."""
        root, found = TOOLS.parents[2], []
        for path in sorted(path for folder in ("docs", "hosting", "templates") for path in (root / folder).rglob("*")
                           if path.suffix in {".md", ".tf", ".json", ".hujson"} and path.is_file()):
            for text in re.findall(r'\{\s*"?action"?\s*[:=]\s*"check".*?\}', path.read_text(encoding="utf-8"), re.S):
                # The ADR and Terraform write unquoted keys, and each file has its own placeholder for the operator.
                rule = re.sub(r'"?(\w+)"?\s*[:=]\s*(?=["\[])', r'"\1": ', text)
                rule = re.sub(r'"?(<tailnet-login>|OPERATOR_LOGIN|var\.operator_login|\boperator)"?(?=\s*\])', '"operator@example.com"', rule)
                with self.subTest(path=path.name, rule=text):
                    found.append(path.name)
                    rule = json.loads(rule)
                    self.assertEqual(policy.findings({"grants": [], "ssh": [rule]}, "operator@example.com"), [])
                    self.assertNotIn("checkPeriod", rule)
        self.assertEqual(sorted(found), ["0001-azure-deployment.md", "first-install.md", "main.tf", "policy-good.json", "tailscale-policy.hujson"])

    def test_the_lint_command_in_the_install_guide_shows_the_findings(self):
        """ph-plan names only the failed check, so the operator needs this command."""
        guide = (TOOLS.parents[2] / "docs/operator/first-install.md").read_text(encoding="utf-8")
        command = re.search(r"^ *(python3 .*policy-lint\.py.*)$", guide, re.M)
        self.assertIsNotNone(command)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config/tailnet/policy.hujson"
            path.parent.mkdir(parents=True)
            value = fixture("policy-good.json")
            for period, code in (("12h", 0), ("13h", 1)):
                value["ssh"][0]["checkPeriod"] = period
                path.write_text(json.dumps(value))
                run = subprocess.run(["bash", "-c", command[1].replace("<tailnet-login>", "operator@example.com")], cwd=directory, capture_output=True,
                                     text=True, env={**os.environ, "B": str(TOOLS.parent / "bootstrap/sf-bootstrap.sh")})
                self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                self.assertIn(f"policy-lint (enforcing): {code} finding(s)", run.stdout)

    def test_ssh_test_schema_matches_tailscale(self):
        p = fixture("policy-good.json")
        self.assertFalse(policy.findings(p, "operator@example.com"))
        p["sshTests"][0]["check"] = True
        with self.assertRaises(ValueError):
            policy.findings(p, "operator@example.com")
        p["sshTests"][0] = {"src": "operator@example.com", "dst": "tag:pcpilot", "user": "admin", "check": True}
        with self.assertRaises(ValueError):
            policy.findings(p, "operator@example.com")

    def test_hujson_comments_strings_and_trailing_commas(self):
        text = '{/* comment */"hosts":{"url":"https://example.test/a,}",},// comment\n"grants":[],}'
        self.assertEqual(policy.load_policy(text)["hosts"]["url"], "https://example.test/a,}")
        for text in ('{"grants":[],"grants":[]}', '[]', '{broken'):
            with self.assertRaises(ValueError):
                policy.load_policy(text)

    def test_baseline_exception_is_read_only_and_no_diff(self):
        text = (FIXTURES / "policy-allow-all.json").read_text()
        baseline = {"resource_changes": [
            {"type": "tailscale_acl", "change": {"actions": ["no-op"], "after": {"acl": text}}},
            {"type": "tailscale_tailnet_settings", "change": {"actions": ["no-op"], "after": {"acls_externally_managed_on": False}}}]}
        self.assertFalse(policy.baseline_findings(baseline, text, text))
        self.assertTrue(policy.baseline_findings(baseline, text + " ", text))
        changed = copy.deepcopy(baseline)
        changed["resource_changes"][1]["change"]["actions"] = ["update"]
        self.assertTrue(policy.baseline_findings(changed, text, text))
        changed = copy.deepcopy(baseline)
        changed["resource_changes"].append({"type": "azurerm_linux_virtual_machine", "change": {"actions": ["create"]}})
        self.assertTrue(policy.baseline_findings(changed, text, text))
        for actions in (["create"], ["no-op"], ["delete"], ["update"]):
            changed = copy.deepcopy(baseline)
            changed["resource_changes"].append({"address": "module.tailnet.terraform_data.join_generation", "type": "terraform_data", "change": {"actions": actions}})
            self.assertTrue(policy.baseline_findings(changed, text, text))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(json.dumps(baseline))
            args = [sys.executable, TOOLS / "policy-lint.py", FIXTURES / "policy-allow-all.json", "--operator", "operator@example.com", "--mode", "report-only", "--baseline-plan", path, "--live-policy", FIXTURES / "policy-allow-all.json"]
            run = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("source covers", run.stdout)
            for operation in ("apply", "join"):
                self.assertEqual(subprocess.run([*args, "--operation", operation], capture_output=True).returncode, 2)
            self.assertEqual(subprocess.run(args[:args.index("--baseline-plan")], capture_output=True).returncode, 2)


class PlanTests(unittest.TestCase):
    live_tags = ("sf-approved-sha", "sf-recovery-sha", "sf-recovery-until", "sf-delivery-recipient", "sf-maintenance-until", "sf-public-ip")

    def findings_for(self, typ, *, override=False, **change):
        resource = {"type": typ, "address": "fixture", "change": change}
        return plan.guard({"resource_changes": [resource]}, override_replace=override)

    def test_plan_shape_and_completeness(self):
        for invalid in (None, [], "plan"):
            with self.subTest(plan=invalid), self.assertRaisesRegex(ValueError, "^plan must be a JSON object$"):
                plan.guard(invalid)
        for invalid in ({}, {"resource_changes": None}, {"resource_changes": {}}):
            with self.subTest(plan=invalid):
                self.assertEqual(plan.guard(invalid), ["plan has no resource_changes array"])
        for invalid in (None, {}, {"change": []}):
            with self.subTest(resource=invalid), self.assertRaisesRegex(ValueError, "^malformed resource change$"):
                plan.guard({"resource_changes": [invalid]})
        for flags in ({"errored": True}, {"deferred_changes": [{}]}, {"complete": False}):
            with self.subTest(flags=flags):
                self.assertEqual(plan.guard({"resource_changes": [], **flags}), ["plan is incomplete or errored"])
        self.assertEqual(plan.guard({"resource_changes": [], "complete": True, "errored": False, "deferred_changes": []}), [])
        self.assertEqual(plan.guard({"resource_changes": []}), [])

    def test_missing_and_unknown_arm_type(self):
        for after, unknown in (({}, {}), ({"type": ""}, {}), ({"type": "Microsoft.Network/networkSecurityGroups"}, {"type": True})):
            with self.subTest(after=after, unknown=unknown):
                self.assertEqual(self.findings_for("azapi_resource", actions=["create"], after=after, after_unknown=unknown),
                                 ["fixture: missing/unknown ARM resource type"])
        self.assertEqual(self.findings_for("azurerm_network_security_group", actions=["create"], after={}), [])

    def test_protected_arm_resource_families(self):
        other = {"type": "Microsoft.Network/networkSecurityGroups@2024-07-01"}
        kinds = (
            "Microsoft.Compute/disks",
            "Microsoft.KeyVault/vaults/secrets",
            "Microsoft.Resources/resourceGroups",
            "Microsoft.Resources/subscriptions",
            "Microsoft.Storage/storageAccounts/blobServices/containers",
            "Microsoft.Subscription/aliases",
        )
        for kind in kinds:
            with self.subTest(kind=kind):
                before = {"type": kind + "@2024-07-01"}
                self.assertEqual(self.findings_for("azapi_resource", override=True, actions=["delete"], before=before),
                                 ["fixture: protected resource delete/replace"])
                self.assertEqual(self.findings_for("azapi_resource", override=True, actions=["forget"], before=before),
                                 ["fixture: protected resource removed from Terraform ownership"])
                self.assertEqual(self.findings_for("azapi_resource", override=True, actions=["delete", "create"], before=other, after=before),
                                 ["fixture: protected resource delete/replace"])
        self.assertEqual(self.findings_for("azapi_resource", actions=["delete"], before=other), [])
        self.assertEqual(self.findings_for("azapi_resource", actions=["forget"], before=other), [])

    def test_protected_provider_resource_types(self):
        # Mutation testing changes no code outside functions, so a type that left PROTECTED would not show there.
        for typ in ("azurerm_subscription", "azurerm_resource_group", "azurerm_managed_disk", "azurerm_storage_account",
                    "azurerm_storage_container", "azurerm_storage_blob", "azurerm_key_vault", "azurerm_key_vault_secret", "tailscale_acl"):
            with self.subTest(resource_type=typ):
                for actions in (["delete"], ["delete", "create"]):
                    self.assertEqual(self.findings_for(typ, override=True, actions=actions, before={}, after={}),
                                     ["fixture: protected resource delete/replace"])
                self.assertEqual(self.findings_for(typ, override=True, actions=["forget"], before={}),
                                 ["fixture: protected resource removed from Terraform ownership"])

    def test_findings_use_resource_type_when_address_is_missing(self):
        resource = {"type": "azurerm_managed_disk", "change": {"actions": ["delete"]}}
        self.assertEqual(plan.guard({"resource_changes": [resource]}), ["azurerm_managed_disk: protected resource delete/replace"])

    def test_untyped_resource_without_protected_changes(self):
        for change in ({}, {"actions": ["no-op"]}):
            with self.subTest(change=change):
                self.assertEqual(plan.guard({"resource_changes": [{"change": change}]}), [])

    def test_override_cannot_delete_non_vm_protected_resources(self):
        cases = [(typ, {}) for typ in plan.PROTECTED if "virtual_machine" not in typ]
        cases += [("azapi_resource", {"type": kind + "@2023-05-01"}) for kind in (
            "Microsoft.Compute/disks", "Microsoft.Storage/storageAccounts",
            "Microsoft.Storage/storageAccounts/blobServices/containers",
        )]
        for typ, before in cases:
            for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
                with self.subTest(typ=typ, before=before, actions=actions):
                    p = {"resource_changes": [{"type": typ, "change": {
                        "actions": actions, "before": before, "after": None if actions == ["delete"] else before,
                    }}]}
                    self.assertTrue(plan.guard(p, True))

    def test_authorized_delete_only_vm_needs_no_preserved_successor(self):
        for typ in ("azapi_resource", "azurerm_linux_virtual_machine", "azurerm_windows_virtual_machine", "azurerm_virtual_machine"):
            with self.subTest(typ=typ):
                before = {"type": "Microsoft.Compute/virtualMachines@2024-07-01", "tags": {tag: "installed" for tag in plan.PROTOCOL}, "custom_data": "bootstrap", "body": {"properties": {"osProfile": {"customData": "bootstrap"}}}, "replace_triggers_external_values": '["bootstrap-hash"]'}
                change = {"actions": ["delete"], "before": before, "after": None}
                p = {"resource_changes": [{"type": typ, "change": change}]}
                self.assertTrue(plan.guard(p))
                self.assertFalse(plan.guard(p, True))
                for actions, after in ((["delete", "create"], {}), (["create", "delete"], {}), (["update"], {}), (["delete"], {})):
                    change.update(actions=actions, after=after)
                    self.assertTrue(plan.guard(p, True))

    def test_release_blocking_fixtures(self):
        for name in ("vm-replace", "lifecycle-change"):
            run = subprocess.run([sys.executable, TOOLS / "plan-guard.py", FIXTURES / f"plan-{name}.json"], capture_output=True, text=True)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)

    def test_safe_and_destructive_override(self):
        self.assertFalse(plan.guard(fixture("plan-safe.json")))
        self.assertTrue(plan.guard(fixture("plan-vm-replace.json"), True))
        self.assertTrue(plan.guard(fixture("plan-lifecycle-change.json"), True))

    def test_new_vm_without_protocol_tags_is_safe(self):
        p = fixture("plan-safe.json")
        change = p["resource_changes"][0]["change"]
        change["before"] = None
        change["actions"] = ["create"]
        change["after"]["tags"] = {}
        self.assertEqual(plan.guard(p), [])

    def test_custom_data_never_overridden(self):
        for name in ("change", "unknown"):
            p = fixture(f"plan-custom-data-{name}.json")
            address = p["resource_changes"][0]["address"]
            self.assertEqual(plan.guard(p, True), [f"{address}: custom_data changed/unknown"])

    def test_arm_vm_custom_data_is_preserved(self):
        kind = "Microsoft.Compute/virtualMachines@2024-07-01"
        before = {"type": kind, "body": {"properties": {"osProfile": {"customData": "original"}}}}
        for after, unknown, findings in (
            (before, {}, []),
            ({"type": kind, "body": {"properties": {"osProfile": {"customData": "different"}}}}, {},
             ["fixture: custom_data changed/unknown"]),
            ({"type": kind, "body": {"properties": {"osProfile": None}}}, {},
             ["fixture: custom_data changed/unknown"]),
            (before, {"body": {"properties": {"osProfile": {"customData": True}}}},
             ["fixture: custom_data changed/unknown"]),
            (before, {"body": {"properties": {"osProfile": True}}},
             ["fixture: custom_data changed/unknown"]),
        ):
            with self.subTest(after=after, unknown=unknown):
                self.assertEqual(self.findings_for("azapi_resource", override=True, actions=["update"],
                                                   before=before, after=after, after_unknown=unknown), findings)

    def test_all_protocol_tags_changes_removals_and_unknown(self):
        for tag in self.live_tags:
            for new, unknown in (("candidate", {}), (None, {}), ("previous", {"tags": {tag: True}}), ("previous", {"tags": True})):
                p = fixture("plan-safe.json")
                change = p["resource_changes"][0]["change"]
                change["before"]["tags"] = {tag: "previous"}
                change["after"]["tags"] = {} if new is None else {tag: new}
                change["after_unknown"] = unknown
                address = p["resource_changes"][0]["address"]
                affected = self.live_tags if unknown == {"tags": True} else (tag,)
                affected += ("expires",) if unknown == {"tags": True} else ()
                self.assertEqual(plan.guard(p, True), [f"{address}: protocol tag changed/unknown: {key}" for key in affected],
                                 (tag, new, unknown))

    def test_a_plan_gives_an_expiry_date_only_to_a_vm_without_one(self):
        rejected, date = ["fixture: protocol tag changed/unknown: expires"], "2026-12-30T12:00:00+00:00"
        for before, after, unknown, findings in (
            ({}, {"expires": date}, {}, []),
            ({"expires": date}, {"expires": date}, {}, []),
            ({"expires": date}, {"expires": "2099-01-01T00:00:00Z"}, {}, rejected),
            ({"expires": date}, {}, {}, rejected),
            ({"expires": date}, {"Expires": "2099-01-01T00:00:00Z"}, {}, rejected),
            ({"expires": date}, {"expires": date, "Expires": "2099-01-01T00:00:00Z"}, {}, rejected),
            ({}, {"expires": date, "Expires": "2099-01-01T00:00:00Z"}, {}, rejected),
            ({}, {}, {"tags": {"expires": True}}, rejected),
        ):
            with self.subTest(before=before, after=after, unknown=unknown):
                kind = "Microsoft.Compute/virtualMachines@2024-07-01"
                self.assertEqual(self.findings_for("azapi_resource", override=True, actions=["update"], before={"type": kind, "tags": before},
                                                   after={"type": kind, "tags": after}, after_unknown=unknown), findings)
        self.assertEqual(self.findings_for("azapi_resource", actions=["create"], before=None,
                                           after={"type": "Microsoft.Compute/virtualMachines@2024-07-01", "tags": {"expires": date}}), [])

    def test_protocol_tag_names_are_compared_without_case(self):
        rejected = ["fixture: protocol tag changed/unknown: sf-approved-sha"]
        old = {"sf-approved-sha": "previous"}
        for before, after, unknown, findings in (
            ({}, {"SF-Approved-Sha": "candidate"}, {}, rejected),
            ({"SF-Approved-Sha": "previous"}, {}, {}, rejected),
            (old, {"SF-Approved-Sha": "previous"}, {}, rejected),
            (old, {**old, "SF-Approved-Sha": "previous"}, {}, rejected),
            ({**old, "SF-Approved-Sha": "previous"}, {**old, "SF-Approved-Sha": "previous"}, {}, rejected),
            (old, old, {"tags": {"SF-Approved-Sha": True}}, rejected),
            ({"SF-Approved-Sha": "previous"}, {"SF-Approved-Sha": "previous"}, {"tags": {"SF-Approved-Sha": False, "Owner": True}}, []),
            (old, {**old, "Owner": "added"}, {"tags": {}}, []),
        ):
            with self.subTest(before=before, after=after, unknown=unknown):
                self.assertEqual(self.findings_for("azurerm_linux_virtual_machine", override=True, actions=["update"],
                                                   before={"name": "vm", "tags": before}, after={"name": "vm", "tags": after},
                                                   after_unknown=unknown), findings)
        rejected = ["fixture: new VM must not receive protocol tags before health approval"]
        for after, unknown, findings in (
            ({"SF-Approved-Sha": "candidate"}, {}, rejected),
            ({}, {"tags": {"SF-Approved-Sha": True}}, rejected),
            ({}, {"tags": True}, rejected),
            ({"Owner": "added"}, {"tags": {"Owner": True}}, []),
        ):
            with self.subTest(after=after, unknown=unknown):
                self.assertEqual(self.findings_for("azurerm_linux_virtual_machine", actions=["create"], before=None,
                                                   after={"name": "vm", "tags": after}, after_unknown=unknown), findings)
        self.assertIn(rejected[0], self.findings_for("azurerm_linux_virtual_machine", actions=["create"], before=None,
                                                     after={"name": "vm"}, after_unknown=True))

    def test_azapi_vm_fingerprint_and_new_host(self):
        for triggers in (["changed"], None):
            p = fixture("plan-safe.json")
            r = p["resource_changes"][0]
            r["type"] = "azapi_resource"
            for v in ("before", "after"):
                r["change"][v]["type"] = "Microsoft.Compute/virtualMachines@2024-07-01"
            r["change"]["before"]["replace_triggers_external_values"] = ["original"]
            r["change"]["after"]["replace_triggers_external_values"] = triggers
            self.assertTrue(plan.guard(p, True))
            r["change"]["before"] = None
            r["change"]["after"]["tags"] = {}
            r["change"]["actions"] = ["create"]
            self.assertFalse(plan.guard(p))

    def test_azapi_storage_retention_and_lifecycle(self):
        p = fixture("plan-lifecycle-change.json")
        r = p["resource_changes"][0]
        r["type"] = "azapi_resource"
        for kind in ("managementPolicies", "immutabilityPolicies"):
            for v in ("before", "after"):
                r["change"][v]["type"] = f"Microsoft.Storage/storageAccounts/{kind}@2023-05-01"
            self.assertTrue(plan.guard(p, True))

    def test_new_vm_cannot_publish_approval_tags(self):
        typ = "azurerm_linux_virtual_machine"
        finding = ["fixture: new VM must not receive protocol tags before health approval"]
        for tag in self.live_tags:
            with self.subTest(tag=tag):
                self.assertEqual(self.findings_for(typ, actions=["create"], after={"tags": {tag: "candidate"}}), finding)
                self.assertEqual(self.findings_for(typ, override=True, actions=["create"], after={"tags": None},
                                                   after_unknown={"tags": {tag: True}}), finding)
        self.assertEqual(self.findings_for(typ, actions=["create"], after={"tags": {"test": "fixture"}}), [])
        self.assertEqual(self.findings_for(typ, actions=["create"], after={"tags": {}},
                                           after_unknown={"tags": {"test": True}}), [])

    def test_forgetting_protected_resources_is_never_an_override(self):
        p = fixture("plan-vm-replace.json")
        p["resource_changes"][0]["change"]["actions"] = ["forget"]
        self.assertTrue(plan.guard(p, True))

    def test_protected_deletes(self):
        for typ in plan.PROTECTED:
            for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
                with self.subTest(type=typ, actions=actions):
                    self.assertEqual(self.findings_for(typ, actions=actions), ["fixture: protected resource delete/replace"])

    def test_vm_data_disk_deletion_options(self):
        finding = ["fixture: VM may delete protected data disks indirectly"]
        typ = "azurerm_virtual_machine"
        key = "delete_data_disks_on_termination"
        self.assertEqual(self.findings_for(typ, actions=["create"], after={key: True}), finding)
        self.assertEqual(self.findings_for(typ, actions=["create"], after={key: False}, after_unknown={key: True}), finding)
        self.assertEqual(self.findings_for(typ, actions=["create"], after={key: False}, after_unknown={key: False}), [])
        self.assertEqual(self.findings_for(typ, override=True, actions=["delete"], before={key: True}), finding)

        def disk_profile(disks):
            return {"body": {"properties": {"storageProfile": {"dataDisks": disks}}}}

        arm_vm = "azapi_resource"
        kind = {"type": "Microsoft.Compute/virtualMachines@2024-07-01"}
        detach = {**kind, **disk_profile([{"deleteOption": "Detach"}])}
        for options, expected in (({}, []), ({"deleteOption": "Delete"}, finding), ({"deleteOption": "Detach"}, [])):
            with self.subTest(options=options):
                values = {**kind, **disk_profile([options])}
                self.assertEqual(self.findings_for(arm_vm, actions=["create"], after=values), expected)
                self.assertEqual(self.findings_for(arm_vm, override=True, actions=["delete"], before=values), expected)
        for unknown, expected in ((True, finding), ([True], finding), ([{"deleteOption": True}], finding),
                                  ([{"managedDisk": {"id": True}}], []), ([False], [])):
            with self.subTest(unknown=unknown):
                self.assertEqual(self.findings_for(arm_vm, actions=["create"], after=detach,
                                                   after_unknown=disk_profile(unknown)), expected)
        for unknown in ({"body": True}, {"body": {"properties": True}}, {"body": {"properties": {"storageProfile": True}}}):
            with self.subTest(unknown=unknown):
                self.assertEqual(self.findings_for(arm_vm, actions=["create"], after=detach, after_unknown=unknown), finding)

    def test_unknown_non_vm_body_is_not_a_data_disk_change(self):
        self.assertEqual(self.findings_for("azapi_resource", actions=["create"],
                                           after={"type": "Microsoft.Network/networkSecurityGroups@2024-07-01"},
                                           after_unknown={"body": True}), [])

    def test_azapi_vm_fingerprint_representation_and_unknowns(self):
        kind = "Microsoft.Compute/virtualMachines@2024-07-01"
        triggers = "replace_triggers_external_values"
        before = {"type": kind, triggers: '["bootstrap", "other-setting"]'}
        after = {"type": kind, triggers: ["bootstrap", "changed-setting"]}
        self.assertEqual(self.findings_for("azapi_resource", actions=["update"], before=before, after=after), [])
        finding = ["fixture: AVM custom_data fingerprint changed/unknown"]
        for key in (triggers, "sensitive_body"):
            with self.subTest(key=key):
                self.assertEqual(self.findings_for("azapi_resource", actions=["update"], before=before, after=after,
                                                   after_unknown={key: True}), finding)
        after[triggers] = ["changed-bootstrap", "other-setting"]
        self.assertEqual(self.findings_for("azapi_resource", actions=["update"], before=before, after=after), finding)
        self.assertEqual(self.findings_for("azapi_resource", actions=["update"], before=before, after=after,
                                           after_unknown={triggers: [False] * 2}), finding)
        after[triggers] = []
        self.assertEqual(self.findings_for("azapi_resource", actions=["update"], before=before, after=after), finding)

    def test_known_lists_and_objects_of_a_vm_are_not_unknown(self):
        # The shape that azapi 2.14.0 reports for a changed tag. mock_provider does not report it.
        triggers = "replace_triggers_external_values"
        vm = {"type": "Microsoft.Compute/virtualMachines@2024-07-01", triggers: ["bootstrap"] + [""] * 7,
              "body": {"properties": {"osProfile": {"linuxConfiguration": {"ssh": {"publicKeys": [{"keyData": "key"}]}}}}}}
        before, after = {**vm, "tags": {"Owner": "a"}}, {**vm, "tags": {"Owner": "b"}}
        os_profile = {"linuxConfiguration": {"patchSettings": {}, "ssh": {"publicKeys": [{}]}}}
        known = {"output": True, "tags": {}, triggers: [False] * 8, "body": {"properties": {"osProfile": os_profile}},
                 "sensitive_body": {"properties": {"osProfile": {}}}}
        fingerprint = ["fixture: AVM custom_data fingerprint changed/unknown"]
        for unknown, findings in (
            ({}, []),
            ({triggers: [True] + [False] * 7}, fingerprint),
            ({triggers: [False] * 7 + [True]}, fingerprint),
            ({"sensitive_body": {"properties": {"osProfile": {"customData": True}}}}, fingerprint),
            ({"body": {"properties": {"osProfile": {**os_profile, "customData": True}}}}, ["fixture: custom_data changed/unknown"]),
        ):
            with self.subTest(unknown=unknown):
                self.assertEqual(self.findings_for("azapi_resource", actions=["update"], before=before, after=after,
                                                   after_unknown={**known, **unknown}), findings)


if __name__ == "__main__":
    unittest.main()
