#!/usr/bin/env python3
"""Prove that the tests of a change can fail: red on the base commit, green on the head commit (ADR 0002, item c).

  red-green.py --base-sha SHA --head-sha SHA [--output FILE]       plan, run both sides and judge, on one machine
  red-green.py --step plan|base|head|judge ...                     one part, for sf-red-green.yml

BASE is the merge base of the two commits. The test files that the change adds or edits run against the source of
BASE, and again against the head. The risk map comes from BASE, so a change cannot exempt itself. The steps "base" and
"head" run code of the change. The steps "plan" and "judge" only read git and the two results, and the workflow gives
them machines of their own. README.md in this folder documents the inputs, the verdicts and the limits.

Exit status of a judged run: 0 for pass, not-judged and not-applicable, else 1. 2 is a usage error. With
"--fail-on-not-judged true", a change of which something was not judged is unproven.
"""

import argparse
import base64
from datetime import datetime, timezone
import gzip
import importlib.util
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
import uuid
import zlib

REPOSITORY = Path(__file__).resolve().parents[3]
EVIDENCE = "red-green"
SIDES = ("base", "head")
RED = ("failed", "error")
OUTCOMES = ("passed", *RED, "skipped", "unproven")
# "not-judged" is no proof. It is green because the job found nothing about a test. Only make_plan may give it, from Git and
# the settings of the caller, never from what a test run reports.
GREEN = ("pass", "not-judged", "not-applicable")
NO_RUNNER = "no adapter of the calling workflow matches this file, so this job has no runner for it"
# The verdict for one selected test, by its outcome on the base (rows) and on the head (columns). "red" is failed or error.
# A test without a result counts as unproven. "proof": the test shows what the mode asks for. "neutral": allowed, but
# it shows nothing. A run passes with one proof or more, and with no "fail" and no "unproven" (see judge).
COLUMNS = ("passed", "red", "skipped", "unproven")
VERDICTS = {
    "red-green": {
        "red": ("proof", "fail", "fail", "unproven"),
        "passed": ("neutral", "fail", "fail", "unproven"),
        "skipped": ("neutral", "fail", "neutral", "unproven"),
        "unproven": ("unproven", "fail", "fail", "unproven")},
    # A refactor: every test must pass on both sides. A failure on the base disproves the claim.
    "green-green": {
        "red": ("fail", "fail", "fail", "fail"),
        "passed": ("proof", "fail", "fail", "unproven"),
        "skipped": ("unproven", "fail", "unproven", "unproven"),
        "unproven": ("unproven", "fail", "fail", "unproven")},
}
DEFAULT_ADAPTERS = '[{"adapter":"unittest","globs":["**/tests/test_*.py"]},{"adapter":"bats","globs":["**/*.bats"]}]'
MAX_MINUTES = 45  # the jobs that run the tests stop after 60
# Linux refuses an environment variable of 128 KiB or more, and the judge gets each result in one.
MAX_RESULT = 120_000
MAX_PATHS = 10  # the files that one line of the summary names. The JSON result has every file in "tests"
# The verdict comes from these files. A change of one of them is judged by its own version of the gate.
SELF = ("hosting/paperclip-hermes/tools/red-green.py", ".github/workflows/sf-red-green.yml", "risk-map/risk_map.py")
# Names that usually hold tests. When no adapter takes such a file, the job lists it as not judged.
TEST_NAME = re.compile(r"(test_[^/]*|[^/]*_test)\.(py|sh|cjs|mjs|js|ts|go|rb|rs|c|cc|cpp|exs|dart)|[^/]*_spec\.rb|(.*_)?tests?\.rs"
                       r"|(Test[A-Z0-9_][^/]*|[^/]*(Tests?|TestCase|Spec|[a-z0-9]IT))\.(java|kt|scala|groovy|cs|fs|vb|php|swift)"
                       r"|[^/]*\.(test|spec)\.[cm]?[jt]sx?|[^/]*\.Tests\.ps1|[^/]*\.tftest\.(hcl|json)|[^/]*\.bats")
# These say that the test could not run, not that the code is wrong. ADR 0002 counts them as unproven.
NOT_AN_ANSWER = {"ImportError", "ModuleNotFoundError", "SyntaxError", "IndentationError", "TabError", "TimeoutError",
                 "TimeoutExpired", "MemoryError", "SystemExit", "KeyboardInterrupt", "GeneratorExit",
                 # A plugin of pytest can report a skip or an xfail as a failure.
                 "SkipTest", "Skipped", "XFailed"}
# The start of a Bats line that shows the failed command, up to a place where a command can start.
FAILED_COMMAND = r"^#   `(.*([;&|({!]|\b(if|then|elif|else|while|until|do|builtin|command)\s))?\s*"
# Bats says this when it, or the shell of a test file, cannot load or open a file.
NOT_LOADED = re.compile(r"^# (bats_load_safe: Could not find|Could not find library|Error while sourcing library loader) "
                        r"|^# (.*\.bats|bash): line \d+: .*: No such file or directory$"
                        "|" + FAILED_COMMAND + r"(source|\.)\s", re.MULTILINE)
# Bats reports a test that calls "exit 0" as failed, but no check failed.
EXITED = re.compile(FAILED_COMMAND + r"exit\b(?!\s+[1-9])", re.MULTILINE)
# The details of a test that was spoiled outside its body. Many tests can share the cause.
OUTSIDE = " outside the test body"
BATS_SETUP = "setup or teardown failed"
# What a test process may see. No token, no secret, and no path of a GitHub command file.
KEEP_ENVIRONMENT = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "CI", "LD_LIBRARY_PATH", "pythonLocation",
                    "RUNNER_OS", "RUNNER_ARCH", "RUNNER_TOOL_CACHE", "AGENT_TOOLSDIRECTORY")

