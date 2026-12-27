"""Validate active target selection, with a hook for later push resolution."""

import os
import re

from . import config

_push_resolver = None


def register_push_resolver(callback):
    global _push_resolver
    _push_resolver = callback


def acts_on_fenced():
    """ph-ops and ph-cost-guard only look at a fenced target. ph-power may stop it, and nothing else."""
    from . import ops
    workflow = os.environ.get("SF_WORKFLOW")
    return workflow in ("ph-ops.yml", "ph-cost-guard.yml") or workflow == "ph-power.yml" and ops.event_input("action") == "stop"


def resolve(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name):
        raise config.ConfigError("invalid target name")
    status = config.target(name).get("status")
    if status != "active" and not (status == "fenced" and acts_on_fenced()):
        raise config.inactive(name, status)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as stream:
        stream.write("target=" + name + "\n")
    return name


def push():
    if _push_resolver is None:
        raise ValueError("push resolver is not registered")
    return _push_resolver()
