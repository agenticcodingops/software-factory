"""ph-move: move a target to another subscription (ADR 0001 "Moving subscriptions"; WF-ph-move; decision 7).

Seven host jobs, one per phase, each a separate approved run holding sf-host-<touched target>:
prepare (destination; production; deploy mint), fence (source; production; deploy mint), restore (destination;
restore; deploy restore), authorize (destination; production; deploy mint), release-source (source; production;
deploy), cutover (destination; production; deploy) and decommission (source; production; deploy mint). A drill is a
flag on prepare, restore and authorize against the instance's drill_target (config only, in the vault subscription).

The WP6 amendments by name: (1) prepare goes through the host agent (require_agent, pin_recipient, agent fetch
--prepare-only before any sfctl call); (2) destination initialization: prepare makes no SAS, backup or canary call,
the restore keeps ph-restore's deferred upgrade, and authorize takes the pre-upgrade backup before the upgrade to the
source's approved SHA; (3) release-source deletes the source's tailnet device under the source's group, and cutover
only checks the device list; (4) the fence refuses an uninitialized source; (5) PR1's test-runner contract.

Workflows never write configuration and ph-move has no push job: prepare, fence, release-source and cutover print
canonical manifests (config/receipts/move-prepare-<to>.json, move-fence-<from>.json, move-release-<from>.json,
move-cutover-<to>.json) that the operator commits through review. Every dispatch input reaches Python through
ops.event_input (the caller's workflow_dispatch event).

Move evidence (PR15, issues 97, 98 and 99): cutover requires release-source's committed RELEASE manifest for the
fence of record, and release-source deletes the source's device only when that manifest is committed (issue 139); only
trusted vault fence receipts count (oldest blob version, a successful ph-move fence run on GitHub that names the same
source and destination), and Azure evidence of a source start supersedes one; authorize requires the destination kit's
last-restore.json to name the fence backup.

Seams (each fails closed at the base):
- device_holders(hostname) and delete_device(node_id): no Tailscale device read or delete helper exists (PR9 P-U);
  release-source records operator-pending, cutover refuses tailnet-device-list-unavailable, and the fence refuses
  move-prerequisites-unavailable while TAILNET_DEVICE_HELPER is False. https://tailscale.com/api (devices).
- rename_node(target, hostname): sfctl set-hostname only rewrites TAILSCALE_HOSTNAME and restarts Compose; Tailscale
  and Serve run on the host and keep the join name. The follow-up host command renames the node and its Serve config
  (tailscale set --hostname) before the MagicDNS readback. The kit has sfctl complete-upgrade (issue 83 P-E), but the
  move does not call it yet (the flag-flip follow-up), so set-hostname and messaging refuse after authorize. Cutover refuses
  cutover-host-commands-unavailable and the fence refuses move-prerequisites-unavailable while CUTOVER_HOST_COMMANDS
  is False.
- subscription_state(target): GET subscriptions/{id} with a management token; SUBSCRIPTION_ENDPOINT is injectable.
- Inherited refusals: deploy.join_receipt (issue 83 P-F; the kit has sfctl join-receipt, the move is not wired to it,
  the flag-flip follow-up) and restore.staged_delivery (issue 83 P-S restore-fetch-unavailable while restore.STAGED_FETCH is
  False). Prepare refuses tailnet-join-receipt-unavailable before any Azure change while JOIN_RECEIPT_WRITER is False,
  and a drill prepare also refuses restore-fetch-unavailable while the staged fetch is off, so no VM is provisioned
  that cannot finish. The restore phase and the fence's prerequisites check the fetch too.

Documentation relied on:
https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices
https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/get (state; error code SubscriptionNotFound)
https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/subscription-states
https://learn.microsoft.com/en-us/cli/azure/vm#az-vm-get-instance-view
https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/instance-view
https://learn.microsoft.com/en-us/cli/azure/monitor/activity-log#az-monitor-activity-log-list
https://learn.microsoft.com/en-us/azure/azure-monitor/platform/activity-log
https://tailscale.com/api
https://docs.github.com/en/rest/git/refs#get-a-reference
https://docs.github.com/en/rest/repos/contents#get-repository-content
https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows
https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency
https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands
"""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import urllib.request

from . import alerts, azure, config, context, cost, deploy, ops, receipts, restore, runcmd, selfref
from . import teardown, terraform, timeguard

WORKFLOW = "ph-move.yml"
PHASES = ("prepare", "fence", "restore", "authorize", "release-source", "cutover", "decommission")
DRILL_PHASES = ("prepare", "restore", "authorize")
SOURCE_PHASES = ("fence", "release-source", "decommission")
STRINGS = ("from_target", "to_target", "drill_target", "confirm", "confirm_destroy", "backup_receipt", "blob")
DECOMMISSION_ONLY = ("confirm", "confirm_destroy", "backup_receipt")
NAME = r"[a-z0-9][a-z0-9-]{0,30}"
SHA = r"[0-9a-f]{40}"
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+"
BACKUP_ID = r"[0-9a-f]{32}"
RUN = r"[1-9][0-9]{0,19}"
NODE = r"[A-Za-z0-9_-]{1,64}"
# Priced runtime of a drill, not the cap: ops.DRILL_CAP (3 h), plus the longest gap
# between ph-ops runs (8 h, 23:00-07:00 UTC, callers.SCHEDULES), plus 1 h for job
# start, the maintenance wait, the pre-stop backup and deallocation.
DRILL_HOURS = 12
HANDOFF_WINDOW = timedelta(hours=24)
PRICES_ENDPOINT = "https://prices.azure.com/api/retail/prices"
SUBSCRIPTION_ENDPOINT = "https://management.azure.com"
SUBSCRIPTION_TIMEOUT = 30
STATES = ("Enabled", "Warned", "PastDue", "Disabled", "Deleted")
SKIP_STATES = ("Disabled", "Deleted", "SubscriptionNotFound")
RELEASE_STATES = ("Disabled", "Deleted", "Warned", "SubscriptionNotFound")
STARTS = ("microsoft.compute/virtualmachines/start/action", "microsoft.compute/virtualmachines/restart/action",
          "microsoft.compute/virtualmachines/redeploy/action")
# release-source's Activity Log read: an explicit window to now (the CLI's default is 6 h after --start-time) and an
# event cap it must stay under (the CLI's default is 50); the Activity Log keeps 90 days, so an older fence is unknown.
ACTIVITY_MAX_EVENTS = 5000
ACTIVITY_RETENTION = timedelta(days=89)
# How far the Activity Log can lag behind an operation (as azure.py's recipient check allows).
ACTIVITY_LAG = timedelta(minutes=30)
# The part of pre_stop_backup_window_minutes the fence keeps for the deallocation (as ph-ops).
DEALLOCATION_RESERVE = timedelta(minutes=5)
# Issue 83 added the kit command (sfctl complete-upgrade); a move destination's completion stays with the cutover follow-up.
MOVE_JOURNAL_NOTICE = "journal completion for a move destination is owned by the cutover wiring of the flag-flip follow-up"

# The three move flags stay False until issues 97, 98 and 99 close; the flag-flip follow-up sets them True.
# Set to True by the follow-up that implements device_holders and delete_device (the fence requires it).
TAILNET_DEVICE_HELPER = False
# Set to True by the follow-up that wires both host commands cutover needs (the fence and cutover require it): the kit
# has sfctl complete-upgrade (issue 83 P-E), but the move's journal completion after the handoff and a node rename that
# also moves the Serve config remain (the flag-flip follow-up).
CUTOVER_HOST_COMMANDS = False
# Set to True by the flag-flip follow-up. deploy.join_receipt and sfctl join-receipt exist (issue 83 P-F); prepare
# requires this flag before any change. The flip no longer waits for a writer: it depends on a drill stop owner and the
# move wiring (the flag-flip follow-up). Without a stop owner prepare would create or start a drill VM that nothing
# stops: between prepare and authorize a drill VM has no staged ph-ops or ph-power caller, so stage the drill callers
# before provisioning or deallocate on a failed drill prepare (the flag-flip follow-up).
JOIN_RECEIPT_WRITER = False

PREPARE_KEYS = frozenset(("from_target", "to_target", "vm_id", "vm_guid", "prepared_at", "run_id", "attempt", "workflow_sha"))
FENCE_KEYS = frozenset(("from_target", "to_target", "fence_skipped", "subscription_state", "vm_id", "backup",
                        "source_approved_sha", "tailnet_node_id", "messaging", "fenced_at", "receipt_blob", "run_id",
                        "attempt", "workflow_sha"))
CUTOVER_KEYS = frozenset(("from_target", "to_target", "sha", "cutover_at", "run_id", "attempt", "workflow_sha"))
BACKUP_KEYS = frozenset(("blob", "backup_id", "completed_at"))
# PR15 (issue 97): release-source's evidence for cutover, a manifest the operator commits (cutover holds deploy only).
RELEASE_KEYS = frozenset(("from_target", "to_target", "fence_run_id", "fence_attempt", "backup_id", "fenced_at",
                          "source_approved_sha", "checked_at", "run_id", "attempt", "workflow_sha"))

PREREQUISITES = ("the move cannot complete yet: prepare, the staged restore fetch, a Tailscale device helper, the upgrade "
                 "journal completion (issue 83 P-E) and a tailnet node rename command must all be available before a "
                 "fence; nothing was changed")
HOST_COMMANDS = ("follow-up: a host command that completes the upgrade journal (issue 83 P-E) and one that renames the "
                 "tailnet node and its Serve config")
JOIN_RECEIPT = "follow-up: a host writer for the join-tailnet policy receipt (PR8 P-F); nothing was changed"
JOIN_RECEIPT_LATE = "follow-up: a host writer for the join-tailnet policy receipt (PR8 P-F); prepare is resumable"
STAGED_FETCH = "follow-up: a kit command and runcmd entry that fetch the staged blob with an encrypted read SAS (P-S)"
SOURCE_SHA = "dispatch ph-move from a caller pinned at the source's approved release"
VAULT_MOVE = ("finish ph-vault-move first: a move cannot fence or restore while a vault move is fencing or while the "
              "source and destination select different backups accounts; nothing was changed")
DECOMMISSION_HOLD = ("decommission opens only after the move host commands (TAILNET_DEVICE_HELPER and CUTOVER_HOST_COMMANDS) "
                     "and a target-scoped recovery hold for the destroy window exist (the flag-flip follow-up); nothing was changed")
