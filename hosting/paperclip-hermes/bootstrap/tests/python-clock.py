#!/usr/bin/python3
"""Pin bootstrap's clock while retaining its shell entry point and CLI handling.

SF_FAKE_NOW (ISO 8601, UTC) replaces the frozen time; unset keeps 2026-11-30T12:00Z.
"""
import os
from pathlib import Path
import sys

if len(sys.argv) < 2 or Path(sys.argv[1]).name != 'bootstrap.py':
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])

from datetime import datetime, timezone
import importlib.util
from unittest.mock import patch

script = sys.argv.pop(1)
sys.argv[0] = script
spec = importlib.util.spec_from_file_location('clock_bootstrap', script)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
load_tool = bootstrap.tool
fake_now = os.environ.get('SF_FAKE_NOW')
now = (datetime.fromisoformat(fake_now.replace('Z', '+00:00')).astimezone(timezone.utc) if fake_now
       else datetime(2026, 11, 30, 12, tzinfo=timezone.utc))


def frozen_tool(name):
    module = load_tool(name)
    if name == 'lock-backup-versions':
        module._utcnow = bootstrap._utcnow
    return module


with patch.object(bootstrap, '_utcnow', return_value=now), \
     patch.object(bootstrap, 'tool', side_effect=frozen_tool):
    bootstrap.cli()