# Both Python runners use this. Only a frame of the test function shows that the test itself had started. setUp, tearDown,
# cleanups, fixtures and decorators such as patch are not the test.
DESCRIBE = """
import inspect, json, os, sys
TREE = os.getcwd()

def describe(function, error):
    # The error is (type, value, traceback). Return whether it comes from the test, and the names of its classes.
    code, trace = getattr(inspect.unwrap(function), "__code__", None), error[2]
    while trace and trace.tb_frame.f_code is not code:
        trace = trace.tb_next
    names = [item.__name__ for item in error[0].__mro__]
    for member in getattr(error[1], "exceptions", ()):
        names += describe(None, (type(member), member, None))[1]
    return [trace is not None, names]

def origin(error):
    # Where an error outside the test comes from: the first function of the tested tree, such as setUp, and the message.
    trace, place = error[2], ""
    while trace and not place:
        path = trace.tb_frame.f_code.co_filename
        if path.startswith(TREE + os.sep):
            place = f"{trace.tb_frame.f_code.co_name} at {os.path.relpath(path, TREE)}:{trace.tb_lineno}"
        trace = trace.tb_next
    try:
        message = str(error[1]).strip().partition("\\n")[0].replace(TREE, ".")
    except Exception:
        message = ""
    return [place, message[:200]]

def save(report, data):
    # The caller opened the report before any test code ran. So it does not matter what the tests did to the umask, to the
    # user of this process or to the folder.
    os.lseek(report, 0, os.SEEK_SET)
    os.ftruncate(report, 0)
    with os.fdopen(report, "w", encoding="utf-8") as stream:
        json.dump(data, stream)
"""
# Runs one test file in a process of its own and writes what happened. The outcome is decided in grade().
UNITTEST_DRIVER = DESCRIBE + """
import unittest
report, top, start, name = sys.argv[1:]
report = os.open(report, os.O_WRONLY)
del sys.argv[1:]
events, problems = {}, []

class Result(unittest.TextTestResult):
    def note(self, test, kind, error=None):
        function = getattr(test, getattr(test, "_testMethodName", ""), None)
        in_body, names = describe(function, error) if error else (True, [])
        if test.id() not in events and kind != "skipped":
            problems.append(test.id() + " failed: " + "".join(names[:1]) + "".join(", " + text for text in origin(error) if text))
        else:
            events.setdefault(test.id(), []).append([kind, in_body, names, ["", ""] if in_body else origin(error)])

    def startTest(self, test):
        super().startTest(test)
        events.setdefault(test.id(), [])

    def addSuccess(self, test):
        super().addSuccess(test)
        self.note(test, "passed")

    def addFailure(self, test, error):
        super().addFailure(test, error)
        self.note(test, "failed", error)

    def addError(self, test, error):
        super().addError(test, error)
        self.note(test, "error", error)

    def addSubTest(self, test, subtest, error):
        super().addSubTest(test, subtest, error)
        if error:
            self.note(test, "failed" if issubclass(error[0], test.failureException) else "error", error)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.note(getattr(test, "test_case", test), "skipped")

    def addExpectedFailure(self, test, error):
        super().addExpectedFailure(test, error)
        self.note(test, "skipped")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        events[test.id()].append(["unproven", True, ["unexpected success"]])

loader = unittest.TestLoader()
suite = loader.discover(start, pattern=name, top_level_dir=top)
if loader.errors:
    problems += ["import failed: " + error.strip().splitlines()[-1] for error in loader.errors]
else:
    unittest.TextTestRunner(resultclass=Result, verbosity=2).run(suite)
save(report, {"events": events, "problems": problems})
"""
# "python -m pytest", but it also finds the plugin. A worker of pytest-xdist gets this sys.path, and loads the plugin too.
PYTEST_DRIVER = """
import os, sys
sys.path[0] = os.getcwd()
sys.path.append(sys.argv.pop(1))
import pytest
raise SystemExit(pytest.main())
"""
# A JUnit report has only the text of an exception. It does not say where it comes from, or what its parent classes are.
PYTEST_PLUGIN = DESCRIBE + """
import pytest
tests, finished, again, problems = {}, set(), set(), []
target = os.open(os.path.join(os.path.dirname(__file__), "report"), os.O_WRONLY)

def pytest_collectreport(report):
    if report.failed:
        # The last line has the exception, after an "E" of pytest.
        problems.append("import failed: " + str(report.longrepr).strip().split("\\n")[-1].removeprefix("E ").strip())

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if call.excinfo:
        error, kind = call.excinfo, "error"
        in_body, names = describe(getattr(item, "function", None), (error.type, error.value, error.tb))
        if issubclass(error.type, pytest.fail.Exception) and str(error.value).startswith("Timeout"):
            names = ["TimeoutError"]  # from pytest-timeout
        elif issubclass(error.type, (AssertionError, pytest.fail.Exception)) and not issubclass(error.type, pytest.xfail.Exception):
            kind = "failed"
        report.red_green = [kind, in_body, names, ["", ""] if in_body else origin((error.type, error.value, error.tb))]

def pytest_runtest_logreport(report):
    events, text = tests.setdefault(report.nodeid, []), str(report.longrepr)
    error = getattr(report, "red_green", None)
    if report.nodeid in again and (report.outcome == "skipped" or report.outcome == "passed" and report.when == "call"):
        events.append(["unproven", True, ["another result in a rerun"]])
    elif report.outcome == "skipped":
        events.append(["skipped", True, []])
    elif report.outcome == "failed" and text.startswith("[XPASS(strict)]") or report.outcome == "passed" and hasattr(report, "wasxfail"):
        events.append(["unproven", True, ["unexpected success"]])
    elif report.outcome == "failed" and not error and text.startswith("contains ") and "failed subtest" in text:
        pass  # pytest 9: each failed subtest has a report of its own
    elif report.outcome in ("failed", "rerun"):
        # "rerun" is an earlier attempt, from pytest-rerunfailures. Every attempt must fail for a test to be red.
        events.append(error or ["error", True, []])
        if report.outcome == "rerun":
            again.add(report.nodeid)
    elif report.outcome != "passed":
        events.append(["unproven", True, ["unknown outcome"]])
    elif report.when == "call":
        events.append(["passed", True, []])
    if report.when == "teardown":
        finished.add(report.nodeid)

def pytest_sessionfinish(session):
    # A worker of pytest-xdist sends its reports to the main process.
    if not hasattr(session.config, "workerinput"):
        save(target, {"events": tests, "missing": session.testscollected - len(finished), "problems": problems})
"""


