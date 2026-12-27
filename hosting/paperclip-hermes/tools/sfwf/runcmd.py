"""Managed Run Command with contract-driven agent and exact kit argv allowlists."""

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import shlex
import time

from . import callers, context, envelope, selfref, timeguard

# `current` links to the kit directory inside the active kit-<sha> checkout, not to the checkout root.
KIT = "/opt/software-factory/current"
# The same pattern as the kit's vm_id (kit-control.py INSTALL_SETTINGS), so without the parentheses that Azure allows.
ARM_VM = (r"(?ai:(?=.{1,512}$)/subscriptions/[0-9a-f-]{36}/resourceGroups/[a-z0-9_.-]+"
          r"/providers/Microsoft\.Compute/virtualMachines/[a-z0-9_.-]+)")
SAFE_PATH = r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+"
NAME = r"[a-z0-9][a-z0-9-]{0,30}"
OP_ID = r"[A-Za-z0-9_-]{1,255}"
# Issue 83 P-S: the agent-verified checkout of the workflow SHA, which may differ from the activated kit.
VERSIONED_SFCTL = r"/opt/software-factory/kit-[0-9a-f]{40}/hosting/paperclip-hermes/kit/sfctl"
# PR15 (issue 99): restore.sh's evidence flags. The blob is restore.BLOB's or vaultmove.MIGRATED's shape (copied: both
# import this module).
RESTORE_BLOB = r"backups/(?:paperclip-hermes-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.tar|migrated/[0-9a-f]{64})\.age"
RESTORE_EVIDENCE = ("--backup-id", "--blob", "--vm-id")
# The flags of sfctl configure-install in their only order. The kit repeats these checks (kit-control.py INSTALL_SETTINGS).
INSTALL_SETTINGS = {
    "--target": NAME, "--vm-id": ARM_VM,
    "--timezone": r"[A-Za-z][A-Za-z0-9_+-]{0,31}(?:/[A-Za-z0-9_+-]{1,32}){0,2}",
    "--shutdown-time": r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",
    "--apps": r"paperclip|hermes|paperclip,hermes",
    "--fixture-repository": r"(?!owner/fixture-repository$)[A-Za-z0-9][A-Za-z0-9_-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}",
    "--hermes-model": r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}"}
# Only for another provider than OpenAI, after the flags above and in this order. --hermes-azure-resource goes with
# azure-openai only.
INSTALL_PROVIDER_SETTINGS = {"--hermes-provider": r"openai|azure-openai|anthropic",
                             "--hermes-azure-resource": r"[a-z0-9][a-z0-9-]{0,61}[a-z0-9]"}
# Azure can end the operation minutes after the script: one report shows 5 minutes for scripts of 3 seconds. The CLI waits
# for the operation, so its calls get this much more time than the script. Nothing on the host runs longer for it.
# https://learn.microsoft.com/en-us/answers/questions/6040878/linux-managed-run-command-approximately-five-minut
GRACE, POLL = 600, 30
# Azure returns only the last 4096 bytes of the output.
OUTPUT_LIMIT, STATUS_CUT = 4096, "The answer of sfctl status is longer than the 4 KB that Azure returns"
# Self-test 1: this script is no program of the kit or the agent, it only reads. It searches the files of the Azure agent for
# the last 48 characters of the parameter, which are a random value. The value reaches grep over a pipe, so it is in no argument
# list. The output is the SHA-256 of the value and the exit code of grep: 0 found, 1 not found, 2 the search failed.
# A file that goes away during the search also gives 2, so there are three attempts.
ECHO_CHECK = "sf-echo-check"
ECHO_SCRIPT = """set -eu
test "${#ciphertext}" -ge 48
sum=$(printf '%s' "$ciphertext" | tail -c 48 | sha256sum | cut -c 1-64)
for attempt in 1 2 3; do
  found=0
  printf '%s' "$ciphertext" | tail -c 48 | grep -rqaF -f - /var/lib/waagent || found=$?
  test "$found" = 2 || break
  sleep 5
done
echo "$sum $found"
"""
# Issue 58: while set, the seconds a host command may run, from the seconds it asks for (limited()).
_LIMIT = None


class RunCommandTransportError(RuntimeError):
    pass


@contextmanager
def limited(limit):
    """Every host command inside the block runs for at most limit(<the seconds it asks for>) seconds."""
    global _LIMIT
    previous, _LIMIT = _LIMIT, limit
    try:
        yield
    finally:
        _LIMIT = previous


