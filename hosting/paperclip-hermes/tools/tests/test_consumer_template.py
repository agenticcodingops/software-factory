"""Check what the consumer installs, including the check-run name seen by the ruleset."""

import copy
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
TEMPLATE = ROOT / "templates/consumer"
WORKFLOW = TEMPLATE / "github/workflows/sf-ci.yml"
TOKEN = re.compile(r"(?<!\$){{([^{}]+)}}")
SHA = "a" * 40
VALUES = {
    "DEFAULT_BRANCH": "main", "CHECKOUT_SHA": SHA, "SF_RELEASE_SHA": SHA, "ACS_RELEASE_SHA": SHA,
    "CHECKOUT_VERSION": "v7.0.1", "SF_RELEASE_VERSION": "v1.0.0", "ACS_RELEASE_VERSION": "v3.1.7",
    "TEST_COMMAND": "bash ci/test.sh", "REPORT_FORMAT": "junit", "REPORT_PATH": "reports/unit.xml",
    "TERRAFORM_DIRECTORY": "infra", "CLOUD_PROVIDER": "aws",
}


def render(text):
    return TOKEN.sub(lambda match: VALUES[match[1]], text)


def load(text):
    return yaml.load(text, Loader=yaml.BaseLoader)


class ConsumerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(TOOLS))
        cls.addClassCleanup(sys.path.remove, str(TOOLS))
        cls.policy = runpy.run_path(str(TOOLS / "check-workflows.py"))
        cls.ruleset = json.loads((TEMPLATE / "ruleset.json").read_text())
        cls.source = render(WORKFLOW.read_text())

    def verify(self, source, ruleset):
        data = load(source)
        for ref in self.policy["references"](yaml.compose(source, Loader=yaml.BaseLoader), True):
            self.assertRegex(ref.value, self.policy["PIN"], "mutable reference")
            self.assertRegex(source.splitlines()[ref.start_mark.line], self.policy["VERSION"])
        self.assertEqual(set(data["on"]), {"push", "pull_request", "merge_group"})
        for event in data["on"].values():
            self.assertFalse({"paths", "paths-ignore"}.intersection(event), "path filter")
        jobs = data["jobs"]
        for name, job in jobs.items():
            permissions = {"contents": "read"}
            if name in ("app", "iac"):
                permissions.update({"actions": "read", "security-events": "write"})
            if name == "iac":
                permissions["pull-requests"] = "write"
            self.assertEqual(job["permissions"], permissions)
            for step in job.get("steps", []):
                if "uses" in step:
                    self.assertEqual(step["with"]["persist-credentials"], "false")
        aggregate = jobs["sf-required"]
        self.assertEqual(set(aggregate["needs"]), jobs.keys() - {"sf-required"}, "incomplete needs")
        self.assertEqual(set(json.loads(aggregate["with"]["expected"])), set(aggregate["needs"]))
        self.assertEqual(aggregate.get("if"), "${{ always() }}", "aggregate can skip")
        self.assertEqual(aggregate["with"]["needs"], "${{ toJSON(needs) }}")
        called = aggregate["uses"].split("@")[0].split("/")[-1]
        judge = load((ROOT / ".github/workflows" / called).read_text())["jobs"]["judge"]
        context = aggregate.get("name", "sf-required") + " / " + judge["name"]
        statuses = [s for rule in ruleset["rules"] if rule["type"] == "required_status_checks"
                    for s in rule["parameters"]["required_status_checks"]]
        self.assertEqual(statuses, [{"context": context, "integration_id": 15368}], "required status drift")

    def test_profiles(self):
        for profile in ("none", "iac", "app", "both"):
            with self.subTest(profile=profile):
                source = subprocess.check_output([sys.executable, TEMPLATE / "select_scanners.py", profile], text=True)
                source = render(source)
                jobs = load(source)["jobs"]
                self.assertEqual("iac" in jobs, profile in ("both", "iac"))
                self.assertEqual("app" in jobs, profile in ("both", "app"))
                if "app" in jobs:
                    self.assertEqual(jobs["app"]["needs"], ["risk", "iac"] if profile == "both" else "risk")
                self.verify(source, self.ruleset)

    def test_planted_defects(self):
        defects = [
            (self.source.replace("@" + SHA, "@v1", 1), "mutable reference"),
            (self.source.replace('needs: ["risk", ', 'needs: [', 1), "incomplete needs"),
            (self.source.replace("    if: ${{ always() }}\n", ""), "aggregate can skip"),
            (self.source.replace("  pull_request:", "  pull_request:\n    paths: [docs/**]"), "path filter"),
        ]
        for source, reason in defects:
            with self.subTest(reason=reason), self.assertRaisesRegex(AssertionError, reason):
                self.verify(source, self.ruleset)
        extra = copy.deepcopy(self.ruleset)
        status = next(rule for rule in extra["rules"] if rule["type"] == "required_status_checks")
        status["parameters"]["required_status_checks"].append({"context": "second"})
        with self.assertRaisesRegex(AssertionError, "required status drift"):
            self.verify(self.source, extra)

    def test_placeholders(self):
        documented = set(TOKEN.findall((TEMPLATE / "README.md").read_text()))
        self.assertEqual(documented, VALUES.keys())
        used = set()
        for file in TEMPLATE.rglob("*"):
            if file.is_file() and file.suffix in (".md", ".yml", ".json") and file.name != "README.md":
                text = file.read_text()
                used.update(TOKEN.findall(text))
                self.assertIsNone(TOKEN.search(render(text)))
        self.assertEqual(used, documented)
        config = json.loads(render((TEMPLATE / "test-suites.json").read_text()))
        self.assertEqual(config["suites"][0]["reports"], ["reports/unit.xml"])

    def test_script_jobs(self):
        jobs = load(self.source)["jobs"]
        classify = jobs["risk"]["steps"][-1]
        count = jobs["tests"]["steps"][-1]
        for job in ("risk", "tests"):
            checkout, = [step["with"] for step in jobs[job]["steps"]
                         if step.get("with", {}).get("repository") == "agenticcodingops/software-factory"]
            self.assertEqual((checkout["path"], checkout["ref"]), ("factory", SHA))
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            (work / "factory").symlink_to(ROOT, target_is_directory=True)
            consumer = work / "consumer"
            consumer.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=consumer, check=True)
            shutil.copy(TEMPLATE / "risk-maps/api.json", consumer / "risk-map.json")

            def commit():
                subprocess.run(["git", "add", "."], cwd=consumer, check=True)
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test",
                                "commit", "-qm", "fixture"], cwd=consumer, check=True)
                return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=consumer, text=True).strip()

            base = commit()
            (consumer / "new-path").touch()
            head = commit()
            output = work / "output"
            env = dict(os.environ, BASE=base, HEAD=head, GITHUB_EVENT_NAME="pull_request", RUNNER_TEMP=folder,
                       GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(work / "summary"))
            subprocess.run(["bash", "-ec", classify["run"]], cwd=work / classify["working-directory"],
                           env=env, check=True)
            self.assertEqual(output.read_text().splitlines(), [f"base={base}", f"head={head}", "tier=T3"])

            policy = work / "policy/ci"
            policy.mkdir(parents=True)
            (policy / "test-suites.json").write_text(render((TEMPLATE / "test-suites.json").read_text()))
            report = consumer / VALUES["REPORT_PATH"]
            report.parent.mkdir()
            for tests, expected in (("", 1), ('<testcase classname="unit" name="ok"/>', 0)):
                report.write_text(f"<testsuite>{tests}</testsuite>")
                result = subprocess.run(["bash", "-ec", count["run"]], cwd=work / count["working-directory"],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_ruleset(self):
        self.assertEqual(self.ruleset["conditions"]["ref_name"], {"include": ["~DEFAULT_BRANCH"], "exclude": []})
        self.assertEqual(self.ruleset["bypass_actors"], [])
        rules = {r["type"]: r.get("parameters") for r in self.ruleset["rules"]}
        self.assertEqual(set(rules), {"deletion", "non_fast_forward", "pull_request", "required_status_checks"})
        self.assertTrue(rules["required_status_checks"]["strict_required_status_checks_policy"])
        self.assertTrue(rules["pull_request"]["required_review_thread_resolution"])
        self.assertEqual(rules["pull_request"]["allowed_merge_methods"], ["squash"])
        self.assertEqual(rules["pull_request"]["required_approving_review_count"], 0)
        self.assertFalse(rules["pull_request"]["require_code_owner_review"])

    def test_maps(self):
        maps = list((TEMPLATE / "risk-maps").glob("*.json"))
        self.assertEqual({p.stem for p in maps},
                         {"iac-ops", "iac-module", "cms", "cli", "api", "mobile", "workflow-kit", "process-docs"})
        paths = ["unmapped", ".github/workflows/test.yml", "gates/test", "AGENTS.md",
                 "infra/apply/main.tf", "deploy/live", "src/auth/api", "src/migrations/db"]
        with tempfile.TemporaryDirectory() as folder:
            sample = Path(folder) / "paths"
            sample.write_text("\n".join(paths))
            for path in maps:
                with self.subTest(path=path):
                    result = subprocess.check_output([sys.executable, ROOT / "risk-map/risk_map.py",
                                                      "--map", path, "--paths-file", sample, "--json"], text=True)
                    rows = {row["path"]: row for row in json.loads(result)["paths"]}
                    self.assertTrue(rows["unmapped"]["no_rule"])
                    self.assertEqual([rows[key]["tier"] for key in paths], ["T3"] * len(paths))

    def lint(self, program, *options):
        if not shutil.which(program):
            self.skipTest(program + " is absent from PATH")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".github/workflows/sf-ci.yml"
            path.parent.mkdir(parents=True)
            path.write_text(self.source)
            subprocess.run([program, *options, str(path)], cwd=folder, check=True)

    def test_actionlint(self):
        self.lint("actionlint")

    def test_zizmor(self):
        self.lint("zizmor", "--offline", "--strict-collection")