RETAKE = ("the final backup failed or left too little of the backup window; the source was deallocated and no fence "
          "receipt or manifest was written. Re-dispatch the fence: the writers stay stopped after a pre-stop backup, so a "
          "second one cannot run on this start")
FENCE_EVIDENCE = ("the source's kit records no restore evidence (sfctl status has no last-restore key): upgrade the "
                  "source to a release whose kit writes last-restore.json (PR15) before its fence; messaging was not changed")
FENCE_ACTIVATE = ("the source's kit cannot activate a restore (sfctl status has no restore-activate key), so the destination would "
                  "refuse its backup: upgrade the source to a later release before its fence; messaging was not changed")
RESTORE_UNPROVEN = ("the destination's kit does not record a restore of the fence backup on this VM (last-restore.json); "
                    "rebuild the destination (ph-teardown mode=destroy, then prepare and restore again); nothing was published")
ROTATION = "follow-up: rotate the Paperclip secrets and the messaging and bot tokens before a cutover after a skipped fence"
CHECKLIST = ("ph-move cut over to {t}. Re-sign-in checklist: complete the Codex device-code sign-in on {t}, and renew "
             "every messaging and bot token that needs the operator; then commit the cutover manifest and the "
             "default_target switch through review.")
PENDING = "ph-move restored {t} from a backup of {f}; messaging stays off until cutover. next: {line}"
DEFERRED = "upgrade deferred to the authorize phase; next: {line}"


def now():
    return datetime.now(timezone.utc)


def sleep(seconds):
    time.sleep(seconds)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------- seams (P-F, P-L)

def device_holders(hostname):
    """Seam: no Tailscale device read helper exists under the production federation (PR9 P-U follow-up).

    The follow-up returns a list of (node_id, name, owner_target) for every device whose name is the configured
    hostname or <hostname>-next (https://tailscale.com/api, devices list), and sets TAILNET_DEVICE_HELPER to True.
    None means unavailable.
    """
    return None


def delete_device(node_id):
    """Seam: no Tailscale device delete helper exists (PR9 P-U follow-up); takes a node ID only, never a name.

    The follow-up returns True after deleting the device or when it is already absent (https://tailscale.com/api).
    """
    return None


def rename_node(target, hostname):
    """Seam: no host command renames the tailnet node and its Serve config (follow-up with issue 83 P-E).

    sfctl set-hostname only rewrites TAILSCALE_HOSTNAME and restarts Compose. The follow-up runs tailscale set
    --hostname and moves the Serve config on the target, returns True when both are done, and sets
    CUTOVER_HOST_COMMANDS to True. None means unavailable.
    """
    return None


def subscription_state(target):
    """Typed state of the target's subscription (P-L); anything else refuses subscription-state-unknown.

    https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/get: a 200 body's state is Enabled, Warned,
    PastDue, Disabled or Deleted; a 404 whose JSON body has error.code SubscriptionNotFound returns that code. No
    redirect is followed (cost._NoRedirect), so the token never reaches a second hop.
    """
    try:
        host = config.host(target)
        token = azure.az("account", "get-access-token", "--resource", "https://management.azure.com/", target=target)["accessToken"]
        if not isinstance(token, str) or not token:
            raise ValueError()
        url = SUBSCRIPTION_ENDPOINT + "/subscriptions/" + host["subscription_id"] + "?api-version=2022-12-01"
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        del token
        try:
            with urllib.request.build_opener(cost._NoRedirect()).open(request, timeout=SUBSCRIPTION_TIMEOUT) as response:
                if response.status != 200:
                    raise ValueError()
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                error = json.loads(exc.read())["error"]
                if isinstance(error, dict) and error.get("code") == "SubscriptionNotFound":
                    return "SubscriptionNotFound"
            raise ValueError() from None
        state = body.get("state") if isinstance(body, dict) else None
        if state not in STATES:
            raise ValueError()
        return state
    except Exception:
        raise deploy.refused("subscription-state-unknown", "the subscription state could not be read; nothing was changed") from None


# ---------------------------------------------------------------- next-step lines (6.13)

def dispatch(phase, inputs, extra=""):
    text = "dispatch ph-move phase=" + phase + " from_target=" + inputs["from_target"]
    if inputs["drill"]:
        text += " drill=true drill_target=" + inputs["drill_target"]
    else:
        text += " to_target=" + inputs["to_target"]
    return text + extra


def decommission_line(inputs):
    rg = config.target(inputs["from_target"]).get("resource_group_name")
    rg = rg if isinstance(rg, str) and re.fullmatch(r"[A-Za-z0-9_().-]{1,90}", rg) else "<rg>"
    return dispatch("decommission", inputs, " confirm=" + rg + " confirm_destroy=DESTROY " + inputs["from_target"])


def drill_lines(name):
    prefix = config.instance().get("prefix")
    rg = "rg-" + prefix + "-drill" if isinstance(prefix, str) and re.fullmatch(r"[a-z0-9]{1,17}", prefix) else "<rg>"
    return ("sf-bootstrap.sh target --drill " + name + " --apply",
            "dispatch ph-teardown target=" + name + " mode=destroy confirm=" + rg + " confirm_destroy=DESTROY " + name)


# ---------------------------------------------------------------- inputs and targets (6.2, P-B, P-C)

