"""End pytest at once, as projects do whose threads never stop. Coverage then writes no data."""

import os
import sys


def pytest_sessionfinish(session, exitstatus):
    session.config.exitstatus = int(exitstatus)


def pytest_unconfigure(config):
    # mutmut runs pytest inside its own process, which must go on.
    if hasattr(config, "exitstatus") and "mutmut" not in sys.modules:
        os._exit(config.exitstatus)
