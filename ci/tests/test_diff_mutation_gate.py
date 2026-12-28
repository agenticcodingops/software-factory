"""Run the whole diff mutation gate on small repositories, with recorded mutmut output instead of mutmut.

sf-diff-mutation-selftest.yml runs the same scenarios with the real tool.
"""

from contextlib import redirect_stdout
import hashlib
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
import diff_mutation_share  # noqa: E402
from diff_mutation import GateError, cli  # noqa: E402

WORKFLOW = CI.parent / ".github/workflows/sf-diff-mutation.yml"
RECORDED = json.loads((CI / "tests/fixtures/diff-mutation-mutmut.json").read_text(encoding="utf-8"))
BASE = {path: (fixture.FIXTURES / "base" / path).read_text(encoding="utf-8")
        for path in ("risk-map.json", "ci/diff-mutation.toml", "src/shop/price.py")}
CHANGED = (fixture.FIXTURES / "change/src/shop/price.py").read_text(encoding="utf-8")
SURVIVOR = "shop.price.x_discount__mutmut_{}#{}"
KEYS = ("c7dbfed7", "c52a4d96", "95481acb", "058eee0a", "f9f7b443", "3725b702")


CONTROL = "tests of shop.price.x_discount without a mutant"


class Replay:
    """Answer the commands of the mutmut adapter from a recording."""

    def __init__(self, recording, versions="3.11.18 3.9.0 8.4.2", statuses=None):
        self.recording, self.versions, self.commands, self.environments = recording, versions, [], []
        self.runs = {**recording.get("runs", {}), **{
            f"tests with {name}": [status] for name, status in (statuses or {}).items()}}
        self.controls = {name: list(statuses) for name, statuses in self.runs.items() if "without a mutant" in name}

    def __call__(self, seconds):
        self.seconds = seconds
        return self.Runner(self)

    class Runner:
        def __init__(self, replay):
            self.replay = replay
            self.shown = replay.shown = []

        def show(self, name, text):
            self.shown.append((name, text))

        def __call__(self, command, cwd, name, stdin=""):
            replay = self.replay
            replay.commands.append((name, command))
            replay.files = {path: Path(cwd, path).read_text(encoding="utf-8") for path in ("src/shop/price.py", "pyproject.toml")
                            if Path(cwd, path).exists()}
            if name == "version check":
                return replay.versions
            if name in ("mutant list", "mutants", "record of lines"):
                return json.dumps(replay.recording[name])
            if name == "mutmut run":
                Path(cwd, "mutants").mkdir()
                Path(cwd, "mutants/mutmut-stats.json").write_text(json.dumps(replay.recording[name]), encoding="utf-8")
            return ""

        def attempt(self, command, cwd, name, limit=None, stdin="", environment=()):
            replay = self.replay
            replay.commands.append((name, command))
            replay.environments.append((dict(environment), limit, Path(cwd, "src/shop/price.py").read_text(encoding="utf-8")))
            if name in replay.controls:
                # Once for each control run, and then the last one again.
                left = replay.controls[name]
                return (left.pop(0) if len(left) > 1 else left[0]), "output of the control run"
            return replay.runs[name][0], ""


class StrykerReplay:
    """Replay the planner report and the real control and mutant exit statuses without installing npm packages."""

    def __init__(self, record):
        self.record = record
        self.commands = []
        self.syntax = iter(record.get("syntax", ()))
        self.counters = iter(record.get("counters", ()))
        self.plans = iter([record.get("plan"), *record.get("extra_plans", [])])
        self.statuses = iter(record.get("tests", ()))

    def show(self, name, text):
        pass

    def attempt(self, command, cwd, name, limit=None):
        self.commands.append((name, command))
        if name == "node --test on original source":
            return self.record["baseline"]
        if name == "node --test":
            return next(self.statuses)
        if name == "node --test with counters":
            status, output, lines = self.record["ran"]
            Path(command[command.index("/ran") - 1], "lines").write_text(lines, encoding="utf-8")
            return status, output
        raise AssertionError(name)

    def __call__(self, command, cwd, name, stdin=""):
        if name == "parse JavaScript":
            return json.dumps(next(self.syntax))
        if name == "add counters":
            return json.dumps(next(self.counters))
        self.commands.append((name, command))
        if name == "Node version":
            return "v24.22.3"
        if name == "install StrykerJS":
            return ""
        if name == "consumer JavaScript setup":
            workspace = Path(command[command.index("--bind") + 1])
            (workspace / "node_modules").mkdir()
            return ""
        if name == "Stryker mutation plan":
            plan = next(self.plans)
            Path(cwd, "plan.json").write_text(json.dumps(plan))
            for filename in plan["files"]:
                sandbox = Path(cwd, ".stryker-tmp/sandbox-fixture")
                sandbox.mkdir(parents=True)
                (sandbox / filename).write_text("if (ns.activeMutant === id) {}")
            return ""
        raise AssertionError(name)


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
                if scenario.get("adapter") == "javascript":
                    runner = StrykerReplay(fixture.stryker_record(name))
                    result = self.gate(commits, "--javascript-setup", scenario.get("setup", ""), replay=lambda seconds: runner)
                else:
                    result = self.gate(commits, replay=Replay(RECORDED.get(name, {})))
                self.assertEqual(fixture.check(name, result, scenario["exit"]), [])

    def test_the_check_of_a_scenario_refuses_another_verdict(self):
        weak = self.gate(fixture.make("weak", self.repo), replay=Replay(RECORDED["weak"]))
        self.assertEqual(fixture.check("weak", weak, 1), [])
        self.assertEqual(len(fixture.check("weak", weak, 0)), 1)
        self.assertEqual(len(fixture.check("strong", weak, 1)), 4)

    def test_the_recording_is_of_the_pinned_tool_and_of_every_scenario_that_needs_it(self):
        needs = {name for name, scenario in fixture.SCENARIOS.items() if scenario.get("adapter") != "javascript" and name not in
                 ("removed", "constant", "csharp", "comment", "docs")}
        self.assertEqual(set(RECORDED), needs)

    def test_the_self_test_runs_every_scenario(self):
        workflow = yaml.safe_load(WORKFLOW.with_name("sf-diff-mutation-selftest.yml").read_text(encoding="utf-8"))
        self.assertEqual(workflow["jobs"]["scenario"]["strategy"]["matrix"]["scenario"], list(fixture.SCENARIOS))
        self.assertEqual({scenario["verdict"] for scenario in fixture.SCENARIOS.values()}, {"pass", "fail", "not_applicable"})


