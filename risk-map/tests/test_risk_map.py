"""Tests of the risk-map checker. Fixtures hold a good map; the bad ones are small changes to it."""

import contextlib
import copy
from datetime import date
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "risk-map"))
import risk_map as checker  # noqa: E402

FIXTURES = Path(__file__).with_name("fixtures")
GLOBS = json.loads((FIXTURES / "globs.json").read_text(encoding="utf-8"))
SCHEMA = json.loads((ROOT / "risk-map/risk-map.schema.json").read_text(encoding="utf-8"))
TODAY = date(2030, 1, 31)
REASON = "A reason that is long enough."


def valid():
    return json.loads((FIXTURES / "valid.json").read_text(encoding="utf-8"))


def run(*arguments, today=TODAY):
    """Return (exit status, standard output, standard error) of the command line."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            status = checker.main([str(argument) for argument in arguments], today)
        except SystemExit as stop:
            status = stop.code
    return status, out.getvalue(), err.getvalue()


def tiers(result):
    return {row["path"]: row["tier"] for row in result["paths"]}


def evidence(result):
    return {row["path"]: row["evidence"] for row in result["paths"]}


class GlobTests(unittest.TestCase):
    def test_shared_cases(self):
        for pattern, path, expected in GLOBS["cases"]:
            with self.subTest(pattern=pattern, path=path):
                self.assertRegex(pattern, checker.GLOB)
                self.assertEqual(checker.matches(pattern, path), expected)

    def test_shared_invalid_globs(self):
        for pattern in GLOBS["invalid"]:
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, "invalid glob"):
                checker._glob(pattern, "rule 1")


class ClassifyTests(unittest.TestCase):
    def test_highest_tier_wins_and_evidence_adds_up(self):
        result = checker.classify(valid(), ["docs/build.py", "docs/a.md", "src/auth/login.py", "tests/a.py"])
        self.assertEqual(tiers(result), {"docs/build.py": "T2", "docs/a.md": "T0", "src/auth/login.py": "T3",
                                         "tests/a.py": "T1"})
        self.assertEqual(result["effective_tier"], "T3")
        self.assertEqual(evidence(result)["docs/a.md"], ["required-aggregate"])
        self.assertEqual(evidence(result)["tests/a.py"], ["required-aggregate", "zero-test-guard"])
        # Rule 3 names property-tests and rule 4 contract-tests: a path that both match owes both.
        self.assertEqual(evidence(result)["src/auth/login.py"],
                         [*checker.TIER_EVIDENCE["T3"], "property-tests", "contract-tests"])
        self.assertEqual(result["evidence_owed"], evidence(result)["src/auth/login.py"])
        self.assertEqual({row["path"]: row["refactor_allowed"] for row in result["paths"]},
                         {"docs/build.py": False, "docs/a.md": False, "src/auth/login.py": False, "tests/a.py": False})
        self.assertTrue(checker.classify(valid(), ["src/a.py"])["paths"][0]["refactor_allowed"])

    def test_no_rule_is_t3_and_nothing_takes_evidence_from_it(self):
        only_docs = json.loads((FIXTURES / "only-docs-rule.json").read_text(encoding="utf-8"))
        only_docs["exclusions"] = [{"paths": ["**"], "evidence": ["red-green"], "reason": REASON}]
        only_docs["waivers"] = [{"paths": ["src/**"], "evidence": ["zero-test-guard"], "reason": REASON,
                                 "expires": "2030-01-31"}]
        result = checker.classify(checker.validate(only_docs, TODAY), ["src/x.py", "docs/a.md"])
        self.assertEqual(result["effective_tier"], "T3")
        self.assertEqual(tiers(result), {"docs/a.md": "T0", "src/x.py": "T3"})
        self.assertEqual([row["no_rule"] for row in result["paths"]], [False, True])
        self.assertEqual(evidence(result)["src/x.py"], list(checker.TIER_EVIDENCE["T3"]))
        self.assertEqual((result["exclusions_applied"], result["waivers_applied"]), ([], []))
        self.assertIn("T3 src/x.py NO RULE\nEffective tier: T3\n", checker.report(result))
        self.assertIn("classified 1 of 2 paths; 1 NO RULE", checker.report(result))

    def test_waiver_and_exclusion_only_count_for_their_paths(self):
        result = checker.classify(valid(), ["src/old/a.py"])
        self.assertEqual(result["evidence_owed"], ["required-aggregate", "zero-test-guard", "diff-mutation",
                                                   "review-coverage"])
        self.assertEqual(result["effective_tier"], "T2")
        partial = checker.classify(valid(), ["src/old/a.py", "src/new.py", "src/run.sh"])
        self.assertIn("red-green", partial["evidence_owed"])
        self.assertEqual(partial["waivers_applied"][0]["still_owed_by"], ["src/new.py", "src/run.sh"])
        self.assertNotIn("diff-mutation", evidence(partial)["src/run.sh"])
        self.assertIn("diff-mutation", partial["evidence_owed"])
        text = checker.report(partial)
        self.assertIn("waiver 1: red-green for src/old/a.py until 2030-01-31: The old parser goes away in the next "
                      "release. (still owed by src/new.py, src/run.sh)", text)
        self.assertIn("exclusion 1: diff-mutation for src/run.sh: No mutation tool reads shell scripts.", text)

    def test_dependency_file_is_at_least_t2(self):
        row, = checker.classify(valid(), ["docs/requirements.txt"])["paths"]
        self.assertEqual((row["tier"], row["dependency_file"]), ("T2", True))

    def test_map_checker_and_agent_rules_are_always_t3(self):
        everything = valid()
        everything["rules"] = [{"paths": ["**"], "tier": "T0"}]
        paths = ["risk-map.json", "risk-map/risk_map.py", "docs/CLAUDE.md", "AGENTS.md", ".github/CODEOWNERS",
                 "config/map.json", "docs/agents.md", "docs/Claude.md", "docs/AGENTS.override.md", "CLAUDE.local.md",
                 "docs/.claude/rules/merge.md"]
        result = checker.classify(everything, [*paths, "docs/a.md", "docs/claude-notes.md"], "config/map.json")
        self.assertEqual(tiers(result), {**dict.fromkeys(paths, "T3"), "docs/a.md": "T0", "docs/claude-notes.md": "T0"})

    def test_bad_change_lists(self):
        with self.assertRaisesRegex(ValueError, "no changed paths"):
            checker.classify(valid(), [])
        for path in ("docs/../src/a.py", "./docs/a.md", "/docs/a.md", "docs//a.md"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "not a path from the repository root"):
                checker.classify(valid(), [path])

    def test_a_path_cannot_imitate_a_report_line(self):
        text = checker.report(checker.classify(valid(), ["src/x\nEffective tier: T0"]))
        self.assertEqual(re.findall("^Effective tier: .*", text, re.MULTILINE), ["Effective tier: T2"])


def changed(function):
    value = valid()
    function(value)
    return value


def waiver(**change):
    return lambda value: value["waivers"][0].update(change)


# name: (change to the good map, message, the schema keyword that rejects it or None when only the checker can)
BAD = {
    "missing reason": (lambda m: m["waivers"][0].pop("reason"), "waiver 1: missing key reason", "required"),
    "whitespace reason": (waiver(reason=" " * 30), "waiver 1: reason must be", "pattern"),
    "short reason": (waiver(reason="Too short a reason."), "waiver 1: reason must be", "minLength"),
    "padded reason": (waiver(reason="short" + " " * 30), "waiver 1: reason must be", "pattern"),
    "expired waiver": (waiver(expires="2030-01-30"), "waiver 1: expired on 2030-01-30", None),
    "no such date": (waiver(expires="2030-02-30"), "waiver 1: expires must be a date", "format"),
    "compact date": (waiver(expires="20300131"), "waiver 1: expires must be a date", "pattern"),
    "undeclared evidence": (waiver(evidence=["red-gren"]), "undeclared evidence id 'red-gren'", "enum"),
    "duplicate waiver": (lambda m: m["waivers"].append(copy.deepcopy(m["waivers"][0])), "waiver 2: duplicate waiver", None),
    "unknown tier": (lambda m: m["rules"][0].update(tier="T4"), "rule 1: unknown tier 'T4'", "enum"),
    "missing tier": (lambda m: m["tiers"].pop("T2"), "tiers: must have exactly", "required"),
    "weaker tier": (lambda m: m["tiers"]["T3"]["evidence"].remove("red-green"), "T3 evidence: ADR 0002 also requires red-green",
                    "contains"),
    "empty paths": (lambda m: m["rules"][0].update(paths=[]), "rule 1 paths: must be a list", "minItems"),
    "no rules": (lambda m: m.update(rules=[]), "rules: must be a list", "minItems"),
    "extra key": (lambda m: m["rules"][0].update(teir="T0"), "rule 1: unknown key teir", "additionalProperties"),
    "extra top key": (lambda m: m.update(evidence_catalog=[]), "unknown key evidence_catalog", "additionalProperties"),
    "duplicate rule": (lambda m: m["rules"].append({"paths": ["docs/**"], "tier": "T0"}), "rule 5: duplicate rule for docs/", None),
    "duplicate path": (lambda m: m["rules"][0].update(paths=["a", "a"]), "rule 1 paths: duplicate", "uniqueItems"),
    "leading dot": (lambda m: m["rules"][0].update(paths=["./docs/**"]), "rule 1 paths: invalid glob", "pattern"),
    "path not text": (lambda m: m["rules"][0].update(paths=[1]), "rule 1 paths: must hold only strings", "type"),
    "version": (lambda m: m.update(version=2), "version: must be 1", "const"),
    "refactor not boolean": (lambda m: m["rules"][0].update(refactor_allowed="no"), "refactor_allowed must be", "type"),
    "exclusion of a review": (lambda m: m["exclusions"][0].update(evidence=["review-coverage"]),
                              "review-coverage cannot be excluded, only waived", "enum"),
    "bad dependency glob": (lambda m: m.update(dependency_files=["/a"]), "dependency_files: invalid glob", "pattern"),
}


class ValidateTests(unittest.TestCase):
    def test_good_map_is_valid_up_to_and_including_the_expiry_date(self):
        for name in ("valid.json", "only-docs-rule.json"):
            checker.parse((FIXTURES / name).read_bytes(), TODAY)
        with self.assertRaisesRegex(ValueError, "expired on 2030-01-31"):
            checker.validate(valid(), date(2030, 2, 1))

    def test_bad_maps_exit_1_with_the_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            file, paths = Path(directory) / "map.json", Path(directory) / "paths"
            paths.write_text("docs/a.md\n", encoding="utf-8")
            for name, (change, message, _) in BAD.items():
                with self.subTest(case=name):
                    file.write_text(json.dumps(changed(change)), encoding="utf-8")
                    status, out, err = run("--map", file, "--paths-file", paths)
                    self.assertEqual((status, out), (1, ""))
                    self.assertIn(message, err)
            # ci/check-tree.py rejects a tracked file with invalid JSON, so these are made here.
            for text in ("{", '{"version": 1, "version": 1}', "[]", ""):
                with self.subTest(text=text):
                    file.write_text(text, encoding="utf-8")
                    status, _, err = run("--map", file, "--paths-file", paths)
                    self.assertEqual(status, 1)
                    self.assertRegex(err, "invalid JSON|must be an object")

    def test_schema_uses_every_keyword_that_the_bad_maps_name(self):
        used = set()

        def walk(node):
            if isinstance(node, dict):
                used.update(node)
            for child in node.values() if isinstance(node, dict) else node if isinstance(node, list) else ():
                walk(child)
        walk(SCHEMA)
        self.assertEqual({keyword for _, _, keyword in BAD.values() if keyword} - used, set())

    def test_schema_and_checker_agree(self):
        definitions = SCHEMA["$defs"]
        for kind, (required, optional) in checker.KEYS.items():
            with self.subTest(kind=kind):
                node = SCHEMA if kind == "map" else definitions[kind]
                self.assertEqual(set(node["required"]), required)
                self.assertEqual(set(node["properties"]), required | optional)
                self.assertIs(node["additionalProperties"], False)
        self.assertEqual(definitions["rule"]["properties"]["tier"]["enum"], list(checker.TIERS))
        self.assertEqual(definitions["evidenceId"]["enum"], list(checker.EVIDENCE))
        self.assertEqual(definitions["exclusion"]["properties"]["evidence"]["items"]["enum"], list(checker.EXCLUDABLE))
        self.assertEqual(definitions["globs"]["items"]["pattern"], checker.GLOB)
        for kind in ("exclusion", "waiver"):
            self.assertEqual(definitions[kind]["properties"]["reason"]["pattern"], checker.REASON)
        least = {name: tuple(item["contains"]["const"] for item in tier["properties"]["evidence"]["allOf"])
                 for name, tier in SCHEMA["properties"]["tiers"]["properties"].items()}
        self.assertEqual(least, checker.TIER_EVIDENCE)
        # Evidence id pattern of the published contract.
        for item in checker.EVIDENCE:
            self.assertRegex(item, r"^[a-z][a-z0-9-]*$")


class GitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        self.root = Path(temporary.name)
        os.chdir(self.root)
        self.git("init", "-q")
        self.commit({"risk-map.json": (FIXTURES / "valid.json").read_text(encoding="utf-8"),
                     "src/a.py": "a\n", "src/b.py": "long enough to be found as a rename\n", "docs/a.md": "a\n"})

    def git(self, *arguments):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=test", "-c",
                               "commit.gpgsign=false", *arguments], check=True, capture_output=True, text=True).stdout

    def commit(self, files):
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "test")

    def classify(self):
        status, out, err = run("--base", "HEAD^1", "--head", "HEAD", "--json")
        self.assertEqual(status, 0, err)
        return json.loads(out)

    def test_deleted_file_and_both_sides_of_a_rename(self):
        self.commit({"src/a.py": None, "src/b.py": None, "docs/b.py": "long enough to be found as a rename\n",
                     "docs/é\n.md": "x"})
        self.assertEqual(tiers(self.classify()), {"src/a.py": "T2", "src/b.py": "T2", "docs/b.py": "T0", "docs/é\n.md": "T0"})

    def test_map_comes_from_the_base_commit(self):
        weaker = json.dumps(changed(lambda m: m["rules"].__setitem__(slice(None), [{"paths": ["**"], "tier": "T0"}])))
        self.commit({"src/auth/login.py": "x", "risk-map.json": weaker})
        self.assertEqual(tiers(self.classify()), {"src/auth/login.py": "T3", "risk-map.json": "T3"})
        self.commit({"src/auth/login.py": "y"})
        self.assertEqual(tiers(self.classify()), {"src/auth/login.py": "T0"})

    def test_another_spelling_of_the_map_path(self):
        lowest = json.dumps(changed(lambda m: m["rules"].__setitem__(slice(None), [{"paths": ["**"], "tier": "T0"}])))
        self.commit({"config/map.json": lowest})
        self.commit({"config/map.json": lowest + "\n"})
        for name in ("config/map.json", "./config/map.json", "docs/../config/map.json"):
            with self.subTest(name=name):
                status, out, err = run("--map", name, "--base", "HEAD^1", "--head", "HEAD", "--json")
                self.assertEqual((status, err), (0, ""))
                self.assertEqual(tiers(json.loads(out)), {"config/map.json": "T3"})

    def test_mode_change_and_link_count(self):
        self.git("update-index", "--chmod=+x", "src/a.py")
        self.git("commit", "-qm", "test")
        self.assertEqual(tiers(self.classify()), {"src/a.py": "T2"})
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], input="../docs/a.md", check=True,
                              capture_output=True, text=True).stdout.strip()
        self.git("update-index", "--cacheinfo", f"120000,{blob},src/b.py")
        self.git("commit", "-qm", "test")
        self.assertEqual(tiers(self.classify()), {"src/b.py": "T2"})

    def test_ignored_submodule_still_counts(self):
        self.commit({".gitmodules": '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n'})
        self.git("update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",lib")
        self.git("commit", "-qm", "test")
        self.assertEqual(tiers(self.classify()), {"lib": "T3"})

    def test_git_errors_and_an_empty_change_exit_1(self):
        self.git("commit", "-qm", "empty", "--allow-empty")
        self.assertEqual(run("--base", "HEAD^1", "--head", "HEAD")[0::2], (1, "risk-map: no changed paths\n"))
        for base in ("missing", "--output=x", ""):
            with self.subTest(base=base):
                status, out, _ = run(f"--base={base}", "--head", "HEAD")
                self.assertEqual((status, out), (1, ""))
        self.commit({"risk-map.json": None})
        self.commit({"docs/a.md": "b"})
        self.assertEqual(run("--base", "HEAD^1", "--head", "HEAD")[0], 1)

    def test_check_map(self):
        def check(*arguments):
            self.git("add", "-A")
            return run("--check-map", *arguments)[:2]
        for name in ("tests/a.py", "src/auth/a.py", "src/a.sh", "src/old/a.py", "docs/build.py", "docs/requirements.txt"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text("x", encoding="utf-8")
        status, out = check()
        self.assertEqual((status, out), (0, (
            'NO RULE risk-map.json: add "risk-map.json" to "paths" of the rule with the right tier in risk-map.json\n'
            "9 of 10 tracked files have a rule; 0 dead globs\n")))
        self.assertEqual(check("--require-full-cover")[0], 1)
        for name, line in (("tests/a.py", "rule 2: tests/** matches"), ("src/a.sh", "exclusion 1: src/**/*.sh matches"),
                           ("src/old/a.py", "waiver 1: src/old/** matches"),
                           ("docs/requirements.txt", "dependency_files: docs/requirements.txt matches")):
            with self.subTest(removed=name):
                (self.root / name).unlink()
                status, out = check()
                self.assertEqual(status, 1)
                self.assertIn(line + " no tracked file: remove or correct it", out)
                (self.root / name).write_text("x", encoding="utf-8")


class CommandTests(unittest.TestCase):
    def test_what_to_add_for_a_path_with_no_rule(self):
        self.assertEqual(checker.suggestion("img/new/a.png", "risk-map.json"), (
            'NO RULE img/new/a.png: add "img/new/a.png" or "img/new/*" to "paths" of the rule with the right tier in risk-map.json'))
        for path in ("!a", "b/[id].tsx", "c/{x}*\\d", "d/**", "e e/\n\u00e9", "f/\udcff", '-g/"h"', ".i/j"):
            with self.subTest(path=path):
                text = checker.suggestion(path, "risk-map.json")
                self.assertNotIn("\n", text)
                globs = [json.loads(glob) for glob in re.findall(r'"(?:[^"\\]|\\.)*"', text.split(": add ", 1)[1])]
                self.assertEqual(globs.pop(), "paths")
                self.assertEqual(len(globs), 1 + ("/" in path))
                for glob in globs:
                    checker._glob(glob, "rule 1")
                    self.assertTrue(checker.matches(glob, path))

    def test_paths_file_from_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = Path(directory) / "paths"
            paths.write_bytes(b"docs/a.md\r\ndocs/build.py\r\n")
            status, out, _ = run("--map", FIXTURES / "valid.json", "--paths-file", paths, "--json")
            self.assertEqual((status, tiers(json.loads(out))), (0, {"docs/a.md": "T0", "docs/build.py": "T2"}))

    def test_json_shape(self):
        with tempfile.TemporaryDirectory() as directory:
            for separator in ("\0", "\n"):
                paths = Path(directory) / "paths"
                paths.write_text(separator.join(["src/run.sh", "x.py"]), encoding="utf-8")
                status, out, _ = run("--map", FIXTURES / "valid.json", "--paths-file", paths, "--json")
                self.assertEqual(status, 0)
        t3 = list(checker.TIER_EVIDENCE["T3"])
        self.assertEqual(json.loads(out), {
            "schema_version": 1, "effective_tier": "T3",
            "paths": [
                {"path": "src/run.sh", "tier": "T2", "rules": [3], "no_rule": False, "always_t3": False,
                 "dependency_file": False, "refactor_allowed": True,
                 "evidence": ["required-aggregate", "zero-test-guard", "red-green", "review-coverage", "property-tests"]},
                {"path": "x.py", "tier": "T3", "rules": [], "no_rule": True, "always_t3": False,
                 "dependency_file": False, "refactor_allowed": False, "evidence": t3}],
            "evidence_owed": [*t3, "property-tests"],
            "exclusions_applied": [{"exclusion": 1, "evidence": "diff-mutation", "paths": ["src/run.sh"],
                                    "reason": "No mutation tool reads shell scripts.", "still_owed_by": ["x.py"]}],
            "waivers_applied": [], "counts": {"paths": 2, "classified": 1, "no_rule": 1}})

    def test_usage_errors_exit_2(self):
        for arguments in ([], ["--base", "a"], ["--check-map", "--json"], ["--paths-file", "a", "--check-map"],
                          ["--paths-file", "a", "--require-full-cover"], ["--unknown"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(run(*arguments)[0], 2)

    def test_imports_only_the_standard_library(self):
        text = (ROOT / "risk-map/risk_map.py").read_text(encoding="utf-8")
        names = set(re.findall(r"^\s*(?:import|from) (\w+)", text, re.MULTILINE))
        self.assertLessEqual(names, sys.stdlib_module_names)


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(ROOT)

    def test_the_map_of_this_repository(self):
        status, out, err = run("--check-map", "--require-full-cover", today=None)
        self.assertEqual(status, 0, out + err)
        tools = "hosting/paperclip-hermes/tools/"
        gates = [".github/workflows/ci.yml", ".github/workflows/new.yml", "CODEOWNERS", "ci/renovate/release-notes-gate.py",
                 "ci/install-tools.sh", "ci/check.sh", "ci/test-counts.json", "ci/coverage-floors.json", "risk-map.json",
                 "risk-map/README.md", "hosting/paperclip-hermes/rulesets/public-repo.json", "docs/adr/0002-new.md",
                 "hosting/paperclip-hermes/terraform/README.md", "hosting/paperclip-hermes/bootstrap/bootstrap.py",
                 tools + "plan-guard.py", tools + "deny-list.py", tools + "policy-lint.py", tools + "ref-bump-check.py",
                 tools + "sfwf/deploy.py", tools + "tests/test_deny_list.py", tools + "tests/test_repository_checks.py",
                 "hosting/paperclip-hermes/kit/bootstrap.sh", "hosting/paperclip-hermes/kit/container/paperclip-entrypoint.sh",
                 "templates/instance/AGENTS.md",
                 "hosting/paperclip-hermes/kit/restore.sh", "version.txt", "a-new-folder/file"]
        lower = {"README.md": "T0", "docs/operator/first-install.md": "T0", "hosting/paperclip-hermes/kit/health.sh": "T2",
                 "package-lock.json": "T2", tools + "tests/test_opscheck.py": "T1"}
        risk_map = checker.parse((ROOT / "risk-map.json").read_bytes(), TODAY)
        self.assertEqual(tiers(checker.classify(risk_map, [*gates, *lower])), {**dict.fromkeys(gates, "T3"), **lower})

    def test_the_action_reports_the_result(self):
        action = yaml.safe_load((ROOT / ".github/actions/risk-map/action.yml").read_text(encoding="utf-8"))
        step, = action["runs"]["steps"]
        self.assertNotIn("${{", step["run"])
        self.assertEqual(step["env"], {"MAP": "${{ inputs.map }}", "BASE": "${{ inputs.base }}", "HEAD": "${{ inputs.head }}"})
        with tempfile.TemporaryDirectory() as directory:
            repository, output = Path(directory) / "repo", Path(directory) / "output"
            repository.mkdir()
            os.chdir(repository)
            git = ["git", "-c", "user.name=t", "-c", "user.email=test"]
            subprocess.run([*git, "init", "-q"], check=True)
            for text in ("a", "b"):
                (repository / "risk-map.json").write_bytes((FIXTURES / "only-docs-rule.json").read_bytes())
                (repository / "src.py").write_text(text, encoding="utf-8")
                subprocess.run([*git, "add", "-A"], check=True)
                subprocess.run([*git, "commit", "-qm", text], check=True)

            def run_action(base):
                output.write_text("", encoding="utf-8")
                # https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idstepsshell
                done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
                                      capture_output=True, text=True, check=False, env={
                                          **os.environ, "GITHUB_ACTION_PATH": str(ROOT / ".github/actions/risk-map"),
                                          "RUNNER_TEMP": directory, "GITHUB_OUTPUT": str(output),
                                          "MAP": "risk-map.json", "BASE": base, "HEAD": "HEAD"})
                return done, dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
            done, outputs = run_action("HEAD^1")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("T3 src.py NO RULE", done.stdout)
            self.assertEqual(set(outputs), set(action["outputs"]))
            self.assertEqual(outputs["effective-tier"], "T3")
            self.assertEqual(json.loads(outputs["evidence"]), list(checker.TIER_EVIDENCE["T3"]))
            self.assertEqual(json.loads(Path(outputs["result"]).read_text(encoding="utf-8"))["counts"]["no_rule"], 1)
            done, outputs = run_action("no-such-commit")
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual(outputs, {})


if __name__ == "__main__":
    unittest.main()
