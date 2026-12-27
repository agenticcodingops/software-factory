"""Azure CLI transport, host guards and instance-bound recipient pinning."""

import base64
from datetime import timedelta, datetime, timezone
import email.utils
import gzip
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import uuid
import xml.etree.ElementTree

from . import claims, config, context, envelope, timeguard

LOGINS = {}
TAG_WRITERS = {
    "sf-approved-sha": ("ph-deploy.yml", "ph-move.yml"),
    "sf-recovery-sha": ("ph-deploy.yml", "ph-move.yml"),
    "sf-recovery-until": ("ph-deploy.yml", "ph-move.yml"),
}
PIN_JOBS = {("ph-deploy.yml", "deploy", "production"): "first-install",
            ("ph-restore.yml", "rebuild", "production"): "rebuild",
            ("ph-move.yml", "prepare", "production"): "move-prepare"}
# Issue 83 P-L: only ph-deploy removes recovery tags. ph-move is excluded on purpose: its authorize writes none.
RECOVERY_REMOVER_JOBS = {("ph-deploy.yml", "deploy", "production")}
RECOVERY_TAGS = ("sf-recovery-sha", "sf-recovery-until")
# Only an approved ph-deploy run may move the date after which ph-ops stops the host; never a schedule or ph-power.
EXPIRY_JOBS = {("ph-deploy.yml", "deploy", "production")}
# The tags that the tools write: every host plan passes their live values through (terraform.host_plan).
PROTOCOL = (*TAG_WRITERS, "sf-delivery-recipient", "sf-maintenance-until", "expires", "sf-public-ip")
SIZE_NAME = r"[A-Za-z0-9_-]{1,80}"
def live_tags(tags):
    """The tags of the tools, each in the spelling that Azure returns: Azure compares tag names without their case.

    https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/tag-resources
    """
    return {key: value for key, value in tags.items() if key.lower() in PROTOCOL}


def expires(tags):
    """The expires tag in any spelling; None when it is missing or present twice."""
    values = [value for key, value in tags.items() if key.lower() == "expires"]
    return values[0] if len(values) == 1 else None


WATERMARK_READS, WATERMARK_INTERVAL = 40, 30  # 20 minutes, as teardown.py waits for the same Activity Log
SAS_VERSION = "2023-11-03"  # The kit's sas_url and read_sas_url refuse every other version.
# GitHub's assertion lives 300 seconds. A session older than this gets a new one before its next use, so that a CLI call
# still has two minutes to ask for a token of a scope that it did not use before.
SESSION, SESSION_SECONDS = "sf-session.json", 180


def _login_entry(target, identity=None, side="target"):
    identities = (identity,) if identity else (("mint", "ops", "restore", "plan", "deploy") if side == "vault" else ("deploy", "ops", "restore", "plan"))
    for identity in identities:
        entry = LOGINS.get((target, identity, side))
        if entry:
            entry = LOGINS[(target, identity, side)] = _renewed(identity, side, entry)
            return entry
        key = "SF_AZURE_" + target.upper().replace("-", "_") + "_" + identity.upper() + "_" + side.upper()
        directory = os.environ.get(key + "_DIR")
        client = os.environ.get(key + "_CLIENT_ID")
        if directory and client:
            path = Path(directory)
            metadata = path.lstat()
            if (not path.is_absolute() or not stat.S_ISDIR(metadata.st_mode)
                    or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700
                    or config.guid(client) != config.client_id(target, identity, side)):
                raise context.WorkflowError("invalid-state", "unsafe Azure session directory")
            entry = _renewed(identity, side, {"directory": directory, "client_id": client})
            os.environ[key + "_DIR"] = entry["directory"]
            return entry
    raise context.WorkflowError("invalid-request", "Azure login required")


def _cli_login(identity, side, client, tenant):
    """Sign the CLI in with a new GitHub assertion, in a directory of its own. Returns the directory."""
    directory = tempfile.mkdtemp(prefix="sf-azure-" + identity + "-" + side + "-", dir=os.environ.get("RUNNER_TEMP"))
    env, started = dict(os.environ, AZURE_CONFIG_DIR=directory), time.time()
    # @- makes the CLI read the assertion from stdin, as azure/login does, so no process list shows it.
    # https://learn.microsoft.com/en-us/cli/azure/use-azure-cli-successfully-tips
    result = subprocess.run(["az", "login", "--service-principal", "--username", client,
        "--tenant", tenant, "--federated-token", "@-", "--allow-no-subscriptions",
        "--output", "none", "--only-show-errors"], env=env, input=claims.request_token().encode("ascii"),
        capture_output=True, timeout=120)
    if result.returncode:
        raise context.WorkflowError("login-failed")
    (Path(directory) / SESSION).write_text(json.dumps({"client_id": client, "tenant": tenant, "at": started}), encoding="ascii")
    return directory


