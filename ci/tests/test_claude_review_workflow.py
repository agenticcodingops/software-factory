"""Tests of the scripts inside the Claude review workflow. They need node and jq, and no network."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40
WORKFLOW = ".github/workflows/claude-code-review.yml"
STEPS = {step["name"]: step for step in yaml.safe_load(
    (ROOT / WORKFLOW).read_text(encoding="utf-8"))["jobs"]["claude-review"]["steps"]}
# Stands in for gh: lists the comments of a file, and writes down every other call, which ends with PATCH_EXIT.
GH = """#!/bin/bash
if [[ $2 == --paginate ]]; then exec jq -r "$5" "$COMMENTS"; fi
printf '%s\\n' "$*" >> "$CALLS"
exit "$PATCH_EXIT"
"""


class ReviewTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)

    def run_step(self, name, **env):
        return subprocess.run(["bash", "-c", STEPS[name]["run"]], capture_output=True, text=True, timeout=60, check=False,
                              env={**os.environ, "RUNNER_TEMP": str(self.temp), **env})


class CommentGuardTests(ReviewTestCase):
    def setUp(self):
        super().setUp()
        written = self.run_step("Write the review comment guard")
        self.assertEqual(written.returncode, 0, written.stderr)
        self.summary = "gh pr comment 7 --repo o/r --body-file /ws/.review-summary.md"

    def hook(self, event, tool="Agent", **fields):
        return subprocess.run(["node", self.temp / "review-comment-guard.js", "7", "o/r", "/ws"], capture_output=True, text=True,
                              input=json.dumps({"hook_event_name": event, "tool_name": tool, "tool_use_id": "toolu_1", **fields}),
                              timeout=60, check=False)

    def finish(self, status="completed", **fields):
        self.assertEqual(self.hook("PostToolUse", tool_response={"status": status}, **fields).returncode, 0)

    def shell(self, command):
        return self.hook("PreToolUse", "Bash", tool_input={"command": command})

    def agents(self, count):
        (self.temp / "review-agents.log").write_text("toolu_0\n" * count, encoding="utf-8")

    def test_summary_waits_for_five_finished_agents(self):
        self.assertIn("0 agents have finished", self.shell(self.summary).stderr)
        self.agents(4)
        refused = self.shell(self.summary)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("4 agents have finished", refused.stderr)
        self.finish()
        for command in (self.summary, "gh pr comment 7 --body-file /ws/.review-summary.md",
                        "gh pr comment https://github.com/o/r/pull/7 --body-file /ws/.review-summary.md"):
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).returncode, 0)

    def test_only_a_finished_agent_of_the_main_model_counts(self):
        self.finish(status="async_launched")
        self.finish(agent_id="nested")
        self.finish(tool="Read")
        self.hook("PostToolUse", tool_response="the agent failed")
        self.hook("PreToolUse", tool_input={"prompt": "review"})
        self.assertFalse((self.temp / "review-agents.log").exists())
        self.finish(tool="Task")
        self.assertIn("1 agents have finished", self.shell(self.summary).stderr)

    def test_the_other_rules_do_not_change_after_the_agents(self):
        self.assertEqual(self.shell("gh pr view 7").returncode, 0)
        self.agents(5)
        for command in ("gh pr comment 8 --repo o/r --body-file /ws/.review-summary.md",
                        "gh pr comment 7 --body-file .git/config", self.summary + " --body-file .git/config",
                        self.summary + "; id", "gh pr view 7 --jq env", "rm -f review-agents.log"):
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).returncode, 2)
        write = self.hook("PreToolUse", "Write", tool_input={"file_path": str(self.temp / "review-agents.log")})
        self.assertEqual(write.returncode, 2)

    def test_settings_install_the_guard_for_both_events(self):
        hooks = json.loads(STEPS["Run Claude Code Review"]["with"]["settings"])["hooks"]
        self.assertEqual([hooks[event][0]["matcher"] for event in ("PreToolUse", "PostToolUse")], ["*", "Agent|Task"])
        self.assertEqual(hooks["PreToolUse"][0]["hooks"], hooks["PostToolUse"][0]["hooks"])


class PromptTests(unittest.TestCase):
    def test_an_automated_or_trivial_change_is_no_reason_to_stop(self):
        prompt = STEPS["Run Claude Code Review"]["with"]["prompt"]
        self.assertIn('drop step 1\'s conditions "Claude has already commented on this PR" and '
                      '"The pull request does not need code review"', prompt)
        self.assertIn("If the step 1 agent finds that the pull request is closed or a draft, end the run", prompt)


class FullReviewCheckTests(ReviewTestCase):
    def check(self, log, *bodies, login="claude[bot]", conclusion="success", changed="README.md", patch=0):
        """Run the step and return its exit code, its output and the calls that change something."""
        (self.temp / "bin").mkdir(exist_ok=True)
        (self.temp / "bin/gh").write_text(GH, encoding="utf-8")
        (self.temp / "bin/gh").chmod(0o755)
        comments = [{"id": number, "user": {"type": "Bot", "login": login}, "body": body} for number, body in enumerate(bodies, 1)]
        (self.temp / "comments").write_text(json.dumps(comments), encoding="utf-8")
        (self.temp / "calls").write_text("", encoding="utf-8")
        # The second line is text inside a changed file, not a changed file.
        (self.temp / "review.diff").write_text(f"diff --git a/{changed} b/{changed}\n+diff --git a/{WORKFLOW} b/{WORKFLOW}\n",
                                               encoding="utf-8")
        if log is not None:
            (self.temp / "log").write_text(json.dumps(log), encoding="utf-8")
        done = self.run_step("Check that a full review was posted", PR="7", REPO="o/r", SHA=SHA, CONCLUSION=conclusion,
                             LOG="" if log is None else str(self.temp / "log"), COMMENTS=str(self.temp / "comments"),
                             CALLS=str(self.temp / "calls"), PATCH_EXIT=str(patch), PATH=f"{self.temp / 'bin'}:{os.environ['PATH']}")
        return done.returncode, done.stdout, (self.temp / "calls").read_text(encoding="utf-8")

    @staticmethod
    def log(agents, parent=None, name="Agent"):
        return [{"type": "system", "subtype": "init"}, *(
            {"type": "assistant", "parent_tool_use_id": parent, "message": {"content": [
                {"type": "text", "text": "next"}, {"type": "tool_use", "id": f"toolu_{number}", "name": name}]}}
            for number in range(agents)), {"type": "result"}]

    def test_full_review_passes(self):
        for name in ("Agent", "Task"):
            code, _, calls = self.check(self.log(5, name=name), "hello", f"Reviewed head: {SHA}\r\n\r\nNo issues found.")
            self.assertEqual((code, calls), (0, ""))

    def test_no_summary_for_this_head_fails(self):
        for bodies, login in (((), "claude[bot]"), ((f"Reviewed head: {'b' * 40}",), "claude[bot]"),
                              ((f"Reviewed head: {SHA}",), "other[bot]")):
            with self.subTest(bodies=bodies, login=login):
                code, output, calls = self.check(self.log(7), *bodies, login=login)
                self.assertEqual((code, calls), (1, ""))
                self.assertIn("::error title=No full review::No full review of " + SHA, output)

    def test_summary_without_the_agents_fails_and_is_replaced(self):
        for log in (self.log(0), self.log(4), self.log(7, parent="toolu_9"), self.log(7, name="Read"), None):
            code, _, calls = self.check(log, "hello", f"Reviewed head: {SHA}\n\nNo issues found.")
            self.assertEqual(code, 1)
            self.assertRegex(calls, rf"\Aapi -X PATCH repos/o/r/issues/comments/2 -f body=No full review of {SHA}: .*\n\Z")

    def test_a_false_summary_that_cannot_be_replaced_is_reported(self):
        bodies = [f"Reviewed head: {SHA}\n\nNo issues found."] * 2
        code, output, calls = self.check(self.log(0), *bodies, patch=1)
        self.assertEqual((code, calls.count("PATCH")), (1, 2))
        for number in (1, 2):
            self.assertIn(f"::error title=Delete this comment::Comment {number} is not a review", output)

    def test_action_that_did_not_run_passes_only_if_the_workflow_changed(self):
        code, output, calls = self.check(None, conclusion="", changed=WORKFLOW)
        self.assertEqual((code, calls), (0, ""))
        self.assertIn("::warning title=Not reviewed::No review of " + SHA, output)
        code, output, calls = self.check(None, conclusion="")
        self.assertEqual((code, calls), (1, ""))
        self.assertIn("The action did not run.", output)
        # Git does not quote a space, so this name puts the path of the workflow into the line of another file.
        self.assertEqual(self.check(None, conclusion="", changed=WORKFLOW + " b/x")[0], 1)
        # A review that did run gets no exception.
        self.assertEqual(self.check(self.log(0), changed=WORKFLOW)[0], 1)


if __name__ == "__main__":
    unittest.main()
