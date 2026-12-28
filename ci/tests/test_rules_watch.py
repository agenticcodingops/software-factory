"""The watch on the rules for main and the v* tags: the comparison, the alert, the workflow and the commands in the guide."""

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import patch
import urllib.error

import yaml

try:
    from ci import rules_watch
except ImportError:  # Code before this tool: each test then fails in its own body.
    rules_watch = None

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "/repos/example-org/example"
MAIN, LIST, TAG = (REPOSITORY + path for path in ("/rules/branches/main", "/rulesets", "/rulesets/7"))
STATUS = {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "checks", "integration_id": 15368}]}}
# The shape of the answers of GitHub, with only the fields that matter.
LIVE = {
    MAIN: [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "pull_request", "parameters": {}}, STATUS],
    LIST: [{"id": 5, "target": "branch", "enforcement": "active"}, {"id": 7, "target": "tag", "enforcement": "active"}],
    TAG: {"id": 7, "target": "tag", "enforcement": "active", "rules": [{"type": "update"}, {"type": "deletion"}],
          "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}}},
}
REFUSED = [urllib.error.HTTPError("https://api.invalid", status, "Refused", {}, None) for status in (401, 403, 404, 500)]
REFUSED += [urllib.error.URLError("no route"), TimeoutError("timed out"), json.JSONDecodeError("Expecting value", "<html>", 0)]


def github(answers):
    """The read function: it gives page 1 of a list, then nothing. An exception as an answer is raised."""
    def read(path):
        path, _, query = path.partition("?")
        answer = answers[path]
        if isinstance(answer, Exception):
            raise answer
        page = int(re.search(r"\bpage=(\d+)$", query)[1]) if query else 1
        return answer[100 * (page - 1):100 * page] if isinstance(answer, list) else answer
    return read


def compare(**changes):
    answers = {**copy.deepcopy(LIVE), **{{"main": MAIN, "rulesets": LIST, "tag": TAG}[name]: value for name, value in changes.items()}}
    return rules_watch.compare(github(answers), REPOSITORY)


def tag(**changes):
    return {**copy.deepcopy(LIVE[TAG]), **changes}


def section(heading):
    """The text of a section of docs/ci.md, up to the next heading."""
    return (ROOT / "docs/ci.md").read_text(encoding="utf-8").split(f"\n### {heading}\n", 1)[1].split("\n### ", 1)[0]


def payload(heading):
    """The ruleset that the command in this section creates."""
    return json.loads(re.search(r"--method POST .*<<'JSON'\n(.*?)\nJSON\n", section(heading), re.DOTALL)[1])


