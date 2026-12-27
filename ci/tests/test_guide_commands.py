"""The commands of our own scripts in the operator pages must exist in the --help of the script."""

import functools
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
PH = ROOT / "hosting/paperclip-hermes"
# The name in the pages, the script, and if each subcommand has its own --help.
SCRIPTS = {
    "$B": ("bootstrap/bootstrap.py", False), "sf-bootstrap.sh": ("bootstrap/bootstrap.py", False),
    "$K": ("bootstrap/key-file.py", False), "sfctl": ("kit/kit-control.py", True),
    "sf-handoff.py": ("tools/sf-handoff.py", True), "alert-app.py": ("tools/alert-app.py", False),
    "policy-lint.py": ("tools/policy-lint.py", False),
}
COMMAND = re.compile(rf"(?<![\w-])({'|'.join(map(re.escape, SCRIPTS))})[\"']? +([^`|;&\n]+)")


@functools.cache
def known(*command):
    """The commands and the options that --help lists."""
    result = subprocess.run([sys.executable, PH / command[0], *command[1:], "--help"],
                            capture_output=True, text=True, timeout=60)
    if result.returncode:
        return set(), set()
    choices = re.search(r"^  \{([^}]*)\}", result.stdout, re.M)
    return set(choices[1].split(",")) if choices else set(), set(re.findall(r"(?<![\w-])--[a-z0-9-]+", result.stdout))


def check(text):
    """The number of commands in a page, and the ones with a subcommand or an option that --help does not have."""
    commands, wrong = COMMAND.findall(re.sub(r"\\\n\s*", "", text)), []
    for name, arguments in commands:
        script, own_help = SCRIPTS[name]
        words = arguments.replace('"', "").split()
        subcommand = [words[0]] if known(script)[0] and re.match(r"\w", words[0]) else []
        options = set(re.findall(r"(?<!\S)--[a-z0-9-]+", arguments))
        if not (set(subcommand) <= known(script)[0] and options <= known(script, *subcommand if own_help else ())[1]):
            wrong.append(f"{name} {arguments}")
    return len(commands), wrong


class GuideCommandTests(unittest.TestCase):
    def test_the_commands_in_the_operator_pages_exist(self):
        for bad in ('"$B" trsut --apply', '"$B" trust \\\n  --aply', "`sudo sfctl health --stdin`", "sfctl secrets set x", '"$B" mode --apply',
                    "sfctl health2", "sfctl fetch-staged --sha257 x"):
            self.assertEqual(len(check(bad)[1]), 1, bad)
        total = 0
        for page in sorted((ROOT / "docs/operator").glob("*.md")):
            count, wrong = check(page.read_text(encoding="utf-8"))
            total += count
            self.assertEqual(wrong, [], page.name)
        self.assertGreater(total, 80)


if __name__ == "__main__":
    unittest.main()
