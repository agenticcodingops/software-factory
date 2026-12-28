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
KEY = re.compile(r"(.+)::js#(([0-9a-f]{16})(?:~[0-9a-f]{8}(?:~[1-9][0-9]*of[1-9][0-9]*)?)?)-([0-9a-f]{16})")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def line_anchors(text):
    """Name each line by its text. An equal line also gets the two lines with text above and below it, and when these are equal
    too, its number and how many there are. So a new line cannot take over an entry that was accepted for an equal one."""
    lines = text.split("\n")
    filled = [number for number, line in enumerate(lines, 1) if line.strip()]
    place = {number: index for index, number in enumerate(filled)}
    counts, names = Counter(lines), {}
    for number, line in enumerate(lines, 1):
        names[number] = digest(line)
        if counts[line] > 1 and number in place:
            index = place[number]
            near = filled[max(0, index - 2):index], filled[index + 1:index + 3]
            names[number] += "~" + digest(json.dumps([[lines[other - 1].strip() for other in side] for side in near]))[:8]
    counts, seen, anchors = Counter(names.values()), Counter(), {}
    for number, name in names.items():
        seen[name] += 1
        anchors[number] = name + (f"~{seen[name]}of{counts[name]}" if counts[name] > 1 and "~" in name else "")
    return anchors


