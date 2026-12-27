"""ci/count_tests.py: a suite that ran no tests, too few tests, or skipped a must-run test fails CI."""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import unittest
from unittest import mock

from ci import count_tests

ROOT = Path(__file__).resolve().parents[2]
CHECK = (ROOT / "ci/check.sh").read_text(encoding="utf-8")
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
PACKAGE = (ROOT / "package.json").read_text(encoding="utf-8")


class CountTestCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def count(self, source, *arguments, floor=1, must_run=(), **more):
        """Return the exit status and output of a run with these rules for the suite."""
        counts = self.root / "test-counts.json"
        counts.write_text(json.dumps({"example": {"floor": floor, "must_run": list(must_run), **more}}), encoding="utf-8")
        output = io.StringIO()
        with mock.patch.object(count_tests, "COUNTS", counts), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = count_tests.main("example", str(source), *arguments)
        return status, output.getvalue()

    def report(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path


class RuleTests(CountTestCase):
    TAP = "1..4\nok 1 first\nok 2 second # skip no tool\nok 3 third # skip\nok 4 fourth\n"

    def test_a_clean_run_prints_its_counts(self):
        self.assertEqual(self.count(self.report("run.tap", self.TAP), floor=2, must_run=["first", "fourth"]),
                         (0, "example: 2 ran, 2 skipped (floor 2)\n"))

    def test_skipped_tests_do_not_count_toward_the_floor(self):
        status, output = self.count(self.report("run.tap", self.TAP), floor=3)
        self.assertEqual(status, 1)
        self.assertIn("example: 2 tests ran, fewer than the floor of 3 in ci/test-counts.json\n", output)

    def test_no_tests_fails_whatever_the_floor(self):
        for name, text in (("empty.tap", "1..0\n"), ("skipped.tap", "1..1\nok 1 only # skip\n"),
                           ("empty.xml", "<testsuites><testsuite tests='0'/></testsuites>")):
            with self.subTest(name=name):
                status, output = self.count(self.report(name, text), floor=0)
                self.assertEqual(status, 1)
                self.assertIn("example: no tests ran\n", output)

    def test_a_tap_report_must_hold_every_test_of_its_plan(self):
        for text, problem in (("1..3\nok 1 a\nok 3 c\n", "2 tests passed, but the plan is 3"),
                              ("1..2\nok 1 a\nnot ok 2 b\n", "1 tests passed, but the plan is 2"),
                              ("1..2\nok 1 a\nok 1 a\n", "2 tests passed, but the plan is 2"),
                              ("1..1\nok 1 a\n1..1\nok 1 a\n", "2 tests passed, but the plan is 1 and 1"),
                              (f"1..{10**18}\nok 1 a\n", f"1 tests passed, but the plan is {10**18}"),
                              ("ok 1 a\n", "1 tests passed, but the plan is missing")):
            with self.subTest(text=text):
                status, output = self.count(self.report("run.tap", text))
                self.assertEqual(status, 1, output)
                self.assertIn(f"example: {problem}\n", output)

    def test_a_failed_tap_test_fails_whatever_its_name_holds(self):
        # Bats does not escape a # in the name of a test.
        for name in ("b # skip", "b # todo", "b # SKIP no tool", "b # TODO later", "# skip"):
            with self.subTest(name=name):
                status, output = self.count(self.report("run.tap", f"1..2\nok 1 a\nnot ok 2 {name}\n"))
                self.assertEqual((status, output), (1, "example: 1 tests passed, but the plan is 2\n"
                                                       "example: 1 ran, 0 skipped (floor 1)\n"))

    def test_a_not_ok_line_fails_also_when_the_plan_is_whole(self):
        # Real output of Bats when teardown_file fails: after the last planned test, or before the tests of the next file.
        for text, ran in (("1..2\nok 1 a\nok 2 b\nnot ok 3 teardown_file failed\n", 2),
                          ("1..3\nok 1 a\nok 2 b\nnot ok 3 teardown_file failed\nok 3 c\n", 3)):
            with self.subTest(text=text):
                self.assertEqual(self.count(self.report("run.tap", text)),
                                 (1, "example: the plan is complete, but the report has: not ok 3 teardown_file failed\n"
                                     f"example: {ran} ran, 0 skipped (floor 1)\n"))

    def test_only_the_top_level_of_a_tap_report_counts(self):
        # Bats writes no subtests, but a test can print such lines to file descriptor 3.
        text = "1..1\n    ok 1 printed\n    ok 2 printed\n    1..2\nok 1 a\n"
        self.assertEqual(self.count(self.report("run.tap", text)), (0, "example: 1 ran, 0 skipped (floor 1)\n"))

    def test_a_junit_report_that_holds_fewer_tests_than_it_declares_fails(self):
        for name, problem in (("lost-test.xml", "declares tests=3, but holds 2"),
                              ("lost-skip.xml", "declares skipped=2, but holds 1")):
            with self.subTest(name=name):
                status, output = self.count(ROOT / "ci/tests/fixtures/test-count-guard" / name)
                self.assertEqual(status, 1)
                self.assertIn(f"example: <testsuite> {problem}\n", output)

    def test_a_suite_can_ignore_the_totals_of_its_junit_report(self):
        # pytest 9 counts each passed subtest in "tests", but writes no testcase for it.
        report = self.report("run.xml", '<testsuite tests="3"><testcase name="a"/></testsuite>')
        self.assertEqual(self.count(report), (1, "example: <testsuite> declares tests=3, but holds 1\n"
                                                 "example: 1 ran, 0 skipped (floor 1)\n"))
        self.assertEqual(self.count(report, ignore_totals=True), (0, "example: 1 ran, 0 skipped (floor 1)\n"))

    def test_must_run_tests_may_not_be_skipped_or_missing(self):
        report = self.report("run.tap", self.TAP)
        for wanted, problem in (("second", "was skipped"), ("third", "was skipped"), ("fir", "is missing")):
            with self.subTest(wanted=wanted):
                status, output = self.count(report, must_run=[wanted])
                self.assertEqual(status, 1)
                self.assertIn(f"example: must-run test {problem}: {wanted}\n", output)

    def test_junit_ids_and_a_must_run_class_need_every_test_in_it(self):
        report = self.report("run.xml", textwrap.dedent("""\
            <testsuites><testsuite>
              <testcase classname="kit.test_a.Whole" name="test_one"/>
              <testcase classname="kit.test_a.Whole" name="test_two"/>
              <testcase classname="kit.test_a.Part" name="test_one"/>
              <testcase classname="kit.test_a.Part" name="test_two"><skipped message="requires root"/></testcase>
            </testsuite></testsuites>"""))
        self.assertEqual(self.count(report, floor=3, must_run=["kit.test_a.Whole", "kit.test_a.Part.test_one"]),
                         (0, "example: 3 ran, 1 skipped (floor 3)\n"))
        self.assertEqual(self.count(report, must_run=["kit.test_a.Part"])[0], 1)

    def test_a_failure_or_a_doctype_in_a_junit_report_fails(self):
        cases = '<testsuite><testcase classname="a" name="b"/><testcase classname="a" name="c">{}</testcase></testsuite>'
        status, output = self.count(self.report("run.xml", cases.format("<failure/>")))
        self.assertEqual((status, output), (1, "example: 1 tests failed\nexample: 2 ran, 0 skipped (floor 1)\n"))
        with self.assertRaisesRegex(ValueError, "DOCTYPE"):
            self.count(self.report("run.xml", "<!DOCTYPE testsuite>" + cases.format("")))

    def test_an_unreadable_report_or_unknown_suite_stops_the_run(self):
        for source in (self.root / "missing.tap", self.report("cut.xml", "<testsuites><testcase")):
            with self.subTest(source=source.name), self.assertRaises((OSError, SyntaxError)):
                self.count(source)
        with self.assertRaises(KeyError):
            count_tests.main("no-such-suite", str(self.report("run.tap", self.TAP)))


class DiscoverTests(CountTestCase):
    CASES = """\
        import unittest
        class Tests(unittest.TestCase):
            def test_passes(self): pass
            @unittest.skip("no tool")
            def test_skipped(self): pass
            def test_skips_a_part(self):
                with self.subTest(part=1): self.skipTest("no root")
        """

    def discover(self, source, **rules):
        (self.root / "test_example.py").write_text(textwrap.dedent(source), encoding="utf-8")
        self.addCleanup(sys.modules.pop, "test_example", None)
        with mock.patch.object(sys, "path", list(sys.path)):
            return self.count("discover", "-s", str(self.root), **rules)

    def test_counts_and_must_run_ids(self):
        status, output = self.discover(self.CASES, must_run=["test_example.Tests.test_passes"])
        self.assertEqual(status, 0, output)
        self.assertIn("example: 1 ran, 2 skipped (floor 1)\n", output)

    def test_a_skipped_subtest_fails_a_must_run_test(self):
        status, output = self.discover(self.CASES, must_run=["test_example.Tests.test_skips_a_part"])
        self.assertEqual(status, 1)
        self.assertIn("must-run test was skipped: test_example.Tests.test_skips_a_part", output)

    def test_a_failing_test_still_fails_the_run(self):
        status, output = self.discover("""\
            import unittest
            class Tests(unittest.TestCase):
                def test_fails(self): self.fail("planted")
            """)
        self.assertEqual(status, 1)
        self.assertIn("planted", output)
        self.assertIn("example: 1 ran, 0 skipped (floor 1)\n", output)

    def test_a_run_that_exits_before_its_end_fails(self):
        status, output = self.discover("""\
            import unittest
            class First(unittest.TestCase):
                def test_passes(self): pass
            class Second(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise SystemExit(0)
                def test_never_runs(self): self.fail("planted")
            """)
        self.assertEqual(status, 1, output)
        self.assertIn("example: the run stopped before its end (exit status 0)\n", output)

    def test_a_pattern_that_matches_nothing_fails_the_command(self):
        result = subprocess.run([sys.executable, "-m", "ci.count_tests", "journal-compat", "discover",
                                 "-s", "ci/tests", "-p", "test_renamed.py"],
                                cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("journal-compat: no tests ran\n", result.stderr)


class ParallelTests(CountTestCase):
    """--jobs: one process for each file, the same tests, and a failure for every file that does not finish."""

    def discover(self, files, **rules):
        for name, body in files.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("import os, sys, time, unittest\n" + textwrap.dedent(body), encoding="utf-8")
        # A subtest can write a file again within a second. Then Python would take a cached module for the new file.
        with mock.patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "1"}):
            return self.count("discover", "-s", str(self.root), "-v", "--jobs", "2", **rules)

    GOOD = """\
        class Good(unittest.TestCase):
            def test_one(self): pass
            @unittest.skip("no tool")
            def test_two(self): pass
        """

    def test_the_counts_and_rules_cover_all_files(self):
        # Good is also a test class of the module that imports it, so its tests run twice, as in one process.
        files = {"test_a.py": self.GOOD, "test_b.py": "from test_a import Good\n"}
        status, output = self.discover(files, floor=2, must_run=["test_a.Good.test_one"])
        self.assertEqual(status, 0, output)
        self.assertIn("example: 2 ran, 2 skipped (floor 2)\n", output)
        self.assertRegex(output, r"=== example: test_a\.py, \d+ s: passed\n")
        for rules in ({"floor": 3}, {"must_run": ["test_a.Good.test_two"]}):
            with self.subTest(rules=rules):
                self.assertEqual(self.discover(files, **rules)[0], 1)

    def test_a_failed_log_comes_last_and_in_one_piece(self):
        status, output = self.discover({"test_a.py": self.GOOD, "test_bad.py": """\
            class Bad(unittest.TestCase):
                def test_fails(self):
                    print("before", flush=True)
                    time.sleep(1)
                    self.fail("planted")
            """})
        self.assertEqual(status, 1)
        self.assertRegex(output, r"(?s)test_a\.py, \d+ s: passed.*=== example: test_bad\.py, \d+ s: exit status 1\n"
                                 r"test_fails [^\n]*before\n.*planted.*FAILED \(failures=1\)\n"
                                 r".*=== example: test_bad\.py, \d+ s: exit status 1\nexample: 2 ran, 1 skipped")

    def test_a_file_that_crashes_exits_or_hangs_fails(self):
        for body, problem in (("os._exit(0)", "ended early with exit status 0"), ("os.kill(os.getpid(), 9)", "exit status -9"),
                              ("raise SystemExit(0)", "exit status 1"), ("time.sleep(60)", "stopped after 10 s")):
            limit = 10 if "sleep" in body else 60
            with self.subTest(body=body), mock.patch.object(count_tests, "FILE_LIMIT_SECONDS", limit):
                status, output = self.discover({"test_a.py": self.GOOD, "test_stop.py": f"""\
                    class Stop(unittest.TestCase):
                        @classmethod
                        def setUpClass(cls):
                            print("the last words")
                            {body}
                        def test_never_runs(self): pass
                    """})
                self.assertEqual(status, 1, output)
                self.assertRegex(output, rf"=== example: test_stop\.py, \d+ s: {problem}\n")
                if limit == 60:
                    self.assertIn("the last words\n", output)
                # On a slow machine, the short limit can stop test_a.py too.
                self.assertRegex(output, r"example: \d+ discovered tests did not start: .*test_stop\.Stop\.test_never_runs\n")

    def test_a_file_that_cannot_be_imported_fails(self):
        status, output = self.discover({"test_a.py": self.GOOD, "test_broken.py": "import no_such_module\n"})
        self.assertEqual(status, 1)
        self.assertIn("No module named 'no_such_module'", output)

    def test_a_file_that_ends_the_discovery_fails(self):
        for body, problem in (("os._exit(0)", "exit status 0"), ("os.kill(os.getpid(), 9)", "exit status -9")):
            with self.subTest(body=body):
                status, output = self.discover({"test_a.py": self.GOOD, "test_stop.py": body + "\n"})
                self.assertEqual(status, 1, output)
                self.assertIn(f"example: the discovery of the tests ended early ({problem})\n", output)

    def test_a_file_that_gives_no_tests_fails(self):
        # unittest passes over all three without a word: no module name, no package and no test.
        for name, body in (("test_with space.py", self.GOOD), ("folder/test_b.py", self.GOOD), ("test_none.py", "")):
            with self.subTest(name=name):
                status, output = self.discover({"test_a.py": self.GOOD, name: body})
                self.assertEqual(status, 1, output)
                self.assertRegex(output, rf"=== example: {Path(name).name}, \d+ s: no tests ran\n")
                (self.root / name).unlink()

    def test_a_test_that_starts_twice_or_was_not_discovered_fails(self):
        # Each file gives other tests to the run than to the discovery.
        twice = """\
            def load_tests(loader, tests, pattern):
                times = 1 if pattern == "test*.py" else 2
                return unittest.TestSuite(loader.loadTestsFromTestCase(Good) for _ in range(times))
            """
        for change, problem in ((twice, "2 tests started twice or were not discovered: test_a.Good.test_one, test_a.Good.test_two"),
                                ("if 'list' in sys.argv: del Good.test_two\n",
                                 "1 tests started twice or were not discovered: test_a.Good.test_two"),
                                ("if 'file' in sys.argv: del Good.test_two\n", "1 discovered tests did not start: test_a.Good.test_two")):
            with self.subTest(change=change):
                status, output = self.discover({"test_a.py": textwrap.dedent(self.GOOD) + textwrap.dedent(change)})
                self.assertEqual(status, 1, output)
                self.assertIn(f"example: {problem}\n", output)


