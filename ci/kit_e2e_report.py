"""Report what the kit end-to-end suite measured, on the console and in the job summary.

  python3 -m ci.kit_e2e_report times FILE          backup and restore times, compared with the baseline
  python3 -m ci.kit_e2e_report soak FILE CYCLES    disk and memory use over the cycles of a soak run

A slow time is only a warning, because hosted runners are noisy. A missing or malformed report always fails,
so that a measurement cannot disappear unnoticed. Growth above a bound fails the soak run.
"""

import json
import math
import os
from pathlib import Path
from statistics import median
import sys

BASELINE = Path(__file__).with_name("kit-e2e-baseline.json")
OPERATIONS = ("backup", "restore")

MIB = 1024 ** 2
# The first cycles fill caches and preallocated files, so growth is counted after them. It is the difference
# between the medians of the first and the last WINDOW cycles, because one sample of a running service is noisy.
WARM_UP = 5
WINDOW = 3
# The most that each number may grow, in MiB. PostgreSQL keeps up to 80 MiB of recycled WAL files by default:
# https://www.postgresql.org/docs/17/runtime-config-wal.html#GUC-MIN-WAL-SIZE
# A local run of 11 cycles grew by 0.1 MiB or less in all but memory, where single samples differed by about 190 MiB.
BOUNDS = {"volumes": 128, "layers": 8, "logs": 10, "state": 1, "memory": 256}


def number(value):
    """A measured value: finite and not negative. JSON also accepts NaN, and True is an int."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"not a measured number: {value!r}")
    return value


def read_baseline(text):
    baseline = json.loads(text)
    if set(baseline) != {"margin_percent", "margin_seconds", "seconds"} or set(baseline["seconds"]) != set(OPERATIONS):
        raise ValueError("unexpected fields")
    number(baseline["margin_percent"])
    number(baseline["margin_seconds"])
    for value in baseline["seconds"].values():
        # null means that nobody has recorded a time yet.
        if value is not None and not number(value):
            raise ValueError("a baseline time must be above zero, or null")
    return baseline


def times_report(times, baseline):
    """Return the summary and the warnings."""
    if set(times) != set(OPERATIONS):
        raise ValueError(f"expected the times of {', '.join(OPERATIONS)}")
    lines = ["### Backup and restore times", "", "| Operation | Time | Baseline | Warning above |", "| --- | ---: | ---: | ---: |"]
    warnings = []
    for operation in OPERATIONS:
        seconds, usual = number(times[operation]), baseline["seconds"][operation]
        if usual is None:
            lines.append(f"| {operation} | {seconds:.1f} s | none yet | - |")
            continue
        limit = usual + max(usual * baseline["margin_percent"] / 100, baseline["margin_seconds"])
        lines.append(f"| {operation} | {seconds:.1f} s | {usual:.1f} s | {limit:.1f} s |")
        if seconds > limit:
            warnings.append(f"The {operation} took {seconds:.1f} s. The baseline is {usual:.1f} s, and more than "
                            f"{limit:.1f} s is a warning. See docs/ci.md, \"Backup and restore times\"")
    return "\n".join(lines), warnings


def soak_report(samples, cycles):
    """Return the summary and the problems."""
    names = list(BOUNDS)
    lines = ["### Soak run", "", "| Cycle | Backup | " + " | ".join(f"{name} (MiB)" for name in names) + " |",
             "| ---: |" + " ---: |" * (len(names) + 1)]
    for expected, sample in enumerate(samples, 1):
        if set(sample) != {"cycle", "seconds", *names} or sample["cycle"] != expected:
            raise ValueError(f"unexpected sample {expected}")
        lines.append(f"| {expected} | {number(sample['seconds']):.1f} s | "
                     + " | ".join(f"{number(sample[name]) / MIB:.1f}" for name in names) + " |")
    problems = []
    if len(samples) != cycles:
        problems.append(f"{len(samples)} of {cycles} cycles were measured")
    if len(samples) < WARM_UP + 2 * WINDOW:
        problems.append(f"growth needs at least {WARM_UP + 2 * WINDOW} cycles")
        return "\n".join(lines), problems
    measured = samples[WARM_UP:]
    lines += ["", f"Growth after {WARM_UP} warm-up cycles:", "", "| Measure | Growth | Bound |", "| --- | ---: | ---: |"]
    for name, bound in BOUNDS.items():
        first, last = (median(sample[name] for sample in window) for window in (measured[:WINDOW], measured[-WINDOW:]))
        growth = (last - first) / MIB
        lines.append(f"| {name} | {growth:.1f} MiB | {bound} MiB |")
        if growth > bound:
            problems.append(f"{name} grew by {growth:.1f} MiB, more than the bound of {bound} MiB")
    return "\n".join(lines), problems


def main(kind, path, *cycles):
    try:
        measured = json.loads(Path(path).read_text(encoding="utf-8"))
        if kind == "times":
            report, warnings = times_report(measured, read_baseline(BASELINE.read_text(encoding="utf-8")))
            problems = []
        else:
            report, problems = soak_report(measured, int(*cycles))
            warnings = []
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        source = "the measured file" + (f" or ci/{BASELINE.name}" if kind == "times" else "")
        print(f"::error::No {kind} report: {source} is missing or malformed: {error}")
        return 1
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(report + "\n")
    # https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands#setting-a-warning-message
    for warning in warnings:
        print(f"::warning::{warning}")
    for problem in problems:
        print(f"::error::Soak run: {problem}")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
