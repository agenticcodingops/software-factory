#!/usr/bin/env python3
"""Fail when a test suite ran no tests, ran fewer than its floor, or skipped a must-run test.

  python3 -m ci.count_tests SUITE discover [ARGS]            run unittest discovery with ARGS, then check it
  python3 -m ci.count_tests SUITE discover [ARGS] --jobs N   the same, with N test files at a time
  python3 -m ci.count_tests SUITE REPORT                     check a finished run: .xml is JUnit XML, else TAP
  python3 ci/count_tests.py --config FILE [--suite NAME ...] [--json-out FILE]
                                                             check the reports of another repository

With --jobs, each test file runs in a process of its own and its log is printed in one piece, the failed ones
last. The tests that the processes started must be exactly those that one discovery of the whole suite finds.
The discovery has its own process too, because a test file can end the process that imports it.

The floors and must-run tests are in ci/test-counts.json. Skipped tests do not count toward a floor.
Run it as a module, so that the current directory stays on sys.path as with "python3 -m unittest".

The form with --config is for the action .github/actions/test-count-guard. The same rules apply, but they come from
FILE. docs/test-count-guard.md documents its format, the JSON result and the exit statuses. Python standard library only.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import glob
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


def broken_rules(tests, floor, must_run, source):
    """Return what is wrong with (test id, ran) pairs, and the must-run entries that did not run."""
    ran = sum(did_run for _, did_run in tests)
    problems, not_run = [], []
    if not ran:
        problems.append("no tests ran")
    elif ran < floor:
        problems.append(f"{ran} tests ran, fewer than the floor of {floor} in {source}")
    for wanted in must_run:
        # An entry can name one test, or a class or module: then every test in it must run. A * stands for any text.
        # The other wildcards of fnmatch stay plain text, because pytest writes parameters as test_name[value].
        pattern = re.compile(".*".join(map(re.escape, wanted.split("*"))) + r"(\..*)?", re.DOTALL)
        found = [did_run for name, did_run in tests if pattern.fullmatch(name)]
        if not found or not all(found):
            problems.append(f"must-run test {'was skipped' if found else 'is missing'}: {wanted}")
            not_run.append(wanted)
    return problems, not_run


def check(suite, tests):
    """Print the counts of (test id, ran) pairs. Return 1 if they break the rules of the suite, else 0."""
    rules = json.loads(COUNTS.read_text(encoding="utf-8"))[suite]
    ran = sum(did_run for _, did_run in tests)
    print(f"{suite}: {ran} ran, {len(tests) - ran} skipped (floor {rules['floor']})", flush=True)
    problems, _ = broken_rules(tests, rules["floor"], rules["must_run"], f"ci/{COUNTS.name}")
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


class NoDoctype(ElementTree.TreeBuilder):
    """Refuse a document type. Entities can be declared only there, so none can be expanded or fetched."""

    def doctype(self, name, pubid, system):
        raise ValueError("a DOCTYPE or an entity declaration is not allowed")


def read_junit(path):
    """Return the (test id, outcome) pairs of a JUnit XML report, and what is wrong with the report itself."""
    # https://docs.pytest.org/en/stable/how-to/output.html#creating-junitxml-format-files
    root = ElementTree.parse(path, ElementTree.XMLParser(target=NoDoctype())).getroot()
    if root.tag not in ("testsuites", "testsuite"):
        raise ValueError(f"not a JUnit report: the root element is {root.tag}")
    tests = []
    for case in root.iter("testcase"):
        if not case.get("name"):
            raise ValueError("a testcase has no name")
        if case.find("failure") is not None or case.find("error") is not None:
            outcome = "failed"
        # GoogleTest marks a disabled test only with this attribute.
        elif case.find("skipped") is not None or case.get("status") in ("notrun", "disabled", "skipped"):
            outcome = "skipped"
        else:
            outcome = "passed"
        tests.append((".".join(filter(None, (case.get("classname"), case.get("name")))), outcome))
    # A suite can fail outside its tests, for example in its setup.
    declared = sum(int(suite.get(kind) or 0) for suite in root.iter() if suite.tag in ("testsuites", "testsuite")
                   for kind in ("failures", "errors"))
    unnamed = declared or any(suite.find(kind) is not None for suite in root.iter("testsuite")
                              for kind in ("failure", "error"))
    if unnamed and not any(outcome == "failed" for _, outcome in tests):
        return tests, ["the report has failures or errors that belong to no test"]
    return tests, []


# https://testanything.org/tap-version-14-specification.html
TAP_LINE = re.compile(r"(?P<indent> *)(?:1\.\.(?P<plan>\d+)(?:\s*#.*)?"
                      r"|(?P<not>not )?ok(?!\S)(?: +(?P<number>\d+)(?!\S))?(?: +-(?!\S))? *(?P<name>.*?)"
                      r"(?P<directive>\s*(?<!\S)#\s*(?i:skip|todo\b).*)?)")


class TapLevel:
    """The plan and the tests of one level of a TAP report. Subtests are one level deeper."""

    def __init__(self):
        self.plans, self.numbers, self.passed, self.tests = [], [], 0, []

    def add(self, found, subtests):
        outcome = "skipped" if found["directive"] else "failed" if found["not"] else "passed"
        self.numbers.append(int(found["number"] or len(self.numbers) + 1))
        self.passed += outcome != "failed"
        name = found["name"] or str(self.numbers[-1])
        if subtests is None:
            self.tests.append((name, outcome))
            return
        # Subtests replace the test that holds them: its own "ok" would hide that all of them were skipped.
        tests = [(f"{name}.{inner}", outcome if outcome == "skipped" else result) for inner, result in subtests]
        if outcome == "failed" and all(result != "failed" for _, result in tests):
            tests.append((name, outcome))
        self.tests += tests

    def problems(self):
        # The plan is the number of tests that the runner found.
        if len(self.plans) == 1 and self.numbers == list(range(1, self.plans[0] + 1)):
            return []
        return [f"{self.passed} tests passed, but the plan is {' and '.join(map(str, self.plans)) or 'missing'}"]


def read_tap(path):
    """Return the (test id, outcome) pairs of a TAP 13 or 14 report, and what is wrong with the report itself."""
    levels, problems, yaml, last_test = [TapLevel()], [], None, None

    def close(depth):
        """End the levels deeper than this one. Return their tests, or None if there are none."""
        subtests = None
        while len(levels) > depth + 1:
            level = levels.pop()
            problems.extend(level.problems())
            subtests = level.tests + (subtests or [])
        return subtests

    def without_parent(subtests):
        if subtests is not None:
            problems.append("subtests have no result of the test that holds them")
            levels[-1].tests += subtests

    for line in path.read_text(encoding="utf-8-sig").split("\n"):
        line = line.rstrip()
        if yaml is not None:
            # The details of a test can hold any text, also lines that look like TAP.
            if line == yaml + "...":
                yaml = None
            continue
        indent = len(line) - len(line.lstrip(" "))
        if last_test is not None and indent > last_test and line.strip() == "---":
            yaml = " " * indent
            continue
        last_test = None
        if line.lstrip().startswith("Bail out!"):
            problems.append("the run bailed out")
        found = TAP_LINE.fullmatch(line)
        if not found or indent % 4:  # Subtests are indented by 4 spaces.
            continue
        depth = indent // 4
        subtests = close(depth)
        levels += [TapLevel() for _ in range(depth + 1 - len(levels))]
        if found["plan"]:
            without_parent(subtests)
            levels[-1].plans.append(int(found["plan"]))
        else:
            levels[-1].add(found, subtests)
            last_test = indent
    if yaml is not None:
        problems.append("the details of the last test do not end")
    without_parent(close(0))
    return levels[0].tests, problems + levels[0].problems()


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("an object has the same key twice")
    return dict(pairs)


def shown(text):
    """Keep a strange name on one line, so that it cannot imitate a line of the log."""
    return text if text.isprintable() else ascii(text)


def read_config(path):
    """Return the suites of a config file. Raise ValueError for anything that is not in its documented format."""
    def texts(value):
        return isinstance(value, list) and all(isinstance(text, str) and text and text.isprintable() for text in value)

    config = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(config, dict) or set(config) != {"version", "suites"}:
        raise ValueError('the config must be an object with the keys "version" and "suites"')
    if type(config["version"]) is not int or config["version"] != 1:
        raise ValueError('"version" must be 1')
    if not isinstance(config["suites"], list) or not config["suites"]:
        raise ValueError('"suites" must be a list with at least one suite')
    names = set()
    for number, suite in enumerate(config["suites"], 1):
        where = f"suite {number}"
        if not isinstance(suite, dict):
            raise ValueError(f"{where} must be an object")
        required = {"name", "format", "reports", "min_tests"}
        if missing := required - set(suite):
            raise ValueError(f"{where} lacks {', '.join(sorted(missing))}")
        if unknown := set(suite) - required - {"must_run"}:
            raise ValueError(f"{where} has unknown keys: {shown(', '.join(sorted(unknown)))}")
        if not isinstance(suite["name"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._/-]*", suite["name"]):
            raise ValueError(f'{where}: "name" must start with a letter or digit, and hold only those, spaces and . _ / -')
        if suite["name"] in names:
            raise ValueError(f"{where}: the name {suite['name']} is used twice")
        names.add(suite["name"])
        if suite["format"] not in ("junit", "tap"):
            raise ValueError(f'{where}: "format" must be "junit" or "tap"')
        if not texts(suite["reports"]) or not suite["reports"]:
            raise ValueError(f'{where}: "reports" must be a list with at least one path or glob')
        if type(suite["min_tests"]) is not int or suite["min_tests"] < 1:
            raise ValueError(f'{where}: "min_tests" must be a whole number of at least 1')
        if not texts(suite.get("must_run", [])):
            raise ValueError(f'{where}: "must_run" must be a list of test ids')
    return config["suites"]


def check_reports(suite, source):
    """Return the result of one suite of a config file, as the JSON output holds it."""
    reasons, reports, tests = [], {}, []
    for pattern in suite["reports"]:
        files = [name for name in sorted(glob.glob(pattern, recursive=True)) if os.path.isfile(name)]
        if not files:
            reasons.append(f"no report matches {pattern}")
        # Two patterns can match one file. Its tests count once.
        reports.update((os.path.realpath(name), name) for name in files)
    for name in reports.values():
        try:
            found, problems = (read_junit if suite["format"] == "junit" else read_tap)(Path(name))
        except (OSError, ValueError, LookupError, SyntaxError) as error:
            found, problems = [], [f"cannot read the report: {error}"]
        tests += found
        reasons += [shown(f"{name}: {problem}") for problem in problems]
    counts = Counter(outcome for _, outcome in tests)
    if counts["failed"]:
        reasons.append(f"{counts['failed']} tests failed")
    broken, not_run = broken_rules([(name, outcome != "skipped") for name, outcome in tests],
                                   suite["min_tests"], suite.get("must_run", []), source)
    reasons += broken
    return {"name": suite["name"], "format": suite["format"], "passed": counts["passed"], "total": len(tests),
            "skipped": counts["skipped"], "failed": counts["failed"], "floor": suite["min_tests"],
            "must_run_missing": not_run, "verdict": "fail" if reasons else "pass", "reasons": reasons}


def summary_table(suites):
    def cell(text):
        # Test ids and paths are plain text, not Markdown or HTML.
        return re.sub(r"[^\w ./:,-]", lambda found: f"&#{ord(found[0])};", str(text))

    rows = [("Suite", "Passed", "Total", "Skipped", "Failed", "Floor", "Verdict", "Reasons"),
            ("---", *["---:"] * 5, "---", "---")]
    rows += [(suite["name"], suite["passed"], suite["total"], suite["skipped"], suite["failed"], suite["floor"],
              suite["verdict"], "<br>".join(map(cell, suite["reasons"]))) for suite in suites]
    return "### Test counts\n\n" + "".join(f"| {' | '.join(map(str, row))} |\n" for row in rows) + "\n"


def guard(arguments):
    """Check the reports that a config file names. Return 0 (pass), 1 (a suite failed) or 2 (nothing was judged)."""
    parser = argparse.ArgumentParser(prog="count_tests.py", allow_abbrev=False,
                                     description="Check the test reports that a config file names.")
    parser.add_argument("--config", required=True, help="path of the config file")
    parser.add_argument("--suite", action="append", help="check only this suite; can be repeated")
    parser.add_argument("--json-out", type=Path, help="write the result to this file")
    options = parser.parse_args(arguments)
    if options.json_out and options.json_out.resolve() == Path(options.config).resolve():
        parser.error("--json-out would overwrite the config file")
    try:
        if options.json_out:
            # An old result must not outlive a run that judges nothing.
            options.json_out.unlink(missing_ok=True)
        suites = read_config(options.config)
        if unknown := set(options.suite or ()) - {suite["name"] for suite in suites}:
            raise ValueError(f"no suite with the name {shown(', '.join(sorted(unknown)))}")
    except (OSError, ValueError) as error:
        print(f"test-count-guard: nothing was checked, config {shown(options.config)}: {shown(str(error))}", file=sys.stderr)
        return 2
    results = [check_reports(suite, shown(options.config)) for suite in suites
               if not options.suite or suite["name"] in options.suite]
    for result in results:
        print("{name}: {passed} passed / {total} total / {skipped} skipped / {failed} failed (floor {floor})"
              .format(**result), flush=True)
        for reason in result["reasons"]:
            print(f"{result['name']}: {reason}", file=sys.stderr, flush=True)
    failed = [result["name"] for result in results if result["verdict"] == "fail"]
    verdict = "fail" if failed else "pass"
    try:
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                summary.write(summary_table(results))
        if options.json_out:
            write_report(options.json_out, {"schema": "sf-test-count/1", "suites": results, "verdict": verdict})
    except OSError as error:
        print(f"test-count-guard: cannot write the result: {error}", file=sys.stderr)
        return 2
    print(f"test-count-guard: {verdict}, {len(results) - len(failed)} of {len(results)} suites passed", flush=True)
    return int(bool(failed))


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
    report = Path(source)
    junit = report.suffix == ".xml"
    tests, problems = (read_junit if junit else read_tap)(report)
    if failed := sum(outcome == "failed" for _, outcome in tests):
        problems.append(f"{failed} tests failed" if junit else
                        f"{len(tests) - failed} tests passed, but the plan is {len(tests)}")
    for problem in problems:
        print(f"{suite}: {problem}", file=sys.stderr)
    return check(suite, [(name, outcome != "skipped") for name, outcome in tests]) or int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(guard(sys.argv[1:]) if sys.argv[1:2] and sys.argv[1].startswith("-") else main(*sys.argv[1:]))
