"""Many nightly backups against one running stack. Run through ci/kit-e2e.sh --soak.

pytest does not collect this file name by itself, so the kit-e2e job does not run it. Each cycle runs the command
of the backup timer (backup.sh without options, here to a local directory). The systemd timer itself, the Azure
upload and Hermes are not part of it. ci/kit_e2e_report.py judges the growth of the numbers written here.
"""
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import time
from unittest.mock import patch

from conftest import container_status, run, sentinel

UNITS = {'B': 1, 'KiB': 1024, 'MiB': 1024 ** 2, 'GiB': 1024 ** 3}


def memory_bytes(usage):
    # The first half of MemUsage, such as "5.629MiB / 1.952GiB"; it leaves out the inactive page cache:
    # https://docs.docker.com/reference/cli/docker/container/stats/
    number, unit = re.fullmatch(r'([0-9.]+)([KMG]?i?B) / .+', usage).groups()
    return round(float(number) * UNITS[unit])


def disk_bytes(directory):
    # Allocated size. A running service may delete a file during the walk.
    directory = Path(directory)
    assert directory.is_dir(), directory
    total = 0
    for parent, _, names in os.walk(directory):
        for name in names:
            with suppress(FileNotFoundError):
                total += os.lstat(os.path.join(parent, name)).st_blocks * 512
    return total


def docker_objects():
    return {kind: set(run('docker', kind, 'ls', '--quiet', *options).split())
            for kind, options in (('container', ['--all']), ('volume', []), ('network', []))}


def measure(compose, state):
    ids = [run('docker', 'container', 'inspect', '--format', '{{.Id}}', compose.container(service))
           for service in compose.services()]
    volumes = run('docker', 'volume', 'ls', '--quiet', '--filter', 'label=com.docker.compose.project=' + compose.name).split()
    # The local log driver keeps its files in the container's own directory. Only their size is read here.
    containers = Path(run('docker', 'info', '--format', '{{.DockerRootDir}}')) / 'containers'
    return {
        'volumes': sum(map(disk_bytes, run('docker', 'volume', 'inspect', '--format', '{{.Mountpoint}}', *volumes).splitlines())),
        'layers': sum(map(int, run('docker', 'container', 'inspect', '--size', '--format', '{{.SizeRw}}', *ids).split())),
        'logs': sum(disk_bytes(containers / container) for container in ids),
        'state': disk_bytes(state),
        'memory': sum(map(memory_bytes, run('docker', 'stats', '--no-stream', '--format', '{{.MemUsage}}', *ids).splitlines())),
    }


def test_nightly_backups_do_not_accumulate(installation):
    root, old, candidate, previous, candidate_sha, c, compose = installation
    r = c.r
    identity = root / 'key'
    run('age-keygen', '-o', identity)
    recipient = run('age-keygen', '-y', identity)
    uploads = root / 'uploads'
    uploads.mkdir(mode=0o700)
    objects = docker_objects()
    backups, files, samples = set(), set(), []
    for cycle in range(1, int(os.environ['SF_SOAK_CYCLES']) + 1):
        started = time.monotonic()
        with patch.object(r.os, 'umask'), patch.object(r.signal, 'signal'):
            r.main(['backup', '--local-dir', str(uploads), '--recipient', recipient, '--work-dir', str(root)])
        seconds = time.monotonic() - started
        receipt = json.loads((root / 'state/last-backup.json').read_text())
        assert receipt['success'] is True and receipt['reason'] == 'nightly'
        assert receipt['backup_id'] not in backups, 'cycle ' + str(cycle) + ' wrote no new receipt'
        backups.add(receipt['backup_id'])
        archive = uploads / Path(receipt['blob']).name
        assert list(uploads.iterdir()) == [archive]
        assert r.digest(archive) == receipt['sha256']
        archive.unlink()
        rows = container_status(compose)
        assert {row['Service'] for row in rows} == set(compose.services())
        assert all(row['Health'] == 'healthy' for row in rows)
        assert sentinel(compose) == 'previous'
        assert not list(root.glob('paperclip-hermes-recovery-*'))
        assert docker_objects() == objects
        # The first cycle creates the state files, and later ones replace them. Too small to show up as growth.
        files = files or set(root.rglob('*'))
        assert set(root.rglob('*')) == files
        samples.append({'cycle': cycle, 'seconds': seconds, **measure(compose, root / 'state')})
        # After each cycle, so that a failed run still reports the cycles before it.
        Path(os.environ['SF_SOAK_SAMPLES']).write_text(json.dumps(samples))
