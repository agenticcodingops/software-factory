"""Tests of two workflows that a stranger can reach: the secret scan and the Claude workflow. They need git and gitleaks."""
import os
from pathlib import Path
import re
import string
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"


def workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


class SecretScanTests(unittest.TestCase):
    """The script that scans the commits of a pull request, on a temporary repository."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        self.repo.mkdir()
        steps = {step["name"]: step for step in workflow("gitleaks.yml")["jobs"]["gitleaks"]["steps"]}
        self.script = steps["Scan the PR commit range"]["run"]
        self.git("init", "-q")
        self.base = self.commit({"README.md": "A project.\n"})
        # Made here, so that no scanner finds a token in this file.
        self.secret = "ghp_" + (string.ascii_letters + string.digits)[7:43]

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", "-c", "commit.gpgsign=false", *args],
                              cwd=self.repo, capture_output=True, text=True, timeout=60, check=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            (self.repo / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def scan(self, head):
        result = subprocess.run(["bash", "-c", self.script], cwd=self.repo, capture_output=True, text=True, timeout=60, check=False,
                                env={**os.environ, "RUNNER_TEMP": str(self.repo.parent), "BASE_SHA": self.base, "HEAD_SHA": head,
                                     "GH_TOKEN": "unused"})
        self.assertNotIn(self.secret, result.stdout + result.stderr)
        return result

    def test_a_clean_change_passes(self):
        result = self.scan(self.commit({"app.py": "print('hello')\n"}))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_secret_is_found_also_when_a_later_commit_removes_it(self):
        self.commit({"app.py": f"token = '{self.secret}'\n"})
        result = self.scan(self.commit({"app.py": "token = ''\n"}))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("leaks found: 1", result.stderr)

    def test_a_pull_request_cannot_allow_its_own_secret(self):
        allow = "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''.*''']\n"
        line = f"token = '{self.secret}'"
        for name, files in {
            "configuration": {"app.py": line + "\n", ".gitleaks.toml": allow, "gitleaks.toml": allow},
            "comment": {"app.py": line + "  # gitleaks:allow\n"},
            "attributes": {"app.py": line + "\n", ".gitattributes": "app.py binary\n"},
        }.items():
            with self.subTest(name):
                self.git("checkout", "-q", "--force", "--detach", self.base)
                result = self.scan(self.commit(files))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("leaks found: 1", result.stderr)


class ClaudeWorkflowTests(unittest.TestCase):
    def test_only_the_named_accounts_start_it_and_only_on_what_they_opened(self):
        """Compares the text of the condition. GitHub evaluates it."""
        (job,) = workflow("claude.yml")["jobs"].values()
        condition = " ".join(job["if"].split())
        accounts = """contains(fromJSON('["vibecoddingops","agenticcodingops-orchestrator"]'), """
        required = (accounts + "github.actor) && " + accounts
                    + "github.event.issue.user.login || github.event.pull_request.user.login) && (")
        self.assertTrue(condition.startswith(required), condition)
        # The rest is one group in brackets, so none of its "or" can go around the two lists.
        rest, depth = condition[len(required) - 1:], 0
        for index, character in enumerate(re.sub(r"'[^']*'", lambda text: "x" * len(text[0]), rest)):
            depth += {"(": 1, ")": -1}.get(character, 0)
            if not depth:
                break
        self.assertEqual(index, len(rest) - 1)


if __name__ == "__main__":
    unittest.main()
