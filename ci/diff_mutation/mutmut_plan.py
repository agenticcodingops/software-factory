"""Ask mutmut about its mutants, without running a test. mutmut_adapter.py runs this with mutmut's own Python.

  {"list": {PATH: BASE, ...}}      the mutants of these files, the lines of the functions that mutmut can mutate, the lines that
                                   a mutant touches, and what mutmut skips inside a function. BASE is the text of the file
                                   before the change: what it skipped there too is left out, and a skipped call that
                                   went from a function is named
  {"apply": {PATH: [NAME, ...]}}   the whole file with one mutant in it, for each name
  {"record": FILE, "paths": [PATH, ...]}   what the coverage data in FILE says about these files: the lines that ran, all
                                   lines that Python can report, and those with code that Python leaves out. Or why it
                                   cannot be read

mutmut has no command for the first: "mutmut run" always starts the tests. The second is what "mutmut apply" does, for
many mutants at once. Check the imported functions when the version in ci/requirements-mutation.txt changes.
"""

import ast
from collections import Counter
import difflib
import json
from pathlib import Path
import sys
import warnings

from coverage import CoverageData
from coverage.exceptions import CoverageException
import libcst as cst
from libcst.metadata import MetadataWrapper, ParentNodeProvider, PositionProvider
from mutmut.mutation.diff_apply import read_mutant_function, read_original_function
from mutmut.mutation.file_mutation import MutationVisitor, OuterFunctionProvider, create_mutations, mutate_file_contents
from mutmut.mutation.mutators import mutation_operators
from mutmut.mutation.pragma_handling import get_ignored_lines
from mutmut.utils.format_utils import get_mutant_name

PROBE = "sf_probe"


class AddProbe(cst.CSTTransformer):
    """Start every function with a statement that mutmut always mutates, if it mutates the function at all."""
    METADATA_DEPENDENCIES = (PositionProvider,)

    def leave_FunctionDef(self, original_node, updated_node):
        line = self.get_metadata(PositionProvider, original_node.name).start.line
        probe = cst.parse_statement(f"{PROBE} = {line}\n")
        body = updated_node.body
        first = probe if isinstance(body, cst.IndentedBlock) else probe.body[0]  # "def f(): return 1" has no block
        return updated_node.with_changes(body=body.with_changes(body=[first, *body.body]))


def mutable(path, text):
    """Return the line of each function that mutmut can mutate. Its own rules decide, so this cannot fall behind them."""
    probed = MetadataWrapper(cst.parse_module(text)).visit(AddProbe()).code
    lines = set()
    for mutation in create_mutations(path, probed)[1]:
        node = mutation.original_node
        if isinstance(mutation.contained_by_top_level_function, cst.FunctionDef) and isinstance(node, cst.Assign):
            target = node.targets[0].target
            if isinstance(target, cst.Name) and target.value == PROBE:
                lines.add(int(node.value.value))
    return sorted(lines)


class Watch(MutationVisitor):
    """Do what mutmut does, and write down which parts of a function it skips. Its own rules decide here too."""
    METADATA_DEPENDENCIES = (ParentNodeProvider,)

    def __init__(self, *arguments):
        super().__init__(*arguments)
        self.skipped = []  # (function, the skipped node in it)

    def _skip_node_and_children(self, node):
        skip = super()._skip_node_and_children(node)
        function = self.get_metadata(OuterFunctionProvider, node, None)
        # A type hint does nothing, and mutmut mutates below a lone staticmethod or classmethod.
        plain = isinstance(node, cst.Annotation) or (isinstance(node, cst.Decorator) and isinstance(node.decorator, cst.Name)
                                                     and node.decorator.value in ("staticmethod", "classmethod"))
        if skip and not plain and isinstance(function, cst.FunctionDef) and function is not node:
            self.skipped.append((function, node))
        return skip


