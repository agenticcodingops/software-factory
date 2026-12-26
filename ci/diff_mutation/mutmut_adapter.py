"""Python, with mutmut 3. mutmut names its mutants for each function, so the gate selects whole functions.

The facts about mutmut in this file were read from the version in ci/requirements-mutation.txt.
"""

import ast
from collections import Counter
import copy
import difflib
import hashlib
import io
import json
from pathlib import Path
import re
import tokenize
import tomllib

from . import GATE, GateError, risk_map
from .adapters import Adapter, Inspection, Mutant

REQUIREMENTS = GATE / "ci/requirements-mutation.txt"
SEPARATOR = "ǁ"  # mutmut writes x_function, and xǁClassǁmethod
KEY = re.compile(r"(?P<module>.+)\.(?P<unit>x[_ǁ][^.#]+?)__mutmut_\d+#[0-9a-f]{8}")
# mutmut/stats.py. Any other status means that something else than a test ended the run of the mutant.
OUTCOMES = {**dict.fromkeys((1, 3), "killed"), 0: "survived", **dict.fromkeys((5, 33), "no_coverage"), 34: "ignored",
            **dict.fromkeys((36, 24, -24, 152, 255), "timeout"), 37: "compile_error"}
# Comments that tell a tool to look away (ADR 0002: such an edit is not a comment-only edit).
STEERING = re.compile(r"pragma|noqa|type:|nosec|nosemgrep|(?:pylint|mypy|pyright|ruff|flake8|isort|fmt|yapf)\s*:", re.IGNORECASE)


def module_name(path):
    return f"{path.removesuffix('.py').replace('/', '.').removeprefix('src.')}.".replace(".__init__.", ".").removesuffix(".")


def _comments(text):
    try:
        return [(token.start, token.string) for token in tokenize.generate_tokens(io.StringIO(text).readline)
                if token.type == tokenize.COMMENT]
    except (tokenize.TokenError, SyntaxError) as error:
        raise GateError(f"cannot read the comments: {error}") from None


class _Source:
    """A Python file as mutmut sees it: functions and methods at the top level, and the rest."""

    def __init__(self, text):
        tree = ast.parse(text)
        for node in ast.walk(tree):
            # A docstring is text for a reader. mutmut does not mutate it either.
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and ast.get_docstring(node, clean=False) is not None:
                node.body = node.body[1:] or [ast.Pass()]
        self.units, self.spans = {}, {}
        rest = copy.copy(tree)
        rest.body = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                shell = copy.copy(node)
                shell.body = [child for child in node.body if not self._unit(child, node.name)]
                rest.body.append(shell)
            elif not self._unit(node, None):
                rest.body.append(node)
        self.rest = rest.body
        self.steering = Counter(comment for _, comment in _comments(text) if STEERING.search(comment))

    def _unit(self, node, owner):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        name = f"x{SEPARATOR}{owner}{SEPARATOR}{node.name}" if owner else f"x_{node.name}"
        self.units[name] = self.units.get(name, "") + ast.dump(node)
        first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        self.spans.setdefault(name, []).append((first, node.end_lineno))
        return True

    def overlapping(self, ranges):
        return {name for name, spans in self.spans.items()
                if any(first <= last_changed and first_changed <= last
                       for first, last in spans for first_changed, last_changed in ranges)}

    def outside(self, ranges, text):
        """List the changed lines with code that no function holds."""
        inside = {line for spans in self.spans.values() for first, last in spans for line in range(first, last + 1)}
        lines = text.split("\n")
        return tuple(number for first, last in ranges for number in range(first, min(last, len(lines)) + 1)
                     if number not in inside and lines[number - 1].strip() and not lines[number - 1].lstrip().startswith("#"))