class Problem(Exception):
    """Why a run, or a file of it, proves nothing."""


class Report(NamedTuple):
    """What a runner wrote, and the name, mode and owner of the file, for a message about it."""

    text: str
    state: str


def shown(text, limit=300):
    """Keep text from the tested code on one line, so that it cannot imitate a line of the report."""
    text = text if text.isprintable() else ascii(text)
    return text if len(text) <= limit else text[:limit] + "..."


def plural(count, noun):
    return f"{count} {noun}{'' if count == 1 else 's'}"


def load_risk_map():
    """The only place that knows where the risk-map checker is."""
    spec = importlib.util.spec_from_file_location("risk_map", REPOSITORY / "risk-map/risk_map.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


risk_map = load_risk_map()


def git(repository, *arguments):
    done = subprocess.run(["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", *arguments], cwd=repository,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if done.returncode:
        message = done.stderr.decode("utf-8", "replace").strip()
        raise Problem(f"git {arguments[0]} failed: {shown(message)}")
    return done.stdout.decode("utf-8", "surrogateescape")


# Plan: what the change owes, and which tests it brings.

def read_adapters(text):
    """Return the adapters in the order of the caller. An unknown name is kept: its files are then unproven."""
    try:
        adapters = json.loads(text)
        good = isinstance(adapters, list) and adapters and all(
            isinstance(item, dict) and {"adapter", "globs"} <= set(item) <= {"adapter", "globs", "args", "root"}
            and isinstance(item["adapter"], str) and isinstance(item.get("root", False), bool) and item["globs"]
            and all(isinstance(item.get(key, []), list) and all(isinstance(entry, str) for entry in item.get(key, []))
                    for key in ("globs", "args"))
            and all(re.fullmatch(risk_map.GLOB, pattern) for pattern in item["globs"]) for item in adapters)
    except ValueError:
        good = False
    if not good:
        raise Problem('adapters must be a JSON list of {"adapter": name, "globs": [globs]}, with optional "args" and "root"')
    return adapters


def classify(repository, base, map_path, paths):
    """Class the change with the map of BASE. Without a usable map, every path is T3 and owes red-green."""
    try:
        text = git(repository, "show", f"{base}:{map_path}")
        policy = risk_map.parse(text, datetime.now(timezone.utc).date())
        return policy, risk_map.classify(policy, paths, map_path), None
    except (Problem, ValueError) as error:
        rows = [{"path": path, "tier": "T3", "no_rule": True, "refactor_allowed": False} for path in paths]
        return ({}, {"effective_tier": "T3", "paths": rows, "evidence_owed": [EVIDENCE], "exclusions_applied": [],
                     "waivers_applied": []}, f"The base commit has no usable risk map, so every path is T3: {shown(str(error))}")


def is_support(path):
    return any(part in ("test", "tests") for part in PurePosixPath(path).parts[:-1])


def make_plan(options):
    """Decide everything that does not need a test run. The judge does it again, and does not trust the runners."""
    plan = {"base": None, "head": None, "tier": None, "mode": None, "result": None, "reason": None, "self_modified": False,
            "files": [], "support": [], "unknown": [], "not_judged": [], "deleted_tests": [], "notes": [],
            "strict": options.fail_on_not_judged == "true"}
    if options.event != "pull_request":
        if options.event == "pull_request_target":
            raise Problem("pull_request_target gives the code of a change more rights than it may have: use pull_request")
        plan.update(result="not-applicable", reason=f"the event is {shown(options.event)}, not pull_request")
        return plan
    for name, sha in (("--base-sha", options.base_sha), ("--head-sha", options.head_sha)):
        if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
            raise Problem(f"{name} must be a commit SHA of 40 hexadecimal digits")
    if not (math.isfinite(options.timeout) and 0 < options.timeout <= MAX_MINUTES):
        raise Problem(f"the timeout must be more than 0 and at most {MAX_MINUTES} minutes")
    if options.fail_on_not_judged not in ("true", "false"):
        raise Problem("fail-on-not-judged must be true or false")
    adapters = read_adapters(options.adapters)
    repository = options.repo
    head = plan["head"] = git(repository, "rev-parse", "--verify", options.head_sha + "^{commit}").strip()
    base = plan["base"] = git(repository, "merge-base", options.base_sha, head).strip()
    # --no-renames lists both names of a renamed file. .gitmodules of the change must not hide a submodule.
    fields = git(repository, "diff", "--no-renames", "--ignore-submodules=none", "--name-status", "-z", base, head,
                 "--").split("\0")[:-1]
    changed = dict(zip(fields[1::2], fields[::2]))
    if not changed:
        raise Problem("the change has no changed paths")
    caller = re.fullmatch(r"[^/]+/[^/]+/(\.github/workflows/[^@]+)@.+", options.workflow_ref or "")
    own = [path for path in (*SELF, *(caller.groups() if caller else ())) if path in changed]
    if own:
        plan["self_modified"] = True
        plan["notes"].append(f"This change edits {', '.join(map(shown, own))}. The verdict comes from code or settings "
                             "under review: treat it as advice only.")

    policy, classed, note = classify(repository, base, options.map, list(changed))
    plan["notes"] += [note] if note else []
    plan["tier"] = tier = classed["effective_tier"]
    if EVIDENCE not in classed["evidence_owed"]:
        if tier in ("T0", "T1"):
            reason = f"the change is {tier}, and red-green starts at T2"
        else:
            entries = [entry for entry in (*classed["exclusions_applied"], *classed["waivers_applied"])
                       if entry["evidence"] == EVIDENCE]
            reason = (f"the change is {tier}, but the risk map of the base commit excludes red-green for its paths: "
                      + " ".join(shown(entry["reason"]) for entry in entries))
        plan.update(result="not-applicable", reason=reason)
        return plan
    # A breaking change ("refactor!:") is no refactor. Without permission for every path, the claim does not count.
    claimed = re.match(r"refactor(\([^()]*\))?: ", options.title or "")
    allowed = all(row["refactor_allowed"] for row in classed["paths"])
    plan["mode"] = "green-green" if claimed and allowed else "red-green"
    if claimed and not allowed:
        plan["notes"].append("The title says refactor, but the risk map of the base commit does not allow that for every "
                             "changed path. The claim is ignored.")

    excluded = [pattern for kind in ("exclusions", "waivers") for entry in policy.get(kind, [])
                if EVIDENCE in entry["evidence"] for pattern in entry["paths"]]
    no_rule = {row["path"] for row in classed["paths"] if row["no_rule"]}
    for path in sorted(path for path, status in changed.items() if status != "D"):
        adapter = next((item for item in adapters if risk_map.matches_any(item["globs"], path)), None)
        if adapter and adapter["adapter"] in RUNNERS:
            plan["files"].append({**adapter, "path": path})
        elif adapter:
            # The caller asks for this file, so the job should be able to run it.
            if path in no_rule or not risk_map.matches_any(excluded, path):
                plan["unknown"].append(f"{shown(path)}: unknown runner {shown(adapter['adapter'])}")
        elif TEST_NAME.fullmatch(PurePosixPath(path).name) and "fixtures" not in path.split("/"):
            if path in no_rule or not risk_map.matches_any(excluded, path):
                plan["not_judged"].append({"path": path, "reason": NO_RUNNER})
        elif is_support(path):
            plan["support"].append(path)
    # A renamed or moved test is a deleted path and a new one. The new one can have a name that nothing here knows as a test.
    plan["deleted_tests"] = sorted(
        path for path, status in changed.items() if status == "D"
        and (any(risk_map.matches_any(item["globs"], path) for item in adapters) or TEST_NAME.fullmatch(PurePosixPath(path).name)))
    if not plan["files"] and not plan["unknown"]:
        if plan["not_judged"]:
            why = f"the job has no runner for the {plural(len(plan['not_judged']), 'test file')} of this change"
        elif plan["deleted_tests"] or plan["support"]:
            why = "this change adds or edits no file that the job knows as a test"
        else:
            why = "this change adds or edits no test file"
        if plan["deleted_tests"]:
            why += f", and it deletes, moves or renames {plural(len(plan['deleted_tests']), 'test file')}: see the list"
        if plan["support"]:
            why += f". It also changes {plural(len(plan['support']), 'other file')} in a test folder: see the list"
        plan.update(result="not-judged", reason=f"no test was selected: {why}. This is no proof. The change is {tier}, and a "
                                                "reviewer must decide whether it needs a test that this job can run")
    return plan


# Run: execute the tests of one side. Everything here handles code of the change.

def environment():
    return {**{name: os.environ[name] for name in KEEP_ENVIRONMENT if name in os.environ}, "PYTHONDONTWRITEBYTECODE": "1"}


def grade(events):
    """Reduce the events of one test to an outcome and a short detail. One unproven event is enough to spoil the test.

    A test passes only when its runner says so. No event at all is unproven, too.
    """
    found = {}
    for kind, in_body, names, *_ in events:
        detail = names[0] if names else ""
        if kind in RED and not in_body:
            kind, detail = "unproven", detail + OUTSIDE
        elif kind == "error" and not names:
            kind, detail = "unproven", "unknown error"
        elif kind == "error" and NOT_AN_ANSWER & set(names):
            kind = "unproven"
        found.setdefault(kind, detail)
    for kind in ("unproven", "failed", "error", "skipped", "passed"):
        if kind in found:
            return [kind, shown(found[kind])]
    return ["unproven", "the test did not run"]


def find_causes(outcomes, report):
    """Return {test: [place, message]} for the tests that were spoiled outside their body. Only the summary uses this."""
    events = json.loads(report.text)["events"] if report.text else {}
    causes = {}
    for name, (outcome, detail) in outcomes.items():
        if outcome == "unproven" and detail.endswith(OUTSIDE):
            origin = next(event[3] for event in events[name] if event[0] in RED and not event[1])
            causes[name] = [shown(origin[0]), shown(origin[1])]
        elif outcome == "unproven" and detail == BATS_SETUP:
            causes[name] = ["", ""]
    return causes


def unittest_command(item, tree, report):
    # Discovery needs the first folder above the file that is not a package.
    start = top = (tree / item["path"]).parent
    while (top / "__init__.py").is_file() and top != tree:
        top = top.parent
    return [sys.executable, "-c", UNITTEST_DRIVER, str(report), str(top), str(start), Path(item["path"]).name]


def unittest_outcomes(item, status, output, report):
    if status or not report.text:
        raise Problem(f"the run ended early (exit status {status}). {report.state}")
    data = json.loads(report.text)
    if data["problems"]:
        raise Problem("; ".join(data["problems"]))
    return {name: grade(events) for name, events in data["events"].items()}


def pytest_command(item, tree, report):
    # https://docs.pytest.org/en/stable/reference/reference.html#hooks
    report.with_name("red_green_plugin.py").write_text(PYTEST_PLUGIN, encoding="utf-8")
    return [sys.executable, "-c", PYTEST_DRIVER, str(report.parent), "-q", "-p", "red_green_plugin", "-p", "no:cacheprovider",
            "--rootdir=.", *item.get("args", []), "./" + item["path"]]


def pytest_outcomes(item, status, output, report):
    if not report.text:
        raise Problem(f"pytest exit status {status}. {report.state}")
    data = json.loads(report.text)
    if status not in (0, 1):
        raise Problem(f"pytest exit status {status}" + "".join(": " + text for text in data["problems"][:1]))
    if data["missing"] > 0:
        raise Problem(f"{data['missing']} of the collected tests did not finish")
    return finished(status, {name: grade(events) for name, events in data["events"].items()})


def bats_command(item, tree, report):
    if "BATS_TEST_RETRIES" in (tree / item["path"]).read_text(encoding="utf-8", errors="replace"):
        raise Problem("the file sets BATS_TEST_RETRIES, and Bats does not report a failed attempt")
    return ["bats", "--tap", *item.get("args", []), "./" + item["path"]]


def bats_outcomes(item, status, output, report):
    if status not in (0, 1):
        raise Problem(f"bats exit status {status}")
    plans, results = [], []
    for line in output.splitlines():
        if match := re.fullmatch(r"1\.\.(\d+)", line):
            plans.append(int(match[1]))
        elif match := re.fullmatch(r"(ok|not ok) (\d+) (.*?)(?: # (skip|timeout)\b.*)?", line):
            results.append([*match.groups(), ""])
        elif line.startswith("#") and results:
            results[-1][4] += line + "\n"
    for verdict, _, name, _, _ in results:
        # Bats 1.10 also reports this name for a syntax error and for a failed load.
        if verdict == "not ok" and name == "setup_file failed":
            raise Problem("the file did not load, or its setup_file failed")
    # Bats 1.11 writes nothing to stdout for them.
    if status and not plans:
        raise Problem("the file did not load")
    if len(plans) != 1 or [int(number) for _, number, *_ in results] != list(range(1, plans[0] + 1)):
        raise Problem("the TAP output does not have one result for each planned test")
    outcomes = {}
    if len({name for _, _, name, *_ in results}) < len(results):
        raise Problem("two tests have the same name")
    for verdict, _, name, mark, notes in results:
        if verdict == "ok":
            outcome = ["skipped", ""] if mark == "skip" else ["passed", ""]
        elif mark == "timeout":
            outcome = ["unproven", "timeout"]
        elif re.search(r"from function `(setup|teardown)\w*' in", notes):
            outcome = ["unproven", BATS_SETUP]
        elif re.search(r"' failed with status (124|126|127)$", notes, re.MULTILINE):
            outcome = ["unproven", "a command timed out or could not start"]
        elif NOT_LOADED.search(notes):
            outcome = ["unproven", "a file could not be loaded"]
        elif EXITED.search(notes):
            outcome = ["unproven", "the test called exit"]
        else:
            outcome = ["failed", ""]
        outcomes[f"{item['path']}::{name}"] = outcome
    return finished(status, outcomes)


def finished(status, outcomes):
    # Unproven fits both: a runner can end with 0 after an unexpected success.
    kinds = {outcome for outcome, _ in outcomes.values()}
    if not status and kinds & {*RED} or status and kinds <= {"passed", "skipped"}:
        raise Problem(f"exit status {status} does not agree with the reported tests")
    return outcomes


RUNNERS = {"unittest": (unittest_command, unittest_outcomes), "pytest": (pytest_command, pytest_outcomes),
           "bats": (bats_command, bats_outcomes)}


def execute(command, tree, as_root, seconds, folder):
    """Run a command without a terminal, tokens or GitHub command files. Return its exit status and output."""
    keep = environment()
    if as_root and os.geteuid():
        # This process cannot stop a process of root, so "timeout" does it. sudo drops the environment itself.
        values = [f"{name}={value}" for name, value in keep.items() if name != "HOME"]
        command = ["sudo", "-n", "--", "env", *values, "timeout", "--signal=KILL", str(seconds), *command]
        seconds += 30
    with (folder / "stdout").open("w+b") as out, (folder / "stderr").open("w+b") as err:
        try:
            process = subprocess.Popen(command, cwd=tree, env=keep, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                       start_new_session=True)
        except OSError as error:
            raise Problem(f"cannot start {command[0]}: {error.strerror}") from None
        try:
            status = process.wait(seconds)
        except subprocess.TimeoutExpired:
            status = None
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)  # what the test left behind, too
            except (ProcessLookupError, PermissionError):
                pass
            process.wait()
        texts = []
        for stream in (out, err):
            stream.seek(0)
            texts.append(stream.read().decode("utf-8", "replace"))
    return status, texts


def file_state(path, stream):
    """Describe the report for a message: its name, mode and owner."""
    info = os.fstat(stream.fileno())
    try:
        owner = pwd.getpwuid(info.st_uid).pw_name
    except KeyError:
        owner = "unknown"
    try:
        gone = "" if os.path.samestat(info, path.stat()) else ", and another file has its name now"
    except OSError as error:
        gone = f", and its name cannot be read now: {error.strerror}"
    return (f"The report {path} has {plural(info.st_size, 'byte')}, mode {stat.S_IMODE(info.st_mode):04o} and owner {owner} "
            f"(uid {info.st_uid}){gone}")


def run_file(item, tree, seconds):
    """Return the outcome of each test of one file, and the causes for the summary."""
    command, outcomes = RUNNERS[item["adapter"]]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
        folder = Path(temporary)
        folder.chmod(0o755)
        path = folder / "report"
        # This process creates the report, and reads it through its own handle. Tests that run as root can leave a umask of 077
        # behind (kit-control.py does), and a file that they create is then closed to this process.
        with path.open("x+b") as stream:
            path.chmod(0o644)
            status, (out, err) = execute(command(item, tree, path), tree, item.get("root", False), seconds, folder)
            state = file_state(path, stream)
            try:
                text = stream.read()
            except OSError as error:
                raise Problem(f"cannot read the report: {error.strerror}. {state}") from None
        for line in (out + err).splitlines()[-300:]:
            # The prefix stops GitHub from reading a line of a test as a workflow command.
            print("  | " + shown(line).replace("##[", "## ["), file=sys.stderr)
        if status is None or status in (124, 137, -signal.SIGKILL):
            raise Problem("the run was stopped by the time limit or by a signal")
        if status < 0:
            raise Problem(f"the run was stopped by signal {-status}")
        try:
            report = Report(text.decode("utf-8"), state)
            found = outcomes(item, status, out, report)
            causes = find_causes(found, report)
        except (ValueError, LookupError, TypeError, AttributeError, StopIteration) as error:
            raise Problem(f"cannot read the report of {item['adapter']}: {type(error).__name__}. {state}") from None
        if not found:
            raise Problem("no test ran")
        return found, causes


def run_side(plan, side, options):
    """Run the selected files in a clean worktree of one commit. On the base side, the files of the head lie over it."""
    result = {"schema_version": 1, "side": side, "baseline_sha": plan["base"], "subject_sha": plan["head"], "files": {}}
    deadline = time.monotonic() + options.timeout * 60
    parent = Path(tempfile.mkdtemp(prefix="red-green-"))
    parent.chmod(0o755)
    tree = parent.resolve() / side
    try:
        git(options.repo, "worktree", "add", "--quiet", "--detach", str(tree), plan[side])
        if side == "base":
            overlay = [item["path"] for item in plan["files"]] + plan["support"]
            git(tree, "checkout", "--quiet", plan["head"], "--", *overlay)
        for item in plan["files"]:
            print(f"{side}: {item['adapter']} {shown(item['path'])}", file=sys.stderr, flush=True)
            entry = {"problem": None, "tests": {}, "causes": {}}
            try:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise Problem("the time limit was used up before this file")
                entry["tests"], entry["causes"] = run_file(item, tree, left)
            except (Problem, OSError) as error:
                # An OSError, too: one file must not take the results of the others with it.
                entry["problem"] = shown(str(error))
            result["files"][item["path"]] = entry
    finally:
        shutil.rmtree(parent, ignore_errors=True)
        git(options.repo, "worktree", "prune")
    return result


def pack(result):
    too_large = {path: {"problem": "the result is too large", "tests": {}} for path in result["files"]}
    # The paths alone can be too much. A file without an entry is unproven, too.
    for files in (result["files"], too_large, {}):
        text = base64.b64encode(gzip.compress(json.dumps({**result, "files": files}).encode(), mtime=0)).decode()
        if len(text) <= MAX_RESULT:
            break
    return text


# Judge: read the two results as data. Nothing here runs code of the change.

def unpack(text):
    # 64 MiB is far above what fits in MAX_RESULT for real test names, and stops a planted archive.
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(text, validate=True))) as stream:
            data = stream.read(64 * 1024 * 1024 + 1)
        if len(data) > 64 * 1024 * 1024:
            raise ValueError
        return json.loads(data)
    except (OSError, EOFError, ValueError, RecursionError, zlib.error):
        return None