def _renewed(identity, side, entry):
    """The session, signed in again when its assertion is old. The identity stays the one that login() checked.

    The CLI keeps the assertion of `az login` and sends it again for each token that it does not hold: for a scope at its
    first use, and for every scope once its token ends, 60 to 90 minutes after it was issued. A job runs for up to 330
    minutes, so tokens taken right after the login would not last. A new directory also starts without cached tokens, so
    a long call begins with a new one.
    https://github.com/Azure/azure-cli/blob/azure-cli-2.93.0/src/azure-cli-core/azure/cli/core/auth/identity.py
    https://learn.microsoft.com/en-us/entra/identity-platform/access-tokens#token-lifetime
    """
    try:
        session = json.loads((Path(entry["directory"]) / SESSION).read_text(encoding="ascii"))
    except FileNotFoundError:
        return entry
    if 0 <= time.time() - session["at"] < SESSION_SECONDS or isinstance(sys.exc_info()[1], (KeyboardInterrupt, SystemExit)):
        return entry  # A cancelled step cleans up in seconds: no time for a sign-in.
    try:
        directory = _cli_login(identity, side, session["client_id"], session["tenant"])
    except Exception:
        # The tokens that the session holds may still serve this call. If they do not, the call itself fails.
        print("Azure sign-in of " + identity + " (" + side + ") not renewed; the next call uses the tokens it still has")
        return entry
    return dict(entry, directory=directory)


