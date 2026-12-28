#!/usr/bin/env python3
"""Write and check the v1 gate result. Validate only the vocabulary used by this schema."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.append(str(ROOT / "ci"))
from diff_mutation import rules as mutation_rules

SCHEMA = ROOT / "factory/schemas/gate-result.v1.json"
TYPES = {dict: "object", list: "array", bool: "boolean", int: "integer", float: "number",
         str: "string", type(None): "null"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def shape(value, spec, path):
    kind = TYPES[type(value)]
    allowed = spec.get("type", [])
    if isinstance(allowed, str):
        allowed = [allowed]
    require(not allowed or kind in allowed or kind == "integer" and "number" in allowed, f"{path}: wrong type")
    if "enum" in spec:
        require(value in spec["enum"], f"{path}: unknown value")
    if "const" in spec:
        require(value == spec["const"], f"{path}: unknown version")
    if value is None:
        return
    if "properties" in spec:
        keys = set(spec["properties"])
        require(keys == value.keys(), f"{path}: missing or unknown keys {sorted(keys ^ value.keys())}")
        for key, child in spec["properties"].items():
            shape(value[key], child, f"{path}.{key}")
    if "items" in spec:
        require(len(value) >= spec.get("minItems", 0), f"{path}: empty")
        for item in value:
            shape(item, spec["items"], path + "[]")
    if "pattern" in spec:
        require(re.search(spec["pattern"], value) and not value.endswith("\n"), f"{path}: invalid text")
    if spec.get("format") == "date-time":
        datetime.fromisoformat(value)
    if "minimum" in spec:
        require(value >= spec["minimum"], f"{path}: below minimum")
    if "maximum" in spec:
        require(value <= spec["maximum"], f"{path}: above maximum")


def reasons_for(data):
    reasons = []
    if data["checks_outcome"] != "success":
        reasons.append("required checks: " + data["checks_outcome"])
    if data["event"] != "pull_request":
        require(data["head_sha"] == data["tested_sha"], "head_sha differs from tested_sha")
    ids = set()
    for suite in data["suites"]:
        name, outcome = suite["id"], suite["outcome"]
        require(name not in ids, f"duplicate suite id: {name}")
        ids.add(name)
        passed, failed, skipped, total = (suite["tests_" + key] for key in ("passed", "failed", "skipped", "total"))
        if None not in (passed, failed, skipped, total):
            require(passed + failed + skipped == total, f"{name}: inconsistent counts")
        if outcome == "pass":
            require(None not in (passed, failed, skipped, total), f"{name}: unknown counts")
            require(total and passed and not failed, f"{name}: no passing evidence")
            require(suite["level"], f"{name}: missing evidence level")
        if suite["level"] == "sampled":
            require(suite["seed"], f"{name}: sampled without seed")
        if outcome == "not_applicable":
            require(data["tier"] != "T3", f"{name}: not applicable on T3")
            require(suite["not_applicable_reason"], f"{name}: missing reason")
            require(suite["risk_map_rule"] in data["tier_source"]["rules"], f"{name}: missing matched rule")
            require(all(n is None for n in (passed, failed, skipped, total)), f"{name}: expected null counts")
        elif suite["required"] and outcome != "pass":
            reasons.append(f"{name}: {outcome}")
    require(any(s["required"] for s in data["suites"]), "no required suites")
    if not reasons and not any(s["required"] and s["outcome"] == "pass" for s in data["suites"]):
        reasons.append("no required suite passed")
    red = data["red_green"]
    if red and red["outcome"] == "pass":
        require(red["tests"] and red["base_sha"] and red["job_url"], "red-green pass lacks tests, base or job URL")
    if red and red["status"] == "required" and red["outcome"] != "pass":
        reasons.append("required red-green did not pass")
    mutation = data["mutation"]
    if mutation and mutation["outcome"] == "pass":
        require(mutation["total"] and mutation["total"] > 0, "mutation: no tested mutants")
        for key in ("killed", "survived", "timeout", "score", "floor"):
            require(mutation[key] is not None, f"{mutation['status']} mutation: missing {key}")
        detected = mutation["killed"] + mutation["timeout"]
        require(detected + mutation["survived"] == mutation["total"], "mutation: inconsistent counts")
        # The contract total already excludes equivalents and build or runtime errors.
        scored = mutation_rules.score(dict(mutation, accepted_equivalent=0, compile_error=0, runtime_error=0)).score
        require(mutation["score"] == float(mutation_rules.percent(scored)), "mutation: score differs from counts")
        require(mutation["score"] >= mutation["floor"], f"{mutation['status']} mutation did not pass its floor")
    if mutation and mutation["status"] == "required" and mutation["outcome"] != "pass":
        reasons.append("required mutation did not pass its floor")
    return reasons


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate key: {key}")
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("write")
    write.add_argument("--input", required=True, type=Path)
    check = commands.add_parser("check")
    check.add_argument("--expect-sha", required=True)
    check.add_argument("--expect-repo", required=True)
    check.add_argument("--require-tier-at-most", choices=("T0", "T1", "T2", "T3"))
    for command in (write, check):
        command.add_argument("file", type=Path)
    args = parser.parse_args()
    writing = args.command == "write"
    data = json.loads((args.input if writing else args.file).read_text(), object_pairs_hook=unique)
    require(isinstance(data, dict), "expected object")
    if writing:
        require("verdict" not in data and "reasons" not in data, "writer computes verdict and reasons")
        data.update(verdict="pass", reasons=[])
    shape(data, json.loads(SCHEMA.read_text()), "gate-result")
    reasons = reasons_for(data)
    verdict = "fail" if reasons else "pass"
    if writing:
        data.update(verdict=verdict, reasons=reasons)
        args.file.write_text(json.dumps(data, indent=2) + "\n")
    else:
        require(data["head_sha"] == args.expect_sha, "head_sha mismatch")
        require(data["repository"] == args.expect_repo, "repository mismatch")
        require(not args.require_tier_at_most or data["tier"] <= args.require_tier_at_most, "tier above ceiling")
        require(data["verdict"] == verdict and data["reasons"] == reasons, "computed verdict or reasons mismatch")
    for reason in reasons:
        print(reason, file=sys.stderr)
    return int(bool(reasons))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(f"gate-result: {error}")
