"""Release compatibility of the upgrade journal (ADR UPG-handoff; brief 6.13).

A release's ph-deploy writes the upgrade journal with the new kit, and a rollback or
recovery may run the previous release's kit against it. These tests prove the previous
kit reads every journal the current kit writes and can recover from it.

Without SF_REQUIRE_TAGS the previous kit is represented by the committed contract
fixture fixtures/deploy/journal-contract-v0.1.0.json: RESOLVED_PHASES, RECOVERY_PHASES
and the read_operation key patterns of the v0.1.0 kit, copied by hand from
kit/kit-control.py and kit/backup-restore.py, which are unchanged since v0.1.0. That
path reads no git history.

With SF_REQUIRE_TAGS=1 (the journal-compat CI job, which fetches the tags) the newest
v* tag merged into HEAD whose commit differs from HEAD is extracted with git archive
and its own kit-control.py reads the journals and runs recover-locked on them, with a
fake Compose. Standard library only: the CI job installs nothing.
"""

import ast
import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
KIT = TOOLS.parent / "kit"
CONTRACT = Path(__file__).resolve().parent / "fixtures" / "deploy" / "journal-contract-v0.1.0.json"
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
FIELDS = {
    "previous_sha": "a" * 40,
    "candidate_sha": "b" * 40,
    "rollback_point": "/data/rollback/run-1-1",
    "run_id": "run-1-1",
    "previous_running": ["postgres", "paperclip", "hermes"],
    "operation_id": "c" * 64,
}
_LOADED = 0


def load_kit(kit):
    """Import a kit's kit-control.py (it loads its own backup-restore.py)."""
    global _LOADED
    _LOADED += 1
    spec = importlib.util.spec_from_file_location("journal_compat_control_%d" % _LOADED, Path(kit) / "kit-control.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def isolated(control, directory):
    """Run a kit non-root, as kit/tests/test_wp3.py does: private paths and the uid checks patched."""
    directory = Path(directory)
    recovery = control.r
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(control, "STATE", directory / "state"))
        stack.enter_context(mock.patch.object(control, "ROLLBACK_ROOT", directory / "points"))
        stack.enter_context(mock.patch.object(recovery, "STATE_DIR", directory / "state"))
        stack.enter_context(mock.patch.object(recovery, "LOCK_DIR", directory / "lock"))
        stack.enter_context(mock.patch.object(recovery, "private_stat"))
        stack.enter_context(mock.patch.object(recovery, "private_directory"))
        stack.enter_context(mock.patch.object(recovery, "require_no_service_operation"))
        stack.enter_context(mock.patch.object(recovery, "_utcnow", lambda: NOW))
        yield


class FakeCompose:
    """A project with one data volume: which services run and what the database received, no containers."""

    name = "paperclip-hermes"

    def __init__(self, kit, volume):
        self.kit = Path(kit)
        self.volume = Path(volume)
        self.volume.mkdir(parents=True)
        self.running = set(FIELDS["previous_running"])
        self.restored = None

    def services(self):
        return list(FIELDS["previous_running"])

    def images(self):
        return {}

    def volumes(self, *_):
        return {"paperclip": {"name": "fixture_paperclip", "mountpoint": str(self.volume)}}

    def fence(self, _):
        self.running.clear()

    def __call__(self, *args, **kwargs):
        if args[0] == "stop":
            self.running -= set(args)
        elif args[0] == "up":
            self.running |= set(args) & set(self.services())
        elif "pg_dump" in args:
            kwargs["output"].write(b"database dump")
        elif "pg_restore" in args:
            self.restored = kwargs["input_file"].read()
        return ""


def written_phases(source):
    """Every literal phase the kit passes to journal(...)."""
    phases = set()
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "journal"
                and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            phases.add(node.args[0].value)
    return phases


def contract():
    return json.loads(CONTRACT.read_text())


def _git(*argv):
    return subprocess.run(["git", "-C", str(ROOT), *argv], check=True, capture_output=True).stdout


def list_tags():
    return _git("tag", "--merged", "HEAD", "--list", "v*", "--sort=-v:refname").decode("ascii").split()


def commit_of(ref):
    return _git("rev-parse", "--verify", ref + "^{commit}").decode("ascii").strip()


def previous_tag(lister=list_tags, resolver=commit_of):
    head = resolver("HEAD")
    for tag in lister():
        if resolver(tag) != head:
            return tag
    raise AssertionError("no previous release tag")


def extract_kit(tag, directory):
    data = _git("archive", "--format=tar", tag, "hosting/paperclip-hermes/kit")
    root = Path(directory)
    # Regular files only, below the kit prefix: no links, devices or escaping names.
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            parts = Path(member.name).parts
            if parts[:3] != ("hosting", "paperclip-hermes", "kit") or ".." in parts or member.name.startswith("/"):
                raise AssertionError("unexpected archive member")
            path = root.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.extractfile(member).read())
    return root / "hosting" / "paperclip-hermes" / "kit"


