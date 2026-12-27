"""red-green.py and sf-red-green.yml: a change passes only when its tests fail on the base and pass on the head.

Each case is a small Git repository with a change, and runs the real tool. PlantedDefectTests removes one rule at a
time from a copy of the tool and shows that the verdict of a case is then wrong. Nothing at import time or in setUp
reads the tool, so that these tests can fail on a commit that does not have it.
"""

import ast
import base64
import gzip
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
import uuid

import yaml

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "hosting/paperclip-hermes/tools/red-green.py"
WORKFLOW = ROOT / ".github/workflows/sf-red-green.yml"
SELF = "hosting/paperclip-hermes/tools/red-green.py"

ALL = ["required-aggregate", "zero-test-guard", "red-green", "diff-mutation", "review-coverage"]
MAP = {
    "version": 1,
    "tiers": {tier: {"evidence": ALL[:count], "description": tier}
              for tier, count in (("T0", 1), ("T1", 2), ("T2", 5), ("T3", 5))},
    "rules": [
        {"paths": ["docs/**", "risk-map.json"], "tier": "T0"},
        {"paths": ["tests/**", "pytests/**", "tools/**"], "tier": "T1", "refactor_allowed": True},
        {"paths": ["src/**"], "tier": "T2"},
        {"paths": ["free/**"], "tier": "T2", "refactor_allowed": True},
        {"paths": ["flows/**"], "tier": "T3"},
    ],
    "exclusions": [{"paths": ["flows/**"], "evidence": ["red-green"], "reason": "No runner can test a flow file."}],
}
BASE = {
    "risk-map.json": json.dumps(MAP),
    "docs/a.md": "a\n",
    "tools/helper.py": "A = 1\n",
    "flows/a.yml": "a: 1\n",
    "src/calc.py": "def double(x):\n    return x + 1\n",
    "src/other.py": "VALUE = 1\n",
    "free/area.py": "def area(x):\n    return x * x\n",
    "src/tool.sh": "echo wrong\n",
}
GREEN = ("pass", "not-judged", "not-applicable")
FIXED = {"src/calc.py": "def double(x):\n    return x * 2\n"}


def unit(*bodies, extra="", top="from src import calc"):
    """A unittest module with one test for each body."""
    tests = "".join(f"    def test_{number}(self):\n        {body}\n" for number, body in enumerate(bodies, 1))
    return f"import os\nimport unittest\n{top}\n\n\nclass Case(unittest.TestCase):\n{extra}{tests}"


GOOD = "self.assertEqual(calc.double(5), 10)"
VACUOUS = "self.assertEqual(calc.double(1), 2)"
CALC = "tests/test_calc.py"
PYTEST = "pytests/test_calc.py"
NEW = {"src/calc.py": "def double(x):\n    return x * 2\nNEW = 1\n"}
# On a base without calc.NEW, these fail outside the test. The test itself says nothing.
OUTSIDE = {
    "setUp": "    def setUp(self):\n        calc.NEW\n",
    "setUp with an assertion": "    def setUp(self):\n        self.assertEqual(calc.double(5), 10)\n",
    "setUp with a subtest": "    def setUp(self):\n        with self.subTest(a=1):\n            calc.NEW\n",
    "a patch in setUp": "    def setUp(self):\n        patcher = mock.patch.object(calc, 'NEW')\n        patcher.start()\n"
                        "        self.addCleanup(patcher.stop)\n",
    "tearDown": "    def tearDown(self):\n        calc.NEW\n",
    "addCleanup": "    def setUp(self):\n        self.addCleanup(lambda: calc.NEW)\n",
}
BAD_TEARDOWN = "    def tearDown(self):\n        if calc.double(5) != 10: import nothing_here\n"
MOCK = "from unittest import mock\nfrom src import calc"
DECORATED = unit(VACUOUS, top=MOCK).replace("    def test_1(self)", "    @mock.patch.object(calc, 'NEW')\n    def test_1(self, new)")
ADAPTERS = [{"adapter": "unittest", "globs": ["**/tests/test_*.py"]}, {"adapter": "pytest", "globs": ["pytests/test_*.py"]},
            {"adapter": "bats", "globs": ["**/*.bats"]}]

# Runs each test with "again" in its name twice, and reports a failed first attempt as pytest-rerunfailures does.
RERUN = """import pytest
from _pytest.runner import runtestprotocol


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    if "again" not in item.name:
        return None
    for last in (False, True):
        for report in runtestprotocol(item, nextitem=nextitem, log=False):
            if report.failed and not last:
                report.outcome = "rerun"
            item.ihook.pytest_runtest_logreport(report=report)
    return True
"""
# The run stops before test_b, on both sides, and it ends with status 0.
STOPS = """import pytest


@pytest.fixture
def stop():
    pytest.exit("stop", returncode=0)


def test_again():
    pass


def test_b(stop):
    pass
"""
IN_TESTS = '--adapters=[{"adapter":"pytest","globs":["pytests/**/test_*.py"]}]'

# Name: the files that the change writes (None deletes one), and more options.
CASES = {
    "fix": ({**FIXED, CALC: unit(GOOD)},),
    "vacuous": ({**FIXED, CALC: unit(VACUOUS)},),
    "broken head": ({"src/calc.py": "def double(x):\n    return x + 2\n", CALC: unit(GOOD)},),
    "no test": (FIXED,),
    "unknown runner": ({**FIXED, CALC: unit(GOOD), "tests/calc.test.js": "x\n"}, "--adapters=" + json.dumps(
        [*ADAPTERS, {"adapter": "jest", "globs": ["tests/*.test.js"]}])),
    "import in test": ({**FIXED, "src/new.py": "", CALC: unit("import src.new")},),
    "setup error": ({"src/new.py": "", "src/calc.py": "def double(x):\n    return x * 2\nNEW = 1\n",
                     CALC: unit(VACUOUS, extra="    def setUp(self):\n        calc.NEW\n")},),
    "pytest setup error": ({**NEW, PYTEST: unit(VACUOUS, extra=OUTSIDE["setUp"])},),
    "patch decorator": ({**NEW, CALC: DECORATED},),
    "pytest patch decorator": ({**NEW, PYTEST: DECORATED},),
    "subclass": ({**FIXED, CALC: unit("\n        class Unavailable(ImportError): pass\n        if calc.double(5) != 10: raise Unavailable")},),
    "pytest stops": ({"free/area.py": "def area(x):\n    return x ** 2\n", PYTEST: STOPS}, "--title=refactor: x"),
    "strict xfail": ({**FIXED, PYTEST: "import pytest\nfrom src import calc\n\n\n"
                                       "@pytest.mark.xfail(calc.double(5) != 10, strict=True, reason='x')\ndef test_a():\n    pass\n"},),
    "expected failure": ({**FIXED, CALC: unit("pass").replace("    def test_1", "    @(unittest.expectedFailure if calc.double(5) != 10 "
                                                              "else lambda test: test)\n    def test_1")},),
    "source in test": ({"src/new.sh": "true\n", "tests/tool.bats": '@test "a" {\n  source src/new.sh\n}\n'},),
    "failure and teardown": ({**FIXED, CALC: unit(GOOD, extra=BAD_TEARDOWN)},),
    "failure and teardown, pytest": ({**FIXED, PYTEST: unit(GOOD, extra=BAD_TEARDOWN)},),
    "refactor with a skip": ({"free/area.py": "def area(x):\n    return x ** 2 + (x == 7)\n", "tests/test_area.py": unit(
        "self.assertEqual(area(3), 9)", "\n        if area(7) == 49: self.skipTest('x')\n        self.assertEqual(area(7), 50)",
        top="from free.area import area")}, "--title=refactor: x"),
    "xfail that passes": ({**FIXED, PYTEST: "import pytest\nfrom src import calc\n\n\ndef test_a():\n    assert calc.double(5) == 10\n\n\n"
                                            "@pytest.mark.xfail\ndef test_b():\n    pass\n"},),
    "rerun": ({**FIXED, "pytests/tests/conftest.py": RERUN, "pytests/tests/test_calc.py": "from src import calc\nruns = []\n\n\n"
               "def test_a():\n    assert calc.double(5) == 10\n\n\ndef test_again():\n    runs.append(1)\n    assert len(runs) == 2 or calc.double(5) == 10\n"}, IN_TESTS),
    "rerun hides a missing test": ({"free/area.py": "def area(x):\n    return x ** 2\n", "pytests/tests/conftest.py": RERUN,
                                    "pytests/tests/test_area.py": STOPS}, IN_TESTS, "--title=refactor: x"),
    "setup only": ({"free/area.py": "def area(x):\n    return x ** 2\n", PYTEST: "def test_a():\n    assert False\n"},
                   '--adapters=[{"adapter":"pytest","globs":["pytests/test_*.py"],"args":["--setup-only"]}]', "--title=refactor: x"),
    "bats exit": ({"src/tool.sh": "echo right\n", "tests/tool.bats": '@test "a" {\n  [ "$(bash src/tool.sh)" = right ] || exit 0\n}\n'},),
    "bats retries": ({"src/tool.sh": "echo right\n", "tests/tool.bats": "BATS_TEST_RETRIES=2\n"
                      '@test "a" {\n  [ "$(bash src/tool.sh)" = right ]\n}\n'},),
    "java": ({**FIXED, CALC: unit(GOOD), "src/test/java/FooTest.java": "x\n"},),
    "java, strict": ({**FIXED, CALC: unit(GOOD), "src/test/java/FooTest.java": "x\n"}, "--fail-on-not-judged=true"),
    "one bad file": ({**FIXED, "src/new.py": "", CALC: unit(GOOD), "tests/test_new.py": unit(VACUOUS, top="from src import calc, new")},),
    "own map": ({**FIXED, "risk-map.json": json.dumps({**MAP, "exclusions": [
        {"paths": ["**"], "evidence": ["red-green"], "reason": "This change exempts itself."}]})},),
    "refused refactor": ({**FIXED, CALC: unit(VACUOUS)}, "--title=refactor: x"),
    "refactor": ({"free/area.py": "def area(x):\n    return x ** 2\n",
                  "tests/test_area.py": unit("self.assertEqual(area(3), 9)", top="from free.area import area")},
                 "--title=refactor(free): x"),
    "false refactor": ({"free/area.py": "def area(x):\n    return abs(x) * x\n",
                        "tests/test_area.py": unit("self.assertEqual(area(-3), -9)", "self.assertEqual(area(3), 9)", top="from free.area import area")},
                       "--title=refactor: x"),
    "skipped on head": ({**FIXED, CALC: unit(GOOD, "if calc.double(5) == 10: self.skipTest('x')")},),
    "sleeps": ({**FIXED, CALC: unit("import time; time.sleep(60)")}, "--timeout=0.03"),
    "privileged event": ({**FIXED, CALC: unit(GOOD)}, "--event=pull_request_target"),
}


def load_tool():
    spec = importlib.util.spec_from_file_location("red_green", TOOL)
    tool = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(tool)
    return tool


class RedGreenCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.repository = self.folder / "repository"
        self.repository.mkdir()
        self.git("init", "-q")
        self.base = self.commit(BASE)

    def git(self, *arguments):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=test", "-c", "commit.gpgsign=false", *arguments],
                              cwd=self.repository, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.repository / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def tool(self, *arguments, tool=TOOL, **environment):
        # A run of these tests in Actions has settings of its own in the environment.
        inherited = {name: value for name, value in os.environ.items() if not name.startswith(("SF_", "GITHUB_"))}
        return subprocess.run([sys.executable, "-I", str(tool), "--repo", str(self.repository), *arguments],
                              env={**inherited, **environment}, capture_output=True, text=True, check=False)

    def judge(self, files, *arguments, base=None, tool=TOOL, **environment):
        """Commit the change, run the tool on it, and return its JSON result. .done holds the finished process."""
        self.head = self.commit(files)
        output = self.folder / "result.json"
        output.unlink(missing_ok=True)
        self.done = self.tool("--base-sha", base or self.base, "--head-sha", self.head, "--output", str(output),
                              "--adapters", json.dumps(ADAPTERS), *arguments, tool=tool, **environment)
        self.assertTrue(output.exists(), self.done.stderr)
        document = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(self.done.returncode, int(document["result"] not in GREEN), self.done.stderr)
        return document

    def case(self, name, **more):
        files, *arguments = CASES[name]
        return self.judge(files, *arguments, **more)

    def need_root(self):
        if os.geteuid() and (not shutil.which("sudo")
                             or subprocess.run(["sudo", "-n", "true"], capture_output=True, check=False).returncode):
            self.assertNotEqual(os.environ.get("CI"), "true", "sudo is missing in CI")
            self.skipTest("needs root, or sudo without a password")

    def need_bats(self):
        if not shutil.which("bats"):
            # CI installs Bats, so these tests must run there.
            self.assertNotEqual(os.environ.get("CI"), "true", "Bats is missing in CI")
            self.skipTest("Bats is not installed")

    def verdict(self, document, result, reason):
        self.assertEqual(document["result"], result, (document["reason"], self.done.stderr))
        self.assertIn(reason, document["reason"])


