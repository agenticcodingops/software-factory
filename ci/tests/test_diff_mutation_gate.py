"""Run the whole diff mutation gate on small repositories, with recorded mutmut output instead of mutmut.

sf-diff-mutation-selftest.yml runs the same scenarios with the real tool.
"""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import yaml

CI = Path(__file__).resolve().parents[1]
sys.path.append(str(CI))

import diff_mutation_fixture as fixture  # noqa: E402
from diff_mutation import GateError, cli  # noqa: E402

WORKFLOW = CI.parent / ".github/workflows/sf-diff-mutation.yml"
RECORDED = json.loads((CI / "tests/fixtures/diff-mutation-mutmut.json").read_text(encoding="utf-8"))
BASE = {path: (fixture.FIXTURES / "base" / path).read_text(encoding="utf-8")
        for path in ("risk-map.json", "ci/diff-mutation.toml", "src/shop/price.py")}
CHANGED = (fixture.FIXTURES / "change/src/shop/price.py").read_text(encoding="utf-8")
SURVIVOR = "shop.price.x_discount__mutmut_{}#{}"
KEYS = ("c7dbfed7", "c52a4d96", "95481acb", "058eee0a", "f9f7b443", "3725b702")


class Replay:
    """Answer the commands of the mutmut adapter from a recording."""

    def __init__(self, recording, versions="3.11.18 3.9.0 8.4.2", statuses=None):
        self.recording, self.versions, self.statuses, self.commands = recording, versions, statuses or {}, []

    def __call__(self, seconds):
        self.seconds = seconds
        return self.execute

    def execute(self, command, cwd, name, stdin=""):
        self.commands.append((name, command))
        self.files = {path: Path(cwd, path).read_text(encoding="utf-8") for path in ("src/shop/price.py", "pyproject.toml")
                      if Path(cwd, path).exists()}
        if name == "version check":
            return self.versions
        if name == "mutant list":
            return json.dumps({path: self.recording["plan"][path] for path in json.loads(stdin)})
        if name == "mutmut run":
            for path, statuses in self.recording["statuses"].items():
                meta = Path(cwd, "mutants", path + ".meta")
                meta.parent.mkdir(parents=True)
                meta.write_text(json.dumps({"exit_code_by_key": {**statuses, **self.statuses}}), encoding="utf-8")
        return ""