def az(*args, target=None, identity=None, side="target", timeout=120, input=None):
    if target is not None and args and args[0] in ("vm", "tag"):
        context.require_host(target)
    env = dict(os.environ)
    if target is not None:
        env["AZURE_CONFIG_DIR"] = _login_entry(target, identity, side)["directory"]
    try:
        result = subprocess.run(["az", *args, "--output", "json", "--only-show-errors"], env=env,
                                input=input, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise context.WorkflowError("azure-error", "CLI request timed out") from None
    if result.returncode:
        raise context.WorkflowError("azure-error", "CLI request failed")
    try:
        return json.loads(result.stdout) if result.stdout.strip() else None
    except ValueError:
        raise context.WorkflowError("azure-error", "invalid CLI JSON") from None


def login(identity, side):
    target = os.environ["SF_TARGET"]
    if identity not in os.environ.get("SF_IDENTITIES", "").split() or side not in ("vault", "target"):
        raise context.WorkflowError("invalid-request", "identity not held")
    context.trusted(identity, os.environ["SF_WORKFLOW"])
    client = config.client_id(target, identity, side)
    tenant = config.target(target)["tenant"] if side == "target" else config.vault_for(target)["vault_tenant_id"]
    config.guid(tenant)
    context.stamp()
    directory = _cli_login(identity, side, client, tenant)
    LOGINS[(target, identity, side)] = {"directory": directory, "client_id": client, "tenant": tenant}
    key = "SF_AZURE_" + target.upper().replace("-", "_") + "_" + identity.upper() + "_" + side.upper()
    if os.environ.get("GITHUB_ENV"):
        with open(os.environ["GITHUB_ENV"], "a", encoding="ascii") as stream:
            stream.write(key + "_DIR=" + directory + "\n" + key + "_CLIENT_ID=" + client + "\n")
    return directory


def live_size(properties):
    """{"vm_size": name} from the properties of a listed VM, or {}: only a run that needs the size refuses without it."""
    size = (properties.get("hardwareProfile") or {}).get("vmSize")
    return {"vm_size": size} if isinstance(size, str) and re.fullmatch(SIZE_NAME, size) else {}


def vm_show(target):
    context.require_host(target)
    host = config.host(target)
    # https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/list
    values = az("vm", "list", "--subscription", host["subscription_id"], "--resource-group", host["resource_group_name"], target=target)
    if not isinstance(values, list):
        raise context.WorkflowError("invalid-state", "VM list")
    if not values:
        return None
    if len(values) != 1:
        raise context.WorkflowError("invalid-state", "multiple-vms")
    value = values[0]
    try:
        props = value.get("properties", value)
        resource = value["id"]
        vm_id = config.guid(props["vmId"])
        created = props["timeCreated"]
        timeguard.instant(created)
        tags = value["tags"]
        prefix = f'/subscriptions/{host["subscription_id"]}/resourceGroups/{host["resource_group_name"]}/providers/Microsoft.Compute/virtualMachines/'
        if not isinstance(resource, str) or not resource.lower().startswith(prefix.lower()) or not re.fullmatch(r"[A-Za-z0-9_.-]+", resource[len(prefix):]) or not isinstance(tags, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in tags.items()):
            raise ValueError()
        if not re.fullmatch(r"[a-z0-9]+", value["location"]):
            raise ValueError()
        return dict(id=resource, vmId=vm_id, timeCreated=created, tags=tags, location=value["location"], **live_size(props))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise context.WorkflowError("invalid-state", "missing or malformed VM fields") from None


def vm_tags(target):
    vm = vm_show(target)
    return vm["tags"] if vm else {}


def power_state(target):
    vm = vm_show(target)
    if vm is None:
        return None
    value = az("vm", "get-instance-view", "--ids", vm["id"], target=target)
    states = value.get("instanceView", {}).get("statuses", [])
    values = [v["code"].split("/", 1)[1] for v in states if v.get("code", "").startswith("PowerState/")]
    if len(values) != 1:
        raise context.WorkflowError("invalid-state", "power state unavailable")
    return values[0]


def start_time(target):
    vm = vm_show(target)
    value = az("vm", "get-instance-view", "--ids", vm["id"], target=target)
    for status in value.get("instanceView", {}).get("statuses", []):
        if status.get("code") == "PowerState/running" and status.get("time"):
            return timeguard.instant(status["time"])
    raise context.WorkflowError("invalid-state", "start time unavailable")


def start(target):
    context.require_host(target)
    config.refuse_fenced(target)
    # Azure can need many minutes when it must provision an extension again (Microsoft Learn, "Slow Azure VM Start
    # operations when extensions are Failed").
    return az("vm", "start", "--ids", vm_show(target)["id"], target=target, timeout=900)


def resize_options(target):
    """The names of the sizes that Azure can give this VM. A deallocated VM can have more of them than a running one.

    https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/resize-vm
    """
    context.require_host(target)
    values = az("vm", "list-vm-resize-options", "--ids", vm_show(target)["id"], target=target)
    if not isinstance(values, list) or any(not isinstance(value, dict) or not isinstance(value.get("name"), str) for value in values):
        raise context.WorkflowError("azure-error", "VM size list")
    return {value["name"] for value in values}


def set_size(target, size):
    """Write the size of the VM and nothing else.

    `az vm resize` reads the whole VM and writes all of it back, with its tags and its identity, and it writes nothing
    when Azure already shows the size, also after a resize that failed. A PATCH holds only the size.
    https://github.com/Azure/azure-cli/blob/azure-cli-2.94.1/src/azure-cli/azure/cli/command_modules/vm/custom.py (resize_vm)
    https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/update
    """
    context.require_host(target)
    if not isinstance(size, str) or not re.fullmatch(SIZE_NAME, size):
        raise context.WorkflowError("invalid-request", "VM size")
    return az("resource", "patch", "--ids", vm_show(target)["id"], "--api-version", "2024-07-01",
              "--properties", json.dumps({"hardwareProfile": {"vmSize": size}}), target=target, timeout=600)


def deallocate(target):
    context.require_host(target)
    return az("vm", "deallocate", "--ids", vm_show(target)["id"], target=target)


def _write_tags(target, values):
    context.require_host(target)
    entry = _login_entry(target, "deploy")
    if entry["client_id"].lower() != config.client_id(target, "deploy", "target"):
        raise context.WorkflowError("invalid-state", "deploy login/config mismatch")
    vm = vm_show(target)
    return az("tag", "update", "--resource-id", vm["id"], "--operation", "Merge", "--tags",
              *[key + "=" + value for key, value in values.items()], target=target, identity="deploy")


def set_protocol_tags(target, values):
    context.require_host(target)
    workflow, _, _ = context.job()
    if not values or any(key not in TAG_WRITERS or workflow not in TAG_WRITERS[key] or not isinstance(value, str) for key, value in values.items()):
        raise context.WorkflowError("invalid-request", "protocol tag writer")
    if any(key in values and not re.fullmatch(r"[0-9a-f]{40}", values[key]) for key in ("sf-approved-sha", "sf-recovery-sha")):
        raise context.WorkflowError("invalid-request", "protocol SHA")
    if "sf-recovery-until" in values:
        timeguard.recovery(values["sf-recovery-until"], now=datetime.now(timezone.utc))
    return _write_tags(target, values)


def _delete_tags(target, values):
    # Private transport for the recovery-tag remover (issue 83 P-L); callers go through clear_recovery_tags.
    context.require_host(target)
    if not values or any(key not in RECOVERY_TAGS or not isinstance(value, str) or not value for key, value in values.items()):
        raise context.WorkflowError("invalid-request", "recovery tag delete")
    entry = _login_entry(target, "deploy")
    if entry["client_id"].lower() != config.client_id(target, "deploy", "target"):
        raise context.WorkflowError("invalid-state", "deploy login/config mismatch")
    vm = vm_show(target)
    if vm is None:
        raise context.WorkflowError("invalid-state", "VM absent")
    # Delete with name=value pairs only: a pair whose value changed is not removed.
    return az("tag", "update", "--resource-id", vm["id"], "--operation", "Delete", "--tags",
              *[key + "=" + values[key] for key in RECOVERY_TAGS if key in values], target=target, identity="deploy")


def clear_recovery_tags(target, *, approved, recovery_sha, recovery_until):
    """Remove sf-recovery-sha and sf-recovery-until after a compare against the expected values (issue 83 P-L).

    Only the verified ph-deploy deploy job in production may call it. The approved SHA must be unchanged; a present
    recovery tag must hold exactly the expected value, else nothing is deleted. Returns "absent" when neither tag is
    present, "removed" after a readback shows the same VM, the approved SHA unchanged and no recovery tag left.
    An expired sf-recovery-until is accepted: removing the tags only removes authority.
    """
    context.require_host(target)
    if context.job() not in RECOVERY_REMOVER_JOBS:
        raise context.WorkflowError("invalid-request", "recovery tag remover")
    expected = {"sf-recovery-sha": recovery_sha, "sf-recovery-until": recovery_until}
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value) for value in (approved, recovery_sha)) \
            or not isinstance(recovery_until, str):
        raise context.WorkflowError("invalid-request", "recovery tag values")
    try:
        timeguard.instant(recovery_until)
    except (TypeError, ValueError):
        raise context.WorkflowError("invalid-request", "recovery tag values") from None
    vm = vm_show(target)
    if vm is None:
        raise context.WorkflowError("invalid-state", "VM absent")
    tags = vm["tags"]
    if tags.get("sf-approved-sha") != approved:
        raise context.WorkflowError("refused", "tags-changed", "sf-approved-sha differs from the approved SHA")
    present = {key: tags[key] for key in RECOVERY_TAGS if key in tags}
    if not present:
        return "absent"
    if any(value != expected[key] for key, value in present.items()):
        raise context.WorkflowError("refused", "tags-changed", "a recovery tag differs from the expected value")
    _delete_tags(target, present)
    readback = vm_show(target)
    if (not readback or readback["vmId"] != vm["vmId"] or readback["id"] != vm["id"]
            or readback["tags"].get("sf-approved-sha") != approved
            or any(key in readback["tags"] for key in RECOVERY_TAGS)):
        raise context.WorkflowError("refused", "recovery tag readback mismatch")
    return "removed"


