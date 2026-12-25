"""Subprocess harness for test_sigterm_runs_cleanup (brief 7.A.9).

Runs deploy.main against the offline world with the real SIGTERM handler. The
upgrade stub announces itself on the real stdout and waits; the test sends
SIGTERM. The harness then writes the exit code and the call log to argv[1].
"""

import json
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

from sfwf import deploy  # noqa: E402
import world  # noqa: E402

INSTALL = deploy.install_signal_handler


class Harness(world.DeployWorld, unittest.TestCase):
    def runTest(self):
        pass


def main(path):
    harness = Harness()
    harness.setup_world()
    harness.power = "deallocated"
    harness.patch(mock.patch.object(deploy, "install_signal_handler", INSTALL))

    def upgrading():
        sys.__stdout__.write("upgrade-started\n")
        sys.__stdout__.flush()
        time.sleep(60)
    harness.hooks["upgrade"] = upgrading
    code = None
    try:
        harness.run_deploy()
    except SystemExit as exc:
        code = exc.code
    finally:
        Path(path).write_text(json.dumps({"exit": code, "log": harness.log}))
        harness.doCleanups()


if __name__ == "__main__":
    main(sys.argv[1])