def content(module, node):
    """Return the code of a node without layout, comments and docstrings."""
    if isinstance(node, (cst.FunctionDef, cst.ClassDef)):
        tree = ast.parse(module.code_for_node(node))
        for part in ast.walk(tree):
            if (isinstance(part, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and ast.get_docstring(part, clean=False) is not None):
                part.body = part.body[1:] or [ast.Pass()]
        return ast.dump(tree)
    if isinstance(node, cst.Param):
        node = node.default
    elif isinstance(node, cst.Decorator):
        node = node.decorator
    return ast.dump(ast.parse(f"({module.code_for_node(node)}\n)", mode="eval"))


def watched(path, text):
    """Return the lines that a mutant touches, what mutmut skips inside the functions that it mutates, and the names of all definitions."""
    wrapper = MetadataWrapper(cst.parse_module(text))
    watch = Watch(mutation_operators, get_ignored_lines(path, text, wrapper))
    wrapper.visit(watch)
    position, parent = (wrapper.resolve(provider) for provider in (PositionProvider, ParentNodeProvider))
    touched = set()
    for mutation in watch.mutations:
        # A mutant of a match takes one case out, and leaves the other lines of the statement alone.
        span = mutation.removed_span if isinstance(mutation.original_node, cst.Match) else mutation.source_span
        if span and isinstance(mutation.contained_by_top_level_function, cst.FunctionDef):
            touched.update(range(span.start_line, span.end_line + 1))

    def named(node):
        names = []
        while not isinstance(node, cst.Module):
            if isinstance(node, (cst.FunctionDef, cst.ClassDef)):
                names.append(node.name.value)
            node = parent[node]
        return ".".join(reversed(names))

    def subject(node):
        """Return what a call asks about: its name and its first argument."""
        return ast.dump(ast.parse(wrapper.module.code_for_node(node.with_changes(args=node.args[:1])), mode="eval"))

    skipped = []
    for function, node in watch.skipped:
        definition = isinstance(node, (cst.FunctionDef, cst.ClassDef))
        first = min(position[part].start.line for part in (node, *(node.decorators if definition else ())))
        skipped.append({"of": named(function), "function": position[function.name].start.line, "start": first,
                        "end": position[node].end.line, "name": named(node) if definition else None, "in": named(node),
                        "content": content(wrapper.module, node), "call": subject(node) if isinstance(node, cst.Call) else None})
    return sorted(touched), skipped, [named(node) for node in parent if isinstance(node, (cst.FunctionDef, cst.ClassDef))]


def lost(old, new, blocks, places):
    """Say whether an isinstance() or len() call of a function went without another one in its place.

    old and new are the skipped parts of the function, and blocks compares them. Only a call about the same thing takes the
    place of another one. A call that only moved did not go, and neither did one that stood in a function inside this one
    that is none of the places.
    """
    changed = [[[part for part in side if part["call"]] for side in (old[a:b], new[c:d])]
               for kind, a, b, c, d in blocks if kind != "equal"]
    gone, added = (Counter(part["content"] for block in changed for part in block[side]) for side in (0, 1))

    def rest(parts, moved):
        """Return the parts without those that moved, and count these down."""
        left = []
        for part in parts:
            if moved[part["content"]]:
                moved[part["content"]] -= 1
            else:
                left.append(part)
        return left

    moved, arrived = gone & added, gone & added
    left = [(rest(before, moved), rest(after, arrived)) for before, after in changed]
    return any(Counter(part["call"] for part in before if part["in"] in places) - Counter(part["call"] for part in after)
               for before, after in left)


def fresh(path, text, base):
    """Return what the change did to the parts that mutmut skips, next to the lines that a mutant touches.

    skipped: the parts that are new in their function, or in another order. gone: for each function, the lines before the
    change of the parts that it no longer has there. removed: each function that lost an isinstance() or len() call, with the
    lines of all these calls in it before and after the change.
    """
    def by_function(parts):
        found = {}
        for part in parts:
            found.setdefault(part["of"], []).append(part)
        return found

    try:
        known = by_function(watched(path, base)[1])
    except (cst.ParserSyntaxError, SyntaxError, ValueError):
        known = {}  # nothing to compare with, so all of it is new
    touched, parts, definitions = watched(path, text)
    # The gate judges a function as a whole when mutmut skips every definition with its name.
    left = Counter(definitions) - Counter(part["name"] for part in parts)
    whole = tuple(f"{name}." for name in definitions if name not in left)
    places = {name for name in definitions if not f"{name}.".startswith(whole)}
    parts, skipped, gone, removed = by_function(parts), [], {}, []
    for function in dict.fromkeys((*parts, *known)):
        if function not in definitions:
            continue  # it went with all that is in it
        old, new = known.get(function, []), parts.get(function, [])
        # In order, and not only by number: two types that change places in two isinstance() calls change what the code does.
        blocks = difflib.SequenceMatcher(None, *([(part["in"], part["content"]) for part in side] for side in (old, new)),
                                         autojunk=False).get_opcodes()
        skipped += [{key: part[key] for key in ("function", "start", "end", "name")}
                    for kind, _, _, first, last in blocks if kind != "equal" for part in new[first:last]]
        if lines := [part["start"] for kind, first, last, _, _ in blocks if kind != "equal" for part in old[first:last] if not part["name"]]:
            gone[function] = lines
        if lost(old, new, blocks, places):
            before, after = ([part["start"] for part in side if part["call"]] for side in (old, new))
            removed.append({"name": function, "before": before, "after": after})
    return {"touched": touched, "skipped": skipped, "gone": gone, "removed": removed}


def listing(path, base):
    text = Path(path).read_text(encoding="utf-8")
    mutated = mutate_file_contents(path, text)
    lines = mutated.code.split("\n")

    def body(name):
        span = mutated.line_span_by_function_name[name]
        return lines[span.start - 1:span.end]

    def line(name):
        span = mutated.source_span_by_mutant_name.get(name)
        return span.start_line if span else 0

    return {"mutable": mutable(path, text), **fresh(path, text, base), "mutants": [
        {"name": get_mutant_name(Path(path), name), "line": line(name),
         "original": body(name.rpartition("__mutmut_")[0] + "__mutmut_orig"), "mutated": body(name)}
        for name in mutated.mutant_names]}


def functions(module):
    for node in module.body:
        if isinstance(node, cst.FunctionDef):
            yield node
        elif isinstance(node, cst.ClassDef) and isinstance(node.body, cst.IndentedBlock):
            yield from (child for child in node.body.body if isinstance(child, cst.FunctionDef))


def applied(path, names):
    """Return the file with one mutant in place of its function, and nothing else of mutmut in it."""
    text = Path(path).read_text(encoding="utf-8")
    module = cst.parse_module(text)
    mutated = cst.parse_module(mutate_file_contents(path, text).code)
    result = {}
    for name in names:
        original = read_original_function(mutated, name)
        # By content and not by name: typing.overload gives several functions one name.
        found = [node for node in functions(module) if node.deep_equals(original)]
        if len(found) != 1:
            raise SystemExit(f"{len(found)} functions of {path} are the original of {name}")
        result[name] = module.deep_replace(found[0], read_mutant_function(mutated, name)).code
    return result


def traced(code):
    """Return the lines of a code object, and of those in it, that Python can report."""
    # From 3.14, Python keeps the type hints in code that runs only when something asks for them.
    return {line for _, _, line in code.co_lines() if line}.union(
        *(traced(part) for part in code.co_consts if isinstance(part, type(code)) and part.co_name != "__annotate__"))


def dropped(text):
    """Return the lines with code that the compiler leaves out, such as b in "a if True else b". No test can run it.

    The compiler itself decides: every expression gets a line number of its own, and the result has the numbers of those
    that are left. A name or an attribute always has one. A plain value does not, because Python may join it with others.
    """
    tree = ast.parse(text)
    parent, idle = {}, set()
    for node in ast.walk(tree):
        parent.update((child, node) for child in ast.iter_child_nodes(node))
        # Python does not run a type hint, a name that only gets one ("a: int"), and the name of a type alias.
        hints = [getattr(node, name, None) for name in ("annotation", "returns", "name")]
        if isinstance(node, ast.AnnAssign) and not node.value:
            hints.append(node.target)
        idle.update(part for hint in hints if isinstance(hint, ast.expr) for part in ast.walk(hint))
    places = {}
    for number, node in enumerate(filter(lambda node: isinstance(node, ast.expr), parent), text.count(b"\n") + 2):
        places[node] = range(node.lineno, node.end_lineno + 1)
        node.lineno = node.end_lineno = number
        node.col_offset = node.end_col_offset = 0
    left = traced(compile(tree, "dropped", "exec", dont_inherit=True))

    def is_gone(node):
        return not any(part in places and part.lineno in left for part in ast.walk(node))

    result = set()
    for node in places:
        if (isinstance(node, (ast.Name, ast.Attribute)) and node not in idle and getattr(node, "id", "") != "__debug__"
                and node.lineno not in left):
            # The rest of the branch went too, such as the "key=" of a call on a line of its own.
            while not isinstance(node, ast.stmt) and is_gone(node):
                result.update(places.get(node, ()))
                node = parent[node]
    return result


def recorded(file, paths):
    data = CoverageData(basename=file)
    try:
        data.read()  # no error for a missing file
        if not data.measured_files():
            return {"unreadable": "it is missing or empty"}
        # A file that no test imports has no lines.
        texts = {path: Path(path).read_bytes() for path in paths}
        return {path: {"ran": sorted(data.lines(str(Path(path).resolve())) or ()),
                       "traced": sorted(traced(compile(text, path, "exec", dont_inherit=True))),
                       "dropped": sorted(dropped(text))} for path, text in texts.items()}
    except (CoverageException, OSError) as error:
        return {"unreadable": f"{type(error).__name__}"}


if __name__ == "__main__":
    warnings.simplefilter("ignore")  # the gate reads stderr too, and a warning about the code of the change is no answer
    request = json.load(sys.stdin)
    answer = {path: listing(path, base) for path, base in request.get("list", {}).items()}
    for path, names in request.get("apply", {}).items():
        answer.update(applied(path, names))
    if "record" in request:
        answer = recorded(request["record"], request["paths"])
    json.dump(answer, sys.stdout)
