"""The parts of the container suite in e2e/ that need no Docker: what pytest collects, and the soak run's helpers."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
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