def set_maintenance(target, until, *, now):
    context.require_host(target)
    return _write_tags(target, {"sf-maintenance-until": timeguard.maintenance(until, now=now)})


def set_expires(target, *, now):
    """Write the expires tag, always timeguard.EXPIRY from now: no caller can choose another date."""
    context.require_host(target)
    if context.job() not in EXPIRY_JOBS:
        raise context.WorkflowError("invalid-request", "expires tag writer")
    until = (timeguard.instant(now) + timeguard.EXPIRY).isoformat()
    _write_tags(target, {"expires": until})
    return until


def set_public_ip(target, address):
    """Write the address that ph-ops scans. The ops identity can read the tags of the VM, but no network resource."""
    return _write_tags(target, {"sf-public-ip": address})


def _sign_delegation_sas(target, account, container, blob, permissions, expiry, *, now, identity):
    """Sign a user-delegation SAS here, at the one service version the kit accepts.

    The Azure CLI signs with the newest version of its storage library, which the kit refuses. The key starts 5 minutes
    ago, for hosts with a slow clock, and lives at most 7 days, so a 7-day SAS ends 5 minutes before the time asked for.
    Neither the token, the key nor the SAS may reach argv, an exception or a log.
    """
    # https://learn.microsoft.com/en-us/rest/api/storageservices/create-user-delegation-sas
    # https://learn.microsoft.com/en-us/rest/api/storageservices/get-user-delegation-key
    start = timeguard.instant(now).replace(microsecond=0) - timedelta(minutes=5)
    begin, end = (value.strftime("%Y-%m-%dT%H:%M:%SZ") for value in (start, min(expiry, start + timedelta(days=7))))
    # --scope, not --resource: the CLI turns the resource into another scope than its storage commands use.
    token = az("account", "get-access-token", "--scope", "https://storage.azure.com/.default",
               target=target, identity=identity, side="vault")
    try:
        request = urllib.request.Request("https://" + account + ".blob.core.windows.net/?restype=service&comp=userdelegationkey",
            data=("<KeyInfo><Start>" + begin + "</Start><Expiry>" + end + "</Expiry></KeyInfo>").encode(), method="POST",
            headers={"Authorization": "Bearer " + token["accessToken"], "x-ms-version": SAS_VERSION,
                     "x-ms-date": email.utils.format_datetime(datetime.now(timezone.utc), usegmt=True)})
        with urllib.request.urlopen(request, timeout=30) as response:
            key = xml.etree.ElementTree.fromstring(response.read())
        skoid, sktid, skt, ske, sks, skv, value = fields = [key.findtext("Signed" + name) for name in
            ("Oid", "Tid", "Start", "Expiry", "Service", "Version")] + [key.findtext("Value")]
        if not all(fields) or sks != "b" or skv != SAS_VERSION:
            raise ValueError()
        resource = "/blob/" + account + "/" + container + ("/" + blob if blob else "")
        scope = "b" if blob else "c"
        # Empty: start; authorized and unauthorized object ID, correlation ID, IP; snapshot, encryption scope and the
        # five response headers.
        text = "\n".join([permissions, "", end, resource, skoid, sktid, skt, ske, sks, skv, "", "", "", "",
                          "https", SAS_VERSION, scope, "", "", "", "", "", "", ""])
        signature = hmac.new(base64.b64decode(value, validate=True), text.encode(), hashlib.sha256).digest()
        return urllib.parse.urlencode({"sv": SAS_VERSION, "sr": scope, "sp": permissions, "se": end, "spr": "https",
            "skoid": skoid, "sktid": sktid, "skt": skt, "ske": ske, "sks": sks, "skv": skv,
            "sig": base64.b64encode(signature).decode("ascii")})
    except Exception:
        raise context.WorkflowError("azure-error", "user delegation key request failed") from None


