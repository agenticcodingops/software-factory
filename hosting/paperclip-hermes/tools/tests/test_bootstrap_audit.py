"""sf-bootstrap.sh audit: what stayed behind is found, a normal state is not, and an unread answer is never clean."""
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import fcntl
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import azure_cli

TOOLS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("audit_bootstrap", TOOLS.parent / "bootstrap/bootstrap.py")
b = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b)
WORLD = json.loads((Path(__file__).resolve().parent / "fixtures/audit.json").read_text(encoding="ascii"))
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
VAULT, TARGET = "vault-subscription", "target-subscription"
VAULT_GROUP = f"/subscriptions/{VAULT}/resourceGroups/rg-example-vault"
TARGET_GROUP = f"/subscriptions/{TARGET}/resourceGroups/rg-example"
READS = {"role assignment list", "group exists", "vm list", "vm show", "rest"}


def at(**delta):
    return (NOW + timedelta(**delta)).isoformat()


def role(name, scope, principal, title, kind="User"):
    return {"id": f"{scope}/providers/Microsoft.Authorization/roleAssignments/{name}", "scope": scope, "principalId": principal,
            "principalType": kind, "roleDefinitionName": title, "createdOn": "2026-11-29T08:00:00+00:00",
            "roleDefinitionId": f"/subscriptions/{TARGET}/providers/Microsoft.Authorization/roleDefinitions/role-{title}"}


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(b, "_utcnow", return_value=NOW))
        b.OUTPUT_FAILED = False
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.world, self.calls = copy.deepcopy(WORLD), []
        self.roles, self.tags = self.world["azure"]["roles"], self.world["azure"]["tags"]

    def az(self, args, **_):
        words, azure = args[1:], self.world["azure"]
        azure_cli.check(words)
        command = azure_cli.command(words)
        self.assertIn(command, READS)
        self.calls.append(command)
        def option(name):
            return words[words.index(name) + 1]
        if command == "role assignment list":
            answer = azure["roles"].get(option("--subscription"))
        elif command == "group exists":
            answer = azure.get("group_exists", True)
        elif command == "vm list":
            answer = [{"id": option("--resource-group")}] if option("--resource-group") in azure["tags"] else []
        elif command == "vm show":
            answer = {"id": "/vm/" + option("--ids"), "tags": azure["tags"][option("--ids")]}
        else:
            self.assertEqual(option("--method"), "get")
            answer = azure["logic_apps"]
        return subprocess.CompletedProcess(args, 1 if answer is None else 0, json.dumps(answer).encode(), b"")

    def audit(self, *args):
        """(exit code, the lines of the report)"""
        for name, value in self.world["private"].items():
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value))
        before = {path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        output, code = io.StringIO(), 0
        with patch.object(b.subprocess, "run", side_effect=self.az), patch.object(b.sys, "argv", ["bootstrap", "audit", "--instance-dir", str(self.home), *args]), \
                patch.object(b.ctypes, "CDLL"), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                b.cli()
            except SystemExit as stop:
                code = stop.code
        self.assertEqual({path: path.read_bytes() for path in self.home.rglob("*") if path.is_file()}, before)
        self.assertNotIn("APPLY ", output.getvalue())
        return code, [line for line in output.getvalue().splitlines() if not line.startswith("READ ")]

    def found(self, *parts):
        code, lines = self.audit()
        found = [line for line in lines if line.startswith("FOUND: ")]
        self.assertEqual((code, len(found)), (1, 1), lines)
        for part in parts:
            self.assertIn(part, found[0])
        return found[0]

    def clean(self):
        code, lines = self.audit()
        self.assertEqual(code, 0, lines)
        self.assertRegex(lines[-1], r"^AUDIT: [0-9]+ CLEAN, 0 FOUND, 0 NOT KNOWN\.")

    def test_a_normal_installation_is_clean(self):
        # The fixture holds what must not be reported: the Owner role of the operator, another person on the subscription, a role from
        # a management group, the Logic App of the budget webhook, an ended maintenance time and a server without tags to end.
        self.clean()
        self.assertEqual(self.calls.count("role assignment list"), 2)

    def test_other_normal_states_are_clean(self):
        def one_subscription():
            text = json.dumps(self.world).replace(TARGET, VAULT)
            self.world = json.loads(text)
            self.world["azure"]["roles"] = {VAULT: [r for answer in WORLD["azure"]["roles"].values()
                                                    for r in json.loads(json.dumps(answer).replace(TARGET, VAULT))]}
        def no_webhook():
            self.roles[TARGET] = [r for r in self.roles[TARGET] if "Deallocator" not in r["roleDefinitionName"]]
            self.world["azure"]["logic_apps"] = None
        def no_server():
            self.tags.clear()
        def open_window():
            self.tags["rg-example"].update({"sf-recovery-sha": "b" * 40, "sf-recovery-until": at(hours=24), "sf-maintenance-until": at(hours=2),
                                            "expires": at(days=30)})
        def expired_server():
            self.tags["rg-example"].update({"expires": at(days=-3)})
        def second_target():
            self.world["private"]["config/instance.tfvars.json"]["targets"]["second"] = {
                "subscription_resource_id": "/subscriptions/" + TARGET, "resource_group_name": "rg-second"}
        def role_of_a_vault_move():
            new = role("moved", VAULT_GROUP, "old-identity", "Reader", "ServicePrincipal")
            self.roles[VAULT].append(new)
            self.world["private"][b.TRUST_DEALLOCATOR_ROLES]["oldstate"] = {"accepted_role_ids": [], "role_assignment_ids": [new["id"]]}
        for change in (one_subscription, no_webhook, no_server, open_window, expired_server, second_target, role_of_a_vault_move):
            with self.subTest(change.__name__):
                self.world = copy.deepcopy(WORLD)
                self.roles, self.tags = self.world["azure"]["roles"], self.world["azure"]["tags"]
                change()
                self.clean()

    def test_a_temporary_role_that_stayed_is_found_with_its_command(self):
        left = role("left", VAULT_GROUP, "operator", "Key Vault Secrets Officer")
        self.roles[VAULT].append(left)
        line = self.found("Key Vault Secrets Officer for your own user on " + VAULT_GROUP, "created 2026-11-29T08:00:00+00:00",
                          f"az role assignment delete --ids {left['id']} --subscription {VAULT}")
        self.assertNotIn("operator", line)  # no ID of a person
        self.assertIn("If the last trust --apply stopped early, run it again", self.audit()[1][-1])

    def test_a_role_that_the_design_does_not_have_is_found(self):
        cases = {"in a group, with another case": (TARGET, role("x", TARGET_GROUP.lower() + "/providers/p/t/n", "stranger", "Reader")),
                 "an identity on the subscription": (TARGET, role("x", "/subscriptions/" + TARGET, "plan-identity", "Contributor", "ServicePrincipal")),
                 "our role for a deleted identity": (TARGET, role("x", "/subscriptions/" + TARGET, "deleted", "example SF Authorization Reader", "ServicePrincipal")),
                 "the webhook role without its Logic App": (TARGET, role("x", TARGET_GROUP, "deleted", "example SF VM Deallocator", "ServicePrincipal")),
                 "a deleted role": (VAULT, dict(role("x", VAULT_GROUP, "stranger", "x"), roleDefinitionName=None))}
        for case, (subscription, extra) in cases.items():
            with self.subTest(case):
                self.world["azure"]["roles"] = self.roles = copy.deepcopy(WORLD["azure"]["roles"])
                self.roles[subscription].append(extra)
                self.found("The design does not have this role", "--ids " + extra["id"])

    def test_a_group_whose_name_only_starts_like_ours_is_not_ours(self):
        self.roles[TARGET].append(role("x", TARGET_GROUP + "-other", "stranger", "Owner"))
        self.clean()

    def test_a_cut_off_run_is_found_once_with_the_cleanup_command(self):
        left = role("left", VAULT_GROUP, "operator", "Storage Blob Data Contributor")
        self.roles[VAULT].append(left)
        self.world["private"]["assignments.json"] = [{"id": left["id"], "subscription": VAULT}]
        self.world["private"]["locks.json"] = [{"id": "lock", "subscription": VAULT, "properties": {}}]
        self.found("1 temporary roles and 1 storage locks", "sf-bootstrap.sh cleanup --apply")

    def test_a_bootstrap_command_that_works_now_is_not_reported(self):
        now = role("now", VAULT_GROUP, "operator", "Storage Blob Data Contributor")
        self.roles[VAULT].append(now)
        # The lists of the command that works. The cleanup at the end of audit must not name them.
        self.world["private"]["assignments.json"] = [{"id": now["id"], "subscription": VAULT}]
        self.world["private"]["locks.json"] = [{"id": "lock", "subscription": VAULT, "properties": {}}]
        with open(self.home / ".bootstrap.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            code, lines = self.audit()
        self.assertEqual((code, self.calls), (1, []))
        self.assertIn("Another bootstrap command works now", lines[0])
        self.assertEqual(len(lines), 1)

    def test_tags_past_their_end_or_malformed_are_found(self):
        finish = "gh workflow run ph-deploy.yml --repo sample/instance --ref main -f target=primary"
        delete = "az tag update --resource-id /vm/rg-example --operation Delete --tags "
        cases = (({"sf-recovery-sha": "b" * 40, "sf-recovery-until": at(minutes=-1)}, "the recovery window ended", finish + " -f finalize_handoff=true"),
                 ({"sf-recovery-until": at(hours=1)}, "only the tag sf-recovery-until", finish + " -f finalize_handoff=true"),
                 ({"sf-recovery-sha": "b" * 40}, "only the tag sf-recovery-sha", finish + " -f finalize_handoff=true"),
                 ({"sf-recovery-sha": "b" * 40, "sf-recovery-until": "soon"}, "the tag sf-recovery-until has a value that no run writes", delete + "sf-recovery-until=soon"),
                 ({"sf-recovery-sha": "main", "sf-recovery-until": at(hours=1)}, "the tag sf-recovery-sha has", delete + "sf-recovery-sha=main"),
                 ({"SF-Maintenance-Until": "2026-11-30T12:00:00"}, "the tag sf-maintenance-until has", delete + "sf-maintenance-until="),
                 ({"expires": "never"}, "the tag expires has", "Write a new date with: " + finish),
                 ({"sf-approved-sha": "main"}, "the tag sf-approved-sha has", "stop and report"),
                 ({"sf-delivery-recipient": "x"}, "the tag sf-delivery-recipient has", "stop and report"))
        for tags, text, command in cases:
            with self.subTest(tags):
                self.tags["rg-example"] = tags
                self.found("Tags, target primary", text, command)

    def test_a_date_that_is_too_late_asks_for_the_clock_and_deletes_nothing(self):
        # With a clock that is 10 minutes late, an open window looks like this.
        for tags, action in (({"sf-recovery-sha": "b" * 40, "sf-recovery-until": at(hours=24, minutes=10)}, "stop and report it"),
                             ({"sf-maintenance-until": at(hours=2, minutes=10)}, "stop and report it"),
                             ({"expires": at(days=30, minutes=10)}, "write a new date with: gh workflow run ph-deploy.yml")):
            with self.subTest(tags):
                self.tags["rg-example"] = tags
                line = self.found("has a date that is too late", "Check the clock of this computer and run audit again", action)
                self.assertNotIn("Delete", line)

    def test_the_drill_server_is_audited_too(self):
        self.world["private"]["config/targets/drill.json"] = {"is_drill": True, "status": "active", "resource_group_name": "rg-example-drill",
                                                              "subscription_resource_id": "/subscriptions/" + VAULT}
        self.tags["rg-example-drill"] = {"sf-maintenance-until": "soon"}
        self.found("Tags, target drill", "--subscription " + VAULT)

    def test_an_unread_answer_is_never_clean(self):
        def refused():
            self.roles[VAULT] = None
        def empty():
            self.roles[VAULT] = []
        def of_another_directory():
            self.roles[VAULT] = [role("x", "/subscriptions/" + VAULT, "stranger", "Owner")]
        def logic_apps():
            self.world["azure"]["logic_apps"] = None
        def tags():
            self.world["azure"]["group_exists"] = None
        for change in (refused, empty, of_another_directory, logic_apps, tags):
            with self.subTest(change.__name__):
                self.world = copy.deepcopy(WORLD)
                self.roles, self.tags = self.world["azure"]["roles"], self.world["azure"]["tags"]
                change()
                code, lines = self.audit()
                self.assertEqual(code, 1)
                self.assertEqual([line.split(":")[0] for line in lines].count("NOT KNOWN"), 1, lines)
                self.assertIn(" 0 FOUND, 1 NOT KNOWN.", lines[-2])
                self.assertIn("could not read everything", lines[-1])

    def test_an_unread_point_does_not_hide_a_finding(self):
        self.world["azure"]["logic_apps"] = None
        self.roles[TARGET].append(role("x", TARGET_GROUP, "stranger", "Owner"))
        code, lines = self.audit()
        self.assertEqual(code, 1)
        self.assertIn(" 1 FOUND, 1 NOT KNOWN.", lines[-2])

    def test_audit_needs_the_recorded_roles_and_refuses_apply(self):
        code, lines = self.audit("--apply")
        self.assertEqual((code, lines), (1, ["REFUSED: audit only reads: leave out --apply"]))
        del self.world["private"][b.TRUST_DEALLOCATOR_ROLES]["examplestate"]["role_assignment_ids"]
        code, lines = self.audit()
        self.assertEqual(code, 1)
        self.assertIn("Run trust --apply with this release", lines[0])
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
