#!/usr/bin/env python3
"""Class a change by risk tier from the paths it touches, and list the evidence it owes (ADR 0002).

  risk_map.py --base REV --head REV [--json]         class what changed between two commits
  risk_map.py --paths-file FILE [--json]             class a list of paths, separated by NUL or newline
  risk_map.py --check-map [--require-full-cover]     compare the map with the tracked files

Run it from the repository root. With --base, the map comes from the base commit, so a change cannot lower
its own tier. A changed path that no rule matches is T3. Exit status: 0 classed (T3 included) or the map is
good, 1 bad map, bad input or git error, 2 usage error. README.md in this folder documents the output.

Only main() and the two functions above it read git or files. The tests pass paths and maps to the others.
"""

import argparse
from datetime import date, datetime, timezone
import functools
import json
from pathlib import Path
import posixpath
import re
import subprocess
import sys

DEFAULT_MAP = "risk-map.json"
TIERS = ("T0", "T1", "T2", "T3")
# ADR 0002, Decision 3: what each tier owes, and the items that a change owes only where a rule names them.
_T1 = ("required-aggregate", "zero-test-guard")
_T2 = (*_T1, "red-green", "diff-mutation", "review-coverage")
TIER_EVIDENCE = {"T0": _T1[:1], "T1": _T1, "T2": _T2, "T3": _T2}
PATH_EVIDENCE = ("property-tests", "contract-tests", "iac-plan", "artifact-verify", "post-deploy-smoke", "gate-self-test")
EVIDENCE = (*_T2, *PATH_EVIDENCE)
# The only items that ADR 0002 calls "not applicable" for a kind of file: Decision 3 for the last two, and
# Decision 4 for the first (a repository with no code to test).
EXCLUDABLE = ("zero-test-guard", "red-green", "diff-mutation")
# T3 whatever the map says: the map, this checker, and the names of files that hold agent rules or owners.
# A map cannot name such a file before it exists, because a glob that matches nothing is an error.
# Write these in lower case: macOS and Windows ignore the case of a name, so an agent there also reads agents.md.
# https://code.claude.com/docs/en/memory and https://learn.chatgpt.com/docs/agent-configuration/agents-md
ALWAYS_T3 = (DEFAULT_MAP, "risk-map/**", ".github/actions/risk-map/**", "**/codeowners", "**/agents.md",
             "**/agents.override.md", "**/claude.md", "**/claude.local.md", "**/.claude/**")

# Per object: the required and the optional keys. risk-map.schema.json says the same, and a test compares them.
KEYS = {
    "map": ({"version", "tiers", "rules"}, {"$schema", "exclusions", "dependency_files", "waivers"}),
    "tier": ({"evidence", "description"}, set()),
    "rule": ({"paths", "tier"}, {"evidence", "note", "refactor_allowed"}),
    "exclusion": ({"paths", "evidence", "reason"}, set()),
    "waiver": ({"paths", "evidence", "reason", "expires"}, set()),
}
REASON = r"^\S.{18,}\S$"
_SEGMENT = r"(?!\.{1,2}(?:/|$))(?:\*\*(?=/|$)|(?:(?!\*\*)[^/\[\]{}\\])+)"
GLOB = rf"^(?!!){_SEGMENT}(?:/{_SEGMENT})*$"


@functools.cache
def _segment(pattern):
    return re.compile("".join({"*": ".*", "?": "."}.get(char, re.escape(char)) for char in pattern), re.DOTALL)


def matches(pattern, path):
    """Match a glob: * and ? stay inside one path segment, and ** is zero or more whole segments.

    gates/required/sf_required.py has the same function. tests/fixtures/globs.json tests both.
    """
    parts = path.split("/")
    reached = {0}  # how many segments of the path the pattern can have used so far
    for piece in pattern.split("/"):
        if piece == "**":
            reached = set(range(min(reached), len(parts) + 1))
        else:
            reached = {used + 1 for used in reached if used < len(parts) and _segment(piece).fullmatch(parts[used])}
        if not reached:
            return False
    return len(parts) in reached


def matches_any(patterns, path):
    return any(matches(pattern, path) for pattern in patterns)


def shown(text):
    """Keep a strange path or reason on one line, so that it cannot imitate a line of the report."""
    return text if text.isprintable() else ascii(text)


