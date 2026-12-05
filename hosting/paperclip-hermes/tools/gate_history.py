"""Read-only evidence for touching squash commits since the Owner's anchor."""

import re
import urllib.parse

from sfwf import callers, gate


# https://docs.github.com/en/rest/commits/commits
# https://docs.github.com/en/rest/actions/workflow-runs
# https://docs.github.com/en/rest/actions/workflow-jobs

def gate_runs_cover(instance, anchor, ref, gate_sha, get):
    try:
        if not all(gate.valid_sha(sha) for sha in (anchor, ref, gate_sha)):
            return False
        root = f"/repos/{instance}"
        default = get(root)["default_branch"]
        touching = set()
        for path in (".github/workflows", ".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
            complete = False
            for page in range(1, gate.PAGE_CAP + 1):
                batch = get(root + "/commits?" + urllib.parse.urlencode(dict(sha=ref, path=path, per_page=100, page=page)))
                if not isinstance(batch, list) or len(batch) > 100:
                    return False
                ended = False
                for commit in batch:
                    sha = commit["sha"]
                    if not gate.valid_sha(sha):
                        return False
                    status = get(root + f"/compare/{anchor}...{sha}")["status"]
                    if status in ("identical", "behind"):
                        ended = True
                        break
                    if status != "ahead":
                        return False
                    if path == ".github/workflows":
                        files = gate.pages(root + f"/commits/{sha}", get, key="files")
                        if len(files) >= 3000:
                            return False
                        if not any(re.fullmatch(r"\.github/workflows/ph-[a-z-]+\.ya?ml", name)
                                   for file in files for name in (file["filename"], file.get("previous_filename", ""))):
                            continue
                    touching.add(sha)
                    if len(touching) > 200:
                        return False
                if ended or len(batch) < 100:
                    complete = True
                    break
            if not complete:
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
                                   for entry in run["referenced_workflows"])):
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