def _text(key):
    value = ops.event_input(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise deploy.refused("invalid-input", key)
    return value


def _target_file(name, key):
    try:
        return config.target(name)
    except config.ConfigError:
        raise deploy.refused("invalid-input", key) from None


# P-B: one predicate, shared with the ph-ops drill cap (ops.stop_due).
drill_valid = ops.drill_valid


def _is_drill(name, key):
    """A non-drill target has neither the instance drill name nor is_drill true."""
    return config.is_drill(name) or _target_file(name, key).get("is_drill") is True


def read_inputs(phase):
    """Every move input through ops.event_input; refuses invalid-input naming the input."""
    if phase not in PHASES or ops.event_input("phase") != phase:
        raise deploy.refused("invalid-input", "phase")
    values = {"phase": phase}
    for key in STRINGS:
        values[key] = _text(key)
    for key in ("drill", "accept_runner_exposure"):
        values[key] = restore.boolean(key)
    if restore.boolean("unfence"):
        raise deploy.refused("invalid-input", "unfence")  # messaging stays off until cutover (P-J)
    f, t, d = values["from_target"], values["to_target"], values["drill_target"]
    for key in ("from_target", "to_target", "drill_target"):
        if values[key] and not re.fullmatch(NAME, values[key]):
            raise deploy.refused("invalid-input", key)
    if not f:
        raise deploy.refused("invalid-input", "from_target")
    try:
        if values["drill"]:
            if phase not in DRILL_PHASES:
                raise deploy.refused("invalid-input", "drill")
            if t:
                raise deploy.refused("invalid-input", "to_target")
            if not d or d == f or not drill_valid(d):
                raise deploy.refused("invalid-input", "drill")
        else:
            if d:
                raise deploy.refused("invalid-input", "drill_target")
            if not t or t == f or _is_drill(t, "to_target"):
                raise deploy.refused("invalid-input", "to_target")
        if _is_drill(f, "from_target"):
            raise deploy.refused("invalid-input", "from_target")
    except config.ConfigError:
        raise deploy.refused("invalid-input", "drill") from None
    for key in DECOMMISSION_ONLY:
        if values[key] and phase != "decommission":
            raise deploy.refused("invalid-input", key)
    if values["blob"] and phase != "restore":
        raise deploy.refused("invalid-input", "blob")
    return values


def touched(inputs):
    if inputs["phase"] in SOURCE_PHASES:
        return inputs["from_target"]
    return inputs["drill_target"] if inputs["drill"] else inputs["to_target"]


STATUSES = {"release-source": ("fenced",), "decommission": ("fenced", "decommissioning")}


def resolve_move():
    """CLI resolve --move: no Azure call and no OIDC; writes exactly target=<name> for the touched target."""
    phase = ops.event_input("phase")
    if phase not in PHASES:
        raise deploy.refused("invalid-input", "phase")
    inputs = read_inputs(phase)
    name = touched(inputs)
    status, allowed = _target_file(name, "target").get("status"), STATUSES.get(phase)
    if allowed is None and status != "active":
        raise config.inactive(name, status)
    if allowed is not None and status not in allowed:
        raise deploy.refused("invalid-state", "phase=" + phase + " needs the status " + " or ".join(allowed) + " in config/targets/"
                             + name + ".json at the commit of this run. Merge that change to main first, then dispatch a new run")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as stream:
        stream.write("target=" + name + "\n")
    return name


# ---------------------------------------------------------------- main's caller entries and the release tag (P-M, P-E)

def main_callers(target, source):
    """{caller: SHA or None} of the target's entry in each ops caller at main's head (not the event SHA)."""
    return deploy.main_callers(target, source)


def single(entries):
    values = set(entries.values())
    if len(values) != 1 or None in values:
        return None
    return values.pop()


def all_equal(entries, sha):
    return isinstance(sha, str) and re.fullmatch(SHA, sha) is not None and all(value == sha for value in entries.values())


def release_tag(sha, source):
    """The tag on the instance's ph-move caller line at the event SHA, proven against the source repository."""
    try:
        text = deploy._contents(".github/workflows/" + WORKFLOW)
        pattern = r"^\s*uses: " + re.escape(source) + r"/\.github/workflows/ph-move\.yml@(" + SHA + r") # (" + TAG + r")$"
        tags = {match[2] for match in re.finditer(pattern, text, re.M) if match[1] == sha}
        if len(tags) != 1:
            raise ValueError()
        tag = tags.pop()
        ref = context.github("/repos/" + source + "/git/ref/tags/" + tag)["object"]
        if ref["type"] == "tag":
            ref = context.github("/repos/" + source + "/git/tags/" + ref["sha"])["object"]
        if ref["type"] != "commit" or ref["sha"] != sha:
            raise ValueError()
        return tag
    except Exception:
        raise deploy.refused("release-tag-unavailable", "the instance's ph-move caller must pin this SHA with its release tag") from None


# ---------------------------------------------------------------- manifests (6.2)

def prepare_path(to_target):
    return "config/receipts/move-prepare-" + to_target + ".json"


def fence_path(from_target):
    return "config/receipts/move-fence-" + from_target + ".json"


def cutover_path(to_target):
    return "config/receipts/move-cutover-" + to_target + ".json"


def release_path(from_target):
    return "config/receipts/move-release-" + from_target + ".json"


def _time(value):
    return isinstance(value, str) and re.fullmatch(config._TIME, value) is not None and timeguard.instant(value) is not None


def _stamped(value):
    return (re.fullmatch(RUN, value["run_id"]) is not None and re.fullmatch(RUN, value["attempt"]) is not None
            and re.fullmatch(SHA, value["workflow_sha"]) is not None)


def prepare_manifest_valid(value, from_target, to_target):
    try:
        return (isinstance(value, dict) and set(value) == PREPARE_KEYS and value["from_target"] == from_target
                and value["to_target"] == to_target and re.fullmatch(config._VM_ID, value["vm_id"]) is not None
                and config.guid(value["vm_guid"]) == value["vm_guid"] and _time(value["prepared_at"]) and _stamped(value))
    except Exception:
        return False


def fence_manifest_valid(value, from_target, to_target):
    try:
        if not isinstance(value, dict) or set(value) != FENCE_KEYS or type(value["fence_skipped"]) is not bool:
            return False
        backup = value["backup"]
        if (value["from_target"] != from_target or value["to_target"] != to_target or not _stamped(value)
                or not _time(value["fenced_at"]) or not isinstance(backup, dict) or set(backup) != BACKUP_KEYS
                or not re.fullmatch(restore.BLOB, backup["blob"]) or not re.fullmatch(BACKUP_ID, backup["backup_id"])
                or not _time(backup["completed_at"])):
            return False
        if value["fence_skipped"]:
            return (value["subscription_state"] in SKIP_STATES and value["vm_id"] is None and value["receipt_blob"] is None
                    and value["source_approved_sha"] is None and value["tailnet_node_id"] is None and value["messaging"] is None)
        node = value["tailnet_node_id"]
        return (value["subscription_state"] in ("Enabled", "PastDue", "Warned")
                and re.fullmatch(config._VM_ID, value["vm_id"]) is not None
                and re.fullmatch(SHA, value["source_approved_sha"]) is not None and value["messaging"] == "off"
                and (node is None or re.fullmatch(NODE, node) is not None)
                and value["receipt_blob"] == receipts.naming(from_target, "move-fence", value["run_id"] + "-" + value["attempt"]))
    except Exception:
        return False


def cutover_manifest_valid(value, from_target, to_target):
    try:
        return (isinstance(value, dict) and set(value) == CUTOVER_KEYS and value["from_target"] == from_target
                and value["to_target"] == to_target and re.fullmatch(SHA, value["sha"]) is not None
                and _time(value["cutover_at"]) and _stamped(value))
    except Exception:
        return False


def release_manifest_valid(value, from_target, to_target):
    """PR15 (issue 97): release-source's manifest: no start of the source from the fence to checked_at. That is at least
    ACTIVITY_LAG after fenced_at, because release-source cannot pass its Activity Log lag check earlier."""
    try:
        return (isinstance(value, dict) and set(value) == RELEASE_KEYS and value["from_target"] == from_target
                and value["to_target"] == to_target and _stamped(value)
                and re.fullmatch(RUN, value["fence_run_id"]) is not None and re.fullmatch(RUN, value["fence_attempt"]) is not None
                and re.fullmatch(BACKUP_ID, value["backup_id"]) is not None and _time(value["fenced_at"])
                and _time(value["checked_at"]) and re.fullmatch(SHA, value["source_approved_sha"]) is not None
                and timeguard.instant(value["checked_at"]) >= timeguard.instant(value["fenced_at"]) + ACTIVITY_LAG)
    except Exception:
        return False


def committed(path):
    """A committed manifest, or None only when the file is absent (a 404). Any other read failure refuses, so a
    transient GitHub error can never hide a committed manifest, such as a skipped fence that wrote no receipt."""
    try:
        return config.load(path)
    except config.ConfigMissing:
        return None
    except config.ConfigError:
        raise deploy.refused("move-manifest-unreadable", path + " could not be read; nothing was changed") from None


def read_manifest(path, valid, from_target, to_target):
    value = committed(path)
    if value is None:
        raise deploy.refused("move-manifest-missing", "commit " + path + " through review first")
    if not valid(value, from_target, to_target):
        raise deploy.refused("move-manifest-invalid", path)
    return value


def emit(job, kind, path, manifest):
    job.line(kind + " MANIFEST " + path)
    job.line(canonical(manifest))
    job.line("NEXT commit " + path + " with exactly this content through review")


# ---------------------------------------------------------------- the job (6.2)

class MoveJob(deploy.Job):
    def __init__(self, target, phase):
        super().__init__(target, WORKFLOW)
        self.phase = phase
        self.alert_key = phase
        self.until = None
        self.source = None
        self.inputs = None
        self.expected_vm = None

    def fail(self, exc):
        name = deploy.reason_of(exc)
        default = "restore-failed" if self.phase == "restore" else "deploy-failed"
        kind = deploy.ALERTS.get(name, default)
        if kind == "deploy-failed":
            kind = default
        if kind == "recipient-unproven":
            self.alert(kind, "Recipient pinning could not prove the host; nothing was delivered.", reason=exc.reason or name)
        else:
            self.alert(kind, WORKFLOW + " phase=" + self.phase + " stopped with " + name + "; see the run's job summary.")
        self.line("refused: " + str(exc))


def _run_phase(phase, body):
    deploy.install_signal_handler()
    job = MoveJob(os.environ.get("SF_TARGET", ""), phase)
    restore.guarded(job, body)
    return job


def _start(job, phase, *, mint=False):
    context.require_host(job.target)
    inputs = read_inputs(phase)
    if touched(inputs) != job.target:
        raise deploy.refused("invalid-input", "target")
    job.inputs = inputs
    verified = selfref.verify()
    job.sha, job.source = verified["workflow_sha"], verified["workflow_repository"]
    if mint:
        deploy.check_receipt_account()
    return inputs


def _hostname():
    """The configured tailnet hostname and its MagicDNS name (instance tailnet_hostname and tailnet_domain)."""
    value = config.instance()
    name, domain = value.get("tailnet_hostname"), value.get("tailnet_domain")
    if (not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name) or not isinstance(domain, str)
            or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net", domain)):
        raise context.WorkflowError("instance-setting-missing", "tailnet_hostname or tailnet_domain")
    return name, name + "." + domain


# ---------------------------------------------------------------- prepare (6.3)

def drill_estimate(variables):
    """Retail Prices for the drill's size and region times DRILL_HOURS (plan.costs's filter and meter rules)."""
    try:
        size, location = config.base_size(variables), variables["location"]
        if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_]+", v) for v in (size, location)):
            raise ValueError()
        filter_text = (f"serviceName eq 'Virtual Machines' and armRegionName eq '{location}' and armSkuName eq '{size}' "
                       "and priceType eq 'Consumption'")
        prices = cost.retail_prices(filter_text, endpoint=PRICES_ENDPOINT)
        rates = [deploy._positive(p["retailPrice"]) for p in prices
                 if p.get("unitOfMeasure") == "1 Hour" and p.get("currencyCode") == "USD"
                 and "Windows" not in p.get("productName", "")
                 and not any(x in p.get("meterName", "") for x in ("Spot", "Low Priority"))]
        if not rates:
            raise ValueError()
        return min(rates) * DRILL_HOURS
    except Exception:
        raise deploy.refused("cost-authz", "Retail Prices") from None


def drill_headroom(job, target, variables):
    estimate = drill_estimate(variables)
    job.line(f"{target}: drill estimate USD {estimate:.2f} for {DRILL_HOURS} h")
    value, lines = deploy.costs(target)
    if value is None:
        try:
            config.host(target)  # costs() reads this file too, and reports a wrong setting in it as a failed cost query
        except config.ConfigError as exc:
            raise context.WorkflowError("instance-setting-missing", str(exc)) from None
    for line in lines:
        job.line(line)
    if value is None:
        raise deploy.refused("cost-authz", "headroom unavailable")
    try:
        threshold = deploy._positive(ops.setting(target, "headroom"))
    except (ValueError, TypeError):
        raise deploy.refused("cost-authz", "headroom setting") from None
    if value - estimate < threshold:
        raise deploy.refused("headroom", "the drill estimate exceeds the headroom")
    job.line(f"{target}: headroom after the drill estimate {value - estimate:.2f}")


def prepare():
    return _run_phase("prepare", _prepare)


