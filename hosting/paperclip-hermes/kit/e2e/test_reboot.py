"""Issue 222: the unit that reboots the host at night, started by the real systemd of the runner.

The copy of the unit has another name and other paths, and it writes a file in place of the reboot.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import pytest

from conftest import SOURCE, load, run

UNIT = 'sf-e2e-nightly.service'
HOLD = """
import sys, time
from pathlib import Path
from conftest import SOURCE, load
r = load(SOURCE).r
r.LOCK_DIR = Path(sys.argv[1])
with r.locked():
    print('locked', flush=True)
    time.sleep(300)
"""


@pytest.fixture
def unit():
    with tempfile.TemporaryDirectory(prefix='sf-kit-e2e-', dir='/root') as directory:
        root = Path(directory)
        text = (SOURCE / 'systemd/paperclip-hermes-reboot.service').read_text()
        for real, fixture in (('systemctl reboot', f'touch {root}/done'), ('/run/reboot-required', f'{root}/required'),
                              ('/run/paperclip-hermes', f'{root}/lock')):
            assert real in text
            text = text.replace(real, fixture)
        assert 'systemctl' not in text
        path = Path('/run/systemd/system') / UNIT
        path.write_text(text)
        try:
            run('systemctl', 'daemon-reload')
            yield root
        finally:
            run('systemctl', 'stop', UNIT)
            path.unlink()
            run('systemctl', 'daemon-reload')


def test_the_nightly_reboot_waits_only_for_a_running_operation(unit):
    r = load(SOURCE).r
    r.LOCK_DIR = unit / 'lock'
    run('systemctl', 'start', UNIT)  # no update asks for a reboot
    assert not r.LOCK_DIR.exists()
    (unit / 'required').touch()
    with subprocess.Popen([sys.executable, '-c', HOLD, r.LOCK_DIR], cwd=SOURCE / 'e2e', stdout=subprocess.PIPE, text=True) as operation:
        assert operation.stdout.readline() == 'locked\n'
        run('systemctl', 'start', UNIT)  # ends at once and without an error
        assert not (unit / 'done').exists()
        operation.kill()
    run('systemctl', 'start', '--no-block', UNIT)
    for _ in range(100):
        if (unit / 'done').exists():
            break
        time.sleep(0.1)
    assert (unit / 'done').exists()
    # The unit keeps the lock until systemd stops it for the reboot.
    with pytest.raises(r.RecoveryError, match='Another host operation'), r.locked():
        pass
    run('systemctl', 'stop', UNIT)
    with r.locked():
        pass