def read_side(result, plan, side):
    """Return {path: (problem, tests, causes)} for exactly the planned files. A result that is not complete proves nothing."""
    expected = {"schema_version": 1, "side": side, "baseline_sha": plan["base"], "subject_sha": plan["head"]}
    files = result.get("files") if isinstance(result, dict) else None
    if not isinstance(files, dict) or any(result.get(key) != value for key, value in expected.items()):
        return {item["path"]: (f"the {side} run gave no usable result", {}, {}) for item in plan["files"]}
    sides = {}
    for item in plan["files"]:
        entry = files.get(item["path"])
        tests = entry.get("tests") if isinstance(entry, dict) else None
        problem = entry.get("problem") if isinstance(entry, dict) else None
        good = isinstance(tests, dict) and all(
            isinstance(value, list) and len(value) == 2 and value[0] in OUTCOMES and isinstance(value[1], str)
            for value in tests.values())
        if problem is not None or not good or not tests:
            sides[item["path"]] = (problem if isinstance(problem, str) else "no usable result for this file", {}, {})
        else:
            # The causes only group the lines of the summary. A wrong one is left out, and changes no verdict.
            causes = entry.get("causes") if isinstance(entry.get("causes"), dict) else {}
            sides[item["path"]] = (None, tests, {
                name: tuple(cause) for name, cause in causes.items()
                if isinstance(cause, list) and len(cause) == 2 and all(isinstance(text, str) for text in cause)})
    return sides


