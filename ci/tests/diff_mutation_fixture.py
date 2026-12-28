#!/usr/bin/env python3
"""Plant a change for the self-test of the diff mutation gate, and check the verdict.

  python3 -I ci/tests/diff_mutation_fixture.py make NAME FOLDER              write a repository, print its two commits
  python3 -I ci/tests/diff_mutation_fixture.py check NAME RESULT EXIT        compare the result with scenarios.json
  python3 ci/tests/diff_mutation_fixture.py record TOOL_ENV                  run every scenario, and record the tool

A scenario is the folder "base" as one commit, and the folders of its "layers" on top of it as the next. The folders
of "before" also belong to the first commit. The recording is for the unit tests, which do not install mutmut.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

FIXTURES = Path(__file__).resolve().parent / "fixtures/diff-mutation"
RECORDING = FIXTURES.with_name("diff-mutation-mutmut.json")
STRYKER_RECORDING = FIXTURES.with_name("diff-mutation-stryker.json")
SCENARIOS = json.loads((FIXTURES / "scenarios.json").read_text(encoding="utf-8"))
# Fixed names and dates, so that a scenario has the same commits, and so the same seed, in every run.
IDENTITY = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "Fixture"), ("EMAIL", "fixture@users.noreply.github.com"), ("DATE", "2026-01-01T00:00:00Z"))}


def make(name, folder):
    folder = Path(folder)

    def git(*arguments):
        return subprocess.run(["git", "-C", str(folder), "-c", "commit.gpgSign=false", *arguments], check=True, text=True,
                              stdout=subprocess.PIPE, env={**os.environ, **IDENTITY}).stdout.strip()

    folder.mkdir(parents=True)
    git("init", "--quiet", "--template=")
    commits = []
    for layers in (["base", *SCENARIOS[name].get("before", ())], SCENARIOS[name]["layers"]):
        for layer in layers:
            # copyfile gives each file a new time: git can miss a change that keeps the size and the time of a file.
            shutil.copytree(FIXTURES / layer, folder, dirs_exist_ok=True, copy_function=shutil.copyfile)
        git("add", "--all", "--force")
        git("commit", "--quiet", "--message", " ".join(layers))
        commits.append(git("rev-parse", "HEAD"))
    return commits


def check(name, result, status):
    wanted = SCENARIOS[name]
    problems = []
    if status != wanted["exit"]:
        problems.append(f"the gate ended with exit status {status}, not {wanted['exit']}")
    if result["verdict"] != wanted["verdict"]:
        problems.append(f"the verdict is {result['verdict']}, not {wanted['verdict']}")
    if wanted["reason"] not in result["reason"]:
        problems.append(f"the reason does not say {wanted['reason']!r}: {result['reason']}")
    if bool(result["survivors"]) != wanted.get("survivors", False):
        problems.append(f"the result lists {len(result['survivors'])} survivors")
    if len(result["accepted"]) != wanted.get("accepted", 0):
        problems.append(f"the result lists {len(result['accepted'])} accepted survivors")
    for expected in wanted.get("gaps", []):
        if not any(expected in row["code"] for row in result["not_mutated"]):
            problems.append(f"missing gap: {expected}")
    return problems


def write_stryker_recording(recording):
    """Share identical plans across scenarios. Durations have no bearing on the plan."""
    plans, runs = {}, {}
    for name, row in recording.items():
        if "plan" not in row:
            runs[name] = row
            continue
        plan = row["plan"]
        for file in plan["files"].values():
            for mutant in file["mutants"]:
                mutant.pop("duration", None)
        same = next((key for key in plans if plans[key] == plan), name)
        plans[same] = plan
        runs[name] = {**row, "plan": same}
    STRYKER_RECORDING.write_text(json.dumps({"plans": plans, "runs": runs}, indent=1) + "\n", encoding="utf-8")


def stryker_record(name):
    records = json.loads(STRYKER_RECORDING.read_text(encoding="utf-8"))
    if name not in records["runs"]:
        return {}
    run = records["runs"][name]
    return {**run, "plan": records["plans"][run["plan"]]} if "plan" in run else run


def record(tool_env):
    """Run every scenario with the real tool, and write down what it answered."""
    sys.path.append(str(Path(__file__).resolve().parents[1]))
    from diff_mutation import cli

    class Recorder(cli.Runner):
        def attempt(self, command, cwd, name, limit=None, **options):
            status, text = super().attempt(command, cwd, name, limit, **options)
            if name in ("mutant list", "mutants", "record of lines"):
                answers[name] = json.loads(text)
            elif name == "mutmut run" and status == 0:
                stats = json.loads(Path(cwd, "mutants/mutmut-stats.json").read_text(encoding="utf-8"))
                answers[name] = {key: stats[key] for key in ("duration_by_test", "tests_by_mangled_function_name")}
                answers[name]["duration_by_test"] = dict.fromkeys(stats["duration_by_test"], 0)
            elif name == "parse JavaScript" and status == 0:
                answers.setdefault("syntax", []).append(json.loads(text))
            elif name == "Stryker mutation plan" and status == 0:
                plan = json.loads(Path(cwd, "plan.json").read_text(encoding="utf-8"))
                report = {key: plan[key] for key in ("files", "schemaVersion")}
                if "plan" in answers:
                    answers.setdefault("extra_plans", []).append(report)
                else:
                    answers["plan"] = report
            elif name == "add counters" and status == 0:
                answers.setdefault("counters", []).append(json.loads(text))
            elif name == "node --test with counters":
                record = Path(command[command.index("/ran") - 1], "lines")
                answers["ran"] = [status, text, record.read_text(encoding="utf-8") if record.exists() else ""]
            elif name == "node --test on original source":
                answers["baseline"] = [status, text]
            elif name == "node --test":
                answers.setdefault("tests", []).append([status, text])
            elif name.startswith("tests "):
                answers.setdefault("runs", {}).setdefault(name, []).append(status)
            return status, text

    cli.Runner = Recorder
    recording, javascript, failed = {}, {}, 0
    for name in SCENARIOS:
        answers = {}
        with TemporaryDirectory() as folder:
            base, head = make(name, Path(folder, "repo"))
            status = cli.main(["--repo", str(Path(folder, "repo")), "--base", base, "--head", head, "--tool-env", tool_env,
                               "--javascript-setup", SCENARIOS[name].get("setup", ""), "--output-dir", folder])
            failed += main("check", name, Path(folder, cli.RESULT), status)
        if answers:
            target = javascript if SCENARIOS[name].get("adapter") == "javascript" else recording
            target[name] = answers
    RECORDING.write_text(json.dumps(recording, indent=1) + "\n", encoding="utf-8")
    write_stryker_recording(javascript)
    return int(bool(failed))


def main(command, name, *arguments):
    if command == "record":
        return record(name)
    if command == "make":
        base, head = make(name, *arguments)
        print(f"base={base}\nhead={head}")
        return 0
    path, status = arguments
    problems = check(name, json.loads(Path(path).read_text(encoding="utf-8")), int(status))
    for problem in problems:
        print(f"{name}: {problem}")
    if not problems:
        print(f"{name}: the gate gave the expected verdict, {SCENARIOS[name]['verdict']}")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