class VerdictTests(RedGreenCase):
    def test_fix_with_a_test_passes_and_lists_the_red_test(self):
        document = self.case("fix")
        self.verdict(document, "pass", "1 of 1 selected tests failed on base")
        self.assertEqual({key: document[key] for key in ("schema_version", "subject_sha", "baseline_sha", "mode", "tier", "self_modified")},
                         {"schema_version": 1, "subject_sha": self.head, "baseline_sha": self.base, "mode": "red-green",
                          "tier": "T2", "self_modified": False})
        self.assertEqual(document["tests"], [{
            "test_id": "test_calc.Case.test_1", "file": CALC, "runner_adapter": "unittest", "baseline_outcome": "failed",
            "baseline_detail": "AssertionError", "head_outcome": "passed", "verdict": "proof", "baseline_assertion_failed": True,
            "fixed_assertion_passed": True}])
        self.assertEqual(document["counts"], {"selected": 1, "red": 1, "red_by_assertion": 1, "green": 1, "unproven": 0,
                                              "not_discriminating": 0, "skipped": 0})
        self.assertIn("- red 1 / selected 1", self.done.stdout)
        self.assertIn("### Red on base: 1\n\n- `test_calc.Case.test_1` (failed", self.done.stdout)
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_vacuous_test_fails(self):
        document = self.case("vacuous")
        self.verdict(document, "fail", "no test failed on base")
        self.assertEqual(document["counts"]["not_discriminating"], 1)
        self.assertIn("### Not discriminating (passed on both sides): 1", self.done.stdout)

    def test_a_vacuous_test_beside_a_red_one_is_listed(self):
        document = self.judge({**FIXED, CALC: unit(GOOD, VACUOUS)})
        self.verdict(document, "pass", "1 of 2")
        self.assertEqual((document["counts"]["red"], document["counts"]["green"], document["counts"]["not_discriminating"]), (1, 2, 1))

    def test_test_that_fails_on_head_fails(self):
        document = self.case("broken head")
        self.verdict(document, "fail", "1 of 1 selected tests did not pass on head")
        self.assertIs(document["tests"][0]["fixed_assertion_passed"], False)
        self.assertIn("### Not green on head: 1", self.done.stdout)

    def test_skip_on_head_is_not_a_pass_unless_base_skips_too(self):
        self.verdict(self.case("skipped on head"), "fail", "1 of 2 selected tests did not pass on head")
        document = self.judge({CALC: unit(GOOD, "self.skipTest('x')")})
        # Issue 73, step 2f, allows this. The test is no proof, and the summary says so.
        self.verdict(document, "pass", "1 of 2 selected tests failed on base, and all pass on head, except 1 skipped on both sides")
        self.assertEqual(document["counts"]["skipped"], 1)
        self.assertIn("### Skipped on both sides: 1\n\n- `test_calc.Case.test_2`", self.done.stdout)
        self.assertIsNone(document["tests"][1]["fixed_assertion_passed"])

    def test_new_symbol_is_red_and_labelled_error(self):
        document = self.judge({"src/calc.py": "def triple(x):\n    return x * 3\n", CALC: unit("self.assertEqual(calc.triple(1), 3)")})
        self.verdict(document, "pass", "1 of 1")
        self.assertEqual((document["tests"][0]["baseline_outcome"], document["tests"][0]["baseline_detail"],
                          document["tests"][0]["baseline_assertion_failed"]), ("error", "AttributeError", False))
        self.assertEqual((document["counts"]["red"], document["counts"]["red_by_assertion"]), (1, 0))
        self.assertIn("(error: `AttributeError`)", self.done.stdout)

    def test_import_failure_of_the_module_is_unproven(self):
        document = self.judge({"src/new.py": "", CALC: unit("pass", top="from src import new")})
        self.verdict(document, "unproven", f"{CALC} on base: import failed: ImportError")
        self.assertEqual((document["counts"]["red"], document["counts"]["unproven"]), (0, 1))
        self.assertIsNone(document["tests"][0]["baseline_assertion_failed"])

    def test_a_base_that_cannot_run_the_test_is_not_red(self):
        for case, reason in (("import in test", "test_calc.Case.test_1 on base: ModuleNotFoundError"),
                             ("setup error", "test_calc.Case.test_1 on base: AttributeError outside the test body")):
            with self.subTest(case=case):
                self.git("reset", "-q", "--hard", self.base)
                self.verdict(self.case(case), "unproven", reason)

    def test_an_error_outside_the_test_is_unproven(self):
        # One class for each case. The same file and the same verdicts with both Python runners.
        cases = [unit(VACUOUS, extra=extra, top=MOCK) for extra in OUTSIDE.values()] + [DECORATED]
        source = "\n\n".join(case.replace("class Case(", f"class Case{number}(") for number, case in enumerate(cases))
        for path in (CALC, PYTEST):
            with self.subTest(path=path):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge({**NEW, path: source})
                self.verdict(document, "unproven", "Error outside the test body")
                self.assertEqual([(row["baseline_outcome"], row["head_outcome"]) for row in document["tests"]],
                                 [("unproven", "passed")] * len(cases))

    def test_a_real_failure_with_setup_and_decorators_is_red(self):
        extra = "    def setUp(self):\n        calc.double(1)\n\n    def tearDown(self):\n        calc.double(1)\n"
        source = unit(GOOD, top=MOCK, extra=extra).replace(
            "    def test_1(self)", "    @mock.patch.object(calc, 'double', wraps=calc.double)\n    def test_1(self, new)")
        for path in (CALC, PYTEST):
            with self.subTest(path=path):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge({**NEW, path: source})
                self.verdict(document, "pass", "1 of 1")
                self.assertEqual(document["counts"]["red_by_assertion"], 1)

    def test_a_failure_beside_an_unproven_event_is_unproven(self):
        for case in ("failure and teardown", "failure and teardown, pytest"):
            with self.subTest(case=case):
                self.git("reset", "-q", "--hard", self.base)
                document = self.case(case)
                self.verdict(document, "unproven", "on base: ModuleNotFoundError outside the test body")
                self.assertEqual((document["counts"]["red"], document["counts"]["unproven"]), (0, 1))

    def test_class_of_an_exception_that_says_nothing(self):
        source = unit(*(f"\n        {body}\n        if calc.double(5) != 10: raise Odd()" for body in (
            "class Odd(ImportError): pass", "class Odd(TimeoutError): pass", "Odd = lambda: ExceptionGroup('x', [ImportError()])")))
        for path in (CALC, PYTEST):
            with self.subTest(path=path):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge({**FIXED, path: source})
                self.verdict(document, "unproven", "on base: Odd")
                self.assertEqual([row["baseline_outcome"] for row in document["tests"]], ["unproven"] * 3)

    def test_unexpected_success_is_unproven(self):
        # The runner reports a failure, but the test passed on both sides.
        self.verdict(self.case("expected failure"), "unproven", "test_calc.Case.test_1 on base: unexpected success")

    def test_class_setup_that_fails_is_unproven(self):
        setup = "    @classmethod\n    def setUpClass(cls):\n        cls.value = calc.NEW\n"
        document = self.judge({"src/calc.py": "NEW = 1\n", CALC: unit("pass", extra=setup)})
        self.verdict(document, "unproven", "setUpClass (test_calc.Case) failed: AttributeError")

    def test_one_file_without_proof_spoils_the_verdict(self):
        document = self.case("one bad file")
        self.verdict(document, "unproven", "tests/test_new.py on base")
        self.assertEqual((document["counts"]["red"], document["counts"]["unproven"]), (1, 1))

    def test_a_change_without_a_test_is_not_judged(self):
        document = self.case("no test")
        self.verdict(document, "not-judged", "no test was selected: this change adds or edits no test file. This is no proof. The change is T2")
        self.assertEqual((document["counts"]["selected"], document["not_judged"], document["problems"]), (0, [], []))
        self.assertIn("## Red-green: not-judged\n\nno test was selected", self.done.stdout)
        self.verdict(self.judge({CALC: unit(GOOD)}), "pass", "1 of 1")
        self.base = self.head
        document = self.judge({CALC: None, "src/other.py": "VALUE = 2\n"})
        self.verdict(document, "not-judged", "no test was selected: this change adds or edits no file that the job knows as a test, and "
                                             "it deletes, moves or renames 1 test file: see the list. This is no proof")
        self.assertEqual((document["deleted_tests"], document["support_files"]), ([CALC], []))
        self.assertIn(f"### Test files that are gone (deleted, moved or renamed): 1\n\n- `{CALC}`", self.done.stdout)

    def test_a_test_that_is_renamed_or_moved_out_of_the_known_names_is_named(self):
        gone = f"### Test files that are gone (deleted, moved or renamed): 1\n\n- `{CALC}`"
        self.base = self.commit({CALC: unit(GOOD), "e2e/foo_test.go": "x\n"})
        for case, new, support, reason in (
                ("rename", "tests/calc_checks.py", ["tests/calc_checks.py"], "It also changes 1 other file in a test folder: see the list"),
                ("move", "src/calc_checks.py", [], "it deletes, moves or renames 1 test file: see the list"),
                ("move to a folder without a runner", "e2e/test_calc.py", [], "the job has no runner for the 1 test file of this change, and "
                                                                              "it deletes, moves or renames 1 test file: see the list")):
            with self.subTest(case=case):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge({**FIXED, CALC: None, new: unit(GOOD)})
                self.verdict(document, "not-judged", reason)
                self.assertNotIn("adds or edits no test file", document["reason"])
                self.assertEqual((document["deleted_tests"], document["support_files"]), ([CALC], support))
                self.assertIn(gone, self.done.stdout)
                if support:
                    # Nothing ran, so nothing was copied.
                    self.assertIn(f"### Changed in a test folder, but not run as tests: 1\n\n- `{new}`", self.done.stdout)
                    self.assertNotIn("Copied to the base", self.done.stdout)
                # A test that does run hides nothing of this.
                document = self.judge({"tests/test_more.py": unit(GOOD)})
                self.verdict(document, "pass", ". 1 test file deleted, moved or renamed: see the list")
                self.assertIn(gone, self.done.stdout)
        # Known by its name only: no adapter matches it.
        self.git("reset", "-q", "--hard", self.base)
        document = self.judge({**FIXED, "e2e/foo_test.go": None, "docs/a.md": None})
        self.assertEqual(document["deleted_tests"], ["e2e/foo_test.go"])

    def test_a_deleted_file_of_an_adapter_is_named_whatever_its_name_is(self):
        self.base = self.commit({"checks/calc.py": unit(GOOD)})
        document = self.judge({**FIXED, "checks/calc.py": None}, '--adapters=[{"adapter":"unittest","globs":["checks/*.py"]}]')
        self.verdict(document, "not-judged", "it deletes, moves or renames 1 test file: see the list")
        self.assertEqual(document["deleted_tests"], ["checks/calc.py"])

    def test_file_with_no_tests_is_unproven(self):
        self.verdict(self.judge({**FIXED, CALC: "VALUE = 1\n"}), "unproven", "no test ran")

    def test_unknown_runner_is_unproven(self):
        # The caller gives these files to a runner, so the job should be able to run them.
        self.verdict(self.case("unknown runner"), "unproven", "tests/calc.test.js: unknown runner jest")
        self.git("reset", "-q", "--hard", self.base)
        adapters = '[{"adapter":"jest","globs":["tests/**"]}]'
        self.verdict(self.judge({**FIXED, "tests/a.js": "x"}, "--adapters", adapters), "unproven", "tests/a.js: unknown runner jest")
        self.assertEqual(self.done.returncode, 1)
        self.git("reset", "-q", "--hard", self.base)
        # The base map can exclude files that no tool supports (ADR 0002, risk 6).
        self.verdict(self.judge({**FIXED, CALC: unit(GOOD), "flows/a.tftest.hcl": "x"}), "pass", "1 of 1")

    def test_a_file_without_a_runner_is_not_judged_and_not_red(self):
        path = "kit/e2e/test_containers.py"
        document = self.judge({**FIXED, path: "def test_a():\n    raise SystemExit\n"})
        self.verdict(document, "not-judged", "the job has no runner for the 1 test file of this change. This is no proof")
        self.assertEqual((document["not_judged"], document["counts"]["selected"]), ([{"path": path, "reason": load_tool().NO_RUNNER}], 0))
        self.assertIn(f"### Not judged: 1\n\n- `{path}`: no adapter of the calling workflow matches this file", self.done.stdout)
        # It hides nothing about a test that did run, also when the caller refuses what was not judged.
        self.verdict(self.judge({CALC: unit(VACUOUS)}), "fail", "no test failed on base")
        self.verdict(self.judge({CALC: unit("self.fail()")}), "fail", "did not pass on head")
        self.assertEqual(len(json.loads((self.folder / "result.json").read_text(encoding="utf-8"))["not_judged"]), 1)

    def test_a_caller_can_refuse_what_was_not_judged(self):
        strict = {"SF_FAIL_ON_NOT_JUDGED": "true"}
        java = "src/test/java/FooTest.java"
        prefix = "fail-on-not-judged is on, and something was not judged: "
        for files, default, reason, problems in (
                (FIXED, "not-judged", "no test was selected: this change adds or edits no test file", ["no test was selected"]),
                ({**FIXED, java: "x\n"}, "not-judged", "no test was selected: the job has no runner for the 1 test file", [java]),
                ({**FIXED, CALC: unit(GOOD), java: "x\n"}, "pass", "1 of 1 selected tests failed on base", [java])):
            for environment, result, start in (({}, default, reason), ({"SF_FAIL_ON_NOT_JUDGED": "false"}, default, reason),
                                               (strict, "unproven", prefix + reason)):
                with self.subTest(files=sorted(files), environment=environment):
                    self.git("reset", "-q", "--hard", self.base)
                    document = self.judge(files, **environment)
                    self.verdict(document, result, start)
                    self.assertTrue(document["reason"].startswith(start))
                    self.assertEqual(len(document["problems"]), len(problems) if environment == strict else 0)
                    for text, problem in zip(document["problems"], problems):
                        self.assertTrue(text.startswith(problem))
                        self.assertIn(f"- `{problem}", self.done.stdout.partition("### Unproven")[2])
        # What the job did judge, or need not judge, keeps its result.
        for files, result, reason in ((CASES["fix"][0], "pass", "1 of 1"), (CASES["java"][0] | {CALC: unit(VACUOUS)}, "fail", "no test failed"),
                                      ({"docs/a.md": "b\n"}, "not-applicable", "T0"), ({**FIXED, "flows/a.tftest.hcl": "x", CALC: unit(GOOD)}, "pass", "1 of 1")):
            with self.subTest(result=result, files=sorted(files)):
                self.git("reset", "-q", "--hard", self.base)
                self.verdict(self.judge(files, **strict), result, reason)
        self.assertEqual(self.tool(SF_EVENT="push", **strict).returncode, 0)
        # A value that is not clear must not turn the rule off.
        self.git("reset", "-q", "--hard", self.base)
        self.verdict(self.case("fix", SF_FAIL_ON_NOT_JUDGED="True"), "unproven", "fail-on-not-judged must be true or false")

    def test_test_files_of_other_languages_are_not_judged(self):
        names = ["Foo.Tests/FooTests.cs", "app/FooSpec.kt", "spec/foo_spec.rb", "src/it/FooIT.java", "src/test/java/FooTest.java",
                 "src/test/java/TestFoo.java", "src/tests.rs", "tests/Foo.Tests.ps1", "tests/FooTest.php", "tests/foo_test.cpp",
                 "tests/foo_test.rs"]
        document = self.judge({**FIXED, CALC: unit(GOOD), **dict.fromkeys(names, "x\n")})
        self.verdict(document, "pass", "11 changed test files not judged")
        self.assertEqual([item["path"] for item in document["not_judged"]], names)

    def test_copied_support_files_are_listed(self):
        document = self.judge({**FIXED, CALC: unit(GOOD), "tests/smoke.rs": "x\n", "src/latest.rs": "x\n", "src/Audit.java": "x\n"})
        self.verdict(document, "pass", "1 of 1")
        self.assertEqual(document["support_files"], ["tests/smoke.rs"])
        self.assertIn("### Copied to the base, but not run as tests: 1\n\n- `tests/smoke.rs`", self.done.stdout)

    def test_a_shared_reason_is_one_line_with_the_number_of_tests(self):
        top = "import tempfile\nfrom unittest import mock\nfrom src import calc"
        setup = "    def setUp(self):\n        self.name = tempfile.mkdtemp()\n        getattr(calc, 'NEW') or self.name\n"
        tests = unit(*[VACUOUS] * 3, top=top, extra=setup)
        fixture = ("import pytest\nfrom src import calc\n\n\n" "@pytest.fixture(autouse=True)\ndef world(monkeypatch, tmp_path):\n"
                   "    if not hasattr(calc, 'NEW'): raise AttributeError(f'no NEW in {tmp_path}')\n"
                   + "".join(f"\n\ndef test_{number}():\n    pass\n" for number in range(3)))
        new = "from src import new"
        for path, source, line in (
                (CALC, tests, f"{CALC} on base: AttributeError outside the test body, in setUp at {CALC}:11: module 'src.calc' has no "
                              "attribute 'NEW' (3 tests, one reason)"),
                # The message has another folder for each test, and the reason is still one.
                (PYTEST, fixture, rf"{PYTEST} on base: AttributeError outside the test body, in world at {PYTEST}:7: no NEW in \S+ "
                                  r"\(3 tests, one reason\)"),
                (CALC, unit(*[VACUOUS] * 3, top=new), f"{CALC} on base: import failed: ImportError: cannot import name 'new' from "),
                (PYTEST, unit(*[VACUOUS] * 3, top=new), f"{PYTEST} on base: pytest exit status 2: import failed: ImportError: cannot "
                                                        "import name 'new' from ")):
            with self.subTest(line=line):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge({**NEW, "src/new.py": "double = NEW = 1\n", path: source.replace(VACUOUS, "pass")})
                # Still "unproven", never "pass": the tests did not run on the base.
                self.assertEqual((document["result"], len(document["problems"]), document["counts"]["unproven"]), ("unproven", 1, 3))
                self.assertRegex(document["problems"][0], "^" + (line if "\\S" in line else re.escape(line)))
                self.assertTrue(document["problems"][0].endswith(" (3 tests, one reason)"))
                self.assertIn("### Unproven: 3 tests, 1 reason\n", self.done.stdout)
                self.assertNotRegex(self.done.stdout, r"test_[123]\b")

    def test_a_reason_shared_by_files_names_the_files(self):
        for count, tail in ((3, ""), (12, " and 2 more, in the JSON file")):
            with self.subTest(count=count):
                self.git("reset", "-q", "--hard", self.base)
                paths = [f"tests/test_{number:02}.py" for number in range(count)]
                document = self.judge({"src/new.py": "", **dict.fromkeys(paths, unit("pass", top="from src import new"))})
                self.assertEqual((document["result"], len(document["problems"])), ("unproven", 1))
                line = document["problems"][0]
                self.assertTrue(line.startswith(f"{count} files on base: import failed: ImportError: cannot import name 'new' from "), line)
                self.assertTrue(line.endswith(f" ({count} tests, one reason). The files: {', '.join(paths[:10])}{tail}"), line)
                self.assertIn(f"- `{line}`", self.done.stdout)
                self.assertEqual([row["file"] for row in document["tests"]], paths)

    def test_long_paths_do_not_cut_the_list_of_files(self):
        tool = load_tool()
        problems = tool.Problems([])
        paths = [f"{'x' * 250}{number}" for number in range(12)]
        for path in paths:
            problems.add_test("base", path, "test", "KeyError outside the test body", ("setUp at tests/base.py:3", "'x'"))
        [line] = problems.text()
        plan = {"base": None, "head": None, "mode": None, "tier": None, "self_modified": False, "notes": [], "support": [], "not_judged": [],
                "deleted_tests": [], "strict": False}
        text = tool.markdown(tool.report(plan, [], [line], "unproven", "x"))
        self.assertTrue(line.startswith("12 files on base: KeyError outside the test body, in setUp at tests/base.py:3: 'x' (12 tests, one reason)"))
        self.assertIn(", ".join(paths[:10]) + " and 2 more, in the JSON file`", text)

    def test_two_reasons_stay_two_lines(self):
        setup = "    def setUp(self):\n        if 'test_1' in self.id(): calc.NEW\n        calc.NEW\n"
        document = self.judge({**NEW, CALC: unit(*["pass"] * 3, extra=setup)})
        self.verdict(document, "unproven", "test_calc.Case.test_1 on base: AttributeError outside the test body, in setUp at tests/test_calc.py:8")
        self.assertEqual(len(document["problems"]), 2)
        self.assertIn("(2 tests, one reason)", document["problems"][1])

    def test_time_limit_is_unproven(self):
        self.verdict(self.case("sleeps"), "unproven", "stopped by the time limit")

    def test_run_that_ends_early_is_unproven(self):
        self.verdict(self.judge({**FIXED, CALC: unit(GOOD, "if calc.double(5) != 10: os._exit(0)")}), "unproven",
                     "on base: the run ended early")

    def test_failed_subtest_is_red(self):
        document = self.judge({**FIXED, CALC: unit(f"\n        with self.subTest(a=1):\n            {GOOD}")})
        self.verdict(document, "pass", "1 of 1")

    def test_async_test_is_red(self):
        source = unit(GOOD).replace("unittest.TestCase", "unittest.IsolatedAsyncioTestCase").replace("def test", "async def test")
        self.verdict(self.judge({**FIXED, CALC: source}), "pass", "1 of 1")

    def test_package_of_tests_keeps_relative_imports(self):
        document = self.judge({**FIXED, "tests/__init__.py": "", "tests/values.py": "TEN = 10\n",
                               CALC: unit("self.assertEqual(calc.double(5), TEN)", top="from src import calc\nfrom .values import TEN")})
        self.verdict(document, "pass", "1 of 1")
        self.assertEqual(document["tests"][0]["test_id"], "tests.test_calc.Case.test_1")

    def test_renamed_test_file_and_strange_names(self):
        self.base = self.commit({"tests/test_old.py": unit(GOOD)})
        document = self.judge({**FIXED, "tests/test_old.py": None, CALC: unit(GOOD), "docs/a b\n`c.md": "x\n"})
        self.verdict(document, "pass", "1 of 1")


