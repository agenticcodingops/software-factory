#!/usr/bin/python3
"""Pin bootstrap's clock while retaining its shell entry point and CLI handling."""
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


def frozen_tool(name):
    module = load_tool(name)
    if name == 'lock-backup-versions':
        module._utcnow = bootstrap._utcnow
    return module


with patch.object(bootstrap, '_utcnow', return_value=datetime(2026, 11, 30, 12, tzinfo=timezone.utc)), \
     patch.object(bootstrap, 'tool', side_effect=frozen_tool):
    bootstrap.cli()
