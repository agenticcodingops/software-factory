"""Test of the condition that keeps strangers from starting the Claude workflow."""
from pathlib import Path
import re
import unittest

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/claude.yml"


class ClaudeWorkflowTests(unittest.TestCase):
    def test_only_the_named_accounts_start_it_and_only_on_what_they_opened(self):
        """Compares the text of the condition. GitHub evaluates it."""
        (job,) = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"].values()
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