class StrykerTests(GateTestCase):
    def run_record(self, name="typescript", edit=None):
        runner = StrykerReplay(fixture.stryker_record(name))
        if edit:
            edit(runner.record)
        result = self.gate(fixture.make(name, self.repo), replay=lambda seconds: runner)
        return result, runner.commands

    def test_changed_line_is_the_only_stryker_range(self):
        result, commands = self.run_record("javascript")
        plan, = [cmd for name, cmd in commands if name == "Stryker mutation plan"]
        self.assertEqual(plan[-2:], ["--mutate", "source.mjs:2-2"])
        self.assertEqual(result["selection"], {"javascript": "line-scoped"})
        self.assertEqual(result["counts"]["killed"], 2)

    def test_controls_surround_every_javascript_mutant(self):
        result, commands = self.run_record()
        self.assertEqual(result["verdict"], "pass")
        calls = [cmd for name, cmd in commands if name == "node --test"]
        self.assertEqual(len(calls), 3 * result["mutants_run"])
        self.assertTrue(all("--unshare-all" in cmd and "--share-net" not in cmd for cmd in calls))
        self.assertEqual(len({cmd[cmd.index("--bind") + 1] for cmd in calls}), len(calls))

    def test_failing_control_after_a_js_kill_invalidates_it(self):
        def red_after(record):
            record["tests"][2] = [1, "failed test"]
        result, _ = self.run_record(edit=red_after)
        self.assert_fails(result, "after mutant")
        self.assertEqual(result["counts"]["killed"], 0)

    def test_unrecognised_stryker_status_fails_closed(self):
        def change_status(record):
            record["plan"]["files"]["source.ts"]["mutants"][0]["status"] = "Ignored"
        result, _ = self.run_record(edit=change_status)
        self.assert_fails(result, "unexpected Stryker plan status Ignored")

    def test_wrong_source_in_a_stryker_report_fails_closed(self):
        def different_source(record):
            record["plan"]["files"]["source.ts"]["source"] = "wrong"
        result, _ = self.run_record(edit=different_source)
        self.assert_fails(result, "different source file")

    def test_out_of_range_mutants_are_refused(self):
        def outside(record):
            record["plan"]["files"]["source.mjs"]["mutants"][0]["location"]["start"]["line"] = 1
        result, _ = self.run_record("javascript", outside)
        self.assert_fails(result, "outside the requested range")

    def test_non_assertion_errors_do_not_count_as_js_kills(self):
        def crash(record):
            record["tests"][1] = [1, "error"]
        result, _ = self.run_record(edit=crash)
        self.assertEqual(result["counts"]["runtime_error"], 1)
        self.assert_fails(result, "failed to build or run")

    def test_timeout_is_distinct_from_a_js_kill(self):
        def hang(record):
            record["tests"][1] = [None, ""]
        result, _ = self.run_record(edit=hang)
        self.assertEqual(result["counts"]["timeout"], 1)
        self.assert_fails(result, "timed out")

    def test_a_comment_line_in_a_template_is_still_code(self):
        before = "export const name = `hello\n// world\n`;"
        result = self.gate(self.change({"src/name.js": before.replace("world", "shop")}, {"src/name.js": before}))
        self.assertEqual(result["languages"], ["javascript"])
        self.assertEqual(result["skipped"], [])

    def test_node_install_depends_on_scope(self):
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        node, = [step for step in workflow["jobs"]["gate"]["steps"] if step.get("uses", "").startswith("actions/setup-node@")]
        self.assertEqual(node["if"], "${{ steps.scope.outputs.javascript == 'true' }}")
        self.assertEqual(node["with"]["package-manager-cache"], "false")
        sandbox, = [step for step in workflow["jobs"]["gate"]["steps"] if "apt-get install" in step.get("run", "")]
        self.assertIn("bubblewrap", sandbox["run"])
        self.assertEqual(sandbox["if"], node["if"])

    def test_mixed_runtime_change_is_refused_before_consumer_setup(self):
        result = self.gate(self.change({"src/shop/price.py": CHANGED, "src/price.js": "export const a = true;"}))
        self.assert_fails(result, "Call the gate once for each language")
        self.assertEqual(self.replay.commands, [])