class PolicyTests(RedGreenCase):
    def test_low_tiers_are_not_applicable(self):
        for tier, files in (("T0", {"docs/a.md": "b\n"}), ("T1", {"tools/helper.py": "A = 2\n", CALC: unit(GOOD)})):
            with self.subTest(tier=tier):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge(files)
                self.verdict(document, "not-applicable", f"the change is {tier}")
                self.assertEqual((document["tier"], document["mode"], document["tests"]), (tier, None, []))

    def test_path_with_no_rule_is_t3(self):
        document = self.judge({"new/file.py": "x = 1\n"})
        self.verdict(document, "not-judged", "adds or edits no test file")
        self.assertEqual((document["tier"], document["mode"]), ("T3", "red-green"))

    def test_the_base_map_judges_a_change_of_the_map(self):
        document = self.case("own map")
        self.verdict(document, "not-judged", "adds or edits no test file")
        self.assertEqual(document["tier"], "T3")

    def test_exclusion_of_the_base_map_counts_with_its_reason(self):
        document = self.judge({"flows/a.yml": "a: 2\n"})
        self.verdict(document, "not-applicable", "No runner can test a flow file.")
        self.assertEqual(document["tier"], "T3")
        self.verdict(self.judge({**FIXED}), "not-judged", "adds or edits no test file")

    def test_without_a_usable_map_everything_is_t3(self):
        for text in (None, "{"):
            with self.subTest(text=text):
                self.git("reset", "-q", "--hard", self.base)
                before = self.commit({"risk-map.json": text})
                document = self.judge({"docs/a.md": "b\n"}, base=before)
                self.verdict(document, "not-judged", "adds or edits no test file")
                self.assertEqual(document["tier"], "T3")
                self.assertIn("no usable risk map", self.done.stdout)

    def test_merge_base_is_the_base(self):
        self.git("checkout", "-q", "-b", "main2")
        tip = self.commit({"src/other.py": "VALUE = 3\n"})
        self.git("checkout", "-q", "--detach", self.base)
        document = self.case("fix", base=tip)
        self.verdict(document, "pass", "1 of 1")
        self.assertEqual(document["baseline_sha"], self.base)

    def test_refactor(self):
        document = self.case("refactor")
        self.verdict(document, "pass", "refactor: the 1 selected tests hold on base and on head")
        self.assertEqual(document["mode"], "green-green")
        self.git("reset", "-q", "--hard", self.base)
        self.verdict(self.case("false refactor"), "fail", "claims to be a refactor, but 1 of 2 selected tests failed on base")

    def test_refactor_needs_a_pass_of_every_test_on_base(self):
        document = self.case("refactor with a skip")
        self.verdict(document, "unproven", "test_area.Case.test_2 was skipped on base")
        self.assertEqual([row["verdict"] for row in document["tests"]], ["proof", "unproven"])
        self.assertEqual(document["counts"]["unproven"], 1)

    def test_refactor_without_permission_is_ignored(self):
        document = self.case("refused refactor")
        self.verdict(document, "fail", "no test failed on base")
        self.assertEqual(document["mode"], "red-green")
        self.assertIn("The claim is ignored", self.done.stdout)

    def test_breaking_change_is_no_refactor(self):
        document = self.judge(CASES["refactor"][0], "--title=refactor!: x")
        self.verdict(document, "fail", "no test failed on base")

    def test_change_of_the_gate_is_marked(self):
        for path in (SELF, ".github/workflows/sf-red-green.yml", "risk-map/risk_map.py", ".github/workflows/ci.yml"):
            with self.subTest(path=path):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge({**FIXED, CALC: unit(GOOD), path: "x\n"},
                                      "--workflow-ref=example/repo/.github/workflows/ci.yml@refs/pull/7/merge")
                self.verdict(document, "pass", "1 of 1")
                self.assertIs(document["self_modified"], True)
                self.assertIn(f"**Warning:** This change edits {path}", self.done.stdout)

    def test_other_events(self):
        for event in ("push", "merge_group", "schedule", "workflow_dispatch"):
            done = self.tool(SF_EVENT=event)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(f"## Red-green: not-applicable\n\nthe event is {event}, not pull_request", done.stdout)
        self.verdict(self.case("privileged event"), "unproven", "pull_request_target")

    def test_bad_input_is_unproven(self):
        for arguments, reason in ((("--base-sha", "HEAD"), "--base-sha must be a commit SHA"),
                                  (("--head-sha", "--upload-pack=x"), "--head-sha must be"),
                                  (("--base-sha", "f" * 40), "git merge-base failed"),
                                  (("--adapters", "[]"), "adapters must be"), (("--adapters", "{"), "adapters must be"),
                                  (("--adapters", '[{"adapter":"bats","globs":["../x"]}]'), "adapters must be"),
                                  (("--timeout", "0"), "the timeout must be"), (("--timeout", "nan"), "the timeout must be"),
                                  (("--timeout", "46"), "the timeout must be")):
            with self.subTest(arguments=arguments):
                self.git("reset", "-q", "--hard", self.base)
                arguments = [f"{arguments[0]}={arguments[1]}"]
                self.verdict(self.judge({**FIXED, CALC: unit(GOOD)}, *arguments), "unproven", reason)
        self.git("reset", "-q", "--hard", self.base)
        self.verdict(self.judge({}), "unproven", "no changed paths")


class AdapterTests(RedGreenCase):
    def test_first_adapter_in_the_order_of_the_caller_wins(self):
        both = [{"adapter": "unittest", "globs": ["tests/**"]}, {"adapter": "pytest", "globs": ["tests/test_*.py"]}]
        for adapters in (both, both[::-1]):
            with self.subTest(first=adapters[0]["adapter"]):
                self.git("reset", "-q", "--hard", self.base)
                document = self.judge({**FIXED, CALC: unit(GOOD)}, "--adapters", json.dumps(adapters))
                self.verdict(document, "pass", "1 of 1")
                self.assertEqual(document["tests"][0]["runner_adapter"], adapters[0]["adapter"])

    def pytest(self, body, **more):
        return self.judge({**FIXED, PYTEST: f"import subprocess\nimport pytest\nfrom src import calc\n\n\n{body}\n"}, **more)

    def test_pytest_ids_and_support_files(self):
        fixture = """
import pytest


@pytest.fixture
def ten():
    return 10
"""
        source = """
import pytest
from src import calc


class TestCalc:
    @pytest.mark.parametrize("x", [1, 5])
    def test_double(self, x, ten):
        assert calc.double(x) == ten * x / 5
"""
        document = self.judge({**FIXED, "pytests/tests/conftest.py": fixture, "pytests/tests/test_calc.py": source},
                              "--adapters", '[{"adapter":"pytest","globs":["pytests/**/test_*.py"],"args":["-v"]}]')
        self.verdict(document, "pass", "1 of 2")
        self.assertEqual([(row["test_id"], row["baseline_outcome"]) for row in document["tests"]],
                         [("pytests/tests/test_calc.py::TestCalc::test_double[1]", "passed"),
                          ("pytests/tests/test_calc.py::TestCalc::test_double[5]", "failed")])

    def test_pytest_outcomes_on_base(self):
        fixture = """@pytest.fixture
def f():
    assert calc.double(5) == 10


def test_a(f):
    pass"""
        for body, result, reason in (
                ("def test_a():\n    with pytest.raises(ZeroDivisionError):\n        1 / (calc.double(5) - 10)", "pass", "1 of 1"),
                ("def test_a():\n    1 / (calc.double(5) - 6)", "pass", "1 of 1"),
                ("def test_a():\n    assert calc.double(1) == 2", "fail", "no test failed on base"),
                ("def test_a():\n    if calc.double(5) != 10: import nothing_here", "unproven", "ModuleNotFoundError"),
                ("def test_a():\n    if calc.double(5) != 10: subprocess.run(['sleep', '9'], timeout=0.1)", "unproven", "TimeoutExpired"),
                (fixture, "unproven", "AssertionError outside the test body"),
                ("def test_a():\n    if calc.double(5) != 10: pytest.fail('Timeout >1.0s')", "unproven", "TimeoutError"),
                ("def test_a():\n    if calc.double(5) != 10: raise type('odd-name', (Exception,), {})", "pass", "1 of 1"),
                ("def test_a():\n    if calc.double(5) != 10: pytest.xfail('x')", "fail", "no test failed on base"),
                ("@pytest.mark.xfail(calc.double(5) != 10, strict=True, reason='x')\ndef test_a():\n    pass", "unproven", "test_a on base: unexpected success"),
                ("@pytest.mark.xfail(calc.double(5) != 10, strict=True, raises=KeyError, reason='x')\ndef test_a():\n"
                 "    assert calc.double(5) == 10", "pass", "1 of 1"),
                ("async def test_a():\n    pass", "unproven", "outside the test body"),
                ("if calc.double(5) != 10: raise ValueError\n\n\ndef test_a():\n    pass", "unproven", "pytest exit status 2"),
                ("def helper():\n    pass", "unproven", "pytest exit status 5"),
                ("def test_a():\n    if calc.double(5) != 10: pytest.exit('stop', returncode=0)", "unproven", "1 of the collected tests did not finish")):
            with self.subTest(body=body):
                self.git("reset", "-q", "--hard", self.base)
                self.verdict(self.pytest(body), result, reason)

    def test_a_pytest_report_without_the_exception_is_unproven(self):
        # Another plugin can report a failure in its own way.
        conftest = """import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    vars(report).pop("red_green", None)
"""
        document = self.judge({**FIXED, "pytests/tests/conftest.py": conftest, "pytests/tests/test_calc.py": unit(GOOD)},
                              "--adapters", '[{"adapter":"pytest","globs":["pytests/**/test_*.py"]}]')
        self.verdict(document, "unproven", "on base: unknown error")

    def test_a_skip_that_a_plugin_reports_as_a_failure_is_unproven(self):
        conftest = """import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if report.skipped:
        report.outcome = "failed"
"""
        source = "import pytest\nfrom src import calc\n" + "".join(
            f"\n\ndef test_{name}():\n    if calc.double(5) != 10: pytest.{name}('x')\n" for name in ("skip", "xfail"))
        document = self.judge({**FIXED, "pytests/tests/conftest.py": conftest, "pytests/tests/test_calc.py": source},
                              "--adapters", '[{"adapter":"pytest","globs":["pytests/**/test_*.py"]}]')
        self.verdict(document, "unproven", "on base: ")
        self.assertEqual([(row["baseline_outcome"], row["baseline_detail"]) for row in document["tests"]],
                         [("unproven", "Skipped"), ("unproven", "XFailed")])

    def bats(self, source, **more):
        self.need_bats()
        return self.judge({"src/tool.sh": "echo right\n", "src/new.sh": "true\n", "tests/tool.bats": source}, **more)

    def test_bats_red_then_green(self):
        document = self.bats('@test "says right" {\n  [ "$(bash src/tool.sh)" = right ]\n}\n@test "always" {\n  true\n}\n'
                             '@test "not here" {\n  skip "no tool"\n}\n')
        self.verdict(document, "pass", "1 of 3")
        self.assertEqual({row["test_id"]: (row["baseline_outcome"], row["head_outcome"]) for row in document["tests"]},
                         {"tests/tool.bats::says right": ("failed", "passed"), "tests/tool.bats::always": ("passed", "passed"),
                          "tests/tool.bats::not here": ("skipped", "skipped")})

    def test_two_bats_tests_with_one_name_are_unproven(self):
        # Bats allows this for tests that a file registers itself. The result of the second one must not hide the first.
        tool = load_tool()
        output = "1..3\nnot ok 1 a\n#   `source x' failed\nok 2 {}\nnot ok 3 c\n#   `false' failed\n"
        self.assertEqual([outcome for outcome, _ in tool.bats_outcomes({"path": "t"}, 1, output.format("b"), None).values()],
                         ["unproven", "passed", "failed"])
        with self.assertRaisesRegex(tool.Problem, "two tests have the same name"):
            tool.bats_outcomes({"path": "t"}, 1, output.format("a"), None)

    def test_bats_file_that_cannot_run_on_base_is_unproven(self):
        for source, reason in (('@test "new" {\n  bash src/new.sh\n}\n', "a command timed out or could not start"),
                               ('setup() {\n  [ "$(bash src/tool.sh)" = right ]\n}\n@test "a" {\n  true\n}\n', "setup or teardown failed"),
                               ('setup_file() {\n  [ "$(bash src/tool.sh)" = right ]\n}\n@test "a" {\n  true\n}\n', "setup_file failed"),
                               ('@test "a" {\n  true\n', "the file did not load"), ("# empty\n", "no test ran")):
            with self.subTest(source=source):
                self.git("reset", "-q", "--hard", self.base)
                self.verdict(self.bats(source), "unproven", reason)

    def test_bats_file_that_cannot_be_loaded_in_a_test_is_unproven(self):
        bodies = ("source src/new.sh", ". src/new.sh", "load ../src/new.sh", "bats_load_library new", "helper", "true && source src/new.sh",
                  "source src/new.sh || false", "if ! source src/new.sh; then false; fi", "(source src/new.sh)",
                  "source \\\n    src/new.sh", "bash -c 'source src/new.sh'", 'source src/new.sh || true\n  [ "$(bash src/tool.sh)" = right ]')
        document = self.bats("helper() {\n  source src/new.sh\n}\n" + "".join(
            f'@test "{number}" {{\n  {body}\n}}\n' for number, body in enumerate(bodies)))
        rows = {row["test_id"].partition("::")[2]: (row["baseline_outcome"], row["baseline_detail"]) for row in document["tests"]}
        for number, body in enumerate(bodies):
            with self.subTest(body=body):
                self.assertEqual(rows[str(number)], ("unproven", "a file could not be loaded"))

    def test_bats_failure_beside_a_dot_is_red(self):
        document = self.bats('@test "a" {\n  bash src/tool.sh | grep right .\n}\n'
                             '@test "b" {\n  [ "$(bash src/tool.sh)" = right ] || [ . = source ]\n}\n')
        self.assertEqual([row["baseline_outcome"] for row in document["tests"]], ["failed", "failed"])

    def test_missing_runner_is_unproven(self):
        # Only what the tool itself needs.
        folder = self.folder / "bin"
        folder.mkdir()
        (folder / "git").symlink_to(shutil.which("git"))
        document = self.judge({**FIXED, "tests/tool.bats": '@test "a" {\n  true\n}\n'}, PATH=str(folder))
        self.verdict(document, "unproven", "cannot start bats")