def inspect(path, base, head, ranges):
    try:
        text = head.decode("utf-8")
        after = _Source(text)
    except (SyntaxError, ValueError, RecursionError) as error:
        raise GateError(f"{risk_map.shown(path)}: cannot read it as Python: {risk_map.shown(str(error))}") from None
    try:
        before = _Source((base or b"").decode("utf-8"))
    except (SyntaxError, ValueError, RecursionError):
        before = _Source("")  # nothing to compare with, so every function of the head counts as changed
    steered = before.steering != after.steering
    changed = {name for name, unit in after.units.items() if unit != before.units.get(name)}
    if steered:
        changed |= after.overlapping(ranges)
    kept = {node.name for node in after.rest if isinstance(node, ast.ClassDef)}
    old = [ast.dump(node) for node in before.rest if not isinstance(node, ast.ClassDef) or node.name in kept]
    outside = old != [ast.dump(node) for node in after.rest] or steered and not changed
    found = Inspection(path=path, changed=frozenset(changed), units=frozenset(after.units), outside=outside,
                       lines=after.outside(ranges, text) if outside else ())
    if found.changed or found.outside:
        return found
    # A file that is new and has no statement at all ends here too.
    removed = set(before.units) - set(after.units) or len(old) != len(before.rest)
    reason = "only whole functions or classes were removed" if removed else "only comments, docstrings or layout changed"
    return Inspection(path=path, units=found.units, unchanged=reason)


def neutral(text):
    """Break mutmut's "# pragma: no mutate" comments. A survivor needs a reason in the config, not a comment."""
    lines = text.split("\n")
    for (line, column), comment in _comments(text):
        if "no mutate" in comment:
            lines[line - 1] = lines[line - 1][:column] + comment.replace("no mutate", "no-mutate")
    return "\n".join(lines)


def settings(text, values):
    """Return the text of pyproject.toml with these settings for mutmut instead of the ones it had."""
    try:
        wanted = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise GateError(f"pyproject.toml: invalid TOML: {error}") from None
    kept, skip = [], False
    for line in text.split("\n"):
        if line.lstrip().startswith("["):
            skip = bool(re.match(r"\s*\[\s*tool\s*\.\s*mutmut\s*[.\]]", line))
        if not skip:
            kept.append(line)
    # A JSON list of plain strings is also a TOML array.
    result = "\n".join([*kept, "", "[tool.mutmut]", *(f"{key} = {json.dumps(value)}" for key, value in values.items()), ""])
    wanted.setdefault("tool", {})["mutmut"] = values
    try:
        exact = tomllib.loads(result) == wanted
    except tomllib.TOMLDecodeError:
        exact = False
    if not exact:
        raise GateError("pyproject.toml: cannot replace its mutmut settings; write them as a [tool.mutmut] table or remove them")
    return result


def describe(original, mutated):
    """Return what a mutant changes, on one line, without the name that mutmut gives the function."""
    before, after = ([re.sub(r"\bx[_ǁ][^\s(\[]*?__mutmut_(?:orig|\d+)", "", line).strip() for line in lines]
                     for lines in (original, mutated))
    # autojunk would skip lines that a long function repeats.
    blocks = difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()
    parts = [(before[a:b], after[c:d]) for kind, a, b, c, d in blocks if kind != "equal"]
    return "; ".join(f"{' '.join(old)} → {' '.join(new)}" for old, new in parts)


