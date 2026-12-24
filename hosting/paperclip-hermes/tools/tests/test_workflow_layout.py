"""Repository layout: public reusables, gate tools and the instance template (WP6 PR13).

The first two tests are guards (green on the base); test_instance_template_layout is new.
"""

import unittest

from test_sfwf_stdlib import ROOT

PH = ("plan", "deploy", "power", "ops", "host-monitor", "cost-guard", "backup-verify", "restore", "move", "vault-move",
      "teardown", "tailnet-import", "rotate-age", "selftest")
CORE = ("ci.yml", "release.yml", "release-notes-gate.yml", "sf-merge-gate.yml")
CALLERS = ("ph-deploy.yml", "ph-restore.yml", "ph-vault-move.yml", "ph-teardown.yml", "ph-plan.yml", "ph-tailnet-import.yml",
           "ph-move.yml", "ph-rotate-age.yml", "ph-selftest.yml", "ph-host-monitor.yml")
OPS = ("ph-ops.yml", "ph-power.yml", "ph-cost-guard.yml", "ph-backup-verify.yml")


class WorkflowLayoutTests(unittest.TestCase):
    root = ROOT

    def test_public_workflows_live_directly_in_github_workflows(self):
        workflows = self.root / ".github/workflows"
        for name in tuple(f"ph-{n}.yml" for n in PH) + CORE:
            with self.subTest(workflow=name):
                path = workflows / name
                self.assertTrue(path.is_file() and not path.is_symlink(), name)
        self.assertEqual({p.name for p in workflows.glob("ph-*.yml")}, {f"ph-{n}.yml" for n in PH})

    def test_gate_and_approval_tools_exist(self):
        tools = self.root / "hosting/paperclip-hermes/tools"
        for name in ("ref-bump-check.py", "sf-approve.py"):
            with self.subTest(tool=name):
                self.assertTrue((tools / name).is_file(), name)

    def test_instance_template_layout(self):
        template = self.root / "templates/instance"
        files = {p.relative_to(template).as_posix() for p in template.rglob("*") if p.is_file()}
        expected = {"README.md", "AGENTS.md", "config/instance.tfvars.json", "renovate.json", "optional/claude.yml", ".vscode/settings.json"}
        expected |= {f"schemas/{name}.schema.json" for name in ("bootstrap", "host.tfvars", "instance.tfvars", "target")}
        expected |= {".github/workflows/" + name for name in CALLERS}
        self.assertEqual(files, expected)
        for absent in (".github/CODEOWNERS", ".github/workflows/claude.yml") + tuple(".github/workflows/" + o for o in OPS):
            with self.subTest(absent=absent):
                self.assertFalse((template / absent).exists(), absent)


if __name__ == "__main__":
    unittest.main()
