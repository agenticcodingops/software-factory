"""The form of ci/count_tests.py for other repositories, and its action: a planted failure for every rule."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ci/count_tests.py"
FIXTURES = Path(__file__).with_name("fixtures") / "test-count-guard"
ACTION = ROOT / ".github/actions/test-count-guard"


def suite(name="unit", reports=("reports/good.xml",), min_tests=1, **rules):
    kind = "tap" if reports[0].endswith(".tap") else "junit"
    return {"name": name, "format": kind, "reports": list(reports), "min_tests": min_tests, **rules}


class GuardTestCase(unittest.TestCase):
    """Each test runs the script as a consumer does: from another directory, with only the standard library."""

    maxDiff = None

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.result, self.summary = self.root / "result.json", self.root / "summary.md"
        shutil.copytree(FIXTURES, self.root / "reports")

    def config(self, *suites):
        (self.root / "suites.json").write_text(json.dumps({"version": 1, "suites": suites}), encoding="utf-8")

    def run_guard(self, *arguments):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *arguments], cwd=self.root, capture_output=True,
                              text=True, check=False, env={"GITHUB_STEP_SUMMARY": str(self.summary)})

    def judge(self, *suites, arguments=()):
        """Return the finished process and its JSON result."""
        self.config(*suites)
        done = self.run_guard("--config=suites.json", "--json-out=result.json", *arguments)
        return done, json.loads(self.result.read_text(encoding="utf-8")) if self.result.exists() else None

    def assert_fails(self, broken, reasons):
        """The suite must fail with exactly these reasons, and a good suite next to it must still pass."""
        done, result = self.judge(broken, suite("good"))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertEqual(result["suites"][0]["reasons"], reasons)
        self.assertEqual([row["verdict"] for row in result["suites"]], ["fail", "pass"])
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(done.stderr, "".join(f"{broken['name']}: {reason}\n" for reason in reasons))
        self.assertIn("test-count-guard: fail, 1 of 2 suites passed\n", done.stdout)
        return result["suites"][0]


class RuleTests(GuardTestCase):
    def test_a_clean_run_prints_its_counts_and_writes_the_result(self):
        done, result = self.judge(suite(min_tests=3, must_run=["shop.Cart", "no_class"]),
                                  suite("bats", ["reports/good.tap"], min_tests=3, must_run=["adds", "cart.one"]))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(done.stdout, "unit: 3 passed / 4 total / 1 skipped / 0 failed (floor 3)\n"
                                      "bats: 3 passed / 6 total / 3 skipped / 0 failed (floor 3)\n"
                                      "test-count-guard: pass, 2 of 2 suites passed\n")
        self.assertEqual(result, {"schema": "sf-test-count/1", "suites": [
            {"name": "unit", "format": "junit", "passed": 3, "total": 4, "skipped": 1, "failed": 0, "floor": 3,
             "must_run_missing": [], "verdict": "pass", "reasons": []},
            {"name": "bats", "format": "tap", "passed": 3, "total": 6, "skipped": 3, "failed": 0, "floor": 3,
             "must_run_missing": [], "verdict": "pass", "reasons": []}], "verdict": "pass"})
        self.assertIn("| Suite | Passed | Total | Skipped | Failed | Floor | Verdict | Reasons |\n",
                      self.summary.read_text(encoding="utf-8"))
        self.assertIn("| unit | 3 | 4 | 1 | 0 | 3 | pass |  |\n", self.summary.read_text(encoding="utf-8"))

    def test_a_missing_report_fails_next_to_a_good_one(self):
        (self.root / "reports/folder.xml").mkdir()
        for pattern in ("reports/none-*.xml", "reports/folder.xml"):
            with self.subTest(pattern=pattern):
                self.assert_fails(suite(reports=["reports/good.xml", pattern]), [f"no report matches {pattern}"])

    def test_a_report_that_cannot_be_read_fails_next_to_a_good_one(self):
        (self.root / "reports/page.xml").write_text("<html><testcase name='a'/></html>", encoding="utf-8")
        (self.root / "reports/unnamed.xml").write_text("<testsuite><testcase/></testsuite>", encoding="utf-8")
        for name, problem in (("cut.xml", "no element found: line 2, column 0"),
                              ("page.xml", "not a JUnit report: the root element is html"),
                              ("unnamed.xml", "a testcase has no name")):
            with self.subTest(name=name):
                self.assert_fails(suite(reports=["reports/good.xml", f"reports/{name}"]),
                                  [f"reports/{name}: cannot read the report: {problem}"])

    def test_a_doctype_or_entity_is_refused(self):
        # Without the refusal this report is good: its entity expands to the class name of good.xml.
        text = (self.root / "reports/entity.xml").read_text(encoding="utf-8")
        plain = '<!DOCTYPE testsuites SYSTEM "http://localhost/none.dtd">\n<testsuites><testcase name="a"/></testsuites>'
        (self.root / "reports/plain.xml").write_text(plain, encoding="utf-8")
        (self.root / "reports/utf16.xml").write_text(text.replace("utf-8", "utf-16"), encoding="utf-16")
        for name in ("entity.xml", "plain.xml", "utf16.xml"):
            with self.subTest(name=name):
                self.assert_fails(suite(reports=["reports/good.xml", f"reports/{name}"]),
                                  [f"reports/{name}: cannot read the report: "
                                   "a DOCTYPE or an entity declaration is not allowed"])

    def test_no_tests_ran(self):
        (self.root / "reports/skipped.tap").write_text("1..1\nok 1 only # skip\n", encoding="utf-8")
        for name in ("empty.xml", "empty.tap", "skipped.tap"):
            with self.subTest(name=name):
                self.assert_fails(suite(reports=[f"reports/{name}"]), ["no tests ran"])

    def test_fewer_tests_than_the_floor(self):
        # Four tests are in the report, but a skipped test does not count toward the floor.
        self.assert_fails(suite(min_tests=4), ["3 tests ran, fewer than the floor of 4 in suites.json"])

    def test_a_must_run_test_that_was_skipped_or_is_missing(self):
        for wanted, problem in (("shop.Login.needs_root", "was skipped"), ("shop", "was skipped"),
                                ("shop.*.needs*", "was skipped"), ("shop.Cart.renamed", "is missing"),
                                ("shop.Car", "is missing"), ("shop.Cart.add[a-z]", "is missing")):
            with self.subTest(wanted=wanted):
                row = self.assert_fails(suite(must_run=["shop.*.adds", wanted]), [f"must-run test {problem}: {wanted}"])
                self.assertEqual(row["must_run_missing"], [wanted])

    def test_failures_and_errors(self):
        row = self.assert_fails(suite(reports=["reports/failed.xml"]), ["2 tests failed"])
        self.assertEqual((row["passed"], row["total"], row["skipped"], row["failed"]), (1, 3, 0, 2))
        self.assert_fails(suite(reports=["reports/failed.tap"]), ["1 tests failed"])
        lost = "the report has failures or errors that belong to no test"
        self.assert_fails(suite(reports=["reports/setup-error.xml"]), [f"reports/setup-error.xml: {lost}"])
        (self.root / "reports/count.xml").write_text(
            '<testsuites failures="1"><testsuite><testcase name="a"/></testsuite></testsuites>', encoding="utf-8")
        self.assert_fails(suite(reports=["reports/count.xml"]), [f"reports/count.xml: {lost}"])

    def test_a_failed_tap_test_fails_whatever_its_name_holds(self):
        # Bats does not escape a # in the name of a test.
        for name in ("b # skip", "b # todo", "b # SKIP no tool", "b # TODO later", "# skip"):
            for text in (f"1..2\nok 1 a\nnot ok 2 {name}\n",
                         f"1..2\nok 1 a\n    not ok 1 {name}\n    1..1\nnot ok 2 group\n",
                         f"1..2\nok 1 a\n    not ok 1 b\n    1..1\nok 2 {name}\n"):
                with self.subTest(text=text):
                    (self.root / "reports/run.tap").write_text(text, encoding="utf-8")
                    row = self.assert_fails(suite(reports=["reports/run.tap"]), ["1 tests failed"])
                    self.assertEqual((row["passed"], row["skipped"], row["failed"]), (1, 0, 1))

    def test_a_junit_report_that_holds_fewer_tests_than_it_declares(self):
        for name, problem in (("lost-test.xml", "<testsuite> declares tests=3, but holds 2"),
                              ("lost-skip.xml", "<testsuite> declares skipped=2, but holds 1")):
            with self.subTest(name=name):
                self.assert_fails(suite(reports=[f"reports/{name}"]), [f"reports/{name}: {problem}"])
                _, result = self.judge(suite(reports=[f"reports/{name}"], ignore_totals=True))
                self.assertEqual(result["verdict"], "pass")

    def test_a_junit_report_that_holds_more_tests_than_it_declares(self):
        # Real reports: pytest with pytest-rerunfailures, and jest-junit with two test.todo.
        for name, held, declared in (("pytest-rerun.xml", 4, 2), ("jest-todo.xml", 3, 1)):
            with self.subTest(name=name):
                problem = (f"<testsuite> declares tests={declared}, but holds {held}: a retried test or a todo test does "
                           "this, and ignore_totals switches it off")
                self.assert_fails(suite(reports=[f"reports/{name}"]), [f"reports/{name}: {problem}"])
                _, result = self.judge(suite(reports=[f"reports/{name}"], ignore_totals=True, min_tests=held))
                self.assertEqual(result["verdict"], "pass")

    def test_more_tests_than_declared_pass_in_nested_suites_or_without_a_total(self):
        # Node's runner counts a nested suite as one test of the suite that holds it.
        (self.root / "reports/no-total.xml").write_text(
            '<testsuite><testcase name="a"/><testcase name="b"/></testsuite>', encoding="utf-8")
        for name, total in (("node-nested.xml", 3), ("no-total.xml", 2)):
            with self.subTest(name=name):
                done, result = self.judge(suite(reports=[f"reports/{name}"], min_tests=total))
                self.assertEqual((done.returncode, result["suites"][0]["total"]), (0, total), done.stderr)

    def test_the_same_tests_in_two_reports(self):
        reports = self.root / "reports"
        shutil.copy(reports / "good.xml", reports / "good-copy.xml")
        # Another run of one of the tests is no copy of the file, but counts that test twice too.
        (reports / "good-again.xml").write_text(
            '<testsuite><testcase classname="shop.Cart" name="adds" time="2"/></testsuite>', encoding="utf-8")
        for name, count in (("good-copy.xml", 4), ("good-again.xml", 1)):
            with self.subTest(name=name):
                both = ["reports/good.xml", f"reports/{name}"]
                repeated = f"{count} tests are in more than one report, such as {'no_class' if count == 4 else 'shop.Cart.adds'}"
                self.assert_fails(suite(reports=both), [repeated])
                _, result = self.judge(suite(reports=both, repeated_tests=True))
                self.assertEqual((result["verdict"], result["suites"][0]["total"]), ("pass", 4 + count))


class ReportTests(GuardTestCase):
    def test_a_file_that_two_patterns_match_counts_once(self):
        _, result = self.judge(suite(reports=["reports/good.xml", "reports/goo*.xml", "./**/good.xml"]))
        self.assertEqual(result["suites"][0]["total"], 4)

    def test_a_disabled_googletest_test_is_skipped(self):
        (self.root / "reports/google.xml").write_text(
            '<testsuites><testsuite><testcase name="a" status="run"/><testcase name="b" status="notrun"/>'
            "</testsuite></testsuites>", encoding="utf-8")
        _, result = self.judge(suite(reports=["reports/google.xml"]))
        self.assertEqual((result["suites"][0]["passed"], result["suites"][0]["skipped"]), (1, 1))

    def test_a_broken_tap_report_fails(self):
        plan = "{} tests passed, but the plan is {}"
        lost = "subtests have no result of the test that holds them"
        indent = "a test has a wrong indent: subtests must be indented by 4 spaces"
        for text, problems in (
                ("1..3\nok 1 - a\nok 2 - b\n", [plan.format(2, 3)]),
                ("1..1\nok 1 - a\nok 2 - b\n", [plan.format(2, 1)]),
                ("ok 1 - a\n", [plan.format(1, "missing")]),
                ("1..2\nok 1 - a\nok 1 - a\n", [plan.format(2, 2)]),
                (f"1..{10**18}\nok 1 - a\n", [plan.format(1, 10**18)]),
                ("1..1\nok 1 - a\nBail out! no database\n", ["the run bailed out"]),
                ("1..1\nok 1 - a\n  ---\nnot ok 2 - b\n", ["the details of the last test do not end"]),
                ("    ok 1 - a\n    1..2\nok 1 - b\n1..1\n", [plan.format(1, 2)]),
                ("1..1\nok 1 - a\n    1..1\n    ok 1 - b\n", [lost]),
                ("  not ok 1 - b\n  1..1\nok 1 - a\n1..1\n", [indent]),
                ("\tok 1 - b\n\tok 2 - c\n\t1..2\nok 1 - a\n1..1\n", [indent]),
                ("ok 1 - a\n    1..1\n    ok 1 - b\n1..1\n", [lost])):
            with self.subTest(text=text):
                (self.root / "reports/run.tap").write_text(text, encoding="utf-8")
                self.assert_fails(suite(reports=["reports/run.tap"]), [f"reports/run.tap: {problem}" for problem in problems])

    def test_tap_outcomes(self):
        for text, counts in (
                ("1..2\nok\nok - b\n", (2, 0, 0)),  # The number and the name are optional.
                ("1..3\nok 1 # skip\nok 2 a # Skipped: no tool\nok 3 b # SKIP see #12 # 3\n", (0, 3, 0)),
                ("1..2\nok 1 a # TODO\nok 2 b # todo later\n", (0, 2, 0)),
                ("1..2\nok 1 a \\# skip\nok 2 b #1 todo\n", (2, 0, 0)),
                ("    ok 1 - a # SKIP\n    1..1\nok 1 - all skipped\n1..1\n", (0, 1, 0)),
                ("    1..0\nok 1 - empty group\n1..1\n", (0, 0, 0)),
                ("    ok 1 - a\n    not ok 2 - b\n    1..2\nok 1 - group\n1..1\n", (1, 0, 1)),
                ("    ok 1 - a\n    1..1\nnot ok 1 - group\n1..1\n", (1, 0, 1)),
                ("    ok 1 - a\n    1..1\nok 1 - group # TODO\n1..1\n", (0, 1, 0)),
                ("  ok, a line that is no test\nok 1 - a\n  1..9\n1..1\n", (1, 0, 0)),
                ("        ok 1 - a\n        1..1\n    ok 1 - b\n    1..1\nok 1 - c\n1..1\n", (1, 0, 0))):
            with self.subTest(text=text):
                (self.root / "reports/run.tap").write_text(text, encoding="utf-8")
                _, result = self.judge(suite(reports=["reports/run.tap"]))
                row = result["suites"][0]
                self.assertEqual((row["passed"], row["skipped"], row["failed"]), counts)
                self.assertFalse([reason for reason in row["reasons"] if "run.tap" in reason])

    def test_a_long_line_does_not_hang_the_guard(self):
        for text in (f"ok 1 a{' ' * 200_000}b\n1..1\n", f"ok 1 a{' #' * 100_000} b\n1..1\n"):
            with self.subTest(text=text[:10]):
                (self.root / "reports/run.tap").write_text(text, encoding="utf-8")
                self.config(suite(reports=["reports/run.tap"]))
                done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--config=suites.json"], cwd=self.root,
                                      capture_output=True, text=True, check=False, timeout=20)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_strange_name_cannot_carry_a_command_to_the_runner(self):
        (self.root / "reports/number.xml").write_text('<testsuite failures="##[error]planted"/>', encoding="utf-8")
        self.assert_fails(suite(reports=["reports/number.xml"]),
                          ["reports/number.xml: cannot read the report: "
                           "invalid literal for int() with base 10: '## [error]planted'", "no tests ran"])
        for name in ("a ##[error]planted", "a \N{BELL}##[error]planted"):
            with self.subTest(name=name):
                for report in ("one.tap", "two.tap"):
                    (self.root / "reports" / report).write_text(f"1..1\nok 1 {name}\n", encoding="utf-8")
                done, result = self.judge(suite(reports=["reports/one.tap", "reports/two.tap"]))
                self.assertEqual(done.returncode, 1)
                self.assertIn("## [error]planted", done.stderr)
                for text in (done.stdout, done.stderr, *result["suites"][0]["reasons"]):
                    self.assertNotIn("##[", text)
        (self.root / "reports/a##[error]b.xml").write_text("", encoding="utf-8")
        done, _ = self.judge(suite(reports=["reports/a*"]))
        self.assertIn("reports/a## [error]b.xml: cannot read the report", done.stderr)

    def test_a_strange_name_cannot_imitate_a_line_or_a_table_cell(self):
        (self.root / "reports/a\n::error::b|c.xml").write_text("", encoding="utf-8")
        done, _ = self.judge(suite(reports=["reports/a*"]))
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("\n::error", done.stderr)
        self.assertRegex(self.summary.read_text(encoding="utf-8"), r"\| fail \| [^|\n]*b&#124;c\.xml[^|\n]* \|\n")


class UsageTests(GuardTestCase):
    def test_only_the_named_suites_are_checked(self):
        suites = suite("good"), suite("other good"), suite("bad", ["reports/empty.xml"])
        done, result = self.judge(*suites, arguments=["--suite=good", "--suite=other good"])
        self.assertEqual((done.returncode, [row["name"] for row in result["suites"]]), (0, ["good", "other good"]))
        done, result = self.judge(*suites, arguments=["--suite=good", "--suite=typo"])
        self.assertEqual((done.returncode, result), (2, None))
        self.assertIn("no suite with the name typo\n", done.stderr)

    def test_a_bad_config_exits_2_and_leaves_no_old_result(self):
        good = suite()
        for change, problem in (({"min_tests": 0}, '"min_tests" must be a whole number of at least 1'),
                                ({"min_tests": True}, '"min_tests" must be a whole number of at least 1'),
                                ({"min_tests": "5"}, '"min_tests" must be a whole number of at least 1'),
                                ({"floor": 5}, "has unknown keys: floor"),
                                ({"format": "trx"}, '"format" must be "junit" or "tap"'),
                                ({"reports": []}, '"reports" must be a list'), ({"reports": "a"}, '"reports" must be a list'),
                                ({"must_run": "a"}, '"must_run" must be a list'), ({"must_run": [""]}, '"must_run" must be a list'),
                                ({"repeated_tests": "no"}, '"repeated_tests" must be true or false'),
                                ({"ignore_totals": 1}, '"ignore_totals" must be true or false'),
                                ({"name": "a|b"}, '"name" must start with'), ({"name": "a "}, "not end with a space")):
            with self.subTest(change=change):
                self.assert_bad_config({"version": 1, "suites": [good | change]}, problem)
        for key in ("name", "format", "reports", "min_tests"):
            with self.subTest(missing=key):
                self.assert_bad_config({"version": 1, "suites": [{k: v for k, v in good.items() if k != key}]}, f"lacks {key}")
        for config, problem in (({"version": 1, "suites": []}, '"suites" must be a list with at least one suite'),
                                ({"version": 2, "suites": [good]}, '"version" must be 1'),
                                ({"version": 1, "suites": [good, good]}, "the name unit is used twice"),
                                ({"version": 1, "suites": ["unit"]}, "suite 1 must be an object"),
                                ({"suites": [good]}, 'the keys "version" and "suites"'), ([], 'the keys "version" and "suites"'),
                                ("{", "Expecting property name"),
                                ('{"version": 1, "version": 1, "suites": []}', "the same key twice")):
            with self.subTest(config=config):
                self.assert_bad_config(config, problem)

    def assert_bad_config(self, config, problem):
        text = config if isinstance(config, str) else json.dumps(config)
        (self.root / "suites.json").write_text(text, encoding="utf-8")
        self.result.write_text('{"verdict": "pass"}', encoding="utf-8")
        done = self.run_guard("--config=suites.json", "--json-out=result.json")
        self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
        self.assertIn("test-count-guard: nothing was checked, config suites.json: ", done.stderr)
        self.assertIn(problem, done.stderr)
        self.assertFalse(self.result.exists())

    def test_usage_and_output_errors_exit_2(self):
        self.config(suite())
        for arguments in ([], ["--config=none.json"], ["--config=suites.json", "--floor=1"], ["--suite=unit"],
                          ["--config=suites.json", "--json-out=none/result.json"],
                          ["--config=suites.json", "--json-out=./suites.json"]):
            with self.subTest(arguments=arguments):
                done = self.run_guard(*(arguments or ["--"]))
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertNotIn("Traceback", done.stderr)
                self.assertTrue((self.root / "suites.json").exists())

    def test_imports_only_the_standard_library(self):
        names = set(re.findall(r"^\s*(?:import|from) (\w+)", SCRIPT.read_text(encoding="utf-8"), re.MULTILINE))
        self.assertLessEqual(names, sys.stdlib_module_names)


class ActionTests(GuardTestCase):
    """The action's own script, with only the action's repository next to it, as GitHub downloads it."""

    def setUp(self):
        super().setUp()
        self.action = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))
        self.step, = self.action["runs"]["steps"]

    def run_action(self, **inputs):
        output, temp = self.root / "output", self.root / "temp"
        output.write_text("", encoding="utf-8")
        temp.mkdir(exist_ok=True)
        values = {name: rules["default"] for name, rules in self.action["inputs"].items()} | inputs
        environment = {name: values[re.fullmatch(r"\$\{\{ inputs\.([a-z-]+) \}\}", value)[1]]
                       for name, value in self.step["env"].items()}
        # https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idstepsshell
        done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", self.step["run"]],
                              cwd=self.root, capture_output=True, text=True, check=False, env={
                                  "PATH": os.environ["PATH"], "GITHUB_ACTION_PATH": str(ACTION), "RUNNER_TEMP": str(temp),
                                  "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(self.summary), **environment})
        return done, dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())

    def test_the_inputs_go_through_the_environment(self):
        self.assertNotIn("${{", self.step["run"])
        self.assertEqual(self.step["env"], {"CONFIG": "${{ inputs.config }}", "SUITES": "${{ inputs.suites }}",
                                            "JSON_OUT": "${{ inputs.json-out }}"})
        self.assertNotIn("uses", self.step)

    def test_a_pass_a_failure_and_a_bad_config(self):
        self.config(suite("good"), suite("other good"), suite("bad", ["reports/empty.xml"]))
        (self.root / "ci").mkdir()
        (self.root / "suites.json").rename(self.root / "ci/test-suites.json")
        done, outputs = self.run_action()
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("bad: no tests ran\n", done.stderr)
        self.assertEqual(set(outputs), set(self.action["outputs"]))
        self.assertEqual(json.loads(Path(outputs["result"]).read_text(encoding="utf-8"))["verdict"], "fail")
        done, outputs = self.run_action(suites="good\nother good\n", **{"json-out": "result.json"})
        self.assertEqual((done.returncode, outputs), (0, {"result": "result.json"}), done.stderr)
        self.assertEqual([row["name"] for row in json.loads(self.result.read_text(encoding="utf-8"))["suites"]],
                         ["good", "other good"])
        for inputs in ({"config": "none.json"}, {"suites": "$(touch planted)"}, {"json-out": "a\nresult=b"}):
            with self.subTest(inputs=inputs):
                done, outputs = self.run_action(**inputs)
                self.assertEqual((done.returncode, outputs), (2, {}), done.stderr)
        self.assertFalse((self.root / "planted").exists())

    def test_no_result_when_nothing_was_checked(self):
        # The guard refuses to overwrite its config, and that file is no result.
        self.config(suite())
        done, outputs = self.run_action(config="suites.json", **{"json-out": "suites.json"})
        self.assertEqual((done.returncode, outputs), (2, {}), done.stderr)

    def test_a_config_of_the_base_commit(self):
        # docs/test-count-guard.md shows this for pull requests: a lower floor in the change has no effect.
        self.config(suite(min_tests=9))
        (self.root / "base/ci").mkdir(parents=True)
        (self.root / "suites.json").rename(self.root / "base/ci/test-suites.json")
        self.config(suite(min_tests=1))
        done, _ = self.run_action(config="base/ci/test-suites.json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("unit: 3 tests ran, fewer than the floor of 9 in base/ci/test-suites.json\n", done.stderr)


if __name__ == "__main__":
    unittest.main()