def _prepare(job):
    inputs = _start(job, "prepare", mint=True)
    t = job.target
    # Refuse before any Azure change while prepare cannot finish: a VM it created or started would be left running,
    # and a drill VM has no stop owner. The drill also refuses while its restore cannot run.
    if JOIN_RECEIPT_WRITER is not True:
        raise deploy.refused("tailnet-join-receipt-unavailable", JOIN_RECEIPT)
    if inputs["drill"] and restore.staged_delivery(t) is None:
        raise deploy.refused("restore-fetch-unavailable", STAGED_FETCH)
    deploy.policy_lint(job)
    job.line("policy-lint: enforcing passed")
    variables = deploy.keep_daily_stop(job, config.load_host_variables(t))
    if variables.get("parked", False) is not False:
        raise context.WorkflowError("invalid-state", "parked configuration")
    if inputs["drill"]:
        drill_headroom(job, t, variables)
    # Step 2: an authorized destination never re-joins (pinning on resume, B1).
    vm = azure.vm_show(t)
    if vm is not None and vm["tags"].get("sf-approved-sha"):
        raise deploy.refused("phase-finished", "destination already authorized")
    variables = deploy.sized(variables, vm)
    job.line("prepare: VM " + (vm["id"] if vm else "absent") + " before apply")
    # Step 3: maintenance and start; never restore_power (no stop record, no backup).
    if vm is not None:
        restore.prepare(job, vm)
    deploy.apply_tailnet(job, first_install=True)
    # Step 4: the render record with mint before the apply (holds_mint).
    with deploy.host_stack(t) as directory:
        receipt = deploy.step3_receipt(t, vm["vmId"]) if vm is not None else None
        try:
            result = terraform.host_apply(t, receipt_custom_data=(receipt or {}).get("custom_data"),
                                          render_records=deploy.render_records(t), holds_mint=True, override_replace=False,
                                          working_dir=directory, variables=variables, restore_mode=True, kit_commit=job.sha)
        except context.WorkflowError as exc:
            name = deploy.reason_of(exc)
            if name == "orphan-vm":
                raise
            raise deploy.refused("deploy-failed", "host apply: " + deploy.cause_of(exc)) from None
    job.line("host applied (restore mode, " + result.custom_data_source + ")")
    # Step 5.
    vm = azure.vm_show(t)
    if vm is None or vm["vmId"] != result.apply_vm_id:
        raise context.WorkflowError("invalid-state", "post-apply VM identity mismatch")
    job.vm = vm
    if not job.maintenance:
        restore.set_maintenance(job)
    job.line("VM " + vm["id"] + " vmId " + vm["vmId"] + " timeCreated " + timeguard.instant(vm["timeCreated"]).isoformat())
    # Step 6: nothing is delivered before the pin.
    digest = result.rendered_agent_sha256 if result.custom_data_source == "fresh-render" else result.derived_agent_sha256
    outcome = deploy.pin(job, result, digest)
    job.line("recipient pin: " + outcome["outcome"])
    # Step 7: the agent fetch precedes every sfctl call.
    status, _ = runcmd.agent(t, "status")
    if status.get("current") == job.sha:
        job.line("kit already prepared at this SHA")
    else:
        fetched = runcmd.agent(t, "fetch", job.sha, "--prepare-only")
        if fetched.get("prepared") is not True:
            raise deploy.refused("deploy-failed", "fetch --prepare-only did not prepare")
        job.line("kit prepared at the job SHA")
    # Step 8: carry-forward, then PR8 P-F before any join key is minted (defence in depth behind JOIN_RECEIPT_WRITER).
    recipient = runcmd.agent(t, "recipient")
    restore.check_pin(t, vm, recipient)
    path = deploy.join_receipt(job)
    if path is None:
        raise deploy.refused("tailnet-join-receipt-unavailable", JOIN_RECEIPT_LATE)
    key = deploy.join_key(job, recipient)
    restore.check_pin(t, vm, recipient)  # rule 18
    joined = deploy._run(t, "sf-join-tailnet", ["sfctl", "join-tailnet", "--policy-receipt", path], protected=key)
    del key
    if joined.exit_code:
        raise deploy.refused("deploy-failed", "join-tailnet failed")
    job.line("tailnet joined")
    if not inputs["drill"]:
        run, attempt = job.stamp()
        manifest = dict(from_target=inputs["from_target"], to_target=t, vm_id=vm["id"], vm_guid=vm["vmId"],
                        prepared_at=now().isoformat(), run_id=run, attempt=attempt, workflow_sha=job.sha)
        if not prepare_manifest_valid(manifest, inputs["from_target"], t):
            raise context.WorkflowError("invalid-state", "prepare manifest malformed")
        emit(job, "PREPARE", prepare_path(t), manifest)
    job.line("prepare complete: " + t + " vmId " + vm["vmId"])
    job.line("next: " + (dispatch("restore", inputs, " blob=<blob>") if inputs["drill"] else dispatch("fence", inputs)))


# ---------------------------------------------------------------- fence (6.4)

def fence():
    return _run_phase("fence", _fence)


def _identity(vm):
    return (vm.get("id"), vm.get("vmId"), (vm.get("tags") or {}).get("sf-delivery-recipient"))


def latest_backup(target):
    """The latest successful data backup of the target from its receipts in the vault (skipped fence).

    Any reason except canary (a canary receipt has data_backup false): a pre-stop or pre-upgrade backup newer than the
    last nightly one holds more data, so a nightly-only filter would restore an older point and lose writes."""
    best = None
    for name in deploy.record_names(target):
        if not re.fullmatch(BACKUP_ID + r"\.json", name):
            continue
        value = deploy.read_record(target, name)
        try:
            if (value.get("target") != target or value.get("success") is not True or value.get("data_backup") is not True
                    or not re.fullmatch(restore.BLOB, value["blob"]) or not re.fullmatch(BACKUP_ID, value["backup_id"])
                    or not _time(value["completed_at"])):
                continue
        except (KeyError, TypeError):
            continue
        if best is None or timeguard.instant(value["completed_at"]) > timeguard.instant(best["completed_at"]):
            best = {key: value[key] for key in BACKUP_KEYS}
    if best is None:
        raise deploy.refused("fence-backup-unavailable", "no successful data backup of the source in the vault")
    return best


def _fence_manifest(record, name):
    keys = FENCE_KEYS - {"receipt_blob"}
    manifest = {key: record[key] for key in keys}
    manifest["receipt_blob"] = name
    return manifest


def _pre_stop_backup(f, op, vm):
    """One pre-stop backup under the stop operation op; its validated kit record, or None."""
    record = {}
    try:
        result = runcmd.RunCommand(f, "sf-backup-pre-stop").run(
            ["backup.sh", "--reason", "pre-stop", "--stop-operation-id", op, "--target", f, "--vm-id", vm["id"]])
        if result.exit_code == 0:
            record = (runcmd.kit_status(f) or {}).get("last-backup", {}) or {}
    except runcmd.RunCommandTransportError:
        record = {}
    if not (record.get("stop_operation_id") == op and record.get("success") is True and record.get("data_backup") is True
            and record.get("vm_id") == vm["id"] and re.fullmatch(BACKUP_ID, str(record.get("backup_id")))
            and isinstance(record.get("blob"), str) and re.fullmatch(restore.BLOB, record["blob"])
            and _time(record.get("completed_at"))):
        return None
    return record


def _within(completed_at, instant, window):
    elapsed = instant - timeguard.instant(completed_at)
    return timedelta(0) <= elapsed <= window


def _backup_window(f):
    """pre_stop_backup_window_minutes as a timedelta; it must leave more than DEALLOCATION_RESERVE for the backup."""
    try:
        window = timedelta(minutes=ops.configured(f, "pre_stop_backup_window_minutes", 15))
    except Exception:
        raise context.WorkflowError("invalid-state", "pre_stop_backup_window_minutes is not a positive number") from None
    if window <= DEALLOCATION_RESERVE:
        raise context.WorkflowError("invalid-state", "pre_stop_backup_window_minutes must be more than the 5 minutes "
                                                     "kept for the deallocation")
    return window


def _final_stop(job, vm, window):
    """restore_power's sequence, except that a failed pre-stop backup refuses after deallocating (6.4 step 5).

    As ph-ops stop (ADR 0001): the stop must fall within pre_stop_backup_window_minutes of the backup it follows, and
    a stop outside the window refuses before any fence receipt or manifest. One pre-stop attempt only (PR15 6.4.3): a
    successful pre-stop backup leaves the writers stopped, so a second one on this start fails in the kit's wait for
    a healthy stack (M-B). A missing, failed or stale backup, or one that goes stale while its record is written
    (checked again just before the deallocation), deallocates and refuses; a re-dispatch starts the VM afresh."""
    f = job.target
    run, attempt = job.stamp()
    op = run + "-" + attempt
    job.power = None  # cleanup never runs restore_power after this point
    # As ph-ops: keep DEALLOCATION_RESERVE of the window for the deallocation itself.
    bound = window - DEALLOCATION_RESERVE
    backed = None
    record = _pre_stop_backup(f, op, vm)
    if record is not None and not _within(record["completed_at"], now(), bound):
        job.line("pre-stop backup " + record["backup_id"] + " leaves too little of the backup window")
    elif record is not None:
        backed = {key: record[key] for key in ops.BACKUP_FIELDS}
        backed["pre_stop"] = True
        deploy.write_record(f, "backup", op + "-" + backed["backup_id"], backed, create_only=True)
        if not _within(backed["completed_at"], now(), bound):
            job.line("pre-stop backup " + backed["backup_id"] + " went stale while its record was written")
            backed = None
    if backed is None:
        azure.deallocate(f)
        raise deploy.refused("fence-backup-failed", RETAKE)
    azure.deallocate(f)
    if azure.power_state(f) != "deallocated":
        raise context.WorkflowError("stop-failed", "deallocation not confirmed")
    stopped = now()
    deploy.write_record(f, "stop", op, dict(target=f, vm_id=vm["id"], stop_operation_id=op, stopped_at=stopped.isoformat(),
                                           initialized=True, mode="normal"), create_only=True)
    if not _within(backed["completed_at"], stopped, window):
        raise deploy.refused("fence-backup-failed", "the source stopped outside the pre-stop backup window; no fence "
                                                    "receipt or manifest was written")
    job.line("final backup " + backed["backup_id"] + "; deallocated")
    return {key: backed[key] for key in BACKUP_KEYS}, op


def _one_backups_account(f, t):
    """The fence writes its backup through the source's selection and the move restore reads it through the
    destination's, so both must select one backups account. Config reads only, no Azure call."""
    block = config.vault_move()
    if (block is not None and block["state"] == "fencing") or ops.account(f) != ops.account(t):
        raise deploy.refused("vault-move-in-progress", VAULT_MOVE)


# ---------------------------------------------------------------- fence receipts (PR15, issue 98)

# Any name of this shape is a candidate (so junk is listed and alerted); only RUN-shaped stamps can be trusted.
FENCE_RECEIPT = r"move-fence-([0-9]{1,40})-([0-9]{1,40})\.json"
RECEIPT_KEYS = (FENCE_KEYS - {"receipt_blob"}) | {"vm_guid", "stop_operation_id"}
# The fence job's name in a run of the instance's ph-move caller: the template caller job "run" (templates/instance/
# .github/workflows/ph-move.yml) calling the reusable job "fence" (live-probe assumption M-F, as ops.job_deadline's).
FENCE_JOB = "run / fence"
# The resolve job of the same run names the source and the destination (issue 139). GitHub makes that name from the inputs of
# the run, so no host can write it. A run of v0.11.0 or older does not have it. Host jobs carry no name (workflow policy c).
RESOLVE_JOB = "run / resolve (" + NAME + ") to (" + NAME + ")"
WORKFLOW_PATH = ".github/workflows/" + WORKFLOW
RUN_JOB_PAGES = 10
UNTRUSTED = ("fence receipt {name} is not trusted and is ignored (unreadable, malformed, or no successful ph-move fence "
             "run of this source and destination made it); it stays in the vault. Hosts can write receipts (the backups "
             "SAS), so investigate it as a possible host compromise.")
