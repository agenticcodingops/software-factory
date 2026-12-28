"""Python, with mutmut 3. mutmut names its mutants for each function, so the gate selects whole functions.

mutmut makes the mutants and finds the tests of each function. The gate itself runs the tests, one process for each mutant,
because "mutmut run" cannot show that a failing test failed because of the mutant: every mutant inherits what the earlier
runs of its main process left behind, such as an open port, and it has no run without a mutant to compare with.

The facts about mutmut in this file were read from the version in ci/requirements-mutation.txt.
"""

import ast
from collections import Counter
import copy
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import time
import tokenize
import tomllib

from . import GATE, GateError, python_lines, risk_map
from .adapters import BOTH_TIERS, MODULE, NO_TIER, ONLY_T3, Adapter, Gap, Inspection, Mutant

REQUIREMENTS = GATE / "ci/requirements-mutation.txt"
SEPARATOR = "ǁ"  # mutmut writes x_function, and xǁClassǁmethod
KEY = re.compile(r"(?P<module>.+)\.(?P<unit>x[_ǁ][^.#]+?)__mutmut_\d+#[0-9a-f]{8}")
# https://docs.pytest.org/en/stable/reference/exit-codes.html. Any other status means that something else than a test
# ended the run, for example a mutant that breaks the import of the tests. That is no proof that a test sees it.
OUTCOMES = {0: "survived", 1: "killed", None: "timeout"}
# The options that mutmut uses for its own runs, so that a test meets the same conditions here.
PYTEST = ("--rootdir=.", "--tb=native", "-x", "-q", "-p", "no:randomly", "-p", "no:random-order", "-p", "no:cacheprovider")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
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


def display(unit):
    """Return the name of a unit as Python writes it: Shop.open for xǁShopǁopen."""
    return unit.removeprefix("x_").removeprefix(f"x{SEPARATOR}").replace(SEPARATOR, ".")


def _is_stub(node):
    # typing.overload: the body never runs, and another definition of the same name has the code.
    return any(getattr(item, "attr", getattr(item, "id", "")) == "overload" for item in node.decorator_list)


class _Hidden(ast.NodeTransformer):
    """Take the functions out of a statement. mutmut does not look for functions inside an if or a nested class."""

    def __init__(self, source, owner):
        self.source, self.owner = source, owner

    def visit_FunctionDef(self, node):
        name = ".".join([*self.owner, node.name])
        self.source.hidden.setdefault(name, []).append(ast.dump(node))
        self.source.spans.append((_first_line(node), node.end_lineno, name))
        return ast.Expr(ast.Constant(f"def {name}"))

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.owner.append(node.name)
        self.source.classes.add(".".join(self.owner))
        self.generic_visit(node)
        self.owner.pop()
        return node


def _first_line(node):
    return min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])


