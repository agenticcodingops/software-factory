"""Read-only evidence for touching squash commits since the Owner's anchor."""

import re

from sfwf import callers, gate


# https://docs.github.com/en/rest/commits/commits
# https://docs.github.com/en/rest/actions/workflow-runs
# https://docs.github.com/en/rest/actions/workflow-jobs

def _interval(root, anchor, ref, get):
    """Require a complete, bounded comparison rooted at the clearance anchor."""
    commits = []
    seen = set()
    count = None
    for page in range(1, gate.PAGE_CAP + 1):
        comparison = get(root + f"/compare/{anchor}...{ref}?per_page=100&page={page}")
        ahead = comparison["ahead_by"]
        if (comparison["status"] != "ahead" or comparison["merge_base_commit"]["sha"] != anchor
                or type(ahead) is not int or not 0 < ahead <= gate.PAGE_CAP * 100
                or type(comparison["behind_by"]) is not int or comparison["behind_by"] != 0):
            raise gate.GateError("unreachable anchor or oversized interval")
        if count is None:
            count = ahead
        if ahead != count:
            raise gate.GateError("inconsistent interval")
        batch = comparison["commits"]
        if not isinstance(batch, list) or len(batch) != min(100, count - len(commits)):
            raise gate.GateError("incomplete interval page")
        for commit in batch:
            sha = commit["sha"]
            if not gate.valid_sha(sha) or sha == anchor or sha in seen:
                raise gate.GateError("malformed interval commit")
            seen.add(sha)
            commits.append(sha)
        if len(commits) == count:
            # The comparison contains only anchor..ref, never the anchor's history.
            if ref not in seen:
                raise gate.GateError("interval omits ref")
            return commits
    raise gate.GateError("incomplete interval pagination")


def names_pr(run, number, base_ref):
    """A run that lists pull requests must list this one; GitHub leaves the list empty for forks."""
    listed = run.get("pull_requests")
    if listed is None or listed == []:
        return True
    return isinstance(listed, list) and any(
        gate.positive(number) and pr["number"] == number and pr["base"]["ref"] == base_ref for pr in listed)


def gate_runs_cover(instance, anchor, ref, gate_sha, get):
    try:
        if not all(gate.valid_sha(sha) for sha in (anchor, ref, gate_sha)):
            return False
        if ref == anchor:
            return True
        root = f"/repos/{instance}"
        default = get(root)["default_branch"]
        touching = set()
        for sha in _interval(root, anchor, ref, get):
            files = gate.pages(root + f"/commits/{sha}", get, key="files")
            if len(files) >= 3000:
                return False
            if any(name in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
                   or re.fullmatch(r"\.github/workflows/ph-[^/]*\.ya?ml", name)
                   for file in files for name in (file["filename"], file.get("previous_filename", ""))):
                touching.add(sha)
                if len(touching) > 200:
                    return False
        for sha in touching:
            associated = gate.pages(root + f"/commits/{sha}/pulls", get)
            if len(associated) != 1:
                return False
            pr = associated[0]
            if not pr.get("merged_at") or pr["base"]["ref"] != default or pr["merge_commit_sha"] != sha:
                return False
            head = pr["head"]["sha"]
            if not gate.valid_sha(head):
                return False
            runs = gate.pages(root + f"/actions/runs?head_sha={head}&event=pull_request", get, key="workflow_runs")
            covered = False
            for run in runs:
                if (run["head_sha"] != head or run["event"] != "pull_request" or run["conclusion"] != "success"
                        or not any(entry["path"] == f"{callers.SOURCE}/{gate.GATE_PATH}@{gate_sha}"
                                   for entry in run["referenced_workflows"])
                        or not names_pr(run, pr.get("number"), default)):
                    continue
                if not gate.positive(run["id"]):
                    return False
                jobs = gate.pages(root + f"/actions/runs/{run['id']}/jobs", get, key="jobs")
                if any(job["name"] == "gate" and job["conclusion"] == "success" for job in jobs):
                    covered = True
            if not covered:
                return False
        return True
    except Exception:
        return False
