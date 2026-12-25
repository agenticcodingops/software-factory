"""Gate a release on CI for its exact commit, and verify the kit archive before publishing it.

release.yml copies this file out of the main checkout before it checks out the tag.
Published releases are immutable, so these checks run while the release is still a draft.
"""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

KIT = "hosting/paperclip-hermes/kit"
PREFIX = "paperclip-hermes-kit/"
WORKFLOW = "ci.yml"
REQUIRED_JOBS = ("checks", "kit-e2e")
# These two tests read the repository around the kit, which the archive does not carry.
DESELECTED = (
    "test_wp3.py::test_documented_compose_minimum_supports_gateway_priority",  # the root README.md
    "test_wp3.py::test_checkout_under_private_umask_is_container_readable",  # the repository's Git history
)


class ReleaseError(Exception):
    pass


def gh_json(route):
    result = subprocess.run(["gh", "api", route], capture_output=True, text=True, check=False)
    if result.returncode:
        raise ReleaseError(f"GitHub API request failed: {route}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def tag_commit(repo, tag):
    """Return the commit the remote tag names now. A branch with the same name never counts."""
    target = gh_json(f"repos/{repo}/git/ref/tags/{tag}")["object"]
    if target["type"] == "tag":
        target = gh_json(f"repos/{repo}/git/tags/{target['sha']}")["object"]
    if target["type"] != "commit" or not re.fullmatch(r"[0-9a-f]{40}", target["sha"]):
        raise ReleaseError(f"{tag} does not resolve to a commit")
    return target["sha"]


def check_tag(repo, tag, sha):
    actual = tag_commit(repo, tag)
    if actual != sha:
        raise ReleaseError(f"{tag} now names {actual}, not the verified commit {sha}")


def newest_main_run(repo, sha):
    """Return the newest CI run of this commit on main, or None.

    A release commit also has a CI run for its tag. That run does not require the
    vulnerability scan or the kit end-to-end suite, so it must never count. The weekly run
    does both, and a failure there can be a vulnerability published after the push run passed.
    """
    route = f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?head_sha={sha}&branch=main&per_page=100"
    runs = [run for run in gh_json(route)["workflow_runs"]
            if run["head_sha"] == sha and run["head_branch"] == "main"
            and run["event"] in ("push", "workflow_dispatch", "schedule")
            and run["head_repository"]["full_name"] == repo]
    return max(runs, key=lambda run: run["id"], default=None)


def gate(repo, tag, wait, interval, expected=""):
    sha = tag_commit(repo, tag)
    if expected and sha != expected:
        raise ReleaseError(f"{tag} now names {sha}, not the verified commit {expected}")
    deadline = time.monotonic() + wait
    while True:
        run = newest_main_run(repo, sha)
        if run and run["status"] == "completed":
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(interval)
    state = "missing" if run is None else run["conclusion"] if run["status"] == "completed" else run["status"]
    where = run["html_url"] if run else "no run"
    print(f"CI on main for {sha}: {state} ({where})")
    if state != "success":
        raise ReleaseError(
            f"{tag} is not published: CI on main for {sha} is {state}, not success. Re-run CI for that commit "
            f"until it passes, then re-run the failed jobs of this Release run, or if that is no longer possible run: "
            f"gh workflow run release.yml -f tag={tag}")
    # The run's conclusion alone would accept a run whose aggregate job was skipped, or one from
    # before kit-e2e joined ci.yml, when it was a separate workflow that could fail on its own.
    jobs = gh_json(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
    for name in REQUIRED_JOBS:
        if [job["conclusion"] for job in jobs if job["name"] == name] != ["success"]:
            raise ReleaseError(
                f"{tag} is not published: CI run {run['id']} has no single successful {name} job. If CI at that "
                f"commit has no {name} job, the draft is too old to publish: cut a new release")
    return sha


def build_tar(sha):
    """Archive the kit at a commit. Git stamps the commit's own time, so a rebuild gives the same bytes."""
    # From inside the folder, a commit (not a tree) selects that folder and its time; needs no recent Git.
    return subprocess.check_output(["git", "-C", KIT, "archive", "--format=tar", "--prefix=" + PREFIX, sha])


def build(sha):
    return gzip.compress(build_tar(sha), mtime=0)


def safe_extract(archive, destination):
    with tarfile.open(archive) as stream:
        for member in stream.getmembers():
            path = PurePosixPath(member.name)
            if (path.is_absolute() or ".." in path.parts or path.parts[:1] != (PREFIX.rstrip("/"),)
                    or not (member.isfile() or member.isdir())):
                raise ReleaseError(f"unsafe archive member: {member.name}")
        stream.extractall(destination)


def run_kit_tests(kit):
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir=.", "tests"]
    command += [f"--deselect=tests/{name}" for name in DESELECTED]
    if os.geteuid():
        # As in ci/check.sh, root finds programs only next to this Python and in the system directories.
        path = f"{Path(sys.executable).parent}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        command = ["sudo", "env", f"PATH={path}", "PYTHONDONTWRITEBYTECODE=1", *command]
    # Run outside the checkout, so a test cannot pass by finding the repository.
    result = subprocess.run(command, cwd=kit, stdout=subprocess.PIPE, text=True, check=False)
    print(result.stdout)
    lines = result.stdout.strip().splitlines()
    if result.returncode or not lines:
        raise ReleaseError("the kit tests fail from the unpacked archive")
    return lines[-1]


def verify(tag, sha):
    """Download the draft's assets and compare them with the commit. Runs none of the archive's code."""
    asset = f"paperclip-hermes-kit-{tag}.tar.gz"
    with tempfile.TemporaryDirectory(prefix="release-verify-") as temp:
        work = Path(temp)
        subprocess.run(["gh", "release", "download", tag, "--dir", str(work),
                        "--pattern", asset, "--pattern", asset + ".sha256"], check=True)
        if sorted(path.name for path in work.iterdir()) != [asset, asset + ".sha256"]:
            raise ReleaseError("the release did not return exactly the archive and its checksum")
        checksum = (work / (asset + ".sha256")).read_text()
        if not re.fullmatch(r"[0-9a-f]{64}  " + re.escape(asset) + r"\n", checksum):
            raise ReleaseError("the checksum file does not name exactly the archive")
        subprocess.run(["sha256sum", "--check", "--strict", asset + ".sha256"], cwd=work, check=True)
        if gzip.decompress((work / asset).read_bytes()) != build_tar(sha):
            raise ReleaseError(f"the archive differs from the kit at {sha}")


def test_archive(tag, sha, digest, kit_tests=run_kit_tests):
    """Rebuild the archive, require the uploaded one's digest, and run the kit's tests from it."""
    data = build(sha)
    actual = "sha256:" + hashlib.sha256(data).hexdigest()
    if actual != digest:
        raise ReleaseError(f"the rebuilt archive has {actual}, not the uploaded {digest}")
    work = Path(tempfile.mkdtemp(prefix="release-test-"))
    try:
        archive = work / "kit.tar.gz"
        archive.write_bytes(data)
        unpacked = work / "unpacked"
        unpacked.mkdir()
        safe_extract(archive, unpacked)
        counts = kit_tests(unpacked / PREFIX)
        summary = (f"## Release {tag}\n\n- Commit: `{sha}`\n- Archive: `{digest}`\n"
                   f"- Kit tests from the archive: {counts}\n- Not run from the archive: "
                   + ", ".join(f"`{name}`" for name in DESELECTED) + "\n")
        print(summary)
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(summary)
    finally:
        # The kit tests run as root and can leave root-owned files.
        if os.geteuid() and shutil.which("sudo"):
            subprocess.run(["sudo", "rm", "-rf", "--", str(work)], check=False)
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("gate", "build", "verify", "test", "rehearse", "check-tag"))
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sha", default="")
    parser.add_argument("--digest", default="")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", args.tag):
        parser.error("--tag must be vX.Y.Z")
    if (args.command != "gate" or args.sha) and not re.fullmatch(r"[0-9a-f]{40}", args.sha):
        parser.error("--sha must be a full commit SHA")
    try:
        if args.command == "gate":
            sha = gate(os.environ["GH_REPO"], args.tag, float(os.environ.get("GATE_WAIT_SECONDS", "3600")),
                       float(os.environ.get("GATE_POLL_SECONDS", "30")), args.sha)
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"sha={sha}\n")
        elif args.command == "build":
            Path(f"paperclip-hermes-kit-{args.tag}.tar.gz").write_bytes(build(args.sha))
        elif args.command == "rehearse":
            # CI has no uploaded archive to compare with. The release itself always passes the digest of the upload.
            digest = "sha256:" + hashlib.sha256(build(args.sha)).hexdigest()
            test_archive("rehearsal", args.sha, digest, run_kit_tests)
        elif args.command == "check-tag":
            check_tag(os.environ["GH_REPO"], args.tag, args.sha)
        elif args.command == "test":
            test_archive(args.tag, args.sha, args.digest)
        else:
            verify(args.tag, args.sha)
    except (ReleaseError, subprocess.CalledProcessError, KeyError, TypeError, ValueError, OSError,
            tarfile.TarError) as error:
        print(f"::error::{error if isinstance(error, ReleaseError) else type(error).__name__ + ': ' + str(error)}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
