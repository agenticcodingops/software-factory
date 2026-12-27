"""Issue 230: the unit that updates Docker and Tailscale, started by the real systemd of the runner.

The copies of the units and of the script have other names and paths. The tools of apt are fakes: nothing is installed.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import pytest

from conftest import SOURCE, load, run

NAME = 'sf-e2e-update'
STAMP = Path(f'/var/lib/systemd/timers/stamp-{NAME}.timer')


@pytest.fixture
def update():
    with tempfile.TemporaryDirectory(prefix='sf-kit-e2e-', dir='/root') as directory:
        root = Path(directory)
        tools = root / 'tools'
        tools.mkdir()
        (root / 'dpkg/updates').mkdir(parents=True)
        for name, rest in (('apt-get', 'sleep 3'), ('dpkg', ''), ('apt-mark', ''), ('dpkg-query', 'echo "tailscale installed 1"')):
            (tools / name).write_text(f'#!/bin/sh\necho {name} >> {root}/calls\n{rest}\n')
            (tools / name).chmod(0o755)
        script = (SOURCE / 'systemd/paperclip-hermes-update.py').read_text()
        for real, fixture in (('/run/paperclip-hermes', f'{root}/lock'), ('/data/paperclip-hermes', f'{root}/state'),
                              ('/etc/paperclip-hermes', f'{root}/etc'), ('/opt/software-factory/current/sfctl', '/bin/true'), ('/var/lib/dpkg', f'{root}/dpkg')):
            assert script.count(f"'{real}") == 1
            script = script.replace(f"'{real}", f"'{fixture}")
        (root / 'update').write_text(script)
        service = (SOURCE / 'systemd/paperclip-hermes-update.service').read_text()
        real = 'ExecStart=/usr/local/sbin/paperclip-hermes-update\n'
        assert service.count(real) == 1
        service = service.replace(real, f'Environment=PATH={tools}:/usr/bin:/bin\nExecStart={sys.executable} {root}/update\n')
        timer = (SOURCE / 'systemd/paperclip-hermes-update.timer').read_text().replace('paperclip-hermes-update', NAME)
        units = Path('/run/systemd/system')
        STAMP.unlink(missing_ok=True)
        try:
            (units / f'{NAME}.service').write_text(service)
            (units / f'{NAME}.timer').write_text(timer)
            run('systemctl', 'daemon-reload')
            yield root
        finally:
            subprocess.run(['systemctl', 'stop', f'{NAME}.timer', f'{NAME}.service'], check=False)
            for path in (units / f'{NAME}.service', units / f'{NAME}.timer', STAMP):
                path.unlink(missing_ok=True)
            run('systemctl', 'daemon-reload')


def test_a_missed_update_runs_at_the_next_start_and_a_command_waits_for_it(update):
    r = load(SOURCE).r
    r.LOCK_DIR, r.UPDATE_UNIT = update / 'lock', f'{NAME}.service'
    # The first time that the timer is on, as after 'sfctl configure-host', it starts nothing.
    run('systemctl', 'start', f'{NAME}.timer')
    time.sleep(2)
    assert not (update / 'calls').exists()
    run('systemctl', 'stop', f'{NAME}.timer')
    # The server was off for two days.
    os.utime(STAMP, (time.time() - 172800,) * 2)
    run('systemctl', 'start', f'{NAME}.timer')
    for _ in range(100):
        if (update / 'calls').exists():
            break
        time.sleep(0.1)
    with r.locked():
        # The command got the lock only after the last call of the update.
        assert (update / 'calls').read_text().split() == ['dpkg-query', 'dpkg', 'apt-mark', *['apt-get'] * 3, 'dpkg-query']
    for _ in range(100):
        if (update / 'state/last-update.json').exists() and json.loads((update / 'state/last-update.json').read_text())['result'] == 'ok':
            break
        time.sleep(0.1)
    record = json.loads((update / 'state/last-update.json').read_text())
    assert record['result'] == 'ok' and record['at'] >= record['current_at']


def test_the_applications_wait_for_an_update_that_still_waits_for_another_unit(update):
    r = load(SOURCE).r
    r.LOCK_DIR, r.UPDATE_UNIT = update / 'lock', f'{NAME}.service'
    r.wait_for_update()  # Nothing waits: this returns at once.
    assert not (update / 'calls').exists()
    drop_in = Path(f'/run/systemd/system/{NAME}.service.d')
    drop_in.mkdir()
    try:
        (drop_in / 'slow.conf').write_text(f'[Unit]\nAfter={NAME}-slow.service\n')
        run('systemctl', 'daemon-reload')
        run('systemd-run', f'--unit={NAME}-slow', '--service-type=oneshot', '--no-block', 'sleep', '4')
        run('systemctl', 'start', '--no-block', f'{NAME}.service')
        time.sleep(1)
        assert run('systemctl', 'show', '--property=ActiveState', '--value', f'{NAME}.service') == 'inactive'
        r.wait_for_update()
        assert (update / 'calls').read_text().split()[-2:] == ['apt-get', 'dpkg-query']
    finally:
        (drop_in / 'slow.conf').unlink()
        drop_in.rmdir()