@dataclass(frozen=True)
class Script(Inspection):
    source: str = ""
    hunks: tuple = ()
    anchors: dict = field(default_factory=dict)
    old_anchors: frozenset = frozenset()
    texts: frozenset = frozenset()  # the digests of all added and removed lines
    quiet: set = field(default_factory=set)  # anchors of added lines without a change of their code; plan() fills it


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
        # In scope: a line whose code changed, and an entry whose line no longer exists under this name.
        return path in deleted or any(
            found.path == path and (anchor in found.units - found.quiet if anchor in found.anchors.values()
                                    else anchor in found.old_anchors or text in found.texts) for found in inspections)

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
                      before=old, source=source, hunks=change.hunks, anchors=anchors,
                      old_anchors=frozenset(line_anchors(old).values()), texts=frozenset(texts))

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
        mutants, gaps, context.sources = [], [], {}
        for found in inspections:
            revisions = {"path": found.path, "base": found.before, "head": found.source, "hunks": found.hunks}
            syntax = json.loads(self.parser(context, "parse JavaScript", revisions))
            context.sources[found.path] = found.source
            hunks, kinds, anchors = syntax["hunks"], syntax["lines"], found.anchors
            old_lines, lines = found.before.split("\n"), found.source.split("\n")
            added = {line for _, _, start, size in hunks for line in range(start, start + size)}.union(syntax["revealed"])
            changed = {line for _, _, start, size in found.hunks for line in range(start, start + size)}
            code = {number for number in added if kinds.get(str(number)) == "code"}
            if syntax["same"] or syntax["onlyTypes"]:
                code = set()
            # The change did not touch the code of these lines, so it says nothing about an entry for them.
            found.quiet.update(anchors[line] for line in changed - code)
            if syntax["same"]:
                context.unchanged[found.path] = "only comments or layout changed"
                continue

            def gone(first, text, shown, path=found.path):
                gaps.append(Gap(path, f"removed#{digest(text)}", f"old line {first}: {shown[:160]}", removed=True))

            statements = {tuple(row) for row in syntax["removed"]}  # an exported function is two statements in one place
            for first, last in sorted(row for row in statements if not any(
                    other != row and other[0] <= row[0] and row[1] <= other[1] for other in statements)):
                statement = "\n".join(old_lines[first - 1:last]).strip()
                gone(first, statement, statement)
            listed = {line for first, last in statements for line in range(first, last + 1)}
            for number in sorted(added - code):
                kind = "type" if syntax["onlyTypes"] else kinds.get(str(number))
                if kind and str(number) in kinds:
                    gaps.append(Gap(found.path, f"line#{anchors[number]}", f"line {number}: {kind}"))
            selected = [(line, line) for line in syntax["revealed"] if line in code]
            lost = []  # places where code went and none came, also when a comment stands there now
            for first, size, start, head_size in hunks:
                new = range(start, start + head_size)
                if code.intersection(new):
                    selected.append((start, start + head_size - 1))
                elif not syntax["onlyTypes"] and not any(kinds.get(str(line)) == "code" for line in new):
                    went = [line for line in range(first, first + size) if str(line) in syntax["oldKinds"]]
                    if any(syntax["oldKinds"][str(line)] == "code" for line in went):
                        lost.append((start - 1, start + head_size) if head_size else (start, start + 1))
                    for line in went:
                        kind = syntax["oldKinds"][str(line)]
                        if line not in listed and (kind == "code" or not any(kinds.get(str(number)) for number in new)):
                            gone(line, old_lines[line - 1], old_lines[line - 1].strip() if kind == "code" else kind)
            for line, place, kind in syntax["hidden"]:  # a new comment around it
                if kind:
                    gone(line, old_lines[line - 1], old_lines[line - 1].strip() if kind == "code" else kind)
                if kind == "code":
                    lost.append((place - 1, place + 1))
            marks = set(syntax["marks"])
            for above, under in lost:  # its neighbours, across comments and empty lines
                above = next((line for line in range(above, 0, -1) if line in marks), above)
                under = next((line for line in range(under, len(lines) + 1) if line in marks), under)
                selected += [(above, above), (under, under)]
            for first, size, start, head_size in syntax["brackets"]:
                line = min(max(1, start), len(lines))
                what = lines[line - 1].strip() if head_size else f"removed {old_lines[first - 1].strip()}"
                gaps.append(Gap(found.path, f"line#{anchors[line]}", f"line {line}: a bracket or semicolon moved, and no mutant can "
                                f"check what that changes: {what[:160]}", ONLY_T3))
                selected.append((line, min(line + (0 if head_size else 1), len(lines))))
            if not selected:
                context.unchanged[found.path] = "only imports, types or layout changed"
                continue
            touched = set()
            for start, end in sorted(merged_ranges(selected, len(lines))):
                scoped = self.range_plan(context, found, start, end, lines, anchors, kinds)
                mutants.extend(scoped)
                touched.update(mutant.line for mutant in scoped)
            for line in sorted(code - touched):
                label = f"line {line} gave no mutants: {lines[line - 1].strip()[:160]}"
                gaps.append(Gap(found.path, f"line#{anchors[line]}", label, lines=(line,)))
        return mutants, gaps

    @staticmethod
    def parser(context, name, request):
        tool = context.folder / "tool"
        return context.execute([str(context.node), "--disable-warning=ExperimentalWarning", str(tool / "syntax.cjs")], tool, name,
                               stdin=json.dumps(request))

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
        """Put counters into the changed lines, run the tests once more, and see which lines ran."""
        exported = self.baseline(context)
        wanted = {path: sorted({gap.lines[0] for gap in gaps if gap.path == path}) for path in sorted({gap.path for gap in gaps})}
        counters = {}
        with TemporaryDirectory(dir=context.folder) as directory, TemporaryDirectory(dir=context.folder) as ran:
            workspace = Path(directory)
            shutil.copytree(exported, workspace, dirs_exist_ok=True, symlinks=True)
            for number, (path, lines) in enumerate(wanted.items()):
                request = {"path": path, "head": context.sources[path], "probe": lines, "number": number}
                answer = json.loads(self.parser(context, "add counters", request))
                (workspace / path).write_bytes(answer["source"].encode())
                counters.update({(path, int(line)): {f"{number}:{unit}" for unit in units} for line, units in answer["lines"].items()})
            # Read from the file that is open since before the tests, not from the path: a test can put a pipe or a link there.
            with open(Path(ran, "lines"), "x+b") as record:
                status, output = context.execute.attempt(self.command(context, workspace, self.tests, ran=ran), context.folder,
                                                         "node --test with counters")
                record.seek(0)
                seen = set(record.read(10_000_000).decode("utf-8", "replace").split())
            if status != 0 or output.partition("\n")[0] != "passed":
                context.execute.show("node --test with counters", output[:4000])
                raise GateError("node --test passes, but not when the gate adds counters to the changed lines. See the log. "
                                "A test must not compare the source text of a function or the value of NODE_OPTIONS.")
        settled = []
        for gap in gaps:
            units = counters[gap.path, gap.lines[0]]
            done = bool(units) and units <= seen
            settled.append(replace(gap, fails=() if done else ONLY_T3, code=gap.code + (" (ran)" if done else " (not run)")))
        return settled

    def baseline(self, context):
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
            status, answer = context.execute.attempt(self.command(context, workspace, self.tests), context.folder,
                                                     "node --test on original source")
            if status != 0 or answer.partition("\n")[0] != "passed":
                context.execute.show("node --test on original source", answer[:4000])
                raise GateError("before mutation: node --test needs a passing registered test on Node 24. See the control log. If a "
                                "package is missing there, install it with javascript-setup, for example npm ci --ignore-scripts. "
                                "Tests have no external network. Exclude unsupported runners with a reason.")
        return exported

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
                        if outcome == "runtime_error":
                            context.execute.show(f"node --test with a mutant in line {mutant.line}", output[:2000])
                    elif outcome != "survived":
                        context.execute.show("node --test", output[:4000])
                        raise GateError(f"{phase} mutant: node --test must run a passing node:test suite. "
                                        "See the control log. Tests have no external network. If an import by name from a CommonJS file "
                                        "fails there, see the limits in ci/diff-mutation.md.")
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
    def command(context, folder, argv, setup=False, ran=None):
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
            if ran:
                args += ["--bind", ran, "/ran", "--ro-bind", str(TOOLS / "counters.cjs"), "/counters.cjs",
                         "--setenv", "NODE_OPTIONS", "--require=/counters.cjs"]
        return [*args, "--", *argv]