class CompareTests(unittest.TestCase):
    def assertMissing(self, result, *parts):
        missing, unreadable = result
        self.assertEqual(unreadable, [])
        self.assertEqual(len(missing), len(parts), missing)
        for text, part in zip(missing, parts):
            self.assertIn(part, text)

    def test_the_expected_rules_give_no_problem(self):
        self.assertEqual(compare(), ([], []))

    def test_each_missing_rule_is_named(self):
        for index, part in enumerate(("can be deleted (rule `deletion`)", "can be force-pushed", "does not require a pull request",
                                      "does not require the status `checks`")):
            with self.subTest(part):
                self.assertMissing(compare(main=LIVE[MAIN][:index] + LIVE[MAIN][index + 1:]), part)
        self.assertMissing(compare(tag=tag(rules=[{"type": "deletion"}])), "`v*` tag can be moved")
        self.assertMissing(compare(tag=tag(rules=[{"type": "update"}])), "`v*` tag can be deleted")
        # Without any ruleset, GitHub answers with empty lists.
        self.assertEqual([len(part) for part in compare(main=[], rulesets=[])], [6, 0])

    def test_the_status_must_come_from_github_actions(self):
        def required(*statuses):
            return [*LIVE[MAIN][:3], {"type": "required_status_checks", "parameters": {"required_status_checks": list(statuses)}}]

        good, other = STATUS["parameters"]["required_status_checks"][0], {"context": "checks", "integration_id": 1}
        for status in (other, {"context": "checks"}, {"context": "checks", "integration_id": None}):
            with self.subTest(status=status):
                self.assertMissing(compare(main=required(status)), "not from GitHub Actions (app 15368)")
        self.assertMissing(compare(main=required({"context": "lint", "integration_id": 15368})), "does not require the status `checks`")
        # Both must pass then, so the right one is enough.
        for statuses in ((good, other), (other, good)):
            self.assertEqual(compare(main=required(*statuses)), ([], []))

    def test_only_an_active_ruleset_for_all_v_tags_counts(self):
        both = ("can be moved", "can be deleted")
        for change in ({"enforcement": "disabled"}, {"enforcement": "evaluate"},
                       {"conditions": {"ref_name": {"include": ["refs/tags/v1*"], "exclude": []}}},
                       {"conditions": {"ref_name": {"include": [], "exclude": []}}},
                       {"conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": ["refs/tags/v0*"]}}}):
            with self.subTest(change=change):
                self.assertMissing(compare(tag=tag(**change)), *both)
        self.assertMissing(compare(rulesets=[{"id": 7, "target": "branch"}]), *both)
        self.assertEqual(compare(tag=tag(conditions={"ref_name": {"include": ["~ALL"], "exclude": []}})), ([], []))

    def test_two_rulesets_can_share_the_rules(self):
        answers = {**LIVE, LIST: [{"id": 7, "target": "tag"}, {"id": 8, "target": "tag"}],
                   TAG: tag(rules=[{"type": "update"}]), REPOSITORY + "/rulesets/8": tag(rules=[{"type": "deletion"}])}
        self.assertEqual(rules_watch.compare(github(answers), REPOSITORY), ([], []))

    def test_all_pages_are_read(self):
        self.assertEqual(compare(main=[{"type": "creation"}] * 100 + LIVE[MAIN]), ([], []))
        self.assertEqual(compare(rulesets=[{"id": 5, "target": "branch"}] * 100 + LIVE[LIST]), ([], []))
        missing, unreadable = rules_watch.compare(lambda path: [{"type": "creation", "target": "push"}] * 100, REPOSITORY)
        self.assertEqual((missing, len(unreadable)), ([], 2))

    def test_an_unusable_answer_is_neither_fine_nor_a_missing_rule(self):
        shapes = [None, {}, "", {"message": "Not Found"}, [None], [{}], ["deletion"]]
        cases = {"main": [*REFUSED, *shapes, [*LIVE[MAIN], {"type": "required_status_checks"}],
                          [*LIVE[MAIN], {"type": "required_status_checks", "parameters": {"required_status_checks": None}}]],
                 "rulesets": [*REFUSED, *shapes, [{"target": "tag"}], [{"id": "7/../5", "target": "tag"}]],
                 "tag": [*REFUSED, *shapes, tag(rules=None), tag(rules=[{}]), tag(conditions=None),
                         {key: value for key, value in tag().items() if key != "enforcement"}]}
        for name, answers in cases.items():
            for answer in answers:
                with self.subTest(name, answer=answer):
                    missing, unreadable = compare(**{name: answer})
                    self.assertEqual(missing, [])
                    self.assertEqual(len(unreadable), 1)
                    self.assertIn("for `main`" if name == "main" else "for `v*` tags", unreadable[0])

    def test_an_unreadable_part_does_not_hide_a_missing_rule(self):
        missing, unreadable = compare(main=REFUSED[1], rulesets=[])
        self.assertEqual((len(missing), len(unreadable)), (2, 1))
        self.assertIn("HTTP Error 403", unreadable[0])