class _Source:
    """A Python file as mutmut sees it: functions and methods at the top level, and the rest, in the order of the file."""

    def __init__(self, text):
        tree = ast.parse(text)
        self.text, self.statements = text, python_lines.statements(text, tree)
        for node in ast.walk(tree):
            # A docstring is text for a reader. mutmut does not mutate it either.
            if isinstance(node, (ast.Module, ast.ClassDef, *FUNCTIONS)) and ast.get_docstring(node, clean=False) is not None:
                node.body = node.body[1:] or [ast.Pass()]
        self.units = {}  # unit: the content of each definition, because Python lets a later one replace it
        self.lines = {}  # unit: the line of each definition with code
        self.code = {}  # unit: the statements of each definition with code
        self.nodes = {}  # unit: each definition with code
        self.hidden = {}  # name: the content of each definition that mutmut never looks at
        self.classes = set()
        self.pieces = []  # (kind, key, line) of every part of the file
        self.spans = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                header = copy.copy(node)
                header.body = []
                self.classes.add(node.name)
                plain = not node.decorator_list and not node.keywords
                self.pieces.append(("class" if plain else "code", (node.name, ast.dump(header)), node.lineno))
                for child in node.body:
                    self._add(child, node.name)
            else:
                self._add(node, None)
        names = Counter()
        for line, comment in _comments(text):
            if STEERING.search(comment):
                names[next((name for first, last, name in self.spans if first <= line[0] <= last), MODULE), comment] += 1
        self.steering = {}
        for (name, comment), number in names.items():
            self.steering.setdefault(name, {})[comment] = number

    def _add(self, node, owner):
        if isinstance(node, FUNCTIONS):
            unit = f"x{SEPARATOR}{owner}{SEPARATOR}{node.name}" if owner else f"x_{node.name}"
            self.units.setdefault(unit, []).append(ast.dump(node))
            self.lines.setdefault(unit, [])
            self.code.setdefault(unit, [])
            self.nodes.setdefault(unit, [])
            if not _is_stub(node):
                self.lines[unit].append(node.lineno)
                self.nodes[unit].append(node)
                self.code[unit] += [part for part in self.statements if _first_line(node) <= part.first <= node.end_lineno]
            self.spans.append((_first_line(node), node.end_lineno, display(unit)))
            self.pieces.append(("function", unit, node.lineno))
        elif not isinstance(node, ast.Pass):
            rest = _Hidden(self, [owner] if owner else []).visit(copy.deepcopy(node))
            kind = "import" if isinstance(node, (ast.Import, ast.ImportFrom)) else "code"
            self.pieces.append((kind, (owner, ast.dump(rest)), node.lineno))

    def names(self):
        return {*map(display, self.units), *self.hidden}


def _moved(before, after):
    """Return the pieces that both versions have, but in another order."""
    common = Counter(piece[:2] for piece in before.pieces) & Counter(piece[:2] for piece in after.pieces)

    def shared(pieces):
        left, result = Counter(common), []
        for kind, key, line in pieces:
            if left[kind, key]:
                left[kind, key] -= 1
                result.append((kind, key, line))
        # Imports next to each other: a tool that sorts them changes no other order.
        blocks = []
        for piece in result:
            if blocks and piece[0] == blocks[-1][-1][0] == "import":
                blocks[-1].append(piece)
            else:
                blocks.append([piece])
        return [piece for block in blocks for piece in sorted(block, key=lambda piece: str(piece[:2]))]

    old, new = shared(before.pieces), shared(after.pieces)
    matcher = difflib.SequenceMatcher(None, [p[:2] for p in old], [p[:2] for p in new], autojunk=False)
    return [piece for kind, _, _, first, last in matcher.get_opcodes() if kind != "equal" for piece in new[first:last]]


def _numbers(lines):
    return ", ".join(map(str, sorted(set(lines))))