UNCHECKED = ("fence receipt {name} may be the newest one and cannot be checked (the blob or its GitHub run is unreadable, or its "
             "content is invalid); nothing was changed. Dispatch the phase again. If it refuses again, investigate that receipt: "
             "hosts can write receipts (the backups SAS), so it can be a sign of a host compromise")
UNCHECKED_FENCE = (". To give up every earlier fence of this source, check that no device of the new target holds the configured "
                   "hostname (bootstrap README, Abort after a fence), start the source with ph-power and dispatch the fence again")


def _prefix(target):
    return "receipts/" + target + "/"


def _version_key(version):
    stamp, _, fraction = version[:-1].partition(".")
    return stamp, fraction.ljust(7, "0")


def _oldest_version(login, f, name):
    """The ID of the oldest version of a receipt blob (M-G): a later overwrite by a host only adds a current version.

    Azure sets the ID: it is the time of the write. Read with the mint session of the job's own target (login), which lists
    and reads the shared backups container.
    https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-list (--include v)"""
    items = azure.az("storage", "blob", "list", "--account-name", ops.account(f), "--container-name", "backups", "--prefix", name,
                     "--include", "v", "--auth-mode", "login", target=login, identity="mint", side="vault")
    versions = [item.get("versionId") for item in items if isinstance(item, dict) and item.get("name") == name]
    if not versions or any(not isinstance(v, str) or not re.fullmatch(restore.VERSION, v) for v in versions):
        raise ValueError("receipt versions unreadable")
    return min(versions, key=_version_key)


def _read_receipt(login, f, name, version):
    """The content of one receipt blob version.

    https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-download (--version-id)"""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "receipt.json"
        azure.az("storage", "blob", "download", "--account-name", ops.account(f), "--container-name", "backups", "--name", name,
                 "--version-id", version, "--file", str(path), "--auth-mode", "login", target=login, identity="mint",
                 side="vault")
        if path.stat().st_size > 1048576:
            raise ValueError("oversized receipt")
        return json.loads(path.read_bytes())


def _receipt_valid(f, short, value):
    """The receipt's content is a complete, non-skipped fence record of f whose stamp is its name's."""
    try:
        match = re.fullmatch(FENCE_RECEIPT, short)
        if match is None or not isinstance(value, dict) or set(value) != RECEIPT_KEYS:
            return False
        run, attempt = match[1], match[2]
        return (value["from_target"] == f and value["run_id"] == run and value["attempt"] == attempt
                and value["fence_skipped"] is False and isinstance(value["to_target"], str)
                and re.fullmatch(NAME, value["to_target"]) is not None and value["to_target"] != f
                and fence_manifest_valid(_fence_manifest(value, _prefix(f) + short), f, value["to_target"])
                and config.guid(value["vm_guid"]) == value["vm_guid"] and value["stop_operation_id"] == run + "-" + attempt
                and timeguard.instant(value["backup"]["completed_at"]) < timeguard.instant(value["fenced_at"]))
    except Exception:
        return False


def _no_fence(f, t, run, attempt):
    """What a successful fence run writes under its own receipt name when it fences nothing (skipped or re-printed).

    Issue 139: every successful fence run creates its own receipt name (blob_write never overwrites), so a receipt that a
    host wrote first makes that run fail, and GitHub then disproves it."""
    return dict(from_target=f, to_target=t, run_id=run, attempt=attempt, fenced=False)


def _fence_run_real(run, attempt, at, f, t):
    """A ph-move run attempt of this instance, for f and t, whose fence job concluded success and ran across at (M-F); at
    None: any time; t None: any destination.

    https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run-attempt
    https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt
    Only an answer of GitHub, a 404 included, makes it False. Every other failure raises: the run stays unknown."""
    if not re.fullmatch(RUN, run) or not re.fullmatch(RUN, attempt):
        return False
    base = context.repo_path() + "/actions/runs/" + run + "/attempts/" + attempt
    try:
        value = context.github(base)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    if str(value["id"]) != run or str(value["run_attempt"]) != attempt:
        raise ValueError("another run attempt")
    if value["path"].split("@", 1)[0] != WORKFLOW_PATH:
        return False
    jobs = []
    for page in range(1, RUN_JOB_PAGES + 1):
        items = context.github(base + "/jobs?per_page=100&page=" + str(page))["jobs"]
        jobs.extend(items)
        if len(items) < 100:
            break
    else:
        raise ValueError("too many jobs")
    fences = [item for item in jobs if item["name"] == FENCE_JOB]
    if len(fences) != 1 or fences[0]["conclusion"] != "success":
        return False
    if at is not None and not (timeguard.instant(fences[0]["started_at"]) < timeguard.instant(at)
                               < timeguard.instant(fences[0]["completed_at"])):
        return False
    named = [match for item in jobs if (match := re.fullmatch(RESOLVE_JOB, item["name"]))]
    if len(named) != 1:
        raise ValueError("a run that does not name its targets")
    return named[0][1] == f and t in (None, named[0][2])


def _trusted_fence_receipts(job, f, running=None):
    """[(name, oldest-version content)] of f's trusted fence receipts, oldest fence first (6.2.2).

    Untrusted receipts are listed, alerted once per name and ignored; they never block a fence. Two trusted receipts
    must agree: each older fence ended before the next one's final backup (a later fence needed a running source).

    Issue 139: a receipt that cannot be checked refuses, because it may be the newest one. A host can write such a blob, so
    it refuses only when GitHub does not disprove its run, Azure wrote it while that run's fence job ran, and no trusted
    fence is newer. running (the fence only) tells that the source runs: then every earlier fence is over."""
    prefix = _prefix(f)
    try:
        items = azure.blob_list(job.target, ops.account(f), "backups", prefix, identity="mint")
        names = sorted({item["name"][len(prefix):] for item in items if item["name"].startswith(prefix)})
    except Exception:
        raise context.WorkflowError("invalid-state", "install-state-unreadable") from None

    def ignore(short):
        job.line("fence receipt " + short + ": untrusted, ignored")
        job.alert("deploy-failed", UNTRUSTED.format(name=prefix + short), key="fence-receipt-untrusted-" + short)
    migrated = receipts.migration_map(f) or {}
    trusted, unchecked = [], []
    for short in names:
        match = re.fullmatch(FENCE_RECEIPT, short)
        if not match:
            continue
        written = value = None
        try:
            name = receipts.resolve(prefix + short, migrated)
            version = _oldest_version(job.target, f, name)
            written = timeguard.instant(version[:19] + "Z")
            value = _read_receipt(job.target, f, name, version)
        except Exception:
            pass  # value stays None, which is not a valid receipt
        valid = _receipt_valid(f, short, value)
        # A vault move copied a migrated receipt later than its run, so the time of that write proves nothing.
        at = value["fenced_at"] if valid else None if prefix + short in migrated else written
        try:
            real = _fence_run_real(match[1], match[2], at, f, value["to_target"] if valid else None)
        except Exception:
            real = None
        if real and isinstance(value, dict) and value == _no_fence(f, value.get("to_target"), match[1], match[2]):
            continue
        if valid and real:
            trusted.append((short, value))
        elif real is False:
            ignore(short)
        else:
            unchecked.append((short, written))
    trusted.sort(key=lambda entry: (timeguard.instant(entry[1]["fenced_at"]), int(entry[1]["run_id"]), int(entry[1]["attempt"])))
    for (older_name, older), (newer_name, newer) in zip(trusted, trusted[1:]):
        if timeguard.instant(older["fenced_at"]) >= timeguard.instant(newer["backup"]["completed_at"]):
            raise deploy.refused("fence-receipts-invalid", "trusted fence receipts " + older_name + " and " + newer_name
                                 + " disagree: the newer fence's backup is not after the older fence; nothing was changed")
    for short, written in unchecked:
        older = trusted and written is not None and written < timeguard.instant(trusted[-1][1]["fenced_at"])
        if not older and not (running is not None and running()):
            raise deploy.refused("fence-receipts-invalid", UNCHECKED.format(name=prefix + short)
                                 + (UNCHECKED_FENCE if running is not None else ""))
        ignore(short)
    return trusted


def _superseded(f, candidate):
    """Azure evidence that the source started after the receipt's fence (6.2.3): (a) the power state is not
    deallocated (the fence confirmed deallocation before fenced_at); else (b) a start logged in the Activity Log since
    its final backup. Stop records and the instance view's deallocated time are never a signal (hosts can write stop
    records; a tag write may move that time, M-H)."""
    if azure.power_state(f) != "deallocated":
        return True
    return _logged_start(f, candidate["vm_id"], candidate["backup"]["completed_at"], now())


def _manifest_names_trusted(job, f, manifest):
    """The committed fence manifest is the newest trusted receipt's, byte for byte (6.2.4); its content, else refuses.

    Authorize holds no login for the source's subscription, so it cannot run the supersede checks; release-source's
    no-start check and the RELEASE manifest cover a start after the fence (see the report's Deviations)."""
    trusted = _trusted_fence_receipts(job, f)
    if trusted:
        short, record = trusted[-1]
        if manifest.get("receipt_blob") == _prefix(f) + short and _fence_manifest(record, _prefix(f) + short) == manifest:
            return record
    raise deploy.refused("move-manifest-invalid", "the committed " + fence_path(f) + " does not name the newest trusted "
                         "fence receipt; commit the manifest of the fence of record")


