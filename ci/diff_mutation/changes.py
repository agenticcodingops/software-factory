"""Read what changed between two commits: the paths, their tiers, and the changed lines of each file."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from . import RISK_MAP_CHECKER, GateError, risk_map

HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
# One alternative for each part of a line that a dependency update may change, after the host of a URL, which it may not.
_VERSIONS = re.compile(
    r"(?P<keep>\w+://[^/\s\"']*)"
    r"|\bsha(?:1|256|384|512)[:-][A-Za-z0-9+/=]{20,}"
    r"|(?<![0-9A-Za-z])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9A-Za-z])"
    r"|(?<![\w.])v?\d+(?:\.\d+)+(?:[-.+]?(?:a|b|rc|alpha|beta|dev|post|pre)[-.]?\d+)*(?![\w])")


@dataclass(frozen=True)
class Change:
    path: str
    tier: str
    no_rule: bool
    dependency_file: bool
    exclusion: str | None  # why the base commit's risk map does not ask for diff-mutation here
    regular: bool
    base: bytes | None  # None when the file does not exist in that commit
    head: bytes | None
    ranges: tuple  # changed lines of the head file, first and last
    removed: tuple
    added: tuple
    hunks: tuple = ()  # base start and count, then head start and count


class Repository:
    def __init__(self, path):
        self.path = Path(path)

    def git(self, *arguments, **options):
        run = subprocess.run(["git", "-C", str(self.path), *arguments], capture_output=True, **options)
        if run.returncode:
            error = run.stderr.decode("utf-8", "replace").strip().splitlines() or ["no message"]
            raise GateError(f"git {arguments[0]} failed: {risk_map.shown(error[-1])}")
        return run.stdout

    def commit(self, revision, name):
        if not revision:
            raise GateError(f"no {name} commit is given")
        return self.git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()

    def entry(self, commit, path):
        """Return the mode and the blob of a path, or None when the commit does not have it."""
        listed = self.git("ls-tree", "-z", "--full-tree", commit, "--", f":(literal){path}")
        if not listed:
            return None
        mode, _, blob = listed.split(b"\t", 1)[0].decode("ascii").split()
        return mode, blob

    def read(self, commit, path):
        entry = self.entry(commit, path)
        return self.git("cat-file", "blob", entry[1]) if entry and entry[0] != "160000" else None

    def export(self, commit, folder):
        """Write the files of a commit to a folder, without .git and without anything a checkout left behind."""
        index = Path(folder).with_name(Path(folder).name + ".index")
        environment = {"env": {**os.environ, "GIT_INDEX_FILE": str(index.resolve())}}
        self.git("read-tree", commit, **environment)
        self.git("checkout-index", "--all", f"--prefix={Path(folder).resolve()}/", **environment)
        index.unlink()


def changed_ranges(diff):
    """Return the (first, last) head lines of each hunk of a --unified=0 diff of one file.

    A hunk that only removes lines gives the lines on both sides of the gap.
    """
    ranges = []
    for hunk in HUNK.finditer(diff):
        start, count = int(hunk[3]), int(hunk[4] or 1)
        ranges.append((start, start + count - 1) if count else (start, start + 1))
    return tuple(ranges)


def versions_only(removed, added):
    """Say whether the lines differ only in version numbers and digests (ADR 0002, dependency update)."""
    def shape(lines):
        return [_VERSIONS.sub(lambda found: found["keep"] or "<version>", line) for line in lines]
    return bool(removed) and shape(removed) == shape(added)


def classify(repository, base, paths, map_path):
    """Ask the risk-map checker for the tier of each path, with the map of the base commit.

    Not --base and --head: the checker compares those two commits directly, so a branch that is behind its base
    would also be classed by the changes of others.
    """
    content = repository.read(base, map_path)
    if content is None:
        raise GateError(f"the base commit has no risk map {risk_map.shown(map_path)}; merge the map first")
    with TemporaryDirectory(prefix="diff-mutation-map-") as temporary:
        folder = Path(temporary, "map").resolve()
        copy = (folder / map_path).resolve()
        if not copy.is_relative_to(folder):
            raise GateError("the risk map must be a path inside the repository")
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(content)
        listing = Path(temporary, "paths")
        listing.write_bytes(b"".join(path.encode("utf-8", "surrogateescape") + b"\0" for path in paths))
        run = subprocess.run([sys.executable, "-I", str(RISK_MAP_CHECKER), "--map", map_path, "--paths-file", str(listing),
                              "--json"], cwd=folder, capture_output=True, text=True)
    if run.returncode:
        raise GateError(f"the risk-map checker failed: {risk_map.shown(run.stderr.strip())}")
    result = json.loads(run.stdout)
    if result.get("schema_version") != 1 or sorted(row["path"] for row in result["paths"]) != sorted(set(paths)):
        raise GateError("the risk-map checker gave a result that this gate does not know")
    return result


def read(repository, base, head, map_path):
    """Return the merge base, the checker's result, and a Change for each changed T2 or T3 path."""
    merge_base = repository.git("merge-base", base, head).decode().split()[0]
    # --no-renames: a renamed file is a deleted and a new one. The options after it stop a .gitattributes or .gitmodules
    # of the change from hiding a path or its lines.
    options = ("--no-renames", "--ignore-submodules=none", "--no-ext-diff", "--no-textconv", "--text")
    listed = repository.git("diff", *options, "--name-only", "-z", merge_base, head, "--")
    paths = [path for path in listed.decode("utf-8", "surrogateescape").split("\0") if path]
    result = classify(repository, base, paths, map_path)
    reasons = {path: f"{kind} {entry[kind]}: {entry['reason']}"
               for kind in ("exclusion", "waiver") for entry in result[kind + "s_applied"]
               if entry["evidence"] == "diff-mutation" for path in entry["paths"]}
    changes = []
    for row in result["paths"]:
        path = row["path"]
        if row["tier"] not in ("T2", "T3"):
            continue
        entry = repository.entry(head, path)
        diff = repository.git("diff", *options, "--unified=0", merge_base, head, "--", f":(literal){path}")
        body = diff[HUNK.search(diff).start():].decode("utf-8", "replace").split("\n") if HUNK.search(diff) else []
        excluded = "diff-mutation" not in row["evidence"]
        changes.append(Change(
            path=path, tier=row["tier"], no_rule=row["no_rule"], dependency_file=row["dependency_file"],
            exclusion=reasons.get(path, "the risk map does not ask for it") if excluded else None,
            regular=entry is None or entry[0] in ("100644", "100755"),
            base=repository.read(merge_base, path), head=repository.read(head, path), ranges=changed_ranges(diff),
            removed=tuple(line[1:] for line in body if line.startswith("-")),
            added=tuple(line[1:] for line in body if line.startswith("+")),
            hunks=tuple(tuple(int(n or 1) for n in hunk.groups()) for hunk in HUNK.finditer(diff))))
    return merge_base, result, changes
