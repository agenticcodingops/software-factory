#!/usr/bin/env python3
"""Count the functions of this repository that would fail the diff mutation gate at T3 if all their code were new.

  python3 ci/tests/diff_mutation_share.py TOOL_ENV COVERAGE_DATA PATH...

It judges the parts without mutants (ci/diff-mutation.md) and runs no mutant. COVERAGE_DATA is one file for all tests:

  python3 -m coverage run --rcfile=/dev/null --data-file=/tmp/lines/ci -m unittest discover -s ci/tests
  python3 -m coverage combine --keep --rcfile=/dev/null --data-file=/tmp/lines.all /tmp/lines/*
"""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "ci"))

from diff_mutation import changes, config, mutmut_adapter, python_lines  # noqa: E402


def execute(command, cwd, name, stdin=""):
    return subprocess.run(command, cwd=cwd, input=stdin, text=True, check=True, stdout=subprocess.PIPE).stdout


def main(tool_env, data, *paths):
    adapter, repository = mutmut_adapter.Mutmut(), changes.Repository(ROOT)
    found = [mutmut_adapter.inspect(path, None, (ROOT / path).read_bytes()) for path in paths]
    units = {(file.path, mutmut_adapter.display(unit)) for file in found for unit in file.changed}
    if not units:
        raise SystemExit("There is no function to count in these files.")
    # The coverage data is about the files here, and mutmut gets those of the commit. So they must be the same.
    if other := repository.git("--literal-pathspecs", "status", "--porcelain", "--ignored", "--", *paths).decode("utf-8", "replace"):
        raise SystemExit(f"Commit these files first, and record the coverage data again:\n{other.rstrip()}")
    with TemporaryDirectory() as folder:
        context = SimpleNamespace(python=str(Path(tool_env).resolve() / "bin/python"), workspace=Path(folder, "workspace"),
                                  folder=Path(folder), execute=execute, config=config.Config())
        context.workspace.mkdir()
        repository.export("HEAD", context.workspace)
        gaps = adapter.plan(context, found)[1]
    context.workspace = ROOT
    answer = adapter._ask(context, "record of lines", record=str(Path(data).resolve()), paths=list(paths))
    if "unreadable" in answer:
        raise SystemExit(f"{data}: {answer['unreadable']}")
    ran = {path: python_lines.run((ROOT / path).read_text(encoding="utf-8"), *(set(rows[name]) for name in ("ran", "traced", "dropped")))
           for path, rows in answer.items()}
    with patch.object(adapter, "_lines_run", return_value=(ran, None)):
        settled = adapter.settle(context, [gap for gap in gaps if gap.lines])

    def functions(gaps):
        """Return the functions at the top level or in a class that these gaps are about."""
        names = {(gap.path, gap.name.partition("#")[0]) for gap in gaps}
        return {unit for unit in units if any(path == unit[0] and (name == unit[1] or name.startswith(unit[1] + ".")) for path, name in names)}

    blocked = functions(gap for gap in gaps if "T2" in gap.fails)
    skipped = functions(gap for gap in settled if "mutmut skips" in gap.code)
    unrun = functions(gap for gap in settled if "no test runs" in gap.code)
    fails = blocked | skipped | unrun
    for text, group in (("fail at T3", fails), ("with a function that mutmut cannot mutate", blocked), ("with code that mutmut skips", skipped),
                        ("with a line that no test runs", unrun), ("with any line that no mutant checks", functions(gap for gap in gaps if gap.lines))):
        print(f"{len(group)} of {len(units)} functions ({100 * len(group) / len(units):.0f}%) {text}")
    for path in paths:
        print(f"  {path}: {sum(unit[0] == path for unit in fails)} of {sum(unit[0] == path for unit in units)} fail at T3")


if __name__ == "__main__":
    main(*sys.argv[1:])