def inspect(path, base, head):
    try:
        after = _Source(head.decode("utf-8"))
    except (SyntaxError, tokenize.TokenError, ValueError, RecursionError) as error:
        raise GateError(f"{risk_map.shown(path)}: cannot read it as Python: {risk_map.shown(str(error))}") from None
    try:
        before = _Source((base or b"").decode("utf-8"))
    except (SyntaxError, tokenize.TokenError, ValueError, RecursionError):
        before = _Source("")  # nothing to compare with, so all code of the head counts as changed

    def steered(name):
        return before.steering.get(name) != after.steering.get(name)

    moved = _moved(before, after)
    changed = {unit for unit, content in after.units.items() if content != before.units.get(unit) or steered(display(unit))}
    changed |= {key for kind, key, _ in moved if kind == "function"}
    gaps = [Gap(path, name, f"function {name}, which mutmut cannot mutate where it is", BOTH_TIERS)
            for name, content in sorted(after.hidden.items()) if content != before.hidden.get(name) or steered(name)]

    # What a class that is gone had goes with it, under the name of the class.
    old, new = Counter(piece[:2] for piece in before.pieces), Counter(piece[:2] for piece in after.pieces)
    lost = [kind for kind, key in (old - new).elements() if kind != "function"
            and (key[0] is None or key[0] in after.classes)]
    added = {kind: [] for kind in ("code", "class", "import")}
    left = new - old
    for kind, key, line in after.pieces:
        if kind != "function" and left[kind, key]:
            left[kind, key] -= 1
            # A class that existed and has another first line now has other parents.
            added["code" if kind == "class" and key[0] in before.classes else kind].append(line)
    code = [*added["code"], *(line for kind, _, line in moved if kind != "function")]
    if code or steered(MODULE):
        gaps.append(Gap(path, MODULE, "code outside a function" + (f", line {_numbers(code)}" if code else ", a comment for a tool"),
                        ONLY_T3))
    if lost.count("code") > len(added["code"]):
        gaps.append(Gap(path, MODULE, "code outside a function, removed", ONLY_T3))
    for kind, text in (("class", "the first line of a new class"), ("import", "imports")):
        if added[kind]:
            gaps.append(Gap(path, MODULE, f"{text}, line {_numbers(added[kind])}"))
    if lost.count("import") > len(added["import"]):
        gaps.append(Gap(path, MODULE, "imports, removed"))
    if "import" not in lost and not added["import"]:
        order = [[key for kind, key, _ in source.pieces if kind == "import"] for source in (before, after)]
        if order[0] != order[1]:
            gaps.append(Gap(path, MODULE, "imports, in another order"))

    for name in sorted(before.classes - after.classes):
        if name.rpartition(".")[0] not in before.classes - after.classes:
            gaps.append(Gap(path, name, f"class {name}", removed=True))
    for name in sorted(before.names() - after.names()):
        owner = name.rpartition(".")[0]
        if not owner:
            gaps.append(Gap(path, name, f"function {name}", removed=True))
        elif owner in after.classes:
            gaps.append(Gap(path, name, f"method {name} of a class that still exists", ONLY_T3, removed=True))
    unchanged = None if changed or gaps else "only comments, docstrings or layout changed"
    code, old_code = ({line: repr(part.key) for part in source.statements for line in part.lines} for source in (after, before))
    return Inspection(path=path, changed=frozenset(changed), units=frozenset(after.units), lines=after.lines, gaps=tuple(gaps),
                      fresh={unit: frozenset(python_lines.changed(before.code.get(unit, []), after.code[unit])) for unit in changed},
                      losses={unit: python_lines.losses(display(unit), before.nodes.get(unit, []), after.nodes[unit]) for unit in changed},
                      code=code, old_code=old_code, before=before.text, unchanged=unchanged)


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


