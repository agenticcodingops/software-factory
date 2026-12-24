"""ci/count_tests.py: a suite that ran no tests, too few tests, or skipped a must-run test fails CI."""

import contextlib
import io
import json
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

    def count(self, source, *arguments, floor=1, must_run=()):
        """Return the exit status and output of a run with these rules for the suite."""
        counts = self.root / "test-counts.json"
        counts.write_text(json.dumps({"example": {"floor": floor, "must_run": list(must_run)}}), encoding="utf-8")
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


class RepositoryTests(unittest.TestCase):
    def test_every_suite_in_the_counts_file_is_checked_and_has_a_floor(self):
        counts = json.loads(count_tests.COUNTS.read_text(encoding="utf-8"))
        used = re.findall(r"-m ci\.count_tests ([a-z-]+) ", CHECK + CI + PACKAGE)
        used += re.findall(r"^ *bats_suite ([a-z-]+) ", CHECK, re.MULTILINE)
        self.assertEqual(set(used), set(counts))
        for suite, rules in counts.items():
            with self.subTest(suite=suite):
                self.assertEqual(set(rules), {"floor", "must_run"})
                self.assertGreater(rules["floor"], 0)

    def test_no_suite_runs_without_the_count(self):
        workflows = [path.read_text(encoding="utf-8") for path in (ROOT / ".github/workflows").glob("*.yml")]
        for text in (CHECK, PACKAGE, *workflows):
            self.assertNotIn("-m unittest", text)
        self.assertEqual(re.findall(r"^ *bats .*", CHECK, re.MULTILINE), ['  bats --tap "$2" | tee "$reports/$1.tap"'])


if __name__ == "__main__":
    unittest.main()
