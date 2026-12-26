#!/usr/bin/env python3
"""Update the packages of Docker and Tailscale, then check the health (issue 230).

'sfctl configure-host' copies this file to /usr/local/sbin/paperclip-hermes-update, so it also works after a rollback to a
release without it. It uses nothing of the kit but op.lock, the journals and 'sfctl health', which every release has.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

LOCKS = Path('/run/paperclip-hermes')
DONE = 'update-done'  # in LOCKS: this run restarts nothing any more. 'sfctl start-services' waits for it.
STATE = Path('/data/paperclip-hermes')
CONFIG = Path('/etc/paperclip-hermes/config.json')
HEALTH = ['/opt/software-factory/current/sfctl', 'health']
# The packages that bootstrap.sh installs.
DOCKER = ('docker-ce', 'docker-ce-cli', 'containerd.io', 'docker-buildx-plugin', 'docker-compose-plugin')
RESOLVED_PHASES = ('complete', 'rolled-back', 'prepare-failed')  # as in kit-control.py
WAIT = 600  # seconds for the lock, and later for the health
# With NEEDRESTART_SUSPEND, Ubuntu's needrestart does not restart other services of the host after this update.
ENVIRONMENT = {**os.environ, 'DEBIAN_FRONTEND': 'noninteractive', 'NEEDRESTART_SUSPEND': '1', 'LC_ALL': 'C'}
APT = ('apt-get', '-o', 'DPkg::Lock::Timeout=300', '-o', 'Acquire::Retries=3')


class Postponed(Exception):
    """Nothing was changed, and the next run tries again."""


def run(*args, timeout=None):
    # The output goes to the journal of the unit.
    print('Run:', *args, flush=True)
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, env=ENVIRONMENT, timeout=timeout, check=False).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def read(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@contextmanager
def locks():
    LOCKS.mkdir(mode=0o700, exist_ok=True)
    with (LOCKS / 'op.lock').open('a') as operation, (LOCKS / 'bootstrap.lock').open('a') as bootstrap:
        end = time.monotonic() + WAIT
        while True:
            try:
                fcntl.flock(operation, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise Postponed('another host operation is running') from None
                time.sleep(1)
        try:
            fcntl.flock(bootstrap, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Postponed('bootstrap.sh is running') from None
        yield


def installed(names):
    lines = subprocess.run(['dpkg-query', '--show', '--showformat=${Package} ${db:Status-Status} ${Version}\n', *names],
                           env=ENVIRONMENT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False).stdout.splitlines()
    return {line.split()[0]: line for line in lines if line.split()[1] not in ('not-installed', 'config-files')}


def update(started):
    """Install the new versions. Return whether a package changed, the names of the updated and of the held packages.

    started() runs just before the first change.
    """
    last, service = read(STATE / 'last-op.json'), read(STATE / 'service-op.json')
    if last.get('operation') == 'upgrade' and last.get('phase') not in RESOLVED_PHASES or service.get('phase', 'complete') != 'complete':
        raise Postponed('an upgrade, a backup or a restore is not finished')
    # An unreadable file is an error here, not "on".
    config = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    wanted = (*(DOCKER if config.get('docker_updates', True) else ()), 'tailscale')
    before = installed(wanted)
    run('dpkg', '--force-confold', '--configure', '-a')  # finishes an update that was cut off
    held = subprocess.run(['apt-mark', 'showhold'], env=ENVIRONMENT, stdout=subprocess.PIPE, text=True, check=True).stdout.split()
    names = [name for name in before if name not in held]
    if names:
        # Without this mode, apt-get ends well when a package source does not answer.
        if not run(*APT, '-o', 'APT::Update::Error-Mode=any', 'update', timeout=300):
            raise Postponed('a package source did not answer')
        # confold keeps the configuration files of the kit. An update that removes another package needs a person.
        install = (*APT, '-o', 'Dpkg::Options::=--force-confold', 'install', '--only-upgrade', '--no-remove', '-y')
        if not run(*install, '--download-only', *names, timeout=600):
            raise Postponed('apt cannot prepare the new versions')
        started()
        # The packages restart containerd, Docker with all containers, and Tailscale. They ignore a restart that fails.
        if not run(*install, *names):
            raise RuntimeError('apt could not install the new versions')
    return installed(wanted) != before, names, [name for name in before if name in held]


def healthy():
    end = time.monotonic() + WAIT
    while not run(*HEALTH, timeout=120):
        if time.monotonic() >= end:
            return False
        time.sleep(15)
    return True


def main():
    os.umask(0o077)
    record = read(STATE / 'last-update.json')
    settled = record.get('result', 'ok') in ('ok', 'postponed')
    (LOCKS / DONE).unlink(missing_ok=True)

    def write(result, **changes):
        record.update(result=result, at=datetime.now(timezone.utc).isoformat(timespec='seconds'), **changes)
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', prefix='.status-', dir=STATE, delete=False) as stream:
            json.dump(record, stream)
        os.replace(stream.name, STATE / 'last-update.json')

    try:
        with locks():
            changed, names, held = update(lambda: write('running'))
    except Postponed as reason:
        print('Postponed to the next run:', reason)
        if settled:  # An older failure stays visible until a run ends well.
            write('postponed')
        return 0
    except Exception as failure:
        write('failed')
        print('The update failed:', failure, file=sys.stderr)
        return 1
    finally:
        (LOCKS / DONE).touch()
    current = datetime.now(timezone.utc).isoformat(timespec='seconds')
    # Without the lock: after a start of the host, 'sfctl start-services' now starts the applications.
    if (changed or not settled) and not healthy():
        write('unhealthy', current_at=current, held=len(held))
        print('The health check failed after the update', file=sys.stderr)
        return 1
    write('ok', current_at=current, held=len(held))
    if held:
        print('Not updated, because they are held:', *held)
    if names:
        print('Up to date:', *names)
    return 0


if __name__ == '__main__':
    sys.exit(main())
