"""Instance template callers, bootstrap substitution and the caller-fixture dry run (WP6 PR13).

Everything renders into temporary directories and talks only to the existing local
fakes on 127.0.0.1; nothing reads git history or the real clock.
"""

import ast
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
import urllib.parse

import yaml

from test_sfwf_stdlib import ROOT, TOOLS
from test_ref_bump_check import BumpFixture, bump
from test_sfwf_gate import BASE
import test_ph_host_monitor
import test_ph_plan
from sfwf import callers, handoff, monitor, move, ops, opscheck, restore, teardown
import workflow_policy

spec = importlib.util.spec_from_file_location("instance_bootstrap", TOOLS.parent / "bootstrap/bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)

TEMPLATE = ROOT / "templates/instance"
WORKFLOWS = TEMPLATE / ".github/workflows"
REUSABLES = ROOT / ".github/workflows"
SOURCE = callers.SOURCE
ZERO = "0" * 40
A, X, Y, C = "a" * 40, "5" * 40, "7" * 40, "c" * 40
NAMES = {A: "A", X: "X", Y: "Y", C: "C"}
REUSE_URL = "https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations"
PROBE_INPUTS = {"environment", "nonce", "probe_only"}
S, B = "string", "boolean"
MOVE_STRINGS = ("from_target", "to_target", "drill_target", "confirm", "confirm_destroy", "backup_receipt", "blob")
# Brief 6.2: (name, type or choice options, required, default) per dispatch input, in file order.
DISPATCH = {
    "ph-deploy.yml": [("target", S, False, None), ("stacks", S, False, "tailnet,host"), ("allow_stale_backup", B, False, "false"),
                      ("override_replace", B, False, "false"), ("override_cost", B, False, "false"), ("finalize_handoff", B, False, "false"),
                      ("vm_size", S, False, None)],
    "ph-restore.yml": [("target", S, False, None), ("phase", list(restore.PHASES), True, None), ("blob", S, False, None),
                       ("unfence", B, False, "false"), ("accept_runner_exposure", B, False, "false")],
    "ph-vault-move.yml": [("phase", ["fence", "barrier-check", "switch", "verify"], True, None), ("target", S, False, None),
                          ("blob", S, False, None), ("drill", B, False, "false"), ("unfence", B, False, "false"),
                          ("accept_runner_exposure", B, False, "false")],
    "ph-teardown.yml": [("target", S, False, None), ("mode", list(teardown.MODES), True, None), ("confirm", S, False, None),
                        ("confirm_destroy", S, False, None), ("backup_receipt", S, False, None)],
    "ph-plan.yml": None,
    "ph-tailnet-import.yml": [],
    "ph-move.yml": [("phase", list(move.PHASES), True, None)] + [(n, S, False, None) for n in MOVE_STRINGS]
                   + [("drill", B, False, "false"), ("accept_runner_exposure", B, False, "false")],
    "ph-rotate-age.yml": [("target", S, True, None), ("fingerprint", S, True, None)],
    "ph-selftest.yml": [("target", S, True, None)],
    "ph-host-monitor.yml": [],
}
TRIGGERS = {
    "ph-deploy.yml": {"push": {"branches": ["main"], "paths": ["config/**", "!config/receipts/**", ".github/workflows/ph-deploy.yml"]}},
    "ph-plan.yml": {"pull_request": {"paths": ["config/**", ".github/**"]}, "schedule": [{"cron": "0 6 * * *"}]},
    "ph-host-monitor.yml": {"schedule": [{"cron": "*/15 * * * *"}]},
}
TARGETED = {"ph-deploy.yml", "ph-restore.yml", "ph-vault-move.yml", "ph-teardown.yml", "ph-rotate-age.yml", "ph-selftest.yml"}
# Next-step dispatch keys named by the runtime (brief 1.1).
NEXT_STEPS = {"ph-restore.yml": {"phase", "target"}, "ph-vault-move.yml": {"phase", "target"},
              "ph-move.yml": {"phase", "from_target", "to_target", "drill", "drill_target", "confirm", "confirm_destroy"},
              "ph-teardown.yml": {"target", "mode", "confirm", "confirm_destroy"}}
INIT_FLAGS = ("operator_login", "org", "instance_repo", "reviewer", "source_repo", "release_sha")
LEVEL = {"none": 0, "read": 1, "write": 2}


def load(text):
    return yaml.load(text, Loader=yaml.BaseLoader)


def template_callers():
    return sorted(p.name for p in WORKFLOWS.glob("*.yml"))


def union(reusable):
    """C6: the union of every called job's permissions, none < read < write."""
    result = {}
    for job in load((REUSABLES / reusable).read_text())["jobs"].values():
        for key, level in job["permissions"].items():
            if LEVEL[level] > LEVEL[result.get(key, "none")]:
                result[key] = level
    return dict(sorted(result.items()))


def vault_move_phases():
    """The phase values the reusable ph-vault-move jobs gate on, in file order."""
    phases = []
    for job in load((REUSABLES / "ph-vault-move.yml").read_text())["jobs"].values():
        for phase in re.findall(r"inputs\.phase == '([a-z-]+)'", job.get("if", "")):
            if phase not in phases:
                phases.append(phase)
    return phases


def with_value(name, kind):
    return "${{ inputs." + name + (" == true" if kind == B else "") + " }}"


def uses_line(text):
    lines = [line for line in text.splitlines() if line.lstrip().startswith("uses:")]
    return lines[0] if len(lines) == 1 else None


def render_instance(directory, *, source=SOURCE, sha=A, tag="v0.1.0", targets=("a", "b")):
    """Write a rendered instance (ten callers, renovate.json, two-target ops callers) and return its files."""
    files = {}
    for path in sorted(p for p in TEMPLATE.rglob("*") if p.is_file()):
        relative = path.relative_to(TEMPLATE).as_posix()
        files[relative] = bootstrap.render_template(relative, path.read_text(), source=source, sha=sha, tag=tag)
    for caller in callers.CALLERS:
        uses = f"{source}/.github/workflows/{caller}@{sha}"
        files[".github/workflows/" + caller] = callers.header(caller) + "".join(
            bootstrap.ops_stanza(caller, target, uses, tag) for target in targets)
    for relative, text in files.items():
        path = Path(directory) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("ascii"))
    return {relative: (Path(directory) / relative).read_bytes().decode("ascii") for relative in files}