def _object(value, kind, where):
    required, optional = KEYS[kind]
    if not isinstance(value, dict):
        raise ValueError(f"{where}: must be an object")
    for key in sorted(required - set(value)):
        raise ValueError(f"{where}: missing key {key}")
    for key in sorted(set(value) - required - optional):
        raise ValueError(f"{where}: unknown key {shown(key)}")


def _list(value, where):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where}: must be a list with at least one entry")
    return value


def _strings(value, where, check):
    for item in _list(value, where):
        if not isinstance(item, str):
            raise ValueError(f"{where}: must hold only strings")
        check(item, where)
    if len(set(value)) != len(value):
        raise ValueError(f"{where}: duplicate entry")


def _glob(value, where):
    if not re.fullmatch(GLOB, value):
        raise ValueError(f"{where}: invalid glob {value!r}: write a path from the repository root, without ./ or / at the "
                         "start; ** must be a whole segment; [ ] { } \\ and a leading ! are not supported")


def _evidence(allowed):
    def check(value, where):
        if value not in EVIDENCE:
            raise ValueError(f"{where}: undeclared evidence id {value!r}")
        if value not in allowed:
            raise ValueError(f"{where}: {value} cannot be excluded, only waived")
    return check


def _expiry(value, where, today):
    try:
        expires = date.fromisoformat(value)
        if expires.isoformat() != value:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"{where}: expires must be a date, YYYY-MM-DD") from None
    if expires < today:
        raise ValueError(f"{where}: expired on {value}")


def validate(risk_map, today):
    """Raise ValueError for the first thing that is wrong. A waiver is valid up to and including its date (UTC)."""
    _object(risk_map, "map", "risk map")
    if type(risk_map["version"]) is not int or risk_map["version"] != 1:
        raise ValueError("version: must be 1")
    if not isinstance(risk_map.get("$schema", ""), str):
        raise ValueError("$schema: must be a string")
    if not isinstance(risk_map["tiers"], dict) or set(risk_map["tiers"]) != set(TIERS):
        raise ValueError("tiers: must have exactly the keys " + ", ".join(TIERS))
    for name, tier in risk_map["tiers"].items():
        _object(tier, "tier", name)
        _strings(tier["evidence"], f"{name} evidence", _evidence(EVIDENCE))
        if not isinstance(tier["description"], str):
            raise ValueError(f"{name}: description must be a string")
        missing = [item for item in TIER_EVIDENCE[name] if item not in tier["evidence"]]
        if missing:
            raise ValueError(f"{name} evidence: ADR 0002 also requires {', '.join(missing)}")
    seen = set()
    for number, rule in enumerate(_list(risk_map["rules"], "rules"), 1):
        where = f"rule {number}"
        _object(rule, "rule", where)
        _strings(rule["paths"], f"{where} paths", _glob)
        if rule["tier"] not in TIERS:
            raise ValueError(f"{where}: unknown tier {rule['tier']!r}")
        if "evidence" in rule:
            _strings(rule["evidence"], f"{where} evidence", _evidence(EVIDENCE))
        if not isinstance(rule.get("note", ""), str):
            raise ValueError(f"{where}: note must be a string")
        if not isinstance(rule.get("refactor_allowed", False), bool):
            raise ValueError(f"{where}: refactor_allowed must be true or false")
        for pattern in rule["paths"]:
            if pattern in seen:
                raise ValueError(f"{where}: duplicate rule for {pattern}")
            seen.add(pattern)
    for kind, allowed in (("exclusion", EXCLUDABLE), ("waiver", EVIDENCE)):
        seen = set()
        entries = _list(risk_map[kind + "s"], kind + "s") if kind + "s" in risk_map else []
        for number, entry in enumerate(entries, 1):
            where = f"{kind} {number}"
            _object(entry, kind, where)
            _strings(entry["paths"], f"{where} paths", _glob)
            _strings(entry["evidence"], f"{where} evidence", _evidence(allowed))
            if not isinstance(entry["reason"], str) or not re.fullmatch(REASON, entry["reason"]):
                raise ValueError(f"{where}: reason must be one line of at least 20 characters, with no space at either end")
            if kind == "waiver":
                _expiry(entry["expires"], where, today)
            for pair in ((pattern, item) for pattern in entry["paths"] for item in entry["evidence"]):
                if pair in seen:
                    raise ValueError(f"{where}: duplicate {kind} of {pair[1]} for {pair[0]}")
                seen.add(pair)
    if "dependency_files" in risk_map:
        _strings(risk_map["dependency_files"], "dependency_files", _glob)
    return risk_map