class GateTestCase(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.repo = self.folder / "repo"

    def git(self, *arguments):
        return subprocess.run(["git", "-C", str(self.repo), *arguments], check=True, text=True, stdout=subprocess.PIPE,
                              env={**os.environ, **fixture.IDENTITY}).stdout.strip()

    def commit(self, files):
        for path, content in files.items():
            file = self.repo / path
            if content is None:
                file.unlink()
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
        self.git("add", "--all", "--force")
        self.git("commit", "--quiet", "--allow-empty", "--message", "change")
        return self.git("rev-parse", "HEAD")

    def change(self, files, before=None):
        """Make a repository from the base fixture, and return its base commit and the commit of the change."""
        self.repo.mkdir()
        self.git("init", "--quiet", "--template=")
        base = self.commit({**BASE, **(before or {})})
        return base, self.commit(files)

    def gate(self, commits, *options, replay=None):
        replay = replay or Replay(RECORDED["strong"])
        output = StringIO()
        files = {name: str(self.folder / name) for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
        with patch.object(cli, "Runner", replay), patch.dict(os.environ, files), redirect_stdout(output):
            status = cli.main(["--repo", str(self.repo), "--base", commits[0], "--head", commits[1],
                               "--output-dir", str(self.folder / "out"), "--tool-env", str(self.folder), *options])
        self.log, self.replay = output.getvalue(), replay
        result = json.loads((self.folder / "out" / cli.RESULT).read_text(encoding="utf-8"))
        # Only a problem can fail the gate, and every problem does.
        self.assertEqual(status, int(bool(result["problems"])))
        self.assertEqual(result["verdict"] == "fail", bool(result["problems"]))
        self.assertTrue(result["reason"])
        return result

    def assert_fails(self, result, text):
        self.assertEqual(result["verdict"], "fail")
        self.assertIn(text, result["reason"])

    def assert_skipped(self, result, case, reason):
        self.assertEqual(result["verdict"], "not_applicable")
        self.assertEqual([(row["case"], row["reason"]) for row in result["skipped"]], [(case, reason)])
        self.assertIn(case, result["reason"])
        self.assertEqual(self.replay.commands, [])


class ScenarioTests(GateTestCase):
    def test_the_scenarios_of_the_self_test(self):
        for name, scenario in fixture.SCENARIOS.items():
            with self.subTest(name=name):
                self.repo = self.folder / name
                commits = fixture.make(name, self.repo)
                recording = RECORDED[name if name in ("weak", "accepted") else "strong"]
                result = self.gate(commits, replay=Replay(recording))
                self.assertEqual(fixture.check(name, result, scenario["exit"]), [])

    def test_the_check_of_a_scenario_refuses_another_verdict(self):
        weak = self.gate(fixture.make("weak", self.repo), replay=Replay(RECORDED["weak"]))
        self.assertEqual(fixture.check("weak", weak, 1), [])
        self.assertEqual(len(fixture.check("weak", weak, 0)), 1)
        self.assertEqual(len(fixture.check("strong", weak, 1)), 4)

    def test_the_self_test_runs_every_scenario(self):
        workflow = yaml.safe_load(WORKFLOW.with_name("sf-diff-mutation-selftest.yml").read_text(encoding="utf-8"))
        self.assertEqual(workflow["jobs"]["scenario"]["strategy"]["matrix"]["scenario"], list(fixture.SCENARIOS))
        self.assertEqual({scenario["verdict"] for scenario in fixture.SCENARIOS.values()}, {"pass", "fail", "not_applicable"})


class ResultTests(GateTestCase):
    def test_only_the_changed_function_is_mutated(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        result = self.gate(commits)
        names = [f"shop.price.x_discount__mutmut_{number}" for number in range(1, 7)]
        self.assertEqual(self.replay.commands[-1], ("mutmut run", [str(self.folder / "bin/mutmut"), "run", *names]))
        self.assertEqual(result["selection"], {"python": "function-scoped"})
        self.assertEqual((result["counts"]["killed"], result["counts"]["total"]), (6, 6))

    def test_the_change_cannot_tell_mutmut_to_look_away(self):
        settings = '[tool.mutmut]\ndo_not_mutate = ["*"]\n'
        rules = {"risk-map.json": BASE["risk-map.json"].replace('"README.md"', '"*.toml"')}
        code = CHANGED.replace("total * 9 // 10", "total * 9 // 10  # pragma: no mutate")
        self.gate(self.change({"src/shop/price.py": code, "pyproject.toml": settings}, before=rules))
        self.assertIn("# pragma: no-mutate", self.replay.files["src/shop/price.py"])
        self.assertNotIn("do_not_mutate", self.replay.files["pyproject.toml"])
        self.assertIn('source_paths = ["src/shop/price.py"]', self.replay.files["pyproject.toml"])

    def test_the_result_and_the_outputs(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={SURVIVOR.format(2, "").strip("#"): 0}))
        wanted = {"schema_version": 1, "evidence": "diff-mutation", "verdict": "pass", "base_sha": commits[0], "head_sha": commits[1],
                  "merge_base_sha": commits[0], "tier": "T2", "effective_tier": "T2", "floor": 70.0, "score": 83.33,
                  "strict_score": 83.33, "level": "exhaustive", "mutants_run": 6, "mutants_planned": 6, "seed": commits[1],
                  "tool_versions": {"python": "3.11.18", "mutmut": "3.9.0", "pytest": "8.4.2"}}
        self.assertEqual({key: result[key] for key in wanted}, wanted)
        self.assertEqual(result["survivors"], [{
            "key": SURVIVOR.format(2, KEYS[1]), "path": "src/shop/price.py", "line": 7, "tier": "T2", "outcome": "survived",
            "mutator": "if member and total >= MEMBER_LIMIT: → if member and total > MEMBER_LIMIT:"}])
        self.assertEqual(result["files"][0]["counts"], result["counts"])
        summary = (self.folder / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8")
        for text in ("pass", "83.33%", "70.00%", "src/shop/price.py:7", KEYS[1], "exhaustive, 6 of 6 mutants", *commits, "mutmut 3.9.0"):
            self.assertIn(text, summary)
        self.assertEqual((self.folder / "GITHUB_OUTPUT").read_text(encoding="utf-8"),
                         f"verdict=pass\nscore=83.33\nresult-path={(self.folder / 'out' / cli.RESULT).resolve()}\n")

    def test_the_tier_of_the_file_decides_the_floor(self):
        t3 = BASE["risk-map.json"].replace('"paths": ["src/**"], "tier": "T2"', '"paths": ["src/**"], "tier": "T3"')
        commits = self.change({"src/shop/price.py": CHANGED}, before={"risk-map.json": t3})
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={"shop.price.x_discount__mutmut_2": 0}))
        self.assertEqual((result["tier"], result["floor"], result["verdict"]), ("T3", 85.0, "fail"))
        self.assertIn("T3: 1 of 6 mutants were not detected and are not accepted", result["problems"])

    def test_timeouts_are_shown_apart_and_limited(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        slow = {f"shop.price.x_discount__mutmut_{number}": -24 for number in (1, 2)}
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses=slow))
        self.assertEqual((result["counts"]["timeout"], result["score"], result["strict_score"]), (2, 100.0, 66.66))
        self.assert_fails(result, "2 of 6 detected mutants timed out")

    def test_a_large_change_is_sampled_with_the_recorded_seed(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        with patch.object(cli.rules, "sample", wraps=lambda mutants, limit, seed: mutants[:4]) as sample:
            result = self.gate(commits, "--seed", "7")
        self.assertEqual(sample.call_args.args[1:], (300, "7"))
        self.assertEqual((result["level"], result["mutants_run"], result["mutants_planned"], result["seed"]), ("sampled", 4, 6, "7"))
        self.assertEqual(len(self.replay.commands[-1][1]), 2 + 4)

    def test_changed_code_without_mutants_is_named_next_to_mutated_code(self):
        result = self.gate(self.change({"src/shop/price.py": CHANGED.replace("LIMIT = 100", "LIMIT = 120")}))
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["not_mutated"], [{"path": "src/shop/price.py", "code": "code outside a function, line 3"}])


