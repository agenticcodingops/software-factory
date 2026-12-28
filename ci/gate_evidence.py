"""Collect the inputs to gate-result.py from this CI run."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args])


def risk(base, tested, folder):
    command = [sys.executable, "risk-map/risk_map.py", "--map", "risk-map.json", "--json"]
    if base and git("rev-parse", f"{base}^{{tree}}") != git("rev-parse", f"{tested}^{{tree}}"):
        command += ["--base", base, "--head", tested]
        map_bytes = git("show", f"{base}:risk-map.json")
    else:
        # A scheduled or manual run has no change range. Classify the whole tested tree.
        paths = folder / "tracked"
        paths.write_bytes(git("ls-files", "-z"))
        command += ["--paths-file", str(paths)]
        map_bytes = Path("risk-map.json").read_bytes()
    result = json.loads(subprocess.check_output(command))
    rules = sorted({rule for path in result["paths"] for rule in path["rules"]})
    return result["effective_tier"], {"sha256": sha256(map_bytes).hexdigest(), "rules": rules}


def collect():
    env = os.environ
    folder = Path(env["RUNNER_TEMP"])
    tested = git("rev-parse", "HEAD").decode().strip()
    if tested != env["GITHUB_SHA"]:
        raise ValueError("checkout differs from tested_sha")
    event = env["GITHUB_EVENT_NAME"]
    base = env.get("GATE_BASE") or None
    if event == "pull_request":
        if git("rev-parse", "HEAD^2").decode().strip() != env["GATE_HEAD"]:
            raise ValueError("tested merge does not contain the expected PR head as its second parent")
        base = git("rev-parse", "HEAD^1").decode().strip()
    if base == "0" * 40:
        base = None
    tier, source = risk(base, tested, folder)
    suites = []
    summary = ["| Suite | Passed | Total | Skipped |", "| --- | ---: | ---: | ---: |"]
    for name in json.loads(Path("ci/test-counts.json").read_text()):
        owner = {"journal-compat": "journal-compat", "bats-bootstrap": "bootstrap-tests"}.get(name, "repository")
        path = folder / "gate-counts" / ("gate-counts-" + owner) / (name + ".json")
        counts = {"tests_" + key: None for key in ("total", "failed", "passed", "skipped")}
        outcome = "unproven"
        if path.exists():
            record = json.loads(path.read_text())
            if record["name"] != name:
                raise ValueError(f"wrong count record for {name}")
            counts = {key: record[key.removeprefix("tests_")] for key in counts}
            outcome = record["verdict"]
        suites.append(dict(id=name, required=True, outcome=outcome, level="bounded" if outcome == "pass" else None,
                           seed=None, log_digest=None, risk_map_rule=None, not_applicable_reason=None, **counts))
        cells = [counts["tests_" + key] for key in ("passed", "total", "skipped")]
        summary.append("| " + " | ".join([name, *("?" if cell is None else str(cell) for cell in cells)]) + " |")
    with open(env["GITHUB_STEP_SUMMARY"], "a") as stream:
        stream.write("\n".join(summary) + "\n")
    digest = env.get("COVERAGE_DIGEST")
    return dict(schema_version=1, repository=env["GITHUB_REPOSITORY"], head_sha=env["GATE_HEAD"], tested_sha=tested,
                base_sha=base, event=event, tier=tier, tier_source=source, checks_outcome=env["CHECKS_OUTCOME"],
                suites=suites, run=dict(id=int(env["GITHUB_RUN_ID"]), attempt=int(env["GITHUB_RUN_ATTEMPT"]),
                                        workflow_ref=env["GITHUB_WORKFLOW_REF"]),
                generated_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), red_green=None,
                mutation=None, artifacts=[dict(name="python-coverage", sha256=digest)] if digest else [])


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(collect()))
