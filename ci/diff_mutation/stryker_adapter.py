"""Plan mutations in source-only projects, then run node:test in fresh Linux namespaces."""

import hashlib
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import time

from . import GateError
from .adapters import Adapter, BOTH_TIERS, Gap, Inspection, Mutant

TOOLS = Path(__file__).with_name("stryker")
SWITCH = b"if (ns.activeMutant === id)"
KEY = re.compile(r"(.+)::js#([0-9a-f]{16})-([0-9a-f]{16})")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class Stryker(Adapter):
    language = "javascript"
    level = "line-scoped"
    tests = ["node", "--test", "--test-concurrency=1", "--test-reporter=/reporter.mjs"]
    suffixes = (".js", ".ts", ".mjs", ".mts", ".cjs", ".cts")

    def valid_key(self, key):
        return KEY.fullmatch(key) is not None

    def in_scope(self, key, inspections, deleted):
        path, anchor, _ = KEY.fullmatch(key).groups()
        return path in deleted or any(found.path == path and anchor in found.units for found in inspections)

    def inspect(self, change):
        source = change.head.decode("utf-8")
        old = (change.base or b"").decode("utf-8")
        if re.search(r"Stryker\s+disable", source, re.I):
            raise GateError(f"{change.path}: remove the Stryker disable directive before running the gate")
        # A // line inside a template, continued string or block comment can be data.
        comments = (*change.added, *change.removed)
        if (comments and all(re.fullmatch(r"[ \t]*//[ \t]+[\w .,!?'-]*", line) for line in comments)
                and not any(marker in old + source for marker in ("<", "`", "\\", "/*", "\r", "\u2028", "\u2029"))
                and not re.search(r"sourceMappingURL|sourceURL|istanbul|c8 ignore|v8 ignore|eslint|prettier|biome|deno-lint", str(comments), re.I)):
            return Inspection(change.path, unchanged="only plain line comments changed")
        lines = source.split("\n")
        ranges = frozenset((max(1, start), min(end, len(lines))) for start, end in change.ranges)
        anchors = frozenset(digest(line) for line in comments)
        return Inspection(change.path, changed=ranges, units=anchors, before=source)

    def prepare(self, context):
        if not shutil.which("bwrap"):
            raise GateError("install bubblewrap on the Linux runner to isolate JavaScript tests")
        context.node = Path(shutil.which("node") or "/missing/node").resolve()
        tool = context.folder / "tool"
        tool.mkdir()
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(TOOLS / name, tool / name)
        context.execute(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], tool, "install StrykerJS")
        context.binary = str(tool / "node_modules/@stryker-mutator/core/bin/stryker.js")
        context.versions["node"] = context.execute([str(context.node), "--version"], tool, "Node version").strip()
        context.versions["stryker"] = json.loads((tool / "package.json").read_text())["dependencies"]["@stryker-mutator/core"]
        context.variants = {}

    def plan(self, context, inspections):
        mutants, gaps = [], []
        for found in inspections:
            for start, end in sorted(found.changed):
                # Only one literal file in each project. Consumer config, plugins and reports cannot be discovered.
                with TemporaryDirectory(dir=context.folder) as directory:
                    folder = Path(directory)
                    name = "source" + Path(found.path).suffix
                    (folder / name).write_bytes(found.before.encode())
                    config = {"testRunner": "command", "commandRunner": {"command": "true"}, "coverageAnalysis": "off",
                              "plugins": [], "reporters": ["json"], "jsonReporter": {"fileName": "plan.json"},
                              "ignoreStatic": False, "disableTypeChecks": False, "concurrency": 1, "cleanTempDir": False}
                    (folder / "config.json").write_text(json.dumps(config))
                    context.execute([str(context.node), context.binary, "run", "config.json", "--mutate",
                                     f"{name}:{start}-{end}"], folder, "Stryker mutation plan")
                    report = json.loads((folder / "plan.json").read_text())
                    section = "\n".join(found.before.split("\n")[start - 1:end])
                    gap = Gap(found.path, f"range#{digest(section)}", f"lines {start}-{end} gave no mutants", BOTH_TIERS)
                    if report["schemaVersion"] == "1.0" and report["files"] == {}:
                        gaps.append(gap)
                        continue
                    if report["schemaVersion"] != "1.0" or set(report["files"]) != {name}:
                        raise GateError("unexpected Stryker plan format or file list")
                    file = report["files"][name]
                    if file["source"] != found.before:
                        raise GateError("Stryker planned mutations of a different source file")
                    scoped = []
                    if file["mutants"]:
                        instrumented, = (folder / ".stryker-tmp").glob(f"sandbox-*/{name}")
                        content = instrumented.read_bytes()
                        if content.count(SWITCH) != 1:
                            raise GateError("unknown Stryker mutation switch")

                    for row in file["mutants"]:
                        line = row["location"]["start"]["line"]
                        last = row["location"]["end"]["line"]
                        if not start <= line <= last <= end:
                            raise GateError("Stryker planned a mutant outside the requested range")
                        if row["status"] != "Survived":
                            raise GateError(f"{found.path}: unexpected Stryker plan status {row['status']}")
                        lines = found.before.split("\n")
                        anchor = digest(lines[line - 1])
                        identity = json.dumps([row["mutatorName"], row["replacement"], row["location"]["start"]["column"],
                                               row["location"]["end"]["column"], lines[line - 1:last]])
                        key = f"{found.path}::js#{anchor}-{digest(identity)}"
                        if key in context.variants or (key in context.config.accepted and lines.count(lines[line - 1]) > 1):
                            raise GateError(f"{found.path}: ambiguous Stryker mutant key {key}")
                        scoped.append(Mutant(key, found.path, anchor, line, row["mutatorName"]))
                        if not re.fullmatch(r"[0-9]+", row["id"]):
                            raise GateError("unknown Stryker mutation switch")
                        # Freeze the selected switch before tests start. No test environment flag can select a mutant.
                        context.variants[key] = (content, row["id"])

                    mutants.extend(scoped)
                    if not scoped:
                        gaps.append(gap)
        return mutants, gaps

    def run(self, context, mutants):
        if not mutants:
            return {}
        exported = context.folder / "exported"
        context.repository.export(context.head, exported)
        if (exported / "node_modules").exists() or (exported / "node_modules").is_symlink():
            raise GateError("remove committed node_modules and install dependencies with javascript-setup")
        if context.options.javascript_setup:
            with TemporaryDirectory(dir=context.folder) as directory:
                setup = Path(directory)
                shutil.copytree(exported, setup, dirs_exist_ok=True, symlinks=True)
                context.execute(self.command(context, setup, ["bash", "-ec", context.options.javascript_setup], setup=True),
                                context.folder, "consumer JavaScript setup")
                modules = setup / "node_modules"
                if modules.is_symlink() or not modules.is_dir():
                    raise GateError("javascript-setup must install a local node_modules directory")
                shutil.copytree(modules, exported / "node_modules", symlinks=True)
        with TemporaryDirectory(dir=context.folder) as directory:
            workspace = Path(directory)
            shutil.copytree(exported, workspace, dirs_exist_ok=True, symlinks=True)
            status, answer = context.execute.attempt(self.command(context, workspace, self.tests), context.folder,
                                                     "node --test on original source")
            if status != 0 or answer.strip() != "passed":
                context.execute.show("node --test on original source", answer)
                raise GateError("before mutation: node --test must run a passing registered test on original source. "
                                "Use node:test on Node 24. Jest and Vitest require separate adapters.")
        outcomes = {}
        for mutant in mutants:
            content, active = context.variants[mutant.key]
            control = content.replace(SWITCH, b"if (false)")
            variant = content.replace(SWITCH, f'if ("{active}" === id)'.encode())
            for phase in ("before", "mutant", "after"):
                with TemporaryDirectory(dir=context.folder) as directory:
                    workspace = Path(directory)
                    shutil.copytree(exported, workspace, symlinks=True, dirs_exist_ok=True)
                    (workspace / mutant.path).write_bytes(variant if phase == "mutant" else control)
                    command = self.command(context, workspace, self.tests)
                    started = time.monotonic()
                    status, output = context.execute.attempt(command, context.folder, "node --test",
                                                             limit if phase == "mutant" else None)
                    if phase == "before":
                        limit = 10 + 10 * (time.monotonic() - started)
                    if status is None:
                        outcome = "timeout"
                    elif status == 0 and output.strip() == "passed":
                        outcome = "survived"
                    elif status == 1 and output.strip() == "assertion":
                        outcome = "killed"
                    else:
                        outcome = "runtime_error"
                    if phase == "mutant":
                        outcomes[mutant.key] = outcome
                    elif outcome != "survived":
                        context.execute.show("node --test", output)
                        raise GateError(f"{phase} mutant: node --test must run a passing node:test suite. "
                                        "Use registered tests and Node 24. Jest and Vitest are unsupported.")
        return outcomes

    @staticmethod
    def command(context, folder, argv, setup=False):
        # No host home, runner files, Docker socket or gate checkout. Setup gets network access for dependencies.
        args = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(context.node.parents[1]), "/node",
                "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--setenv", "HOME", "/tmp",
                "--setenv", "PATH", "/node/bin:/usr/bin:/bin", "--bind", str(folder), "/project", "--chdir", "/project"]
        if setup:
            args += ["--share-net", "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf",
                     "--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs"]
        else:
            args += ["--ro-bind", str(TOOLS / "reporter.mjs"), "/reporter.mjs"]
        return [*args, "--", *argv]