def judge_test(mode, old, new):
    old, new = ("red" if outcome in RED else outcome or "unproven" for outcome in (old, new))
    return VERDICTS[mode][old][COLUMNS.index(new)]


class Problems:
    """The reasons for "unproven", in order. Tests or files with the same reason share one line. No verdict depends on it."""

    def __init__(self, unknown):
        self.lines, self.groups = list(unknown), {}

    def add_file(self, side, path, problem, tests):
        self.group((side, problem), side, shown(path), shown(problem), path, tests)

    def add_test(self, side, path, name, detail, cause):
        if cause is None:
            self.lines.append(f"{shown(name)} on {side}: {shown(detail)}")
            return
        place, message = cause
        text = shown(detail) + (f", in {shown(place)}" if place else "") + (f": {shown(message)}" if message else "")
        # A message can differ from test to test, for example by a temporary folder. The place in the code does not.
        self.group((side, detail, place or message or path, "test"), side, shown(name), text, path, 1)

    def group(self, key, side, first, cause, path, tests):
        if key not in self.groups:
            self.groups[key] = {"side": side, "first": first, "cause": cause, "files": {}}
            self.lines.append(self.groups[key])
        files = self.groups[key]["files"]
        files[path] = files.get(path, 0) + tests

    def text(self):
        lines = []
        for line in self.lines:
            if isinstance(line, dict):
                files, tests = line["files"], sum(line["files"].values())
                first = line["first"]
                if tests > 1 or len(files) > 1:
                    first = shown(next(iter(files))) if len(files) == 1 else f"{len(files)} files"
                line = f"{first} on {line['side']}: {line['cause']}" + (f" ({tests} tests, one reason)" if tests > 1 else "")
                if len(files) > 1:
                    line += ". The files: " + ", ".join(map(shown, list(files)[:MAX_PATHS]))
                    if len(files) > MAX_PATHS:
                        line += f" and {len(files) - MAX_PATHS} more, in the JSON file"
            lines.append(line)
        return lines


