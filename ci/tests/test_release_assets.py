import contextlib
import gzip
import hashlib
import io
import itertools
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

import yaml

from ci import release_assets as release

ROOT = Path(__file__).resolve().parents[2]
REPO = "example/repo"
SHA = "a" * 40
TAG = "v1.2.3"
ASSET = f"paperclip-hermes-kit-{TAG}.tar.gz"


def ci_run(number=10, **changes):
    return {"id": number, "head_sha": SHA, "head_branch": "main", "event": "push", "status": "completed",
            "conclusion": "success", "html_url": "https://example.com/run",
            "head_repository": {"full_name": REPO}, **changes}


GREEN = tuple({"name": name, "conclusion": "success"} for name in ("checks", "kit-e2e"))


class GateTests(unittest.TestCase):
    def gate(self, *polls, jobs=GREEN, wait=0, sha=SHA):
        polls = itertools.chain(polls, itertools.repeat(polls[-1]))

        def api(route):
            if route == f"repos/{REPO}/git/ref/tags/{TAG}":
                return {"object": {"type": "commit", "sha": sha}}
            if "/workflows/ci.yml/runs?" in route:
                self.assertIn("head_sha=" + SHA, route)
                return {"workflow_runs": list(next(polls))}
            self.assertRegex(route, r"/actions/runs/\d+/jobs\?per_page=100$")
            return {"jobs": list(jobs)}

        with patch.object(release, "gh_json", side_effect=api), contextlib.redirect_stdout(io.StringIO()):
            return release.gate(REPO, TAG, wait, 0)

    def refused(self, message, *polls, **options):
        with self.assertRaisesRegex(release.ReleaseError, message):
            self.gate(*polls, **options)

    def test_green_main_run_passes(self):
        self.assertEqual(self.gate([ci_run()]), SHA)
        self.assertEqual(self.gate([ci_run(event="workflow_dispatch")]), SHA)

    def test_v0_9_0_case_a_green_tag_run_does_not_hide_a_red_main_run(self):
        self.refused("is failure", [ci_run(11, head_branch=TAG), ci_run(10, conclusion="failure")])
        self.refused("is missing", [ci_run(11, head_branch=TAG)])

    def test_every_other_state_is_refused(self):
        for conclusion in ("failure", "cancelled", "skipped", "neutral", "timed_out", "action_required",
                           "stale", "startup_failure", None):
            with self.subTest(conclusion=conclusion):
                self.refused("re-run the failed jobs of this Release run, .* gh workflow run release.yml",
                             [ci_run(conclusion=conclusion)])
        for status in ("queued", "in_progress", "waiting"):
            with self.subTest(status=status):
                self.refused("is " + status, [ci_run(status=status, conclusion=None)])

    def test_unrelated_runs_do_not_count(self):
        for changes in ({"head_sha": "b" * 40}, {"event": "pull_request"},
                        {"head_repository": {"full_name": "fork/repo"}}):
            with self.subTest(changes=changes):
                self.refused("is missing", [ci_run(**changes)])

    def test_newest_run_wins(self):
        self.refused("is failure", [ci_run(10), ci_run(12, conclusion="failure"), ci_run(11)])
        self.refused("is failure", [ci_run(10), ci_run(12, conclusion="failure", event="schedule")])
        self.assertEqual(self.gate([ci_run(10, conclusion="failure"), ci_run(12, event="schedule")]), SHA)

    def test_waits_for_a_running_ci(self):
        running = [ci_run(status="in_progress", conclusion=None)]
        self.assertEqual(self.gate([], running, running, [ci_run()], wait=30), SHA)
        self.refused("is failure", [], running, [ci_run(conclusion="failure")], wait=30)

    def test_each_required_job_must_have_succeeded_once(self):
        for good, other in (GREEN, GREEN[::-1]):
            for jobs in ((), ({**good, "conclusion": "skipped"},), ({**good, "conclusion": "failure"},), (good, good),
                         ({**good, "name": "other"},)):
                with self.subTest(jobs=jobs, other=other):
                    self.refused(f"no single successful {good['name']} job", [ci_run()], jobs=(other, *jobs))

    def test_a_draft_from_before_kit_e2e_joined_ci_is_refused(self):
        self.refused("too old to publish: cut a new release", [ci_run()], jobs=GREEN[:1])

    def test_required_jobs_exist_in_ci_under_those_names(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
        self.assertEqual([jobs[name].get("name", name) for name in release.REQUIRED_JOBS], ["checks", "kit-e2e"])

    def test_a_later_merge_does_not_cancel_the_release_commit_run(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertRegex(workflow, r"(?m)^  group: .*github\.ref == 'refs/heads/main' .*&& github\.run_id")

    def test_tag_must_resolve_to_a_commit(self):
        self.refused("does not resolve", [ci_run()], sha="main")

    def test_check_tag_follows_an_annotated_tag_and_refuses_a_moved_one(self):
        refs = {f"repos/{REPO}/git/ref/tags/{TAG}": {"object": {"type": "tag", "sha": "c" * 40}},
                f"repos/{REPO}/git/tags/{'c' * 40}": {"object": {"type": "commit", "sha": SHA}}}
        with patch.object(release, "gh_json", side_effect=refs.__getitem__):
            release.check_tag(REPO, TAG, SHA)
            with self.assertRaisesRegex(release.ReleaseError, "not the verified commit"):
                release.check_tag(REPO, TAG, "b" * 40)
            refs[f"repos/{REPO}/git/tags/{'c' * 40}"] = {"object": {"type": "tree", "sha": SHA}}
            with self.assertRaisesRegex(release.ReleaseError, "does not resolve"):
                release.check_tag(REPO, TAG, SHA)

    def test_api_failure_is_an_error(self):
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 500")
        with patch.object(release.subprocess, "run", return_value=failed), self.assertRaises(release.ReleaseError):
            release.gh_json("repos/example/repo")


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.git("init", "-q")
        kit = self.root / release.KIT
        kit.mkdir(parents=True)
        (kit / "file.txt").write_text("one\n")
        self.sha = self.commit()
        (kit / "file.txt").write_text("two\n")
        self.other = self.commit()
        self.served = {}

    def git(self, *args):
        date = "2026-01-02T03:04:05Z"
        env = dict(os.environ, GIT_COMMITTER_DATE=date, GIT_AUTHOR_DATE=date)
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=" + "operator@example.com", *args],
                              check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def serve(self, tar, name=ASSET, digest=None):
        data = gzip.compress(tar, mtime=0)
        self.served = {ASSET: data, ASSET + ".sha256": f"{digest or hashlib.sha256(data).hexdigest()}  {name}\n".encode()}

    def verify(self):
        real = subprocess.run

        def run(command, **options):
            if command[:3] == ["gh", "release", "download"]:
                directory = Path(command[command.index("--dir") + 1])
                for name, data in self.served.items():
                    (directory / name).write_bytes(data)
                return subprocess.CompletedProcess(command, 0)
            return real(command, **options)

        with patch.object(release.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()):
            release.verify(TAG, self.sha)

    def run_archive(self, kit_tests, sha=None):
        digest = "sha256:" + hashlib.sha256(gzip.compress(release.build_tar(self.sha), mtime=0)).hexdigest()
        real = subprocess.run

        def run(command, **options):
            return subprocess.CompletedProcess(command, 0) if command[0] == "sudo" else real(command, **options)

        with patch.object(release.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()):
            release.test_archive(TAG, sha or self.sha, digest, kit_tests)

    def test_archive_is_reproducible_and_carries_the_commit_time(self):
        first = release.build_tar(self.sha)
        time.sleep(1.1)
        self.assertEqual(first, release.build_tar(self.sha))
        with tarfile.open(fileobj=io.BytesIO(first)) as stream:
            self.assertEqual({member.mtime for member in stream}, {1767323045})
            self.assertEqual(stream.extractfile(release.PREFIX + "file.txt").read(), b"one\n")

    def test_matching_asset_passes(self):
        self.serve(release.build_tar(self.sha))
        self.verify()

    def test_kit_tests_run_from_the_archive(self):
        seen = []

        def kit_tests(kit):
            seen.append((kit / "file.txt").read_text())
            self.assertNotIn(self.root, kit.resolve().parents)
            return "1 passed"

        self.run_archive(kit_tests)
        self.assertEqual(seen, ["one\n"])

    def test_a_rehearsal_runs_the_kit_tests_from_the_archive_of_the_commit(self):
        for error in (None, release.ReleaseError("the kit tests fail")):
            seen = []

            def kit_tests(kit):
                seen.append((kit / "file.txt").read_text())
                if error:
                    raise error
                return "1 passed"

            with (self.subTest(error=error), patch.object(release, "run_kit_tests", kit_tests),
                  contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
                status = 0
                try:
                    status = release.main(["rehearse", "--tag", "v0.0.0", "--sha", self.sha]) or 0
                except SystemExit as stop:
                    status = stop.code
                self.assertEqual((bool(status), seen), (bool(error), ["one\n"]))

    def test_bad_assets_are_refused(self):
        good = release.build_tar(self.sha)
        for label, options in (("another commit", {"tar": release.build_tar(self.other)}),
                               ("other name", {"tar": good, "name": "other.tar.gz"}),
                               ("path name", {"tar": good, "name": "./" + ASSET}),
                               ("wrong digest", {"tar": good, "digest": "0" * 64})):
            with self.subTest(label=label), contextlib.redirect_stderr(io.StringIO()):
                self.serve(**options)
                with self.assertRaises((release.ReleaseError, subprocess.CalledProcessError)):
                    self.verify()
        self.serve(good)
        del self.served[ASSET + ".sha256"]
        with self.assertRaisesRegex(release.ReleaseError, "exactly the archive and its checksum"):
            self.verify()

    def test_an_archive_with_another_digest_is_not_tested(self):
        with self.assertRaisesRegex(release.ReleaseError, "not the uploaded"):
            self.run_archive(lambda kit: self.fail("kit tests ran for another archive"), sha=self.other)

    def test_silent_or_failing_kit_test_run_is_refused(self):
        for returncode, stdout in ((0, ""), (0, " \n"), (1, "1 failed\n")):
            with (self.subTest(returncode=returncode, stdout=stdout),
                  patch.object(release.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], returncode, stdout)),
                  contextlib.redirect_stdout(io.StringIO()),
                  self.assertRaisesRegex(release.ReleaseError, "kit tests fail")):
                release.run_kit_tests(self.root)

    def test_root_does_not_search_the_path_of_the_caller(self):
        with (patch.object(release.os, "geteuid", return_value=1000),
              patch.dict(release.os.environ, {"PATH": "/caller/bin:/usr/bin"}),
              patch.object(release.subprocess, "run",
                           return_value=subprocess.CompletedProcess([], 0, "1 passed\n")) as run,
              contextlib.redirect_stdout(io.StringIO())):
            release.run_kit_tests(self.root)
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["sudo", "env"])
        path = command[2].removeprefix("PATH=").split(":")
        self.assertEqual(path[0], str(Path(release.sys.executable).parent))
        self.assertNotIn("/caller/bin", path)

    def test_failing_kit_tests_are_refused(self):
        def fails(kit):
            raise release.ReleaseError("the kit tests fail")

        with self.assertRaisesRegex(release.ReleaseError, "kit tests fail"):
            self.run_archive(fails)

    def test_unsafe_members_are_refused_before_extraction(self):
        for name, kind in (("../escape", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE), ("other/file", tarfile.REGTYPE),
                           (release.PREFIX + "../../escape", tarfile.REGTYPE), (release.PREFIX + "link", tarfile.SYMTYPE),
                           (release.PREFIX + "hard", tarfile.LNKTYPE), (release.PREFIX + "pipe", tarfile.FIFOTYPE)):
            with self.subTest(name=name):
                path = self.root / "bad.tar"
                with tarfile.open(path, "w") as stream:
                    stream.addfile(tarfile.TarInfo(release.PREFIX + "first"))
                    member = tarfile.TarInfo(name)
                    member.type, member.linkname = kind, "/etc/passwd"
                    stream.addfile(member)
                target = self.root / "out"
                target.mkdir(exist_ok=True)
                with self.assertRaisesRegex(release.ReleaseError, "unsafe archive member"):
                    release.safe_extract(path, target)
                self.assertEqual(list(target.iterdir()), [])

    def test_deselected_tests_are_exactly_the_two_that_read_the_repository(self):
        self.assertEqual([name.split("::")[1] for name in release.DESELECTED],
                         ["test_documented_compose_minimum_supports_gateway_priority",
                          "test_checkout_under_private_umask_is_container_readable"])
        source = (ROOT / release.KIT / "tests/test_wp3.py").read_text(encoding="utf-8")
        for name in release.DESELECTED:
            self.assertIn(f"def {name.split('::')[1]}(", source)

    def test_command_line_rejects_bad_input(self):
        for argv in (["gate", "--tag", "../x"], ["build", "--tag", TAG], ["verify", "--tag", TAG, "--sha", "main"],
                     ["check-tag", "--tag", TAG], ["test", "--tag", TAG], ["gate", "--tag", TAG, "--sha", "main"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                release.main(argv)


if __name__ == "__main__":
    unittest.main()