class AlertTests(unittest.TestCase):
    ENVIRONMENT = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "example-org/example", "GITHUB_RUN_ID": "7"}
    MARKER = "<!-- sf-alert kind=repository-rules target=all key=weekly -->\n"

    def run_main(self, issues=(), **changes):
        """Return the exit status, the output and the writes of a run."""
        answers = {**LIVE, **{{"main": MAIN, "rulesets": LIST, "tag": TAG}[name]: value for name, value in changes.items()}}
        writes, read = [], github(answers)

        def request(path, method="GET", body=None):
            if method != "GET":
                writes.append((method, path, body))
                return None
            if "/issues?" in path:
                return [{"number": number, "user": {"login": "github-actions[bot]"}, "body": self.MARKER} for number in issues]
            return read(path)

        with (patch.dict(os.environ, self.ENVIRONMENT), patch.object(rules_watch.context, "github", side_effect=request),
              contextlib.redirect_stdout(io.StringIO()) as output):
            return rules_watch.main(), output.getvalue(), writes

    def test_a_problem_opens_or_updates_one_issue_and_fails_the_run(self):
        cases = {"missing": ({"rulesets": []}, "is not active", 'docs/ci.md, "Block moving and deleting release tags"'),
                 "unreadable": ({"rulesets": REFUSED[1]}, "could not be read", "HTTP Error 403"),
                 "both": ({"rulesets": REFUSED[1], "main": []}, "is not active", "HTTP Error 403")}
        for name, (changes, title, part) in cases.items():
            for issues in ((), (3,)):
                with self.subTest(name, issues=issues):
                    status, output, writes = self.run_main(issues, **changes)
                    self.assertEqual(status, 1)
                    (method, path, body), = writes
                    self.assertEqual((method, path), ("PATCH", REPOSITORY + "/issues/3") if issues else ("POST", REPOSITORY + "/issues"))
                    self.assertEqual((body["state"], body["labels"]), ("open", ["ops-alert"]))
                    self.assertTrue(body["body"].startswith(self.MARKER))
                    self.assertIn(title, body["title"])
                    self.assertEqual("These rules are missing" in body["body"], name != "unreadable")
                    self.assertEqual("could not be read" in body["body"], name != "missing")
                    self.assertIn("https://github.com/example-org/example/actions/runs/7", body["body"])
                    for text in (output, body["body"]):
                        self.assertIn(part, text)
                        self.assertIn("cannot see who may bypass a rule", text)

    def test_only_a_complete_good_answer_closes_the_issue(self):
        status, output, writes = self.run_main((3,))
        self.assertEqual(status, 0)
        (method, path, body), = writes
        self.assertEqual((method, path, body["state"]), ("PATCH", REPOSITORY + "/issues/3", "closed"))
        for text in (output, body["body"]):
            self.assertIn("All expected rules", text)
            self.assertIn("cannot see who may bypass a rule", text)
        self.assertEqual(self.run_main()[::2], (0, []))

    def test_the_script_starts_without_the_repository_on_the_path(self):
        # An unknown host: the rules are unreadable, and then the alert fails too. Nothing is sent.
        result = subprocess.run([sys.executable, "-I", str(ROOT / "ci/rules_watch.py")], capture_output=True, text=True, check=False,
                                env={**self.ENVIRONMENT, "GITHUB_TOKEN": "unused", "GITHUB_API_URL": "http://api.invalid"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("The rules of this repository could not be read", result.stdout)
        self.assertIn("URLError", result.stderr)


class GuideTests(unittest.TestCase):
    def test_the_commands_in_the_guide_create_the_rules_that_the_job_expects(self):
        checks = payload("Require green checks before a merge")
        self.assertEqual(compare(main=[*LIVE[MAIN][:3], *checks["rules"]]), ([], []))
        tags = payload("Block moving and deleting release tags")
        self.assertEqual(compare(rulesets=[{"id": 7, "target": tags["target"]}], tag=tags), ([], []))
        # Release Please must still be able to create a tag, and nobody may bypass the rule.
        self.assertEqual({rule["type"] for rule in tags["rules"]}, {"update", "deletion"})
        self.assertEqual(tags["bypass_actors"], [])

    def test_the_alert_names_sections_that_exist(self):
        texts = [*rules_watch.compare(github({MAIN: [], LIST: []}), REPOSITORY)[0], rules_watch.NOT_SEEN, rules_watch.report([], ["x"])[1]]
        named = set(re.findall(r'docs/ci\.md, "([^"]+)"', " ".join(texts)))
        self.assertEqual(named, {"Require green checks before a merge", "Block moving and deleting release tags", "Watch the rules"})
        for heading in named:
            self.assertTrue(section(heading).strip())


class WorkflowTests(unittest.TestCase):
    def test_it_runs_weekly_only_here_and_may_write_only_issues(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/rules-watch.yml").read_text(encoding="utf-8"))
        # YAML 1.1 reads the key "on" as true. No pull request or push runs it.
        self.assertEqual(set(workflow[True]), {"schedule", "workflow_dispatch"})
        self.assertRegex(workflow[True]["schedule"][0]["cron"], r"^\d+ \d+ \* \* \d$")
        self.assertEqual(workflow["permissions"], {})
        job, = workflow["jobs"].values()
        self.assertEqual(job["if"], "github.repository == 'agenticcodingops/software-factory' && github.ref == 'refs/heads/main'")
        self.assertEqual(job["permissions"], {"contents": "read", "issues": "write"})
        self.assertFalse([step for step in job["steps"] if "continue-on-error" in step])
        self.assertEqual(job["steps"][-1]["env"], {"GITHUB_TOKEN": "${{ github.token }}"})
        self.assertEqual(job["steps"][-1]["run"], "python3 -I ci/rules_watch.py")


if __name__ == "__main__":
    unittest.main()
