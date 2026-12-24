"""Exercise release selection, asset creation and publishing from the actual workflow scripts."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
CONFIG = json.loads((ROOT / "release-please-config.json").read_text())
STEPS = WORKFLOW["jobs"]["release"]["steps"]
SELECT = next(step for step in STEPS if step.get("id") == "assets")
GATE = next(step for step in STEPS if step.get("id") == "gate")
UPLOAD = next(step for step in STEPS if step.get("name", "").startswith("Attach the kit archive and checksum"))
RELEASE_ID = 42
IMMUTABLE = "Cannot upload assets to an immutable release"

# A fake gh backed by a JSON state file: it lists releases (drafts included), reads a release
# by id, uploads assets with GitHub's sha256 digests, resolves the tag and publishes a draft by id.
# FAIL_PUBLISH reports an error for the publication, whether it was "applied" or "lost".
# MOVE_TAG and REPLACE_ASSET change the remote state "during" the verification or the publication.
FAKE_GH = """
import hashlib
import json
import os
from pathlib import Path
import re
import sys

state_path = Path(os.environ["FAKE_STATE"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
with Path(os.environ["FAKE_CALLS"]).open("a") as stream:
    stream.write(json.dumps(args) + "\\n")


def by_tag(tag):
    found = [release for release in state["releases"] if release["tag_name"] == tag]
    if len(found) != 1:
        sys.exit("release not found")
    return found[0]


if args[:3] == ["api", "--method", "PATCH"]:
    match = re.fullmatch(r"repos/example/repo/releases/(\\d+)", args[3])
    if not match or args[4:] != ["-F", "draft=false"]:
        sys.exit("unexpected edit")
    if os.environ.get("FAIL_PUBLISH") == "lost":
        sys.exit("HTTP 502")
    release = next(release for release in state["releases"] if release["id"] == int(match[1]))
    release["draft"] = False
    release["immutable"] = True
    if os.environ.get("PUBLISH_AS_PRERELEASE"):
        release["prerelease"] = True
    if os.environ.get("MOVE_TAG") == "publish":
        state["tags"][release["tag_name"]] = "0" * 40
    if os.environ.get("FAIL_PUBLISH"):
        state_path.write_text(json.dumps(state))
        sys.exit("HTTP 502")
elif args[0] == "api":
    if os.environ.get("API_FAILURE"):
        sys.exit(1)
    route = args[-1]
    if re.fullmatch(r"repos/example/repo/releases\\?per_page=100", route):
        print(json.dumps(state["releases"]))
    elif match := re.fullmatch(r"repos/example/repo/releases/(\\d+)", route):
        found = [release for release in state["releases"] if release.get("id") == int(match[1])]
        if not found:
            sys.exit("HTTP 404")
        print(json.dumps(found[0]))
    elif match := re.fullmatch(r"repos/example/repo/git/ref/tags/(v[0-9.]+)", route):
        if match[1] not in state["tags"]:
            sys.exit("HTTP 404")
        print(json.dumps({"object": {"type": "commit", "sha": state["tags"][match[1]]}}))
    else:
        sys.exit("unexpected api route " + route)
elif args[:2] == ["release", "upload"]:
    release = by_tag(args[2])
    if not release["draft"] and release.get("immutable"):
        sys.exit("HTTP 422: Cannot upload assets to an immutable release.")
    for name in args[3:]:
        if name == "--clobber":
            continue
        data = Path(name).read_bytes()
        if os.environ.get("CORRUPT_UPLOAD"):
            data += b"corrupt"
        release["assets"] = [asset for asset in release["assets"] if asset["name"] != name]
        Path(os.environ["FAKE_STATE"] + "." + name).write_bytes(data)
        release["assets"].append({"name": name, "state": "uploaded", "size": len(data),
                                  "digest": "sha256:" + hashlib.sha256(data).hexdigest()})
elif args[:2] == ["release", "download"]:
    release = by_tag(args[2])
    if not release["draft"]:
        sys.exit("verified after publishing")
    names = [args[i + 1] for i, arg in enumerate(args) if arg == "--pattern"]
    for name in names:
        data = Path(os.environ["FAKE_STATE"] + "." + name).read_bytes()
        if os.environ.get("CORRUPT_DOWNLOAD") and name.endswith(".tar.gz"):
            data += b"corrupt"
        (Path(args[args.index("--dir") + 1]) / name).write_bytes(data)
    if os.environ.get("MOVE_TAG") == "verify":
        state["tags"][args[2]] = "0" * 40
    if os.environ.get("DELETE_TAG"):
        del state["tags"][args[2]]
    if os.environ.get("REPLACE_ASSET"):
        release["assets"][0]["digest"] = "sha256:" + "0" * 64
else:
    sys.exit("unexpected gh command")
state_path.write_text(json.dumps(state))
"""


class ReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        kit = self.root / "hosting/paperclip-hermes/kit"
        kit.mkdir(parents=True)
        (kit / "fixture.txt").write_text("tagged kit\n")
        (kit / "tests").mkdir()
        (kit / "tests/test_fixture.py").write_text(
            "from pathlib import Path\n\n\ndef test_kit():\n"
            "    assert (Path(__file__).parents[1] / 'fixture.txt').read_text() == 'tagged kit\\n'\n")
        (self.root / ".release-please-manifest.json").write_text('{".": "1.2.3"}\n')
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=" + "operator@example.com", "commit", "-qm", "fixture")
        self.git("tag", "v1.2.3")
        self.git("tag", "v1.0.0")
        (kit / "fixture.txt").write_text("newer working tree\n")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text("#!" + sys.executable + "\n" + FAKE_GH)
        gh.chmod(0o755)
        sudo = self.bin / "sudo"
        sudo.write_text('#!/bin/sh\nexec "$@"\n')
        sudo.chmod(0o755)
        (self.bin / "python3").symlink_to(sys.executable)
        runner_temp = self.root / "runner-temp"
        runner_temp.mkdir()
        (self.root / "ci").mkdir()
        for directory in (runner_temp, self.root / "ci"):
            shutil.copy(ROOT / "ci/release_assets.py", directory)
        self.state = self.root / "state.json"
        self.calls = self.root / "calls.jsonl"
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                        GITHUB_OUTPUT=str(self.root / "outputs"), GH_REPO="example/repo",
                        RUNNER_TEMP=str(runner_temp), FAKE_STATE=str(self.state), FAKE_CALLS=str(self.calls),
                        EVENT_NAME="push", REQUESTED_TAG="", NEW_RELEASE_TAG="", RELEASE_CREATED="false")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True)

    def releases(self):
        return json.loads(self.state.read_text())["releases"]

    def gh_calls(self, verb):
        if not self.calls.exists():
            return []
        prefix = ["api", "--method", "PATCH"] if verb == "publish" else ["release", verb]
        return [call for call in map(json.loads, self.calls.read_text().splitlines()) if call[:len(prefix)] == prefix]

    def select(self, assets=(), tag="v1.2.3", draft=True, immutable=False, prerelease=False, extra=(),
               target=None, expected=0, **env):
        self.env.update(env)
        tags = {name: self.git("rev-parse", "refs/tags/" + name).stdout.strip() for name in ("v1.2.3", "v1.0.0")}
        releases = [{"id": 7, "tag_name": "v8.8.8", "draft": False, "prerelease": False, "assets": []}, *extra]
        if tag:
            releases.append({"id": RELEASE_ID, "tag_name": tag, "draft": draft, "prerelease": prerelease,
                             "immutable": immutable and not draft, "target_commitish": target or tags[tag],
                             "assets": [{"name": name, "state": "uploaded", "digest": None} for name in assets]})
        self.state.write_text(json.dumps({"releases": releases, "tags": tags}))
        return self.run_select(expected)

    def run_select(self, expected=0):
        output = self.root / "outputs"
        output.write_text("")
        result = subprocess.run(["bash", "-c", SELECT["run"]], cwd=self.root,
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.result = result
        lines = dict(line.split("=", 1) for line in output.read_text().splitlines())
        if lines:
            self.assertEqual(lines["id"], str(RELEASE_ID))
        return lines.get("tag", "")

    def upload(self, tag, expected=0, **env):
        checkout = next(step for step in STEPS if step.get("with", {}).get("ref", "").startswith("refs/tags/"))
        self.assertEqual(checkout["with"]["ref"], "refs/tags/${{ steps.assets.outputs.tag }}")
        self.assertEqual(checkout["if"], "steps.assets.outputs.tag != ''")
        self.assertEqual(UPLOAD["if"], checkout["if"])
        self.assertEqual(UPLOAD["env"]["RELEASE_TAG"], "${{ steps.assets.outputs.tag }}")
        self.assertEqual(UPLOAD["env"]["RELEASE_ID"], "${{ steps.assets.outputs.id }}")
        self.assertEqual(UPLOAD["env"]["RELEASE_SHA"], "${{ steps.gate.outputs.sha }}")
        self.git("checkout", "--force", "--detach", "refs/tags/" + tag)
        sha = self.git("rev-parse", "HEAD").stdout.strip()
        result = subprocess.run(["bash", "-c", UPLOAD["run"]], cwd=self.root,
                                env=dict(self.env, RELEASE_TAG=tag, RELEASE_ID=str(RELEASE_ID), RELEASE_SHA=sha, **env),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.result = result
        asset = "paperclip-hermes-kit-" + tag + ".tar.gz"
        with tarfile.open(self.root / asset) as archive:
            self.assertEqual(archive.extractfile("paperclip-hermes-kit/fixture.txt").read(), b"tagged kit\n")
        subprocess.run(["sha256sum", "-c", asset + ".sha256"], cwd=self.root, check=True, capture_output=True)
        self.assertEqual(self.gh_calls("upload")[-1], ["release", "upload", tag, asset, asset + ".sha256", "--clobber"])
        return next(release for release in self.releases() if release["id"] == RELEASE_ID)

    def assert_published_with_assets(self, release, tag):
        asset = "paperclip-hermes-kit-" + tag + ".tar.gz"
        self.assertIs(release["draft"], False)
        self.assertIs(release["prerelease"], False)
        self.assertEqual(sorted(item["name"] for item in release["assets"]), [asset, asset + ".sha256"])
        by_id = f"repos/example/repo/releases/{RELEASE_ID}"
        publish = ["api", "--method", "PATCH", by_id, "-F", "draft=false"]
        self.assertEqual(self.gh_calls("publish"), [publish])
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertLess(calls.index(self.gh_calls("upload")[-1]), calls.index(self.gh_calls("download")[0]))
        # The draft and the remote tag are read again after the tests, and once more after publishing.
        checks = [["api", by_id], ["api", "repos/example/repo/git/ref/tags/" + tag]]
        self.assertEqual(calls[calls.index(self.gh_calls("download")[0]) + 1:], [*checks, publish, *checks])

    def test_config_creates_tagged_draft_releases(self):
        package = CONFIG["packages"]["."]
        self.assertIs(package["draft"], True)
        self.assertIs(package["force-tag-creation"], True)
        action = next(step for step in STEPS if step.get("id") == "release")
        self.assertRegex(action["uses"], r"^googleapis/release-please-action@[0-9a-f]{40}$")
        text = (ROOT / ".github/workflows/release.yml").read_text()
        version = re.search(re.escape(action["uses"]) + r" # v(\d+)\.(\d+)\.(\d+)$", text, re.M)
        # force-tag-creation arrived in release-please 17.2.0; action v4.4.0 bundled 17.1.3, v4.4.1 bundles 17.3.0.
        self.assertGreaterEqual(tuple(map(int, version.groups())), (4, 4, 1))
        self.assertNotIn("16a9c90856f42705d54a6fda1823352bdc62cf38", text)

    def test_new_draft_release_gets_assets_then_is_published(self):
        tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
        self.assertEqual(tag, "v1.2.3")
        self.assert_published_with_assets(self.upload(tag), tag)

    def test_published_immutable_release_without_assets_is_refused(self):
        asset = "paperclip-hermes-kit-v1.2.3.tar.gz"
        for env in (dict(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true"),
                    dict(EVENT_NAME="workflow_dispatch", REQUESTED_TAG="v1.2.3")):
            for assets in ((), (asset,), (asset + ".sha256",)):
                with self.subTest(env=env, assets=assets):
                    self.assertEqual(self.select(assets=assets, draft=False, immutable=True, expected=1, **env), "")
                    self.assertIn("immutable", self.result.stderr)
                    self.assertIn("cut a new release", self.result.stderr)
        self.assertEqual(self.gh_calls("upload"), [])
        self.assertEqual(self.gh_calls("publish"), [])

    def test_push_warns_about_published_release_without_assets(self):
        self.env.update(EVENT_NAME="push", REQUESTED_TAG="", NEW_RELEASE_TAG="", RELEASE_CREATED="false")
        self.assertEqual(self.select(draft=False, immutable=True), "")
        self.assertIn("::warning::Release v1.2.3 is published and immutable", self.result.stdout)
        self.assertEqual(self.select(draft=False, immutable=False), "")
        self.assertIn("only to a draft release", self.result.stdout)
        self.assertEqual(self.gh_calls("upload"), [])

    def test_dispatch_repairs_a_draft_release(self):
        asset = "paperclip-hermes-kit-v1.0.0.tar.gz"
        for assets in ((), (asset,), (asset, asset + ".sha256")):
            with self.subTest(assets=assets):
                self.calls.unlink(missing_ok=True)
                tag = self.select(tag="v1.0.0", EVENT_NAME="workflow_dispatch", REQUESTED_TAG="v1.0.0", assets=assets)
                self.assertEqual(tag, "v1.0.0")
                self.assert_published_with_assets(self.upload(tag), tag)
        for step in STEPS:
            if step.get("id") == "release" or "RELEASE_TOKEN" in step.get("env", {}):
                self.assertEqual(step["if"], "github.event_name != 'workflow_dispatch'")
        self.assertIn("Published releases are immutable", WORKFLOW["on"]["workflow_dispatch"]["inputs"]["tag"]["description"])

    def test_dispatch_refuses_a_complete_published_release(self):
        asset = "paperclip-hermes-kit-v1.2.3.tar.gz"
        self.select(draft=False, immutable=True, assets=(asset, asset + ".sha256"),
                    EVENT_NAME="workflow_dispatch", expected=1)
        self.assertIn("only a draft release can receive assets", self.result.stderr)

    def test_dispatch_defaults_to_current_version(self):
        self.assertEqual(self.select(EVENT_NAME="workflow_dispatch"), "v1.2.3")

    def test_push_finishes_a_leftover_draft(self):
        tag = self.select()
        self.assertEqual(tag, "v1.2.3")
        self.assert_published_with_assets(self.upload(tag), tag)

    def test_corrupt_upload_is_not_published(self):
        tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
        release = self.upload(tag, expected=1, CORRUPT_UPLOAD="true")
        self.assertIn("not publishing", self.result.stderr)
        self.assertIs(release["draft"], True)
        self.assertEqual(self.gh_calls("publish"), [])

    def test_gate_runs_before_the_tag_checkout_and_the_upload(self):
        checkout = next(step for step in STEPS if step.get("with", {}).get("ref", "").startswith("refs/tags/"))
        self.assertLess(STEPS.index(SELECT), STEPS.index(GATE))
        self.assertLess(STEPS.index(GATE), STEPS.index(checkout))
        self.assertLess(STEPS.index(checkout), STEPS.index(UPLOAD))
        self.assertEqual(GATE["if"], UPLOAD["if"])
        for step in (GATE, UPLOAD):
            self.assertNotIn("continue-on-error", step)
        self.assertEqual(WORKFLOW["jobs"]["release"]["permissions"], {"contents": "write", "actions": "read"})
        uploads = [step for step in STEPS if "release upload" in step.get("run", "")
                   or "draft=false" in step.get("run", "")]
        self.assertEqual(uploads, [UPLOAD])
        self.assertLess(UPLOAD["run"].index('release_assets.py" verify'), UPLOAD["run"].index("-F draft=false"))

    def test_corrupt_download_is_not_published(self):
        tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
        release = self.upload(tag, expected=1, CORRUPT_DOWNLOAD="true")
        self.assertIs(release["draft"], True)
        self.assertEqual(self.gh_calls("publish"), [])

    def test_checkout_of_another_commit_uploads_nothing(self):
        tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
        self.git("checkout", "--force", "--detach", "refs/tags/" + tag)
        result = subprocess.run(["bash", "-c", UPLOAD["run"]], cwd=self.root, capture_output=True, text=True,
                                env=dict(self.env, RELEASE_TAG=tag, RELEASE_ID=str(RELEASE_ID), RELEASE_SHA="0" * 40))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not the commit CI passed on", result.stderr)
        self.assertEqual(self.gh_calls("upload"), [])

    def test_a_change_during_verification_is_not_published(self):
        for env, message in ((dict(MOVE_TAG="verify"), "not the verified commit"),
                             (dict(DELETE_TAG="true"), "HTTP 404"),
                             (dict(REPLACE_ASSET="true"), "changed during verification")):
            with self.subTest(env=env):
                tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
                release = self.upload(tag, expected=1, **env)
                self.assertIn(message, self.result.stderr)
                self.assertIn("not publishing", self.result.stderr)
                self.assertIs(release["draft"], True)
                self.assertEqual(self.gh_calls("publish"), [])

    def test_a_tag_moved_while_publishing_fails_the_job(self):
        tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
        release = self.upload(tag, expected=1, MOVE_TAG="publish")
        self.assertIs(release["draft"], False)
        self.assertIn("do not use it until you have checked the tag", self.result.stderr)
        # Release Please reports no new release to a re-run or a later push.
        self.env.update(NEW_RELEASE_TAG="", RELEASE_CREATED="false")
        self.assertEqual(self.run_select(expected=1), "")
        self.assertIn("do not use it until you have checked the tag", self.result.stderr)

    def test_a_failed_publish_request_is_still_checked(self):
        for env, expected, draft, message in (
                (dict(FAIL_PUBLISH="applied"), 0, False, "checking whether GitHub applied it"),
                (dict(FAIL_PUBLISH="applied", MOVE_TAG="publish"), 1, False, "until you have checked the tag"),
                (dict(FAIL_PUBLISH="lost"), 1, True, "is not published as a non-prerelease")):
            with self.subTest(env=env):
                tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
                self.assertIs(self.upload(tag, expected=expected, **env)["draft"], draft)
                self.assertIn(message, self.result.stderr)

    def test_a_draft_that_targets_another_commit_is_not_published(self):
        for target in ("0" * 40, "main"):
            with self.subTest(target=target):
                tag = self.select(target=target, NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
                self.assertIs(self.upload(tag, expected=1)["draft"], True)
                self.assertIn("does not target", self.result.stderr)
                self.assertEqual(self.gh_calls("publish"), [])

    def test_publication_is_verified(self):
        tag = self.select(NEW_RELEASE_TAG="v1.2.3", RELEASE_CREATED="true")
        self.upload(tag, expected=1, PUBLISH_AS_PRERELEASE="true")
        self.assertIn("is not published as a non-prerelease", self.result.stderr)

    def test_prerelease_draft_is_refused(self):
        self.select(prerelease=True, RELEASE_CREATED="true", expected=1)
        self.assertIn("prerelease", self.result.stderr)

    def test_duplicate_releases_for_a_tag_are_refused(self):
        duplicate = {"id": 43, "tag_name": "v1.2.3", "draft": True, "prerelease": False, "assets": []}
        self.select(extra=(duplicate,), expected=1)
        self.assertIn("expected exactly one", self.result.stderr)

    def test_complete_published_release_is_skipped(self):
        asset = "paperclip-hermes-kit-v1.2.3.tar.gz"
        self.assertEqual(self.select(draft=False, immutable=True, assets=(asset, asset + ".sha256")), "")
        self.assertNotIn("::warning::", self.result.stdout)
        for target in ("0" * 40, "main"):
            with self.subTest(target=target):
                self.select(draft=False, immutable=True, assets=(asset, asset + ".sha256"), target=target, expected=1)
                self.assertIn("its tag is not confirmed", self.result.stderr)

    def test_absent_current_release_is_skipped(self):
        self.assertEqual(self.select(tag=None), "")

    def test_dispatch_requires_an_existing_release(self):
        self.select(tag=None, EVENT_NAME="workflow_dispatch", expected=1)

    def test_release_api_failure_fails_the_job(self):
        self.select(API_FAILURE="true", expected=1)

    def test_invalid_dispatch_tag_is_rejected(self):
        self.select(EVENT_NAME="workflow_dispatch", REQUESTED_TAG="../unsafe", expected=1)


if __name__ == "__main__":
    unittest.main()