class StrykerReviewTests(GateTestCase):
    def scenario(self, name):
        self.repo = self.folder / name
        runner = StrykerReplay(fixture.stryker_record(name))
        result = self.gate(fixture.make(name, self.repo), "--javascript-setup", fixture.SCENARIOS[name].get("setup", ""),
                           replay=lambda seconds: runner)
        self.assertEqual(fixture.check(name, result, int(result["verdict"] == "fail")), [])
        return result, runner.commands

    def test_git_and_parser_line_endings_must_agree(self):
        source = "/* note */\nexport const value = true;\n"
        for index, separator in enumerate(("\r", "\u2028", "\u2029")):
            self.repo = self.folder / f"line-end-{index}"
            changed = source.replace("note", "note" + separator)
            result = self.gate(self.change({"src/a.ts": changed}, {"src/a.ts": source}))
            self.assert_fails(result, "use LF or CRLF")
            self.assertEqual(self.replay.commands, [])

    def test_counters_decide_the_unmutated_typescript_line(self):
        for name, fails in (("js-vip-uncovered", True), ("js-vip-covered", False)):
            result, commands = self.scenario(name)
            row, = [row for row in result["not_mutated"] if "return order.secret" in row["code"]]
            self.assertEqual(row["fails"], fails)
            self.assertEqual(sum(stage == "node --test on original source" for stage, _ in commands), 1)
            self.assertEqual(sum(stage == "node --test with counters" for stage, _ in commands), 1)
            self.assertEqual(sum(stage == "Stryker mutation plan" for stage, _ in commands), 1)
            self.assertFalse(any("value * 2" in row["code"] for row in result["not_mutated"]))

    def test_t2_lists_an_unmutated_line_without_requiring_coverage(self):
        path = "src/charge.ts"
        src = "src/access/charge.ts"
        commits = self.change({path: (fixture.FIXTURES / "js-vip" / src).read_text()},
                              {path: (fixture.FIXTURES / "js-vip-base" / src).read_text()})
        runner = StrykerReplay(fixture.stryker_record("js-vip-covered"))
        result = self.gate(commits, replay=lambda seconds: runner)
        self.assertEqual(result["verdict"], "pass")
        row, = [row for row in result["not_mutated"] if "return order.secret" in row["code"]]
        self.assertEqual((row["tier"], row["fails"]), ("T2", False))
        self.assertFalse(any(stage == "node --test with counters" for stage, _ in runner.commands))

    def test_equal_lines_have_distinct_mutant_keys(self):
        result, _ = self.scenario("js-registered")
        self.assertGreaterEqual(result["counts"]["killed"], 2)
        self.assertEqual(result["counts"]["runtime_error"], 0)
        adapter = cli.Stryker()
        self.assertTrue(all(adapter.valid_key(f"src/a.ts::js#{'a' * 16}{n}-{'b' * 16}") for n in ("", "~01234567", "~01234567~12of30")))
        self.assertFalse(adapter.valid_key(f"src/a.ts::js#{'a' * 16}~1-{'b' * 16}"))

    def test_adjacent_deletions_plan_once_and_list_both_statements(self):
        result, commands = self.scenario("js-deletions")
        plans = [cmd[-1] for stage, cmd in commands if stage == "Stryker mutation plan"]
        self.assertEqual(plans, ["source.mjs:1-3"])
        self.assertEqual(sum(row["removed"] for row in result["not_mutated"]), 2)

    def test_a_removed_statement_is_listed_once_without_its_parts(self):
        self.repo = self.folder / "nested"
        record = fixture.stryker_record("js-deletions")
        record["syntax"][0]["removed"] = [[2, 4], [2, 4], [3, 3], [4, 4]]
        result = self.gate(fixture.make("js-deletions", self.repo), replay=lambda seconds: StrykerReplay(record))
        row, = [row for row in result["not_mutated"] if row["removed"]]
        self.assertTrue(row["code"].startswith("old line 2: "))

    def test_import_and_interface_are_listed_beside_mutants(self):
        result, _ = self.scenario("js-registered")
        for what in ("line 1: import", "line 2: type"):
            row, = [row for row in result["not_mutated"] if row["code"] == what]
            self.assertFalse(row["fails"])

    def test_imports_and_declarations_alone_are_not_applicable(self):
        result, commands = self.scenario("js-types-only")
        self.assertEqual(result["verdict"], "not_applicable")
        self.assertFalse(any(stage == "node --test on original source" for stage, _ in commands))

    def test_jsdoc_layout_and_generics_are_not_mutated(self):
        result, commands = self.scenario("js-layout")
        self.assertEqual(result["verdict"], "not_applicable")
        self.assertFalse(any(stage == "Stryker mutation plan" for stage, _ in commands))

    def report(self, source):
        script = self.folder / "suite.test.mjs"
        script.write_text(source)
        return subprocess.run(["node", "--test", "--test-reporter=" + str(CI / "diff_mutation/stryker/reporter.mjs"),
                               str(script)], capture_output=True, text=True, cwd=self.folder)

    def test_registered_exception_kills_but_load_errors_and_hooks_do_not(self):
        for body, expected in (("test('registered', () => {throw new TypeError('bad value')});", "failed test"),
                               ("throw new Error('file did not load');", "error"),
                               ("process.exit(2);", "error"),
                               ("before(() => {throw new Error('bad hook')}); test('check', () => {});", "error")):
            run = self.report("import {test, before} from 'node:test';\n" + body)
            self.assertEqual((run.returncode, run.stdout.splitlines()[0]), (1, expected))

    def test_failures_in_callbacks_promises_and_time_limits_belong_to_the_registered_test(self):
        for body in ("test('callback', (t, done) => setImmediate(() => {throw new Error('late')}));",
                     "test('promise', (t, done) => {Promise.reject(new Error('nobody waits'))});",
                     "test('slow', {timeout: 50}, () => new Promise(done => setTimeout(done, 5000)));"):
            with self.subTest(body=body):
                run = self.report("import test from 'node:test';\n" + body)
                self.assertEqual((run.returncode, run.stdout.splitlines()[0]), (1, "failed test"))

    def test_a_time_limit_around_a_waiting_test_belongs_to_that_test(self):
        never = "() => new Promise(done => setTimeout(done, 5000))"
        for body, expected in ((f"describe('group', {{timeout: 200}}, () => {{ it('slow', {never}); }});", "failed test"),
                               (f"describe('group', {{timeout: 200}}, () => {{ describe('inner', () => {{ it('slow', {never}); }}); }});",
                                "failed test"),
                               (f"test('parent', {{timeout: 200}}, async t => {{ await t.test('child', {never}); }});", "failed test"),
                               ("describe('group', () => { before(() => { throw new Error('bad hook'); }); it('fine', () => {}); });", "error")):
            with self.subTest(body=body):
                run = self.report("import test, {before, describe, it} from 'node:test';\n" + body)
                self.assertEqual((run.returncode, run.stdout.splitlines()[0]), (1, expected), run.stdout)

    def test_an_empty_reason_still_skips_and_an_unexpected_pass_is_a_failed_test(self):
        for options, body, expected in (("{skip: ''}", "", "no tests"), ("{todo: ''}", "throw new Error('later');", "no tests"),
                                        ("{expectFailure: true}", "", "failed test")):
            run = self.report(f"import test from 'node:test';\ntest('one', {options}, () => {{{body}}});")
            self.assertEqual(run.stdout.splitlines()[0], expected, run.stdout)

    def test_a_failed_test_is_no_error_when_it_leaves_a_subtest_behind(self):
        run = self.report("import test from 'node:test';\ntest('parent', async t => { t.test('child', () => new Promise(done => "
                          "setTimeout(done, 100))); throw new Error('wrong value'); });")
        self.assertEqual((run.returncode, run.stdout.splitlines()[0]), (1, "failed test"), run.stdout)

    def test_counters_do_not_use_a_mocked_file_system(self):
        self.assertRegex((CI / "diff_mutation/stryker/counters.cjs").read_text(encoding="utf-8"), r"const \{ openSync, writeSync \}")
        _, commands = self.scenario("js-vip-covered")
        with_counters, = [cmd for stage, cmd in commands if stage == "node --test with counters"]
        self.assertIn("--require=/counters.cjs", with_counters)
        self.assertIn("/counters.cjs", with_counters)

    def test_a_pipe_in_place_of_the_counter_file_is_never_opened(self):
        class Swapped(StrykerReplay):
            def attempt(self, command, cwd, name, limit=None):
                answer = super().attempt(command, cwd, name, limit)
                if name == "node --test with counters":
                    record = Path(command[command.index("/ran") - 1], "lines")
                    record.unlink()
                    os.mkfifo(record)
                return answer

        self.repo = self.folder / "swapped"
        record = fixture.stryker_record("js-vip-covered")
        result = self.gate(fixture.make("js-vip-covered", self.repo), replay=lambda seconds: Swapped(record))
        self.assertEqual(result["verdict"], "pass", result)

    def test_the_counters_go_into_a_sandbox_folder_of_their_own(self):
        _, commands = self.scenario("js-vip-covered")
        with_counters, = [cmd for stage, cmd in commands if stage == "node --test with counters"]
        place = with_counters.index("/ran")
        self.assertEqual(with_counters[place - 2], "--bind")
        for stage, cmd in commands:
            self.assertEqual("/ran" in cmd, stage == "node --test with counters")

    def test_tests_that_break_on_the_counters_do_not_pass(self):
        self.repo = self.folder / "broken"
        record = {**fixture.stryker_record("js-vip-covered"), "ran": [1, "failed test\n", ""]}
        result = self.gate(fixture.make("js-vip-covered", self.repo), replay=lambda seconds: StrykerReplay(record))
        self.assert_fails(result, "not when the gate adds counters")

    def test_a_mutant_that_hangs_or_crashes_is_named(self):
        self.repo = self.folder / "hang"
        record = fixture.stryker_record("typescript")
        record["tests"][1] = [None, ""]
        result = self.gate(fixture.make("typescript", self.repo), replay=lambda seconds: StrykerReplay(record))
        row, = result["undecided"]
        self.assertEqual((row["path"], row["outcome"]), ("src/price.ts", "timeout"))
        self.assertIn("in another way", (self.folder / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8"))

    def test_a_new_equal_line_cannot_use_an_accepted_entry(self):
        result, _ = self.scenario("js-equal")
        self.assertEqual(result["accepted"], [])
        survivor, = result["survivors"]
        self.assertRegex(survivor["key"], "~[0-9a-f]{8}-")

    def test_the_name_of_an_equal_line_belongs_to_its_place(self):
        # One equal line goes and another one comes: the number of them stays the same.
        old, new = "if (x) {}\na;\nif (x) {}\nb;\n", "a;\nif (x) {}\nb;\nif (x) {}\n"
        adapter = cli.Stryker()
        found = adapter.inspect(cli.changes.Change("src/a.mjs", "T3", False, False, None, True, old.encode(), new.encode(),
                                                   ((4, 4),), ("if (x) {}",), ("if (x) {}",), ((1, 1, 0, 0), (4, 0, 4, 1))))
        self.assertNotEqual(found.anchors[2], found.anchors[4])
        self.assertTrue(all(anchor.startswith(found.anchors[2][:16] + "~") for anchor in (found.anchors[2], found.anchors[4])))
        self.assertNotIn(found.anchors[4], found.old_anchors)
        key = "src/a.mjs::js#{}-" + "b" * 16
        for anchor in found.old_anchors - set(found.anchors.values()):
            self.assertTrue(adapter.in_scope(key.format(anchor), [found], []), anchor)
        self.assertTrue(adapter.in_scope(key.format(found.anchors[4]), [found], []))
        found.quiet.add(found.anchors[4])  # what plan() does when only a comment changed on the line
        self.assertFalse(adapter.in_scope(key.format(found.anchors[4]), [found], []))

    def test_a_change_without_mutants_prints_the_key_that_accepts_it(self):
        result, _ = self.scenario("js-none")
        row, = result["not_mutated"]
        self.assertRegex(row["key"], r"^src/price\.ts::line#[0-9a-f]{16}$")
        self.assertIn(row["key"], result["reason"])
        self.assertIn(row["key"], (self.folder / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8"))

    def test_failing_todo_has_nodes_exit_semantics(self):
        run = self.report("import test from 'node:test'; test('ready', () => {}); "
                          "test('later', {todo:true}, () => {throw new Error()});")
        self.assertEqual((run.returncode, run.stdout.strip()), (0, "passed"))

    def test_control_diagnostic_is_bounded_and_separate_from_verdict(self):
        run = self.report("import test from 'node:test'; test('account name', () => {throw new Error('bad input'.repeat(900))});")
        verdict, diagnostic = run.stdout.split("\n", 1)
        self.assertEqual(verdict, "failed test")
        for text in ("suite.test.mjs", "account name", "bad input"):
            self.assertIn(text, diagnostic)
        self.assertLessEqual(len(diagnostic), 3500)

    def test_workflow_probes_only_bubblewrap_with_its_own_userns_profile(self):
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        install, = [step for step in workflow["jobs"]["gate"]["steps"] if "apt-get install" in step.get("run", "")]
        self.assertIn("scope.outputs.javascript", install["if"])
        for text in ("apparmor_parser", "profile bwrap /usr/bin/bwrap", "userns,", "/usr/bin/bwrap --unshare-all", "exit 1"):
            self.assertIn(text, install["run"])
        self.assertNotIn("sysctl -w", install["run"])

    def test_workspace_dependencies_stay_in_their_package(self):
        setup = self.folder / "setup"
        exported = self.folder / "exported"
        package = Path("packages/shop")
        modules = setup / package / "node_modules"
        modules.mkdir(parents=True)
        store = setup / "node_modules/.pnpm/fixture/node_modules/fixture"
        store.mkdir(parents=True)
        (store / "version").write_text("2")
        (modules / "fixture").symlink_to(os.path.relpath(store, modules))
        (exported / package).mkdir(parents=True)
        cli.Stryker.copy_dependencies(setup, exported)
        self.assertEqual((exported / package / "node_modules/fixture/version").read_text(), "2")
        self.assertTrue((exported / package / "node_modules/fixture").is_symlink())

    def test_localhost_and_user_lookup_have_gate_owned_files(self):
        _, commands = self.scenario("js-registered")
        baseline, = [cmd for stage, cmd in commands if stage == "node --test on original source"]
        self.assertIn("/etc", baseline)
        self.assertNotIn("--share-net", baseline)

    def test_ci_guides_name_the_supported_runner_and_typescript_limits(self):
        for name in ("docs/ci.md", "docs/site/how-it-works.md", "docs/adr/0002-change-risk-tiers.md"):
            self.assertIn("node:test", (CI.parent / name).read_text())
        guide = (CI / "diff-mutation.md").read_text()
        for limit in ("enums", "tsconfig", "extension", "Plug'n'Play", "Jest", "Vitest"):
            self.assertIn(limit, guide)


class ResultTests(GateTestCase):
    def test_only_the_changed_function_is_mutated(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        result = self.gate(commits)
        names = [f"shop.price.x_discount__mutmut_{number}" for number in range(1, 7)]
        self.assertEqual([command for name, command in self.replay.commands if name == "mutmut run"],
                         [[str(self.folder / "bin/mutmut"), "run", "--max-children", "1", names[0]]])
        self.assertEqual([name for name, _ in self.replay.commands if name.startswith("tests with")], [f"tests with {name}" for name in names])
        self.assertEqual(result["selection"], {"python": "function-scoped"})
        self.assertEqual((result["counts"]["killed"], result["counts"]["total"]), (6, 6))

    def test_every_mutant_runs_between_two_control_runs_with_the_same_command(self):
        self.gate(self.change({"src/shop/price.py": CHANGED}))
        runs = [(name, command) for name, command in self.replay.commands if name.startswith("tests ")]
        self.assertEqual([name for name, _ in runs][::2], [CONTROL] * 7)
        self.assertEqual(len(runs), 13)
        self.assertEqual({tuple(command) for _, command in runs}, {tuple(runs[0][1])})
        self.assertEqual(runs[0][1][-2:], ["tests/test_price.py::test_members_get_a_discount_from_the_limit",
                                           "tests/test_price.py::test_others_pay_the_full_price"])

    def test_the_tests_get_a_file_with_one_mutant_and_nothing_that_names_it(self):
        self.gate(self.change({"src/shop/price.py": CHANGED}))
        sources = [source for _, _, source in self.replay.environments]
        self.assertEqual(set(sources[::2]), {CHANGED})
        self.assertEqual(len({*sources[1::2], CHANGED}), 7)
        self.assertIn("if member or total >= MEMBER_LIMIT:", sources[1])
        self.assertNotIn("mutmut", "".join(sources))
        for environment, _, _ in self.replay.environments:
            self.assertEqual(set(environment), {"PYTHONPATH", "PYTHONDONTWRITEBYTECODE"})
        self.assertNotIn("mutmut_", str([command for name, command in self.replay.commands if name.startswith("tests ")]))

    def test_a_failing_control_run_fails_the_gate_and_shows_its_output(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        for number, moment in ((0, "before its first mutant"), (1, "after shop.price.x_discount__mutmut_1 (killed)"),
                               (6, "after shop.price.x_discount__mutmut_6 (killed)")):
            for status in (1, 5, None):
                with self.subTest(number=number, status=status):
                    replay = Replay(RECORDED["strong"])
                    replay.controls = {CONTROL: [0] * number + [status]}
                    result = self.gate(commits, replay=replay)
                    self.assert_fails(result, f"the tests of shop.price.x_discount fail on their own without any mutant, {moment}")
                    self.assertEqual((result["score"], result["mutants_run"]), (None, 0))
                    self.assertEqual([text for _, text in replay.shown], ["output of the control run"])

    def test_only_a_failing_test_is_a_kill(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        name = "shop.price.x_discount__mutmut_1"
        for status, outcome in ((0, "survived"), (1, "killed"), (None, "timeout"), (2, "runtime_error"), (3, "runtime_error"),
                                (4, "runtime_error"), (5, "runtime_error"), (-9, "runtime_error"), (-11, "runtime_error")):
            with self.subTest(status=status):
                counts = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={name: status}))["counts"]
                self.assertEqual((counts[outcome], counts["killed"]), (6, 6) if outcome == "killed" else (1, 5))

    def test_a_function_that_no_test_calls_is_not_covered(self):
        recording = {**RECORDED["strong"], "mutmut run": {**RECORDED["strong"]["mutmut run"], "tests_by_mangled_function_name": {}}}
        result = self.gate(self.change({"src/shop/price.py": CHANGED}), replay=Replay(recording))
        self.assertEqual((result["counts"]["no_coverage"], result["verdict"]), (6, "fail"))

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
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={"shop.price.x_discount__mutmut_2": 0}))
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
        path = (self.folder / "out" / cli.RESULT).resolve()
        self.assertEqual((self.folder / "GITHUB_OUTPUT").read_text(encoding="utf-8"), "verdict=pass\nscore=83.33\n"
                         f"result-path={path}\ndigest={hashlib.sha256(path.read_bytes()).hexdigest()}\n")

    def test_the_result_and_the_summary_say_what_a_pass_does_not_prove(self):
        result = self.gate(self.change({"src/shop/price.py": CHANGED}))
        self.assertIn("cannot stop tests that are written to deceive it", result["trust"])
        self.assertIn(result["trust"], (self.folder / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8"))

    def test_the_tier_of_the_file_decides_the_floor(self):
        t3 = BASE["risk-map.json"].replace('"paths": ["src/**"], "tier": "T2"', '"paths": ["src/**"], "tier": "T3"')
        commits = self.change({"src/shop/price.py": CHANGED}, before={"risk-map.json": t3})
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses={"shop.price.x_discount__mutmut_2": 0}))
        self.assertEqual((result["tier"], result["floor"], result["verdict"]), ("T3", 85.0, "fail"))
        self.assertIn("T3: 1 of 6 mutants were not detected and are not accepted", result["problems"])

    def test_timeouts_are_shown_apart_and_limited(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        slow = {f"shop.price.x_discount__mutmut_{number}": None for number in (1, 2)}
        result = self.gate(commits, replay=Replay(RECORDED["strong"], statuses=slow))
        self.assertEqual((result["counts"]["timeout"], result["score"], result["strict_score"]), (2, 100.0, 66.66))
        self.assert_fails(result, "2 of 6 detected mutants timed out")

    def test_a_large_change_is_sampled_with_the_recorded_seed(self):
        commits = self.change({"src/shop/price.py": CHANGED})
        with patch.object(cli.rules, "sample", wraps=lambda mutants, limit, seed: mutants[:4]) as sample:
            result = self.gate(commits, "--seed", "7")
        self.assertEqual(sample.call_args.args[1:], (300, "7"))
        self.assertEqual((result["level"], result["mutants_run"], result["mutants_planned"], result["seed"]), ("sampled", 4, 6, "7"))
        self.assertEqual(sum(name.startswith("tests with") for name, _ in self.replay.commands), 4)



class FreshWorkspaceTests(GateTestCase):
    def test_every_run_starts_from_the_exported_files(self):
        """A test adds, changes, deletes, replaces and locks files, and the next run sees nothing of it."""
        found = []

        class Careless(Replay):
            class Runner(Replay.Runner):
                def attempt(self, command, cwd, name, limit=None, stdin="", environment=()):
                    answer = super().attempt(command, cwd, name, limit, stdin, environment)
                    root = Path(cwd)
                    found.append({str(path.relative_to(root)): (path.lstat().st_mode, os.readlink(path) if path.is_symlink() else
                                                                path.is_file() and path.read_bytes())
                                  for path in root.rglob("*") if path.name != "price.py"})
                    (root / "tests/prices.txt").write_text("new")
                    (root / "tests/new/deep").mkdir(parents=True)
                    (root / "tests/new/deep/file").write_text("new")
                    (root / "README.md").write_text("changed")
                    (root / "data/deleted").unlink()
                    (root / "data/run.sh").chmod(0o600)
                    (root / "link").unlink()
                    (root / "link").write_text("a file now")
                    (root / "whole/a").unlink()
                    (root / "whole").rmdir()
                    (root / "tests/new/deep").chmod(0)
                    return answer

        base, _ = self.change({}, before={"README.md": "Shop\n", "data/deleted": "a", "data/run.sh": "true\n", "whole/a": "a", "tests/a.txt": "a"})
        (self.repo / "link").symlink_to("data/deleted")
        (self.repo / "data/run.sh").chmod(0o755)
        base = self.commit({})
        result = self.gate((base, self.commit({"src/shop/price.py": CHANGED})), replay=Careless(RECORDED["strong"]))
        self.assertEqual((result["verdict"], result["counts"]["killed"], len(found)), ("pass", 6, 13))
        self.assertEqual(found[0]["README.md"][1], b"Shop\n")
        self.assertEqual(found[0]["link"][1], "data/deleted")
        self.assertTrue(found[0]["data/run.sh"][0] & 0o100)
        for run in found[1:]:
            self.assertEqual(run, found[0])

    def test_what_the_first_run_of_mutmut_leaves_is_gone_too(self):
        class Careless(Replay):
            class Runner(Replay.Runner):
                def __call__(self, command, cwd, name, stdin=""):
                    if name == "mutants":
                        self.replay.left = Path(cwd, "tests/prices.txt").exists()
                    answer = super().__call__(command, cwd, name, stdin)
                    if name == "mutmut run":
                        Path(cwd, "tests").mkdir(exist_ok=True)
                        Path(cwd, "tests/prices.txt").write_text("new")
                    return answer

        self.gate(self.change({"src/shop/price.py": CHANGED}), replay=Careless(RECORDED["strong"]))
        self.assertIs(self.replay.left, False)


class GapTests(GateTestCase):
    """Changed code without mutants, and removed code."""
    T3 = BASE["risk-map.json"].replace('"paths": ["src/**"], "tier": "T2"', '"paths": ["src/**"], "tier": "T3"')
    CONSTANT = CHANGED.replace("LIMIT = 100", "LIMIT = 120")
    SHOP = "\n\nclass Shop:\n    def open(self):\n        return 1\n\n    def close(self):\n        return 2\n"

    def judge(self, after, tier="T2", before=None, config="", mutable=(6, 12), touched=range(1, 99), skipped=(),
              ran=range(1, 99), status=0, gone=None, removed=(), dropped=()):
        """Change price.py. The recording of the tool knows the mutants of discount() only. The tests ran the lines of ran."""
        self.repo = self.folder / f"repo{len(list(self.folder.glob('repo*')))}"
        listed = {path: {**answer, "mutable": list(mutable), "touched": list(touched), "skipped": list(skipped), "gone": gone or {},
                         "removed": list(removed)}
                  for path, answer in RECORDED["strong"]["mutant list"].items()}
        commits = self.change({"src/shop/price.py": after}, before={
            "src/shop/price.py": before or BASE["src/shop/price.py"], "ci/diff-mutation.toml": BASE["ci/diff-mutation.toml"] + config,
            **({"risk-map.json": self.T3} if tier == "T3" else {})})
        record = {"unreadable": "planted"} if ran is None else {"src/shop/price.py": {
            "ran": list(ran), "traced": list(range(1, 99)), "dropped": list(dropped)}}
        return self.gate(commits, replay=Replay({
            **RECORDED["strong"], "mutant list": listed, "record of lines": record,
            "runs": {**RECORDED["strong"]["runs"], "tests for the record of lines": [status]}}))

    def test_code_outside_a_function_fails_at_t3_and_is_listed_at_t2(self):
        result = self.judge(self.CONSTANT)
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["not_mutated"], [{"path": "src/shop/price.py", "code": "code outside a function, line 3",
                                                   "key": "src/shop/price.py::<module>", "tier": "T2",
                                                  "removed": False, "accepted": None, "fails": False}])
        self.assertIn("; 1 changed part of the code got no mutants", result["reason"])
        result = self.judge(self.CONSTANT, "T3")
        self.assert_fails(result, "src/shop/price.py: changed, and no mutant checks: code outside a function, line 3")
        self.assertTrue(result["not_mutated"][0]["fails"])

    def test_imports_are_only_listed(self):
        for tier in ("T2", "T3"):
            self.assertEqual(self.judge(CHANGED.replace("MEMBER_LIMIT = 100", "import os\nMEMBER_LIMIT = 100"), tier, mutable=(7, 13))["verdict"],
                             "pass")

    def test_a_function_that_mutmut_cannot_mutate_fails_next_to_one_that_it_can(self):
        after = CHANGED + "\n\n@logged\ndef may_delete(user):\n    return user.admin\n"
        for tier in ("T2", "T3"):
            self.assert_fails(self.judge(after, tier), "no mutant checks: function may_delete, which mutmut cannot mutate")

    def test_a_function_with_nothing_to_mutate_is_only_listed(self):
        result = self.judge(CHANGED + "\n\ndef same(value):\n    return value\n", "T3", mutable=(6, 12, 17))
        self.assertEqual((result["verdict"], result["not_mutated"][0]["code"]), ("pass", "function same, which has nothing to mutate"))

    def test_the_lines_of_a_function_with_nothing_to_mutate_are_judged_too(self):
        after = CHANGED + "\n\ndef same(value):\n    return value.ok\n"
        listed = [("function same, which has nothing to mutate", False)]
        part = {"function": 17, "start": 18, "end": 18, "name": None}
        for options, rows in (({}, listed), ({"ran": (7, 8, 17)}, [("line 18 of function same, which no test runs", True)]),
                              ({"skipped": [part]}, [("line 18 of function same, where mutmut skips the code that changed", True)])):
            for tier in ("T2", "T3"):
                result = self.judge(after, tier, mutable=(6, 12, 17), touched=(7, 8), **options)
                self.assertEqual((self.rows(result), result["verdict"]), (rows if tier == "T3" else listed, "fail" if tier == "T3" and rows != listed else "pass"))

    def rows(self, result):
        return [(row["code"], row["fails"]) for row in result["not_mutated"]]

    def test_a_changed_line_that_no_mutant_touches_and_no_test_runs_fails_at_t3_and_is_listed_at_t2(self):
        text = "line 7 of function discount"
        for tier, verdict, code in (("T2", "pass", text), ("T3", "fail", f"{text}, which no test runs")):
            result = self.judge(CHANGED, tier, touched=(8,), ran=(6, 9))
            self.assertEqual((result["verdict"], self.rows(result)), (verdict, [(code, tier == "T3")]))
        self.assertIn(f"src/shop/price.py: changed, and no mutant checks: {text}", result["reason"])
        key = re.search(r"src/shop/price\.py::discount#[0-9a-f]{8}", result["reason"])[0]
        for entry, verdict in ((key, "pass"), (key.partition("#")[0], "fail"), (key[:-8] + "00000000", "fail")):
            listed = f'[accepted_unmutated]\n"{entry}" = "The shop tests try both."\n'
            self.assertEqual(self.judge(CHANGED, "T3", config=listed, touched=(8,), ran=(6, 9))["verdict"], verdict, entry)
            # The entry is for line 7. Another line of the same function needs its own.
            self.assertEqual(self.judge(CHANGED, "T3", config=listed, touched=(7,), ran=(6, 9))["verdict"], "fail")

    def test_a_changed_line_that_a_test_runs_is_only_listed(self):
        result = self.judge(CHANGED, "T3", touched=(8,), ran=(6, 7))
        self.assertEqual((result["verdict"], self.rows(result)), ("pass", [("line 7 of function discount, which the tests run", False)]))
        result = self.judge(CHANGED, "T3", touched=(), ran=(6, 7))
        self.assertEqual(self.rows(result), [("line 8 of function discount, which no test runs", True),
                                             ("line 7 of function discount, which the tests run", False)])

    def test_a_line_with_code_that_python_drops_counts_as_not_run(self):
        result = self.judge(CHANGED, "T3", touched=(8,), ran=(6, 7), dropped=(7,))
        self.assertEqual((result["verdict"], self.rows(result)), ("fail", [("line 7 of function discount, which no test runs", True)]))

    def test_a_record_that_cannot_be_read_counts_as_not_run(self):
        for options, why in (({"ran": None}, "the record of the lines that the tests run cannot be read (planted)"),
                             ({"status": 1}, "the tests did not pass while the gate recorded"), ({"status": 5}, "the tests did not pass")):
            result = self.judge(CHANGED, "T3", touched=(8,), **options)
            self.assert_fails(result, f"line 7 of function discount, which counts as not run: {why}")
            self.assertEqual([name for name, _ in self.replay.shown], ["tests for the record of lines"])
            self.assertEqual(self.judge(CHANGED, "T2", touched=(8,), **options)["verdict"], "pass")

    def test_the_lines_are_recorded_once_without_the_settings_of_the_repository(self):
        name = "tests for the record of lines"
        self.judge(CHANGED, "T3", touched=(8,))
        command, = [command for ran, command in self.replay.commands if ran == name]
        workspace = Path(command[3].partition("=")[2]).parent / "workspace"
        self.assertEqual(command[:3], [str(self.folder / "bin/coverage"), "run", f"--rcfile={os.devnull}"])
        self.assertNotIn(str(workspace), command[3])
        self.assertEqual((command[4], command[-1]), (str(self.folder / "bin/pytest"), "tests"))
        for tier, touched in (("T2", (8,)), ("T3", (7, 8))):  # nothing to ask
            self.judge(CHANGED, tier, touched=touched)
            self.assertNotIn(name, [ran for ran, _ in self.replay.commands])

    def test_a_line_that_did_not_change_is_not_listed(self):
        self.assertEqual(self.judge(CHANGED, "T3", touched=(7, 8))["not_mutated"], [])

    def test_an_expression_that_mutmut_skips_is_listed_although_a_mutant_touches_its_line(self):
        part = {"function": 6, "start": 7, "end": 7, "name": None}
        self.assert_fails(self.judge(CHANGED, "T3", skipped=[part]), "no mutant checks: line 7 of function discount")
        self.assertEqual(self.judge(CHANGED, "T3", skipped=[{**part, "function": 12}])["verdict"], "pass")  # in an unchanged function

    def test_a_removed_call_fails_at_t3_and_is_listed_at_t2(self):
        text = "function discount, where an isinstance() or len() call was removed"
        part = {"name": "discount", "before": [6, 7], "after": [7]}
        for tier, verdict in (("T2", "pass"), ("T3", "fail")):
            result = self.judge(CHANGED, tier, removed=[part])
            self.assertEqual((result["verdict"], self.rows(result)), (verdict, [(text, tier == "T3")]))
        self.assertIn(f"src/shop/price.py: changed, and no mutant checks: {text}", result["reason"])
        self.assertEqual(self.judge(CHANGED, "T3", removed=[{**part, "name": "label"}])["verdict"], "pass")  # an unchanged function

    def test_an_entry_for_a_removed_call_covers_no_other_removal(self):
        part = {"name": "discount", "before": [6, 7], "after": [7]}
        key = re.search(r"src/shop/price\.py::discount#[0-9a-f]{8}", self.judge(CHANGED, "T3", removed=[part])["reason"])[0]
        for entry, removed, verdict in ((key, part, "pass"), (key.partition("#")[0], part, "fail"), (key, {**part, "before": [7, 7]}, "fail"),
                                        (key, {**part, "after": []}, "fail"), (key, {**part, "before": [6], "after": []}, "fail")):
            with self.subTest(entry=entry, removed=removed):
                listed = f'[accepted_unmutated]\n"{entry}" = "The shop tests try both."\n'
                self.assertEqual(self.judge(CHANGED, "T3", config=listed, removed=[removed])["verdict"], verdict)

    def test_a_part_that_went_without_a_mutant_fails_at_t3_and_is_listed_at_t2(self):
        head, body = "def discount(total, member):\n", "    if member and total >= MEMBER_LIMIT:\n"
        inner = "    def rest():\n        return total\n"
        call = body.replace("member and", "isinstance(member, bool) and")
        for old, new, text in ((head.replace("member", "member=None"), head, "function discount, where the default of member was removed or lost a part"),
                               (head.replace("member", "member=(1, 2)"), head.replace("member", "member=1"), "function discount, where the default of member was removed or lost a part"),
                               (f"{head}    @wraps(label)\n{inner}", f"{head}{inner}", "function discount.rest, where a decorator was removed"),
                               (f"{head}    @wraps\n    class Rest: pass\n", f"{head}    class Rest: pass\n", "class discount.Rest, where a decorator was removed"),
                               (f"@logged\n{head}{call}", f"{head}{body}", "function discount, where an isinstance() or len() call was removed")):
            with self.subTest(old=old):
                after = CHANGED.replace(head + body if body in new else head, new)
                before = after.replace(new, old)
                self.assertNotEqual(before, after)
                for tier, verdict in (("T2", "pass"), ("T3", "fail")):
                    result = self.judge(after, tier, before, mutable=range(1, 99))
                    self.assertEqual((result["verdict"], self.rows(result)), (verdict, [(text, tier == "T3")]))
                key = re.search(r"src/shop/price\.py::discount[.\w]*#[0-9a-f]{8}", result["reason"])[0]
                for entry, verdict in ((key, "pass"), (key.partition("#")[0], "fail"), (key[:-8] + "00000000", "fail")):
                    listed = f'[accepted_unmutated]\n"{entry}" = "The shop tests try both."\n'
                    self.assertEqual(self.judge(after, "T3", before, listed, mutable=range(1, 99))["verdict"], verdict, entry)

    def test_an_entry_for_a_removed_default_covers_no_other_removal(self):
        def judge(before, config=""):
            return self.judge(CHANGED, "T3", CHANGED.replace("total, member):", f"total, {before}):"), config, mutable=range(1, 99))

        key = re.search(r"src/shop/price\.py::discount#[0-9a-f]{8}", judge("member=(1, 2)")["reason"])[0]
        listed = f'[accepted_unmutated]\n"{key}" = "The shop tests try both."\n'
        for before, verdict in (("member=(1, 2)", "pass"), ("member=(1,\n    2)", "pass"), ("member=(1, 3)", "fail"), ("member=None", "fail")):
            with self.subTest(before=before):
                self.assertEqual(judge(before, listed)["verdict"], verdict)

    def test_an_entry_covers_no_removal_from_another_definition_with_the_same_name(self):
        head = "def discount(total, member):\n"
        for start, end in (("    @wraps(label)\n", "    def rest():\n        return total\n"), ("    rest = lambda a", ": a\n")):
            old, new = (start, "") if "@" in start else (f"{start}=1", start)
            files = [CHANGED.replace(head, head + "".join(part + end for part in parts)) for parts in ((old, old), (new, old), (new, new), (old, new))]
            with self.subTest(old=old):
                def judge(before, after, config=""):
                    return self.judge(files[after], "T3", files[before], config, mutable=range(1, 99))

                key = re.search(r"src/shop/price\.py::discount[.\w]*#[0-9a-f]{8}", judge(0, 1)["reason"])[0]
                listed = f'[accepted_unmutated]\n"{key}" = "The shop tests try the first one."\n'
                for before, after, verdict in ((0, 1, "pass"), (1, 2, "fail"), (0, 3, "fail")):
                    self.assertEqual(judge(before, after, listed)["verdict"], verdict, (before, after))

    def test_an_entry_for_a_skipped_call_covers_no_other_replacement(self):
        options = {"tier": "T3", "skipped": [{"function": 6, "start": 7, "end": 7, "name": None}]}
        reason = self.judge(CHANGED, **options, gone={"discount": [7]})["reason"]
        key = re.search(r"src/shop/price\.py::discount#[0-9a-f]{8}", reason)[0]
        listed = f'[accepted_unmutated]\n"{key}" = "The shop tests try both."\n'
        for gone, verdict in (({"discount": [7]}, "pass"), ({"discount": [6]}, "fail"), ({"discount": [7, 7]}, "fail"), ({"label": [7]}, "fail")):
            with self.subTest(gone=gone):
                self.assertEqual(self.judge(CHANGED, **options, config=listed, gone=gone)["verdict"], verdict)

    def test_a_function_that_mutmut_skips_inside_a_function_fails_in_both_tiers(self):
        part = {"function": 6, "start": 7, "end": 8, "name": "discount.inner"}
        listed = '[accepted_unmutated]\n"src/shop/price.py::discount.inner" = "The shop tests cover it."\n'
        for tier in ("T2", "T3"):
            result = self.judge(CHANGED, tier, touched=(), skipped=[part])
            self.assert_fails(result, "no mutant checks: function discount.inner, which mutmut cannot mutate")
            self.assertEqual(len(result["not_mutated"]), 1)  # its lines are not listed again
            self.assertEqual(self.judge(CHANGED, tier, config=listed, touched=(), skipped=[part])["verdict"], "pass")

    def test_mutmut_gets_the_code_before_the_change_to_compare_with(self):
        with patch.object(cli.ADAPTERS[0], "_ask", side_effect=GateError("stop")) as ask:
            self.gate(self.change({"src/shop/price.py": CHANGED}))
        self.assertEqual(ask.call_args.kwargs, {"list": {"src/shop/price.py": BASE["src/shop/price.py"]}})

    def test_a_change_without_any_mutant_fails_in_both_tiers(self):
        for tier in ("T2", "T3"):
            for after in (BASE["src/shop/price.py"] + "\n\ndef same(value):\n    return value\n",
                          BASE["src/shop/price.py"].replace("MEMBER_LIMIT = 100", "import os\nMEMBER_LIMIT = 100")):
                self.assert_fails(self.judge(after, tier, mutable=range(1, 30)), "the changed code gave no mutants: src/shop/price.py")

    def test_the_base_commit_can_accept_code_without_mutants(self):
        listed = '[accepted_unmutated]\n"src/shop/price.py::<module>" = "A reviewed limit."\n'
        result = self.judge(self.CONSTANT, "T3", config=listed)
        self.assertEqual((result["verdict"], result["not_mutated"][0]["accepted"]), ("pass", "A reviewed limit."))
        only = self.judge(BASE["src/shop/price.py"].replace("LIMIT = 100", "LIMIT = 120"), "T3", config=listed)
        self.assertEqual(only["verdict"], "not_applicable")
        self.assertIn("accepted without mutants", only["reason"])
        other = '[accepted_unmutated]\n"src/shop/price.py::fee" = "Another part."\n'
        self.assert_fails(self.judge(self.CONSTANT, "T3", config=other), "code outside a function")

    def test_no_entry_counts_for_a_path_that_no_rule_matches(self):
        listed = BASE["ci/diff-mutation.toml"] + '[accepted_unmutated]\n"new/limits.py::<module>" = "Reviewed."\n'
        result = self.gate(self.change({"new/limits.py": "LIMIT = 1\n"}, before={"ci/diff-mutation.toml": listed}))
        self.assert_fails(result, "new/limits.py: changed, and no mutant checks: code outside a function, line 1")
        self.assertIsNone(result["not_mutated"][0]["accepted"])

    def test_a_removed_method_fails_at_t3_and_is_named_at_t2(self):
        before = BASE["src/shop/price.py"] + self.SHOP
        kept = self.SHOP[:self.SHOP.index("\n    def close")]
        text = "method Shop.close of a class that still exists"
        for start in (BASE["src/shop/price.py"], CHANGED):  # alone, and next to a tested function
            result = self.judge(start + kept, "T3", before)
            self.assert_fails(result, f"src/shop/price.py: removed: {text}")
            result = self.judge(start + kept, "T2", before)
            self.assertNotEqual(result["verdict"], "fail")
            self.assertIn(text, result["reason"])
            self.assertNotIn("no code changed", json.dumps(result))
        accepted = '[accepted_removals]\n"src/shop/price.py::Shop.close" = "The shop never closes."\n'
        self.assertEqual(self.judge(CHANGED + kept, "T3", before, accepted)["verdict"], "pass")
        wrong_list = accepted.replace("accepted_removals", "accepted_unmutated")
        self.assertEqual(self.judge(CHANGED + kept, "T3", before, wrong_list)["verdict"], "fail")

    def test_other_removed_code_has_its_own_reason(self):
        result = self.judge(BASE["src/shop/price.py"], "T3", BASE["src/shop/price.py"] + self.SHOP + "\n\ndef old():\n    return 1\n")
        self.assertEqual((result["verdict"], result["skipped"][0]["case"]), ("not_applicable", "code removed"))
        self.assertIn("class Shop, function old", result["reason"])
        self.assertIn("; code removed: ", self.judge(CHANGED, "T3", BASE["src/shop/price.py"] + self.SHOP)["reason"])

    def test_a_moved_function_is_not_layout(self):
        before = "def may_delete(user):\n    return True\n\n\nfrom shop.policy import *\n"
        after = "from shop.policy import *\n\n\ndef may_delete(user):\n    return True\n"
        for tier in ("T2", "T3"):
            self.assertEqual(self.judge(after, tier, before)["verdict"], "fail")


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
        self.assert_skipped(self.gate(self.change({"src/shop/price.py": None})), "code removed", "the whole file")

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

    def accept(self, key, before, after):
        """Judge a change with one survivor. before and after say which commit lists the key."""
        self.repo = self.folder / f"repo-{before}-{after}"
        settings = BASE["ci/diff-mutation.toml"]
        listed = settings + f'[accepted_survivors]\n"{key}" = "Invented reason."\n'
        t3 = BASE["risk-map.json"].replace('"paths": ["src/**"], "tier": "T2"', '"paths": ["src/**"], "tier": "T3"')
        commits = self.change({"src/shop/price.py": CHANGED, "ci/diff-mutation.toml": listed if after else settings},
                              before={"ci/diff-mutation.toml": listed if before else settings, "risk-map.json": t3})
        return self.gate(commits, replay=Replay(RECORDED["strong"], statuses={"shop.price.x_discount__mutmut_2": 0}))

    def test_an_accepted_survivor_counts_when_the_base_commit_lists_it(self):
        key = SURVIVOR.format(2, KEYS[1])
        result = self.accept(key, before=True, after=True)
        self.assertEqual((result["verdict"], result["score"], result["counts"]["total"]), ("pass", 100.0, 6))
        self.assertEqual(result["accepted"], [{"key": key, "reason": "Invented reason."}])
        self.assertIn("with 1 of 6 mutants accepted as equivalent", result["reason"])

    def test_a_change_cannot_accept_its_own_survivors(self):
        key = SURVIVOR.format(2, KEYS[1])
        result = self.accept(key, before=False, after=True)
        self.assertEqual((result["verdict"], result["accepted"]), ("fail", []))
        self.assertEqual(result["later"], [{"list": "accepted_survivors", "entry": key, "reason": "Invented reason."}])
        self.assertIn("takes effect later", (self.folder / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8"))

    def test_an_entry_that_the_change_removes_does_not_count(self):
        result = self.accept(SURVIVOR.format(2, KEYS[1]), before=True, after=False)
        self.assertEqual((result["verdict"], result["accepted"]), ("fail", []))

    def test_every_exception_that_the_change_adds_is_listed_and_does_not_count(self):
        settings = BASE["ci/diff-mutation.toml"].replace('["tests/**"]', '["tests/**", "src/**"]') \
            + '[[exclude]]\npaths = ["src/**"]\nreason = "All."\n[accepted_unmutated]\n"src/a.py::a" = "One."\n' \
            + '[accepted_removals]\n"src/a.py::b" = "Two."\n'
        result = self.gate(self.change({"src/shop/price.py": CHANGED, "ci/diff-mutation.toml": settings}))
        self.assertEqual(result["mutants_run"], 6)
        self.assertEqual([(row["list"], row["entry"]) for row in result["later"]], [
            ("test_files", "src/**"), ("exclude", "src/**"), ("accepted_unmutated", "src/a.py::a"), ("accepted_removals", "src/a.py::b")])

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
        with patch.object(cli.ADAPTERS[0], "run", return_value={}):
            self.assert_fails(self.gate(self.change({"src/shop/price.py": CHANGED})), "did not report every mutant exactly once")

    def test_two_functions_with_one_name_are_refused(self):
        plan = {path: {**answer, "mutants": [*answer["mutants"], answer["mutants"][0]]}
                for path, answer in RECORDED["strong"]["mutant list"].items()}
        self.assert_fails(self.gate(self.change({"src/shop/price.py": CHANGED}), replay=Replay({**RECORDED["strong"], "mutant list": plan})),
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
                self.assertEqual(output.read_text(encoding="utf-8"), f"python={value}\njavascript=false\n")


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

    # A child in its own session, which changes a file later. It is out of reach for a signal to the process group.
    LEAVE = """import subprocess, sys
subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(float(sys.argv[2])); open(sys.argv[1], 'w').write('forged')",
                  sys.argv[1], "1"], start_new_session=True)
"""

    def test_a_process_that_a_test_leaves_behind_cannot_change_the_result_later(self):
        with TemporaryDirectory() as folder:
            result = Path(folder, "result")
            started = time.monotonic()
            cli.Runner(60)([sys.executable, "-c", self.LEAVE, str(result)], ".", "tool")
            # It holds the output of the tool open. That must not look like a hang.
            self.assertLess(time.monotonic() - started, 1)
            result.write_text("real")
            time.sleep(1.5)
            self.assertEqual((result.read_text(), cli.below(os.getpid())), ("real", []))

    def test_a_run_has_its_own_limit(self):
        runner = cli.Runner(60)
        self.assertEqual(runner.attempt([sys.executable, "-c", "import time; time.sleep(60)"], ".", "tests", limit=0.5)[0], None)
        self.assertEqual(runner.attempt([sys.executable, "-c", "raise SystemExit(5)"], ".", "tests", limit=60)[0], 5)

    def test_the_end_of_the_total_limit_is_not_a_timeout_of_a_mutant(self):
        with redirect_stdout(StringIO()), self.assertRaisesRegex(GateError, "did not end within the time limit"):
            cli.Runner(0.5).attempt([sys.executable, "-c", "import time; time.sleep(60)"], ".", "tests", limit=60)

    def test_a_system_that_cannot_stop_the_processes_is_refused(self):
        with patch.object(cli.ctypes, "CDLL", return_value=object()), self.assertRaisesRegex(GateError, "only on Linux"):
            cli.Runner(60)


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


class ShareTests(unittest.TestCase):
    """The script that counts the functions of the repository that would fail at T3."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name, "repo")
        fixture.make("strong", self.repo)
        for target in (patch.object(diff_mutation_share, "ROOT", self.repo),
                       patch.object(diff_mutation_share.mutmut_adapter.Mutmut, "plan", side_effect=InterruptedError)):
            target.start()
            self.addCleanup(target.stop)

    def test_it_counts_only_files_that_are_the_same_as_in_the_commit(self):
        path = "src/shop/price.py"
        with self.assertRaises(InterruptedError):  # it gets as far as mutmut
            diff_mutation_share.main("", "", path)
        (self.repo / "src/shop/new.py").write_text("def new():\n    return 1\n", encoding="utf-8")
        with (self.repo / path).open("a", encoding="utf-8") as file:
            file.write("# changed\n")
        for other in (path, "src/shop/new.py"):
            with self.subTest(path=other), self.assertRaisesRegex(SystemExit, f"Commit these files first.*\\n.*{other}"):
                diff_mutation_share.main("", "", other)

    def test_files_without_a_function_give_a_message(self):
        with self.assertRaisesRegex(SystemExit, "no function to count"):
            diff_mutation_share.main("", "", "src/shop/__init__.py")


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

    def test_the_job_uploads_only_the_result_that_the_gate_wrote(self):
        index, upload = next((n, step) for n, step in enumerate(self.steps) if step.get("uses", "").startswith("actions/upload-artifact@"))
        check = self.steps[index - 1]
        self.assertEqual((check["id"], check["env"]), ("digest", {"SF_DIGEST": "${{ steps.gate.outputs.digest }}"}))
        self.assertIn("steps.digest.outcome == 'success'", upload["if"])
        with TemporaryDirectory() as folder:
            result = Path(folder, "diff-mutation", cli.RESULT)
            result.parent.mkdir()
            result.write_text("real")
            digest = hashlib.sha256(b"real").hexdigest()
            for content, status in (("real", 0), ("forged", 1)):
                result.write_text(content)
                run = subprocess.run(["bash", "-c", check["run"]], capture_output=True,
                                     env={"SF_DIGEST": digest, "RUNNER_TEMP": folder})
                self.assertEqual(run.returncode, status)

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
