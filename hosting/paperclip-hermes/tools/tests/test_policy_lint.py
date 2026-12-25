"""Exact findings and refusals of the policy linter, called in process so that mutation testing reaches them."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_terraform_guards import FIXTURES, fixture, policy

OPERATOR = "operator@example.com"
OTHER = "another@" + "example.com"
PILOT = "tag:pcpilot"


class LoadPolicyTests(unittest.TestCase):
    def test_comments_and_trailing_commas_outside_strings_are_removed(self):
        text = """// first line, "quoted"
{
  /* block, over
     two lines */
  "a": "https://x/*not a comment*/,}", // tail
  "b": ["x\\"//y", 1, ],
  "c": {"d": ",]",
  },
}
// last line"""
        self.assertEqual(policy.load_policy(text),
                         {"a": "https://x/*not a comment*/,}", "b": ['x"//y', 1], "c": {"d": ",]"}})
        self.assertEqual(policy.load_policy('{"a":[1,],}'), {"a": [1]})

    def test_refusals(self):
        for text, message in (
                ('{"a": 1, "a": 1}', "duplicate policy key"), ('{"a": {"b": 1, "b": 2}}', "duplicate policy key"),
                ("[]", "policy must be an object"), ('"x"', "policy must be an object")):
            with self.subTest(text=text), self.assertRaises(ValueError) as caught:
                policy.load_policy(text)
            self.assertEqual(str(caught.exception), message)
        # A stray slash or a second comma is not a comment or a trailing comma.
        for text in ('{"a": 1 / 2}', "{,,}", '{"a": 1,, "b": 2}', '{"a" 1}', "{},"):
            with self.subTest(text=text), self.assertRaises(json.JSONDecodeError):
                policy.load_policy(text)


class RefusalTests(unittest.TestCase):
    """A policy the linter cannot judge raises, with the reason the operator reads."""

    def assert_refused(self, message, value):
        with self.subTest(policy=value), self.assertRaises(ValueError) as caught:
            policy.findings(value, OPERATOR)
        self.assertEqual(str(caught.exception), message)

    def test_structure(self):
        rule = {"src": [OPERATOR], "dst": ["tag:x"]}
        for message, values in {
            "policy sections/rules must be objects": (
                {"grants": ["x"]}, {"grants": [], "nodeAttrs": ["x"]}, {"grants": [], "autoApprovers": []},
                {"grants": [], "tagOwners": []}),
            "policy keys collide after case normalization": ({"grants": [], "Grants": []}, {"grants": [{**rule, "SRC": []}]}),
            "unsupported policy section": ({"grants": [], "unknown": {}},),
            "policy rules must be arrays": ({"grants": {}}, {"acls": {}}, {"grants": [], "ssh": {}}),
            "unsupported rule key (legacy ACL users/ports are forbidden)": (
                {"grants": [{**rule, "users": []}]}, {"acls": [{**rule, "ports": []}]}, {"grants": [{**rule, "checkPeriod": "1h"}]},
                {"acls": [{**rule, "acceptEnv": []}]}, {"grants": [], "ssh": [{**rule, "ports": []}]}),
            "every rule requires nonempty src/dst arrays": tuple(
                {section: [{key: value for key, value in {**rule, side: bad}.items() if value is not None}]}
                for section in ("grants", "acls") for side in ("src", "dst") for bad in (None, [], "tag:x")),
            "invalid or duplicate selector definitions": (
                {"grants": [], "hosts": []}, {"grants": [], "groups": []},
                {"grants": [], "hosts": {"a": "10.0.0.1", "A": "10.0.0.2"}},
                {"grants": [], "groups": {"group:a": [OPERATOR], "group:A": [OPERATOR]}}),
            "invalid host alias or group name": (
                {"grants": [], "hosts": {"1a": "10.0.0.1"}}, {"grants": [], "hosts": {"tag:x": "10.0.0.1"}},
                {"grants": [], "groups": {"a": [OPERATOR]}}, {"grants": [], "groups": {"group:": [OPERATOR]}},
                {"grants": [], "groups": {"group:a.b": [OPERATOR]}}),
        }.items():
            for value in values:
                self.assert_refused(message, value)

    def test_selectors(self):
        def source(selector, **extra):
            return {"grants": [{"src": [selector], "dst": ["tag:x"]}], **extra}
        for message, values in {
            "selectors must be strings": (source(1), source(None)),
            "cyclic group/host alias": (
                source("a", hosts={"a": "b", "b": "A"}), source("group:a", groups={"group:a": ["group:b"], "group:b": ["group:a"]})),
            "IP-set selectors are unsupported; use explicit addresses or tags": (source("ipset:x"), source("IPSet:x")),
            "unknown or empty group": (
                source("group:a"), source("group:a", groups={"group:a": []}), source("group:a", groups={"group:a": OPERATOR})),
            "unknown or unsupported selector": (
                source("nobody"), source("autogroup:unknown"), source("tag:-x"), source("tag:x y"), source("a user@example.com"),
                source("user:user@example.com"), source("a@b@c"), source("10.0.0.300")),
        }.items():
            for value in values:
                self.assert_refused(message, value)

    def test_acl_destinations(self):
        for message, destinations in {"destination must be a string": (1, None), "ACL destination needs ports": ("name", ":443")}.items():
            for destination in destinations:
                self.assert_refused(message, {"acls": [{"src": [OPERATOR], "dst": [destination]}]})
        self.assert_refused("destination must be a string", {"grants": [{"src": [OPERATOR], "dst": [1]}]})
        # Only an ACL destination has ports, and only the brackets of an IPv6 address are removed from it.
        self.assertEqual(policy.destination("tag:x"), "tag:x")
        self.assertEqual(policy.destination("XhostX:443", acl=True), "XhostX")

    def test_ssh_tests(self):
        good = {"src": OPERATOR, "dst": [PILOT], "accept": ["admin"], "check": ["admin"], "deny": ["root"]}
        self.assertEqual(policy.findings({"grants": [], "sshTests": [good]}, OPERATOR), [])
        self.assertEqual(policy.findings({"grants": [], "sshTests": [{"src": OPERATOR, "dst": [PILOT]}]}, OPERATOR), [])
        for change in ({"src": [OPERATOR]}, {"dst": PILOT}, {"user": "admin"}):
            self.assert_refused("sshTests requires src and a dst array, with accept/check/deny user arrays",
                                {"grants": [], "sshTests": [{**good, **change}]})
        for key in ("accept", "check", "deny"):
            for value in (True, "admin", ["admin", 1]):
                self.assert_refused("sshTests accept/check/deny must be arrays of SSH users",
                                    {"grants": [], "sshTests": [{**good, key: value}]})


class FindingsTests(unittest.TestCase):
    def assert_findings(self, expected, value):
        with self.subTest(policy=value):
            self.assertEqual(policy.findings(value, OPERATOR), expected)

    def test_every_supported_section_and_rule_key_is_accepted_in_any_case(self):
        rule = {"action": "accept", "src": [OPERATOR], "dst": ["tag:x"], "proto": "tcp", "ip": ["*"], "app": {}, "via": ["tag:x"],
                "srcPosture": []}
        ssh = {**rule, "action": "check", "dst": [PILOT], "users": ["admin"], "checkPeriod": "1h", "acceptEnv": []}
        value = {
            "acls": [{**rule, "dst": ["tag:x:443"]}], "grants": [rule], "ssh": [ssh], "hosts": {"Host-1_a.b": "10.0.0.1"},
            "groups": {"group:Team_1-a": [OPERATOR]}, "tagOwners": {}, "autoApprovers": {}, "nodeAttrs": [], "tests": [], "sshTests": [],
            "derpMap": {}, "randomizeClientPort": False, "disableIPv4": False, "postures": {}, "defaultSrcPosture": [], "ipsets": {}}
        self.assert_findings([], value)
        self.assert_findings([], {key.upper(): item for key, item in value.items()})

    def test_missing_rules(self):
        missing = ["missing grants/acls inherits Tailscale's default allow-all policy"]
        for value in ({}, {"hosts": {}}, {"ssh": []}):
            self.assert_findings(missing, value)
        for section in ("grants", "Grants", "acls", "ACLs"):
            self.assert_findings([], {section: []})

    def test_selectors_reach_the_pilot_through_names_in_any_case(self):
        for selector in ("Group:Outer", "Alias", "TAG:pcpilot", "AutoGroup:Tagged", "autogroup:danger-all", "*", "100.64.0.1", "fd7a:115c:a1e0::/64"):
            self.assert_findings(["grants[0]: source covers tag:pcpilot"], {
                "Groups": {"group:outer": [OPERATOR, "group:Inner"], "group:INNER": ["ALIAS"]}, "Hosts": {"alias": PILOT},
                "grants": [{"src": [selector], "dst": ["tag:x"]}]})
        members = ("member", "members", "owner", "admin", "it-admin", "billing-admin", "network-admin", "auditor", "shared", "self", "internet")
        self.assert_findings([], {"grants": [{"src": ["autogroup:" + name], "dst": ["tag:x"]} for name in members]})
        self.assert_findings([], {"grants": [{"src": ["user:*@example.com", "tag:0-a", "10.0.0.1/8"], "dst": ["tag:x"]}]})

    def test_rules_name_their_section_and_index(self):
        for section, port in (("grants", ""), ("acls", ":443")):
            safe = {"src": [OPERATOR], "dst": [PILOT + port, "tag:x" + port]}
            only, covers = f"{section}[1]: only the operator may reach {PILOT}", f"{section}[1]: source covers {PILOT}"
            for source, target, expected in (
                    ([PILOT], "tag:x", [covers]), ([OTHER, PILOT], "tag:x", [covers]), ([OTHER], PILOT, [only]),
                    ([OPERATOR, OTHER], PILOT, [only]), ([PILOT], PILOT, [covers, only]), ([OTHER], "tag:x", [])):
                self.assert_findings(expected, {section: [safe, {"src": source, "dst": ["tag:y" + port, target + port]}]})
        for target in ("[fd7a:115c:a1e0::1]:443", "fd7a:115c:a1e0::1:443", "100.64.0.1:22,443"):
            self.assert_findings([f"acls[0]: only the operator may reach {PILOT}"], {"acls": [{"src": [OTHER], "dst": [target]}]})

    def test_the_operator_login_has_no_case(self):
        value = {"grants": [{"src": [OPERATOR.upper()], "dst": [PILOT]}], "tagOwners": {"tag:pc-deployer": [OPERATOR]}}
        self.assertEqual(policy.findings(value, OPERATOR.title()), [])

    def test_via(self):
        def via(*selectors):
            return {"grants": [{"src": [OPERATOR], "dst": ["tag:x"]}, {"src": [OPERATOR], "dst": ["tag:x"], "via": list(selectors)}]}
        self.assert_findings(["grants[1]: pilot cannot route traffic via itself"], via("tag:x", PILOT))
        self.assert_findings([], via("tag:x"))
        self.assert_findings([], {"acls": [{"src": [OPERATOR], "dst": ["tag:x:1"], "via": [PILOT]}]})

    def test_ssh(self):
        good = {"action": "check", "src": [OPERATOR], "dst": [PILOT], "users": ["admin"]}
        mode, covers = "ssh[1]: pilot SSH requires operator check mode as admin", "ssh[1]: source covers tag:pcpilot"
        for change, expected in (
                ({}, []), ({"src": [OTHER]}, [mode]), ({"action": "accept"}, [mode]), ({"action": None}, [mode]),
                ({"users": ["root"]}, [mode]), ({"users": ["admin", "root"]}, [mode]), ({"src": []}, [mode]),
                ({"src": [PILOT], "dst": ["tag:x"]}, [covers]), ({"src": [PILOT]}, [covers, mode]),
                ({"src": [OTHER], "dst": ["tag:x"], "action": "accept", "users": ["root"]}, []),
                ({"src": [OTHER], "dst": []}, [])):
            self.assert_findings(expected, {"grants": [], "ssh": [good, {**good, **change}]})
        self.assert_findings(["ssh[0]: pilot SSH requires operator check mode as admin"], {"grants": [], "ssh": [{"dst": [PILOT]}]})
        self.assert_findings(["ssh[0]: source covers tag:pcpilot"], {"grants": [], "ssh": [{"src": [PILOT]}]})

    def test_ssh_check_period(self):
        """Issue 154: admin SSH asks for a sign-in at least every 12 hours, which is also Tailscale's default."""
        good = {"action": "check", "src": [OPERATOR], "dst": [PILOT], "users": ["admin"]}
        finding = 'ssh[1]: pilot SSH allows a checkPeriod of at most "12h", in whole minutes or hours such as "90m", or "always"'
        for period in ("12h", "720m", "90m", "1h", "20m", "1m", "always"):
            self.assert_findings([], {"grants": [], "ssh": [good, {**good, "checkPeriod": period}]})
        # The finding names the accepted form, because "1h30m" is refused although it is shorter than 12 hours.
        for period in ("1h30m", "13h", "721m", "20h", "168h", "0m", "0h", "01h", "", "1", "h", "1H", "1h ", "1h\n", " 1h", "-1h", "0.5h", "1h0m",
                       "3600s", "1d", "\u0661h", "Always", "never", 1, 0, True, None, ["1h"], {}):
            self.assert_findings([finding], {"grants": [], "ssh": [good, {**good, "checkPeriod": period}]})
        # Tailscale reads keys without regard to case, and an alias can name the pilot.
        self.assert_findings([finding], {"grants": [], "hosts": {"alias": PILOT}, "SSH": [good, {
            **{key.upper(): item for key, item in good.items()}, "DST": ["alias"], "CHECKPERIOD": "13h"}]})
        with self.assertRaises(ValueError):
            policy.findings({"grants": [], "ssh": [{**good, "checkPeriod": "1h", "CheckPeriod": "13h"}]}, OPERATOR)
        # The period does not excuse another source, and a rule for another host may use any period.
        self.assert_findings(["ssh[1]: pilot SSH requires operator check mode as admin", finding],
                             {"grants": [], "ssh": [good, {**good, "src": [OTHER], "checkPeriod": "13h"}]})
        self.assert_findings([], {"grants": [], "ssh": [{**good, "dst": ["tag:x"], "checkPeriod": "168h"}]})

    def test_node_attributes(self):
        finding = ["nodeAttrs: unauthorized pilot/public attribute"]
        for entry, expected in (
                ({"target": ["tag:x"], "attr": ["funnel"]}, finding), ({"Target": ["tag:x"], "Attr": ["other", "funnel"]}, finding),
                ({"target": ["tag:x", PILOT], "attr": ["other"]}, finding), ({"target": ["tag:x"], "attr": ["other"]}, []),
                ({"target": [PILOT], "attr": []}, []), ({"target": [PILOT]}, []), ({"attr": ["other"]}, []), ({"attr": ["funnel"]}, finding)):
            self.assert_findings(expected, {"grants": [], "nodeAttrs": [entry]})

    def test_auto_approvers(self):
        finding = "autoApprovers: pilot must not auto-approve routes or exit nodes"
        for approvers, expected in (
                ({"exitNode": ["tag:x", PILOT]}, [finding]), ({"exitNode": ["tag:x"]}, []), ({"routes": {"10.0.0.0/8": ["tag:x"]}}, []),
                ({"routes": {"10.0.0.0/8": ["tag:x"], "10.1.0.0/16": ["tag:x", PILOT]}}, [finding]),
                ({"exitNode": [PILOT], "Routes": {"10.0.0.0/8": [PILOT]}}, [finding, finding]), ({}, [])):
            self.assert_findings(expected, {"grants": [], "autoApprovers": approvers})

    def test_tag_owners(self):
        pilot, deployer = (f"tagOwners: {tag} requires exactly {[owner]}"
                           for tag, owner in ((PILOT, "tag:pc-deployer"), ("tag:pc-deployer", OPERATOR)))
        for owners, expected in (
                ({PILOT: ["tag:pc-deployer"], "tag:pc-deployer": [OPERATOR], "tag:x": [OTHER]}, []),
                ({"TAG:PCPilot": [OPERATOR]}, [pilot]), ({"tag:pc-deployer": [OPERATOR, OTHER]}, [deployer]),
                ({PILOT: [], "tag:pc-deployer": []}, [pilot, deployer])):
            self.assert_findings(expected, {"grants": [], "TagOwners": owners})

    def test_covers_pilot(self):
        for value in (PILOT, "*", "autogroup:tagged", "autogroup:danger-all", "100.127.255.255", "0.0.0.0/0", "100.64.0.1/10", "::/0",
                      "fd7a:115c:a1e0:ffff::1", "::ffff:100.64.0.0", "::ffff:100.127.255.255"):
            self.assertIs(policy.covers_pilot(value), True, value)
        for value in ("tag:x", OPERATOR, "autogroup:member", "100.63.255.255", "100.128.0.0", "fd7a:115c:a1e1::1",
                      "::ffff:100.63.255.255", "::ffff:100.128.0.0"):
            self.assertIs(policy.covers_pilot(value), False, value)


class BaselineTests(unittest.TestCase):
    def plan(self, *extra, **flags):
        return {"resource_changes": [
            {"mode": "managed", "type": "tailscale_acl", "change": {"actions": ["no-op"], "after": {"acl": "live"}}},
            {"type": "tailscale_tailnet_settings", "change": {"actions": ["no-op"]}},
            {"type": "tailscale_dns_preferences", "change": {"actions": ["no-op"]}}, *extra], **flags}

    def assert_errors(self, expected, plan, text="live"):
        with self.subTest(plan=plan):
            self.assertEqual(policy.baseline_findings(plan, text, "live"), expected)

    def test_exact_read_only_baseline(self):
        self.assert_errors([], self.plan())
        self.assert_errors([], self.plan(errored=False, deferred_changes=[], complete=True))
        self.assert_errors(["baseline policy differs from the live policy"], self.plan(), text="live ")

    def test_changes_reads_and_missing_resources(self):
        diff = "baseline must have no resource diff or unrelated deployment changes"
        read = "baseline has unrelated data reads"
        lost = "baseline requires policy and settings in its no-diff plan"
        acl = "baseline plan does not preserve live policy"
        settings = {"type": "tailscale_tailnet_settings", "change": {"actions": ["no-op"]}}
        for extra, expected in (
                ({**settings, "mode": "data"}, [read]), ({**settings, "change": {"actions": ["update"]}}, [diff]),
                ({**settings, "change": {}}, [diff]), ({"type": settings["type"]}, [diff]), ({**settings, "type": "terraform_data"}, [diff]),
                ({"change": settings["change"]}, [diff]), ({**settings, "type": "tailscale_acl"}, [acl]),
                ({"type": "tailscale_acl", "change": {"actions": ["no-op"], "after": {"acl": "other"}}}, [acl]),
                ({"type": "tailscale_acl"}, [diff, acl])):
            self.assert_errors(expected, self.plan(extra))
        for missing in (0, 1):
            plan = self.plan()
            del plan["resource_changes"][missing]
            self.assert_errors([lost], plan)
        self.assert_errors([lost], {})

    def test_incomplete_plan(self):
        for flags in ({"errored": True}, {"deferred_changes": [{}]}, {"complete": False}):
            self.assert_errors(["baseline plan is incomplete"], self.plan(**flags))


class MainTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_main(self, *arguments, operator=OPERATOR):
        operator = [] if operator is None else ["--operator", operator]
        with patch.object(sys, "argv", ["policy-lint.py", *map(str, arguments), *operator]), \
                redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
            try:
                status = policy.main()
            except SystemExit as stop:
                status = stop.code
        return status, output.getvalue(), errors.getvalue()

    def write(self, name, value):
        path = self.root / name
        path.write_text(value if isinstance(value, str) else json.dumps(value))
        return path

    def baseline(self, live, **flags):
        text = live.read_text()
        return self.write("plan.json", {"resource_changes": [
            {"type": "tailscale_acl", "change": {"actions": ["no-op"], "after": {"acl": text}}},
            {"type": "tailscale_tailnet_settings", "change": {"actions": ["no-op"]}}], **flags})

    def test_enforcing_is_the_default(self):
        good, bad = FIXTURES / "policy-good.json", FIXTURES / "policy-allow-all.json"
        clean = (0, "policy-lint (enforcing): 0 finding(s)\n", "")
        self.assertEqual(self.run_main(good), clean)
        self.assertEqual(self.run_main(good, "--mode", "enforcing", "--operation", "apply"), clean)
        issues = policy.findings(fixture("policy-allow-all.json"), OPERATOR)
        self.assertTrue(issues)
        self.assertEqual(self.run_main(bad), (1, "\n".join([*issues, f"policy-lint (enforcing): {len(issues)} finding(s)\n"]), ""))

    def test_operator_must_be_a_login(self):
        for operator in ("octocat", "", "a@b@c", "user@example.com:22", "a user@example.com", "*@example.com", "@example.com", "a@"):
            with self.subTest(operator=operator):
                self.assertEqual(self.run_main(FIXTURES / "policy-good.json", operator=operator), (
                    2, "", "policy-lint: --operator must be a Tailscale login name@domain (tailnet_operator_login)\n"))

    def test_unreadable_policy(self):
        status, output, errors = self.run_main(self.write("policy.json", "{"))
        self.assertEqual((status, output), (2, ""))
        self.assertRegex(errors, r"\Apolicy-lint: Expecting .+\n\Z")
        status, output, errors = self.run_main(self.root / "absent.json")
        self.assertEqual((status, output), (2, ""))
        self.assertIn("absent.json", errors)
        self.assertEqual(self.run_main(self.write("policy.json", {"grants": [{}]})),
                         (2, "", "policy-lint: every rule requires nonempty src/dst arrays\n"))

    def test_report_only_needs_an_exact_read_only_baseline(self):
        live = FIXTURES / "policy-allow-all.json"
        report = (live, "--mode", "report-only")
        complete = (*report, "--baseline-plan", self.baseline(live), "--live-policy", live)
        issues = policy.findings(fixture("policy-allow-all.json"), OPERATOR)
        expected = (0, "\n".join([*issues, f"policy-lint (report-only): {len(issues)} finding(s)\n"]), "")
        self.assertEqual(self.run_main(*complete), expected)
        self.assertEqual(self.run_main(*complete, "--operation", "plan"), expected)
        refused = (2, "", "policy-lint: report-only requires a read-only no-diff baseline plan and live policy; apply/join forbidden\n")
        for arguments in ((*complete, "--operation", "apply"), (*complete, "--operation", "join"), report, complete[:-2], (*report, *complete[-2:])):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_main(*arguments), refused)
        self.baseline(live, complete=False)
        other = self.write("live.json", live.read_text() + " ")
        self.assertEqual(self.run_main(*complete[:-1], other), (
            2, "", "policy-lint: baseline policy differs from the live policy; baseline plan does not preserve live policy; baseline plan is incomplete\n"))

    def test_report_only_reports_a_policy_that_enforcing_refuses(self):
        live = self.write("policy.json", {"grants": [], "legacy": {}})
        self.assertEqual(self.run_main(live, "--mode", "report-only", "--baseline-plan", self.baseline(live), "--live-policy", live),
                         (0, "unsupported policy section\npolicy-lint (report-only): 1 finding(s)\n", ""))
        self.assertEqual(self.run_main(live), (2, "", "policy-lint: unsupported policy section\n"))

    def test_usage(self):
        good = FIXTURES / "policy-good.json"
        for arguments, operator, expected in (
                ((), OPERATOR, "the following arguments are required: policy"), ((good,), None, "the following arguments are required: --operator"),
                ((good, "--mode", "other"), OPERATOR, "argument --mode: invalid choice"),
                ((good, "--operation", "other"), OPERATOR, "argument --operation: invalid choice")):
            with self.subTest(arguments=arguments):
                status, output, errors = self.run_main(*arguments, operator=operator)
                self.assertEqual((status, output), (2, ""))
                self.assertIn(expected, errors)
        status, output, _ = self.run_main("--help", operator=None)
        self.assertEqual(status, 0)
        self.assertIn(policy.__doc__, output)


if __name__ == "__main__":
    unittest.main()