class ScopeTests(GateTestCase):
    def test_a_change_of_lower_tiers_does_not_apply(self):
        result = self.gate(self.change({"README.md": "New\n", "tests/test_a.py": "def test_a(): pass\n"}))
        self.assertEqual((result["verdict"], result["reason"]), ("not_applicable", "no T2 or T3 path changed"))

    def test_a_path_without_a_rule_is_t3_and_cannot_be_excluded(self):
        settings = BASE["ci/diff-mutation.toml"].replace('["tests/**"]', '["**"]') \
            + '[[exclude]]\npaths = ["**"]\nreason = "Everything."\n'
        result = self.gate(self.change({"new.sh": "true\n"}, before={"ci/diff-mutation.toml": settings}))
        self.assertEqual(result["effective_tier"], "T3")
        self.assert_fails(result, "new.sh: no mutation tool supports this file")

    def test_an_exclusion_of_the_risk_map_counts(self):
        result = self.gate(self.change({"ci/other.toml": "a = 1\n"}))
        self.assert_skipped(result, "excluded by the risk map", "exclusion 1: A settings file has no code to mutate.")

    def test_an_exclusion_of_the_config_counts_only_from_the_base_commit(self):
        settings = BASE["ci/diff-mutation.toml"] + '[[exclude]]\npaths = ["src/*.cs"]\nreason = "No adapter yet."\n'
        commits = self.change({"src/a.cs": "class A {}\n"}, before={"ci/diff-mutation.toml": settings})
        self.assert_skipped(self.gate(commits), "excluded by the config", "No adapter yet.")

        self.repo = self.folder / "second"
        self.assert_fails(self.gate(self.change({"src/a.cs": "class A {}\n", "ci/diff-mutation.toml": settings})),
                          "src/a.cs: no mutation tool supports this file")

    def test_a_change_cannot_relax_its_own_policy(self):
        loose = 'version = 1\ntest_files = ["src/**"]\n'
        strict = "version = 1\nmax_timeout_share = 0.1\nmax_mutants = 100\n[floors]\nT2 = 90\n"
        commits = self.change({"src/shop/price.py": CHANGED, "ci/diff-mutation.toml": loose}, before={"ci/diff-mutation.toml": strict})
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={"shop.price.x_discount__mutmut_2": 0}))
        self.assert_fails(result, "T2: score 83.33% is below the floor of 90.00%")

    def test_a_low_floor_in_the_change_is_refused(self):
        loose = BASE["ci/diff-mutation.toml"].replace("T2 = 70", "T2 = 10")
        self.assert_fails(self.gate(self.change({"src/shop/price.py": CHANGED, "ci/diff-mutation.toml": loose})), "minimum of ADR 0002")

    def test_a_repository_without_a_config_gets_the_built_in_policy(self):
        self.repo.mkdir()
        self.git("init", "--quiet", "--template=")
        base = self.commit({path: BASE[path] for path in ("risk-map.json", "src/shop/price.py")})
        self.assertEqual(self.gate((base, self.commit({"src/shop/price.py": CHANGED})))["floor"], 70.0)

    def test_the_risk_map_of_the_base_commit_decides(self):
        low = BASE["risk-map.json"].replace('"paths": ["src/**"], "tier": "T2"', '"paths": ["src/**"], "tier": "T0"')
        result = self.gate(self.change({"src/a.cs": "class A {}\n", "risk-map.json": low}))
        self.assertIn("src/a.cs: no mutation tool supports this file; exclude it with a reason, or add an adapter", result["problems"])

    def test_a_missing_or_bad_risk_map_fails(self):
        for number, (content, text) in enumerate((("{}", "the risk-map checker failed"), (None, "has no risk map"))):
            with self.subTest(text=text):
                self.repo = self.folder / str(number)
                commits = self.change({"README.md": "New\n"}, before={"risk-map.json": content or "{}"})
                self.assert_fails(self.gate(commits, *(() if content else ("--risk-map", "other.json"))), text)

    def test_commits_of_others_on_the_base_branch_are_not_part_of_the_change(self):
        start, head = self.change({"README.md": "New\n"})
        self.git("checkout", "--quiet", "--detach", start)
        base = self.commit({"src/other.cs": "class A {}\n"})
        result = self.gate((base, head))
        self.assertEqual((result["verdict"], result["merge_base_sha"]), ("not_applicable", start))

    def test_a_test_file_is_not_mutated(self):
        settings = BASE["ci/diff-mutation.toml"].replace('["tests/**"]', '["**/test_*.py"]')
        result = self.gate(self.change({"src/test_a.py": "def test_a(): assert 1\n"}, before={"ci/diff-mutation.toml": settings}))
        self.assert_skipped(result, "test file", "test_files in the config of the base commit names it")

    def test_a_deleted_file_has_nothing_to_mutate(self):
        self.assert_skipped(self.gate(self.change({"src/shop/price.py": None})), "deleted", "nothing is left to mutate")

    def test_a_dependency_update_does_not_apply(self):
        mapped = BASE["risk-map.json"].replace('"exclusions"', '"dependency_files": ["src/requirements.txt"],\n  "exclusions"')
        before = {"risk-map.json": mapped, "src/requirements.txt": "a==1.0\n"}
        self.assert_skipped(self.gate(self.change({"src/requirements.txt": "a==1.1\n"}, before=before)), "dependency update",
                            "only versions and digests changed in a dependency file")
        self.repo = self.folder / "second"
        self.assert_fails(self.gate(self.change({"src/requirements.txt": "b==1.1\n"}, before=before)), "no mutation tool supports")
        self.repo = self.folder / "third"
        self.assert_fails(self.gate(self.change({"src/requirements.txt": "a==1.1\n"}, before={"src/requirements.txt": "a==1.0\n"})),
                          "no mutation tool supports")

    def test_a_symbolic_link_is_refused(self):
        base, _ = self.change({})
        (self.repo / "src/link.py").symlink_to("shop/price.py")
        self.assert_fails(self.gate((base, self.commit({}))), "src/link.py: a symbolic link or a submodule cannot be mutated")

    def test_an_attribute_cannot_hide_the_lines_of_a_change(self):
        noisy = BASE["src/shop/price.py"].replace("return total", "return total  # noqa")
        result = self.gate(self.change({"src/shop/price.py": noisy, "src/.gitattributes": "*.py -diff\n"},
                                       before={"risk-map.json": BASE["risk-map.json"].replace("ci/*.toml", "src/.gitattributes")}))
        self.assertEqual((result["verdict"], result["mutants_run"]), ("pass", 6))

    def test_a_file_name_cannot_write_a_line_of_the_log(self):
        self.gate(self.change({"src/a\n::error::b.cs": "class A {}\n"}))
        self.assertNotIn("\n::error::", self.log)

    def test_accepted_survivors_come_from_the_change_and_are_marked_as_new(self):
        key = SURVIVOR.format(2, KEYS[1])
        settings = BASE["ci/diff-mutation.toml"] + f'[accepted_survivors]\n"{key}" = "Invented reason."\n'
        commits = self.change({"src/shop/price.py": CHANGED, "ci/diff-mutation.toml": settings})
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={"shop.price.x_discount__mutmut_2": 0}))
        self.assertEqual((result["verdict"], result["score"], result["counts"]["total"]), ("pass", 100.0, 6))
        self.assertEqual(result["accepted"], [{"key": key, "reason": "Invented reason.", "new": True}])

    def test_a_reason_does_not_cover_another_mutant_with_the_same_number(self):
        settings = BASE["ci/diff-mutation.toml"] + f'[accepted_survivors]\n"{SURVIVOR.format(2, "00000000")}" = "Old reason."\n'
        commits = self.change({"src/shop/price.py": CHANGED, "ci/diff-mutation.toml": settings})
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={"shop.price.x_discount__mutmut_2": 0}))
        self.assertEqual((result["counts"]["survived"], result["counts"]["accepted_equivalent"]), (1, 0))
        self.assert_fails(result, "names no mutant of the changed code")

    def test_an_entry_for_deleted_code_is_stale_also_when_nothing_is_mutated(self):
        settings = BASE["ci/diff-mutation.toml"] + f'[accepted_survivors]\n"{SURVIVOR.format(2, KEYS[1])}" = "Old reason."\n'
        self.assert_fails(self.gate(self.change({"src/shop/price.py": None}, before={"ci/diff-mutation.toml": settings})), "stale")