def judge(plan, results):
    """Return the test rows, the problems, the result and its reason."""
    base, head = (read_side(results.get(side), plan, side) for side in SIDES)
    rows, reasons = [], Problems(plan["unknown"])
    for item in plan["files"]:
        path = item["path"]
        (base_problem, before, base_causes), (head_problem, after, head_causes) = base[path], head[path]
        for side, problem, others in (("base", base_problem, after), ("head", head_problem, before)):
            if problem:
                # The other side knows how many tests the file has.
                reasons.add_file(side, path, problem, len(others))
        # A file with no result on either side still counts as one selected and unproven entry.
        for name in sorted({*before, *after}) or [path]:
            old, old_detail = before.get(name, ("unproven" if base_problem else None, ""))
            new, new_detail = after.get(name, ("unproven" if head_problem else None, ""))
            for side, outcome, detail, known, causes in (("base", old, old_detail, base_problem, base_causes),
                                                         ("head", new, new_detail, head_problem, head_causes)):
                if outcome is None:
                    reasons.lines.append(f"{shown(name)} has no result on {side}")
                elif outcome == "unproven" and not known:
                    reasons.add_test(side, path, name, detail, causes.get(name))
            verdict = judge_test(plan["mode"], old, new)
            if verdict == "unproven" and not {old, new} & {"unproven", None}:
                reasons.lines.append(f"{shown(name)} was {old} on base, so nothing shows that the refactor keeps what it tests")
            rows.append({"test_id": name, "file": path, "runner_adapter": item["adapter"], "verdict": verdict,
                         "baseline_outcome": old, "baseline_detail": old_detail or None, "head_outcome": new,
                         "baseline_assertion_failed": {"failed": True, "error": False, "passed": False}.get(old),
                         "fixed_assertion_passed": {"passed": True, "failed": False, "error": False}.get(new)})
    selected, problems = len(rows), reasons.text()
    verdicts = [row["verdict"] for row in rows]
    red = sum(row["baseline_outcome"] in RED for row in rows)
    skipped = sum(row["baseline_outcome"] == row["head_outcome"] == "skipped" for row in rows)
    if "fail" in verdicts:
        if plan["mode"] == "green-green" and red:
            return rows, problems, "fail", f"the change claims to be a refactor, but {red} of {selected} selected tests failed on base"
        return rows, problems, "fail", f"{verdicts.count('fail')} of {selected} selected tests did not pass on head"
    if problems or "unproven" in verdicts:
        more = f" (and {plural(len(problems) - 1, 'more reason')})" if len(problems) > 1 else ""
        return rows, problems, "unproven", (problems or ["a test has no usable result"])[0] + more
    if "proof" not in verdicts:
        return rows, problems, "fail", "no test failed on base: the selected tests also pass without the change"
    if plan["mode"] == "green-green":
        return rows, problems, "pass", f"refactor: the {selected} selected tests hold on base and on head"
    green = f"all pass on head, except {skipped} skipped on both sides" if skipped else "all of them pass on head"
    return rows, problems, "pass", f"{red} of {selected} selected tests failed on base, and {green}"