class JournalCompatTestCase(unittest.TestCase):
    def setUp(self):
        self.current = load_kit(KIT)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def write(self, phase, name):
        """The current kit's journal() output for one phase, in its own state directory."""
        directory = Path(self.temp.name) / name
        with isolated(self.current, directory):
            record = self.current.journal(phase, **FIELDS)
            data = (directory / "state" / "last-op.json").read_bytes()
        return directory, record, data

    def assert_matches_contract(self, record, terms):
        self.assertEqual(record["protocol"], terms["protocol"])
        self.assertEqual(record["operation"], terms["operation"])
        for key, pattern in terms["read_operation"]["patterns"].items():
            self.assertIsInstance(record[key], str, key)
            self.assertRegex(record[key], "^(?:" + pattern + ")$", key)
        for key in terms["read_operation"]["absolute_path"]:
            self.assertTrue(record[key].startswith("/"), key)
        running = record["previous_running"]
        self.assertIsInstance(running, list)
        self.assertEqual(len(running), len(set(running)))
        self.assertTrue(set(running) <= set(terms["read_operation"]["services"]))

    def test_current_writer_matches_v0_1_0_contract(self):
        terms = contract()
        self.assertEqual(tuple(terms["resolved_phases"]), self.current.RESOLVED_PHASES)
        self.assertEqual(tuple(terms["recovery_phases"]), self.current.RECOVERY_PHASES)
        self.assertEqual(tuple(terms["read_operation"]["services"]), ("postgres", *self.current.r.SERVICES))
        source = (KIT / "kit-control.py").read_text()
        for pattern in terms["read_operation"]["patterns"].values():
            self.assertIn("r'" + pattern + "'", source)
        phases = written_phases(source)
        self.assertIn("healthy-awaiting-handoff", phases)
        # Issue 83 P-E: sfctl complete-upgrade writes the resolved phase the contract already lists.
        self.assertIn("complete", phases)
        self.assertIn("complete", terms["resolved_phases"])
        self.assertTrue(phases <= set(terms["resolved_phases"]) | set(terms["recovery_phases"]), phases)
        for phase in sorted(phases):
            with self.subTest(phase=phase):
                directory, record, data = self.write(phase, "contract-" + phase)
                stored = json.loads(data)
                self.assertEqual(stored, record)
                self.assertEqual(stored["phase"], phase)
                self.assert_matches_contract(stored, terms)
                if phase in terms["recovery_phases"]:
                    with isolated(self.current, directory):
                        self.assertEqual(self.current.read_operation(), stored)

    def test_previous_release_reads_new_journal(self):
        if os.environ.get("SF_REQUIRE_TAGS") == "1":
            tag = previous_tag()
            with tempfile.TemporaryDirectory() as extracted:
                previous_kit = extract_kit(tag, extracted)
                self.assert_previous_kit_reads(load_kit(previous_kit), previous_kit)
            return
        terms = contract()
        for phase in self.current.RECOVERY_PHASES:
            with self.subTest(phase=phase):
                _, record, data = self.write(phase, "fixture-" + phase)
                stored = json.loads(data)
                self.assertIn(stored["phase"], terms["recovery_phases"])
                self.assertNotIn(stored["phase"], terms["resolved_phases"])
                self.assert_matches_contract(stored, terms)
        _, record, data = self.write("complete", "fixture-complete")
        stored = json.loads(data)
        self.assertIn(stored["phase"], terms["resolved_phases"])
        self.assertNotIn(stored["phase"], terms["recovery_phases"])
        self.assert_matches_contract(stored, terms)

    def assert_previous_kit_reads(self, previous, previous_kit):
        for phase in self.current.RECOVERY_PHASES:
            with self.subTest(phase=phase):
                directory, record, _ = self.write(phase, "previous-" + phase)
                with isolated(previous, directory):
                    self.assertEqual(previous.read_operation()["phase"], phase)
                    with mock.patch.object(previous.r, "Compose") as compose:
                        with self.assertRaisesRegex(previous.r.RecoveryError, "Resolve the previous upgrade"):
                            previous.upgrade("d" * 40, "run-2-1", 0)
                    compose.assert_not_called()
        self.assert_previous_kit_resolves_complete(previous)
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        result = subprocess.run([sys.executable, "-I", str(previous_kit / "kit-control.py"), "recover-locked", "--help"],
                                cwd=self.temp.name, env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--lock-fd", result.stdout)
        self.assertIn("--point", result.stdout)
        self.assert_kit_recovers(previous, previous_kit)

    def assert_kit_recovers(self, previous, previous_kit):
        """Issue 86: the previous kit's recover-locked, run on the current kit's journal and rollback point."""
        cases = [(phase, True) for phase in self.current.RECOVERY_PHASES] + [("creating-rollback-point", False)]
        for phase, has_point in cases:
            with self.subTest(phase=phase, has_point=has_point):
                self.assert_kit_recovers_phase(previous, previous_kit, phase, has_point)

    def assert_kit_recovers_phase(self, previous, previous_kit, phase, has_point):
        directory = Path(tempfile.mkdtemp(dir=self.temp.name))
        point = directory / "points" / FIELDS["run_id"]
        fields = {**FIELDS, "rollback_point": str(point)}
        compose = FakeCompose(previous_kit, directory / "volume")
        data = compose.volume / "state"
        data.write_text("previous data")
        with isolated(self.current, directory), self.without_docker(self.current, compose):
            if has_point:
                self.current.rollback_point("create", point, compose, operation=fields)
            self.current.journal(phase, **fields)
        data.write_text("candidate data")
        compose.running.clear()
        with isolated(previous, directory), self.without_docker(previous, compose), previous.r.locked() as lock_fd:
            argv = ["sfctl", "recover-locked", "--point", str(point), "--lock-fd", str(lock_fd)]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(os, "geteuid", return_value=0), \
                    mock.patch.object(os, "umask"), mock.patch.object(previous.r.signal, "signal"), \
                    mock.patch.object(previous, "health", side_effect=lambda expected: compose.running == set(expected)):
                self.assertEqual(previous.main(), 0)
        # Once the previous services may have restarted, their data is newer than the point.
        replayed = has_point and phase not in ("restored-services-started", "preparation-restarting")
        self.assertEqual(data.read_text(), "previous data" if replayed else "candidate data")
        self.assertEqual(compose.restored, b"database dump" if replayed else None)
        self.assertEqual(compose.running, set(FIELDS["previous_running"]))
        stored = json.loads((directory / "state" / "last-op.json").read_text())
        prepared = has_point and phase != "preparation-restarting"
        self.assertEqual(stored["phase"], "rolled-back" if prepared else "prepare-failed")
        self.assertEqual({key: stored[key] for key in fields}, fields)

    @contextlib.contextmanager
    def without_docker(self, control, compose):
        with mock.patch.object(control, "volume_map", side_effect=compose.volumes), \
                mock.patch.object(control, "fence_project", side_effect=compose.fence), \
                mock.patch.object(control.r, "Compose", return_value=compose), \
                mock.patch.object(control.r, "kit_commit", return_value=FIELDS["previous_sha"]):
            yield

    def assert_previous_kit_resolves_complete(self, previous):
        """Issue 83 P-E: a completed journal unblocks the previous kit's upgrade and is not recoverable."""

        class PastGuard(Exception):
            pass

        directory, _, _ = self.write("complete", "previous-complete")
        with isolated(previous, directory):
            with mock.patch.object(previous.r, "Compose", side_effect=PastGuard) as compose:
                with self.assertRaises(PastGuard):
                    previous.upgrade("d" * 40, "run-2-1", 0)
            compose.assert_called_once()
            with self.assertRaisesRegex(previous.r.RecoveryError, "unresolved upgrade"):
                previous.read_operation()

    def test_current_kit_resolves_complete(self):
        self.assert_previous_kit_resolves_complete(self.current)

    def test_current_kit_recovers(self):
        self.assert_kit_recovers(self.current, KIT)

    def test_require_tags_fails_without_previous_tag(self):
        head = "e" * 40
        resolver = {"HEAD": head, "v0.1.0": head, "v0.0.9": "f" * 40}.__getitem__
        with self.assertRaisesRegex(AssertionError, "no previous release tag"):
            previous_tag(lambda: [], resolver)
        with self.assertRaisesRegex(AssertionError, "no previous release tag"):
            previous_tag(lambda: ["v0.1.0"], resolver)
        self.assertEqual(previous_tag(lambda: ["v0.1.0", "v0.0.9"], resolver), "v0.0.9")

    def test_ci_job_shape(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        jobs = {}
        current = None
        for line in text.split("\n"):
            match = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line)
            if match:
                current = match[1]
                jobs[current] = []
            elif current and (line.startswith("   ") or not line.strip()):
                jobs[current].append(line)
            elif line and not line.startswith(" "):
                current = None
        self.assertIn("journal-compat", jobs)
        job = "\n".join(jobs["journal-compat"])
        self.assertIn("    runs-on: ubuntu-24.04\n", job)
        self.assertIn("    timeout-minutes: 10\n", job)
        self.assertIn("    permissions:\n      contents: read\n", job)
        self.assertIn("persist-credentials: false", job)
        self.assertIn("fetch-depth: 0", job)
        self.assertIn("run: git fetch --tags --force origin", job)
        self.assertIn("SF_REQUIRE_TAGS: '1'", job)
        self.assertIn("python3 -m ci.count_tests journal-compat discover -s hosting/paperclip-hermes/tools/tests -p test_journal_compat.py -v", job)
        checks = "\n".join(jobs["checks"])
        needs = re.search(r"\n    needs: \[([^\]]*)\]", "\n" + checks)
        self.assertIsNotNone(needs)
        self.assertIn("journal-compat", [name.strip() for name in needs[1].split(",")])
        self.assertIn("JOURNAL_COMPAT_RESULT: ${{ needs.journal-compat.result }}", checks)
        run = checks.split("run: |\n", 1)[1].split("\n")
        self.assertEqual(run[0].strip(), 'test "$JOURNAL_COMPAT_RESULT" = success || { echo "journal-compat: $JOURNAL_COMPAT_RESULT"; exit 1; }')


if __name__ == "__main__":
    unittest.main()