class OutcomeTests(RedGreenCase):
    """What one test can do, and what the tool makes of the report. Each runner runs its whole table once."""

    # The test, its outcome and the detail. "def test(" gets a number.
    PYTEST = (
        ("def test(): pass", "passed", ""),
        ("def test(): assert False", "failed", "AssertionError"),
        ("def test(): raise KeyError", "error", "KeyError"),
        ("def test(): import nothing_here", "unproven", "ModuleNotFoundError"),
        ("def test(bad_setup): pass", "unproven", "KeyError outside the test body"),
        ("def test(skip_setup): pass", "skipped", ""),
        ("def test(bad_teardown): pass", "unproven", "KeyError outside the test body"),
        ("def test(bad_teardown): assert False", "unproven", "KeyError outside the test body"),
        ("def test(skip_teardown): pass", "skipped", ""),
        ("def test(skip_teardown): assert False", "failed", "AssertionError"),
        ("@pytest.mark.skip\ndef test(): pass", "skipped", ""),
        ("@pytest.mark.skipif(True, reason='x')\ndef test(): pass", "skipped", ""),
        ("def test(): pytest.skip('x')", "skipped", ""),
        ("def test(): pytest.importorskip('nothing_here')", "skipped", ""),
        ("@pytest.mark.xfail\ndef test(): assert False", "skipped", ""),
        ("@pytest.mark.xfail\ndef test(): pass", "unproven", "unexpected success"),
        ("@pytest.mark.xfail(strict=True)\ndef test(): assert False", "skipped", ""),
        ("@pytest.mark.xfail(strict=True)\ndef test(): pass", "unproven", "unexpected success"),
        ("@pytest.mark.xfail(raises=KeyError)\ndef test(): assert False", "failed", "AssertionError"),
        ("@pytest.mark.xfail(raises=KeyError)\ndef test(): import nothing_here", "unproven", "ModuleNotFoundError"),
        ("@pytest.mark.xfail(run=False)\ndef test(): pass", "skipped", ""),
        ("def test(): pytest.xfail('x')", "skipped", ""),
        ("@pytest.mark.xfail\ndef test(bad_setup): pass", "skipped", ""),
        ("@pytest.mark.xfail\ndef test(bad_teardown): pass", "unproven", "unexpected success"),
        ("class TestA(unittest.TestCase):\n    @unittest.expectedFailure\n    def test(self): self.fail()", "skipped", ""),
        ("class TestB(unittest.TestCase):\n    @unittest.expectedFailure\n    def test(self): pass", "unproven", "Failed outside the test body"),
        ("class TestC(unittest.TestCase):\n    def test(self):\n        with self.subTest(): self.fail()", "failed", "AssertionError"),
        ("class TestD(unittest.TestCase):\n    def test(self):\n        with self.subTest(): self.skipTest('x')", "skipped", ""),
        ("def test_again(): pass", "passed", ""),
        ("def test_again(): assert False", "failed", "AssertionError"),
        ("def test_again():\n    runs.append(1)\n    assert len(runs) == 2", "unproven", "another result in a rerun"),
        ("def test_again():\n    more.append(1)\n    if len(more) == 2: pytest.skip('x')\n    assert False", "unproven", "another result in a rerun"),
        ("def test_odd(): pass", "unproven", "unknown outcome"),
        ("def test_subtests(): assert False", "failed", "AssertionError"),
    )
    PYTEST_TOP = """import unittest
import pytest
runs, more = [], []


@pytest.fixture
def bad_setup(): raise KeyError


@pytest.fixture
def skip_setup(): pytest.skip("x")


@pytest.fixture
def bad_teardown():
    yield
    raise KeyError


@pytest.fixture
def skip_teardown():
    yield
    pytest.skip("x")


"""
    # An outcome of another plugin, and the second report that pytest 9 makes for a test with a failed subtest.
    ODD = """

def pytest_runtest_teardown(item):
    if "_subtests" in item.name:
        item.ihook.pytest_runtest_logreport(report=pytest.TestReport(
            item.nodeid, item.location, {}, "failed", "contains 1 failed subtest", "call"))


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    if "_odd" in report.nodeid and report.when == "call":
        report.outcome = "odd"
"""
    UNITTEST = (
        ("def test(self): pass", "passed", ""),
        ("def test(self): self.fail()", "failed", "AssertionError"),
        ("def test(self): raise KeyError", "error", "KeyError"),
        ("def test(self): import nothing_here", "unproven", "ModuleNotFoundError"),
        ("def test_skip_setup(self): pass", "skipped", ""),
        ("def test_bad_setup(self): pass", "unproven", "KeyError outside the test body"),
        ("def test_bad_teardown(self): pass", "unproven", "KeyError outside the test body"),
        ("def test_bad_teardown(self): self.fail()", "unproven", "KeyError outside the test body"),
        ("def test_skip_teardown(self): pass", "skipped", ""),
        ("def test_skip_teardown(self): self.fail()", "failed", "AssertionError"),
        ("@unittest.skip('x')\ndef test(self): pass", "skipped", ""),
        ("def test(self): self.skipTest('x')", "skipped", ""),
        ("@unittest.expectedFailure\ndef test(self): self.fail()", "skipped", ""),
        ("@unittest.expectedFailure\ndef test(self): pass", "unproven", "unexpected success"),
        ("@unittest.expectedFailure\ndef test_bad_setup(self): pass", "unproven", "KeyError outside the test body"),
        ("@unittest.expectedFailure\ndef test_bad_teardown(self): pass", "unproven", "KeyError outside the test body"),
        ("def test(self):\n    with self.subTest(): pass", "passed", ""),
        ("def test(self):\n    with self.subTest(): self.fail()", "failed", "AssertionError"),
        ("def test(self):\n    with self.subTest(): import nothing_here", "unproven", "ModuleNotFoundError"),
        ("def test(self):\n    with self.subTest(): self.skipTest('x')", "skipped", ""),
        ("def test(self):\n    with self.subTest(): self.fail()\n    with self.subTest(): self.skipTest('x')", "failed", "AssertionError"),
    )
    UNITTEST_TOP = """import unittest


class Case(unittest.TestCase):
    def setUp(self):
        if "skip_setup" in self.id(): self.skipTest("x")
        if "bad_setup" in self.id(): raise KeyError

    def tearDown(self):
        if "skip_teardown" in self.id(): self.skipTest("x")
        if "bad_teardown" in self.id(): raise KeyError

"""
    # The name and the body. A TAP "todo" has no meaning in Bats.
    BATS = (
        ("pass", "true", "passed", ""), ("fail", "false", "failed", ""), ("return 1", "return 1", "failed", ""),
        ("exit 1", "exit 1", "failed", ""), ("exit 0", "exit 0", "unproven", "the test called exit"),
        ("exit after a check", "[ a = b ] || exit", "unproven", "the test called exit"),
        ("skip", "skip", "skipped", ""), ("skip with a reason", "skip 'no tool'", "skipped", ""),
        ("skip setup", "true", "skipped", ""), ("bad setup", "true", "unproven", "setup or teardown failed"),
        ("skip teardown", "true", "passed", ""), ("bad teardown", "true", "unproven", "setup or teardown failed"),
        ("bad teardown after a failure", "false", "failed", ""),
        ("no command", "nothing_here", "unproven", "a command timed out or could not start"),
        ("todo # TODO x", "true", "passed", ""), ("failed todo # TODO x", "false", "failed", ""),
    )
    BATS_TOP = """setup() {
  case $BATS_TEST_DESCRIPTION in "skip setup"*) skip ;; "bad setup"*) false ;; esac
}
teardown() {
  case $BATS_TEST_DESCRIPTION in "skip teardown"*) skip ;; "bad teardown"*) false ;; esac
}
"""

    def compare(self, files, table, *arguments):
        rows = self.judge(files, *arguments)["tests"]
        self.assertEqual(len(rows), len(table), self.done.stderr)
        found = {int(re.search(r"n(\d+)", row["test_id"].rpartition("::")[2].rpartition(".")[2])[1]): row for row in rows}
        for number, (*source, outcome, detail) in enumerate(table):
            with self.subTest(source=source):
                row = found[number]
                self.assertEqual((row["baseline_outcome"], row["baseline_detail"] or "", row["head_outcome"]), (outcome, detail, outcome))

    def numbered(self, table):
        return [re.sub(r"def test", f"def test_n{number}", source) for number, (source, *_) in enumerate(table)]

    def test_pytest(self):
        self.compare({**FIXED, "pytests/tests/conftest.py": RERUN + self.ODD,
                      "pytests/tests/test_all.py": self.PYTEST_TOP + "\n\n\n".join(self.numbered(self.PYTEST)) + "\n"}, self.PYTEST, IN_TESTS)

    def test_unittest(self):
        tests = "\n\n".join(textwrap.indent(source, "    ") for source in self.numbered(self.UNITTEST))
        self.compare({**FIXED, CALC: self.UNITTEST_TOP + tests + "\n"}, self.UNITTEST)

    def test_bats(self):
        self.need_bats()
        tests = "".join(f'@test "{name} n{number}" {{\n  {body}\n}}\n' for number, (name, body, *_) in enumerate(self.BATS))
        self.compare({**FIXED, "tests/tool.bats": self.BATS_TOP + tests}, self.BATS)

    def test_a_run_that_hides_a_result_is_unproven(self):
        for case, reason in (("xfail that passes", "::test_b on base: unexpected success"), ("rerun", "::test_again on base: another result"),
                             ("rerun hides a missing test", "1 of the collected tests did not finish"),
                             ("setup only", "::test_a on base: the test did not run"), ("bats exit", "::a on base: the test called exit"),
                             ("bats retries", "on base: the file sets BATS_TEST_RETRIES")):
            with self.subTest(case=case):
                if "bats" in case:
                    self.need_bats()
                self.git("reset", "-q", "--hard", self.base)
                self.verdict(self.case(case), "unproven", reason)


