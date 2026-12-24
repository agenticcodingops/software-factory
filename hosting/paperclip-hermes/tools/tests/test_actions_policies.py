"""Every pull_request_target workflow has a committed Actions policy, and every policy names such a workflow."""

import fnmatch
import json
from pathlib import Path
import tempfile
import unittest

import yaml

from test_sfwf_stdlib import ROOT

EVENT = "pull_request_target"
POLICIES = "hosting/paperclip-hermes/actions-policies"
WORKFLOWS = ".github/workflows/"


def mismatches(root):
    """Workflow paths that use the event without a policy, or that a policy lists without a workflow using it."""
    declared = set()
    for pattern in (WORKFLOWS + "*.y*ml", "templates/**/" + WORKFLOWS + "*.y*ml"):
        for path in root.glob(pattern):
            # YAML 1.1 reads the key "on" as a boolean; BaseLoader keeps it as text.
            triggers = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["on"]
            if EVENT in ([triggers] if isinstance(triggers, str) else triggers):
                declared.add(path.relative_to(root).as_posix())
    allowed = set()
    for path in (root / POLICIES).glob("*.json"):
        policy = json.loads(path.read_text(encoding="utf-8"))
        if policy["enforcement"] == "active" and policy["rules"] == [
                {"type": "restrict_action_events", "parameters": {"allowed_events": [EVENT]}}]:
            covered = policy["conditions"]["workflow_path"]
            allowed.update(name for name in covered["include"]
                           if not any(fnmatch.fnmatchcase(name, pattern) for pattern in covered["exclude"]))
    # The policies apply to this repository only, so they never cover a workflow under templates/.
    allowed = {path for path in allowed if path.startswith(WORKFLOWS)}
    return sorted(declared ^ allowed)


class ActionsPolicyTests(unittest.TestCase):
    def test_policies_and_workflows_agree(self):
        self.assertEqual(mismatches(ROOT), [])
        # An empty comparison would prove nothing.
        self.assertTrue(list((ROOT / POLICIES).glob("*.json")))

    def test_planted_mismatches_are_reported(self):
        gate = WORKFLOWS + "release-notes-gate.yml"
        committed = {gate: (ROOT / gate).read_text(encoding="utf-8"),
                     **{p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in (ROOT / POLICIES).glob("*.json")}}
        policy = next(name for name in committed if name.endswith(".json"))
        other, template = WORKFLOWS + "other.yml", "templates/instance/" + WORKFLOWS + "other.yml"
        cases = {
            "agreement": ({}, []),
            "trigger as a string": ({other: "on: pull_request_target\n"}, [other]),
            "trigger in a list": ({other: "on: [push, pull_request_target]\n"}, [other]),
            "trigger as a map": ({other: "on:\n  pull_request_target:\n    branches: [main]\n"}, [other]),
            "another event": ({other: "on: pull_request\n"}, []),
            "a template workflow": ({template: "on: pull_request_target\n"}, [template]),
            "a template with a covered name": ({"templates/instance/" + gate: committed[gate]}, ["templates/instance/" + gate]),
            "no policy": ({policy: None}, [gate]),
            "a disabled policy": ({policy: committed[policy].replace('"active"', '"disabled"')}, [gate]),
            "a policy for another event": ({policy: committed[policy].replace(EVENT, "push")}, [gate]),
            "a policy that excludes the gate again": ({policy: committed[policy].replace('"exclude": []', '"exclude": ["*/release-*.yml"]')}, [gate]),
            "a missing workflow": ({gate: None}, [gate]),
        }
        for label, (changes, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name, text in {**committed, **changes}.items():
                    if text is not None:
                        (root / name).parent.mkdir(parents=True, exist_ok=True)
                        (root / name).write_text(text, encoding="utf-8")
                self.assertEqual(mismatches(root), expected)


if __name__ == "__main__":
    unittest.main()
