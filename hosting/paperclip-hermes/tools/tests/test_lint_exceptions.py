"""The only lint exceptions are the existing artipacked entry and scoped E1."""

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
        self.assertEqual(yaml.safe_load((ROOT / "zizmor.yml").read_text()), {"rules": {"artipacked": {"ignore": ["claude.yml:41"]}}})
        for path in list((ROOT / ".github/workflows").glob("ph-*.yml")) + list((ROOT / ".github/workflows").glob("sf-merge-gate.yml")) + list((ROOT / "templates").glob("**/.github/workflows/*.yml")):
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
