#!/usr/bin/env python3
"""Fail when a test suite ran no tests, ran fewer than its floor, or skipped a must-run test.

  python3 -m ci.count_tests SUITE discover [ARGS]   run unittest discovery with ARGS, then check it
  python3 -m ci.count_tests SUITE REPORT            check a finished run: .xml is JUnit XML, else TAP

The floors and must-run tests are in ci/test-counts.json. Skipped tests do not count toward a floor.
Run it as a module, so that the current directory stays on sys.path as with "python3 -m unittest".
"""

import json
from pathlib import Path
import re
import sys
import unittest
import xml.etree.ElementTree as ElementTree

COUNTS = Path(__file__).with_name("test-counts.json")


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


def discover(suite, arguments):
    # Before Python 3.12, unittest exits 0 when it finds no tests:
    # https://docs.python.org/3/library/unittest.html#command-line-interface
    try:
        result = unittest.main(module=None, argv=["python3 -m unittest", *arguments], testRunner=Runner,
                               testLoader=unittest.TestLoader(), exit=False).result
    except SystemExit as stop:
        # unittest lets sys.exit() in setUpClass() or setUpModule() end the run, even with status 0.
        print(f"{suite}: the run stopped before its end (exit status {stop.code})", file=sys.stderr)
        return 1
    # A skip inside subTest() is recorded for the subtest, so take the test it belongs to.
    skipped = {getattr(test, "test_case", test).id() for test, _ in result.skipped}
    failed = check(suite, [(name, name not in skipped) for name in result.started])
    return failed or int(not result.wasSuccessful())


def read_report(path):
    if path.suffix == ".xml":
        # https://docs.pytest.org/en/stable/how-to/output.html#creating-junitxml-format-files
        return [(f"{case.get('classname')}.{case.get('name')}", case.find("skipped") is None)
                for case in ElementTree.parse(path).iter("testcase")]
    # https://bats-core.readthedocs.io/en/stable/writing-tests.html#skip-easily-skip-tests
    return [(match[1], match[2] is None) for match in
            re.finditer(r"^ok \d+ (.*?)( # skip.*)?$", path.read_text(encoding="utf-8"), re.MULTILINE)]


def main(suite, source, *arguments):
    if source == "discover":
        return discover(suite, [source, *arguments])
    return check(suite, read_report(Path(source)))


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