def _fence(job):
    inputs = _start(job, "fence", mint=True)
    f, t = job.target, inputs["to_target"]
    # Step 1: the move must be able to complete before the live source is fenced.
    prepared = committed(prepare_path(t))
    if (prepared is None or not prepare_manifest_valid(prepared, f, t) or restore.staged_delivery(t) is None
            or TAILNET_DEVICE_HELPER is not True or CUTOVER_HOST_COMMANDS is not True):
        raise deploy.refused("move-prerequisites-unavailable", PREREQUISITES)
    _one_backups_account(f, t)
    if committed(fence_path(f)) is not None:
        raise deploy.refused("phase-finished", "source already fenced")
    state = subscription_state(f)
    job.line("source subscription: " + state)
    run, attempt = job.stamp()
    name = receipts.naming(f, "move-fence", run + "-" + attempt)
    if state in SKIP_STATES:
        # Step 2: no VM call; the latest successful data backup in the vault.
        backup = latest_backup(f)
        manifest = dict(from_target=f, to_target=t, fence_skipped=True, subscription_state=state, vm_id=None, backup=backup,
                        source_approved_sha=None, tailnet_node_id=None, messaging=None, fenced_at=now().isoformat(),
                        receipt_blob=None, run_id=run, attempt=attempt, workflow_sha=job.sha)
        azure.blob_write(f, ops.account(f), "backups", name, _no_fence(f, t, run, attempt), identity="mint")
        return _fence_done(job, manifest, f, t)
    # PR15 (issue 98): only trusted receipts count; the newest one is the fence of record unless Azure shows the source
    # started after it (an aborted fence), and then a fresh fence runs. Read before deploy.prepare starts anything, so
    # this run's own start cannot supersede the receipt it resumes.
    trusted = _trusted_fence_receipts(job, f, running=lambda: azure.power_state(f) != "deallocated")
    if trusted:
        short, candidate = trusted[-1]
        if _superseded(f, candidate):
            job.line("fence receipt " + short + " superseded (source started after " + candidate["fenced_at"] + ")")
        else:
            if now() - timeguard.instant(candidate["fenced_at"]) < ACTIVITY_LAG:
                raise deploy.refused("source-state-unknown", "the fence of record is inside the Activity Log lag, so a "
                                     "start may not be logged yet; retry after 30 minutes")
            if candidate["to_target"] != t:
                raise deploy.refused("phase-finished", "source fenced for another destination")
            azure.blob_write(f, ops.account(f), "backups", name, _no_fence(f, t, run, attempt), identity="mint")
            job.line("fence receipt " + short + " found; re-printing its manifest")
            return _fence_done(job, _fence_manifest(candidate, _prefix(f) + short), f, t)
    # Step 3; the backup window is checked before the VM is touched.
    window = _backup_window(f)
    vm = azure.vm_show(f)
    if vm is None:
        raise context.WorkflowError("invalid-state", "vm-absent")
    approved = vm["tags"].get("sf-approved-sha")
    if not isinstance(approved, str) or not re.fullmatch(SHA, approved):
        raise deploy.refused("source-unauthorized", "the source carries no sf-approved-sha")
    deploy.prepare(job, vm)
    initial = job.power
    runcmd.require_agent(f, None)
    try:
        status_value, _, _, _ = deploy.host_guard(job, vm)
    except context.WorkflowError as exc:
        if deploy.reason_of(exc) == "host-uninitialized" and job.proof is None and initial in ("deallocated", "stopped"):
            job.power = None  # deploy.restore_power would write a stop record with mint
            azure.deallocate(f)
            if azure.power_state(f) != "deallocated":
                job.line("power restore failed; " + deploy.later_stop(f))
        raise
    # PR15 (issue 99): the move restore runs the fence backup's kit, which must record restore evidence. Refused before
    # messaging changes; cleanup restores the source's power state.
    if not restore.evidence_capable(status_value):
        raise deploy.refused("restore-evidence-unsupported", FENCE_EVIDENCE)
    if status_value.get("restore-activate") is not True:
        raise deploy.refused("restore-activate-unsupported", FENCE_ACTIVATE)
    # Step 4: stop the application writers; cleanup deallocates a VM this job started. Messaging off also starts what a
    # pre-stop backup stopped, which the final backup needs. Never start-services: the source would send messages again.
    job.keep_stopped = True
    if deploy._run(f, "sf-messaging-off", ["sfctl", "messaging", "off"]).exit_code:
        raise deploy.refused("fence-failed", "messaging off failed")
    job.line("messaging: off")
    live = azure.vm_show(f)
    if live is None or _identity(live) != _identity(vm):
        raise deploy.refused("vm-identity-changed", "the source VM changed during the fence")
    facts = deploy.deliver(job, vm, canary=True)
    deploy.sas_receipt(job, vm, facts)
    # Step 5.
    backup, op = _final_stop(job, vm, window)
    fenced_at = now().isoformat()
    node = None
    try:
        hostname, _ = _hostname()
        holders = device_holders(hostname)
        owned = [h[0] for h in holders or () if h[2] == f]
        node = owned[0] if len(owned) == 1 and re.fullmatch(NODE, str(owned[0])) else None
    except (context.WorkflowError, IndexError, TypeError, ValueError, KeyError, AttributeError):
        # PR15 6.4.1: a malformed device list records no node; release-source refuses device-ambiguous on it.
        node = None
    # Step 6: the receipt only after the backup and the confirmed deallocation.
    record = dict(from_target=f, to_target=t, vm_id=vm["id"], vm_guid=vm["vmId"], backup=backup, stop_operation_id=op,
                  fenced_at=fenced_at, source_approved_sha=approved, tailnet_node_id=node, messaging="off",
                  fence_skipped=False, subscription_state=state, run_id=run, attempt=attempt, workflow_sha=job.sha)
    azure.blob_write(f, ops.account(f), "backups", name, record, identity="mint")
    _fence_done(job, _fence_manifest(record, name), f, t)


def _fence_done(job, manifest, f, t):
    if not fence_manifest_valid(manifest, f, t):
        raise context.WorkflowError("invalid-state", "fence manifest malformed")
    emit(job, "FENCE", fence_path(f), manifest)
    job.line('NEXT set "status": "fenced" in config/targets/' + f + ".json in the same review")
    job.line("next: " + dispatch("restore", job.inputs, " blob=" + manifest["backup"]["blob"]))


# ---------------------------------------------------------------- restore (6.5, 6.6)

def restore_phase():
    return _run_phase("restore", _restore)


def _restore(job):
    inputs = _start(job, "restore")
    t, f = job.target, inputs["from_target"]
    if not inputs["drill"]:
        manifest = read_manifest(fence_path(f), fence_manifest_valid, f, t)
        if inputs["blob"] != manifest["backup"]["blob"]:
            raise deploy.refused("invalid-input", "blob")
    # Issue 90: PR9's P-S seam before any maintenance, start or other Azure call.
    if restore.staged_delivery(t) is None:
        raise deploy.refused("restore-fetch-unavailable", STAGED_FETCH)
    _one_backups_account(f, t)
    authorize_line = dispatch("authorize", inputs)
    restore._restore(job, dispatch_phase="restore", source_target=f, next_step=dict(
        prepare=dispatch("prepare", inputs), pending=PENDING.format(t=t, f=f, line=authorize_line),
        deferred=DEFERRED.format(line=authorize_line)))


# ---------------------------------------------------------------- authorize (6.7)

def authorize():
    return _run_phase("authorize", _authorize)


def _handoff(job, inputs, sha, tag, guid):
    # The restore phase opened this alert. Close it first: if GitHub does not answer, a repeated run comes here again.
    alerts.resolve("restore-pending", job.target, "restore-" + guid)
    deploy.emit_manifest(job, sha, tag, job.source, (now() + HANDOFF_WINDOW).isoformat())
    if inputs["drill"]:
        stage, cleanup = drill_lines(job.target)
        job.line("next: " + stage)
        job.line("cleanup: " + cleanup)
    else:
        job.line("Owner: complete the handoff of the owner-trust-step alert for " + job.target + " within 24 h")
        job.line("next: " + dispatch("release-source", inputs))


def _restore_evidence(job, status_value, vm, fence):
    """PR15 (issue 99): the destination's kit records a restore of the fence backup on this VM after its creation.

    The record (kit last-restore.json) is the restore job's claim of the backup ID and blob, relayed and recorded by the
    destination host: the same host trust host_guard's restore and backup proofs rely on. Backups and upgrades never
    overwrite it, so it holds for proof backup too."""
    record = status_value.get("last-restore") if isinstance(status_value, dict) else None
    backup = fence["backup"]
    if not restore.evidence_matches(record, backup["backup_id"], backup["blob"], vm):
        raise deploy.refused("move-restore-unproven", RESTORE_UNPROVEN)
    job.line("restore evidence: backup " + backup["backup_id"] + " restored on this VM")


def _authorize(job):
    inputs = _start(job, "authorize", mint=True)
    t, f = job.target, inputs["from_target"]
    # Step 2: S from main's four caller entries for the source.
    sha = single(main_callers(f, job.source))
    if sha is None:
        raise deploy.refused("source-release-unresolved", "the four ops caller entries of " + f + " on main must name one release")
    fence = None
    if not inputs["drill"]:
        fence = read_manifest(fence_path(f), fence_manifest_valid, f, inputs["to_target"])
        if not fence["fence_skipped"] and fence["source_approved_sha"] != sha:
            raise deploy.refused("source-sha-mismatch", SOURCE_SHA)
        if not fence["fence_skipped"]:
            # PR15 (issue 98): an old run-A manifest committed after run B's fence names a superseded receipt.
            _manifest_names_trusted(job, f, fence)
    if job.sha != sha:
        raise deploy.refused("source-sha-mismatch", SOURCE_SHA)
    tag = release_tag(sha, job.source)
    # Step 3.
    vm = azure.vm_show(t)
    if vm is None:
        raise context.WorkflowError("invalid-state", "vm-absent")
    approved = vm["tags"].get("sf-approved-sha")
    if approved == sha:
        if fence is not None:
            # PR15 (issue 99): the re-emission also proves the destination holds the fence backup.
            deploy.prepare(job, vm)
            status_value, _, _, _ = deploy.host_guard(job, vm)
            _restore_evidence(job, status_value, vm, fence)
        deploy.tag_readback(t, {"sf-approved-sha": sha})
        job.line("authorize: already published")
        return _handoff(job, inputs, sha, tag, vm["vmId"])
    if approved:
        raise deploy.refused("destination-authorized-elsewhere", "the destination carries another sf-approved-sha")
    # Step 4.
    deploy.prepare(job, vm)
    status_value, _, _, proof = deploy.host_guard(job, vm)
    if proof not in ("restore", "backup"):
        raise context.WorkflowError("invalid-state", "destination initialization")
    if fence is not None:
        # PR15 (issue 99): for proof restore and proof backup alike (the kit's last-restore.json survives backups).
        _restore_evidence(job, status_value, vm, fence)
    last = status_value.get("last-op") or {}
    done = (last.get("operation") == "upgrade" and last.get("phase") == "healthy-awaiting-handoff"
            and last.get("candidate_sha") == sha)
    if not done and last.get("operation") == "upgrade" and last.get("phase") not in ops.RESOLVED_PHASES:
        raise deploy.refused("previous-upgrade-unresolved", "the destination's last upgrade is unresolved")
    if not done:
        runcmd.require_source(t)  # before a credential, a backup or the upgrade; deploy._run checks again just before the fetch
    deploy.start_services(job, vm, fenced=True)
    if done:
        job.line("upgrade to the source release already awaiting handoff")
        deploy.check_health(job)
    else:
        # Steps 5-7: write SAS to the pinned recipient, the pre-upgrade backup, then the upgrade.
        facts = deploy.deliver(job, vm, canary=False)
        deploy.sas_receipt(job, vm, facts)
        job.line("backup credential delivered")
        deploy.pre_upgrade_backup(job, {"allow_stale_backup": False}, vm, proof)
        deploy.refresh_maintenance(job)
        run, attempt = job.stamp()
        result = deploy._run(t, "sf-upgrade", ["sfctl", "upgrade", sha, "--run-id", run + "-" + attempt])
        alerts.from_kit_stderr(t, result.stderr, key=sha)
        deploy.check_health(job, failed=bool(result.exit_code))
    deploy.scan_host(job, vm)
    # Not deploy.store_address: the upgrade stays open until a finalize, and the operator can still give up the move and
    # go back to an older release. ph-deploy finalize_handoff on this target stores the address.
    journal = (runcmd.kit_status(t) or {}).get("last-op") or {}
    if (journal.get("operation") != "upgrade" or journal.get("phase") != "healthy-awaiting-handoff"
            or journal.get("candidate_sha") != sha):
        raise deploy.refused("deploy-failed", "journal is not healthy-awaiting-handoff for this SHA")
    # Step 8: final pass (rule 18), the tag, the readback.
    tags = azure.vm_tags(t)
    if tags.get("sf-approved-sha") not in (None, sha):
        raise deploy.refused("destination-authorized-elsewhere", "the destination tags changed before the write")
    if single(main_callers(f, job.source)) != sha:
        raise deploy.refused("source-release-unresolved", "the four ops caller entries of " + f + " on main must name one release")
    if fence is not None:
        _restore_evidence(job, runcmd.kit_status(t), vm, fence)
    azure.set_protocol_tags(t, {"sf-approved-sha": sha})
    deploy.tag_readback(t, {"sf-approved-sha": sha})
    job.line("sf-approved-sha published on " + t + ": " + sha)
    job.line(MOVE_JOURNAL_NOTICE)
    _handoff(job, inputs, sha, tag, vm["vmId"])


