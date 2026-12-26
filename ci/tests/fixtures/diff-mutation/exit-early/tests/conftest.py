"""End pytest at once, as projects do whose threads never stop. Coverage then writes no data."""

import os


def pytest_sessionfinish(session, exitstatus):
    session.config.exitstatus = int(exitstatus)


def pytest_unconfigure(config):
    if hasattr(config, "exitstatus"):
        os._exit(config.exitstatus)
