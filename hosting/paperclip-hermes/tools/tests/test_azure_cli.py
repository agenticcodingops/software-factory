"""Every `az` command that the product runs must exist in the real Azure CLI (tools/README.md, "Azure CLI snapshot")."""

from pathlib import Path
import sys
import unittest

import azure_cli
import azure_cli_calls

FIXTURES = Path(__file__).resolve().parent / "fixtures"
for name in ("deploy", "restore", "move", "vaultmove"):
    sys.path.insert(0, str(FIXTURES / name))
import move_world  # noqa: E402
import restore_world  # noqa: E402
import vault_world  # noqa: E402
import world  # noqa: E402

REFRESH = "refresh fixtures/azure-cli.json as tools/README.md says, or fix the command"


class SourceCommands(unittest.TestCase):
    def setUp(self):
        self.calls, self.transports = {}, {}
        for path in azure_cli_calls.SOURCES:
            self.calls[path.name], self.transports[path.name] = azure_cli_calls.calls(path.read_text(encoding="utf-8"))

    def test_the_real_cli_accepts_every_command(self):
        for name, found in self.calls.items():
            for line, words in found:
                with self.subTest(file=name, line=line):
                    self.assertIsNone(azure_cli.problem(words), REFRESH)

    def test_the_transports_add_only_global_options(self):
        accepted = {name for aliases in azure_cli.snapshot()["global_options"] for name in aliases}
        added = {word for found in self.transports.values() for _, words in found for word in words if word.startswith("-")}
        self.assertEqual(added, {"--only-show-errors", "--output"})
        self.assertLessEqual(added, accepted)

    def test_the_scan_finds_the_commands_and_the_snapshot_has_no_others(self):
        used = {azure_cli.command(words) for found in self.calls.values() for _, words in found}
        self.assertEqual(used, set(azure_cli.snapshot()["commands"]))
        self.assertGreater(len(self.calls["bootstrap.py"]), 60)
        self.assertGreater(sum(map(len, self.calls.values())), 110)
        self.assertEqual([name for name, found in self.transports.items() if found], ["bootstrap.py", "alert-app.py", "azure.py", "selftest.py"])


class SnapshotTests(unittest.TestCase):
    def test_it_refuses_what_the_real_cli_refuses(self):
        for line, reason in {
                "storage account create --name a --resource-group g --default-to-oauth-authentication true": "unrecognized arguments",
                "storage blob show --container-name c --name n --version-id v": "unrecognized arguments",
                "ad app list --subscription s": "unrecognized arguments",
                "keyvault secret set --vault-name v --file f": "required: keyvault secret set --name",
                "storage container generate-sas --name n": "is not in the snapshot",
                "account show extra": "is not in the snapshot"}.items():
            with self.subTest(line):
                self.assertIn(reason, azure_cli.problem(line.split()))
        for line in ("group list -o json", "storage blob list -c backups --account-name=a", "rest --uri u -m get"):
            with self.subTest(line):
                self.assertIsNone(azure_cli.problem(line.split()))

    def test_the_fakes_refuse_it_too(self):
        for fake in (world.DeployWorld, restore_world.RestoreWorld, restore_world.TeardownWorld, move_world.MoveMixin, vault_world.VaultWorld):
            with self.subTest(fake=fake.__name__), self.assertRaisesRegex(AssertionError, "fake az: unrecognized arguments"):
                fake.az(None, "vm", "list", "--no-such-option", "x")


class ScanTests(unittest.TestCase):
    def words(self, body):
        return [words for _, words in azure_cli_calls.calls("def f(self, x, *args):\n    " + body.replace("\n", "\n    ") + "\n")[0]]

    def test_it_follows_how_the_code_builds_a_command(self):
        value = azure_cli_calls.VALUE
        for body, expected in {
                "az('group', 'show', '--name', x)": ["group", "show", "--name", value],
                "self.az('vm', 'show', *(['--ids', x] if x else ['--name', x]))": ["vm", "show", "--ids", value, "--name", value],
                "common = ['--name', x]\nitems = ['vm', 'list', *common]\nif x:\n    items += ['--query', x]\nazure.az(*items)":
                    ["vm", "list", "--name", value, "--query", value],
                "az('tag', 'update', '--tags', *[k + '=' for k in x])": ["tag", "update", "--tags", value],
                "subprocess.run(['az', 'login', '--tenant', x])": ["login", "--tenant", value],
                "self.run('az', 'account', 'show')": ["account", "show"]}.items():
            with self.subTest(body):
                self.assertEqual(self.words(body), [expected])

    def test_it_refuses_a_command_that_it_cannot_read(self):
        for body in ("az(*x)", "call = azure.az\ncall('vm', 'list')", "retry(self.az, 'vm', 'list')"):
            with self.subTest(body), self.assertRaisesRegex(ValueError, "azure_cli_calls.py can read"):
                self.words(body)


if __name__ == "__main__":
    unittest.main()