def report(plan, rows, problems, result, reason):
    if result != "not-judged":  # else the reason names them already
        if plan["not_judged"]:
            reason += f". {plural(len(plan['not_judged']), 'changed test file')} not judged: see the list"
        if plan["deleted_tests"]:
            reason += f". {plural(len(plan['deleted_tests']), 'test file')} deleted, moved or renamed: see the list"
    if plan["strict"] and (result == "not-judged" or result == "pass" and plan["not_judged"]):
        result, reason = "unproven", f"fail-on-not-judged is on, and something was not judged: {reason}"
        problems = [f"{shown(item['path'])}: {item['reason']}" for item in plan["not_judged"]] or ["no test was selected"]
    def count(test):
        return sum(1 for row in rows if test(row))
    return {
        "schema_version": 1, "subject_sha": plan["head"], "baseline_sha": plan["base"], "mode": plan["mode"],
        "tier": plan["tier"], "result": result, "reason": reason, "self_modified": plan["self_modified"],
        "counts": {
            "selected": len(rows), "red": count(lambda row: row["baseline_outcome"] in RED),
            "red_by_assertion": count(lambda row: row["baseline_outcome"] == "failed"),
            "green": count(lambda row: row["head_outcome"] == "passed"),
            "unproven": count(lambda row: row["verdict"] == "unproven"
                              or {row["baseline_outcome"], row["head_outcome"]} & {"unproven", None}),
            "not_discriminating": count(lambda row: row["baseline_outcome"] == row["head_outcome"] == "passed"),
            "skipped": count(lambda row: row["baseline_outcome"] == row["head_outcome"] == "skipped")},
        "tests": rows, "problems": problems, "not_judged": plan["not_judged"], "deleted_tests": plan["deleted_tests"], "notes": plan["notes"],
        "support_files": plan["support"]}


