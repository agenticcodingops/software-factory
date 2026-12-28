"""Plan mutations in source-only projects, then run node:test in fresh Linux namespaces."""

from collections import Counter
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import time

from . import GateError
from .adapters import Adapter, ONLY_T3, Gap, Inspection, Mutant

TOOLS = Path(__file__).with_name("stryker")
SWITCH = b"if (ns.activeMutant === id)"
KEY = re.compile(r"(.+)::js#(([0-9a-f]{16})(?:~[1-9][0-9]*of[1-9][0-9]*)?)-([0-9a-f]{16})")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def line_anchors(text):
    """Name each line by its text. Equal lines also get their number and how many there are, so a new equal line,
    wherever it stands, cannot take over an entry that was accepted for another one."""
    lines = text.split("\n")
    counts, seen, anchors = Counter(lines), Counter(), {}
    for number, line in enumerate(lines, 1):
        seen[line] += 1
        anchors[number] = digest(line) + (f"~{seen[line]}of{counts[line]}" if counts[line] > 1 else "")
    return anchors


@dataclass(frozen=True)
class Script(Inspection):
    source: str = ""
    hunks: tuple = ()
    anchors: dict = field(default_factory=dict)
    texts: frozenset = frozenset()  # the digests of all added and removed lines


def merged_ranges(ranges, size):
    merged = []
    for first, last in sorted(ranges):
        first, last = max(1, first), min(size, last)
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        elif first <= last:
            merged.append((first, last))
    return frozenset(merged)


