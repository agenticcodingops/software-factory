#!/usr/bin/env python3
"""Run the offline plan guard mutation suite and report its score."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import tomllib


def main():
    config = Path("ci/mutation.toml")
    paths = tomllib.loads(config.read_text(encoding="utf-8"))["tool"]["mutmut"]["also_copy"]
    env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    with TemporaryDirectory(prefix="plan-guard-mutation-") as temporary:
        workspace = Path(temporary)
        for path in paths:
            shutil.copytree(path, workspace / path, ignore=shutil.ignore_patterns(".terraform", "__pycache__"))
        shutil.copyfile(config, workspace / "pyproject.toml")

        subprocess.run(["mutmut", "run", "--max-children", "4"], cwd=workspace, env=env, check=True)
        subprocess.run(["mutmut", "results"], cwd=workspace, env=env, check=True)
        subprocess.run(["mutmut", "export-cicd-stats"], cwd=workspace, env=env, check=True)
        stats = json.loads((workspace / "mutants/mutmut-cicd-stats.json").read_text(encoding="utf-8"))

    total, killed, survived, untested = (stats[key] for key in ("total", "killed", "survived", "no_tests"))
    other = total - killed - survived - untested
    if not total:
        raise SystemExit("Mutmut generated no mutants")
    summary = (
        "### Plan guard mutation testing\n\n"
        f"**Mutation score {100 * killed / total:.2f}%** ({killed} of {total} mutants killed)\n\n"
        f"Survived: {survived}. No tests: {untested}. Other outcomes: {other}.\n"
    )
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as output:
            output.write(summary)
    return int(other != 0)


if __name__ == "__main__":
    raise SystemExit(main())
