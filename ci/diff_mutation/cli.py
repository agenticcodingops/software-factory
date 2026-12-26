"""Run the gate: find the changed code, mutate it, apply the rules, and always write a result."""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import uuid

from . import GateError, changes, report, risk_map, rules
from .adapters import Context
from .config import Config, parse
from .mutmut_adapter import Mutmut

ADAPTERS = (Mutmut(),)
RESULT = "diff-mutation-result.json"
# Files and settings of the job. The code under test does not need them, and could write its own verdict to them.
PRIVATE = ("GITHUB_", "RUNNER_", "ACTIONS_", "INPUT_", "SF_")


def valid_key(key):
    return any(adapter.valid_key(key) for adapter in ADAPTERS)


def load_config(repository, base, head, path):
    """Return the policy of the base commit with the test settings and accepted survivors of the head commit.

    Also return the keys that the base commit accepted. A repository with no config gets the built-in policy.
    """
    found = []
    for commit in (base, head):
        content = repository.read(commit, path)
        try:
            found.append(parse(content.decode("utf-8"), valid_key) if content is not None else Config())
        except UnicodeDecodeError:
            raise GateError("config: must be UTF-8") from None
    policy, run = found
    return Config(floors=policy.floors, max_timeout_share=policy.max_timeout_share, max_mutants=policy.max_mutants,
                  test_files=policy.test_files, exclude=policy.exclude, requirements=run.requirements, tests=run.tests,
                  pytest_args=run.pytest_args, accepted=run.accepted), frozenset(policy.accepted)


def scope(changed, config, adapters=ADAPTERS):
    """Sort the changed T2 and T3 files: what to mutate, what owes nothing and why, and what the gate cannot judge."""
    targets, skipped, problems = [], [], []

    def skip(change, case, reason):
        skipped.append({"path": change.path, "tier": change.tier, "case": case, "reason": reason})

    for change in changed:
        path, shown = change.path, risk_map.shown(change.path)
        # ADR 0002: no exclusion counts for a path that no rule of the risk map matches.
        excluded = None if change.no_rule else config.exclusion(path)
        adapter = next((adapter for adapter in adapters if path.endswith(adapter.suffixes)), None)
        if change.exclusion:
            skip(change, "excluded by the risk map", change.exclusion)
        elif change.head is None and change.regular:
            skip(change, "deleted", "nothing is left to mutate")
        elif not change.no_rule and risk_map.matches_any(config.test_files, path):
            skip(change, "test file", "test_files in the config of the base commit names it")
        elif excluded:
            skip(change, "excluded by the config", excluded)
        elif not change.regular:
            problems.append(f"{shown}: a symbolic link or a submodule cannot be mutated")
        elif change.dependency_file and changes.versions_only(change.removed, change.added):
            skip(change, "dependency update", "only versions and digests changed in a dependency file")
        elif adapter is None:
            problems.append(f"{shown}: no mutation tool supports this file; exclude it with a reason, or add an adapter")
        else:
            try:
                found = adapter.inspect(change)
            except GateError as error:
                problems.append(str(error))
                continue
            if found.unchanged:
                skip(change, "no code changed", found.unchanged)
            targets.append((change, adapter, found))
    return targets, skipped, problems


def unmutated(found, mutants):
    """Name the changed code of one file that got no mutants."""
    mutated = {mutant.unit for mutant in mutants if mutant.path == found.path}
    names = [f"function {unit.removeprefix('x_').removeprefix('xǁ').replace('ǁ', '.')}" for unit in sorted(found.changed - mutated)]
    if found.outside:
        names.append(f"code outside a function, line {', '.join(map(str, found.lines))}" if found.lines
                     else "code outside a function, removed")
    return [{"path": found.path, "code": name} for name in names]