class ToolTests(GateTestCase):
    def test_another_version_of_the_tool_is_refused(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        self.assert_fails(self.gate(commits, replay=Replay(RECORDED["strong"], versions="3.11.18 3.8.0 8.4.2")),
                          "mutmut 3.8.0 is installed, but this gate needs 3.9.0")

    def test_a_missing_mutant_is_an_error(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        for statuses, text in (({"shop.price.x_other__mutmut_1": 1}, "mutmut ran other mutants than it listed"),
                               ({"shop.price.x_discount__mutmut_1": None}, "mutmut gave no result")):
            with self.subTest(text=text):
                self.assert_fails(self.gate(commits, replay=Replay(RECORDED["strong"], statuses=statuses)), text)

    def test_two_functions_with_one_name_are_refused(self):
        plan = {path: [*rows, rows[0]] for path, rows in RECORDED["strong"]["plan"].items()}
        self.assert_fails(self.gate(self.change({"src/shop/price.py": CHANGED}), replay=Replay({**RECORDED["strong"], "plan": plan})),
                          "two functions have the mutmut name")

    def test_an_unexpected_error_is_a_failed_verdict(self):
        with patch.object(cli.changes, "read", side_effect=KeyError("x")):
            self.assert_fails(self.gate(self.change({})), "error in the gate: KeyError: 'x'")

    def test_an_unknown_commit_is_a_failed_verdict(self):
        commits = self.change({"README.md": "New\n"})
        for wrong in (("0" * 40, commits[1]), (commits[0], "--help"), ("", commits[1])):
            with self.subTest(wrong=wrong):
                options = cli.arguments(["--repo", str(self.repo), f"--base={wrong[0]}", f"--head={wrong[1]}", "--output-dir", "x"])
                with self.assertRaises(GateError):
                    cli.evaluate(options, cli.empty_result(options), self.folder)

    def test_the_scope_step_only_names_the_languages(self):
        for name, value in (("strong", "true"), ("comment", "false"), ("csharp", "false")):
            with self.subTest(name=name):
                self.repo, output = self.folder / name, self.folder / f"{name}.txt"
                base, head = fixture.make(name, self.repo)
                with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), redirect_stdout(StringIO()):
                    self.assertEqual(cli.main(["--repo", str(self.repo), "--base", base, "--head", head, "--scope-only"]), 0)
                self.assertEqual(output.read_text(encoding="utf-8"), f"python={value}\n")


class RunnerTests(unittest.TestCase):
    def run_code(self, code, seconds=60, **options):
        return cli.Runner(seconds)([sys.executable, "-c", code], ".", "tool", **options)

    def test_the_tests_do_not_see_the_files_of_the_job(self):
        private = {name: "x" for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "RUNNER_TEMP", "ACTIONS_RUNTIME_TOKEN", "SF_SEED")}
        with patch.dict(os.environ, {**private, "KEPT": "x"}):
            names = self.run_code("import os; print(*os.environ)").split()
        self.assertIn("KEPT", names)
        self.assertEqual(set(names) & set(private), set())

    def test_a_failure_is_an_error_and_its_output_is_no_command(self):
        with redirect_stdout(StringIO()) as output, self.assertRaisesRegex(GateError, r"tool ended with exit status 3: '\\x07last'"):
            self.run_code("print('::error::planted'); print('\\alast'); raise SystemExit(3)")
        token = re.search(r"^::stop-commands::(\w{32})$", output.getvalue(), re.MULTILINE)[1]
        self.assertLess(output.getvalue().index("::stop-commands::"), output.getvalue().index("::error::planted"))
        self.assertTrue(output.getvalue().rstrip().endswith(f"::{token}::"))

    def test_a_hang_ends_at_the_limit(self):
        started = time.monotonic()
        with redirect_stdout(StringIO()), self.assertRaisesRegex(GateError, "did not end within the time limit"):
            self.run_code("import time; time.sleep(60)", seconds=1)
        self.assertLess(time.monotonic() - started, 30)

    def test_no_process_is_left_behind(self):
        child = "import os, subprocess, sys; print(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], " \
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)"
        process = Path("/proc", self.run_code(child).strip(), "stat")
        if not Path("/proc/self/stat").exists():
            self.skipTest("needs /proc")
        for _ in range(100):
            # A killed process can stay as a zombie until its new parent collects it.
            if not process.exists() or process.read_text().rpartition(")")[2].split()[0] == "Z":
                return
            time.sleep(0.05)
        self.fail("the process still runs")


