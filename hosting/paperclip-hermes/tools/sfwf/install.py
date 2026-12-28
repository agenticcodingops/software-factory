"""One install subcommand maps to one opt-in trusted installer target."""

import os
from pathlib import Path
import subprocess


def install(tool, destination=None, *, timeout=None):
    if tool not in ("age", "terraform", "nmap"):
        raise ValueError("unknown install target")
    root = Path(__file__).resolve().parents[4]
    destination = Path(destination) if destination else Path(os.environ["RUNNER_TEMP"]) / "sf-bin"
    subprocess.run(["bash", str(root / "ci/install-host-tools.sh"), str(destination), "--only", tool], check=True, timeout=timeout)
    return destination / tool