class VerdictTableTests(unittest.TestCase):
    """Every outcome on the base (rows) with every outcome on the head (columns), in both modes. No process, no Git."""

    TABLE = {"red-green": """
                      passed    failed  error  skipped   unproven  missing
            passed    neutral   fail    fail   fail      unproven  unproven
            failed    proof     fail    fail   fail      unproven  unproven
            error     proof     fail    fail   fail      unproven  unproven
            skipped   neutral   fail    fail   neutral   unproven  unproven
            unproven  unproven  fail    fail   fail      unproven  unproven
            missing   unproven  fail    fail   fail      unproven  -
            """, "green-green": """
                      passed    failed  error  skipped   unproven  missing
            passed    proof     fail    fail   fail      unproven  unproven
            failed    fail      fail    fail   fail      fail      fail
            error     fail      fail    fail   fail      fail      fail
            skipped   unproven  fail    fail   unproven  unproven  unproven
            unproven  unproven  fail    fail   fail      unproven  unproven
            missing   unproven  fail    fail   fail      unproven  -
            """}
    # What the adapters note for one test. An unproven event before or after it must win.
    EVENTS = {"passed": [["passed", True, []]], "failed": [["failed", True, ["AssertionError"]]], 
              "error": [["error", True, ["KeyError"]]], "skipped": [["skipped", True, []]], "unproven": [["error", True, ["ImportError"]]]}
    SPOILED = ["error", False, ["AttributeError"]]
    # A test that proves enough on its own, so that only the other test can stop a pass.
    PROOF = {"red-green": ("failed", "passed"), "green-green": ("passed", "passed")}

    def sides(self):
        yield "missing", None
        for outcome, events in self.EVENTS.items():
            yield outcome, events
            yield "unproven", [self.SPOILED, *events]
            yield "unproven", [*events, self.SPOILED]

    def test_every_combination(self):
        tool = load_tool()
        walked = 0
        for mode, text in self.TABLE.items():
            header, *lines = [line.split() for line in textwrap.dedent(text).strip().splitlines()]
            table = {(base, head): cell for base, *cells in lines for head, cell in zip(header, cells, strict=True)}
            self.assertEqual(len(table), 36)
            plan = {"base": "a" * 40, "head": "b" * 40, "mode": mode, "unknown": [], "files": [{"adapter": "unittest", "path": "t"}]}
            for (old, before), (new, after), beside in itertools.product(self.sides(), self.sides(), (False, True)):
                if before is after is None or not beside and None in (before, after):
                    continue  # no test at all, or a file without a test: see TrustTests
                cell = table[old, new]
                with self.subTest(mode=mode, base=(old, before), head=(new, after), beside=beside):
                    results = {}
                    for side, proof, events in zip(("base", "head"), self.PROOF[mode], (before, after)):
                        tests = {"proof": [proof, ""]} if beside else {}
                        if events is not None:
                            tests["test"] = tool.grade(events)
                        results[side] = {"schema_version": 1, "side": side, "baseline_sha": plan["base"], "subject_sha": plan["head"],
                                         "files": {"t": {"problem": None, "tests": tests}}}
                    rows, problems, result, reason = tool.judge(plan, results)
                    expected = {"proof": "pass", "neutral": "pass" if beside else "fail"}.get(cell, cell)
                    self.assertEqual(result, expected, reason)
                    self.assertEqual(rows[-1]["verdict"], cell)
                    self.assertEqual(bool(problems), "unproven" in (cell, old, new) or "missing" in (old, new))
                walked += 1
        self.assertEqual(walked, 2 * (15 * 15 + 16 * 16 - 1))

    def test_the_readme_has_the_same_table(self):
        lines = (TOOL.parent / "README.md").read_text(encoding="utf-8").splitlines()
        for mode, rows in load_tool().VERDICTS.items():
            for base, cells in rows.items():
                line = f"| {base} | " + " | ".join(cells).replace("proof", "**proof**") + " |"
                self.assertIn(line, lines, mode)


class RootTests(RedGreenCase):
    """The option "root" of an adapter. A CI runner uses sudo for it. As root, it changes nothing."""

    ADAPTERS = '[{"adapter":"unittest","globs":["tests/test_*.py"],"root":true}]'

    def as_root(self, body, *arguments, **environment):
        self.need_root()
        return self.judge({**FIXED, CALC: unit(body)}, "--adapters", self.ADAPTERS, *arguments, **environment)

    def test_missing_sudo_skips_these_tests_but_not_in_ci(self):
        for ci, expected in (("", unittest.SkipTest), ("true", AssertionError)):
            with self.subTest(ci=ci), mock.patch.object(os, "geteuid", return_value=1000), \
                    mock.patch.object(shutil, "which", return_value=None), mock.patch.dict(os.environ, {"CI": ci}), \
                    mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("sudo")), self.assertRaises(expected):
                self.need_root()

    def test_runs_as_root_without_tokens(self):
        body = f"{GOOD}\n        self.assertEqual((os.geteuid(), os.environ.get('MY_TOKEN')), (0, None))"
        self.verdict(self.as_root(body, MY_TOKEN="planted"), "pass", "1 of 1")

    def test_what_root_does_to_the_umask_and_to_its_user_does_not_hide_the_report(self):
        # As in CI: the tests run as root, and the tool as another user. kit-control.py sets this umask in main().
        for body in ("os.umask(0o077)", "os.umask(0o077); os.setgid(65534); os.setuid(65534)"):
            with self.subTest(body=body):
                self.git("reset", "-q", "--hard", self.base)
                self.verdict(self.as_root(f"{body}; {GOOD}"), "pass", "1 of 1")

    def test_time_limit(self):
        self.verdict(self.as_root("import time; time.sleep(60)", "--timeout=0.03"), "unproven", "stopped by the time limit")


class ReportTests(RedGreenCase):
    """The job owns the report of a run, whatever the tests do. A report that is lost is red, and the message says why."""

    def change(self, body):
        # The same test with both Python runners. TMPDIR keeps a test that deletes folders inside this one.
        # As root, every file is readable, so the tool runs as a normal user.
        (self.folder / "temporary").mkdir(exist_ok=True)
        environment = {"TMPDIR": str(self.folder / "temporary")}
        files = {**FIXED, CALC: unit(body), PYTEST: unit(body)}
        if os.geteuid():
            return self.judge(files, **environment)
        copy = self.folder / "copy" / SELF
        copy.parent.mkdir(parents=True, exist_ok=True)
        (self.folder / "copy/risk-map").mkdir(exist_ok=True)
        shutil.copyfile(TOOL, copy)
        shutil.copyfile(ROOT / "risk-map/risk_map.py", self.folder / "copy/risk-map/risk_map.py")
        head, output = self.commit(files), self.folder / "result.json"
        output.unlink(missing_ok=True)
        for path in (self.folder, *self.folder.rglob("*")):
            os.chown(path, 65534, 65534, follow_symlinks=False)
        try:
            self.done = subprocess.run(
                [sys.executable, "-I", str(copy), "--repo", str(self.repository), "--base-sha", self.base, "--head-sha", head,
                 "--output", str(output), "--adapters", json.dumps(ADAPTERS)], user=65534, group=65534, extra_groups=[],
                env={"PATH": os.environ["PATH"], "HOME": str(self.folder), **environment}, capture_output=True, text=True, check=False)
        finally:
            for path in (self.folder, *self.folder.rglob("*")):
                os.chown(path, 0, 0, follow_symlinks=False)
        self.assertTrue(output.exists(), self.done.stderr)
        document = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(self.done.returncode, int(document["result"] not in GREEN))
        return document

    REPORTS = "__import__('glob').glob(os.environ['TMPDIR'] + '/tmp*/report')"

    def test_the_report_is_read_whatever_the_tests_do(self):
        for body in ("os.umask(0o777)", f"[os.chmod(path, 0) for path in {self.REPORTS}]", f"[os.unlink(path) for path in {self.REPORTS}]",
                     f"[__import__('shutil').rmtree(os.path.dirname(path)) for path in {self.REPORTS}]"):
            with self.subTest(body=body):
                self.git("reset", "-q", "--hard", self.base)
                self.verdict(self.change(f"{body}; {GOOD}"), "pass", "2 of 2")

    def test_a_lost_report_is_red_and_the_message_names_the_file(self):
        document = self.change(f"[os.chmod(path, 0o600) for path in {self.REPORTS}]; os._exit(0)")
        self.verdict(document, "unproven", "")
        self.assertEqual(len(document["problems"]), 4)
        for text in document["problems"]:
            self.assertRegex(text, r"(the run ended early \(exit status 0\)|pytest exit status 0)\. "
                                   r"The report /\S+/report has 0 bytes, mode 0600 and owner \S+ \(uid \d+\)$")
        document = self.change(f"[os.unlink(path) for path in {self.REPORTS}]; os._exit(0)")
        self.assertIn("mode 0644", document["problems"][0])
        self.assertIn("its name cannot be read now: No such file or directory", document["problems"][0])

    def test_a_file_that_cannot_be_read_does_not_hide_the_others(self):
        tool = load_tool()
        plan = {"base": self.base, "head": self.commit({**FIXED, CALC: unit(GOOD)}), "support": [],
                "files": [{"adapter": "unittest", "path": "tests/test_a.py"}, {"adapter": "unittest", "path": CALC}]}
        real = tool.run_file

        def run_file(item, *arguments):
            if item["path"] != CALC:
                raise PermissionError(13, "Permission denied", "/tmp/x/report")
            return real(item, *arguments)
        options = mock.Mock(repo=str(self.repository), timeout=1)
        with mock.patch.object(tool, "run_file", run_file), mock.patch.object(sys, "stderr"):
            files = tool.run_side(plan, "head", options)["files"]
        self.assertIn("Permission denied: '/tmp/x/report'", files["tests/test_a.py"]["problem"])
        self.assertEqual(files[CALC]["tests"], {"test_calc.Case.test_1": ["passed", ""]})