def user_delegation_sas(target, account, container, *, expires, now, permissions="acw", identity=None):
    expiry = timeguard.instant(timeguard.capped(expires, timedelta(days=7), now=now))
    if permissions not in ("acw", "cw", "r", "rl") or not re.fullmatch(r"[a-z0-9]{3,24}", account) or not re.fullmatch(r"[a-z0-9-]{3,63}", container):
        raise ValueError("SAS scope refused")
    return _sign_delegation_sas(target, account, container, None, permissions, expiry, now=now, identity=identity)


def sas_expiry(sas):
    """The signed end of a SAS made here. It can be earlier than the time asked for, so receipts record this one."""
    return timeguard.instant(urllib.parse.parse_qs(sas)["se"][0])


def blob_read_sas(target, account, blob, *, expires, now, identity):
    """Issue 83 P-S: a read-only user-delegation SAS for one restore-staging blob, at most 1 h."""
    expiry = timeguard.instant(timeguard.capped(expires, timedelta(hours=1), now=now))
    if (not isinstance(account, str) or not re.fullmatch(r"[a-z0-9]{3,24}", account)
            or not isinstance(blob, str) or not re.fullmatch(r"restore/[a-z0-9][a-z0-9-]{0,30}-[0-9]{1,20}-[0-9]{1,6}", blob)):
        raise ValueError("SAS scope refused")
    return _sign_delegation_sas(target, account, "restore-staging", blob, "r", expiry, now=now, identity=identity)


def delegation_key_probe():
    target = os.environ["SF_TARGET"]
    _login_entry(target, side="vault")
    # The token, times and version of _sign_delegation_sas, or the result would not speak for it.
    token = az("account", "get-access-token", "--scope", "https://storage.azure.com/.default", target=target, side="vault")["accessToken"]
    account = os.environ["SF_RECEIPT_ACCOUNT"]
    if not re.fullmatch(r"[a-z0-9]{3,24}", account):
        raise ValueError("invalid storage account")
    now = datetime.now(timezone.utc)
    begin, end = (value.strftime("%Y-%m-%dT%H:%M:%SZ") for value in (now, now + timedelta(minutes=5)))
    body = ("<KeyInfo><Start>" + begin + "</Start><Expiry>" + end + "</Expiry></KeyInfo>").encode()
    request = urllib.request.Request("https://" + account + ".blob.core.windows.net/?restype=service&comp=userdelegationkey", data=body, method="POST",
        headers={"Authorization": "Bearer " + token, "x-ms-version": SAS_VERSION, "x-ms-date": email.utils.format_datetime(now, usegmt=True)})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
        return "allowed"
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            return "denied"
        raise context.WorkflowError("probe-unavailable") from None


def blob_list(target, account, container, prefix="", *, identity=None):
    # Without --num-results the CLI returns at most 5000 blobs and still succeeds; "*" returns all.
    # https://learn.microsoft.com/en-us/cli/azure/storage/blob#az-storage-blob-list
    return az("storage", "blob", "list", "--account-name", account, "--container-name", container,
              "--prefix", prefix, "--num-results", "*", "--auth-mode", "login", target=target, side="vault", identity=identity)


def blob_properties(target, account, container, name, *, identity=None):
    return az("storage", "blob", "show", "--account-name", account, "--container-name", container,
              "--name", name, "--auth-mode", "login", target=target, side="vault", identity=identity)


def blob_write(target, account, container, name, data, *, identity=None):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "receipt.json"
        path.write_text(json.dumps(data))
        return az("storage", "blob", "upload", "--account-name", account, "--container-name", container,
                  "--name", name, "--file", str(path), "--auth-mode", "login", "--overwrite", "false",
                  target=target, side="vault", identity=identity)