class Stryker(Adapter):
    language = "javascript"
    level = "line-scoped"
    tests = ["node", "--test", "--test-concurrency=1", "--test-reporter=/reporter.mjs"]
    suffixes = (".js", ".ts", ".mjs", ".mts", ".cjs", ".cts")

    def valid_key(self, key):
        return KEY.fullmatch(key) is not None

    def in_scope(self, key, inspections, deleted):
        path, anchor, text, _ = KEY.fullmatch(key).groups()
        # In scope: a changed line, and an entry whose line no longer exists or has another number of equal lines.
        return path in deleted or any(
            found.path == path and (anchor in found.units or text in found.texts and anchor not in found.anchors.values())
            for found in inspections)

    def inspect(self, change):
        source = change.head.decode("utf-8")
        old = (change.base or b"").decode("utf-8")
        if re.search(r"Stryker\s+disable", source, re.I):
            raise GateError(f"{change.path}: remove the Stryker disable directive before running the gate")
        if any(re.search(r"\r(?!\n)|[\u2028\u2029]", text) for text in (old, source)):
            raise GateError(f"{change.path}: use LF or CRLF. A lone CR, U+2028 or U+2029 disagrees with Git line numbers")
        anchors = line_anchors(source)
        old_lines, lines = old.split("\n"), source.split("\n")
        added = {line for _, _, start, size in change.hunks for line in range(start, start + size)}
        removed = {line for start, size, _, _ in change.hunks for line in range(start, start + size)}
        texts = {digest(lines[line - 1]) for line in added} | {digest(old_lines[line - 1]) for line in removed}
        return Script(change.path, changed=merged_ranges(change.ranges, len(lines)), units=frozenset(anchors[line] for line in added),
                      before=old, source=source, hunks=change.hunks, anchors=anchors, texts=frozenset(texts))

    def prepare(self, context):
        context.node = Path(shutil.which("node") or "/missing/node").resolve()
        tool = context.folder / "tool"
        tool.mkdir()
        for name in ("package.json", "package-lock.json", "syntax.cjs"):
            shutil.copyfile(TOOLS / name, tool / name)
        context.execute(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], tool, "install StrykerJS")
        context.binary = str(tool / "node_modules/@stryker-mutator/core/bin/stryker.js")
        context.versions["node"] = context.execute([str(context.node), "--version"], tool, "Node version").strip()
        context.versions["stryker"] = json.loads((tool / "package.json").read_text())["dependencies"]["@stryker-mutator/core"]
        context.variants = {}
        context.etc = context.folder / "etc"
        context.etc.mkdir()
        (context.etc / "hosts").write_text("127.0.0.1 localhost\n::1 localhost\n")
        (context.etc / "passwd").write_text(f"tester:x:{os.getuid()}:{os.getgid()}:Test user:/tmp:/bin/sh\n")
        (context.etc / "nsswitch.conf").write_text("hosts: files\npasswd: files\n")

    def plan(self, context, inspections):
        mutants, gaps, context.words = [], [], {}
        for found in inspections:
            tool = context.folder / "tool"
            command = [str(context.node), "--disable-warning=ExperimentalWarning", str(tool / "syntax.cjs")]
            revisions = {"path": found.path, "base": found.before, "head": found.source, "hunks": found.hunks}
            syntax = json.loads(context.execute(command, tool, "parse JavaScript", stdin=json.dumps(revisions)))
            hunks = syntax["hunks"]
            context.words[found.path] = syntax["words"]
            if syntax["same"] or not hunks:
                context.unchanged[found.path] = "only comments or layout changed"
                continue
            lines = found.source.split("\n")
            anchors = found.anchors
            statements = {tuple(row) for row in syntax["removed"]}  # an exported function is two statements in one place
            for first, last in sorted(row for row in statements if not any(
                    other != row and other[0] <= row[0] and row[1] <= other[1] for other in statements)):
                statement = "\n".join(found.before.split("\n")[first - 1:last]).strip()
                gaps.append(Gap(found.path, f"removed#{digest(statement)}", f"old line {first}: {statement[:160]}", removed=True))
            added = {line for _, _, start, size in hunks for line in range(start, start + size)}
            executable = set()
            for number in sorted(added):
                kind = syntax["lines"].get(str(number))
                if kind == "code" and not syntax["onlyTypes"]:
                    executable.add(number)
                elif kind:
                    label = "type" if syntax["onlyTypes"] else kind
                    gaps.append(Gap(found.path, f"line#{anchors[number]}", f"line {number}: {label}"))
            old_lines, kinds = found.before.split("\n"), syntax["lines"]
            listed = {line for first, last in syntax["removed"] for line in range(first, last + 1)}
            if not executable and not syntax["onlyTypes"] and not syntax["removed"] and not any(kinds.get(str(n)) for n in added):
                # A punctuation-only edit can change the tree through automatic semicolon insertion.
                if not syntax["oldKinds"]:
                    executable.add(min(added) if added else min(start for start, _ in found.changed))
            selected = []
            for first, size, start, head_size in hunks:
                new = range(start, start + head_size)
                if executable.intersection(new):
                    selected.append((start, start + head_size - 1))
                    continue
                if any(kinds.get(str(line)) == "code" for line in new) or syntax["onlyTypes"]:
                    continue
                lost = False
                for line in range(first, first + size):
                    kind = syntax["oldKinds"].get(str(line))
                    if kind == "code":
                        lost = True
                    if not kind or line in listed or kind != "code" and any(kinds.get(str(number)) for number in new):
                        continue
                    text = old_lines[line - 1].strip()[:160] if kind == "code" else kind
                    gaps.append(Gap(found.path, f"removed#{digest(old_lines[line - 1])}", f"old line {line}: {text}", removed=True))
                if lost:
                    # Code went and none came in its place, also when a comment stands there now: mutate its neighbours.
                    selected.append((start - 1, start + head_size) if head_size else (start, start + 1))
            if executable and not selected:  # that punctuation-only edit, when it only removed lines
                selected = [(min(executable), min(executable) + 1)]
            if not selected:
                context.unchanged[found.path] = "only imports, types or layout changed"
                continue
            touched = set()
            for start, end in sorted(merged_ranges(selected, len(lines))):
                scoped = self.range_plan(context, found, start, end, lines, anchors, kinds)
                mutants.extend(scoped)
                touched.update(mutant.line for mutant in scoped)
            for line in sorted(executable - touched):
                label = f"line {line} gave no mutants: {lines[line - 1].strip()[:160]}"
                gaps.append(Gap(found.path, f"line#{anchors[line]}", label, lines=(line,)))
        return mutants, gaps

    @staticmethod
    def range_plan(context, found, start, end, lines, anchors, kinds):
        # Only one literal file in each project. Consumer config, plugins and reports cannot be discovered.
        with TemporaryDirectory(dir=context.folder) as directory:
            folder = Path(directory)
            name = "source" + Path(found.path).suffix
            (folder / name).write_bytes(found.source.encode())
            config = {"testRunner": "command", "commandRunner": {"command": "true"}, "coverageAnalysis": "off",
                      "plugins": [], "reporters": ["json"], "jsonReporter": {"fileName": "plan.json"},
                      "ignoreStatic": False, "disableTypeChecks": False, "concurrency": 1, "cleanTempDir": False}
            (folder / "config.json").write_text(json.dumps(config))
            context.execute([str(context.node), context.binary, "run", "config.json", "--mutate",
                             f"{name}:{start}-{end}"], folder, "Stryker mutation plan")
            report = json.loads((folder / "plan.json").read_text())
            if report["schemaVersion"] == "1.0" and report["files"] == {}:
                return []
            if report["schemaVersion"] != "1.0" or set(report["files"]) != {name}:
                raise GateError("unexpected Stryker plan format or file list")
            file = report["files"][name]
            if file["source"] != found.source:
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
                if kinds.get(str(line)) in ("import", "type"):
                    continue
                anchor = anchors[line]
                identity = json.dumps([row["mutatorName"], row["replacement"], row["location"]["start"]["column"],
                                       row["location"]["end"]["column"], lines[line - 1:last]])
                key = f"{found.path}::js#{anchor}-{digest(identity)}"
                if key in context.variants:
                    raise GateError(f"{found.path}: ambiguous Stryker mutant key {key}")
                scoped.append(Mutant(key, found.path, anchor, line, row["mutatorName"]))
                if not re.fullmatch(r"[0-9]+", row["id"]):
                    raise GateError("unknown Stryker mutation switch")
                # Freeze the selected switch before tests start. No test environment flag can select a mutant.
                context.variants[key] = (content, row["id"])

            return scoped

    def settle(self, context, gaps):
        coverage = self.baseline(context, coverage=True)
        settled = []
        for gap in gaps:
            place = context.words.get(gap.path, {}).get(str(gap.lines[0]))
            ran = place is not None and any(start <= place < end for start, end in coverage.get(gap.path, ()))
            settled.append(replace(gap, fails=() if ran else ONLY_T3, code=gap.code + (" (ran)" if ran else " (not run)")))
        return settled

    def baseline(self, context, coverage=False):
        exported = context.folder / "exported"
        context.repository.export(context.head, exported)
        if any(exported.rglob("node_modules")):
            raise GateError("remove committed node_modules and install dependencies with javascript-setup")
        if context.options.javascript_setup:
            with TemporaryDirectory(dir=context.folder) as directory:
                setup = Path(directory)
                shutil.copytree(exported, setup, dirs_exist_ok=True, symlinks=True)
                context.execute(self.command(context, setup, ["bash", "-ec", context.options.javascript_setup], setup=True),
                                context.folder, "consumer JavaScript setup")
                self.copy_dependencies(setup, exported)
        with TemporaryDirectory(dir=context.folder) as directory:
            workspace = Path(directory)
            shutil.copytree(exported, workspace, dirs_exist_ok=True, symlinks=True)
            status, answer = context.execute.attempt(self.command(context, workspace, self.tests, coverage=coverage),
                                                     context.folder, "node --test on original source")
            verdict, _, payload = answer.partition("\n")
            if status != 0 or verdict != "passed":
                context.execute.show("node --test on original source", answer[:4000])
                raise GateError("before mutation: node --test needs a passing registered test on Node 24. "
                                "See the control log. Tests have no external network. Exclude unsupported runners with a reason.")
            return json.loads(payload) if coverage else {}

    def run(self, context, mutants):
        if not mutants:
            return {}
        exported = context.folder / "exported"
        if not exported.exists():
            self.baseline(context)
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
                    elif status == 0 and output.partition("\n")[0] == "passed":
                        outcome = "survived"
                    elif status == 1 and output.partition("\n")[0] == "failed test":
                        outcome = "killed"
                    else:
                        outcome = "runtime_error"
                    if phase == "mutant":
                        outcomes[mutant.key] = outcome
                    elif outcome != "survived":
                        context.execute.show("node --test", output[:4000])
                        raise GateError(f"{phase} mutant: node --test must run a passing node:test suite. "
                                        "See the control log. Tests have no external network.")
        return outcomes

    @staticmethod
    def copy_dependencies(setup, exported):
        copied = False
        for parent, dirs, files in os.walk(setup, followlinks=False):
            if "node_modules" in files:
                raise GateError("javascript-setup must install local node_modules directories")
            if "node_modules" not in dirs:
                continue
            dirs.remove("node_modules")
            modules = Path(parent, "node_modules")
            destination = exported / modules.relative_to(setup)
            if modules.is_symlink() or destination.parent.resolve() != destination.parent or not destination.parent.is_dir():
                raise GateError("install node_modules only inside committed workspace directories")
            shutil.copytree(modules, destination, symlinks=True)
            copied = True
        if not copied:
            raise GateError("javascript-setup must install a local node_modules directory")

    @staticmethod
    def command(context, folder, argv, setup=False, coverage=False):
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
            args += ["--ro-bind", str(context.etc), "/etc", "--ro-bind", str(TOOLS / "reporter.mjs"), "/reporter.mjs"]
            if coverage:
                args += ["--setenv", "NODE_V8_COVERAGE", "/tmp/v8-coverage"]
        return [*args, "--", *argv]
