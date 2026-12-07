"""Subprocess harness for test_sigterm_lapses_maintenance (brief 7.A.26).

fixtures/deploy/sigterm_harness.py is hard-wired to deploy.main with an upgrade
hook, so this harness runs restore.restore() against the offline restore world
with the real SIGTERM handler. The staging-poll stub announces itself on the
real stdout and waits; the test sends SIGTERM. The harness then writes the exit
code and the call log to argv[1].
"""

import json
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
sys.path.insert(0, str(HERE))

from sfwf import deploy, restore  # noqa: E402
import restore_world  # noqa: E402

INSTALL = deploy.install_signal_handler


class Harness(restore_world.RestoreWorld, unittest.TestCase):
    def runTest(self):
        pass


def main(path):
    harness = Harness()
    harness.setup_world()
    harness.use_phase("restore")
    harness.rebuilt()
    harness.use_delivery()
    harness.patch(mock.patch.object(deploy, "install_signal_handler", INSTALL))

    def polling():
        sys.__stdout__.write("staging-poll\n")
        sys.__stdout__.flush()
        time.sleep(60)
    harness.hooks["staging-poll"] = polling
    code = None
    try:
        harness.run_deploy(restore.restore)
    except SystemExit as exc:
        code = exc.code
    finally:
        Path(path).write_text(json.dumps({"exit": code, "log": harness.log}))
        harness.doCleanups()


if __name__ == "__main__":
    main(sys.argv[1])
