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

    def run_gate(self):
        settings = {"tool": {"mutmut": {"also_copy": []}},
                    "plan_guard": {"accepted_survivors": self.fixture["accepted"]}}

        def fake_run(command, *, cwd, **kwargs):
            if command == ["mutmut", "export-cicd-stats"]:
                output = cwd / "mutants/mutmut-cicd-stats.json"
                output.parent.mkdir()
                output.write_text(json.dumps(self.fixture["stats"]), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout=self.fixture["results"])

        with TemporaryDirectory() as temporary:
            summary = Path(temporary) / "summary.md"
            with patch.object(checker.tomllib, "loads", return_value=settings), \
                    patch.object(checker.subprocess, "run", side_effect=fake_run) as runner, \
                    patch.dict(checker.os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), \
                    redirect_stdout(StringIO()) as output:
                status = checker.main()
            self.assertEqual([call.args[0] for call in runner.call_args_list], [
                ["mutmut", "run", "--max-children", "4"],
                ["mutmut", "results"],
                ["mutmut", "export-cicd-stats"],
            ])
            report = summary.read_text(encoding="utf-8")
            self.assertIn(report, output.getvalue())
        return status, report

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

    def test_allowlist_matches_documented_ids_and_reasons(self):
        documented = {}
        for line in (CI / "plan-guard-mutation.md").read_text(encoding="utf-8").splitlines():
            if line.startswith("| `"):
                function, numbers, reason = (cell.strip() for cell in line.split("|")[1:-1])
                for number in numbers.split(", "):
                    mutant = f"hosting.paperclip-hermes.tools.plan-guard.x_{function.strip('`')}__mutmut_{number}"
                    documented[mutant] = reason
        self.assertTrue(documented)
        accepted = tomllib.loads((CI / "mutation.toml").read_text(encoding="utf-8"))["plan_guard"]["accepted_survivors"]
        self.assertEqual(accepted, documented)


if __name__ == "__main__":
    unittest.main()