def markdown(document):
    def plain(text):
        return re.sub(r"([<\[`])", r"\\\1", text)

    def code(text, limit=1000):
        return "`" + shown(text, limit).replace("`", "'") + "`"

    def section(title, rows, side=None):
        lines = []
        for row in rows:
            detail = row["baseline_detail"] if side == "baseline_outcome" else None
            lines.append(f"- {code(row['test_id'])}" + (f" ({row[side]}{': ' + code(detail) if detail else ''})" if side else ""))
        return ["", f"### {title}: {len(rows)}", "", *lines] if rows else []

    counts, tests, problems = document["counts"], document["tests"], document["problems"]
    lines = [f"## Red-green: {document['result']}", "", plain(document["reason"]), ""]
    lines += [f"> **Warning:** {plain(note)}\n" for note in document["notes"]]
    lines += [f"- red {counts['red']} / selected {counts['selected']} ({counts['red_by_assertion']} by assertion)",
              f"- green {counts['green']} / selected {counts['selected']}",
              f"- unproven {counts['unproven']}, not discriminating {counts['not_discriminating']}, skipped on both sides "
              f"{counts['skipped']}, of {counts['selected']}",
              f"- tier {document['tier'] or 'not computed'}, mode {document['mode'] or 'none'}, self_modified "
              f"{str(document['self_modified']).lower()}",
              f"- base {document['baseline_sha'] or 'unknown'}, head {document['subject_sha'] or 'unknown'}"]
    if skipped := document["not_judged"]:
        lines += ["", f"### Not judged: {len(skipped)}", "",
                  *(f"- {code(item['path'])}: {item['reason']}" for item in skipped[:200])]
    if deleted := document["deleted_tests"]:
        lines += ["", f"### Test files that are gone (deleted, moved or renamed): {len(deleted)}", "",
                  *(f"- {code(path)}" for path in deleted[:200])]
    lines += section("Red on base", [row for row in tests if row["baseline_outcome"] in RED], "baseline_outcome")
    # A test that is unproven on the head is in the list of reasons, where one line can stand for many tests.
    lines += section("Not green on head", [row for row in tests if row["head_outcome"] in (*RED, "skipped")
                                           and not row["baseline_outcome"] == row["head_outcome"] == "skipped"], "head_outcome")
    lines += section("Skipped on both sides", [row for row in tests if row["baseline_outcome"] == row["head_outcome"] == "skipped"][:200])
    if problems:
        lines += ["", f"### Unproven: {plural(counts['unproven'], 'test')}, {plural(len(problems), 'reason')}", "",
                  *(f"- {code(text, 5000)}" for text in problems[:200])]  # room for MAX_PATHS paths
    if support := document["support_files"]:
        # Without a selected test, nothing was copied. The list matters then, too: one of them can be a renamed test.
        title = "Copied to the base, but not run as tests" if tests else "Changed in a test folder, but not run as tests"
        lines += ["", f"### {title}: {len(support)}", "", *(f"- {code(path)}" for path in support[:200])]
    quiet = [row for row in tests if row["baseline_outcome"] == row["head_outcome"] == "passed"]
    # GitHub drops a summary of more than 1 MiB. The JSON file always has the whole list.
    lines += section("Not discriminating (passed on both sides)", quiet[:200])
    if len(quiet) > 200:
        lines.append(f"- and {len(quiet) - 200} more, in the JSON file")
    return "\n".join(lines)


def write_output(path, values):
    with open(path, "a", encoding="utf-8") as stream:
        for name, value in values.items():
            mark = uuid.uuid4().hex
            stream.write(f"{name}<<{mark}\n{value}\n{mark}\n")


def parse_arguments(argv):
    def add(name, variable, default, text, **more):
        parser.add_argument(name, default=os.environ.get(variable) or default, help=f"{text} (or {variable})", **more)
    parser = argparse.ArgumentParser(description="Check that the tests of a change fail on base and pass on head.",
                                     allow_abbrev=False)
    parser.add_argument("--step", choices=("all", "plan", *SIDES, "judge"), default="all")
    parser.add_argument("--repo", default=".", help="checkout with both commits (default: %(default)s)")
    add("--base-sha", "SF_BASE_SHA", None, "tip of the base branch")
    add("--head-sha", "SF_HEAD_SHA", None, "head commit of the change")
    add("--map", "SF_RISK_MAP", risk_map.DEFAULT_MAP, "risk map, read from the base commit")
    add("--adapters", "SF_ADAPTERS", DEFAULT_ADAPTERS, "JSON list of adapters; the first match wins")
    add("--timeout", "SF_TIMEOUT", "15", "minutes for each side", type=float)
    add("--fail-on-not-judged", "SF_FAIL_ON_NOT_JUDGED", "false", "true or false: whether a change fails when a changed test "
        "file has no runner, or when no test was selected")
    add("--title", "SF_TITLE", None, "title of the pull request")
    add("--event", "SF_EVENT", "pull_request", "name of the GitHub event")
    add("--workflow-ref", "SF_CALLER", None, "github.workflow_ref of the calling workflow")
    parser.add_argument("--output", help="file for the JSON result")
    parser.add_argument("--github-output", help="GitHub output file of the step")
    return parser.parse_args(argv)


def main(argv=None):
    options = parse_arguments(argv)
    plan = None
    try:
        plan = make_plan(options)
        rows, problems, result, reason = [], [], plan["result"], plan["reason"]
    except Problem as error:
        sha = options.head_sha if re.fullmatch(r"[0-9a-f]{40}", options.head_sha or "") else None
        plan = {"base": None, "head": sha, "mode": None, "tier": None, "self_modified": False, "notes": [], "support": [],
                "not_judged": [], "deleted_tests": [], "strict": False}
        rows, problems, result, reason = [], [str(error)], "unproven", str(error)
    if options.step == "plan":
        # The judge makes the same plan, and reports it. So a change that needs no run is no failure here.
        needed = result is None and bool(plan["files"])
        print(f"tests to run: {len(plan['files']) if needed else 0}; {reason or plan['mode']}")
        if options.github_output:
            write_output(options.github_output, {"run": str(needed).lower()})
        return 0
    if options.step in SIDES:
        if result is not None:
            print(f"nothing to run: {reason}", file=sys.stderr)
            return 1
        try:
            packed = pack(run_side(plan, options.step, options))
        except Problem as error:
            # The judge reports the missing result as unproven.
            print(f"{options.step}: {error}", file=sys.stderr)
            return 1
        if options.github_output:
            write_output(options.github_output, {"result": packed})
        else:
            print(packed)
        return 0
    if result is None:
        if options.step == "judge":
            results = {side: unpack(os.environ.get(f"SF_{side.upper()}_RESULT", "")) for side in SIDES}
        else:
            results = {}
            for side in SIDES:
                try:
                    results[side] = run_side(plan, side, options)
                except Problem as error:
                    print(f"{side}: {error}", file=sys.stderr)
        rows, problems, result, reason = judge(plan, results)
    document = report(plan, rows, problems, result, reason)
    result = document["result"]
    if options.output:
        Path(options.output).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    if options.github_output:
        red = [shown(row["test_id"], 1000) for row in rows if row["baseline_outcome"] in RED]
        # GitHub refuses an output of more than 1 MiB.
        write_output(options.github_output, {"result": result, "test_ids": "\n".join(red)[:500_000]})
    print(markdown(document))
    return int(result not in GREEN)


if __name__ == "__main__":
    raise SystemExit(main())