def parse(text, today):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate key in an object")
        return dict(pairs)
    try:
        risk_map = json.loads(text, object_pairs_hook=unique)
    except ValueError as error:
        raise ValueError(f"invalid JSON: {error}") from None
    return validate(risk_map, today)


def _applied(risk_map, kind, rows, owed):
    """List what the exclusions or waivers take away from the evidence that each path owed at first."""
    applied = []
    for number, entry in enumerate(risk_map.get(kind + "s", []), 1):
        for item in entry["evidence"]:
            # A path with no rule owes everything: nobody has looked at it yet.
            paths = [row["path"] for row in rows
                     if not row["no_rule"] and item in owed[row["path"]] and matches_any(entry["paths"], row["path"])]
            if paths:
                applied.append({kind: number, "evidence": item, "paths": paths,
                                **{key: entry[key] for key in ("reason", "expires") if key in entry}})
    return applied


def classify(risk_map, paths, map_path=DEFAULT_MAP):
    """Return the result that --json prints. The highest tier wins, for a path and for the change."""
    if not paths:
        raise ValueError("no changed paths")
    rows, owed = [], {}
    for path in sorted(set(paths)):
        if any(piece in ("", ".", "..") for piece in path.split("/")):
            raise ValueError(f"not a path from the repository root: {path!r}")
        found = [(number, rule) for number, rule in enumerate(risk_map["rules"], 1) if matches_any(rule["paths"], path)]
        dependency = matches_any(risk_map.get("dependency_files", []), path)
        always = path == map_path or matches_any(ALWAYS_T3, path.lower())
        tiers = [rule["tier"] for _, rule in found] or ["T3"]
        if dependency:
            # ADR 0002, Decision 1, rule 7: a dependency update is T2 unless CI proves that it is a patch.
            tiers.append("T2")
        tier = "T3" if always else max(tiers)
        owed[path] = set(risk_map["tiers"][tier]["evidence"]).union(*(rule.get("evidence", []) for _, rule in found))
        rows.append({"path": path, "tier": tier, "rules": [number for number, _ in found], "no_rule": not found,
                     "always_t3": always, "dependency_file": dependency,
                     "refactor_allowed": bool(found) and all(rule.get("refactor_allowed", False) for _, rule in found)})
    exclusions, waivers = (_applied(risk_map, kind, rows, owed) for kind in ("exclusion", "waiver"))
    for entry in [*exclusions, *waivers]:
        for path in entry["paths"]:
            owed[path] = owed[path] - {entry["evidence"]}
    for entry in [*exclusions, *waivers]:
        entry["still_owed_by"] = [row["path"] for row in rows if entry["evidence"] in owed[row["path"]]]
    for row in rows:
        row["evidence"] = [item for item in EVIDENCE if item in owed[row["path"]]]
    no_rule = sum(row["no_rule"] for row in rows)
    return {"schema_version": 1, "effective_tier": max(row["tier"] for row in rows), "paths": rows,
            "evidence_owed": [item for item in EVIDENCE if any(item in row["evidence"] for row in rows)],
            "exclusions_applied": exclusions, "waivers_applied": waivers,
            "counts": {"paths": len(rows), "classified": len(rows) - no_rule, "no_rule": no_rule}}


def report(result):
    lines = []
    for row in result["paths"]:
        why = "NO RULE" if row["no_rule"] else "rule " + ", ".join(map(str, row["rules"]))
        lines.append(f"{row['tier']} {shown(row['path'])} {why}" + (", always T3" if row["always_t3"] else ""))
    counts = result["counts"]
    lines += [f"Effective tier: {result['effective_tier']}",
              f"Evidence owed: {', '.join(result['evidence_owed']) or 'none'}",
              f"classified {counts['classified']} of {counts['paths']} paths; {counts['no_rule']} NO RULE"]
    for kind in ("exclusion", "waiver"):
        for entry in result[kind + "s_applied"]:
            still = ", ".join(map(shown, entry["still_owed_by"]))
            lines.append(f"{kind} {entry[kind]}: {entry['evidence']} for {', '.join(map(shown, entry['paths']))}"
                         + (f" until {entry['expires']}" if "expires" in entry else "") + f": {shown(entry['reason'])}"
                         + (f" (still owed by {still})" if still else ""))
    return "\n".join(lines)