MANAGER = json.loads((ROOT / "renovate/instance.json").read_text())["customManagers"][0]


def renovate(text, sha, tag):
    """Apply the instance customManager's own match and replacement templates (one dependency)."""
    pattern = re.compile(MANAGER["matchStrings"][0].replace("(?<", "(?P<"))
    template = MANAGER["autoReplaceStringTemplate"]
    result, count = pattern.subn(lambda m: template.replace("{{{depName}}}", m["depName"]).replace("{{{newDigest}}}", sha)
                                 .replace("{{{newValue}}}", tag), text)
    if count != 1:
        raise AssertionError("expected one Renovate dependency")
    return result


def production_files():
    rules = json.loads((ROOT / "renovate/instance.json").read_text())["packageRules"]
    grouped = [rule for rule in rules if rule.get("groupName") == "software-factory production workflows"]
    if len(grouped) != 1:
        raise AssertionError("one production group expected")
    return grouped[0]["matchFileNames"]


def pin(text):
    """(SHA, tag) of a single canonical uses line."""
    match = re.search(r"@([0-9a-f]{40}) # (v[0-9]+\.[0-9]+\.[0-9]+)$", uses_line(text) or "")
    return (match[1], match[2]) if match else None


class TranscriptGateTestCase(BumpFixture, unittest.TestCase):
    """BumpFixture serving a rendered instance; source tags resolve by name (brief P-N subclass route)."""

    def setUp(self):
        super().setUp()
        self.releases = {"v0.1.0": A, "v0.2.0": X, "v0.3.0": Y}
        self.respond = self.release_serve
        # Ops entries are mechanical only for the handed-off target and SHA (T8).
        self.ops_check = mock.Mock(side_effect=lambda target, basename, sha: (target, sha) == ("a", X))

    def release_serve(self, method, path, body):
        route = urllib.parse.urlsplit(path).path
        source = f"/repos/{SOURCE}"
        for prefix in ("/git/ref/tags/", "/releases/tags/"):
            if route.startswith(source + prefix):
                tag = urllib.parse.unquote(route[len(source + prefix):])
                if tag not in self.releases:
                    return 404, {}
                if prefix == "/git/ref/tags/":
                    return 200, dict(object=dict(type="commit", sha=self.releases[tag]))
                return 200, dict(draft=False, prerelease=False, tag_name=tag)
        return self.bump_serve(method, path, body)

    def pull(self, base, changes):
        """A PR whose merge base holds `base` and whose head changes the `changes` paths; a fresh verdict."""
        self.reset_files()
        self.reviews = []
        for path, text in base.items():
            self.put(BASE, path, text)
        for path, new in changes.items():
            self.assertNotEqual(base[path], new)
            self.add_file(path.rsplit("/", 1)[1], old=base[path], new=new)
        return self.verdict()