class RepositoryTests(unittest.TestCase):
    def test_every_suite_in_the_counts_file_is_checked_and_has_a_floor(self):
        counts = json.loads(count_tests.COUNTS.read_text(encoding="utf-8"))
        used = re.findall(r"-m ci\.count_tests ([a-z-]+) ", CHECK + CI + PACKAGE)
        used += re.findall(r"^ *bats_suite ([a-z-]+) ", CHECK, re.MULTILINE)
        # ci/check-terraform.sh checks every stack in one loop, and the host once more without the budget webhook.
        terraform = (ROOT / "ci/check-terraform.sh").read_text(encoding="utf-8")
        self.assertIn('  mock_test "$stack" "terraform-$(basename "$stack")"\n', terraform)
        used += re.findall(r'^ *mock_test "\$stack" ([a-z-]+) ', terraform, re.MULTILINE)
        self.assertIn('  python3 -m ci.count_tests "$suite" ', terraform)
        used += [f"terraform-{path.parent.name}" for path in
                 (ROOT / "hosting/paperclip-hermes/terraform/stacks").glob("*/main.tf")]
        self.assertEqual(set(used), set(counts))
        for suite, rules in counts.items():
            with self.subTest(suite=suite):
                self.assertEqual(set(rules) - {"ignore_totals"}, {"floor", "must_run"})
                self.assertIs(type(rules.get("ignore_totals", False)), bool)
                self.assertGreater(rules["floor"], 0)

    def test_no_suite_runs_without_the_count(self):
        workflows = [path.read_text(encoding="utf-8") for path in (ROOT / ".github/workflows").glob("*.yml")]
        for text in (CHECK, PACKAGE, *workflows):
            self.assertNotIn("-m unittest", text)
        self.assertEqual(re.findall(r"^ *bats .*", CHECK, re.MULTILINE),
                         ['  bats --tap "${bats_jobs[@]}" "$2" | tee "$reports/$1.tap"'])


if __name__ == "__main__":
    unittest.main()