def suggestion(path, map_path):
    """Say what to add for a path with no rule. JSON strings, ready to paste, with ? for what a glob cannot hold."""
    literal = re.sub(r"^!|[*\[\]{}\\]", "?", path)
    folder = literal.rpartition("/")[0]
    globs = json.dumps(literal) + (f" or {json.dumps(folder + '/*')}" if folder else "")
    return f'NO RULE {shown(path)}: add {globs} to "paths" of the rule with the right tier in {map_path}'


def check_map(risk_map, tracked):
    """Return the globs that match no tracked file, and the tracked files that no rule matches."""
    globs = [(f"{kind} {number}", pattern) for kind in ("rule", "exclusion", "waiver")
             for number, entry in enumerate(risk_map.get(kind + "s", []), 1) for pattern in entry["paths"]]
    globs += [("dependency_files", pattern) for pattern in risk_map.get("dependency_files", [])]
    dead = [f"{where}: {pattern} matches no tracked file: remove or correct it" for where, pattern in globs
            if not any(matches(pattern, path) for path in tracked)]
    rules = [pattern for rule in risk_map["rules"] for pattern in rule["paths"]]
    return dead, [path for path in tracked if not matches_any(rules, path)]


def _git(*arguments):
    return subprocess.run(["git", *arguments], check=True, stdout=subprocess.PIPE).stdout


def _split(data):
    # A path can hold any byte except NUL. surrogateescape keeps one that is not UTF-8.
    text = data.decode("utf-8", "surrogateescape")
    # A list that Windows wrote ends its lines with CR LF. The CR would stop the rule of the file from matching.
    paths = text.split("\0") if "\0" in text else [line.removesuffix("\r") for line in text.split("\n")]
    return [path for path in paths if path]


def changed_paths(base, head):
    # --no-renames keeps deleted files and both sides of a rename. A change can edit .gitmodules, so do not
    # let its "ignore" setting hide a submodule: https://git-scm.com/docs/git-diff
    return _split(_git("diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", base, head, "--"))


def main(argv=None, today=None):
    parser = argparse.ArgumentParser(description="Class a change by risk tier from the paths it touches (ADR 0002).",
                                     allow_abbrev=False)
    parser.add_argument("--map", default=DEFAULT_MAP, help="the map, from the repository root (default: %(default)s)")
    parser.add_argument("--base", help="commit before the change; the map is read from it")
    parser.add_argument("--head", help="commit with the change")
    parser.add_argument("--paths-file", help="file with the changed paths, instead of --base and --head")
    parser.add_argument("--check-map", action="store_true", help="compare the map with the tracked files")
    parser.add_argument("--require-full-cover", action="store_true", help="with --check-map: fail on a file with no rule")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    options = parser.parse_args(argv)
    commits = options.base is not None or options.head is not None
    if commits + (options.paths_file is not None) + options.check_map != 1:
        parser.error("use one of: --base with --head, --paths-file, --check-map")
    if commits and (options.base is None or options.head is None):
        parser.error("--base and --head go together")
    if options.require_full_cover and not options.check_map or options.json and options.check_map:
        parser.error("--require-full-cover needs --check-map, and --json does not work with it")
    today = today or datetime.now(timezone.utc).date()
    # git accepts ./map.json but lists map.json, and the map must be known as a changed path.
    options.map = posixpath.normpath(options.map)
    try:
        if commits:
            base, head = (_git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()
                          for revision in (options.base, options.head))
            risk_map = parse(_git("show", f"{base}:{options.map}"), today)
            paths = changed_paths(base, head)
        else:
            risk_map = parse(Path(options.map).read_bytes(), today)
            paths = [] if options.check_map else _split(Path(options.paths_file).read_bytes())
        if options.check_map:
            tracked = _split(_git("ls-files", "-z"))
            dead, uncovered = check_map(risk_map, tracked)
            for line in [*dead, *(suggestion(path, options.map) for path in uncovered)]:
                print(line)
            print(f"{len(tracked) - len(uncovered)} of {len(tracked)} tracked files have a rule; {len(dead)} dead globs")
            return int(bool(dead or not tracked or options.require_full_cover and uncovered))
        result = classify(risk_map, paths, options.map)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"risk-map: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2) if options.json else report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