class InstanceFixtureTests(unittest.TestCase):
    def test_render_substitutes_release(self):
        for source in (SOURCE, "example/fork"):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                files = render_instance(directory, source=source, tag="v0.1.0", targets=())
                for name in template_callers():
                    text = files[".github/workflows/" + name]
                    self.assertEqual(uses_line(text), f"    uses: {source}/.github/workflows/{name}@{A} # v0.1.0")
                    self.assertEqual(text, (WORKFLOWS / name).read_text().replace(
                        f"    uses: {SOURCE}/.github/workflows/{name}@{ZERO} # v0.0.0", uses_line(text)))
                self.assertEqual(json.loads(files["renovate.json"])["extends"], [f"github>{source}//renovate/instance#v0.1.0"])
                for unchanged in ("optional/claude.yml", "README.md", "AGENTS.md", "config/instance.tfvars.json", ".vscode/settings.json",
                                  "schemas/instance.tfvars.schema.json"):
                    self.assertEqual(files[unchanged], (TEMPLATE / unchanged).read_text())
                for relative, text in files.items():
                    self.assertNotIn(ZERO, text, relative)
                    self.assertNotIn("v0.0.0", text, relative)

    def test_agents_file_is_guidance_with_working_links(self):
        text = (TEMPLATE / "AGENTS.md").read_text(encoding="ascii")
        self.assertIn("This file is guidance: it enforces nothing. Enforcement lives in CODEOWNERS, in the rulesets and in the "
                      "required reviewers of the GitHub environments.", " ".join(text.split()))
        public = f"https://github.com/{SOURCE}"
        links = re.findall(r"\]\(([^)]+)\)", text)
        self.assertIn(public + "/blob/main/docs/operator/first-install.md", links)
        for link in links:
            with self.subTest(link=link):
                if link != public:
                    # A new instance keeps GitHub's own README.md, so the file must not link to the template's by a relative path.
                    self.assertTrue(link.startswith(public + "/blob/main/"))
                    self.assertTrue((ROOT / link.removeprefix(public + "/blob/main/")).is_file())
        # Issue 9: the schemas describe configuration files only; there is no repository contract or tier file.
        self.assertEqual([p.relative_to(TEMPLATE).as_posix() for p in TEMPLATE.rglob("*.json") if re.search("contract|tier", p.name)], [])

    def test_squat_check_accepts_every_rendered_caller(self):
        """Also on a fork: the check binds to the repository and commit that run it."""
        from sfwf import squat
        for source in (SOURCE, "example-org/example-fork"):
            job = {"workflow_repository": source, "workflow_sha": A}
            for name in bootstrap.template_callers():
                with self.subTest(source=source, caller=name):
                    path = ".github/workflows/" + name
                    text = bootstrap.render_template(path, (TEMPLATE / path).read_text(), source=source, sha=A, tag="v0.1.0")
                    self.assertTrue(squat.staged(path, text.encode(), None, job, self.fail))
                    self.assertFalse(squat.staged(path, text.encode(), None, dict(job, workflow_sha=X), self.fail))

    def test_render_refuses_invalid_input(self):
        caller = (WORKFLOWS / "ph-deploy.yml").read_text()
        preset = (TEMPLATE / "renovate.json").read_text()
        line = f"    uses: {SOURCE}/.github/workflows/ph-deploy.yml@{ZERO} # v0.0.0"
        good = dict(source=SOURCE, sha=A, tag="v0.1.0")
        cases = (
            ("source three parts", "ph", caller, dict(good, source="a/b/c"), "invalid release reference"),
            ("source empty component", "ph", caller, dict(good, source="a/"), "invalid release reference"),
            ("source dot-dot", "ph", caller, dict(good, source="../b"), "invalid release reference"),
            ("sha 39 hex", "ph", caller, dict(good, sha="a" * 39), "invalid release reference"),
            ("sha zero", "ph", caller, dict(good, sha=ZERO), "invalid release reference"),
            ("tag without v", "ph", caller, dict(good, tag="1.0.0"), "invalid release reference"),
            ("tag v0.0.0", "ph", caller, dict(good, tag="v0.0.0"), "invalid release reference"),
            ("no placeholder", "ph", caller.replace(line, line.replace(ZERO, "b" * 40)), good,
             "template placeholder invalid: .github/workflows/ph-deploy.yml"),
            ("two placeholders", "ph", caller + line + "\n", good, "template placeholder invalid: .github/workflows/ph-deploy.yml"),
            ("other basename", "ph", caller.replace(line, line.replace("ph-deploy.yml@", "ph-restore.yml@")), good,
             "template placeholder invalid: .github/workflows/ph-deploy.yml"),
            ("second extends entry", "renovate", preset.replace('"\n  ]', '",\n    "config:recommended"\n  ]'), good,
             "template placeholder invalid: renovate.json"),
        )
        for name, kind, text, arguments, message in cases:
            with self.subTest(case=name):
                relative = ".github/workflows/ph-deploy.yml" if kind == "ph" else "renovate.json"
                if message.startswith("template"):
                    self.assertNotIn(text, (caller, preset))
                with self.assertRaises(ValueError) as caught:
                    bootstrap.render_template(relative, text, **arguments)
                self.assertEqual(str(caught.exception), message)

    def test_callers_static_contract(self):
        names = template_callers()
        self.assertEqual(names, sorted(DISPATCH))
        for name in names:
            with self.subTest(caller=name):
                path = WORKFLOWS / name
                raw = path.read_bytes()
                text = raw.decode("ascii")
                self.assertNotIn(b"\r", raw)
                self.assertNotIn(b"\t", raw)
                self.assertTrue(text.endswith("\n"))
                lines = text.splitlines()
                comments = [line for line in lines if line.lstrip().startswith("#")]
                leading = lines[:len(comments)]
                self.assertEqual(leading, comments, "comments only at the top")
                self.assertTrue(1 <= len(comments) <= 4)
                joined = "\n".join(comments)
                for word in (name, REUSE_URL, "bootstrap init replaces the all-zero SHA"):
                    self.assertIn(word, joined)
                for word in ("secrets", "sf-handoff", "sf-approve", "pulls", "concurrency", "@"):
                    self.assertNotIn(word, joined)
                for word in ("concurrency", "secrets", "sf-handoff", "sf-approve", "gh pr create", "/pulls"):
                    self.assertNotIn(word, text)
                self.assertNotRegex(text, r"(?m)^\s*(?:env|defaults|environment|steps):")
                self.assertTrue(all((len(line) - len(line.lstrip(" "))) % 2 == 0 for line in lines))
                self.assertFalse([line for line in lines if re.match(r"\s*['\"]", line)], "unquoted keys")
                tokens = list(yaml.scan(text))
                self.assertEqual(sum(isinstance(t, yaml.FlowMappingStartToken) for t in tokens), 1, "only permissions: {}")
                self.assertFalse(any(isinstance(t, (yaml.FlowSequenceStartToken, yaml.AnchorToken, yaml.AliasToken)) for t in tokens))
                data = load(text)
                self.assertEqual(list(data), ["name", "run-name", "on", "permissions", "jobs"])
                self.assertEqual(data["name"], name[:-4])
                expected_name = f"{name[:-4]} " + ("${{ inputs.target }}" if name in TARGETED else "all") + " run"
                self.assertEqual(data["run-name"], expected_name)
                inputs = DISPATCH[name]
                triggers = dict(TRIGGERS.get(name, {}))
                if inputs is not None:
                    triggers["workflow_dispatch"] = {"inputs": {
                        key: dict(required="true" if required else "false", **(
                            dict(type="choice", options=list(kind)) if isinstance(kind, list) else
                            dict(type=kind, **({} if default is None else {"default": default}))))
                        for key, kind, required, default in inputs}} if inputs else ""
                self.assertEqual(data["on"], triggers)
                self.assertEqual(data["permissions"], {})
                self.assertEqual(list(data["jobs"]), ["run"])
                job = data["jobs"]["run"]
                self.assertEqual(list(job), ["permissions", "uses"] + (["with"] if inputs else []))
                self.assertEqual(list(job["permissions"]), sorted(job["permissions"]))
                self.assertEqual(uses_line(text), f"    uses: {SOURCE}/.github/workflows/{name}@{ZERO} # v0.0.0")
                self.assertTrue(bump.BUMP.fullmatch(uses_line(text)))
                if inputs:
                    self.assertEqual(job["with"], {key: with_value(key, kind) for key, kind, _, _ in inputs})
                    self.assertEqual(list(job["with"]), [key for key, *_ in inputs])
                self.assertEqual(workflow_policy.check(path, root=ROOT), [])
        with self.subTest(optional="optional/claude.yml"):
            text = (TEMPLATE / "optional/claude.yml").read_text()
            self.assertNotIn("@", "".join(re.sub(r"uses: \S+@[0-9a-f]{40} ", "", line) for line in text.splitlines()))
            data = load(text)
            condition = data["jobs"]["claude"]["if"]
            self.assertIn("startsWith(vars.SF_CLAUDE_ACTORS, '[')", condition)
            self.assertIn("contains(fromJSON(vars.SF_CLAUDE_ACTORS || '[]'), github.actor)", condition)
            self.assertIn("contains(fromJSON(vars.SF_CLAUDE_ACTORS || '[]'), github.event.issue.user.login || github.event.pull_request.user.login)", condition)
            self.assertIn("'/claude'", condition)
            job = data["jobs"]["claude"]
            self.assertEqual(data["permissions"], {})
            self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "read", "issues": "read", "id-token": "write", "actions": "read"})
            self.assertEqual((job["runs-on"], job["timeout-minutes"]), ("ubuntu-24.04", "30"))
            step = job["steps"][2]["with"]
            self.assertEqual(job["steps"][1]["with"], {"persist-credentials": "false", "fetch-depth": "1"})
            self.assertEqual(step["trigger_phrase"], "/claude")
            # An empty SF_CLAUDE_COMMENT_ACTORS falls back, and an empty filter fails the job:
            # the action reads an empty include_comments_by_actor as every comment.
            self.assertEqual(job["env"], {"SF_COMMENT_FILTER":
                             "${{ join(fromJSON(startsWith(vars.SF_CLAUDE_COMMENT_ACTORS, '[') && vars.SF_CLAUDE_COMMENT_ACTORS || '[]'), ',')"
                             " || join(fromJSON(vars.SF_CLAUDE_ACTORS || '[]'), ',') }}"})
            self.assertEqual(step["include_comments_by_actor"], "${{ env.SF_COMMENT_FILTER }}")
            guard = job["steps"][0]["run"]
            self.assertNotIn("${{", guard)
            for value, refused in (("", True), (",", True), (" , ", True), ("alice", False), ("alice,bot[bot]", False)):
                result = subprocess.run(["bash", "-c", guard], env={"SF_COMMENT_FILTER": value, "PATH": os.environ["PATH"]},
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode != 0, refused, value)
            self.assertEqual(step["claude_code_oauth_token"], "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}")
            self.assertEqual(step["claude_args"], "--permission-mode acceptEdits")
            # Tied to this repository's own claude.yml (its Renovate bumps fail CI until the copy matches).
            pins = lambda value: re.findall(r"(?m)^\s*(?:- )?uses: (\S+ # v\S+)$", value)
            self.assertEqual(pins(text), pins((REUSABLES / "claude.yml").read_text()))
            self.assertEqual(len(pins(text)), 2)

    def test_callers_fit_reusable_inputs_and_runtime_dispatchers(self):
        dispatch_inputs = {}
        for name in template_callers():
            with self.subTest(caller=name):
                data = load((WORKFLOWS / name).read_text())
                job = data["jobs"]["run"]
                match = re.fullmatch(re.escape(SOURCE) + r"/\.github/workflows/([a-z-]+\.yml)@" + ZERO, job["uses"])
                self.assertTrue(match and match[1] == name and (REUSABLES / name).is_file())
                self.assertEqual(job["permissions"], union(name))
                reusable = load((REUSABLES / name).read_text())["on"]["workflow_call"].get("inputs") or {}
                passed = job.get("with", {})
                self.assertLessEqual(set(passed), set(reusable))
                self.assertFalse(PROBE_INPUTS & set(passed))
                self.assertLessEqual({key for key, value in reusable.items() if value.get("required") == "true"}, set(passed))
                trigger = data["on"].get("workflow_dispatch")
                declared = (trigger or {}).get("inputs", {}) if isinstance(trigger, dict) else {}
                dispatch_inputs[name] = declared
                self.assertLessEqual(set(declared), set(reusable) - PROBE_INPUTS)
                for key, value in passed.items():
                    self.assertIn(key, declared)
                    self.assertEqual(value, with_value(key, declared[key]["type"]))
                    self.assertEqual(reusable[key]["type"], "boolean" if declared[key]["type"] == B else "string")
                self.assertEqual(set(passed), set(declared))
        self.assertEqual(dispatch_inputs["ph-restore.yml"]["phase"]["options"], list(restore.PHASES))
        self.assertEqual(dispatch_inputs["ph-move.yml"]["phase"]["options"], list(move.PHASES))
        self.assertEqual(set(dispatch_inputs["ph-teardown.yml"]["mode"]["options"]), set(teardown.MODES))
        self.assertEqual(dispatch_inputs["ph-vault-move.yml"]["phase"]["options"], vault_move_phases())

        def fits(name, body):
            declared = dispatch_inputs[name]
            required = {key for key, value in declared.items() if value["required"] == "true"}
            self.assertLessEqual(set(body), set(declared), name)
            self.assertLessEqual(required, set(body), name)

        # ops.park_dispatch: the real body, captured.
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"repository": {"default_branch": "main"}}))
            with mock.patch.dict("os.environ", GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY="example-org/example-instance"), \
                    mock.patch.object(ops.config, "host", return_value={"resource_group_name": "rg-demo"}), \
                    mock.patch.object(ops.context, "github") as github:
                ops.park_dispatch("demo")
        (path, method, body), _ = github.call_args
        self.assertEqual((path, method), ("/repos/example-org/example-instance/actions/workflows/ph-teardown.yml/dispatches", "POST"))
        fits("ph-teardown.yml", body["inputs"])
        self.assertIn(body["inputs"]["mode"], dispatch_inputs["ph-teardown.yml"]["mode"]["options"])

        # bootstrap.py's two dispatch bodies for template callers, found in its source.
        tree = ast.parse((TOOLS.parent / "bootstrap/bootstrap.py").read_text())
        bodies = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and len(node.args) == 3 and isinstance(node.args[0], ast.JoinedStr):
                prefix = "".join(v.value for v in node.args[0].values if isinstance(v, ast.Constant))
                if "ph-rotate-age.yml/dispatches" in prefix:
                    bodies.setdefault("ph-rotate-age.yml", []).append(node.args[2])
            if (isinstance(node, ast.Tuple) and len(node.elts) == 2 and isinstance(node.elts[0], ast.Constant)
                    and node.elts[0].value == "ph-vault-move.yml" and isinstance(node.elts[1], ast.Dict)):
                bodies.setdefault("ph-vault-move.yml", []).append(node.elts[1])
        self.assertEqual(sorted(bodies), ["ph-rotate-age.yml", "ph-vault-move.yml"])
        for name, found in bodies.items():
            with self.subTest(bootstrap_dispatch=name):
                self.assertEqual(len(found), 1)
                outer = {k.value: v for k, v in zip(found[0].keys, found[0].values)}
                inputs = {k.value: v for k, v in zip(outer["inputs"].keys, outer["inputs"].values)}
                fits(name, inputs)
                if name == "ph-vault-move.yml":
                    self.assertEqual(inputs["phase"].value, "barrier-check")
                    self.assertIn("barrier-check", dispatch_inputs[name]["phase"]["options"])

        for name, keys in NEXT_STEPS.items():
            with self.subTest(next_step=name):
                self.assertLessEqual(keys, set(dispatch_inputs[name]))
        # Every "dispatch ph-..." text in the runtime names a template or bootstrap-staged caller,
        # and the key=value pairs it shows are that caller's dispatch inputs.
        allowed = set(template_callers()) | set(callers.CALLERS)
        sources = sorted((TOOLS / "sfwf").glob("*.py")) + [TOOLS.parent / "bootstrap/bootstrap.py"]
        seen = 0
        for source in sources:
            tree = ast.parse(source.read_text())
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Constant, ast.BinOp, ast.JoinedStr)):
                    continue
                if isinstance(node, ast.BinOp):
                    parts = [n for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
                    if not isinstance(node.op, ast.Add) or not parts:
                        continue
                    value = "X".join(p.value for p in parts)
                elif isinstance(node, ast.JoinedStr):
                    value = "X".join(v.value for v in node.values if isinstance(v, ast.Constant))
                else:
                    value = node.value if isinstance(node.value, str) else ""
                for match in re.finditer(r"dispatch (ph-[a-z-]+)((?: [a-z_]+=\S*)*)", value):
                    seen += 1
                    with self.subTest(source=source.name, text=match[0]):
                        self.assertIn(match[1] + ".yml", allowed)
                        if match[1] + ".yml" in dispatch_inputs:
                            self.assertLessEqual(set(re.findall(r" ([a-z_]+)=", match[2])), set(dispatch_inputs[match[1] + ".yml"]))
        self.assertGreater(seen, 5)

    def test_rendered_instance_lints_clean(self):
        for tool in ("actionlint", "zizmor"):
            self.assertTrue(shutil.which(tool), tool + " is required")
        with tempfile.TemporaryDirectory() as directory:
            files = render_instance(directory)
            optional = Path(directory) / "optional-claude.yml"
            optional.write_text(files["optional/claude.yml"])
            targets = [".github/workflows/" + name for name in template_callers() + list(callers.CALLERS)]
            self.assertEqual(len(targets), 14)
            for caller in callers.CALLERS:
                self.assertEqual([job.target for job in callers.parse(files[".github/workflows/" + caller], caller)], ["a", "b"])
            # No .github/actionlint.yaml exists in the rendered instance, so no repository configuration applies.
            result = subprocess.run(["actionlint", "-oneline", *targets, "optional-claude.yml"], cwd=directory, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            # --no-config, in a directory without zizmor.yml: the root claude.yml:41 entry cannot apply
            # by basename. https://docs.zizmor.sh/usage/ https://docs.zizmor.sh/configuration/#rules-id-ignore
            result = subprocess.run(["zizmor", "--offline", "--no-config", "optional-claude.yml"], cwd=directory, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dry_run_transcript(self):
        lines = []
        with tempfile.TemporaryDirectory() as directory:
            state_a = render_instance(directory)
        workflows = {path: text for path, text in state_a.items() if path.startswith(".github/workflows/")}
        ops_paths = [".github/workflows/" + caller for caller in callers.CALLERS]
        entries = {caller: callers.parse(state_a[".github/workflows/" + caller], caller) for caller in callers.CALLERS}
        self.assertEqual(len(workflows), 14)
        self.assertTrue(all([entry.target for entry in jobs] == ["a", "b"] for jobs in entries.values()))
        self.assertTrue(all(pin(state_a[".github/workflows/" + name]) == (A, "v0.1.0") for name in template_callers()))
        lines.append(f"T1 instance: {len(template_callers())} callers and ops entries target-a, target-b rendered at {NAMES[A]} v0.1.0")

        # T2/T3: each target's own ops entry against that target's sf-approved-sha (ADR "Shared ops SHA check").
        clock = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        for number, target, approved in ((2, "a", A), (3, "b", C)):
            outcomes = set()
            for caller, jobs in entries.items():
                entry_sha = next(job for job in jobs if job.target == target).uses.rsplit("@", 1)[1]
                mode, reason = opscheck.decide(entry_sha, {"sf-approved-sha": approved}, clock, gate_window_open=False)
                outcomes.add((mode, reason, tuple(sorted(c for c in opscheck.COMMANDS if opscheck.allowed(mode, c)))))
            self.assertEqual(len(outcomes), 1)
            mode, reason, allowed = outcomes.pop()
            if number == 2:
                self.assertEqual((mode, reason), ("normal", None))
                self.assertEqual(set(allowed), set(opscheck.COMMANDS) - {"tag-write"})
                lines.append(f"T2 target a: ops SHA check normal (sf-approved-sha {NAMES[approved]})")
            else:
                self.assertEqual(allowed, ("deallocate",))
                lines.append(f"T3 target b: ops SHA check {mode} {reason} (sf-approved-sha {NAMES[approved]}); allowed: {', '.join(allowed)}")

        production = production_files()
        self.assertEqual(len(production), 9)
        self.assertNotIn(".github/workflows/ph-host-monitor.yml", production)
        self.assertEqual(set(production) | {".github/workflows/ph-host-monitor.yml"}, {".github/workflows/" + n for n in template_callers()})
        monitor_path = ".github/workflows/ph-host-monitor.yml"
        gate = TranscriptGateTestCase()
        gate.setUp()
        try:
            def verdict(number, base, changes, text):
                result = gate.pull(base, changes)
                return result, f"T{number} {text}: {result.kind}"

            deploy = ".github/workflows/ph-deploy.yml"
            result, t4 = verdict(4, workflows, {deploy: renovate(workflows[deploy], X, "v0.2.0")},
                                 f"ph-deploy.yml {NAMES[A]} v0.1.0 -> {NAMES[X]} v0.2.0 (Renovate shape)")
            self.assertEqual(result.kind, "bump-verified", result.reasons)
            grouped = {path: renovate(workflows[path], X, "v0.2.0") for path in production}
            result, t5 = verdict(5, workflows, grouped, f"nine production callers {NAMES[A]} -> {NAMES[X]} v0.2.0 (grouped)")
            self.assertEqual(result.kind, "bump-verified", result.reasons)
            state_t5 = dict(workflows, **grouped)
            self.assertEqual(pin(state_t5[monitor_path]), (A, "v0.1.0"))
            t5 += f"; ph-host-monitor.yml stays {NAMES[A]}"

            follow_up = renovate(state_t5[monitor_path], X, "v0.2.0")
            result, t7 = verdict(7, state_t5, {monitor_path: follow_up}, f"ph-host-monitor.yml {NAMES[A]} -> {NAMES[X]} before handoff")
            self.assertEqual(result.kind, "blocked")
            self.assertIn(bump.MONITOR_REASON, result.reasons)

            fields = handoff.load(handoff.manifest("a", X, "v0.2.0", SOURCE))
            handed = handoff.apply({caller: state_t5[".github/workflows/" + caller] for caller in callers.CALLERS},
                                   fields["target"], fields["sha"], fields["tag"], fields["source"])
            changes = {".github/workflows/" + caller: text for caller, text in handed.items()}
            result, t8 = verdict(8, state_t5, changes, f"handoff manifest target {fields['target']} -> {NAMES[fields['sha']]} {fields['tag']}")
            self.assertEqual(result.kind, "bump-verified", result.reasons)
            self.assertEqual({call.args for call in gate.ops_check.call_args_list}, {("a", caller, X) for caller in callers.CALLERS})
            state_t8 = dict(state_t5, **changes)
            for caller in callers.CALLERS:
                pins = {job.target: job.uses.rsplit("@", 1)[1] for job in callers.parse(state_t8[".github/workflows/" + caller], caller)}
                self.assertEqual(pins, {"a": X, "b": A})

            result, t9 = verdict(9, state_t8, {monitor_path: follow_up}, f"ph-host-monitor.yml {NAMES[A]} -> {NAMES[X]} after handoff")
            self.assertEqual(result.kind, "bump-verified", result.reasons)
            state_t9 = dict(state_t8, **{monitor_path: follow_up})

            later = {path: renovate(state_t9[path], Y, "v0.3.0") for path in production}
            result, _ = verdict(11, state_t9, later, "release Y")
            self.assertEqual(result.kind, "bump-verified", result.reasons)
            state_t11 = dict(state_t9, **later)
            self.assertEqual(pin(state_t11[monitor_path]), (X, "v0.2.0"))
            self.assertTrue(all(pin(state_t11[path]) == (Y, "v0.3.0") for path in production))
            t11 = f"T11 release {NAMES[Y]} v0.3.0 (grouped): nine production callers -> {NAMES[Y]}; ph-host-monitor.yml stays {NAMES[X]}"
        finally:
            gate.doCleanups()

        # T6 and T10 run the monitor code against the T5 and T9 default-branch heads.
        watch = test_ph_host_monitor.HostMonitorTests("test_workflow_shapes")
        watch.setUp()
        try:
            head = test_ph_plan.BASE
            watch.add_target_b()
            for path, text in state_t5.items():
                watch.put(head, path, text)
            watch.runs.clear()
            watch.job_context(sha=A, repository=SOURCE)
            watch.add_run(1, "ph-deploy.yml", state="waiting", job_id="deploy", event="push", job_name="run / deploy", title="ph-deploy  run")
            watch.add_run(2, "ph-power.yml", action="stop", state="pending")
            self.assertEqual(watch.run_monitor(), 0, watch.error)
            self.assertIn("write mode: active", watch.status_text)
            # #104: a push run names no target, so the reaper reports it and never cancels it.
            self.assertEqual(watch.writes("/cancel"), [])
            self.assertIn("run-1 target not resolved as", watch.status_text)
            self.assertEqual(pin(state_t5[deploy]), (X, "v0.2.0"))
            t6 = (f"T6 ph-host-monitor at {NAMES[A]} while push ph-deploy {NAMES[pin(state_t5[deploy])[0]]} waits: "
                  + ("write mode active" if "write mode: active" in watch.status_text else "write mode report-only"))

            for path, text in state_t9.items():
                watch.put(head, path, text)
            modes = []
            for sha in (X, Y):
                watch.job_context(sha=sha, repository=SOURCE)
                with mock.patch.object(monitor, "now", return_value=test_ph_plan.CLOCK):
                    reconciler = monitor.Monitor(sleep=lambda seconds: None)
                    reconciler.defaults()
                    reconciler.sha_gate()
                self.assertEqual(reconciler.failures, [])
                modes.append(reconciler.lines[-1].removeprefix("write mode: "))
                self.assertEqual(reconciler.write_enabled, sha == X)
            t10 = f"T10 ph-host-monitor at {NAMES[X]}: write mode {modes[0]}; at candidate {NAMES[Y]}: write mode {modes[1]}"
            self.assertTrue(watch.alerts_of("monitor-report-only"))
        finally:
            watch.doCleanups()

        lines += [t4, t5, t6, t7, t8, t9, t10, t11]
        print("\n".join(lines))
        self.assertEqual(lines, [
            "T1 instance: 10 callers and ops entries target-a, target-b rendered at A v0.1.0",
            "T2 target a: ops SHA check normal (sf-approved-sha A)",
            "T3 target b: ops SHA check refuse sha-mismatch (sf-approved-sha C); allowed: deallocate",
            "T4 ph-deploy.yml A v0.1.0 -> X v0.2.0 (Renovate shape): bump-verified",
            "T5 nine production callers A -> X v0.2.0 (grouped): bump-verified; ph-host-monitor.yml stays A",
            "T6 ph-host-monitor at A while push ph-deploy X waits: write mode active",
            "T7 ph-host-monitor.yml A -> X before handoff: blocked",
            "T8 handoff manifest target a -> X v0.2.0: bump-verified",
            "T9 ph-host-monitor.yml A -> X after handoff: bump-verified",
            "T10 ph-host-monitor at X: write mode active; at candidate Y: write mode report-only",
            "T11 release Y v0.3.0 (grouped): nine production callers -> Y; ph-host-monitor.yml stays X",
        ])

    def test_docs_record_template_and_monitor_split(self):
        adr = (ROOT / "docs/adr/0001-azure-deployment.md").read_text()
        block = adr.split("**Instance template**", 1)[1].split("```text", 1)[1].split("```", 1)[0]
        self.assertTrue("optional/claude.yml" in block, "template block")
        self.assertFalse(".github/workflows/claude.yml       # optional bot review" in adr, "old template line")
        row = next(line for line in adr.splitlines() if line.startswith("| `ph-host-monitor`"))
        self.assertIn("every 15 minutes", row)
        self.assertIn("monitor-report-only", row)
        self.assertFalse("separate `workflow_run` completion monitor" in adr, "decision 15 bullet")
        upgrades = adr.split("## Upgrades", 1)[1].split("\n## ", 1)[0]
        item = next(line for line in upgrades.splitlines() if "grouped into one PR per release" in line)
        self.assertIn("nine", item)
        self.assertIn("ph-host-monitor", item)
        residual = adr.split("**The public repo:**", 1)[1].split("\n\n", 1)[0]
        self.assertNotRegex(residual, r"`actions: write` in ph-host-monitor[,;.]")
        self.assertTrue("handed-off" in residual, "public-repo residual")
        renovate_readme = (ROOT / "renovate/README.md").read_text()
        self.assertTrue("nine" in renovate_readme, "renovate README")
        for name in production_files():
            self.assertTrue(name.rsplit("/", 1)[1] in renovate_readme, name)
        self.assertFalse("PR13 must remove" in (TOOLS / "README.md").read_text(), "tools README")
        template_readme = (TEMPLATE / "README.md").read_text()
        for word in ("/claude", "UTC", "SF_CLAUDE_ACTORS", "JSON array"):
            self.assertTrue(word in template_readme, word)

    def test_readme_commands_parse(self):
        def commands(text):
            found = re.findall(r"`(sf-bootstrap\.sh [^`]+)`", text)
            found += [line.strip() for line in text.splitlines() if line.strip().startswith("sf-bootstrap.sh ")]
            return found

        template = commands((TEMPLATE / "README.md").read_text())
        added = [c for c in commands((TOOLS.parent / "bootstrap/README.md").read_text()) if "--release-sha" in c]
        self.assertTrue([c for c in template if c.startswith("sf-bootstrap.sh init") and "--source-repo" in c and "--release-sha" in c])
        self.assertTrue(added)
        for command in template + added:
            with self.subTest(command=command):
                arguments = bootstrap.parser().parse_args(shlex.split(command)[1:])
                if arguments.mode == "init":
                    for flag in INIT_FLAGS:
                        self.assertTrue(getattr(arguments, flag), flag)


if __name__ == "__main__":
    unittest.main()
