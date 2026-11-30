"""Create a reviewable sf/ branch with Git data APIs; never open a pull request."""

import re
import urllib.error
import urllib.parse

from . import context


def push_branch(branch, files, *, refresh=False):
    if not isinstance(branch, str) or not re.fullmatch(r"sf/[a-z0-9-]+", branch):
        raise ValueError("sf branch name required")
    if not isinstance(files, dict) or not files:
        raise ValueError("files must be a nonempty path-to-text JSON object")
    for path, content in files.items():
        if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", path) or path.startswith(("/", ".github/", ".git/")) or any(part in ("", ".", "..", ".github", ".git") for part in path.split("/")) or not isinstance(content, str):
            raise ValueError("file path or content refused")
    base = context.repo_path()
    # https://docs.github.com/en/rest/git/refs
    refs = context.github(base + "/git/matching-refs/heads/" + branch)
    exact = [ref for ref in refs if ref["ref"] == "refs/heads/" + branch]
    if exact and not refresh:
        raise ValueError("existing branch requires --refresh")
    trusted = context.trusted_config_sha()
    commit = context.github(base + "/git/commits/" + trusted)
    tree = context.github(base + "/git/trees", "POST", {"base_tree": commit["tree"]["sha"], "tree": [
        {"path": path, "mode": "100644", "type": "blob", "content": content} for path, content in sorted(files.items())]})
    parent = exact[0]["object"]["sha"] if exact else trusted
    created = context.github(base + "/git/commits", "POST", {"message": "chore: update instance configuration", "tree": tree["sha"], "parents": [parent]})
    if exact:
        context.github(base + "/git/refs/heads/" + branch, "PATCH", {"sha": created["sha"], "force": False})
    else:
        context.github(base + "/git/refs", "POST", {"ref": "refs/heads/" + branch, "sha": created["sha"]})