def _activity_page(url, token):
    # https://learn.microsoft.com/en-us/rest/api/monitor/activity-logs/list
    for attempt in range(4):
        try:
            request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 3:
                raise
            value = exc.headers.get("Retry-After", "1")
            try:
                delay = float(value)
            except ValueError:
                delay = (email.utils.parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            if not 0 <= delay <= 60:
                raise ValueError("Retry-After outside bounded retry budget") from None
            time.sleep(delay)
    raise ValueError("retry budget exhausted")


def activity_log(subscription, rg, start, end):
    target = os.environ["SF_TARGET"]
    context.require_host(target)
    host = config.host(target)
    if subscription != host["subscription_id"] or rg != host["resource_group_name"]:
        raise context.WorkflowError("invalid-request", "Activity Log target mismatch")
    entry = _login_entry(target, "deploy")
    if entry["client_id"].lower() != config.client_id(target, "deploy", "target"):
        raise context.WorkflowError("invalid-state", "deploy login/config mismatch")
    token = az("account", "get-access-token", "--resource", "https://management.azure.com/",
               target=target, identity="deploy")["accessToken"]
    base = "https://management.azure.com"
    path = f"/subscriptions/{subscription}/providers/Microsoft.Insights/eventtypes/management/values"
    filter_text = (f"eventTimestamp ge '{timeguard.instant(start).isoformat()}' and "
                   f"eventTimestamp le '{timeguard.instant(end).isoformat()}' and resourceGroupName eq '{rg}'")
    url = base + path + "?" + urllib.parse.urlencode({"api-version": "2015-04-01", "$filter": filter_text})
    seen, events = set(), []
    try:
        while url:
            parsed = urllib.parse.urlsplit(url)
            # The same address with or without its default port.
            if parsed.scheme != "https" or parsed.netloc not in ("management.azure.com", "management.azure.com:443") or parsed.path.lower() != path.lower() or url in seen or len(seen) >= 10000:
                raise ValueError("unsafe, looping or unfollowed nextLink")
            seen.add(url)
            page = _activity_page(url, token)
            if not isinstance(page, dict) or not isinstance(page.get("value"), list):
                raise ValueError("malformed Activity Log page")
            for event in page["value"]:
                _event_fields(event)
                events.append(event)
            url = page.get("nextLink")
            if url is not None and (not isinstance(url, str) or not url):
                raise ValueError("malformed nextLink")
        return events
    except Exception:
        raise context.WorkflowError("recipient-unproven", "activity-log-unavailable",
            "re-run; if it persists, check that deploy can read the Activity Log for this RG") from None


def _event_fields(event):
    if not isinstance(event, dict):
        raise ValueError("malformed event")
    try:
        values = tuple(event[key]["value"] for key in ("operationName", "status", "category"))
        resource, timestamp = event["resourceId"], timeguard.instant(event["eventTimestamp"])
        caller = (event.get("claims") or {}).get("appid") or ""  # health events have no claims
        if any(not isinstance(v, str) or not v for v in (*values, resource)) or not isinstance(caller, str):
            raise ValueError()
        return (*[v.lower() for v in values], resource.lower(), timestamp, caller.lower())
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("malformed event") from None


def provenance(events, vm, principals, op):
    created = timeguard.instant(vm["timeCreated"])
    resource = vm["id"].lower()
    creator = False
    for event in events:
        operation, status, category, event_resource, timestamp, caller = _event_fields(event)
        if event_resource != resource and not event_resource.startswith(resource + "/"):
            continue
        # Tag, extension and run-command writes are all Administrative.
        # https://learn.microsoft.com/en-us/azure/azure-monitor/essentials/activity-log-schema
        if category not in ("administrative", "policy"):
            continue
        if category == "policy" or operation.startswith("microsoft.maintenance/"):
            return False, "background-writer"
        if operation == "microsoft.compute/virtualmachines/write" and status == "succeeded" and created - timedelta(minutes=5) <= timestamp <= created + timedelta(minutes=60) and caller == principals["deploy"]:
            creator = True
        if caller == principals["deploy"]:
            continue
        if operation in {"microsoft.compute/virtualmachines/" + action + "/action" for action in ("start", "deallocate", "poweroff", "restart")}:
            continue
        run_command = operation == "microsoft.compute/virtualmachines/runcommand/action" or operation.startswith("microsoft.compute/virtualmachines/runcommands/")
        if run_command and op in ("rebuild", "move-prepare") and caller in (principals["ops"], principals["restore"]):
            continue
        background = "/extensions/" in operation or "/assesspatches/" in operation or "/installpatches/" in operation
        return False, "background-writer" if background else "foreign-event"
    return creator, "" if creator else "creating-event-missing"


def _read_watermarks(events, vm, deploy, read_ids):
    required = {vm["id"].lower() + "/runcommands/sf-agent-" + command + "-" + marker for command, marker in read_ids.items()}
    found = set()
    for event in events:
        operation, status, category, resource, _, caller = _event_fields(event)
        if (operation == "microsoft.compute/virtualmachines/runcommands/write"
                and status == "succeeded" and category == "administrative" and caller == deploy):
            found.add(resource)
    return required <= found


def agent_digest(custom_data):
    """Strict extraction of the exact merged cloud-init gz+b64 agent entry."""
    try:
        if not isinstance(custom_data, (str, bytes)):
            raise ValueError()
        text = base64.b64decode(custom_data, validate=True).decode("utf-8")
        if "\r" in text:
            raise ValueError()
        lines = text.split("\n")
        indices = [i for i, line in enumerate(lines) if line == "  - path: /usr/local/sbin/sf-host-agent"]
        if len(indices) != 1:
            raise ValueError()
        i = indices[0]
        if lines[i + 1] != "    encoding: gz+b64" or not lines[i + 2].startswith("    content: "):
            raise ValueError()
        value = lines[i + 2][len("    content: "):]
        if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", value):
            raise ValueError()
        return hashlib.sha256(gzip.decompress(base64.b64decode(value, validate=True))).hexdigest()
    except (ValueError, TypeError, IndexError, OSError, EOFError, zlib.error):
        raise context.WorkflowError("recipient-unproven", "custom-data-agent-extraction") from None


def _guidance(op):
    # override_replace is no way out of a first install: it replaces no VM, and the next run meets the same one again.
    return {"first-install": "remove this host as in docs/operator/teardown.md, Remove a first install that stopped, then dispatch ph-deploy again",
            "rebuild": "dispatch ph-restore phase=rebuild again",
            "move-prepare": "run ph-teardown of the destination, then ph-move phase=prepare again"}[op]


def _unfinished(op, vm, result, status=None, *, target):
    if op == "first-install":
        if result.installation_complete is None:
            raise context.WorkflowError("invalid-request", "completed installation lookup required")
        if "sf-approved-sha" in vm["tags"] or result.installation_complete:
            raise context.WorkflowError("refused", "phase-finished", "installation already complete, use the upgrade path")
    elif op == "move-prepare" and "sf-approved-sha" in vm["tags"]:
        raise context.WorkflowError("refused", "phase-finished", "destination already authorized")
    elif op == "rebuild" and status is not None and status.get("current") is not None:
        from . import runcmd
        expected = result.kit_commit or vm["tags"].get("sf-approved-sha")
        if not expected or status["current"] != expected or runcmd.host_initialized(runcmd.kit_status(target), vm["id"], vm["timeCreated"]) is not None:
            raise context.WorkflowError("refused", "phase-finished", "no rebuild needed")


def _utcnow():
    # The one wall-clock read in pinning; tests pin it so lag windows do not depend on the run date.
    return datetime.now(timezone.utc)


def pin_recipient(target, host_apply, *, now):
    # Initial attempt plus at most two re-entries, each with fresh read watermarks.
    for _ in range(3):
        result = _pin_recipient_attempt(target, host_apply, now=now)
        if result is not None:
            return result
    raise context.WorkflowError("recipient-unproven", "recipient re-entry limit")


def _pin_recipient_attempt(target, host_apply, *, now):
    from . import receipts, runcmd, terraform
    # Guard job and stamp before even reading ARM.
    context.require_host(target)
    op = PIN_JOBS.get(context.job())
    if op is None or not isinstance(host_apply, terraform.HostApplyResult) or host_apply.stamp != context.stamp():
        raise context.WorkflowError("invalid-request", "pinning job or host apply stamp")
    vm = vm_show(target)
    if not vm or not all(key in vm for key in ("id", "vmId", "timeCreated", "tags")) or not vm["timeCreated"] or vm["vmId"] != host_apply.apply_vm_id:
        raise context.WorkflowError("invalid-state", "post-apply VM identity mismatch")
    try:
        created = timeguard.instant(vm["timeCreated"])
        now = timeguard.instant(now)
    except ValueError:
        raise context.WorkflowError("invalid-state", "VM timeCreated") from None
    state = envelope.tag_state(vm["tags"].get("sf-delivery-recipient"), vm["vmId"])
    s1, raw1 = runcmd.agent(target, "status")
    if state == envelope.CURRENT:
        recipient = runcmd.agent(target, "recipient")
        try:
            envelope.check_recipient(vm["tags"]["sf-delivery-recipient"], vm["vmId"], recipient)
        except envelope.RecipientMismatch:
            raise context.WorkflowError("recipient-mismatch", guidance="approved rebuild required") from None
        _unfinished(op, vm, host_apply, s1, target=target)
        return {"outcome": "kept", "vmId": vm["vmId"], "recipient_fp": envelope.fingerprint(recipient)}
    read_ids = {command: uuid.uuid4().hex for command in ("recipient", "status")}
    recipient = runcmd.agent(target, "recipient", activity_id=read_ids["recipient"])
    _, raw2 = runcmd.agent(target, "status", activity_id=read_ids["status"])
    if raw1 != raw2:
        raise context.WorkflowError("retry-later", "agent status changed")
    # Missing/failed cloud-init is availability; an unsafe key is a failed P predicate.
    if s1.get("delivery_key") == "unsafe" and s1.get("cloud_init") == "done":
        raise context.WorkflowError("recipient-unproven", "unsafe delivery key", _guidance(op))
    runcmd.readiness(s1)
    b1 = (host_apply.plan_creates_vm and host_apply.apply_ok
          and (host_apply.pre_vm_id is None or host_apply.pre_vm_id != vm["vmId"])
          and vm["vmId"] == host_apply.apply_vm_id)
    try:
        expected = host_apply.rendered_agent_sha256 if b1 else agent_digest(host_apply.custom_data)
    except context.WorkflowError as exc:
        raise context.WorkflowError("recipient-unproven", exc.reason, _guidance(op)) from None
    pristine = (s1.get("current", False) is None and s1.get("checkouts") == []
                and s1.get("truncated") is False and s1.get("last", False) is None
                and isinstance(expected, str) and re.fullmatch(r"[0-9a-f]{64}", expected)
                and s1.get("agent_sha256") == expected)
    if b1:
        pristine = pristine and expected == runcmd.contract()["agent_sha256"]
    if not pristine:
        raise context.WorkflowError("recipient-unproven", "host-not-pristine", _guidance(op))
    if not b1:
        try:
            _unfinished(op, vm, host_apply, target=target)
        except context.WorkflowError as exc:
            if exc.outcome == "invalid-request":
                raise
            raise context.WorkflowError("recipient-unproven", "phase-finished", _guidance(op)) from None
        if not timedelta(0) <= now - created <= timedelta(hours=168):
            raise context.WorkflowError("recipient-unproven", "unpinned-age", _guidance(op))
        host = config.host(target)
        principals = {identity: config.client_id(target, identity, "target") for identity in ("deploy", "ops", "restore")}
        if _login_entry(target, "deploy")["client_id"].lower() != principals["deploy"]:
            raise context.WorkflowError("invalid-state", "deploy login/config mismatch")
        try:
            # A foreign event may arrive after the creating event. Wait for this
            # invocation's final status and recipient reads, not an earlier run.
            # Ordering/completeness of this watermark remains an L-pin assumption.
            for attempt in range(WATERMARK_READS):
                query_end = max(now, _utcnow())
                events = activity_log(host["subscription_id"], host["resource_group_name"], created - timedelta(minutes=5), query_end)
                valid, reason = provenance(events, vm, principals, op)
                if not valid or _read_watermarks(events, vm, principals["deploy"], read_ids):
                    break
                valid, reason = False, "read-watermark-missing"
                if attempt < WATERMARK_READS - 1:
                    time.sleep(WATERMARK_INTERVAL)
        except context.WorkflowError:
            raise
        except Exception:
            raise context.WorkflowError("recipient-unproven", "activity-log-unavailable",
                "re-run; if it persists, check that deploy can read the Activity Log for this RG") from None
        if not valid:
            if reason == "read-watermark-missing":
                raise context.WorkflowError("refused", reason,
                    "Activity Log ingestion has not proven these reads; leave the host intact and "
                    "have the operator investigate ingestion latency with L-pin before further pinning")
            if reason == "creating-event-missing" and max(now, _utcnow()) - created < timedelta(minutes=30):
                raise context.WorkflowError("retry-later", "Activity Log lag: " + reason)
            guidance = _guidance(op)
            if reason == "background-writer":
                guidance += "; Azure Policy DeployIfNotExists, Defender for Cloud auto-provisioning, Azure Monitor Agent (AMA) and Update Manager are incompatible with resuming an unpinned host"
            raise context.WorkflowError("recipient-unproven", reason, guidance)
    value = recipient + ";vm=" + vm["vmId"]
    # Re-read immediately before writing to detect another protocol writer.
    before_write = vm_show(target)
    if before_write != vm:
        if before_write and before_write["vmId"] == vm["vmId"] and envelope.tag_state(before_write["tags"].get("sf-delivery-recipient"), vm["vmId"]) == envelope.CURRENT:
            return None
        raise context.WorkflowError("invalid-state", "VM changed before pin")
    _write_tags(target, {"sf-delivery-recipient": value})
    readback = vm_show(target)
    if not readback or readback["vmId"] != vm["vmId"] or readback["tags"].get("sf-delivery-recipient") != value:
        if readback and readback["vmId"] == vm["vmId"] and envelope.tag_state(readback["tags"].get("sf-delivery-recipient"), vm["vmId"]) == envelope.CURRENT:
            return None
        raise context.WorkflowError("refused", "recipient readback mismatch")
    branch = "pinned-new" if b1 else "pinned-resume"
    if "mint" in os.environ.get("SF_IDENTITIES", "").split():
        receipts.write_pin(target, vm["vmId"], {"op": op, "run_id": context.stamp()[0], "attempt": context.stamp()[1], "branch": branch})
    return {"outcome": branch, "vmId": vm["vmId"], "recipient_fp": envelope.fingerprint(recipient)}
