#!/usr/bin/env python3
"""Fail when a guard script has less line or branch coverage than its floor.

  python3 -m ci.coverage_floors COVERAGE_JSON [FLOORS_JSON]

COVERAGE_JSON is the output of "coverage json". The floors are in ci/coverage-floors.json.
A file or a number that is missing is a failure too, so a renamed guard cannot lose its floor.
"""

import json
from pathlib import Path
import sys

FLOORS = Path(__file__).with_name("coverage-floors.json")
# https://coverage.readthedocs.io/en/latest/faq.html (how the total percentage is calculated)
FIELDS = {"lines": "percent_statements_covered", "branches": "percent_branches_covered"}


def is_percentage(value):
    return type(value) in (int, float) and 0 <= value <= 100


def read_floors(path):
    floors = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(floors, dict) or not floors:
        raise ValueError(f"{path}: must be an object that lists at least one file")
    for name, floor in floors.items():
        if not isinstance(floor, dict) or floor.keys() != FIELDS.keys() or not all(map(is_percentage, floor.values())):
            raise ValueError(f"{path}: {name} needs exactly the percentages {' and '.join(FIELDS)}")
    return floors


def check(coverage, floors):
    """Print one line for each file. Return the problems."""
    problems = []
    if coverage["meta"]["branch_coverage"] is not True:
        problems.append("branch coverage is off")
    for name, floor in floors.items():
        summary = coverage["files"].get(name, {}).get("summary", {})
        for kind, field in FIELDS.items():
            measured = summary.get(field)
            if not is_percentage(measured):
                problems.append(f"{name}: no {kind} coverage was measured (floor {floor[kind]}%)")
                continue
            print(f"{name}: {measured:.2f}% {kind} (floor {floor[kind]}%)")
            if measured < floor[kind]:
                # Three decimals: a drop below the floor must not look equal to it.
                problems.append(f"{name}: {measured:.3f}% {kind} is below the floor of {floor[kind]}%")
    return problems


def main(coverage_path, floors_path=FLOORS):
    try:
        floors = read_floors(Path(floors_path))
        problems = check(json.loads(Path(coverage_path).read_text(encoding="utf-8")), floors)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        problems = [f"cannot compare: {type(error).__name__}: {error}"]
    for problem in problems:
        print(f"coverage floors: {problem}", file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