def _digest(text):
    """Return what a key ends with, so that an old reason does not cover something else that got the same name."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _line_code(name, lines):
    return f"line {_numbers(lines)} of function {name}"


def _gaps(found, unit, answer, mutated):
    """Return a Gap for each function that mutmut skips inside this one, one for the changed lines that no mutant checks, and
    one for each part that went."""
    name, gaps, inside = display(unit), [], set()
    lines, skipped = set(found.fresh[unit]) - set(answer["touched"]), set()
    for part in answer["skipped"]:
        if part["function"] not in found.lines[unit]:
            continue
        if part["name"]:
            gaps.append(Gap(found.path, part["name"], f"function {part['name']}, which mutmut cannot mutate", BOTH_TIERS))
            inside.update(range(part["start"], part["end"] + 1))
        else:
            # Also when a mutant touches the line: "not isinstance(a, B)" loses its "not", but B stays.
            skipped.add(part["start"])
    skipped -= inside
    lines = tuple((line, found.code[line]) for line in sorted((lines | skipped) - inside))
    if lines or not mutated:
        code = _line_code(name, dict(lines)) if mutated else f"function {name}, which has nothing to mutate"
        gaps.append(Gap(found.path, name, code, ONLY_T3 if lines else NO_TIER, lines=lines, skipped=frozenset(skipped),
                        old=tuple(found.old_code[line] for line in answer["gone"].get(name, ()))))
    for part in answer["removed"]:
        if part["name"] == name:
            # All statements with such a call, before and after: the same call can go from another place later.
            digest = _digest(repr([[found.old_code[line] for line in part["before"]], [found.code[line] for line in part["after"]]]))
            gaps.append(Gap(found.path, f"{name}#{digest}", f"function {name}, where an isinstance() or len() call was removed", ONLY_T3))
    for (kind, place), what, content in found.losses[unit]:
        gaps.append(Gap(found.path, f"{place}#{_digest(repr((what, content)))}", f"{kind} {place}, where {what}", ONLY_T3))
    return gaps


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
        return inspect(change.path, change.base, change.head)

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
        # mutmut brings coverage with it.
        context.python, context.mutmut, context.pytest, context.coverage = (
            str(Path(environment).resolve() / "bin" / name) for name in ("python", "mutmut", "pytest", "coverage"))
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
        listed = self._ask(context, "mutant list", list={found.path: neutral(found.before) for found in inspections})
        names = Counter(row["name"] for answer in listed.values() for row in answer["mutants"])
        mutants, gaps = [], []
        for found in inspections:
            answer = listed[found.path]
            for row in answer["mutants"]:
                unit = row["name"].rpartition(".")[2].rpartition("__mutmut_")[0]
                if unit not in found.changed:
                    continue
                if names[row["name"]] > 1:
                    raise GateError(f"{risk_map.shown(found.path)}: two functions have the mutmut name {row['name']}")
                change = describe(row["original"], row["mutated"])
                # The number of a mutant moves when its function changes. The digest stops an old reason from
                # covering a different mutant that got the same number.
                mutants.append(Mutant(key=f"{row['name']}#{_digest(change)}", path=found.path, unit=unit, line=row["line"], change=change))
            mutated = {mutant.unit for mutant in mutants if mutant.path == found.path}
            for unit in sorted(found.changed):
                name = display(unit)
                if not found.lines[unit] or not set(found.lines[unit]) <= set(answer["mutable"]):
                    gaps.append(Gap(found.path, name, f"function {name}, which mutmut cannot mutate", BOTH_TIERS))
                    continue
                gaps += _gaps(found, unit, answer, unit in mutated)
        # No test ran yet: these are the files of the commit, what pip built from them, and the settings of the gate.
        shutil.copytree(context.workspace, context.folder / "exported", symlinks=True)
        return mutants, gaps

    def settle(self, context, gaps):
        ran, problem = self._lines_run(context, sorted({gap.path for gap in gaps}))
        unrun_text = "which no test runs" if problem is None else f"which counts as not run: {problem}"
        result = []
        for gap in gaps:
            code = dict(gap.lines)
            unrun = code.keys() - gap.skipped - ran.get(gap.path, set())
            for lines, old, why in ((gap.skipped, gap.old, "where mutmut skips the code that changed"), (unrun, (), unrun_text)):
                if lines:
                    # The digest stops an old reason from covering another line of the function, or the same line in place of other code.
                    digest = _digest("\n".join([*(code[line] for line in sorted(lines)), *old]))
                    result.append(Gap(gap.path, f"{gap.name}#{digest}", f"{_line_code(gap.name, lines)}, {why}", ONLY_T3))
            if rest := code.keys() - gap.skipped - unrun:
                whole = gap.code != _line_code(gap.name, code)
                result.append(Gap(gap.path, gap.name, gap.code if whole else f"{_line_code(gap.name, rest)}, which the tests run"))
        return result

    def _lines_run(self, context, paths):
        """Run the selected tests once without a mutant. Return the lines of each file that ran, or why nobody knows."""
        file, name = context.folder / "lines.coverage", "tests for the record of lines"
        sources = {path: (context.workspace / path).read_bytes() for path in paths}
        # Not the settings of the repository: they could leave a file out.
        record = [context.coverage, "run", f"--rcfile={os.devnull}", f"--data-file={file}"]
        outcome, text = self._test(context, sources, context.config.tests, name, None, record)
        if outcome != "survived":
            context.execute.show(name, text)
            return {}, "the tests did not pass while the gate recorded the lines that they run"
        self._renew(context)
        answer = self._ask(context, "record of lines", record=str(file), paths=paths)
        if "unreadable" in answer:
            context.execute.show(name, text)
            return {}, f"the record of the lines that the tests run cannot be read ({answer['unreadable']})"
        return {path: python_lines.run(sources[path].decode("utf-8"), *(set(rows[name]) for name in ("ran", "traced", "dropped")))
                for path, rows in answer.items()}, None

    def _ask(self, context, name, **request):
        return json.loads(context.execute([context.python, "-I", str(Path(__file__).with_name("mutmut_plan.py"))],
                                          context.workspace, name, stdin=json.dumps(request)))

    def run(self, context, mutants):
        if not mutants:
            return {}
        names = {mutant.key: mutant.key.rpartition("#")[0] for mutant in mutants}
        self._renew(context)  # settle() may have run the tests
        # For the tests of each function. This also runs all tests without a mutant, and once with a function that always
        # raises, so mutmut stops here when the tests fail or do not reach the code. Its result for the one mutant is not used.
        context.execute([context.mutmut, "run", "--max-children", "1", names[mutants[0].key]], context.workspace, "mutmut run")
        stats = json.loads((context.workspace / "mutants/mutmut-stats.json").read_text(encoding="utf-8"))
        self._renew(context)
        wanted = {}
        for mutant in mutants:
            wanted.setdefault(mutant.path, []).append(names[mutant.key])
        sources = self._ask(context, "mutants", apply=wanted)
        place = {test: number for number, test in enumerate(stats["duration_by_test"])}
        originals = {path: (context.workspace / path).read_bytes() for path in wanted}
        groups = {}
        for mutant in mutants:
            groups.setdefault(names[mutant.key].rpartition("__mutmut_")[0], []).append(mutant)
        outcomes = {}
        for function, group in groups.items():
            # In the order of the whole suite. mutmut stores them as a set.
            tests = sorted(stats["tests_by_mangled_function_name"].get(function, ()), key=place.__getitem__)
            if not tests:
                outcomes.update((mutant.key, "no_coverage") for mutant in group)
                continue
            limit = 10 + 10 * self._control(context, originals, tests, function, "before its first mutant")
            for mutant in group:
                name = names[mutant.key]
                source = sources[name].encode("utf-8")
                outcomes[mutant.key] = self._test(context, {**originals, mutant.path: source}, tests, f"tests with {name}", limit)[0]
                self._control(context, originals, tests, function, f"after {name} ({outcomes[mutant.key]})")
        return outcomes

    @staticmethod
    def _renew(context):
        """Start again from the exported files. A test may have added, changed or deleted any file, and must not find that later."""
        context.workspace.chmod(0o700)
        for folder, names, _ in os.walk(context.workspace):
            for path in (Path(folder, name) for name in names):
                if not path.is_symlink():
                    path.chmod(0o700)  # a test may also have locked a folder
        shutil.rmtree(context.workspace)
        shutil.copytree(context.folder / "exported", context.workspace, symlinks=True)

    def _control(self, context, originals, tests, function, moment):
        """Run the same tests in the same order without a mutant, and return how long that took."""
        started = time.monotonic()
        outcome, text = self._test(context, originals, tests, f"tests of {function} without a mutant", None)
        if outcome != "survived":
            context.execute.show(f"the tests of {function} without a mutant, {moment}", text)
            raise GateError(f"the tests of {function} fail on their own without any mutant, {moment}, so a failing test proves "
                            "nothing. They may need another test first, or leave something behind outside the repository, or be "
                            "unstable")
        return time.monotonic() - started

    def _test(self, context, files, tests, name, limit, starter=()):
        self._renew(context)
        for path, content in files.items():
            file = context.workspace / path
            file.write_bytes(content)
            # Python trusts compiled code by the size and the second of its source, and two mutants can have both the same.
            for compiled in (file.parent / "__pycache__").glob(f"{file.stem}.*"):
                compiled.unlink()
        folders = [context.workspace / name for name in ("source", "src", ".")]  # mutmut's order
        status, text = context.execute.attempt(
            [*starter, context.pytest, *PYTEST, *context.config.pytest_args, *tests], context.workspace, name, limit, environment={
                "PYTHONPATH": os.pathsep.join(str(folder.resolve()) for folder in folders if folder.is_dir()),
                "PYTHONDONTWRITEBYTECODE": "1"})
        return OUTCOMES.get(status, "runtime_error"), text
