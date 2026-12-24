#!/usr/bin/env python3
"""Run the offline mutation suite of each guard and reject coverage regressions."""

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


def mutate(name, guard, shared):
    """Run mutmut on one guard in its own workspace. Return its statistics and its results output."""
    config = {**shared, "source_paths": [f"hosting/paperclip-hermes/tools/{name}.py"],
              "pytest_add_cli_args_test_selection": guard["tests"]}
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    with TemporaryDirectory(prefix=f"{name}-mutation-") as temporary:
        workspace = Path(temporary)
        for path in shared["also_copy"]:
            shutil.copytree(path, workspace / path, ignore=shutil.ignore_patterns(".terraform", "__pycache__"))
        # A JSON list of plain strings is also a TOML array.
        lines = ["[tool.mutmut]", *(f"{key} = {json.dumps(value)}" for key, value in config.items())]
        (workspace / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

        subprocess.run(["mutmut", "run", "--max-children", "4"], cwd=workspace, env=env, check=True)
        results = subprocess.run(["mutmut", "results"], cwd=workspace, env=env, check=True, capture_output=True, text=True).stdout
        print(results, end="")
        subprocess.run(["mutmut", "export-cicd-stats"], cwd=workspace, env=env, check=True)
        return json.loads((workspace / "mutants/mutmut-cicd-stats.json").read_text(encoding="utf-8")), results


def report(name, stats, findings):
    total, killed, survived, untested = (stats[key] for key in ("total", "killed", "survived", "no_tests"))
    other = total - killed - survived - untested
    score = 100 * killed / total if total else 0
    summary = (
        f"### Mutation testing of {name}.py\n\n"
        f"**Mutation score {score:.2f}%** ({killed} of {total} mutants killed)\n\n"
        f"Survived: {survived}. No tests: {untested}. Other outcomes: {other}.\n"
    )
    if findings:
        summary += "\n" + "\n".join(f"- {finding}" for finding in findings) + "\n"
    print(summary, flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as output:
            output.write(summary + "\n")


def main():
    settings = tomllib.loads(Path("ci/mutation.toml").read_text(encoding="utf-8"))
    guards = settings["guards"]
    if not guards:
        raise SystemExit("ci/mutation.toml lists no guards")
    for guard in guards.values():
        if any(not isinstance(reason, str) or not reason.strip() or "\n" in reason
               for reason in guard["accepted_survivors"].values()):
            raise SystemExit("Each accepted survivor needs a one-line reason")
    failed = False
    for name, guard in guards.items():
        stats, results = mutate(name, guard, settings["mutmut"])
        findings = regression_findings(stats, results, guard["accepted_survivors"])
        report(name, stats, findings)
        failed = failed or bool(findings)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
