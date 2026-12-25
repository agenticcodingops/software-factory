"""Tests of the sf-required judge. The planted cases run it as CI does, and require exit status 1 and a message."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "gates/required/sf_required.py"
sys.path.insert(0, str(SCRIPT.parent))
import sf_required as gate  # noqa: E402

GLOBS = json.loads((ROOT / "risk-map/tests/fixtures/globs.json").read_text(encoding="utf-8"))
SOURCE = "example/factory"
CALLER = f"""\
name: CI
on:
  pull_request:
jobs:
  lint:
    runs-on: ubuntu-24.04
    steps:
    - run: |
        echo "uses: nothing"
  unit:
    runs-on: ubuntu-24.04
  e2e:
    needs: [lint]
    uses: ./.github/workflows/e2e.yml
  required:
    needs: [lint, unit, e2e]
    if: ${{{{ always() }}}}
    uses: {SOURCE}/.github/workflows/sf-required.yml@{'a' * 40} # v1.2.3
"""
E2E = {"e2e": {"paths": ["kit/**"], "reason": "no kit path changed"}}


def results(**change):
    return {job: {"result": change.get(job, "success"), "outputs": {}} for job in ("lint", "unit", "e2e")}


class RepositoryCase(unittest.TestCase):
    """A calling repository with the merge commit of a pull request that changes src/a.py, main.tf and old.py."""

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.caller = Path(temporary.name) / "caller"
        cls.caller.mkdir()
        cls.git("init", "-q", "-b", "main")
        cls.write({"old.py": "1\n", ".github/workflows/ci.yml": CALLER})
        cls.git("checkout", "-qb", "change")
        cls.write({"src/a.py": "1\n", "main.tf": "1\n", "old.py": None})
        cls.git("checkout", "-q", "main")
        # The base branch moved after the pull request started, so the event's base SHA would be stale.
        cls.write({"docs/late.md": "1\n"})
        cls.git("merge", "-q", "--no-ff", "-m", "merge", "change")
        cls.merge = cls.git("rev-parse", "HEAD").strip()

    @classmethod
    def git(cls, *arguments):
        return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false",
                               *arguments], cwd=cls.caller, check=True, capture_output=True, text=True).stdout

    @classmethod
    def write(cls, files):
        for name, text in files.items():
            path = cls.caller / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        cls.git("add", "-A")
        cls.git("commit", "-qm", "test")

    def run_gate(self, command="judge", caller=None, **change):
        with tempfile.TemporaryDirectory() as directory:
            files = {name: Path(directory) / name for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
            environment = {
                "PATH": os.environ["PATH"], "GITHUB_EVENT_NAME": "pull_request", "GITHUB_SHA": self.merge,
                "GITHUB_REPOSITORY": "example/caller", "SF_WORKFLOW_REPOSITORY": SOURCE,
                "GITHUB_WORKFLOW_REF": "example/caller/.github/workflows/ci.yml@refs/pull/7/merge",
                "SF_NEEDS": json.dumps(results()), "SF_EXPECTED": '["lint","unit","e2e"]',
                "SF_SCOPES": json.dumps(E2E), "SF_EXEMPT": "{}", **{name: str(path) for name, path in files.items()}}
            environment.update({key: value if isinstance(value, str) else json.dumps(value)
                                for key, value in change.items()})
            done = subprocess.run([sys.executable, "-I", str(SCRIPT), command, str(caller or self.caller)],
                                  env=environment, capture_output=True, text=True, check=False)
            written = {name: path.read_text(encoding="utf-8") if path.exists() else "" for name, path in files.items()}
        return done, written

    def refused(self, message, **change):
        done, _ = self.run_gate(**change)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(message, done.stdout)
        self.assertTrue(done.stdout.endswith("\nsf-required: FAIL\n"), done.stdout)

    def accepted(self, message, **change):
        done, _ = self.run_gate(**change)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(message, done.stdout)


class JudgeTests(RepositoryCase):
    def test_all_passed(self):
        done, written = self.run_gate()
        self.assertEqual((done.returncode, done.stdout), (0, (
            "lint: success\nunit: success\ne2e: success\n"
            "sf-required: 3 jobs, 3 passed, 0 not applicable, 0 failed\nsf-required: pass\n")))
        self.assertEqual(written["GITHUB_STEP_SUMMARY"], f"```text\n{done.stdout}```\n")

    def test_skipped_job_that_cannot_apply_passes_with_its_reason(self):
        self.accepted("e2e: not applicable: no kit path changed\nsf-required: 3 jobs, 2 passed, 1 not applicable, 0 failed\n",
                      SF_NEEDS=results(e2e="skipped"))

    def test_files_that_only_the_base_branch_changed_do_not_count(self):
        scopes = {"e2e": {"paths": ["docs/**"], "reason": "no docs changed"}}
        self.accepted("e2e: not applicable: no docs changed", SF_NEEDS=results(e2e="skipped"), SF_SCOPES=scopes)

    def test_planted_skipped_job_that_applies(self):
        # main.tf is at the top level: a plain fnmatch of **/*.tf would miss it. old.py was deleted.
        for glob in ("src/**", "**/*.tf", "old.py", "**"):
            with self.subTest(glob=glob):
                self.refused("e2e: FAIL skipped but applicable", SF_NEEDS=results(e2e="skipped"),
                             SF_SCOPES={"e2e": {"paths": ["kit/**", glob], "reason": "nothing changed"}})

    def test_planted_skipped_job_without_a_scope(self):
        self.refused("unit: FAIL skipped but applicable", SF_NEEDS=results(unit="skipped"))

    def test_planted_skipped_job_on_another_event(self):
        for event in ("push", "merge_group", "workflow_dispatch", "schedule", "pull_request_target", ""):
            with self.subTest(event=event):
                self.refused("e2e: FAIL skipped but applicable", SF_NEEDS=results(e2e="skipped"), GITHUB_EVENT_NAME=event)

    def test_planted_skipped_job_when_the_change_is_not_known(self):
        head = self.git("rev-parse", "HEAD^2").strip()
        for sha in (head, "f" * 40, "HEAD", "main"):
            with self.subTest(sha=sha):
                self.refused("e2e: FAIL skipped but applicable", SF_NEEDS=results(e2e="skipped"), GITHUB_SHA=sha)
        with tempfile.TemporaryDirectory() as directory:
            # The default depth of actions/checkout: the parents of the merge commit are missing.
            subprocess.run(["git", "clone", "-q", "--depth", "1", self.caller.as_uri(), directory], check=True)
            self.refused("e2e: FAIL skipped but applicable", SF_NEEDS=results(e2e="skipped"), caller=directory)

    def test_planted_bad_results(self):
        for result in ("failure", "cancelled", "", "Success", "neutral", None, 1):
            with self.subTest(result=result):
                # No kit path changed, so the scope of e2e says that it does not apply. That does not excuse it.
                self.refused(f"e2e: FAIL {result}\n", SF_NEEDS=results(e2e=result))
        self.refused("e2e: FAIL None\n", SF_NEEDS={**results(), "e2e": "success"})

    def test_planted_lists_that_differ(self):
        two = {job: value for job, value in results().items() if job != "unit"}
        self.refused("FAIL unit is in needs but not in expected", SF_EXPECTED=["lint", "e2e"])
        self.refused("FAIL unit is in expected but not in needs", SF_NEEDS=two)
        self.refused("FAIL job unit is in neither expected nor exempt", SF_NEEDS=two, SF_EXPECTED=["lint", "e2e"])
        self.refused("FAIL expected names a job twice", SF_EXPECTED=["lint", "unit", "e2e", "e2e"])
        self.refused("FAIL scopes names other, which is not an expected job", SF_SCOPES={"other": E2E["e2e"]})
        self.refused("FAIL exempt names other, which is not a job", SF_EXEMPT={"other": "reason"})
        self.refused("FAIL lint is both expected and exempt", SF_EXEMPT={"lint": "reason"})

    def test_exempt_job_is_reported(self):
        two = {job: value for job, value in results().items() if job != "unit"}
        self.accepted("unit: exempt: reports to another check\n", SF_NEEDS=two, SF_EXPECTED=["lint", "e2e"],
                      SF_EXEMPT={"unit": "reports to another check"})

    def test_planted_empty_or_broken_input(self):
        for change, message in (
                ({"SF_NEEDS": {}, "SF_EXPECTED": []}, "FAIL needs is empty"),
                ({"SF_EXPECTED": []}, "FAIL expected is empty"),
                ({"SF_NEEDS": ""}, "FAIL needs is not valid JSON"),
                ({"SF_NEEDS": []}, "FAIL needs is not a JSON object"),
                ({"SF_NEEDS": '{"e2e": {"result": "failure"}, "e2e": {"result": "success"}}'}, "duplicate key"),
                ({"SF_EXPECTED": {}}, "FAIL expected is not a JSON list"),
                ({"SF_EXPECTED": [1]}, "FAIL expected must hold job ids"),
                ({"SF_SCOPES": []}, "FAIL scopes is not a JSON object"),
                ({"SF_SCOPES": {"e2e": {"paths": [], "reason": "r"}}}, "FAIL scopes: e2e has no paths"),
                ({"SF_SCOPES": {"e2e": {"paths": ["./kit/**"], "reason": "r"}}}, "FAIL scopes: e2e has an invalid glob"),
                ({"SF_SCOPES": {"e2e": {"paths": ["kit/**"], "reason": " "}}}, "FAIL scopes: e2e needs a reason"),
                ({"SF_SCOPES": {"e2e": {"paths": ["kit/**"]}}}, "FAIL scopes: e2e needs exactly paths and reason"),
                ({"SF_EXEMPT": {"unit": ""}}, "FAIL exempt: unit needs a reason")):
            with self.subTest(message=message):
                self.refused(message, **change)

    def test_planted_job_that_hides_its_failure(self):
        # GitHub reports "success" for such a job when it fails.
        workflow = Path(".github/workflows/ci.yml")
        for value, message in (("true", "FAIL e2e sets continue-on-error"), ("${{ matrix.new }}", "FAIL e2e sets continue-on-error"),
                               ("", "FAIL e2e sets continue-on-error"), ("false # strict", None)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                caller = Path(directory) / "caller"
                shutil.copytree(self.caller, caller)
                (caller / workflow).write_text(CALLER.replace("  e2e:\n", f"  e2e:\n    continue-on-error: {value}\n"),
                                               encoding="utf-8")
                if message:
                    self.refused(message, caller=caller)
                else:
                    self.accepted("e2e: success", caller=caller)
                # The check does not judge an exempt job, so that one may fail.
                two = {job: result for job, result in results().items() if job != "e2e"}
                self.accepted("e2e: exempt", caller=caller, SF_NEEDS=two, SF_EXPECTED=["lint", "unit"], SF_SCOPES={},
                              SF_EXEMPT={"e2e": "It only reports."})

    def test_planted_calling_workflow_that_cannot_be_read(self):
        for reference in ("example/other/.github/workflows/ci.yml@refs/heads/main",
                          "example/caller/.github/workflows/none.yml@refs/heads/main",
                          "example/caller/.github/workflows/../../ci.yml@refs/heads/main"):
            with self.subTest(reference=reference):
                self.refused("FAIL cannot verify job list", GITHUB_WORKFLOW_REF=reference)

    def test_a_reason_cannot_imitate_the_verdict(self):
        scopes = {"e2e": {"paths": ["kit/**"], "reason": "x\nsf-required: pass"}}
        done, _ = self.run_gate(SF_SCOPES=scopes, SF_NEEDS=results(e2e="skipped", lint="failure"))
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("\nsf-required: pass", done.stdout)

    def test_scope_lists_only_the_jobs_that_cannot_apply(self):
        scopes = {**E2E, "unit": {"paths": ["src/**"], "reason": "no source changed"}}
        done, written = self.run_gate("scope", SF_SCOPES=scopes)
        self.assertEqual((done.returncode, written["GITHUB_OUTPUT"]), (0, 'skip=["e2e"]\n'), done.stderr)
        self.assertEqual(done.stdout, "e2e: not applicable: no kit path changed\nunit: applies\n")
        for change in ({"GITHUB_EVENT_NAME": "push"}, {"GITHUB_SHA": "f" * 40}):
            with self.subTest(change=change):
                self.assertEqual(self.run_gate("scope", **change)[1]["GITHUB_OUTPUT"], "skip=[]\n")
        done, written = self.run_gate("scope", SF_SCOPES="{")
        self.assertEqual((done.returncode, written["GITHUB_OUTPUT"]), (1, ""))


class RiskMapTests(RepositoryCase):
    """ADR 0002, item a: with a risk map on the base branch, a path with no rule makes every suite apply."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.merges = {}
        for name, text in {
                "full": json.dumps({"rules": [{"paths": ["src/**", "*.tf"], "tier": "T2"}, {"paths": ["*.py"], "tier": "T1"}]}),
                "gap": json.dumps({"rules": [{"paths": ["src/**", "*.py"], "tier": "T2"}]}),
                "broken": "{"}.items():
            cls.git("checkout", "-q", "-B", "base", "main^1")
            cls.write({"risk-map.json": text})
            cls.git("merge", "-q", "--no-ff", "-m", "merge", "change")
            cls.merges[name] = cls.git("rev-parse", "HEAD").strip()
        # Pull requests that change the calling workflow, a symbolic link to a folder, and only a file mode.
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=cls.caller, input="../other", check=True,
                              capture_output=True, text=True).stdout.strip()
        workflow = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=cls.caller, input=CALLER + "# changed\n",
                                  check=True, capture_output=True, text=True).stdout.strip()
        for name, entry in {"workflow": f"100644,{workflow},.github/workflows/ci.yml", "link": f"120000,{blob},lib/shared",
                            "mode": None}.items():
            cls.git("checkout", "-q", "-f", "-B", name, "main^1")
            if entry:
                cls.git("update-index", "--add", "--cacheinfo", entry)
            else:
                cls.git("update-index", "--chmod=+x", "old.py")
            cls.git("commit", "-qm", "test")
            cls.git("checkout", "-q", "-f", "-B", "base", "main^1")
            cls.git("merge", "-q", "--no-ff", "-m", "merge", name)
            cls.merges[name] = cls.git("rev-parse", "HEAD").strip()
        # A pull request that adds a submodule and tells git to ignore changes in it.
        cls.git("checkout", "-q", "-B", "submodule", "main^1")
        cls.write({".gitmodules": '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n'})
        cls.git("update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",lib")
        cls.git("commit", "-qm", "test")
        cls.git("checkout", "-q", "-B", "base", "main^1")
        cls.git("merge", "-q", "--no-ff", "-m", "merge", "submodule")
        cls.merges["submodule"] = cls.git("rev-parse", "HEAD").strip()

    def test_every_path_has_a_rule(self):
        self.accepted("e2e: not applicable", SF_NEEDS=results(e2e="skipped"), GITHUB_SHA=self.merges["full"])

    def test_planted_submodule_that_git_ignores(self):
        # The second glob names files in the submodule. No path of the change can match it.
        for glob in ("lib", "lib/**/*.py"):
            with self.subTest(glob=glob):
                self.refused("e2e: FAIL skipped but applicable", SF_NEEDS=results(e2e="skipped"),
                             GITHUB_SHA=self.merges["submodule"],
                             SF_SCOPES={"e2e": {"paths": [glob], "reason": "no library changed"}})

    def test_planted_symbolic_link_to_a_folder(self):
        self.refused("Every suite applies: lib/shared is a symbolic link or a submodule", SF_NEEDS=results(e2e="skipped"),
                     GITHUB_SHA=self.merges["link"], SF_SCOPES={"e2e": {"paths": ["lib/**/*.py"], "reason": "no library changed"}})

    def test_planted_change_of_the_calling_workflow(self):
        change = {"GITHUB_SHA": self.merges["workflow"]}
        self.refused("Every suite applies: .github/workflows/ci.yml calls this check and has changed",
                     SF_NEEDS=results(e2e="skipped"), **change)
        self.assertEqual(self.run_gate("scope", **change)[1]["GITHUB_OUTPUT"], "skip=[]\n")

    def test_change_of_a_file_mode_counts(self):
        change = {"SF_NEEDS": results(e2e="skipped"), "GITHUB_SHA": self.merges["mode"]}
        self.accepted("e2e: not applicable", **change)
        self.refused("e2e: FAIL skipped but applicable", SF_SCOPES={"e2e": {"paths": ["old.py"], "reason": "no"}}, **change)

    def test_planted_path_with_no_rule(self):
        self.refused("Every suite applies: risk-map.json has no rule for main.tf", SF_NEEDS=results(e2e="skipped"),
                     GITHUB_SHA=self.merges["gap"])
        self.refused("e2e: FAIL skipped but applicable", SF_NEEDS=results(e2e="skipped"), GITHUB_SHA=self.merges["broken"])


class CallerWorkflowTests(unittest.TestCase):
    def test_agrees_with_a_yaml_parser_on_the_workflows_here(self):
        files = sorted((ROOT / ".github/workflows").glob("*.yml"))
        self.assertGreater(len(files), 20)
        for file in files:
            with self.subTest(file=file.name):
                text = file.read_text(encoding="utf-8")
                expected = {job: value.get("uses") for job, value in yaml.safe_load(text)["jobs"].items()}
                self.assertEqual(gate.caller_jobs(text), (expected, []))
                self.assertEqual(gate.caller_jobs(text.replace("\n", "\r\n")), (expected, []))

    def test_plain_styles(self):
        text = ("---\n# jobs:\n'on':\n- push\njobs: # all of them\n    a: # first\n        uses: 'x/y/.github/workflows/z.yml@v1' # z\n"
                "\n    b_2:\n        steps:\n        -\n            run: |\n                \tjobs:\n                  c:\n"
                "        name: B\nenv:\n  jobs:\n    d: 1\n")
        self.assertEqual(gate.caller_jobs(text), ({"a": "x/y/.github/workflows/z.yml@v1", "b_2": None}, []))

    def test_planted_styles_that_could_hide_a_job(self):
        job = "    runs-on: x\n"
        for text in (
                "jobs: {a: {runs-on: x}}\n", '"jobs":\n  a:\n' + job, "? jobs\n: a:\n" + job, "%YAML 1.2\n---\njobs:\n  a:\n" + job,
                "jobs: &all\n  a:\n" + job, "jobs:\n  a: &a\n" + job, "jobs:\n  a:\n" + job + "  b: *a\n", "jobs:\n  <<: *a\n",
                'jobs:\n  a:\n' + job + '  "b":\n' + job, "jobs:\n  a: {runs-on: x}\n", "jobs:\n  a:\n" + job + "  a:\n" + job,
                "jobs:\n  a:\n" + job + "jobs:\n  b:\n" + job, "jobs:\n\ta:\n", "jobs:\n  a:\n" + job + " b:\n" + job,
                "jobs:\n  a:\n    uses: >-\n      ./x\n", "jobs:\n  a:\n    \"uses\": ./x\n", "jobs:\n  a:\n    uses: ./x\n    uses: ./y\n",
                "jobs:\n  a:\n    <<: *b\n", "jobs:\r  a:\r    runs-on: x\r", "jobs:\n  a:\n" + job + "#\u2028  b:\n", "jobs:\n", "", "name: x\n"):
            with self.subTest(text=text), self.assertRaisesRegex(gate.Problem, "cannot verify job list"):
                gate.caller_jobs(text)

    def test_exactly_one_job_uses_this_check(self):
        path = gate.WORKFLOW
        good = {"a": None, "b": f"{SOURCE}/{path}@v1"}
        self.assertEqual(gate.aggregate(good, SOURCE, "example/caller"), "b")
        self.assertEqual(gate.aggregate({"b": "./" + path}, SOURCE, SOURCE), "b")
        for jobs, repository in (({"a": None}, SOURCE), ({**good, "c": good["b"]}, SOURCE), ({**good, "c": "./" + path}, SOURCE),
                                 ({"b": "./" + path}, "example/caller"), ({"b": f"other/factory/{path}@v1"}, SOURCE)):
            with self.subTest(jobs=jobs, repository=repository), self.assertRaisesRegex(gate.Problem, "sf-required.yml"):
                gate.aggregate(jobs, SOURCE, repository)


class GlobTests(unittest.TestCase):
    def test_same_cases_as_the_risk_map(self):
        for pattern, path, expected in GLOBS["cases"]:
            with self.subTest(pattern=pattern, path=path):
                self.assertRegex(pattern, gate.GLOB)
                self.assertEqual(gate.matches(pattern, path), expected)
        for pattern in GLOBS["invalid"]:
            with self.subTest(invalid=pattern):
                self.assertIsNone(re.fullmatch(gate.GLOB, pattern))


class WorkflowTests(unittest.TestCase):
    """workflow_policy.py covers ph-* workflows and the merge gate, so the rules of this workflow are here."""

    text = (ROOT / gate.WORKFLOW).read_text(encoding="utf-8")
    data = yaml.load(text, Loader=yaml.BaseLoader)

    def test_rules_of_the_reusable_workflow(self):
        self.assertEqual(set(self.data["on"]), {"workflow_call"})
        self.assertEqual(self.data["permissions"], {})
        self.assertEqual(set(self.data["jobs"]), {"judge"})
        job = self.data["jobs"]["judge"]
        self.assertEqual((job["name"], job["permissions"]), ("sf-required", {"contents": "read"}))
        self.assertLessEqual(set(job), {"name", "runs-on", "timeout-minutes", "permissions", "steps"})
        self.assertNotRegex(self.text, r"secrets|continue-on-error")
        for step in job["steps"]:
            self.assertNotIn("${{", step.get("run", ""))
            self.assertNotIn("if", step)
        sf, caller = [step["with"] for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(sf, {"repository": "${{ steps.self.outputs.repo }}", "ref": "${{ steps.self.outputs.sha }}",
                              "path": "sf", "persist-credentials": "false"})
        self.assertEqual(caller, {"ref": "${{ github.sha }}", "path": "caller", "fetch-depth": "2",
                                  "persist-credentials": "false"})
        self.assertEqual(job["steps"][-1]["run"], "python3 -I sf/gates/required/sf_required.py judge caller")

    def test_opening_step_accepts_only_this_workflow(self):
        good = {"workflow_repository": "example/factory", "workflow_sha": "a" * 40, "workflow_file_path": gate.WORKFLOW,
                "workflow_ref": f"example/factory/{gate.WORKFLOW}@refs/pull/7/merge"}
        for change, status in (({}, 0), ({"workflow_repository": "factory"}, 1), ({"workflow_repository": "../factory"}, 1),
                               ({"workflow_sha": "main"}, 1), ({"workflow_sha": "a" * 40 + "\nrepo=x/y"}, 1),
                               ({"workflow_file_path": ".github/workflows/ci.yml"}, 1), ({"workflow_sha": None}, 1)):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "output"
                output.touch()
                done = subprocess.run(["bash", "-e", "-c", self.data["jobs"]["judge"]["steps"][0]["run"]], check=False,
                                      env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output),
                                           "SF_JOB_CONTEXT": json.dumps({**good, **change})}, capture_output=True)
                self.assertEqual(done.returncode, status)
                self.assertEqual(output.read_text(encoding="ascii"),
                                 "" if status else f"repo=example/factory\nsha={'a' * 40}\n")

    def test_scope_action_and_selftest(self):
        action = yaml.load((ROOT / ".github/actions/sf-scope/action.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        step, = action["runs"]["steps"]
        self.assertEqual(step["env"], {"SF_SCOPES": "${{ inputs.scopes }}"})
        self.assertNotIn("${{", step["run"])
        self.assertEqual(action["outputs"]["skip"]["value"], "${{ steps.scope.outputs.skip }}")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            subprocess.run(["bash", "-e", "-c", step["run"]], check=True, stdout=subprocess.DEVNULL, env={
                "PATH": os.environ["PATH"], "GITHUB_ACTION_PATH": str(ROOT / ".github/actions/sf-scope"),
                "GITHUB_WORKSPACE": directory, "GITHUB_EVENT_NAME": "push", "GITHUB_OUTPUT": str(output),
                "SF_SCOPES": json.dumps(E2E)})
            self.assertEqual(output.read_text(encoding="utf-8"), "skip=[]\n")
        jobs = yaml.safe_load((ROOT / ".github/workflows/sf-required-selftest.yml").read_text(encoding="utf-8"))["jobs"]
        call = jobs["sf-required"]
        self.assertEqual(call["if"], "${{ always() }}")
        self.assertEqual(json.loads(call["with"]["expected"]), call["needs"])
        scope = next(step for step in jobs["scope"]["steps"] if step.get("id") == "scope")
        self.assertEqual(call["with"]["scopes"], scope["with"]["scopes"])
        gate.read_scopes(call["with"]["scopes"])

    def test_imports_only_the_standard_library(self):
        names = set(re.findall(r"^\s*(?:import|from) (\w+)", SCRIPT.read_text(encoding="utf-8"), re.MULTILINE))
        self.assertLessEqual(names, sys.stdlib_module_names)


if __name__ == "__main__":
    unittest.main()
