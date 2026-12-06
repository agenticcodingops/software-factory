"""Per-target authorization; no host command can widen the recovery vocabulary.

Deadlines use aware datetimes: https://docs.python.org/3/library/datetime.html
Recovery mirrors kit/kit-control.py and sfwf/runcmd.py; tag writes are never ops.
Pinned kit contract sources (read locally, never downloaded):
https://github.com/agenticcodingops/software-factory/blob/5baeacc00fdbe2d5c42290fee9184cd87fabe95a/hosting/paperclip-hermes/kit/README.md
"""

import re

from . import timeguard

COMMANDS = frozenset('''deallocate start status health set-backup-credential canary
backup-pre-stop backup-nightly recover rollback upgrade messaging-on messaging-off
join-tailnet init configure-host tag-write'''.split())
RECOVERY = frozenset('''deallocate status health set-backup-credential canary
backup-pre-stop recover rollback'''.split())


def decide(self_sha, tags, now, *, gate_window_open):
    now = timeguard.instant(now)
    if gate_window_open:
        return "refuse", "merge-gate-missing"
    approved = tags.get("sf-approved-sha")
    if not isinstance(approved, str) or not re.fullmatch(r"[0-9a-f]{40}", approved):
        return "refuse", "sha-mismatch"
    if self_sha == approved:
        return "normal", None
    if self_sha == tags.get("sf-recovery-sha"):
        try:
            timeguard.recovery(tags.get("sf-recovery-until"), now=now)
            return "recovery", None
        except (ValueError, TypeError):
            pass
    return "refuse", "sha-mismatch"


def allowed(mode, command, *, canary=False):
    if command not in COMMANDS or command == "tag-write":
        return False
    if mode == "refuse":
        return command == "deallocate"
    if mode == "recovery":
        return command in RECOVERY and (command != "set-backup-credential" or canary)
    return mode == "normal"
