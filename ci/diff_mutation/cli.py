"""Run the gate: find the changed code, mutate it, apply the rules, and always write a result."""

import argparse
import ctypes
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import time
import uuid

from . import GateError, changes, report, risk_map, rules
from .adapters import Context
from .config import Config, parse
from .mutmut_adapter import Mutmut
from .stryker_adapter import Stryker

ADAPTERS = (Mutmut(), Stryker())
RESULT = "diff-mutation-result.json"
WHOLE_FILE = "the whole file"
# Files and settings of the job. The code under test does not need them, and could write its own verdict to them.
PRIVATE = ("GITHUB_", "RUNNER_", "ACTIONS_", "INPUT_", "SF_")
PR_SET_CHILD_SUBREAPER = 36  # linux/prctl.h
ACCEPTED = {"accepted": "accepted_survivors", "unmutated": "accepted_unmutated", "removals": "accepted_removals"}
# In every result and every summary: nobody should read more into a pass than it proves.
TRUST = ("The tests of the change run with the rights of this job. The gate finds weak tests, but it cannot stop tests that "
         "are written to deceive it, so review changed tests, conftest.py files, pytest settings and JavaScript tests.")


def valid_key(key):
    return any(adapter.valid_key(key) for adapter in ADAPTERS)


def load_config(repository, base, head, path):
    """Return the policy of the base commit with the test settings of the head commit.

    Also return the survivor keys that the head commit lists, and every exception that the change adds. An exception
    counts only when both commits have it: a change can take one away, but not give one to itself. A repository with no
    config gets the built-in policy.
    """
    found = []
    for commit in (base, head):
        content = repository.read(commit, path)
        try:
            found.append(parse(content.decode("utf-8"), valid_key) if content is not None else Config())
        except UnicodeDecodeError:
            raise GateError("config: must be UTF-8") from None
    policy, new = found
    later = [{"list": "test_files", "entry": glob, "reason": ""} for glob in new.test_files if glob not in policy.test_files]
    later += [{"list": "exclude", "entry": ", ".join(entry[0]), "reason": entry[1]} for entry in new.exclude
              if entry not in policy.exclude]
    both = {}
    for name, table in ACCEPTED.items():
        old, wanted = getattr(policy, name), getattr(new, name)
        both[name] = {key: reason for key, reason in old.items() if key in wanted}
        later += [{"list": table, "entry": key, "reason": reason} for key, reason in wanted.items() if key not in old]
    config = dataclasses.replace(policy, **both, requirements=new.requirements, tests=new.tests, pytest_args=new.pytest_args)
    return config, frozenset(new.accepted), later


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
            skip(change, "code removed", WHOLE_FILE)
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
            elif not found.changed and all(gap.removed for gap in found.gaps):
                skip(change, "code removed", ", ".join(gap.code for gap in found.gaps))
            targets.append((change, adapter, found))
    return targets, skipped, problems


def judge_gap(gap, change, config):
    """Return the row of a gap for the result, and the problem that it is, if any."""
    table = "removals" if gap.removed else "unmutated"
    # ADR 0002: no exclusion counts for a path that no rule of the risk map matches.
    reason = None if change.no_rule else getattr(config, table).get(f"{gap.path}::{gap.name}")
    fails = change.tier in gap.fails and reason is None
    row = {"path": gap.path, "code": gap.code, "key": f"{gap.path}::{gap.name}", "tier": change.tier, "removed": gap.removed, "accepted": reason, "fails": fails}
    if not fails:
        return row, None
    what = "removed" if gap.removed else "changed, and no mutant checks"
    return row, (f"{risk_map.shown(gap.path)}: {what}: {gap.code}. If that is right, first add "
                 f"{risk_map.shown(f'{gap.path}::{gap.name}')} to {ACCEPTED[table]}, in a change of its own")


def judge_gaps(result, gaps, targets, planned, config):
    """Record every gap of the change, and return the problems."""
    own = {change.path: change for change, _, _ in targets}
    judged = [judge_gap(gap, own[gap.path], config) for gap in gaps]
    result["not_mutated"] = [row for row, _ in judged]
    problems = [problem for _, problem in judged if problem]
    if problems:
        return problems
    # A pass needs at least one mutant, and one in each tier with a changed function, unless the base accepts all of it.
    functions = {change.path for change, _, found in targets if found.changed}
    mutated = {own[mutant.path].tier for mutant in planned}
    unchanged = {row["path"] for row in result["skipped"] if row["case"] == "no code changed"}
    unchecked = [row for row in result["not_mutated"] if not row["removed"] and row["accepted"] is None
                 and row["path"] not in unchanged and row["tier"] not in mutated and (not planned or row["path"] in functions)]
    if unchecked:
        return ["the changed code gave no mutants: "
                + "; ".join(f"{risk_map.shown(row['path'])} ({row['tier']}): {row['code']} [{risk_map.shown(row['key'])}]"
                            for row in unchecked)
                + f". If that is right, first add each key in brackets to {ACCEPTED['unmutated']}, in a change of its own"]
    if not planned:
        result["skipped"] += [{"path": row["path"], "tier": row["tier"], "case": "accepted without mutants",
                               "reason": f"{row['code']}: {row['accepted']}"}
                              for row in result["not_mutated"] if not row["removed"] and row["path"] not in unchanged]
    return []


