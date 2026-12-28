"""Exercise the public gate-result commands with one fixture per invariant."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
FIX = TOOLS / "tests/fixtures/gate-result"
TOOL = TOOLS / "gate-result.py"


def run(*args):
    return subprocess.run([sys.executable, str(TOOL), *args], text=True, capture_output=True)


def check(path):
    return run("check", "--expect-sha", "a" * 40, "--expect-repo", "example/project", path)


class ContractTests(unittest.TestCase):
    def test_round_trip(self):
        data = json.loads((FIX / "pass.json").read_text())
        del data["verdict"], data["reasons"]
        with TemporaryDirectory() as tmp:
            source, target = Path(tmp) / "input", Path(tmp) / "output"
            source.write_text(json.dumps(data))
            written = run("write", "--input", source, target)
            self.assertEqual(written.returncode, 0, written.stderr)
            self.assertEqual(check(target).returncode, 0)
            data["checks_outcome"] = "failure"
            source.write_text(json.dumps(data))
            self.assertEqual(run("write", "--input", source, target).returncode, 1)
            self.assertIn("required checks: failure", check(target).stderr)

    def test_tamper(self):
        result = check(FIX / "tamper.json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("computed verdict", result.stderr)

    def test_workflow(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
        steps = jobs["checks"]["steps"]
        writer, upload = steps[-2:]
        self.assertEqual(writer["run"], "bash ci/check.sh --gate-result")
        head = "${{ github.event.pull_request.head.sha || github.sha }}"
        self.assertEqual(writer["env"]["GATE_HEAD"], head)
        self.assertEqual(upload["with"]["name"], "gate-result-" + head)
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[a-f0-9]{40}$")
        for step in (writer, upload):
            self.assertEqual(step["if"], "${{ always() }}")
            self.assertNotIn("continue-on-error", step)
        self.assertEqual(upload["with"]["if-no-files-found"], "error")


def negative(case):
    def test(self):
        data = json.loads((FIX / "pass.json").read_text())
        for key, value in case["changes"].items():
            if key == "suite":
                data["suites"][0].update(value)
            else:
                data[key] = value
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result"
            path.write_text(json.dumps(data))
            result = check(path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(case["message"], result.stderr)
    return test


for name, case in json.loads((FIX / "cases.json").read_text()).items():
    setattr(ContractTests, "test_reject_" + name, negative(case))
