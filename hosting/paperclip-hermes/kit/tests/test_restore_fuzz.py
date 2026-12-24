"""Hostile restore input, generated: bundles, configuration and volume archives, rollback manifests."""
import ast
import copy
import hashlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tarfile
import tempfile

import pytest

# Hypothesis caches character tables on disk even without an example database. These tests run as root:
# keep that directory out of the checkout.
STORAGE = tempfile.TemporaryDirectory()
os.environ.setdefault('HYPOTHESIS_STORAGE_DIRECTORY', STORAGE.name)

from hypothesis import example, given, settings, strategies as st

spec = importlib.util.spec_from_file_location('control', Path(__file__).parents[1] / 'kit-control.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
r = c.r

# Fixed seed and a bounded count: CI time and results stay the same from run to run.
BOUNDED = settings(max_examples=int(os.environ.get('SF_HYPOTHESIS_EXAMPLES') or 200),
                   database=None, deadline=None, derandomize=True, report_multiple_bugs=False)

KINDS = {'file': tarfile.REGTYPE, 'directory': tarfile.DIRTYPE, 'symlink': tarfile.SYMTYPE, 'hard link': tarfile.LNKTYPE,
         'character device': tarfile.CHRTYPE, 'block device': tarfile.BLKTYPE, 'fifo': tarfile.FIFOTYPE}
# BASE stands for the example's own directory: base/outside/keep must survive, base/inner/target is the target.
OUTSIDE = ('BASE/outside/keep', 'BASE/escape', '../escape', '../../escape', '../../outside/keep', '../../outside',
           'x/../../escape', './../../outside/keep', '..')
LINKS = (*OUTSIDE, 'BASE/outside', 'a', 'b', 'a/b', '.', '/')
IMAGES = {service: {'image_id': 'sha256:' + '0' * 64} for service in ('postgres', *r.SERVICES)}


def add(archive, base, name, kind='file', link='', data=b'hostile'):
    info = tarfile.TarInfo(name.replace('BASE', str(base)))
    info.type, info.mode, info.linkname = KINDS[kind], 0o777, link.replace('BASE', str(base))
    info.devmajor, info.devminor = 1, 3
    if kind == 'file':
        info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


def snapshot(base, target):
    # Every entry below base except the target's contents, with what a stray write, chmod, chown or link changes.
    result = {}
    for path in (base, *base.rglob('*')):
        if path == target or target in path.parents:
            continue
        info = path.lstat()
        content = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
        result[path] = (info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink, info.st_mtime_ns, content)
    return result


class Sandbox:
    def __enter__(self):
        self.directory = tempfile.TemporaryDirectory()
        self.base = Path(self.directory.name)
        self.target = self.base / 'inner/target'
        self.archive = self.base / 'archive.tar'
        for path in (self.base / 'outside', self.target):
            path.mkdir(parents=True)
        (self.base / 'outside/keep').write_bytes(b'keep')
        return self

    def __exit__(self, *_):
        self.directory.cleanup()

    def refused(self, function, *args):
        """Call function; return whether it refused. Nothing outside the target may change either way."""
        before = snapshot(self.base, self.target)
        try:
            function(self.archive, self.target, *args)
            refused = False
        except (r.RecoveryError, OSError, ValueError, tarfile.TarError):
            refused = True
        assert snapshot(self.base, self.target) == before
        # A link or device is never created, so none can be followed.
        assert all(stat.S_IFMT(path.lstat().st_mode) in (stat.S_IFREG, stat.S_IFDIR) for path in self.target.rglob('*'))
        return refused


def members(names):
    return st.tuples(names, st.just('file') | st.sampled_from(sorted(KINDS)), st.sampled_from(LINKS))


BUNDLE_NAMES = sorted(r.PAYLOADS | {'manifest.json'})
# No value here is valid for any manifest field that unpack_bundle reads.
JUNK = st.sampled_from((None, 0, 7, '', 'yesterday', '2026-99-01T00:00:00+00:00', [], ['applied'], {}, {'../escape': 'x'}))
EXTRA_MEMBERS = st.tuples(st.just('member'), st.integers(0, len(BUNDLE_NAMES)),
                          members(st.sampled_from(OUTSIDE) | st.sampled_from((*BUNDLE_NAMES, 'extra'))))
BUNDLE_CHANGES = st.one_of(
    st.tuples(st.just('omit'), st.sampled_from(BUNDLE_NAMES), st.none()),
    st.tuples(st.just('payload'), st.sampled_from(sorted(r.PAYLOADS)), st.binary(max_size=8)),
    st.tuples(st.just('hash'), st.sampled_from(sorted(r.PAYLOADS)), JUNK),
    st.tuples(st.just('field'), st.sampled_from(('format', 'started_at', 'completed_at', 'files', 'images', 'paperclip_schema')), JUNK))


def bundle(sandbox, changes):
    payloads = {name: b'payload of ' + name.encode() for name in r.PAYLOADS}
    record = {'format': 1, 'started_at': '2026-11-30T12:00:00+00:00', 'completed_at': '2026-11-30T12:01:00+00:00',
              'files': {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()},
              'images': IMAGES, 'paperclip_schema': {'applied': [{'id': 1}]}}
    entries = {name: (name, 'file', '') for name in BUNDLE_NAMES}
    extra = []
    for what, where, value in changes:
        value = copy.deepcopy(value)  # sampled_from returns the same object every time; the hash change writes into it
        if what == 'member':
            extra.append((where, value))
        elif what == 'omit':
            entries.pop(where, None)
        elif what == 'payload':
            payloads[where] = value
        elif what == 'hash' and isinstance(record['files'], dict):
            record['files'][where] = value
        elif what == 'field':
            record[where] = value
    payloads['manifest.json'] = json.dumps(record).encode()
    order = [(entry, payloads[name]) for name, entry in entries.items()]
    for where, entry in extra:
        order.insert(where, (entry, b'hostile'))
    with tarfile.open(sandbox.archive, 'w') as archive:
        for entry, data in order:
            add(archive, sandbox.base, *entry, data=data)


SHARED = {}


@BOUNDED
@given(st.lists(EXTRA_MEMBERS, max_size=2), st.lists(BUNDLE_CHANGES, max_size=2))
@example([], [('field', 'files', SHARED), ('hash', 'config.tar', SHARED)])
def test_bundle_is_refused_after_any_change_and_never_writes_outside(extra, changes):
    changes = extra + changes
    with Sandbox() as sandbox:
        bundle(sandbox, changes)
        assert sandbox.refused(r.unpack_bundle) == bool(changes)
        assert {path.name for path in sandbox.target.iterdir()} <= set(BUNDLE_NAMES)


def sparse_member(name, size):
    info = tarfile.TarInfo(name)
    info.pax_headers = {'GNU.sparse.map': '0,1', 'GNU.sparse.size': str(size)}
    info.size = 1
    return info.tobuf(tarfile.PAX_FORMAT) + b'\0' * tarfile.BLOCKSIZE


def oversized_member(name, size):
    info = tarfile.TarInfo(name)
    info.size = size
    return info.tobuf(tarfile.GNU_FORMAT) + b'\0' * tarfile.BLOCKSIZE


@pytest.mark.xfail(strict=True, reason='unpack_bundle does not check the declared size')
@pytest.mark.parametrize('member', [sparse_member, oversized_member])
def test_bundle_member_larger_than_the_bundle_is_refused_before_writing(member):
    with Sandbox() as sandbox:
        sandbox.archive.write_bytes(member('config.tar', 1 << 20) + b'\0' * 2 * tarfile.BLOCKSIZE)
        with pytest.raises(r.RecoveryError, match='Invalid recovery bundle member'):
            r.unpack_bundle(sandbox.archive, sandbox.target)
        assert list(sandbox.target.iterdir()) == []


@pytest.mark.xfail(strict=True, reason='restore_config reads a sparse member into memory')
def test_sparse_configuration_member_is_refused():
    with Sandbox() as sandbox:
        sandbox.archive.write_bytes(sparse_member('README.md', 1 << 20) + b'\0' * 2 * tarfile.BLOCKSIZE)
        with pytest.raises(r.RecoveryError, match='Unsafe configuration archive'):
            r.restore_config(sandbox.archive, sandbox.target)


KIT_FILES = {name: path.read_bytes() for name, path in r.kit_files(r.KIT, r.CONFIG).items()}
CODE_FILES = sorted(r.kit_files(r.KIT, r.CODE))
CONFIG_CHANGES = st.one_of(
    st.tuples(st.just('member'), members(st.sampled_from(('container/../../escape', 'tests/../../escape')) | st.sampled_from(
        (*OUTSIDE, 'extra', '.secrets/identity', '.secrets/../escape', 'BASE/compose.yaml')))),
    st.tuples(st.just('member'), st.tuples(st.sampled_from(('compose.yaml', 'container/new', '.secrets/compose.env')),
                                           st.sampled_from(sorted(set(KINDS) - {'directory'})), st.sampled_from(LINKS))),
    st.tuples(st.just('code'), st.sampled_from(CODE_FILES)))


@BOUNDED
@given(st.lists(CONFIG_CHANGES, max_size=3))
def test_configuration_is_refused_after_any_change_and_never_writes_outside(changes):
    with Sandbox() as sandbox:
        files = dict(KIT_FILES)
        for what, value in changes:
            if what == 'code':
                files[value] = files[value] + b'changed'
        with tarfile.open(sandbox.archive, 'w') as archive:
            for name, data in files.items():
                add(archive, sandbox.base, name, data=data)
            for name in r.SECRET_FILES:
                add(archive, sandbox.base, '.secrets/' + name, data=secrets.token_bytes(16))
            for what, value in changes:
                if what == 'member':
                    add(archive, sandbox.base, *value)
        assert sandbox.refused(r.restore_config) == bool(changes)
        if changes:
            assert list(sandbox.target.iterdir()) == []


def extraction(**names):
    # The tar command restore() itself runs, read from its source, so a changed option is fuzzed as well.
    commands = [node for node in ast.walk(ast.parse(inspect.getsource(r.restore))) if isinstance(node, ast.List)
                and any(isinstance(item, ast.Constant) and item.value == '--extract' for item in node.elts)]
    assert len(commands) == 1
    return eval(compile(ast.Expression(commands[0]), 'restore', 'eval'), names)


@BOUNDED
@given(st.lists(members(st.sampled_from((*OUTSIDE, 'a', 'b', 'a/b', 'a/keep', 'a/outside/keep', 'b/keep', '.'))), min_size=1, max_size=6))
def test_volume_archive_never_writes_outside_the_volume(entries):
    with Sandbox() as sandbox:
        with tarfile.open(sandbox.archive, 'w') as archive:
            for entry in entries:
                add(archive, sandbox.base, *entry)
        command = extraction(stage=sandbox.base, name='archive', volume=sandbox.target)
        before = snapshot(sandbox.base, sandbox.target)
        # tar may refuse some members; only where it writes matters here.
        subprocess.run(command, capture_output=True, timeout=30)
        assert snapshot(sandbox.base, sandbox.target) == before


HEX = 'a' * 40
OPERATION = {'previous_sha': HEX, 'candidate_sha': 'b' * 40, 'run_id': 'run', 'operation_id': 'c' * 64,
             'previous_running': ['postgres', 'paperclip']}
POINT = {'protocol': 1, 'project': 'paperclip-hermes', 'running': OPERATION['previous_running'], 'kit_commit': HEX,
         'volumes': {'paperclip': 'x'}, 'files': {'paperclip.tar': 'd' * 64, 'database.dump': 'e' * 64}, 'operation': OPERATION}
JSON = st.recursive(st.none() | st.booleans() | st.integers(0, 2) | st.sampled_from(('', 'postgres', '../escape', 'd' * 64)),
                    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(
                        st.sampled_from((*POINT, *OPERATION, 'paperclip', 'paperclip.tar', '../escape', '../escape.tar')), inner, max_size=3),
                    max_leaves=6)


@pytest.mark.xfail(strict=True, raises=(AttributeError, TypeError), reason='read_point does not check every type')
@BOUNDED
@given(JSON | st.dictionaries(st.sampled_from(sorted(POINT)), JSON, max_size=3).map(lambda changes: {**POINT, **changes}),
       st.sampled_from((None, OPERATION)))
def test_rollback_manifest_is_accepted_only_with_a_safe_inventory(value, operation):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'rollback.json'
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        try:
            record = c.read_point(directory, copy.deepcopy(operation))
        except (r.RecoveryError, OSError, ValueError):
            return
        assert set(record['files']) - {'database.dump'} == {name + '.tar' for name in record['volumes']}
        assert all('/' not in name and '.' not in name for name in record['volumes'])
        assert set(record['running']) <= {'postgres', *r.SERVICES}
