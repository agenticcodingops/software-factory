"""Exercise the mutation gate with fixture output, without invoking mutmut."""

from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch


CI = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_mutation", CI / "check-mutation.py")
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class MutationGateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads((CI / "tests/fixtures/mutation-output.json").read_text(encoding="utf-8"))
        # A second guard, which passes unless a test changes it.
        self.other = {"stats": {"total": 4, "killed": 4, "survived": 0, "no_tests": 0}, "results": "", "accepted": {}}

    def run_gate(self):
        guards = {"plan-guard": self.fixture, "deny-list": self.other}
        settings = {"mutmut": {"also_copy": [], "pytest_add_cli_args": ["-p", "no:cacheprovider"]},
                    "guards": {name: {"tests": [f"test_{name}.py"], "accepted_survivors": guard["accepted"]}
                               for name, guard in guards.items()}}
        read_config = tomllib.loads

        def fake_run(command, *, cwd, **kwargs):
            config = read_config((cwd / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mutmut"]
            name = Path(*config.pop("source_paths")).stem
            self.assertEqual(config, {"also_copy": [], "pytest_add_cli_args": ["-p", "no:cacheprovider"],
                                      "pytest_add_cli_args_test_selection": [f"test_{name}.py"]})
            commands.append((name, command))
            if command == ["mutmut", "export-cicd-stats"]:
                output = cwd / "mutants/mutmut-cicd-stats.json"
                output.parent.mkdir()
                output.write_text(json.dumps(guards[name]["stats"]), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout=guards[name]["results"])

        commands = []
        with TemporaryDirectory() as temporary:
            summary = Path(temporary) / "summary.md"
            with patch.object(checker.tomllib, "loads", return_value=settings), \
                    patch.object(checker.subprocess, "run", side_effect=fake_run), \
                    patch.dict(checker.os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), \
                    redirect_stdout(StringIO()) as output:
                status = checker.main()
            # Every guard runs, also after another one failed.
            self.assertEqual(commands, [(name, command) for name in guards for command in (
                ["mutmut", "run", "--max-children", "4"],
                ["mutmut", "results"],
                ["mutmut", "export-cicd-stats"],
            )])
            report = summary.read_text(encoding="utf-8")
            self.assertIn(report.strip(), output.getvalue().replace("\n\n\n", "\n\n"))
        return status, report

    def test_reports_the_score_of_each_guard(self):
        status, report = self.run_gate()
        self.assertEqual(status, 0)
        self.assertRegex(report, r"(?s)plan-guard\.py\n\n\*\*Mutation score 33\.33%.*deny-list\.py\n\n\*\*Mutation score 100\.00%")

    def test_one_failing_guard_fails_the_run(self):
        for guard in (self.fixture, self.other):
            with self.subTest(guard=guard["results"]):
                guard["stats"]["total"] += 1
                status, report = self.run_gate()
                self.assertEqual(status, 1)
                self.assertEqual(report.count("Other mutation outcomes: 1"), 1)
                guard["stats"]["total"] -= 1

    def test_a_list_without_guards_is_refused(self):
        with patch.object(checker.tomllib, "loads", return_value={"mutmut": {}, "guards": {}}), \
                self.assertRaisesRegex(SystemExit, "lists no guards"):
            checker.main()

    def test_accepts_exact_reviewed_survivors_and_reports_raw_score(self):
        status, report = self.run_gate()
        self.assertEqual(status, 0)
        self.assertIn("Mutation score 33.33%", report)

    def test_rejects_unexpected_survivor(self):
        self.fixture["accepted"].pop(next(iter(self.fixture["accepted"])))
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertIn("Unexpected survivor: hosting.paperclip-hermes.tools.plan-guard.x_unknown_at__mutmut_8", report)

    def test_rejects_no_tests_even_with_only_accepted_survivors(self):
        self.fixture["stats"].update(killed=0, no_tests=1)
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertIn("Mutants with no tests: 1", report)

    def test_rejects_stale_entry_when_killed_or_missing(self):
        mutant = next(iter(self.fixture["accepted"]))
        self.fixture["results"] = self.fixture["results"].replace(f"    {mutant}: survived\n", "")
        for total, killed in ((3, 2), (2, 1)):
            with self.subTest(total=total, killed=killed):
                self.fixture["stats"].update(total=total, killed=killed, survived=1)
                status, report = self.run_gate()
                self.assertEqual(status, 1)
                self.assertIn(f"Stale accepted survivor: {mutant}", report)

    def test_rejects_unreadable_survivor_output(self):
        self.fixture["results"] = "unrecognized output\n"
        self.fixture["accepted"] = {}
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertIn("Survivor IDs do not match the exported survivor count", report)

    def test_rejects_other_outcomes(self):
        self.fixture["stats"]["total"] += 1
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertIn("Other mutation outcomes: 1", report)

    def test_rejects_empty_run(self):
        self.fixture.update(stats=dict.fromkeys(self.fixture["stats"], 0), results="", accepted={})
        status, report = self.run_gate()
        self.assertEqual(status, 1)
        self.assertIn("Mutmut generated no mutants", report)

    def test_requires_one_line_reasons(self):
        for reason in ("", "  ", "first\nsecond", None):
            with self.subTest(reason=reason):
                self.fixture["accepted"][next(iter(self.fixture["accepted"]))] = reason
                with self.assertRaisesRegex(SystemExit, "one-line reason"):
                    self.run_gate()

    def test_every_guard_has_existing_tests_and_documented_survivors(self):
        documented, guard = {}, None
        for line in (CI / "guard-mutation.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("### "):
                guard = documented.setdefault(line.removeprefix("### "), {})
            elif line.startswith("| `"):
                function, numbers, reason = (cell.strip() for cell in line.split("|")[1:-1])
                for number in numbers.split(", "):
                    guard[f"x_{function.strip('`')}__mutmut_{number}"] = reason
        guards = tomllib.loads((CI / "mutation.toml").read_text(encoding="utf-8"))["guards"]
        self.assertEqual(set(guards), {"plan-guard", "policy-lint", "deny-list", "check-mock-plans"})
        self.assertEqual(set(documented), set(guards))
        for name, settings in guards.items():
            with self.subTest(guard=name):
                self.assertTrue((CI.parent / f"hosting/paperclip-hermes/tools/{name}.py").is_file())
                self.assertTrue(settings["tests"])
                for path in settings["tests"]:
                    self.assertTrue((CI.parent / path.partition("::")[0]).is_file(), path)
                self.assertEqual(settings["accepted_survivors"], {
                    f"hosting.paperclip-hermes.tools.{name}.{mutant}": reason for mutant, reason in documented[name].items()})


if __name__ == "__main__":
    unittest.main()