def below(root):
    """Return every process that started below a process and still exists."""
    parents = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                fields = (entry / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
            except OSError:  # it ended in the meantime
                continue
            parents[int(entry.name)] = int(fields[1])
    found, wanted = [], [root]
    while wanted:
        parent = wanted.pop()
        children = [pid for pid, own in parents.items() if own == parent]
        found += children
        wanted += children
    return found


class Runner:
    """Start the tools. Their output is text of the change, so it must not reach the runner as a command.

    No process of a tool lives on when a call returns. One that did could disturb the next test run, or rewrite the
    result after the gate wrote it.
    """
    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds
        # Linux then gives this process every orphan below it, also one that left its process group and session.
        prctl = getattr(ctypes.CDLL(None), "prctl", None)
        if prctl is None or prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
            raise GateError("the gate runs tests only on Linux, where it can stop every process that they leave behind")

    def attempt(self, command, cwd, name, limit=None, stdin="", environment=()):
        """Return the exit status and the output. The status is None when the command did not end within its own limit."""
        left = self.deadline - time.monotonic()
        variables = {key: value for key, value in os.environ.items() if not key.startswith(PRIVATE)}
        variables["PATH"] = str(Path(command[0]).parent) + os.pathsep + variables.get("PATH", os.defpath)
        # mutmut takes the tests of its own check from a set, so its result would change from run to run.
        variables["PYTHONHASHSEED"] = "0"
        variables.update(environment)
        # Files and not pipes: a process that the command leaves behind keeps a pipe open, and that looks like a hang.
        with TemporaryFile() as given, TemporaryFile() as output:
            given.write(stdin.encode("utf-8"))
            given.seek(0)
            process = subprocess.Popen(command, cwd=cwd, env=variables, stdin=given, stdout=output, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            try:
                status = process.wait(max(0, left if limit is None else min(left, limit)))
            except subprocess.TimeoutExpired:
                status = None
                process.kill()
                process.wait()
            finally:
                self.stop_all(name)
            output.seek(0)
            text = output.read().decode("utf-8", "replace")
        if status is None and (limit is None or left < limit):
            quoted(name, text)
            raise GateError(f"{name} did not end within the time limit")
        return status, text

    @staticmethod
    def stop_all(name):
        end = time.monotonic() + 10
        while found := below(os.getpid()):
            if time.monotonic() > end:
                raise GateError(f"{name} left a process behind that cannot be stopped")
            for pid in found:
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                pass
            time.sleep(0.01)

    def show(self, name, text):
        quoted(name, text)

    def __call__(self, command, cwd, name, stdin=""):
        status, text = self.attempt(command, cwd, name, stdin=stdin)
        if status:
            quoted(name, text)
            last = [line.strip() for line in text.splitlines() if line.strip()][-1:] or ["no output"]
            raise GateError(f"{name} ended with exit status {status}: {risk_map.shown(last[0])[:300]}")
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
    config, listed, result["later"] = load_config(repository, base, head, options.config)
    result["merge_base_sha"], classes, changed = changes.read(repository, base, head, options.risk_map)
    result["effective_tier"] = classes["effective_tier"]
    targets, result["skipped"], problems = scope(changed, config, adapters)
    result["languages"] = sorted({adapter.language for _, adapter, found in targets if found.changed})
    if len(result["languages"]) > 1:
        problems.append("one run of the gate cannot test Python and JavaScript together. Call the gate once for each language, each time "
                        "with a config that excludes the other one, or split the change")
    if options.scope_only:
        return problems
    if problems:
        return problems

    tiers = {change.path: change.tier for change, _, _ in targets}
    gaps = [gap for _, _, found in targets for gap in found.gaps]
    deleted = [change.path for change in changed if change.head is None and not change.exclusion]
    planned, contexts = [], []
    for adapter in adapters:
        own = [found for _, chosen, found in targets if chosen is adapter]
        wanted = [found for found in own if found.changed]
        if not wanted:
            continue
        execute = execute or Runner(60 * options.timeout_minutes)
        place = Path(folder, adapter.language)
        place.mkdir()
        context = Context(repository=repository, head=head, config=config, folder=place, execute=execute, options=options,
                          versions=result["tool_versions"])
        adapter.prepare(context)
        mutants, more = adapter.plan(context, wanted)
        result["selection"][adapter.language] = adapter.level
        result["skipped"] += [{"path": path, "tier": tiers[path], "case": "no code changed", "reason": reason}
                              for path, reason in context.unchanged.items()]
        planned += mutants
        strict = [gap for gap in more if gap.lines and tiers[gap.path] == "T3"]
        gaps += [gap for gap in more if gap not in strict]
        if strict:
            gaps += adapter.settle(context, strict)
        contexts.append((adapter, context))
    problems += judge_gaps(result, gaps, targets, planned, config)
    if problems:
        return problems

    outcomes = {}
    chosen = rules.sample(planned, config.max_mutants, result["seed"])
    for adapter, context in contexts:
        own = [mutant for mutant in chosen if mutant.path.endswith(adapter.suffixes)]
        outcomes.update(adapter.run(context, own))
    if set(outcomes) != {mutant.key for mutant in chosen}:
        raise GateError("the mutation tools did not report every mutant exactly once")

    def in_scope(key):
        return any(adapter.valid_key(key) and adapter.in_scope(
            key, [found for _, own, found in targets if own is adapter], deleted) for adapter in adapters)
    problems += rules.stale(listed, in_scope, {mutant.key for mutant in planned}, outcomes)
    outcomes = rules.accept(outcomes, config.accepted)
    result["accepted"] = [{"key": key, "reason": config.accepted[key]}
                          for key, outcome in outcomes.items() if outcome == "accepted_equivalent"]
    if not chosen:
        return problems

    result.update(level="sampled" if len(chosen) < len(planned) else "exhaustive", mutants_run=len(chosen),
                  mutants_planned=len(planned), counts=rules.count(outcomes.values()), tier=max(tiers[m.path] for m in chosen))
    result["survivors"] = [{"key": m.key, "path": m.path, "line": m.line, "mutator": m.change, "tier": tiers[m.path],
                            "outcome": outcomes[m.key]} for m in chosen if outcomes[m.key] in ("survived", "no_coverage", "ignored")]
    result["undecided"] = [{"key": m.key, "path": m.path, "line": m.line, "mutator": m.change, "tier": tiers[m.path],
                            "outcome": outcomes[m.key]} for m in chosen if outcomes[m.key] in ("timeout", "compile_error", "runtime_error")]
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
            "files": [], "survivors": [], "undecided": [], "accepted": [], "later": [], "not_mutated": [], "skipped": [], "trust": TRUST}


def verdict_line(result):
    """Say on one line what passed, and what the score leaves out."""
    parts = []
    for tier, row in result["tiers"].items():
        parts.append(f"{tier}: score {row['score']:.2f}% meets the floor of {row['floor']:.2f}%")
        if number := row["counts"]["accepted_equivalent"]:
            parts[-1] += f", with {number} of {row['counts']['total']} mutants accepted as equivalent and left out"
    unchecked = sum(not row["removed"] for row in result["not_mutated"])
    if unchecked:
        parts.append(f"{unchecked} changed {'part' if unchecked == 1 else 'parts'} of the code got no mutants")
    removed = [row["code"] for row in result["not_mutated"] if row["removed"]]
    removed += [row["path"] for row in result["skipped"] if row["reason"] == WHOLE_FILE]
    if removed:
        parts.append("code removed: " + risk_map.shown(", ".join(removed)))
    return "; ".join(parts)


def conclude(result, problems):
    result["problems"] = problems
    if problems:
        result["verdict"] = "fail"
        result["reason"] = problems[0] + (f" (and {len(problems) - 1} more)" if problems[1:] else "")
    elif result["mutants_run"]:
        result["verdict"] = "pass"
        result["reason"] = verdict_line(result)
    else:
        result["verdict"] = "not_applicable"
        cases = sorted({f"code removed ({risk_map.shown(row['path'])}: {risk_map.shown(row['reason'])})"
                        if row["case"] == "code removed" else row["case"] for row in result["skipped"]})
        removed = [row["code"] for row in result["not_mutated"] if row["removed"]]
        if removed and not any(case.startswith("code removed") for case in cases):
            cases = sorted(set(cases) | {f"code removed ({risk_map.shown(', '.join(removed))})"})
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
    parser.add_argument("--javascript-setup", default="", help="install the consumer node_modules for node --test")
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
    content = (json.dumps(result, indent=2) + "\n").encode("utf-8")
    path.write_bytes(content)
    append("GITHUB_STEP_SUMMARY", report.markdown(result))
    append("GITHUB_OUTPUT", f"verdict={result['verdict']}\nscore={'' if result['score'] is None else result['score']}\nresult-path={path}\n"
           # The job compares it just before the upload.
           f"digest={hashlib.sha256(content).hexdigest()}\n")
    for problem in problems:
        print(f"diff-mutation: {problem}")
    print(f"diff-mutation: {result['verdict'].replace('_', ' ')}: {result['reason']}")
    return int(result["verdict"] == "fail")
