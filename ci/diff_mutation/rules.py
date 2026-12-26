"""The rules of the gate, as functions of plain values. ../diff-mutation.md explains them; ADR 0002 sets the numbers."""

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
import hashlib

from .adapters import OUTCOMES

# Errors leave the score, so without a limit a run where nearly every mutant crashed could pass on the few that did not.
MAXIMUM_ERROR_SHARE = Fraction(20, 100)


def sample(mutants, limit, seed):
    """Choose at most `limit` mutants, but at least one of each file. The seed and the keys alone decide which."""
    def rank(mutant):
        return hashlib.sha256(f"{seed}\0{mutant.path}\0{mutant.key}".encode("utf-8")).digest()
    if len(mutants) <= limit:
        return list(mutants)
    ranked = sorted(mutants, key=rank)
    first = {}
    for mutant in ranked:
        first.setdefault(mutant.path, mutant)
    chosen = {mutant.key for mutant in first.values()}
    for mutant in ranked:
        if len(chosen) >= limit:
            break
        chosen.add(mutant.key)
    return [mutant for mutant in mutants if mutant.key in chosen]


def accept(outcomes, accepted):
    """Return the outcomes with each listed survivor marked. Only a real survivor can be a listed equivalent."""
    return {key: "accepted_equivalent" if outcome == "survived" and key in accepted else outcome
            for key, outcome in outcomes.items()}


def stale(listed, in_scope, planned, outcomes):
    """Return a problem for each listed survivor that this change touches and that is no survivor any more.

    listed holds the keys of the head commit, those that the change adds included: a wrong entry must not land.
    planned holds the keys of every mutant of the change. A listed mutant that the sample left out has no outcome, so
    this run cannot say anything about it.
    """
    problems = []
    for key in sorted(listed):
        if not in_scope(key):
            continue
        if key not in planned:
            problems.append(f"stale accepted survivor: {key} names no mutant of the changed code")
        elif key in outcomes and outcomes[key] != "survived":
            problems.append(f"stale accepted survivor: {key} is {outcomes[key]}, not survived")
    return problems


def count(outcomes):
    counts = Counter(outcomes)
    return {**{name: counts[name] for name in OUTCOMES}, "total": sum(counts.values())}


@dataclass(frozen=True)
class Score:
    score: Fraction | None  # percent; None when no mutant is left to count
    strict: Fraction | None  # the same, with timeouts as not detected


def score(counts):
    """ADR 0002: (killed + timeout) / (total - accepted equivalents - mutants that failed to build or run)."""
    valid = counts["total"] - counts["accepted_equivalent"] - counts["compile_error"] - counts["runtime_error"]
    if valid <= 0:
        return Score(None, None)
    return Score(Fraction(100 * (counts["killed"] + counts["timeout"]), valid), Fraction(100 * counts["killed"], valid))


def judge(tier, counts, floor, max_timeout_share):
    """Return the problems of the mutants of one tier. An empty list is a pass."""
    problems = []
    result = score(counts).score
    if result is None:
        problems.append(f"{tier}: no mutant is left to score ({counts['total']} in total)")
    elif not result >= floor:
        problems.append(f"{tier}: score {percent(result)}% is below the floor of {percent(floor)}%")
    detected = counts["killed"] + counts["timeout"]
    if counts["timeout"] > max_timeout_share * detected:
        problems.append(f"{tier}: {counts['timeout']} of {detected} detected mutants timed out, more than "
                        f"{percent(100 * max_timeout_share)}%")
    errors = counts["compile_error"] + counts["runtime_error"]
    if errors > MAXIMUM_ERROR_SHARE * counts["total"]:
        problems.append(f"{tier}: {errors} of {counts['total']} mutants failed to build or run, more than "
                        f"{percent(100 * MAXIMUM_ERROR_SHARE)}%")
    undetected = counts["survived"] + counts["no_coverage"] + counts["ignored"]
    if tier == "T3" and undetected:
        problems.append(f"T3: {undetected} of {counts['total']} mutants were not detected and are not accepted")
    return problems


def percent(value):
    """Round down, so that a score just below its floor never looks like the floor."""
    hundredths = int(value * 100)
    return f"{hundredths // 100}.{hundredths % 100:02d}"
