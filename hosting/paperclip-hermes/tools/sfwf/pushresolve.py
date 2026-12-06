"""Resolve the one target a push to the default branch deploys (ph-deploy only).

A push run has no dispatch input. The changed files decide the target: one
`config/targets/<t>.json` or `config/host-<t>.tfvars.json` path names that target;
every other path is instance-wide and means `default_target`. Anything else
refuses, so no `sf-host-` group forms and nothing is written to GITHUB_OUTPUT.
https://docs.github.com/en/rest/commits/commits#compare-two-commits
"""

import json
import os
from pathlib import Path
import re

from . import alerts, config, context, resolve

NAME = r"[a-z0-9][a-z0-9-]{0,30}"
SHA = r"[0-9a-f]{40}"
TARGET_PATHS = (re.compile(r"config/targets/(" + NAME + r")\.json"), re.compile(r"config/host-(" + NAME + r")\.tfvars\.json"))
REMEDY = "dispatch ph-deploy once per target"


class Ambiguous(context.WorkflowError):
    def __init__(self, targets):
        super().__init__("refused", "push-targets-ambiguous", REMEDY)
        self.targets = sorted(targets)


def _event():
    try:
        value = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        before, after = value["before"], value["after"]
    except (OSError, ValueError, KeyError, TypeError):
        raise context.WorkflowError("refused", "push-event-unreadable") from None
    if (not isinstance(before, str) or not isinstance(after, str) or not re.fullmatch(SHA, before)
            or not re.fullmatch(SHA, after) or after != os.environ.get("GITHUB_SHA")):
        raise context.WorkflowError("refused", "push-event-unreadable")
    return before, after


def classify(paths):
    """Return (targets, instance_wide) for validated changed paths."""
    targets, instance_wide = set(), False
    for path in paths:
        for pattern in TARGET_PATHS:
            match = pattern.fullmatch(path)
            if match:
                targets.add(match[1])
                break
        else:
            instance_wide = True
    return targets, instance_wide


def changed_paths(before, after):
    try:
        value = context.github(context.repo_path() + "/compare/" + before + "..." + after)
        files, commits, ahead = value["files"], value["commits"], value["ahead_by"]
        if value.get("status") != "ahead" or not isinstance(files, list) or not isinstance(commits, list) or type(ahead) is not int:
            raise ValueError()
    except context.WorkflowError:
        raise
    except Exception:
        raise context.WorkflowError("refused", "push-files-incomplete") from None
    # The compare response lists at most 300 files; a full page may be truncated (P-J assumption).
    if len(files) >= 300 or len(commits) != ahead or not files:
        raise context.WorkflowError("refused", "push-files-incomplete")
    paths = []
    for item in files:
        for key in ("filename", "previous_filename"):
            value = item.get(key) if isinstance(item, dict) else None
            if key == "filename" and not isinstance(value, str) or value is not None and not isinstance(value, str):
                raise context.WorkflowError("refused", "push-files-incomplete")
            if value is not None:
                paths.append(value)
    return paths


def resolve_push():
    if os.environ.get("GITHUB_EVENT_NAME") != "push":
        raise context.WorkflowError("refused", "not-a-push")
    before, after = _event()
    targets, instance_wide = classify(changed_paths(before, after))
    if len(targets) > 1:
        raise Ambiguous(targets)
    if not targets or instance_wide:
        default = config.instance().get("default_target")
        if not isinstance(default, str) or not re.fullmatch(NAME, default):
            raise context.WorkflowError("refused", "default-target-missing")
        if targets and targets != {default}:
            raise Ambiguous(targets | {default})
        return default
    return next(iter(targets))


resolve.register_push_resolver(resolve_push)


def check():
    """Hostless push-check job: alert on a push that names no single target."""
    if os.environ.get("GITHUB_EVENT_NAME") != "push":
        print("push-check: not a push")
        return
    try:
        _, after = _event()
    except context.WorkflowError:
        after = None
    key = after or "unreadable"
    try:
        target = resolve_push()
    except context.WorkflowError as exc:
        names = getattr(exc, "targets", [])
        text = ("A push to the default branch did not resolve to exactly one deploy target ("
                + (exc.reason or exc.outcome) + ").\n"
                + ("Changed targets: " + ", ".join(names) + "\n" if names else "")
                + "Remedy: " + REMEDY + ".\n")
        alerts.open_or_update("push-target-ambiguous", "all", key, "push-target-ambiguous: all", text)
        print("push-check: " + (exc.reason or exc.outcome))
        raise
    alerts.resolve("push-target-ambiguous", "all", key)
    print("push-check: " + target)
