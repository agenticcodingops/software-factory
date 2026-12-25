#!/usr/bin/env python3
"""Fail when a test suite ran no tests, ran fewer than its floor, or skipped a must-run test.

  python3 -m ci.count_tests SUITE discover [ARGS]            run unittest discovery with ARGS, then check it
  python3 -m ci.count_tests SUITE discover [ARGS] --jobs N   the same, with N test files at a time
  python3 -m ci.count_tests SUITE REPORT                     check a finished run: .xml is JUnit XML, else TAP

With --jobs, each test file runs in a process of its own and its log is printed in one piece, the failed ones
last. The tests that the processes started must be exactly those that one discovery of the whole suite finds.
The discovery has its own process too, because a test file can end the process that imports it.

The floors and must-run tests are in ci/test-counts.json. Skipped tests do not count toward a floor.
Run it as a module, so that the current directory stays on sys.path as with "python3 -m unittest".
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
import xml.etree.ElementTree as ElementTree

COUNTS = Path(__file__).with_name("test-counts.json")
PROGRAM = "python3 -m unittest"
# The slowest file takes about 5 minutes alone on a CI runner. The limit stops a file that hangs, and shows its log,
# before the 45 minutes of the CI job are over, also when the file started late. A busy laptop can be much slower, and
# has no such job limit.
FILE_LIMIT_SECONDS = 20 * 60 if os.environ.get("CI") else 2 * 60 * 60


def check(suite, tests):
    """Print the counts of (test id, ran) pairs. Return 1 if they break the rules of the suite, else 0."""
    rules = json.loads(COUNTS.read_text(encoding="utf-8"))[suite]
    ran = sum(did_run for _, did_run in tests)
    print(f"{suite}: {ran} ran, {len(tests) - ran} skipped (floor {rules['floor']})", flush=True)
    problems = []
    if not ran:
        problems.append("no tests ran")
    elif ran < rules["floor"]:
        problems.append(f"{ran} tests ran, fewer than the floor of {rules['floor']} in ci/{COUNTS.name}")
    for wanted in rules["must_run"]:
        # An entry can name one test, or a class or module: then every test in it must run.
        found = [did_run for name, did_run in tests if name == wanted or name.startswith(wanted + ".")]
        if not found or not all(found):
            problems.append(f"must-run test {'was skipped' if found else 'is missing'}: {wanted}")
    for problem in problems:
        print(f"{suite}: {problem}", file=sys.stderr)
    return int(bool(problems))


class Result(unittest.TextTestResult):
    def startTestRun(self):
        super().startTestRun()
        self.started = []

    def startTest(self, test):
        super().startTest(test)
        self.started.append(test.id())


class Runner(unittest.TextTestRunner):
    resultclass = Result


class Listing(unittest.TestProgram):
    """Parse the arguments and discover the tests as unittest does, but run nothing."""

    def runTests(self):
        pass


def test_ids(tests):
    for test in tests:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()


def write_report(report, value):
    """Write the report in one step, so that a killed process leaves a whole report or none."""
    partial = report.with_suffix(".partial")
    partial.write_text(json.dumps(value), encoding="utf-8")
    partial.replace(report)


def list_tests(arguments, report):
    """Report the ids of all tests that unittest discovers, and the size of each file that matches the pattern."""
    listing = Listing(module=None, argv=[PROGRAM, *arguments], testLoader=unittest.TestLoader(), exit=False)
    sizes = {path.name: path.stat().st_size for path in Path(listing.start).rglob(listing.pattern)}
    write_report(report, [list(test_ids(listing.test)), sizes])
    return 0


def discover(suite, arguments, report=None):
    """Run the tests in this process. Then check them, or write them to a report for discover_in_parallel()."""
    # Before Python 3.12, unittest exits 0 when it finds no tests:
    # https://docs.python.org/3/library/unittest.html#command-line-interface
    try:
        result = unittest.main(module=None, argv=[PROGRAM, *arguments], testRunner=Runner,
                               testLoader=unittest.TestLoader(), exit=False).result
    except SystemExit as stop:
        # unittest lets sys.exit() in setUpClass() or setUpModule() end the run, even with status 0.
        print(f"{suite}: the run stopped before its end (exit status {stop.code})", file=sys.stderr)
        return 1
    # A skip inside subTest() is recorded for the subtest, so take the test it belongs to.
    skipped = {getattr(test, "test_case", test).id() for test, _ in result.skipped}
    tests = [(name, name not in skipped) for name in result.started]
    failed = 0
    if report:
        write_report(report, tests)
    else:
        failed = check(suite, tests)
    return failed or int(not result.wasSuccessful())


def discover_in_parallel(suite, arguments, jobs):
    # -u: a process that is killed must not take the last lines of its log with it.
    command = [sys.executable, "-u", "-m", "ci.count_tests", suite]

    def start(name):
        began, log, report = time.monotonic(), folder / f"{name}.log", folder / f"{name}.json"
        with log.open("wb") as stream:
            try:
                status = subprocess.run([*command, "file", str(report), *arguments, "-p", name],
                                        stdout=stream, stderr=subprocess.STDOUT, timeout=FILE_LIMIT_SECONDS).returncode
                problem = f"exit status {status}" if status else None
            except subprocess.TimeoutExpired:
                problem = f"stopped after {FILE_LIMIT_SECONDS} s"
        # Only a run that reached its end writes the report.
        tests = json.loads(report.read_text(encoding="utf-8")) if report.exists() else []
        if not problem and not tests:
            # unittest skips a file whose name is not a module name, or whose directory is not a package.
            problem = "no tests ran" if report.exists() else "ended early with exit status 0"
        output = log.read_text(encoding="utf-8", errors="replace")
        return f"=== {suite}: {name}, {time.monotonic() - began:.0f} s: {problem or 'passed'}\n{output}", problem, tests

    tests, failures = [], []
    with TemporaryDirectory() as temporary, ThreadPoolExecutor(jobs) as pool:
        folder = Path(temporary)
        listed = folder / "list.json"
        status = subprocess.run([*command, "list", str(listed), *arguments], timeout=FILE_LIMIT_SECONDS).returncode
        if status or not listed.exists():
            print(f"{suite}: the discovery of the tests ended early (exit status {status})", file=sys.stderr)
            return 1
        discovered, sizes = json.loads(listed.read_text(encoding="utf-8"))
        try:
            # The large files first, so that no long file starts last.
            for done in as_completed([pool.submit(start, name) for name in sorted(sizes, key=sizes.get, reverse=True)]):
                output, problem, started = done.result()
                tests += started
                if problem:
                    failures.append(output)
                else:
                    print(output, flush=True)
        finally:
            pool.shutdown(cancel_futures=True)
    for output in failures:
        print(output, flush=True)

    found, started = Counter(discovered), Counter(name for name, _ in tests)
    lost, extra = sorted((found - started).elements()), sorted((started - found).elements())
    for names, problem in ((lost, "discovered tests did not start"), (extra, "tests started twice or were not discovered")):
        if names:
            print(f"{suite}: {len(names)} {problem}: {', '.join(names[:10])}{', ...' if names[10:] else ''}",
                  file=sys.stderr)
    for output in failures:
        print(output.split("\n", 1)[0], file=sys.stderr)
    return check(suite, tests) or int(bool(failures or lost or extra))


def read_report(path):
    """Return the (test id, ran) pairs of a report, and what is wrong with the report itself."""
    if path.suffix == ".xml":
        # https://docs.pytest.org/en/stable/how-to/output.html#creating-junitxml-format-files
        return [(f"{case.get('classname')}.{case.get('name')}", case.find("skipped") is None)
                for case in ElementTree.parse(path).iter("testcase")], None
    # https://bats-core.readthedocs.io/en/stable/writing-tests.html#skip-easily-skip-tests
    text = path.read_text(encoding="utf-8")
    passed = re.findall(r"^ok (\d+) (.*?)( # skip.*)?$", text, re.MULTILINE)
    # The plan is the number of tests that Bats found: https://testanything.org/tap-specification.html#the-plan
    plans = re.findall(r"^1\.\.(\d+)$", text, re.MULTILINE)
    whole = len(plans) == 1 and [int(number) for number, _, _ in passed] == list(range(1, int(plans[0]) + 1))
    problem = None if whole else f"{len(passed)} tests passed, but the plan is {' and '.join(plans) or 'missing'}"
    return [(name, not skip) for _, name, skip in passed], problem


def main(suite, source, *arguments):
    if source == "discover":
        if arguments[-2:-1] == ("--jobs",):
            *arguments, _, jobs = arguments
            if int(jobs) > 1:
                return discover_in_parallel(suite, [source, *arguments], int(jobs))
        return discover(suite, [source, *arguments])
    if source == "file":
        # A process that discover_in_parallel() started for one test file.
        return discover(suite, arguments[1:], report=Path(arguments[0]))
    if source == "list":
        return list_tests(arguments[1:], Path(arguments[0]))
    tests, problem = read_report(Path(source))
    if problem:
        print(f"{suite}: {problem}", file=sys.stderr)
    return check(suite, tests) or int(bool(problem))


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
