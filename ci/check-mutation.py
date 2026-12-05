#!/usr/bin/env python3
"""Run the offline plan guard mutation suite and reject coverage regressions."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import tomllib


def regression_findings(stats, results, accepted):
    """Compare mutmut's results output with the reviewed equivalent survivors."""
    survivors = {
        line.strip().removesuffix(": survived")
        for line in results.splitlines() if line.strip().endswith(": survived")
    }
    findings = []
    if not stats["total"]:
        findings.append("Mutmut generated no mutants")
    if len(survivors) != stats["survived"]:
        findings.append("Survivor IDs do not match the exported survivor count")
    for mutant in sorted(survivors - accepted.keys()):
        findings.append(f"Unexpected survivor: {mutant}")
    for mutant in sorted(accepted.keys() - survivors):
        findings.append(f"Stale accepted survivor: {mutant}")
    if stats["no_tests"]:
        findings.append(f"Mutants with no tests: {stats['no_tests']}")
    other = stats["total"] - stats["killed"] - stats["survived"] - stats["no_tests"]
    if other:
        findings.append(f"Other mutation outcomes: {other}")
    return findings


def main():
    config = Path("ci/mutation.toml")
    settings = tomllib.loads(config.read_text(encoding="utf-8"))
    paths = settings["tool"]["mutmut"]["also_copy"]
    accepted = settings["plan_guard"]["accepted_survivors"]
    if any(not isinstance(reason, str) or not reason.strip() or "\n" in reason for reason in accepted.values()):
        raise SystemExit("Each accepted survivor needs a one-line reason")
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    with TemporaryDirectory(prefix="plan-guard-mutation-") as temporary:
        workspace = Path(temporary)
        for path in paths:
            shutil.copytree(path, workspace / path, ignore=shutil.ignore_patterns(".terraform", "__pycache__"))
        shutil.copyfile(config, workspace / "pyproject.toml")

        subprocess.run(["mutmut", "run", "--max-children", "4"], cwd=workspace, env=env, check=True)
        results = subprocess.run(["mutmut", "results"], cwd=workspace, env=env, check=True, capture_output=True, text=True).stdout
        print(results, end="")
        subprocess.run(["mutmut", "export-cicd-stats"], cwd=workspace, env=env, check=True)
        stats = json.loads((workspace / "mutants/mutmut-cicd-stats.json").read_text(encoding="utf-8"))

    total, killed, survived, untested = (stats[key] for key in ("total", "killed", "survived", "no_tests"))
    other = total - killed - survived - untested
    findings = regression_findings(stats, results, accepted)
    score = 100 * killed / total if total else 0
    summary = (
        "### Plan guard mutation testing\n\n"
        f"**Mutation score {score:.2f}%** ({killed} of {total} mutants killed)\n\n"
        f"Survived: {survived}. No tests: {untested}. Other outcomes: {other}.\n"
    )
    if findings:
        summary += "\n" + "\n".join(f"- {finding}" for finding in findings) + "\n"
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as output:
            output.write(summary)
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
