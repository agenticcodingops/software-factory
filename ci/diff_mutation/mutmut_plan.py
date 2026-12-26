"""Ask mutmut about its mutants, without running a test. mutmut_adapter.py runs this with mutmut's own Python.

  {"list": [PATH, ...]}            the mutants of these files, and the lines of the functions that mutmut can mutate
  {"apply": {PATH: [NAME, ...]}}   the whole file with one mutant in it, for each name

mutmut has no command for the first: "mutmut run" always starts the tests. The second is what "mutmut apply" does, for
many mutants at once. Check the imported functions when the version in ci/requirements-mutation.txt changes.
"""

import json
from pathlib import Path
import sys

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider
from mutmut.mutation.diff_apply import read_mutant_function, read_original_function
from mutmut.mutation.file_mutation import create_mutations, mutate_file_contents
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


def listing(path):
    text = Path(path).read_text(encoding="utf-8")
    mutated = mutate_file_contents(path, text)
    lines = mutated.code.split("\n")

    def body(name):
        span = mutated.line_span_by_function_name[name]
        return lines[span.start - 1:span.end]

    def line(name):
        span = mutated.source_span_by_mutant_name.get(name)
        return span.start_line if span else 0

    return {"mutable": mutable(path, text), "mutants": [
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


if __name__ == "__main__":
    request = json.load(sys.stdin)
    answer = {path: listing(path) for path in request.get("list", ())}
    for path, names in request.get("apply", {}).items():
        answer.update(applied(path, names))
    json.dump(answer, sys.stdout)
