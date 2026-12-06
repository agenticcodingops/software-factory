"""The only lint exceptions are the existing artipacked entry and scoped E1/E2."""

from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from test_sfwf_stdlib import ROOT
from test_workflow_policy import FRAGMENT, model, render


class LintExceptionTests(unittest.TestCase):
    def test_exact_exceptions(self):
        data = yaml.safe_load((ROOT / ".github/actionlint.yaml").read_text())
        self.assertEqual(data, {"paths": {".github/workflows/ph-*.yml": {"ignore": ['unexpected key "queue" for "concurrency"']}}})
        self.assertEqual(yaml.safe_load((ROOT / "zizmor.yml").read_text()), {"rules": {"artipacked": {"ignore": ["claude.yml:41"]}, "dangerous-triggers": {"ignore": ["release-notes-gate.yml:3"]}}})
    def test_e2_targets_the_pull_request_target_key(self):
        path = ROOT / ".github/workflows/release-notes-gate.yml"
        lines = path.read_text().splitlines()
        self.assertEqual(lines[4].strip(), "pull_request_target:")
        self.assertIn(lines[2].strip(), ("on:", "pull_request_target:"))
        # YAML 1.1 treats on as a bool; BaseLoader preserves workflow keys as text.
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow["on"], {"pull_request_target": {
            "branches": ["main"], "types": ["opened", "synchronize", "reopened", "ready_for_review", "edited"]}})
        config = (ROOT / "zizmor.yml").read_text().splitlines()
        index = config.index("      - release-notes-gate.yml:3")
        comments = []
        for line in reversed(config[:index]):
            if not line.strip().startswith("#"):
                break
            comments.append(line.strip())
        self.assertTrue(any(line.startswith("# E2:") for line in comments))

    def test_no_inline_lint_ignores_in_any_workflow(self):
        paths = list((ROOT / ".github/workflows").glob("*.yml")) + list((ROOT / "templates").glob("**/.github/workflows/*.yml"))
        for path in paths:
            with self.subTest(path=path):
                self.assertNotRegex(path.read_text(), r"(?:actionlint|zizmor):\s*ignore")

    def test_actionlint_still_rejects_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".github/workflows").mkdir(parents=True)
            path = root / ".github/workflows/ph-fixture.yml"
            # Minimal host fixture isolates parser compatibility from static policy.
            text = """on:
  workflow_call:
permissions: {}
jobs:
  host:
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    permissions:
      contents: read
    concurrency:
      group: sf-host-fixture
      cancel-in-progress: false
      queue: max
    steps:
""" + "".join("    " + line if line.strip("\n") else line for line in FRAGMENT[:FRAGMENT.rfind("  - run:")].splitlines(keepends=True))
            path.write_text(text)
            raw = subprocess.run(["actionlint", "-oneline", str(path)], cwd=root, capture_output=True, text=True)
            self.assertEqual(raw.returncode, 1)
            self.assertIn('unexpected key "queue"', raw.stdout)
            self.assertEqual(len(raw.stdout.splitlines()), 1, raw.stdout)
            scoped = subprocess.run(["actionlint", "-oneline", "-config-file", str(ROOT / ".github/actionlint.yaml"), str(path)], cwd=root, capture_output=True, text=True)
            self.assertEqual(scoped.returncode, 0, scoped.stdout + scoped.stderr)
            other = path.with_name("other.yml")
            other.write_text(text)
            raw = subprocess.run(["actionlint", "-oneline", "-config-file", str(ROOT / ".github/actionlint.yaml"), str(other)], cwd=root, capture_output=True, text=True)
            self.assertEqual(raw.returncode, 1, raw.stdout)