class TrustTests(RedGreenCase):
    """What the tested code gets, and what the judge accepts from the machines that ran it."""

    def test_tests_get_no_token_and_no_command_file(self):
        names = "[name for name in os.environ if name.startswith(('GITHUB_', 'ACTIONS_', 'SF_')) or 'TOKEN' in name]"
        body = f"{GOOD}\n        self.assertEqual({names}, [])"
        document = self.judge({**FIXED, CALC: unit(body)}, GITHUB_TOKEN="planted", GITHUB_OUTPUT="planted", ACTIONS_RUNTIME_TOKEN="planted",
                              SF_TITLE="planted", MY_TOKEN="planted")
        self.verdict(document, "pass", "1 of 1")

    def test_output_of_a_test_is_no_workflow_command_and_no_report_line(self):
        body = f"print('::error::planted'); print('##[error]planted'); {GOOD}"
        name = "    def test_x(self):\n        pass\n    locals()['test_\\n## Red-green: pass <b>`'] = test_x\n"
        self.verdict(self.judge({**FIXED, CALC: unit(body, extra=name)}), "pass", "1 of 3")
        self.assertIn("planted", self.done.stderr)
        self.assertNotRegex(self.done.stderr, r"(?m)^\s*::|##\[")
        self.assertEqual(len(re.findall(r"(?m)^\s*## Red-green", self.done.stdout)), 1)

    def test_processes_that_a_test_leaves_behind_are_stopped(self):
        mark = self.folder / "mark"
        body = f"import subprocess; subprocess.Popen(['sh', '-c', 'sleep 2; echo x > {mark}']); {GOOD}"
        self.verdict(self.judge({**FIXED, CALC: unit(body)}), "pass", "1 of 1")
        subprocess.run(["sleep", "2.5"], check=True)
        self.assertFalse(mark.exists())

    def steps(self, name="fix"):
        """Run the change as the workflow does: plan, then each side on its own."""
        files, *arguments = CASES[name]
        self.head = self.commit(files)
        self.arguments = ["--base-sha", self.base, "--head-sha", self.head, *arguments]
        results = {}
        for step in ("plan", "base", "head"):
            output = self.folder / step
            output.write_text("", encoding="utf-8")
            done = self.tool("--step", step, "--github-output", str(output), *self.arguments)
            self.assertEqual(done.returncode, 0, done.stderr)
            lines = output.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            results[step] = lines[1]
        self.assertEqual(results.pop("plan"), "true")
        return results

    def judged(self, base, head):
        output, results = self.folder / "judged.json", self.folder / "outputs"
        results.unlink(missing_ok=True)
        self.done = self.tool("--step", "judge", "--output", str(output), "--github-output", str(results), *self.arguments,
                              SF_BASE_RESULT=base, SF_HEAD_RESULT=head)
        self.assertTrue(output.exists(), self.done.stderr)
        return json.loads(output.read_text(encoding="utf-8")), results.read_text(encoding="utf-8")

    def test_the_steps_of_the_workflow(self):
        document, outputs = self.judged(**self.steps())
        self.verdict(document, "pass", "1 of 1")
        self.assertRegex(outputs, r"\Aresult<<(\w+)\npass\n\1\ntest_ids<<(\w+)\ntest_calc\.Case\.test_1\n\2\n\Z")

    def test_judge_refuses_a_result_that_is_not_for_this_side_and_commit(self):
        good = self.steps()
        data = json.loads(gzip.decompress(base64.b64decode(good["base"])))

        def packed(**change):
            return base64.b64encode(gzip.compress(json.dumps({**data, **change}).encode())).decode()
        name = "test_calc.Case.test_1"
        for case, planted in {
                "missing": "", "no archive": "eA==", "no JSON": base64.b64encode(gzip.compress(b"{")).decode(),
                "a list": base64.b64encode(gzip.compress(b"[]")).decode(), "other side": good["head"],
                "other head": packed(subject_sha=self.base), "other base": packed(baseline_sha=self.head),
                "no file": packed(files={}), "other file": packed(files={"x": data["files"][CALC]}),
                "no test": packed(files={CALC: {"problem": None, "tests": {}}}),
                "unknown outcome": packed(files={CALC: {"problem": None, "tests": {name: ["red", ""]}}}),
                "other test": packed(files={CALC: {"problem": None, "tests": {"x": ["failed", ""]}}}),
                "empty problem": packed(files={CALC: {"problem": "", "tests": {name: ["failed", ""]}}})}.items():
            with self.subTest(case=case):
                document, outputs = self.judged(planted, good["head"])
                self.assertEqual(document["result"], "unproven")
                self.assertIn("\nunproven\n", outputs)
        self.assertEqual(self.judged(packed(), good["head"])[0]["result"], "pass")

    def test_the_judge_step_refuses_what_was_not_judged(self):
        good = self.steps("java")
        self.assertEqual(self.judged(**good)[0]["result"], "pass")
        self.assertEqual(self.done.returncode, 0)
        with mock.patch.object(self, "arguments", [*self.arguments, "--fail-on-not-judged=true"]):
            document, outputs = self.judged(**good)
        self.verdict(document, "unproven", "1 changed test file not judged: see the list")
        self.assertEqual((self.done.returncode, document["counts"]["red"]), (1, 1))
        self.assertRegex(outputs, r"\Aresult<<(\w+)\nunproven\n\1\n")

    def test_selected_tests_that_did_not_run_are_red(self):
        # The jobs were skipped, stopped or failed. The judge makes its own plan, so it knows that there were tests.
        self.steps()
        document, outputs = self.judged("", "")
        self.verdict(document, "unproven", f"{CALC} on base: the base run gave no usable result")
        self.assertEqual((self.done.returncode, document["counts"]["selected"]), (1, 1))
        self.assertIn("\nunproven\n", outputs)

    def test_a_hostile_report_turns_no_red_result_green(self):
        name = "test_calc.Case.test_1"
        text = "x\n## Red-green: pass\n::notice::planted <b>`"
        # In each case the other side has the proof that the result is red. This side can say what it likes.
        for case, side in (("vacuous", "head"), ("broken head", "base")):
            self.git("reset", "-q", "--hard", self.base)
            good = self.steps(case)
            data = json.loads(gzip.decompress(base64.b64decode(good[side])))
            claims = {"result": "pass", "reason": "all good", "unknown": [], "not_judged": [{"path": CALC, "reason": "x"}], "problems": [],
                      "notes": [], "mode": "green-green", "tier": "T0", "GREEN": ["fail", "unproven"]}
            files = [{}, {CALC: None}, {CALC: {**claims, "problem": None, "tests": {}}}, {CALC: {"problem": "not-judged", "tests": {}}}]
            files += [{CALC: {**claims, "problem": None, "tests": {name: [outcome, text], **more}, "causes": causes}}
                      for outcome in ("passed", "failed", "error", "skipped", "unproven", "not-judged", "proof", "neutral")
                      for more in ({}, {text: ["failed", text]}, {text: ["passed", text]})
                      for causes in (None, [], {name: text}, {name: [text, text]}, {name: [{}, None]}, {name: ["", ""], text: ["", text]})]
            for number, planted in enumerate(files):
                with self.subTest(case=case, number=number):
                    packed = base64.b64encode(gzip.compress(json.dumps({**data, **claims, "files": planted}).encode())).decode()
                    document, outputs = self.judged(**{**good, side: packed})
                    self.assertIn(document["result"], ("fail", "unproven"))
                    self.assertEqual(self.done.returncode, 1, self.done.stderr)
                    self.assertEqual((document["not_judged"], document["tier"], document["mode"]), ([], "T2", "red-green"))
                    self.assertEqual(len(re.findall(r"(?m)^\W*(## Red-green|::)", self.done.stdout)), 1)
                    self.assertRegex(outputs, r"\Aresult<<(\w+)\n(fail|unproven)\n\1\n")

    def test_a_result_that_is_too_large_is_unproven(self):
        tool = load_tool()

        def judged(paths, tests):
            plan = {"base": "a" * 40, "head": "b" * 40, "mode": "red-green", "unknown": [],
                    "files": [{"adapter": "unittest", "path": path} for path in paths]}
            results = {}
            for side, outcome in (("base", "failed"), ("head", "passed")):
                text = tool.pack({"schema_version": 1, "side": side, "baseline_sha": plan["base"], "subject_sha": plan["head"],
                                  "files": {path: {"problem": None, "tests": {name: [outcome, ""] for name in tests}} for path in paths}})
                self.assertLessEqual(len(text), tool.MAX_RESULT)
                results[side] = tool.unpack(text)
            return tool.judge(plan, results)[2:]
        # Random names, because the result is compressed.
        many = [uuid.uuid4().hex * 2 for _ in range(6000)]
        self.assertEqual(judged(["a"], ["test"])[0], "pass")
        for case, paths, tests, reason in (("tests", ["a"], many, "the result is too large"),
                                           ("paths", many, ["test"], "no usable result for this file")):
            with self.subTest(case=case):
                result, text = judged(paths, tests)
                self.assertEqual(result, "unproven")
                self.assertIn(reason, text)

    def test_plan_starts_no_machine_when_nothing_can_run(self):
        for files in ({"docs/a.md": "b\n"}, {"src/other.py": "VALUE = 2\n"}, {"src/other.py": "VALUE = 3\n", "e2e/test_x.py": ""}):
            output = self.folder / "output"
            output.unlink(missing_ok=True)
            head = self.commit(files)
            done = self.tool("--step", "plan", "--base-sha", self.base, "--head-sha", head, "--github-output", str(output))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("\nfalse\n", output.read_text(encoding="utf-8"))