# ---------------------------------------------------------------- release-source and cutover (6.8)

def release_source():
    return _run_phase("release-source", _release_source)


def _logged_start(f, vm_id, since, end):
    """True when the Activity Log shows a start (STARTS) of vm_id between since and end (shared by release-source and
    the fence's supersede rule). A window older than the 90-day retention, an unreadable log or one at the event cap
    refuses source-state-unknown."""
    if end - timeguard.instant(since) >= ACTIVITY_RETENTION:
        raise deploy.refused("source-state-unknown", "the fence is older than the Activity Log's 90-day retention")
    started = False
    try:
        events = azure.az("monitor", "activity-log", "list", "--resource-id", vm_id, "--start-time",
                          since, "--end-time", end.isoformat(), "--max-events", str(ACTIVITY_MAX_EVENTS),
                          target=f)
        if not isinstance(events, list) or len(events) >= ACTIVITY_MAX_EVENTS:
            raise ValueError()
        for event in events:
            value = event["operationName"]["value"]
            if not isinstance(value, str):
                raise ValueError()
            started |= value.lower() in STARTS
    except Exception:
        raise deploy.refused("source-state-unknown", "the source's Activity Log is unreadable") from None
    return started


def _no_start_since(f, fence):
    """No VM start since the fence, from the Activity Log and the deallocated status time (6.8 step 2).

    The Activity Log window starts at the fence's final backup, not at fenced_at: that point is after the fence's own
    start and before its stop request, so a start and deallocation that ended before fenced_at still shows. The
    fence's own deallocate/action is not in STARTS. The instance view's deallocated time stays compared with fenced_at,
    so the fence's own deallocation never counts as a restart.

    Azure often leaves the deallocated status without a time, so the ProvisioningState times back it: each start or
    deallocate updates them. If the last operation finished after fenced_at and inside the Activity Log's lag, the log
    may not show it yet, so the source's state is unknown until the lag has passed."""
    end = now()
    started = _logged_start(f, fence["vm_id"], fence["backup"]["completed_at"], end)
    try:
        view = azure.az("vm", "get-instance-view", "--ids", fence["vm_id"], target=f)
        fenced_at = timeguard.instant(fence["fenced_at"])
        powers, times = [], []
        for status in view["instanceView"]["statuses"]:
            code = status.get("code")
            if not isinstance(code, str):
                raise ValueError()
            if code.startswith("PowerState/"):
                powers.append(code)
            if code == "PowerState/deallocated" and status.get("time"):
                started |= timeguard.instant(status["time"]) > fenced_at
            if (code.startswith("ProvisioningState/") or code == "PowerState/deallocated") and status.get("time"):
                times.append(timeguard.instant(status["time"]))
    except Exception:
        raise deploy.refused("source-state-unknown", "the source's Activity Log or instance view is unreadable") from None
    # The Activity Log lags by up to ACTIVITY_LAG, so this final instance view must show the source deallocated, and an
    # operation that finished after the fence inside that lag must wait until the log can show it. A start between
    # this read and the device delete stays possible: nothing locks out a direct Azure start. The window is seconds,
    # the source came up with messaging off from the fence, and cutover checks the hostname owner again, so we accept it.
    if len(powers) != 1:
        raise deploy.refused("source-state-unknown", "the source's instance view has no single power state")
    if powers[0] != "PowerState/deallocated":
        started = True
    if started:
        raise deploy.refused("source-started-after-fence", "the source was started after the fence")
    if not times:
        raise deploy.refused("source-state-unknown", "the source's instance view has no operation time")
    latest = max(times)
    if latest > fenced_at and end - latest < ACTIVITY_LAG:
        raise deploy.refused("source-state-unknown",
                             "a source operation finished after the fence inside the Activity Log lag; retry after 30 minutes")
    # A restart that ended before fenced_at cannot show in the instance view, so wait until the log covers the fence too.
    if end - fenced_at < ACTIVITY_LAG:
        raise deploy.refused("source-state-unknown", "the fence is inside the Activity Log lag; retry after 30 minutes")


def _release_checks(job, fence):
    f, t = job.target, job.inputs["to_target"]
    if not fence["fence_skipped"]:
        if config.target(f).get("status") != "fenced" or azure.power_state(f) != "deallocated":
            raise deploy.refused("source-not-fenced", "the source must be fenced and deallocated")
        _no_start_since(f, fence)
        sha = azure.vm_tags(f).get("sf-approved-sha")
        if not isinstance(sha, str) or not re.fullmatch(SHA, sha) or sha != fence["source_approved_sha"]:
            raise deploy.refused("source-unauthorized", "the source's sf-approved-sha must equal the fence manifest's")
    else:
        state = subscription_state(f)
        if state not in RELEASE_STATES:
            raise deploy.refused("source-not-fenced", "the skipped fence needs a disabled, deleted, warned or missing subscription")
        # A skipped fence never turned messaging off, and a Warned subscription can still run the VM. The other release
        # states cannot run it (and their compute API may be unreachable), so only Warned reads the power state.
        if state == "Warned" and azure.power_state(f) not in (None, "deallocated"):
            raise deploy.refused("source-not-fenced", "after a skipped fence the source must be absent or deallocated before its device is released")
        sha = single(main_callers(f, job.source))
        if sha is None:
            raise deploy.refused("source-unauthorized", "the four ops caller entries of " + f + " on main must name one release")
    if not all_equal(main_callers(t, job.source), sha):
        raise deploy.refused("destination-unauthorized", "main's four ops caller entries of " + t + " must equal its sf-approved-sha")
    return sha


def _source_node(holders, hostname, f, t, fence):
    try:
        entries = [(str(node), name, owner) for node, name, owner in holders]
    except (TypeError, ValueError):
        raise deploy.refused("device-ambiguous", "the tailnet device list is malformed") from None
    if any(name == hostname and owner == t for _, name, owner in entries):
        raise deploy.refused("device-ambiguous", "the destination holds the configured hostname")
    owned = [node for node, _, owner in entries if owner == f]
    recorded = fence["tailnet_node_id"]
    if len(owned) > 1 or (recorded is not None and len(owned) == 1 and owned[0] != recorded):
        raise deploy.refused("device-ambiguous", "the source device is not the single recorded node")
    if owned and not re.fullmatch(NODE, owned[0]):
        raise deploy.refused("device-ambiguous", "the tailnet device list is malformed")
    return owned[0] if owned else None


def _names_fence(release, fence):
    """The RELEASE manifest is about this fence, and another run than the fence made it."""
    return (release["fence_run_id"] == fence["run_id"] and release["fence_attempt"] == fence["attempt"]
            and release["backup_id"] == fence["backup"]["backup_id"] and release["fenced_at"] == fence["fenced_at"]
            and release["source_approved_sha"] == fence["source_approved_sha"]
            and (release["run_id"], release["attempt"]) != (fence["run_id"], fence["attempt"]))


def _release_source(job):
    """Two runs after a normal fence (issue 139): the first one proves that the source did not start and prints the RELEASE
    manifest, and the next one deletes the device, only when that manifest is committed. So the proof is never lost: a run
    that dies after the deletion leaves nothing to prove, and cutover reads the device list itself."""
    inputs = _start(job, "release-source")
    f, t = job.target, inputs["to_target"]
    fence = read_manifest(fence_path(f), fence_manifest_valid, f, t)
    release = committed(release_path(f))
    recorded = release_manifest_valid(release, f, t) and _names_fence(release, fence)
    hostname, _ = _hostname()
    _release_checks(job, fence)
    checked_at = now().isoformat()
    # Rule 18: everything again immediately before the deletion.
    _release_checks(job, fence)
    holders = device_holders(hostname)
    if holders is None:
        run, attempt = job.stamp()
        job.line("tailnet device: operator-pending")
        job.line("NOTICE the tailnet device of " + f + " needs deletion by the operator (PR9 P-U follow-up)")
        job.alert("teardown-failed", "The tailnet device of " + f + " needs deletion by the operator (PR9 P-U follow-up).",
                  key="move-device-" + run + "-" + attempt)
        job.line("no RELEASE manifest: re-run release-source once the tailnet device helper exists")
        job.line("next: " + dispatch("release-source", inputs))
        return
    node = _source_node(holders, hostname, f, t, fence)
    if node is None:
        job.line("tailnet device: already absent")
    # PR15 (issue 97): the release evidence cutover requires. A skipped fence prints none (cutover refuses it anyway).
    if not fence["fence_skipped"] and not recorded:
        run, attempt = job.stamp()
        manifest = dict(from_target=f, to_target=t, fence_run_id=fence["run_id"], fence_attempt=fence["attempt"],
                        backup_id=fence["backup"]["backup_id"], fenced_at=fence["fenced_at"],
                        source_approved_sha=fence["source_approved_sha"], checked_at=checked_at, run_id=run,
                        attempt=attempt, workflow_sha=job.sha)
        if not release_manifest_valid(manifest, f, t):
            raise context.WorkflowError("invalid-state", "release manifest malformed")
        emit(job, "RELEASE", release_path(f), manifest)
        if node is not None:
            job.line("tailnet device: not deleted yet; the next release-source run deletes it, once this manifest is on main")
            job.line("next: " + dispatch("release-source", inputs))
            return
    elif node is not None:
        if delete_device(node) is not True:
            raise deploy.refused("device-delete-failed", "the source's tailnet device was not deleted")
        job.line("tailnet device: deleted")
    job.line("next: " + dispatch("cutover", inputs))