def contract():
    # Read from this checkout, which the canonical fragment places under sf/.
    return json.loads((Path(__file__).resolve().parents[2] / "terraform/modules/host/bootstrap/contract.json").read_text())


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str = ""
    cleanup_failed: bool = False

    @property
    def outcome(self):
        mapping = contract()["runtime_outcome"]
        return mapping.get(str(self.exit_code), mapping["unknown"])


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _flags(args, patterns, required=()):
    found = {}
    index = 0
    while index < len(args):
        key = args[index]
        if key not in patterns or key in found:
            raise ValueError("disallowed or duplicate flag")
        pattern = patterns[key]
        if pattern is None:
            found[key] = True
            index += 1
        else:
            if index + 1 >= len(args) or not _matches(pattern, args[index + 1]):
                raise ValueError("invalid flag value")
            found[key] = args[index + 1]
            index += 2
    if any(key not in found for key in required):
        raise ValueError("required flag missing")
    return found


def validate(argv, mode="normal", *, canary=False):
    if mode not in ("normal", "recovery") or not isinstance(argv, (list, tuple)) or not argv or any(not isinstance(a, str) for a in argv):
        raise ValueError("invalid command")
    argv = list(argv)
    c = contract()
    if argv[0] in ("sf-host-agent", c["path"]):
        args = argv[1:]
        if args in (["recipient"], ["status"]):
            pass
        elif len(args) in (2, 3) and args[0] == "fetch" and _matches(r"[0-9a-f]{40}", args[1]) and (len(args) == 2 or args[2] == "--prepare-only"):
            pass
        else:
            raise ValueError("agent argv refused")
        return [c["path"], *args], c["max_runtime_seconds"][args[0]] + 120, "agent"
    if argv == [ECHO_CHECK]:
        if mode == "recovery":
            raise ValueError("command refused in recovery")
        return argv, 600, "check"
    if argv == ["bash", KIT + "/bootstrap.sh", "--non-interactive", "/data"]:
        if mode == "recovery":
            raise ValueError("initialization refused in recovery")
        return argv, 7200, "kit"
    versioned = _matches(VERSIONED_SFCTL, argv[0])
    if argv[0] in ("sfctl", KIT + "/sfctl") or versioned:
        args = argv[1:]
        if not args:
            raise ValueError("sfctl command required")
        command = args[0]
        if versioned and command != "fetch-staged":
            raise ValueError("a versioned kit runs only fetch-staged")
        if mode == "recovery" and command not in ("status", "health", "set-backup-credential", "rollback", "recover"):
            raise ValueError("command refused in recovery")
        if command in ("status", "health", "tailnet-node", "configure-host", "start-services", "set-backup-credential",
                       "restore-key-ephemeral", "restore-abort", "restore-check"):
            if len(args) != 1 or mode == "recovery" and command == "set-backup-credential" and not canary:
                raise ValueError("exact argv or recovery canary required")
        elif command == "upgrade":
            if len(args) != 4 or not _matches(r"[0-9a-f]{40}", args[1]) or args[2] != "--run-id" or not _matches(OP_ID, args[3]):
                raise ValueError("invalid upgrade argv")
        elif command == "complete-upgrade":
            # Issue 83 P-E: ends the rollback window; deploy.complete_journal pins the calling job.
            if len(args) != 4 or not _matches(r"[0-9a-f]{40}", args[1]) or args[2] != "--operation-id" or not _matches(r"[0-9a-f]{64}", args[3]):
                raise ValueError("invalid complete-upgrade argv")
        elif command == "fetch-staged":
            # Issue 83 P-S: exact flag order; the read SAS arrives only as a protected ciphertext.
            keys = ("--account", "--name", "--sha256")
            if len(args) != 7 or tuple(args[1::2]) != keys:
                raise ValueError("invalid fetch-staged argv")
            _flags(args[1:], {"--account": r"[a-z0-9]{3,24}", "--name": NAME + r"-[0-9]{1,20}-[0-9]{1,6}",
                              "--sha256": r"[0-9a-f]{64}"}, keys)
        elif command == "join-receipt":
            # Issue 83 P-F: exact flag order; the receipt carries no secret.
            keys = ("--policy-sha256", "--applied-policy-sha256", "--run-id")
            if len(args) != 7 or tuple(args[1::2]) != keys:
                raise ValueError("invalid join-receipt argv")
            _flags(args[1:], {"--policy-sha256": r"[0-9a-f]{64}", "--applied-policy-sha256": r"[0-9a-f]{64}", "--run-id": OP_ID}, keys)
        elif command == "configure-install":
            # The settings of a first install: exact flag order, no secret. RunCommand.run also ties it to this VM.
            patterns = INSTALL_SETTINGS | INSTALL_PROVIDER_SETTINGS
            if len(args) not in (15, 17, 19) or tuple(args[1::2]) != tuple(patterns)[:len(args) // 2]:
                raise ValueError("invalid configure-install argv")
            flags = _flags(args[1:], patterns, INSTALL_SETTINGS)
            if (flags.get("--hermes-provider") == "azure-openai") != ("--hermes-azure-resource" in flags):
                raise ValueError("invalid configure-install argv")
        elif command in ("rollback", "recover"):
            if args != [command]:
                _flags(args[1:], {"--point": SAFE_PATH}, ("--point",))
        elif command == "set-hostname":
            if len(args) != 2 or not _matches(r"[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net", args[1]):
                raise ValueError("invalid hostname argv")
        elif command == "messaging":
            if args not in ([command, "on"], [command, "off"]):
                raise ValueError("invalid messaging argv")
        elif command == "join-tailnet":
            _flags(args[1:], {"--policy-receipt": SAFE_PATH}, ("--policy-receipt",))
        else:
            raise ValueError("sfctl command refused")
        return [argv[0] if versioned else KIT + "/sfctl", *args], 7200, "kit"
    if argv[0] in ("backup.sh", KIT + "/backup.sh"):
        if mode == "recovery":
            if len(argv) not in (5, 9) or argv[1:4] != ["--reason", "pre-stop", "--stop-operation-id"] or not _matches(OP_ID, argv[4]):
                raise ValueError("exact recovery pre-stop argv required")
            if len(argv) == 9 and (argv[5] != "--target" or not _matches(NAME, argv[6]) or argv[7] != "--vm-id" or not _matches(ARM_VM, argv[8])):
                raise ValueError("paired target and ARM VM ID required")
        else:
            flags = _flags(argv[1:], {"--env-file": SAFE_PATH, "--local-dir": SAFE_PATH, "--recipient": envelope.RECIPIENT,
                "--project": r"[A-Za-z0-9_-]{1,63}", "--work-dir": SAFE_PATH, "--canary": None,
                "--reason": r"nightly|pre-stop|pre-upgrade|canary|final", "--target": NAME, "--vm-id": ARM_VM, "--stop-operation-id": OP_ID})
            if ("--target" in flags) != ("--vm-id" in flags) or flags.get("--reason") == "pre-stop" and "--stop-operation-id" not in flags:
                raise ValueError("backup correlation required")
        return [KIT + "/backup.sh", *argv[1:]], 7200, "kit"
    if argv[0] in ("restore.sh", KIT + "/restore.sh") and mode == "normal":
        flags = _flags(argv[1:], {"--fenced": None, "--archive": SAFE_PATH, "--identity": SAFE_PATH, "--target": SAFE_PATH,
            "--project": r"[A-Za-z0-9_-]{1,63}", "--hostname": r"[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net",
            "--work-dir": SAFE_PATH, "--verify-only": None, "--staged": None, "--activate": None,
            "--backup-id": r"[0-9a-f]{32}", "--blob": RESTORE_BLOB, "--vm-id": ARM_VM},
            ("--fenced", "--archive", "--identity", "--target"))
        # PR15 (issue 99): the restore evidence flags go together or not at all (kit last-restore.json).
        if len({key in flags for key in RESTORE_EVIDENCE}) != 1:
            raise ValueError("restore evidence flags go together")
        # A verify-only restore imports nothing, so it never carries restore evidence.
        if "--verify-only" in flags and ("--backup-id" in flags or "--activate" in flags):
            raise ValueError("restore evidence and activation need a real restore")
        return [KIT + "/restore.sh", *argv[1:]], 7200, "kit"
    raise ValueError("command refused")


class RunCommand:
    def __init__(self, target, name, mode="normal", *, identity=None):
        context.require_host(target)
        if not _matches(r"[A-Za-z0-9_-]{1,64}", name) or mode not in ("normal", "recovery"):
            raise ValueError("invalid run-command resource")
        self.target, self.name, self.mode = target, name, mode
        self.identity = identity

    def run(self, argv, *, protected=None, canary=False, answers=None):
        """answers: a list that gets what Azure answers to the create and show calls, for self-test 1."""
        context.require_host(self.target)
        command, timeout, kind = validate(argv, self.mode, canary=canary)
        if protected is not None and not isinstance(protected, envelope.Ciphertext):
            raise ValueError("protected parameters accept only Ciphertext")
        accepts = (kind == "check" or command[:2] in ([KIT + "/sfctl", "set-backup-credential"], [KIT + "/sfctl", "join-tailnet"])
                   or kind == "kit" and command[0].endswith("/sfctl") and command[1] == "fetch-staged")
        if (protected is not None) != accepts:
            raise ValueError("ciphertext required only for delivery commands")
        install = command[1:2] == ["configure-install"]
        if install and command[3] != self.target:
            raise ValueError("configure-install names another target")
        if _LIMIT is not None:
            timeout = _LIMIT(timeout)
        from . import azure, config
        host = config.host(self.target)
        vm = azure.vm_show(self.target)
        if vm is None:
            raise RunCommandTransportError("VM absent")
        if install and command[5] != vm["id"]:
            raise ValueError("configure-install names another VM")
        common = ["--subscription", host["subscription_id"], "--resource-group", host["resource_group_name"],
                  "--vm-name", vm["id"].rsplit("/", 1)[1], "--name", self.name]
        script = "set -eu\n"
        if kind == "kit":
            home = command[0].rsplit("/", 1)[0] if _matches(VERSIONED_SFCTL, command[0]) else KIT
            script += "KIT=" + shlex.quote(home) + '\ncd "$KIT"\n'
        if kind == "check":
            script = ECHO_SCRIPT
        elif protected:
            script += 'printf \'%s\' "$ciphertext" | base64 --decode | ' + shlex.join(command) + "\n"
            if canary:
                # The host may have no config.json with its identity yet.
                script += shlex.join([KIT + "/backup.sh", "--canary", "--target", self.target, "--vm-id", vm["id"]]) + "\n"
        else:
            script += "exec " + shlex.join(command) + "\n"
        # https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command-managed
        # Without --location the CLI reads the resource group first, a right that the host operator roles do not have.
        args = ["vm", "run-command", "create", *common, "--location", vm["location"], "--script", script,
                "--timeout-in-seconds", str(timeout), "--async-execution", "false"]
        if protected:
            # name=value, never JSON: the CLI splits each item at its first "=" and names an item without one argN.
            args += ["--protected-parameters", "ciphertext=" + base64.b64encode(protected.data).decode("ascii")]
        completed = None
        failure = "managed run-command produced no result"
        started, end = azure._utcnow().replace(microsecond=0), time.monotonic() + timeout + GRACE
        try:
            late = False
            try:
                created = azure.az(*args, target=self.target, identity=self.identity, timeout=timeout + GRACE)
                if answers is not None:
                    answers.append(created)
            except Exception:
                # The script may have run all the same, or still run: the call also fails when its token ends.
                late = True
            while True:
                result = azure.az("vm", "run-command", "show", *common, "--expand", "instanceView", target=self.target, identity=self.identity)
                if answers is not None:
                    answers.append(result)
                view = result.get("instanceView", result.get("properties", {}).get("instanceView"))
                if late and timeguard.instant(view["startTime"]) < started:
                    raise ValueError("the result of an earlier command of this name, whose removal failed")
                if not late or view.get("executionState") != "Running" or time.monotonic() >= end:
                    break
                time.sleep(POLL)
            # Any other state, such as Running, has no final exit code.
            if not isinstance(view, dict) or view.get("executionState") not in ("Succeeded", "Failed") or type(view.get("exitCode")) is not int or not isinstance(view.get("output"), str):
                failure = "no instanceView result"
                raise RunCommandTransportError(failure)
            completed = CommandResult(view["exitCode"], view["output"], view.get("error", ""))
        except RunCommandTransportError:
            raise
        except Exception:
            failure = "managed run-command transport failed"
            raise RunCommandTransportError(failure) from None
        finally:
            try:
                azure.az("vm", "run-command", "delete", *common, "--yes", target=self.target, identity=self.identity, timeout=GRACE)
            except Exception:
                if completed is None:
                    # Keep the original failure visible: the leftover resource is the extra fact.
                    raise RunCommandTransportError(
                        failure + "; cleanup also failed, the run-command resource may be left behind") from None
                completed = CommandResult(completed.exit_code, completed.stdout, completed.stderr, cleanup_failed=True)
                logging.getLogger(__name__).error(
                    "Managed run-command cleanup failed for %s/%s; reconcile the leftover resource; do not repeat the completed command",
                    self.target, self.name)
        return completed


def require_source(target):
    """Before each kit fetch: the host must fetch from the repository that this job's workflow runs from.

    cloud-init writes the host's source once, when the VM is created, so a mismatch needs a new VM. An agent from before
    this setting reports no `source` and can fetch only from upstream; `null` means that the host's file is not usable.
    """
    status, _ = agent(target, "status")
    if status.get("source", callers.SOURCE) != selfref.verify()["workflow_repository"]:
        raise context.WorkflowError("refused", "source-mismatch", "the host does not fetch its kit from this workflow's "
                                    "repository; use the workflows of the host's repository, or rebuild the host")


def agent(target, command, *args, activity_id=None):
    if activity_id is not None and (command not in ("status", "recipient") or not _matches(r"[0-9a-f]{32}", activity_id)):
        raise ValueError("invalid agent activity marker")
    if command == "fetch":
        require_source(target)
    name = "sf-agent-" + command + ("-" + activity_id if activity_id else "")
    # Pinning watermarks must be written by the deploy identity, even if another
    # permitted identity also has a session in this job.
    result = RunCommand(target, name, identity="deploy" if activity_id else None).run(["sf-host-agent", command, *args])
    if result.exit_code:
        raise context.WorkflowError("agent-unavailable" if command == "recipient" else result.outcome, "agent " + command)
    if command == "recipient":
        line = result.stdout.removesuffix("\n")
        if not re.fullmatch(contract()["commands"]["recipient"]["stdout"], line):
            raise context.WorkflowError("agent-unavailable", "recipient stdout")
        return line
    if command == "status" and len(result.stdout.encode()) > contract()["status_max_bytes"]:
        raise context.WorkflowError("agent-unavailable", "status too large")
    try:
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError()
    except ValueError:
        raise context.WorkflowError("agent-unavailable", "agent JSON required") from None
    return (value, result.stdout) if command == "status" else value


def readiness(status, expected_agent_sha256=None):
    if not isinstance(status, dict):
        raise context.WorkflowError("agent-unavailable", "status object required")
    cloud = status.get("cloud_init")
    if cloud in ("running", "unknown"):
        raise context.WorkflowError("retry-later", "cloud-init not ready")
    if cloud != "done" or status.get("delivery_key") == "missing":
        raise context.WorkflowError("agent-unavailable", "cloud-init or delivery key")
    if status.get("delivery_key") != "ok":
        raise context.WorkflowError("agent-unavailable", "unsafe delivery key")
    if expected_agent_sha256 is not None and status.get("agent_sha256") != expected_agent_sha256:
        raise context.WorkflowError("refused", "agent digest mismatch")


def require_agent(target, expected_agent_sha256):
    value, _ = agent(target, "status")
    readiness(value, expected_agent_sha256)
    return value


def json_line(result):
    if result.exit_code:
        return None
    objects = []
    for line in result.stdout.splitlines():
        try:
            value = json.loads(line)
            if isinstance(value, dict):
                objects.append(value)
        except ValueError:
            pass
    return objects[0] if len(objects) == 1 else None


def kit_status(target):
    result = RunCommand(target, "sf-kit-status").run(["sfctl", "status"])
    value = json_line(result)
    # A status that lost its start is no JSON. None would then read as a host without a status, so without data.
    if value is None and not result.exit_code and len(result.stdout.encode()) >= OUTPUT_LIMIT - 16:
        raise context.WorkflowError("agent-unavailable", STATUS_CUT, "The host answers, but its state cannot be read. Report it.")
    return value


def health(target, *, unhealthy=False):
    """The report of a healthy host, else None. unhealthy=True also returns the report of an unhealthy one: None is then no answer."""
    result = RunCommand(target, "sf-kit-health").run(["sfctl", "health"])
    if unhealthy and result.exit_code == 1:  # sfctl health ends with 1 after "healthy": false
        report = json_line(CommandResult(0, result.stdout))
        return report if report is not None and report.get("healthy") is False else None
    return json_line(result)


def host_initialized(status, vm_resource_id, vm_time_created):
    try:
        if isinstance(status, str):
            status = json.loads(status)
        if not isinstance(status, dict) or not _matches(ARM_VM, vm_resource_id):
            return None
        created = timeguard.instant(vm_time_created)
        backup = status.get("last-backup")
        if isinstance(backup, dict) and backup.get("success") is True and backup.get("data_backup") is True and isinstance(backup.get("vm_id"), str) and backup["vm_id"].lower() == vm_resource_id.lower():
            try:
                if timeguard.instant(backup.get("completed_at")) >= created:
                    return "backup"
            except (ValueError, TypeError):
                pass
        # The kit records a restore just before its journal completes; until then its recovery undoes the restore.
        service = status.get("service-op")
        if isinstance(service, dict) and service.get("operation") == "restore" and service.get("phase") != "complete":
            return None
        operation = status.get("last-op")
        if isinstance(operation, dict) and operation.get("operation") == "restore" and operation.get("phase") == "complete" and timeguard.instant(operation.get("completed_at")) >= created:
            return "restore"
    except (ValueError, TypeError):
        pass
    return None