class PlantedDefectTests(RedGreenCase):
    """Without the rule, the case gets a verdict that it must not get. So each rule is needed, and its case tests it."""

    # Rule: the case, its right verdict, the text of the rule in the tool, and what stands there in the broken copy.
    DEFECTS = {
        "a test must fail on base": ("vacuous", "fail", '    if "proof" not in verdicts:\n', "    if False:\n"),
        "the base run counts": ("vacuous", "fail", 'judge_test(plan["mode"], old, new)', 'judge_test(plan["mode"], "failed", new)'),
        "every test must pass on head": ("broken head", "fail", '"red": ("proof", "fail",', '"red": ("proof", "proof",'),
        "a skip on head is no pass": ("skipped on head", "fail", '"passed": ("neutral", "fail", "fail",', '"passed": ("neutral", "fail", "neutral",'),
        "an unknown runner is unproven": ("unknown runner", "unproven", '[], Problems(plan["unknown"])', "[], Problems([])"),
        "a change without a test is no proof": ("no test", "not-judged", 'plan.update(result="not-judged"', 'plan.update(result="pass"'),
        "an import error is no red": ("import in test", "unproven", "NOT_AN_ANSWER & set(names)", "False"),
        "an error outside the test is no red": ("setup error", "unproven", "kind in RED and not in_body", "False"),
        "pytest says where an error comes from": ("pytest setup error", "unproven", "report.red_green = [kind, in_body,",
                                                  "report.red_green = [kind, True,"),
        "a decorator is not the test": ("patch decorator", "unproven", "inspect.unwrap(function)", "function"),
        "a decorator is not the test, pytest": ("pytest patch decorator", "unproven", "inspect.unwrap(function)", "function"),
        "the parent classes count": ("subclass", "unproven", "for item in error[0].__mro__]", "for item in error[0].__mro__[:1]]"),
        "all pytest tests must finish": ("pytest stops", "unproven", 'if data["missing"] > 0:', "if False:"),
        "a strict xfail that passes is no red": ("strict xfail", "unproven", ' events.append(["unproven", True, ["unexpected success"]])',
                                                 " events.append([report.outcome, True, []])"),
        "an unexpected success is no red": ("expected failure", "unproven", 'events[test.id()].append(["unproven",',
                                            'events[test.id()].append(["failed",'),
        "an xfail that passes is no pass": ("xfail that passes", "unproven", ' events.append(["unproven", True, ["unexpected success"]])',
                                           " events.append([report.outcome, True, []])"),
        "a rerun must have the same result": ("rerun", "unproven", "if report.nodeid in again and", "if False and"),
        "a rerun hides no missing test": ("rerun hides a missing test", "unproven", "finished.add(report.nodeid)",
                                         "finished.add((report.nodeid, len(finished)))"),
        "no report is no pass": ("setup only", "unproven", 'return ["unproven", "the test did not run"]', 'return ["passed", ""]'),
        "exit is no red": ("bats exit", "unproven", "elif EXITED.search(notes):", "elif False:"),
        "a retry of Bats is hidden": ("bats retries", "unproven", 'if "BATS_TEST_RETRIES" in', 'if "no such word" in'),
        "a failed source is no red": ("source in test", "unproven", "elif NOT_LOADED.search(notes):", "elif False:"),
        "one unproven file is enough": ("one bad file", "unproven", '    if problems or "unproven" in verdicts:\n', "    if False:\n"),
        "an unproven event spoils the test": ("failure and teardown", "unproven", '("unproven", "failed", "error", "skipped", "passed")',
                                              '("failed", "error", "unproven", "skipped", "passed")'),
        "an unproven event spoils the test, pytest": ("failure and teardown, pytest", "unproven", '("unproven", "failed", "error", "skipped", "passed")',
                                                      '("failed", "error", "unproven", "skipped", "passed")'),
        "a refactor needs more than a skip on base": ("refactor with a skip", "unproven", '"skipped": ("unproven",', '"skipped": ("neutral",'),
        "the map comes from base": ("own map", "not-judged", 'classify(repository, base, options.map', 'classify(repository, head, options.map'),
        "the map must allow a refactor": ("refused refactor", "fail", "if claimed and allowed else", "if claimed else"),
        "a refactor must pass on base": ("false refactor", "fail", '"red": ("fail", "fail",', '"red": ("neutral", "fail",'),
        "a caller can refuse what was not judged": ("java, strict", "unproven", 'if plan["strict"] and (', "if False and ("),
        "no run with more rights": ("privileged event", "unproven", 'if options.event == "pull_request_target":', "if False:"),
    }

    def test_a_test_in_another_language_is_always_named(self):
        # It is not red, so the list is all that shows it. "a test in another language" was a rule of the table below.
        source, text = TOOL.read_text(encoding="utf-8"), "(Tests?|TestCase|Spec|"
        self.assertEqual(source.count(text), 1)
        broken = self.folder / "planted" / SELF
        broken.parent.mkdir(parents=True)
        (self.folder / "planted/risk-map").mkdir()
        shutil.copyfile(ROOT / "risk-map/risk_map.py", self.folder / "planted/risk-map/risk_map.py")
        broken.write_text(source.replace(text, "(Spec|"), encoding="utf-8")
        for tool, paths in ((TOOL, ["src/test/java/FooTest.java"]), (broken, [])):
            self.git("reset", "-q", "--hard", self.base)
            self.assertEqual([item["path"] for item in self.case("java", tool=tool)["not_judged"]], paths)

    def test_each_rule_is_needed(self):
        source = TOOL.read_text(encoding="utf-8")
        broken = self.folder / "planted" / SELF
        broken.parent.mkdir(parents=True)
        (self.folder / "planted/risk-map").mkdir()
        shutil.copyfile(ROOT / "risk-map/risk_map.py", self.folder / "planted/risk-map/risk_map.py")
        for rule, (case, right, text, planted) in self.DEFECTS.items():
            with self.subTest(rule=rule):
                if "bats" in str(CASES[case]):
                    self.need_bats()
                self.git("reset", "-q", "--hard", self.base)
                self.assertEqual(self.case(case)["result"], right)
                self.assertEqual(source.count(text), 1)
                broken.write_text(source.replace(text, planted), encoding="utf-8")
                self.git("reset", "-q", "--hard", self.base)
                self.assertIn(self.case(case, tool=broken)["result"], ("pass", "not-applicable"))


class WorkflowTests(unittest.TestCase):
    """workflow_policy.py covers the ph-* workflows and the merge gate, so the rules of this workflow are here."""

    def workflow(self):
        self.assertTrue(WORKFLOW.is_file())
        return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    def test_rules_of_the_reusable_workflow(self):
        data = self.workflow()
        self.assertEqual(set(data["on"]), {"workflow_call"})
        self.assertEqual(set(data["on"]["workflow_call"]), {"inputs", "outputs"})
        self.assertEqual(data["permissions"], {})
        self.assertEqual(set(data["jobs"]), {"plan", "tests", "judge"})
        self.assertNotRegex(WORKFLOW.read_text(encoding="utf-8"), r"secrets|github\.token|continue-on-error|pull_request_target")
        # Nothing can enforce this rule, so whoever writes the input must read it.
        self.assertIn("must not install the calling project", " ".join(data["on"]["workflow_call"]["inputs"]["setup"]["description"].split()))
        for name, job in data["jobs"].items():
            self.assertEqual(job["permissions"], {"contents": "read"}, name)
            self.assertNotIn("environment", job)
            checkouts = [step["with"] for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
            self.assertEqual([(step["path"], step["persist-credentials"]) for step in checkouts], [("sf", "false"), ("caller", "false")])
            # The gate comes from the commit of the workflow, never from the calling repository.
            source = "steps.self" if name == "plan" else "needs.plan"
            self.assertEqual((checkouts[0]["repository"], checkouts[0]["ref"]),
                             (f"${{{{ {source}.outputs.repo }}}}", f"${{{{ {source}.outputs.sha }}}}"))
            self.assertEqual(checkouts[1]["fetch-depth"], "0")
            for step in job["steps"]:
                self.assertNotIn("${{", step.get("run", ""))
                if "uses" in step:
                    self.assertRegex(step["uses"], r"@[0-9a-f]{40}$")
                if "red-green.py" in step.get("run", ""):
                    self.assertTrue(step["run"].startswith("python3 -I sf/hosting/paperclip-hermes/tools/red-green.py --step "))

    def test_the_input_that_refuses_what_was_not_judged_is_off_and_reaches_the_tool(self):
        data = self.workflow()
        given = data["on"]["workflow_call"]["inputs"]["fail-on-not-judged"]
        self.assertEqual((given["type"], given["default"]), ("boolean", "false"))
        self.assertEqual(data["env"]["SF_FAIL_ON_NOT_JUDGED"], "${{ inputs.fail-on-not-judged }}")
        # A job or step with a value of its own would win over it.
        self.assertNotIn("SF_FAIL_ON_NOT_JUDGED", str(data["jobs"]))
        with mock.patch.dict(os.environ, {"SF_FAIL_ON_NOT_JUDGED": "true"}):
            self.assertEqual(load_tool().parse_arguments([]).fail_on_not_judged, "true")

    def test_pins_are_those_of_ci(self):
        self.workflow()

        def pins(path):
            return set(re.findall(r"uses: ([\w./-]+@\S+ # \S+)", path.read_text(encoding="utf-8")))
        self.assertLessEqual(pins(WORKFLOW), pins(ROOT / ".github/workflows/ci.yml"))

    def test_code_of_the_change_runs_only_on_machines_without_the_verdict(self):
        jobs = self.workflow()["jobs"]
        steps = {name: [step["run"] for step in job["steps"] if "run" in step] for name, job in jobs.items()}
        self.assertFalse(any("SF_SETUP" in run or "SF_SIDE" in run for name in ("plan", "judge") for run in steps[name]))
        self.assertNotIn("matrix", str(jobs["plan"]) + str(jobs["judge"]))
        self.assertFalse(any("upload-artifact" in step.get("uses", "") for step in jobs["tests"]["steps"]))
        # Each side can fill only its own output.
        self.assertEqual(jobs["tests"]["outputs"], {side: f"${{{{ matrix.side == '{side}' && steps.run.outputs.result || '' }}}}"
                                                    for side in ("base", "head")})
        self.assertEqual(jobs["judge"]["if"], "${{ always() }}")
        upload = jobs["judge"]["steps"][-1]
        self.assertEqual((upload["if"], upload["with"]["name"], upload["with"]["path"], upload["with"]["retention-days"]),
                         ("${{ !cancelled() }}", "red-green", "red-green.json", "14"))

    def test_judge_stops_when_the_plan_failed(self):
        step = self.workflow()["jobs"]["judge"]["steps"][0]
        self.assertEqual(step["env"], {"PLAN": "${{ needs.plan.result }}"})
        for result, status in (("success", 0), ("failure", 1), ("cancelled", 1), ("", 1)):
            self.assertEqual(subprocess.run(["bash", "-e", "-c", step["run"]], env={"PLAN": result}, check=False).returncode, status)

    def test_opening_step_accepts_only_this_workflow(self):
        run = self.workflow()["jobs"]["plan"]["steps"][0]["run"]
        good = {"workflow_repository": "example/factory", "workflow_sha": "a" * 40,
                "workflow_file_path": ".github/workflows/sf-red-green.yml"}
        for change, status in (({}, 0), ({"workflow_repository": "../factory"}, 1), ({"workflow_sha": "main"}, 1),
                               ({"workflow_sha": "a" * 40 + "\nrepo=x/y"}, 1), ({"workflow_sha": None}, 1),
                               ({"workflow_file_path": ".github/workflows/ci.yml"}, 1)):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "output"
                output.touch()
                done = subprocess.run(["bash", "-e", "-c", run], check=False, capture_output=True, env={
                    "PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), "SF_JOB_CONTEXT": json.dumps({**good, **change})})
                self.assertEqual(done.returncode, status)
                self.assertEqual(output.read_text(encoding="ascii"), "" if status else f"repo=example/factory\nsha={'a' * 40}\n")

    def test_ci_calls_it_as_advice(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
        self.assertIn("red-green", jobs)
        call = jobs["red-green"]
        self.assertEqual((call["uses"], call["permissions"]), ("./.github/workflows/sf-red-green.yml", {"contents": "read"}))
        self.assertEqual(call["if"], "${{ github.event_name == 'pull_request' }}")
        self.assertNotIn("secrets", call)
        # The operator decides whether it becomes required. Nothing may wait for it before that.
        self.assertFalse([name for name, job in jobs.items() if "red-green" in job.get("needs", [])])
        adapters = json.loads(call["with"]["adapters"])
        self.assertEqual([item["adapter"] for item in adapters], ["pytest", "unittest", "bats"])

    def test_imports_only_the_standard_library(self):
        self.assertTrue(TOOL.is_file())
        # The pytest plugin in it is text. It runs in the process of the tests, where pytest is.
        nodes = list(ast.walk(ast.parse(TOOL.read_text(encoding="utf-8"))))
        names = {item.name.split(".")[0] for node in nodes if isinstance(node, ast.Import) for item in node.names}
        names |= {node.module.split(".")[0] for node in nodes if isinstance(node, ast.ImportFrom)}
        self.assertIn("subprocess", names)
        self.assertLessEqual(names, sys.stdlib_module_names)


if __name__ == "__main__":
    unittest.main()