def cutover():
    return _run_phase("cutover", _cutover)


def _release_evidence(f, t, fence):
    """PR15 (issue 97): the committed RELEASE manifest of release-source's run for this fence (D1)."""
    release = read_manifest(release_path(f), release_manifest_valid, f, t)
    if not _names_fence(release, fence):
        raise deploy.refused("move-release-invalid", "commit the RELEASE manifest that release-source printed for the fence of "
                             "record in " + fence_path(f) + " (" + release_path(f) + ")")
    return release


def _cutover_checks(job, hostname, sha):
    t = job.target
    holders = device_holders(hostname)
    if holders is None:
        raise deploy.refused("tailnet-device-list-unavailable", "follow-up: a Tailscale device read helper (PR9 P-U)")
    try:
        named = [owner for _, name, owner in holders if name == hostname]
        left = any(owner == job.inputs["from_target"] for _, _, owner in holders)
    except (TypeError, ValueError):
        raise deploy.refused("tailnet-device-list-unavailable", "the tailnet device list is malformed") from None
    if left:
        raise deploy.refused("old-device-present", "the source still has its tailnet device; " + dispatch("release-source", job.inputs))
    if any(owner != t for owner in named):
        raise deploy.refused("old-device-present", "another device holds the configured hostname")
    if len(named) > 1:
        raise deploy.refused("old-device-present", "more than one device holds the configured hostname")
    if named:
        # A resumed cutover (for example after a failed messaging on) already renamed the destination's node.
        job.line("tailnet: destination already holds " + hostname)
    vm = azure.vm_show(t)
    if (vm is None or not isinstance(sha, str) or not re.fullmatch(SHA, sha) or vm["tags"].get("sf-approved-sha") != sha
            or not all_equal(main_callers(t, job.source), sha)):
        raise deploy.refused("destination-unauthorized", "main's four ops caller entries of " + t + " must equal its sf-approved-sha")
    return vm


def _cutover(job):
    inputs = _start(job, "cutover")
    t, f = job.target, inputs["from_target"]
    fence = read_manifest(fence_path(f), fence_manifest_valid, f, t)
    if fence["fence_skipped"]:
        raise deploy.refused("secret-rotation-unavailable", ROTATION)
    _release_evidence(f, t, fence)
    hostname, fqdn = _hostname()
    sha = fence["source_approved_sha"]
    vm = _cutover_checks(job, hostname, sha)  # the final pass immediately before the first host change
    if CUTOVER_HOST_COMMANDS is not True:
        raise deploy.refused("cutover-host-commands-unavailable", HOST_COMMANDS)
    _release_evidence(f, t, fence)  # rule 18: again immediately before the first host change
    restore.prepare(job, vm)
    # set-hostname and messaging need a resolved upgrade journal; authorize leaves it awaiting handoff.
    status = runcmd.kit_status(t)
    if not isinstance(status, dict):
        # Fail closed: an unreadable journal is not a resolved one.
        raise deploy.refused("handoff-unresolved", "the destination's upgrade journal could not be read")
    last = status.get("last-op") or {}
    if last.get("operation") == "upgrade" and last.get("phase") not in ops.RESOLVED_PHASES:
        raise deploy.refused("handoff-unresolved", "the destination's upgrade journal is not complete (issue 83 P-E)")
    if deploy._run(t, "sf-set-hostname", ["sfctl", "set-hostname", fqdn]).exit_code:
        raise deploy.refused("deploy-failed", "set-hostname failed")
    if rename_node(t, hostname) is not True:
        raise deploy.refused("deploy-failed", "the tailnet node rename failed")
    holders = device_holders(hostname)
    if not holders or any(owner != t for _, name, owner in holders if name == hostname) or not any(
            name == hostname for _, name, _ in holders):
        raise deploy.refused("deploy-failed", "MagicDNS does not show the destination under the configured hostname")
    job.line("MagicDNS: " + fqdn + " is " + t)
    deploy.check_health(job)
    # The manifest is checked before messaging goes on; cutover_at is set once messaging is on.
    run, attempt = job.stamp()
    manifest = dict(from_target=f, to_target=t, sha=sha, cutover_at=now().isoformat(), run_id=run, attempt=attempt,
                    workflow_sha=job.sha)
    if not cutover_manifest_valid(manifest, f, t):
        raise context.WorkflowError("invalid-state", "cutover manifest malformed")
    try:
        if deploy._run(t, "sf-messaging-on", ["sfctl", "messaging", "on"]).exit_code:
            raise deploy.refused("deploy-failed", "messaging on failed")
        job.line("messaging: on")
        deploy.check_health(job)
    except BaseException:
        # No cutover manifest on failure, so messaging must not stay on beside a source that may start again.
        try:
            off = deploy._run(t, "sf-messaging-off", ["sfctl", "messaging", "off"]).exit_code == 0
        except Exception:
            off = False
        if off:
            job.line("messaging: off after a failed cutover")
        else:
            job.line("messaging off failed; operator must turn it off")
            job.alert("deploy-failed", "Cutover to " + t + " failed and messaging could not be turned off. Turn it off on "
                      + t + " before starting " + f + " again.", key="move-cutover-messaging-" + t)
        raise
    manifest["cutover_at"] = now().isoformat()
    job.alert("restore-pending", CHECKLIST.format(t=t), key="move-cutover-" + run + "-" + attempt)
    if not cutover_manifest_valid(manifest, f, t):
        raise context.WorkflowError("invalid-state", "cutover manifest malformed")
    emit(job, "CUTOVER", cutover_path(t), manifest)
    job.line('NEXT set "default_target": "' + t + '" in config/instance.tfvars.json in the same review')
    job.line("next: " + decommission_line(inputs))


# ---------------------------------------------------------------- decommission (6.9)

FENCE_RECEIPT_MATCH = ("from_target", "to_target", "vm_id", "backup", "run_id", "attempt", "workflow_sha")


def fenced_vm(job, f, fence):
    """(vm_id, vm_guid) of the fenced VM from its vault fence receipt, read through _trusted_fence_receipts (its oldest
    blob version, content checks and a successful ph-move fence run); the committed manifest must name the newest one.

    The committed manifest alone is not proof of a fence: it holds only the ARM ID, which a VM rebuilt under the same
    name keeps, so the receipt's vm_guid ties the destroy to the fenced instance."""
    try:
        record = _manifest_names_trusted(job, f, fence)
        if (any(record.get(key) != fence[key] for key in FENCE_RECEIPT_MATCH) or record.get("fence_skipped") is not False
                or config.guid(record["vm_guid"]) != record["vm_guid"]):
            raise ValueError()
    except context.WorkflowError as exc:
        if deploy.reason_of(exc) == "fence-receipts-invalid":
            raise
        raise deploy.refused("move-manifest-invalid", "the vault fence receipt is missing, untrusted or differs from "
                             + fence_path(f)) from None
    except (KeyError, TypeError, ValueError, AttributeError):
        raise deploy.refused("move-manifest-invalid", "the vault fence receipt is missing, untrusted or differs from "
                             + fence_path(f)) from None
    return fence["vm_id"], record["vm_guid"]


def _decommission_checks(job):
    inputs = _start(job, "decommission", mint=True)
    f, t = job.target, inputs["to_target"]
    # Closed until the move host commands and a recovery hold for the destroy window exist (the flag-flip follow-up).
    if TAILNET_DEVICE_HELPER is not True or CUTOVER_HOST_COMMANDS is not True:
        raise deploy.refused("move-prerequisites-unavailable", DECOMMISSION_HOLD)
    fence = read_manifest(fence_path(f), fence_manifest_valid, f, t)
    if fence["fence_skipped"]:
        # No valid cutover follows a skipped fence (cutover refuses it), and it fenced no VM.
        raise deploy.refused("secret-rotation-unavailable", ROTATION)
    cut = read_manifest(cutover_path(t), cutover_manifest_valid, f, t)
    days = ops.configured(f, "decommission_after_days", 7)
    earliest = timeguard.instant(cut["cutover_at"]) + timedelta(days=days)
    if now() < earliest:
        raise deploy.refused("decommission-too-early", "not before " + earliest.isoformat())
    if config.instance().get("default_target") != t:
        raise deploy.refused("cutover-not-effective", "commit the cutover manifest's default switch first")
    if not all_equal(main_callers(t, job.source), cut["sha"]):
        raise deploy.refused("destination-unauthorized", "main's four ops caller entries of " + t + " must equal the cutover SHA")
    if fence["messaging"] != "off":
        raise deploy.refused("move-manifest-invalid", fence_path(f))
    job.expected_vm = fenced_vm(job, f, fence)
    job.line("decommission checks passed; the ph-teardown destroy protocol follows")


def decommission():
    """Pre-checks under a MoveJob; the destroy protocol after it, outside any MoveJob wrapper (one alert per failure)."""
    job = _run_phase("decommission", _decommission_checks)
    inputs = job.inputs
    teardown.run_destroy_protocol(job.target, inputs["backup_receipt"] or None, confirm=inputs["confirm"],
                                  confirm_destroy=inputs["confirm_destroy"], expected_vm=job.expected_vm)
