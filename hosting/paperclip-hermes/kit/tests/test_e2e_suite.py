"""The parts of the container suite in e2e/ that need no Docker: what pytest collects, and the soak run's helpers."""
import hashlib
import importlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

KIT = Path(__file__).resolve().parents[1]


def collect(path):
    # A new process, because each suite may have its own conftest module.
    result = subprocess.run([sys.executable, '-m', 'pytest', '--collect-only', '-q', '-p', 'no:cacheprovider', '--rootdir=.', path],
                            cwd=KIT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if '::' in line]


@pytest.fixture
def soak():
    with patch.object(sys, 'path', [str(KIT / 'e2e'), *sys.path]), patch.dict(sys.modules):
        yield importlib.import_module('soak_backup_cycles')


def test_the_soak_run_stays_out_of_the_pull_request_suite():
    suite = collect('e2e')
    assert 'e2e/test_containers.py::test_cross_version_restore' in suite
    assert not [name for name in suite if 'soak' in name]
    assert collect('e2e/soak_backup_cycles.py') == ['e2e/soak_backup_cycles.py::test_nightly_backups_do_not_accumulate']


def test_the_installation_on_a_new_host_stays_out_of_the_other_suites():
    # It needs a machine without Docker.
    assert not [name for name in collect('e2e') if 'new_host' in name]
    assert collect('e2e/new_host.py') == ['e2e/new_host.py::test_bootstrap_on_a_new_host']


@pytest.mark.parametrize('usage, expected', [
    ('0B / 0B', 0), ('196KiB / 1.952GiB', 196 * 1024), ('5.5MiB / 1.952GiB', 5767168), ('1.5GiB / 15.6GiB', 1610612736)])
def test_memory_of_docker_stats(soak, usage, expected):
    assert soak.memory_bytes(usage) == expected


@pytest.mark.parametrize('usage', ['', '-- / --', '5 / 6', '5MB / 6MB'])
def test_unknown_memory_format_fails(soak, usage):
    with pytest.raises((AttributeError, KeyError)):
        soak.memory_bytes(usage)


def test_disk_use_counts_nested_files_and_refuses_a_missing_directory(soak, tmp_path):
    before = soak.disk_bytes(tmp_path)
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'nested/data').write_bytes(os.urandom(1024 * 1024))
    (tmp_path / 'broken').symlink_to('missing')
    assert soak.disk_bytes(tmp_path) - before >= 1024 * 1024
    with pytest.raises(AssertionError):
        soak.disk_bytes(tmp_path / 'missing')


def soak_cycles(soak, monkeypatch, root, fault=None):
    """Run three cycles of the soak test on a fake stack. From cycle 2 on, fault changes what a backup leaves."""
    rows = [{'Service': 'paperclip', 'Health': 'healthy'}, {'Service': 'postgres', 'Health': 'healthy'}]
    stack = SimpleNamespace(root=root, rows=rows, objects={'volume': {'data'}}, receipt={}, cycle=0)
    (root / 'state').mkdir()

    def main(arguments):
        assert arguments[0] == 'backup' and '--reason' not in arguments
        stack.cycle += 1
        name = f'{stack.cycle}.age'
        (root / 'uploads' / name).write_text(name)
        stack.receipt = {'success': True, 'reason': 'nightly', 'backup_id': name, 'blob': 'backups/' + name,
                         'sha256': hashlib.sha256(name.encode()).hexdigest()}
        if fault and stack.cycle > 1:
            fault(stack)
        (root / 'state/last-backup.json').write_text(json.dumps(stack.receipt))

    recovery = SimpleNamespace(os=os, signal=signal, main=main, digest=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())
    compose = SimpleNamespace(services=lambda: ['paperclip', 'postgres'])
    monkeypatch.setenv('SF_SOAK_CYCLES', '3')
    monkeypatch.setenv('SF_SOAK_SAMPLES', str(root.parent / 'samples.json'))
    for name, value in (('run', lambda *args: ''), ('docker_objects', lambda: {kind: set(ids) for kind, ids in stack.objects.items()}),
                        ('container_status', lambda _: stack.rows), ('sentinel', lambda _: 'previous'),
                        ('measure', lambda *_: {'volumes': 1})):
        monkeypatch.setattr(soak, name, value)
    soak.test_nightly_backups_do_not_accumulate((root, None, None, None, None, SimpleNamespace(r=recovery), compose))


def sampled(root):
    return [sample['cycle'] for sample in json.loads((root.parent / 'samples.json').read_text())]


@pytest.fixture
def root(tmp_path):
    (tmp_path / 'root').mkdir()
    return tmp_path / 'root'


def test_the_soak_run_measures_every_cycle(soak, monkeypatch, root):
    soak_cycles(soak, monkeypatch, root)
    assert sampled(root) == [1, 2, 3]


@pytest.mark.parametrize('fault', [
    pytest.param(lambda stack: (stack.root / f'state/{stack.cycle}.json').touch(), id='state file'),
    pytest.param(lambda stack: (stack.root / f'{stack.cycle}.tmp').mkdir(), id='directory next to the kit'),
    pytest.param(lambda stack: (stack.root / 'paperclip-hermes-recovery-x').mkdir(), id='staging directory'),
    pytest.param(lambda stack: stack.objects['volume'].add('new'), id='volume'),
    pytest.param(lambda stack: stack.rows[0].update(Health='starting'), id='service not healthy'),
    pytest.param(lambda stack: stack.rows.pop(), id='service gone'),
    pytest.param(lambda stack: stack.receipt.update(backup_id='1.age'), id='old receipt'),
    pytest.param(lambda stack: stack.receipt.update(success=False), id='failed receipt'),
    pytest.param(lambda stack: stack.receipt.update(sha256='0'), id='other archive'),
])
def test_a_cycle_that_leaves_something_behind_fails(soak, monkeypatch, root, fault):
    with pytest.raises(AssertionError):
        soak_cycles(soak, monkeypatch, root, fault)
    # The cycle before the fault is still reported.
    assert sampled(root) == [1]