class IsolationTests(GateTestCase):
    def test_the_gate_loads_nothing_from_the_repository_under_test(self):
        planted = "raise SystemExit('planted module')\n"
        names = ("json", "diff_mutation", "tomllib", "subprocess")
        base, head = self.change({"README.md": "New\n"}, before={f"{name}.py": planted for name in names})
        for folder in (self.repo, self.folder):
            with self.subTest(folder=folder):
                run = subprocess.run([sys.executable, "-I", str(CI / "diff-mutation.py"), "--repo", str(self.repo), "--base", base,
                                      "--head", head, "--output-dir", str(self.folder / "out")], cwd=folder, text=True,
                                     capture_output=True, env={**os.environ, "PYTHONPATH": str(self.repo)})
                self.assertEqual((run.returncode, run.stderr), (0, ""))
                self.assertIn("diff-mutation: not applicable", run.stdout)

    def test_the_gate_needs_only_the_standard_library(self):
        for path in [CI / "diff-mutation.py", *(CI / "diff_mutation").glob("*.py")]:
            if path.name == "mutmut_plan.py":  # it runs in the environment of mutmut
                continue
            for name in re.findall(r"^\s*(?:from|import) (\w+)", path.read_text(encoding="utf-8"), re.MULTILINE):
                self.assertTrue(name in sys.stdlib_module_names or name == "diff_mutation", f"{path.name}: {name}")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.workflow = yaml.load(self.text, Loader=yaml.BaseLoader)
        self.steps = self.workflow["jobs"]["gate"]["steps"]

    def test_the_job_can_only_read(self):
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual(list(self.workflow["jobs"]), ["gate"])
        self.assertEqual(self.workflow["jobs"]["gate"]["permissions"], {"contents": "read"})
        self.assertEqual(list(self.workflow["on"]), ["workflow_call"])
        self.assertNotRegex(self.text, r"secrets|github\.token|GITHUB_TOKEN")
        for step in self.steps:
            if step.get("uses", "").startswith("actions/checkout@"):
                self.assertEqual(step["with"]["persist-credentials"], "false")

    def test_the_gate_runs_from_the_commit_of_the_workflow(self):
        checkout = next(step for step in self.steps if step.get("with", {}).get("path") == "sf")
        self.assertEqual((checkout["with"]["repository"], checkout["with"]["ref"]),
                         ("${{ steps.self.outputs.repo }}", "${{ steps.self.outputs.sha }}"))
        commands = re.findall(r"python3 (?!<<)(\S+) (\S+)", "\n".join(step.get("run", "") for step in self.steps))
        self.assertEqual({flag for flag, _ in commands}, {"-I"})
        self.assertEqual({path for _, path in commands}, {"<<'PY'", "sf/ci/diff-mutation.py", "sf/ci/tests/diff_mutation_fixture.py"})

    def test_a_verdict_of_fail_fails_the_job_of_a_consumer(self):
        gate = next(step for step in self.steps if step.get("id") == "gate")
        self.assertEqual(gate["continue-on-error"], "${{ inputs.self-test != '' }}")
        self.assertEqual([step.get("continue-on-error") for step in self.steps if step is not gate], [None] * (len(self.steps) - 1))

    def identify(self, event="pull_request", self_test="", repository="shop/app", **context):
        code = re.search(r"<<'PY'\n(.*)^PY$", self.steps[0]["run"], re.DOTALL | re.MULTILINE)[1]
        job = {"workflow_repository": "factory/gates", "workflow_sha": "a" * 40,
               "workflow_file_path": ".github/workflows/sf-diff-mutation.yml", **context}
        with TemporaryDirectory() as temporary:
            output = Path(temporary, "output")
            run = subprocess.run([sys.executable, "-I", "-c", code], text=True, capture_output=True, env={
                "SF_JOB_CONTEXT": json.dumps(job), "SF_SELF_TEST": self_test, "GITHUB_EVENT_NAME": event,
                "GITHUB_REPOSITORY": repository, "GITHUB_OUTPUT": str(output)})
            return run.stderr.strip() or output.read_text(encoding="utf-8")

    def test_the_first_step_finds_the_gate_or_stops(self):
        self.assertEqual(self.identify(), f"repo=factory/gates\nsha={'a' * 40}\n")
        self.assertEqual(self.identify(self_test="weak", repository="factory/gates"), self.identify())
        self.assertIn("only for the repository of the gate", self.identify(self_test="weak"))
        for event in ("pull_request_target", "workflow_run"):
            self.assertIn("call it on pull_request", self.identify(event=event))
        for context in ({"workflow_sha": "main"}, {"workflow_repository": "../x"}, {"workflow_file_path": "other.yml"}):
            self.assertIn("unverified", self.identify(**context))


if __name__ == "__main__":
    unittest.main()
