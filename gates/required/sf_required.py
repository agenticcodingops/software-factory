#!/usr/bin/env python3
"""Judge the jobs of a calling workflow, for one required status that a skipped or missing job cannot satisfy.

  sf_required.py judge CALLER   exit 0 only when every job passed, or could not apply to this pull request
  sf_required.py scope CALLER   write the output "skip": a JSON list of the jobs that this change cannot affect

CALLER is a checkout of the calling repository at GITHUB_SHA. The settings come from SF_* variables and the
GITHUB_* variables that the runner sets. README.md in this folder documents them. Python standard library only.

judge() and the functions above it read no git, files or variables, except through their arguments.
"""

import functools
import json
import os
from pathlib import Path
import re
import subprocess
import sys

WORKFLOW = ".github/workflows/sf-required.yml"
RISK_MAP = "risk-map.json"
_SEGMENT = r"(?!\.{1,2}(?:/|$))(?:\*\*(?=/|$)|(?:(?!\*\*)[^/\[\]{}\\])+)"
GLOB = rf"^(?!!){_SEGMENT}(?:/{_SEGMENT})*$"


class Problem(ValueError):
    """Something that stops the judge from trusting its input. Every one fails the check."""


@functools.cache
def _segment(pattern):
    return re.compile("".join({"*": ".*", "?": "."}.get(char, re.escape(char)) for char in pattern), re.DOTALL)