class Mutmut(Adapter):
    language = "python"
    level = "function-scoped"
    suffixes = (".py",)

    def valid_key(self, key):
        return KEY.fullmatch(key) is not None

    def in_scope(self, key, inspections, deleted):
        module, unit = KEY.fullmatch(key).group("module", "unit")
        if any(module_name(path) == module for path in deleted):
            return True
        return any(module_name(found.path) == module and (unit in found.changed or unit not in found.units)
                   for found in inspections)

    def inspect(self, change):
        return inspect(change.path, change.base, change.head, change.ranges)

    def prepare(self, context):
        context.workspace = context.folder / "workspace"
        context.workspace.mkdir()
        context.repository.export(context.head, context.workspace)
        environment = context.options.tool_env
        if environment is None:
            environment = context.folder / "venv"
            context.execute([context.options.tool_python, "-I", "-m", "venv", str(environment)], context.folder, "venv")
            wanted = [part for file in (REQUIREMENTS, *context.config.requirements) for part in ("-r", str(file))]
            context.execute([str(environment / "bin/python"), "-I", "-m", "pip", "install", "--no-input",
                             "--disable-pip-version-check", "--quiet", *wanted], context.workspace, "pip install")
        context.python, context.mutmut = (str(Path(environment).resolve() / "bin" / name) for name in ("python", "mutmut"))
        code = "import importlib.metadata as m, platform; print(platform.python_version(), m.version('mutmut'), m.version('pytest'))"
        versions = context.execute([context.python, "-I", "-c", code], context.folder, "version check").split()
        context.versions.update(zip(("python", "mutmut", "pytest"), versions, strict=True))
        pins = dict(line.split("==") for line in REQUIREMENTS.read_text(encoding="utf-8").split())
        for name, pin in pins.items():
            if context.versions[name] != pin:
                raise GateError(f"{name} {context.versions[name]} is installed, but this gate needs {pin}")

    def plan(self, context, inspections):
        paths = [found.path for found in inspections]
        for path in paths:
            file = context.workspace / path
            file.write_bytes(neutral(file.read_bytes().decode("utf-8")).encode("utf-8"))
        project = context.workspace / "pyproject.toml"
        project.write_text(settings(project.read_text(encoding="utf-8") if project.exists() else "", {
            "source_paths": paths,
            "also_copy": sorted(entry.name for entry in context.workspace.iterdir()),
            "pytest_add_cli_args": ["-p", "no:cacheprovider", *context.config.pytest_args],
            "pytest_add_cli_args_test_selection": list(context.config.tests),
        }), encoding="utf-8")
        output = context.execute([context.python, "-I", str(Path(__file__).with_name("mutmut_plan.py"))], context.workspace,
                                 "mutant list", stdin=json.dumps(paths))
        listed = json.loads(output)
        self.expected = {path: [row["name"] for row in rows] for path, rows in listed.items()}
        names = Counter(name for group in self.expected.values() for name in group)
        mutants = []
        for found in inspections:
            for row in listed[found.path]:
                unit = row["name"].rpartition(".")[2].rpartition("__mutmut_")[0]
                if unit not in found.changed:
                    continue
                if names[row["name"]] > 1:
                    raise GateError(f"{risk_map.shown(found.path)}: two functions have the mutmut name {row['name']}")
                change = describe(row["original"], row["mutated"])
                # The number of a mutant moves when its function changes. The digest stops an old reason from
                # covering a different mutant that got the same number.
                digest = hashlib.sha256(change.encode("utf-8")).hexdigest()[:8]
                mutants.append(Mutant(key=f"{row['name']}#{digest}", path=found.path, unit=unit, line=row["line"], change=change))
        return mutants

    def run(self, context, mutants):
        context.execute([context.mutmut, "run", *(mutant.key.rpartition("#")[0] for mutant in mutants)], context.workspace,
                        "mutmut run")

    def parse(self, context, mutants):
        statuses = {}
        for path, names in self.expected.items():
            meta = context.workspace / "mutants" / f"{path}.meta"
            found = json.loads(meta.read_text(encoding="utf-8"))["exit_code_by_key"] if meta.exists() else {}
            if set(found) != set(names):
                raise GateError(f"{risk_map.shown(path)}: mutmut ran other mutants than it listed")
            statuses.update(found)
        return outcomes(statuses, mutants)


def outcomes(statuses, mutants):
    result = {}
    for mutant in mutants:
        status = statuses.get(mutant.key.rpartition("#")[0])
        if type(status) is not int:
            raise GateError(f"mutmut gave no result for {mutant.key}")
        result[mutant.key] = OUTCOMES.get(status, "runtime_error")
    return result
