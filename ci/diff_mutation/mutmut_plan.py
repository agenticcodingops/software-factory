"""List the mutants that mutmut makes for some files, as JSON. mutmut_adapter.py runs this with mutmut's own Python.

mutmut has no command for it: "mutmut run" always starts the tests. This uses the function that mutmut calls itself, and
the adapter compares the names with those of the run. Check both when the version in ci/requirements-mutation.txt changes.
"""

import json
from pathlib import Path
import sys

from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.utils.format_utils import get_mutant_name

files = {}
for path in json.load(sys.stdin):
    mutated = mutate_file_contents(path, Path(path).read_text(encoding="utf-8"))
    lines = mutated.code.split("\n")

    def body(name):
        span = mutated.line_span_by_function_name[name]
        return lines[span.start - 1:span.end]

    def line(name):
        span = mutated.source_span_by_mutant_name.get(name)
        return span.start_line if span else 0

    files[path] = [{"name": get_mutant_name(Path(path), name), "line": line(name),
                    "original": body(name.rpartition("__mutmut_")[0] + "__mutmut_orig"), "mutated": body(name)}
                   for name in mutated.mutant_names]
json.dump(files, sys.stdout)