def matches(pattern, path):
    """Match a glob: * and ? stay inside one path segment, and ** is zero or more whole segments.

    risk-map/risk_map.py has the same function. risk-map/tests/fixtures/globs.json tests both.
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


def shown(text):
    """Keep a strange name or reason on one line, so that it cannot imitate a line of the report."""
    return text if text.isprintable() else ascii(text)


def read_json(name, text, kind):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate key")
        return dict(pairs)
    try:
        value = json.loads(text, object_pairs_hook=unique)
    except ValueError as error:
        raise Problem(f"{name} is not valid JSON: {error}") from None
    if not isinstance(value, kind):
        raise Problem(f"{name} is not a JSON {'object' if kind is dict else 'list'}")
    return value


def _check_reason(name, job, value):
    if not isinstance(value, str) or not value.strip():
        raise Problem(f"{name}: {job} needs a reason")


def read_scopes(text):
    scopes = read_json("scopes", text, dict)
    for job, scope in scopes.items():
        if not isinstance(scope, dict) or set(scope) != {"paths", "reason"}:
            raise Problem(f"scopes: {job} needs exactly paths and reason")
        _check_reason("scopes", job, scope["reason"])
        if not isinstance(scope["paths"], list) or not scope["paths"]:
            raise Problem(f"scopes: {job} has no paths")
        for pattern in scope["paths"]:
            if not isinstance(pattern, str) or not re.fullmatch(GLOB, pattern):
                raise Problem(f"scopes: {job} has an invalid glob {pattern!r}")
    return scopes


def applies(scope, paths):
    """Paths is None when the change is not known: then every suite applies."""
    return scope is None or paths is None or any(matches(pattern, path) for pattern in scope["paths"] for path in paths)


def caller_jobs(text):
    """Return {job id: its "uses" value or None} of a workflow file, and the jobs that set continue-on-error.

    This reads only the plain block style that workflows use, without a YAML library. It raises Problem on
    anything else, because a job that it cannot see would be a job that nothing requires.
    """
    def unclear(number, why):
        return Problem(f"cannot verify job list: line {number}: {why}")

    text = text.replace("\r\n", "\n")
    if re.search("[\r\x85\u2028\u2029]", text):
        raise Problem("cannot verify job list: unusual line break")
    # "section" is the top-level key that the current line belongs to.
    jobs, tolerant, section, job, job_indent, key_indent = {}, [], None, None, None, None
    for number, line in enumerate(text.split("\n"), 1):
        content = line.lstrip(" ")
        if not content.strip() or content.startswith("#"):
            continue
        indent, item = len(line) - len(content), re.match(r"-(\s|$)", content)
        if indent == 0:
            key = re.fullmatch(r"([A-Za-z][\w-]*|\"on\"|'on')\s*:(\s.*)?", content)
            if not key:
                # A list may start at the indentation of its key.
                if content.strip() == "---" or item and section not in (None, "jobs"):
                    continue
                raise unclear(number, "not a plain top-level key")
            section = key[1]
            if section == "jobs" and (jobs or not re.fullmatch(r"\s*(#.*)?", key[2] or "")):
                raise unclear(number, "jobs is not one plain mapping")
            continue
        if section != "jobs":
            continue
        if job_indent is None:
            job_indent = indent
        if indent < job_indent:
            raise unclear(number, "unexpected indentation")
        if indent == job_indent:
            name = re.fullmatch(r"([A-Za-z_][\w-]*):\s*(#.*)?", content)
            if not name or name[1] in jobs:
                raise unclear(number, "not a plain, unique job id")
            job, key_indent = name[1], None
            jobs[job] = None
            continue
        if key_indent is None:
            key_indent = indent
        if indent < key_indent:
            raise unclear(number, "unexpected indentation")
        if indent == key_indent and not item:
            key = re.fullmatch(r"([A-Za-z][\w-]*):(?:\s+(.*))?", content)
            if not key:
                raise unclear(number, "not a plain job key")
            if key[1] == "uses":
                value = re.fullmatch(r"""(["']?)([\w./@-]+)\1\s*(?:\s#.*)?""", key[2] or "")
                if not value or jobs[job] is not None:
                    raise unclear(number, "not one plain uses value")
                jobs[job] = value[2]
            if key[1] == "continue-on-error" and not re.fullmatch(r"false\s*(?:\s#.*)?", key[2] or ""):
                tolerant.append(job)
    if not jobs:
        raise Problem("cannot verify job list: no jobs found")
    return jobs, tolerant


def aggregate(jobs, workflow_repository, repository):
    """Return the one caller job that uses this check. It cannot need itself, so it is the only implicit exemption."""
    users = [job for job, uses in jobs.items() if uses and re.search(r"(^|/)sf-required\.ya?ml(@|$)", uses, re.IGNORECASE)]
    if len(users) != 1:
        raise Problem(f"expected one job that uses sf-required.yml, found {len(users)}")
    uses = jobs[users[0]]
    local = uses == "./" + WORKFLOW and workflow_repository.lower() == repository.lower()
    if not local and not uses.lower().startswith(f"{workflow_repository}/{WORKFLOW}@".lower()):
        raise Problem(f"{users[0]} uses another sf-required.yml: {uses}")
    return users[0]


def judge(needs, expected, scopes, exempt, jobs, tolerant, own_job, paths):
    """Return the report lines and whether the check passes. Paths is None unless a pull request's change is known."""
    problems = []

    def compare(names, allowed, message):
        problems.extend(message.format(shown(str(name))) for name in names if name not in allowed)
    if not needs:
        problems.append("needs is empty")
    if not expected:
        problems.append("expected is empty")
    if len(set(expected)) != len(expected):
        problems.append("expected names a job twice")
    compare(expected, needs, "{} is in expected but not in needs")
    compare(needs, expected, "{} is in needs but not in expected")
    compare(scopes, expected, "scopes names {}, which is not an expected job")
    compare(exempt, jobs, "exempt names {}, which is not a job of the calling workflow")
    compare([job for job in exempt if job in expected], (), "{} is both expected and exempt")
    compare(jobs, {*expected, *exempt, own_job}, "job {} is in neither expected nor exempt")
    # A job that needs such a job sees "success" when it fails: https://github.com/orgs/community/discussions/45546
    compare([job for job in tolerant if job in expected], (), "{} sets continue-on-error, so its failure would look like success")

    lines, counts = [], {"passed": 0, "not applicable": 0, "failed": 0}
    for job in needs:
        result = needs[job].get("result") if isinstance(needs[job], dict) else None
        if result == "success":
            verdict, text = "passed", "success"
        elif result == "skipped" and not applies(scopes.get(job), paths):
            verdict, text = "not applicable", f"not applicable: {shown(scopes[job]['reason'])}"
        else:
            verdict = "failed"
            text = "FAIL skipped but applicable" if result == "skipped" else f"FAIL {shown(str(result))}"
        counts[verdict] += 1
        lines.append(f"{shown(job)}: {text}")
    lines += [f"{shown(job)}: exempt: {shown(reason)}" for job, reason in exempt.items()]
    lines += [f"FAIL {problem}" for problem in problems]
    lines.append(f"sf-required: {len(needs)} jobs, " + ", ".join(f"{count} {verdict}" for verdict, count in counts.items())
                 + (f", {len(problems)} problems" if problems else ""))
    return lines, not problems and not counts["failed"]


def changed_paths(caller):
    """List what a pull request changes, or return None when every suite must apply."""
    if os.environ["GITHUB_EVENT_NAME"] != "pull_request":
        return None

    def git(*arguments):
        return subprocess.run(["git", "-C", str(caller), *arguments], check=True, stdout=subprocess.PIPE).stdout
    merge = os.environ["GITHUB_SHA"]
    try:
        # GITHUB_SHA is the merge commit of the pull request, and its first parent is the base branch. A checkout
        # with depth 2 has both. pull_request.base.sha is not used: it goes stale when the base branch moves.
        # https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request
        if not re.fullmatch("[0-9a-f]{40}", merge):
            raise ValueError("GITHUB_SHA is not a commit SHA")
        parents = git("rev-list", "--parents", "--max-count=1", merge).decode("ascii").split()[1:]
        if len(parents) != 2:
            raise ValueError("GITHUB_SHA is not a merge commit")
        # Keep deleted files and both sides of a rename. A change can edit .gitmodules, so do not let its
        # "ignore" setting hide a submodule. Each entry is ":old-mode new-mode ...", NUL, path, NUL:
        # https://git-scm.com/docs/git-diff#_raw_output_format
        data = git("diff", "--no-renames", "--ignore-submodules=none", "--raw", "-z", parents[0], merge, "--")
        fields = data.decode("utf-8", "surrogateescape").split("\0")
        changes = dict(zip(fields[1::2], fields[::2]))
        paths = list(changes)
        if not paths:
            raise ValueError("the change is empty")
        for path, modes in changes.items():
            # The files behind a symbolic link or a submodule change too, and no path here names them.
            if {"120000", "160000"} & set(modes.removeprefix(":").split()[:2]):
                raise ValueError(f"{shown(path)} is a symbolic link or a submodule")
        # It holds the steps of the suites and their scopes, so no scope can say what a change to it affects.
        workflow = caller_path()
        if workflow in paths:
            raise ValueError(f"{shown(workflow)} calls this check and has changed")
        # ADR 0002, item a: a path with no rule makes every suite apply. The map comes from the base branch.
        if git("ls-tree", "--name-only", parents[0], "--", RISK_MAP):
            rules = json.loads(git("show", f"{parents[0]}:{RISK_MAP}"))["rules"]
            globs = [pattern for rule in rules for pattern in rule["paths"]]
            unknown = [path for path in paths if not any(matches(pattern, path) for pattern in globs)]
            if unknown:
                raise ValueError(f"{RISK_MAP} has no rule for {shown(unknown[0])}")
        return paths
    except (OSError, LookupError, TypeError, AttributeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Every suite applies: {error}")
        return None


def caller_path():
    # In a called workflow this variable still names the calling workflow:
    # https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#github-context
    reference = os.environ["GITHUB_WORKFLOW_REF"]
    prefix = os.environ["GITHUB_REPOSITORY"] + "/"
    path = reference.removeprefix(prefix).split("@", 1)[0]
    if not reference.startswith(prefix) or not re.fullmatch(r"\.github/workflows/[\w. -]+\.ya?ml", path):
        raise Problem(f"cannot verify job list: unexpected calling workflow {reference!r}")
    return path


def caller_workflow(caller):
    try:
        return (caller / caller_path()).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Problem(f"cannot verify job list: {error}") from None


def run_judge(caller):
    try:
        needs = read_json("needs", os.environ["SF_NEEDS"], dict)
        expected = read_json("expected", os.environ["SF_EXPECTED"], list)
        if not all(isinstance(job, str) for job in expected):
            raise Problem("expected must hold job ids")
        scopes = read_scopes(os.environ.get("SF_SCOPES") or "{}")
        exempt = read_json("exempt", os.environ.get("SF_EXEMPT") or "{}", dict)
        for job, reason in exempt.items():
            _check_reason("exempt", job, reason)
        jobs, tolerant = caller_jobs(caller_workflow(caller))
        own_job = aggregate(jobs, os.environ["SF_WORKFLOW_REPOSITORY"], os.environ["GITHUB_REPOSITORY"])
        lines, passed = judge(needs, expected, scopes, exempt, jobs, tolerant, own_job, changed_paths(caller))
    except Problem as problem:
        lines, passed = [f"FAIL {shown(str(problem))}"], False
    lines.append(f"sf-required: {'pass' if passed else 'FAIL'}")
    print("\n".join(lines))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("\n".join(["```text", *lines, "```", ""]))
    return int(not passed)


def run_scope(caller):
    try:
        scopes = read_scopes(os.environ["SF_SCOPES"])
    except Problem as problem:
        print(f"FAIL {shown(str(problem))}")
        return 1
    paths = changed_paths(caller)
    skip = [job for job, scope in scopes.items() if not applies(scope, paths)]
    for job in scopes:
        print(f"{shown(job)}: " + (f"not applicable: {shown(scopes[job]['reason'])}" if job in skip else "applies"))
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"skip={json.dumps(skip)}\n")
    return 0


def main(arguments):
    commands = {"judge": run_judge, "scope": run_scope}
    if len(arguments) != 2 or arguments[0] not in commands:
        print("Usage: sf_required.py judge|scope CALLER", file=sys.stderr)
        return 2
    return commands[arguments[0]](Path(arguments[1]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