class Runner:
    """Start the tools. Their output is text of the change, so it must not reach the runner as a command."""

    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds

    def __call__(self, command, cwd, name, stdin=""):
        environment = {key: value for key, value in os.environ.items() if not key.startswith(PRIVATE)}
        environment["PATH"] = str(Path(command[0]).parent) + os.pathsep + environment.get("PATH", os.defpath)
        process = subprocess.Popen(command, cwd=cwd, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        timed_out = False
        try:
            output, _ = process.communicate(stdin.encode("utf-8"), timeout=max(1, self.deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            # Also when it ended well: a test can leave a process behind.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if timed_out:
            output, _ = process.communicate()
        text = output.decode("utf-8", "replace")
        if timed_out or process.returncode:
            quoted(name, text)
            if timed_out:
                raise GateError(f"{name} did not end within the time limit")
            last = [line.strip() for line in text.splitlines() if line.strip()][-1:] or ["no output"]
            raise GateError(f"{name} ended with exit status {process.returncode}: {risk_map.shown(last[0])[:300]}")
        return text


def quoted(name, text):
    # https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands#stopping-and-starting-workflow-commands
    token = uuid.uuid4().hex
    print(f"Output of {name}:\n::stop-commands::{token}\n{text}\n::{token}::", flush=True)


def evaluate(options, result, folder, adapters=ADAPTERS, execute=None):
    """Fill the result. Raise GateError when the change cannot be judged."""
    repository = changes.Repository(options.repo)
    head, base = repository.commit(options.head, "head"), repository.commit(options.base, "base")
    result.update(head_sha=head, base_sha=base, seed=options.seed or head)
    config, known = load_config(repository, base, head, options.config)
    result["merge_base_sha"], classes, changed = changes.read(repository, base, head, options.risk_map)
    result["effective_tier"] = classes["effective_tier"]
    targets, result["skipped"], problems = scope(changed, config, adapters)
    result["languages"] = sorted({adapter.language for _, adapter, found in targets if not found.unchanged})
    if options.scope_only:
        return problems
    if problems:
        return problems

    execute = execute or Runner(60 * options.timeout_minutes)
    tiers = {change.path: change.tier for change, _, _ in targets}
    deleted = [change.path for change in changed if change.head is None and not change.exclusion]
    planned, contexts = [], []
    for adapter in adapters:
        own = [found for _, chosen, found in targets if chosen is adapter]
        wanted = [found for found in own if not found.unchanged]
        if not wanted:
            continue
        place = Path(folder, adapter.language)
        place.mkdir()
        context = Context(repository=repository, head=head, config=config, folder=place, execute=execute, options=options,
                          versions=result["tool_versions"])
        adapter.prepare(context)
        mutants = adapter.plan(context, wanted)
        result["selection"][adapter.language] = adapter.level
        planned += mutants
        contexts.append((adapter, context))
        for found in wanted:
            gaps = unmutated(found, mutants)
            result["not_mutated"] += gaps
            if not any(mutant.path == found.path for mutant in mutants):
                problems.append(f"{risk_map.shown(found.path)}: the changed code gave no mutants: "
                                + "; ".join(gap["code"] for gap in gaps))
    if problems:
        return problems

    outcomes = {}
    chosen = rules.sample(planned, config.max_mutants, result["seed"])
    for adapter, context in contexts:
        own = [mutant for mutant in chosen if mutant.path.endswith(adapter.suffixes)]
        adapter.run(context, own)
        outcomes.update(adapter.parse(context, own))
    if set(outcomes) != {mutant.key for mutant in chosen}:
        raise GateError("the mutation tools did not report every mutant exactly once")

    def in_scope(key):
        return any(adapter.valid_key(key) and adapter.in_scope(
            key, [found for _, own, found in targets if own is adapter], deleted) for adapter in adapters)
    problems += rules.stale(config.accepted, in_scope, {mutant.key for mutant in planned}, outcomes)
    outcomes = rules.accept(outcomes, config.accepted)
    result["accepted"] = [{"key": key, "reason": config.accepted[key], "new": key not in known}
                          for key, outcome in outcomes.items() if outcome == "accepted_equivalent"]
    if not chosen:
        return problems

    result.update(level="sampled" if len(chosen) < len(planned) else "exhaustive", mutants_run=len(chosen),
                  mutants_planned=len(planned), counts=rules.count(outcomes.values()), tier=max(tiers[m.path] for m in chosen))
    result["survivors"] = [{"key": m.key, "path": m.path, "line": m.line, "mutator": m.change, "tier": tiers[m.path],
                            "outcome": outcomes[m.key]} for m in chosen if outcomes[m.key] in ("survived", "no_coverage", "ignored")]
    for path in sorted({mutant.path for mutant in chosen}):
        result["files"].append({"path": path, "tier": tiers[path],
                                "counts": rules.count(outcomes[m.key] for m in chosen if m.path == path)})
    for tier in sorted({tiers[mutant.path] for mutant in chosen}):
        counts = rules.count(outcomes[m.key] for m in chosen if tiers[m.path] == tier)
        scores = rules.score(counts)
        result["tiers"][tier] = {"floor": float(rules.percent(config.floors[tier])), "counts": counts, **{
            name: None if value is None else float(rules.percent(value))
            for name, value in (("score", scores.score), ("strict_score", scores.strict))}}
        problems += rules.judge(tier, counts, config.floors[tier], config.max_timeout_share)
    # The highest tier has the highest floor, so its numbers are the ones to quote for the change.
    result.update({key: result["tiers"][result["tier"]][key] for key in ("floor", "score", "strict_score")})
    return problems


def empty_result(options):
    return {"schema_version": 1, "evidence": "diff-mutation", "verdict": "fail", "reason": "", "problems": [],
            "head_sha": options.head, "base_sha": options.base, "merge_base_sha": None, "effective_tier": None, "tier": None,
            "floor": None, "score": None, "strict_score": None, "counts": rules.count(()), "level": None, "mutants_run": 0,
            "mutants_planned": 0, "seed": options.seed, "selection": {}, "tool_versions": {}, "languages": [], "tiers": {},
            "files": [], "survivors": [], "accepted": [], "not_mutated": [], "skipped": []}


def conclude(result, problems):
    result["problems"] = problems
    if problems:
        result["verdict"] = "fail"
        result["reason"] = problems[0] + (f" (and {len(problems) - 1} more)" if problems[1:] else "")
    elif result["mutants_run"]:
        result["verdict"] = "pass"
        result["reason"] = "; ".join(f"{tier}: score {row['score']:.2f}% meets the floor of {row['floor']:.2f}%"
                                     for tier, row in result["tiers"].items())
    else:
        result["verdict"] = "not_applicable"
        cases = sorted({row["case"] for row in result["skipped"]})
        result["reason"] = (f"no changed T2 or T3 path has code to mutate: {', '.join(cases)}" if cases
                            else "no T2 or T3 path changed")


def append(variable, text):
    if path := os.environ.get(variable):
        with open(path, "a", encoding="utf-8") as output:
            output.write(text)


def arguments(argv):
    parser = argparse.ArgumentParser(prog="diff-mutation.py", allow_abbrev=False,
                                     description="Mutate the code that a change touches in risk tiers T2 and T3.")
    parser.add_argument("--repo", required=True, help="checkout of the repository under test")
    parser.add_argument("--base", required=True, help="commit that the change goes into")
    parser.add_argument("--head", required=True, help="last commit of the change")
    parser.add_argument("--config", default="ci/diff-mutation.toml", help="config file in the repository (default: %(default)s)")
    parser.add_argument("--risk-map", default=risk_map.DEFAULT_MAP, help="risk map in the repository (default: %(default)s)")
    parser.add_argument("--seed", default="", help="seed of the sample (default: the head commit)")
    parser.add_argument("--output-dir", help="folder for the result")
    parser.add_argument("--timeout-minutes", type=float, default=30, help="limit for all tools together (default: %(default)s)")
    parser.add_argument("--tool-python", default=sys.executable, help="Python that runs the tests, in a new environment")
    parser.add_argument("--tool-env", help="use this virtual environment and install nothing, for a local run")
    parser.add_argument("--scope-only", action="store_true", help="only write which languages the change needs")
    options = parser.parse_args(argv)
    if not options.scope_only and not options.output_dir:
        parser.error("--output-dir is required")
    return options


def main(argv=None):
    options = arguments(argv)
    result = empty_result(options)
    with TemporaryDirectory(prefix="diff-mutation-", ignore_cleanup_errors=True) as folder:
        try:
            problems = evaluate(options, result, folder)
        except GateError as error:
            problems = [str(error)]
        except Exception as error:  # a result must exist for every run, and this one is never a pass
            problems = [f"error in the gate: {type(error).__name__}: {risk_map.shown(str(error))[:300]}"]
    if options.scope_only:
        # Never a verdict. The full run that follows meets the same problems again, and fails.
        print("diff-mutation: languages in scope: " + (", ".join(result["languages"]) or "none"))
        append("GITHUB_OUTPUT", "".join(f"{adapter.language}={str(adapter.language in result['languages']).lower()}\n"
                                        for adapter in ADAPTERS))
        return 0
    conclude(result, problems)
    path = Path(options.output_dir).resolve() / RESULT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    append("GITHUB_STEP_SUMMARY", report.markdown(result))
    append("GITHUB_OUTPUT", f"verdict={result['verdict']}\nscore={'' if result['score'] is None else result['score']}\nresult-path={path}\n")
    for problem in problems:
        print(f"diff-mutation: {problem}")
    print(f"diff-mutation: {result['verdict'].replace('_', ' ')}: {result['reason']}")
    return int(result["verdict"] == "fail")
