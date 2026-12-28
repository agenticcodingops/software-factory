#!/usr/bin/env python3
"""Operator-only bootstrap. No cloud credentials or key values are persisted.

Only non-secret configuration/receipts and crash-recovery assignment/lock ledgers
are written, in an explicitly selected private directory outside this checkout.
Terraform fallback state is isolated for explicit recovery; working trees are removed.
Subprocess diagnostics are captured: SDK errors can echo secret request bodies.
"""
import argparse
import base64
import contextlib
import ctypes
import fcntl
import hashlib
from http import HTTPStatus
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tempfile
import termios
import uuid
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
from sfwf import gate
ISSUER = "https://token.actions.githubusercontent.com"
AUD = "api://AzureADTokenExchange"
CLAIMS = ["repo", "context", "job_workflow_ref"]
REF = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\.github/workflows/[A-Za-z0-9_-]+\.ya?ml@[a-f0-9]{40}")
TRUST_VARIABLES = {"prefix", "location", "vault_subscription_id", "vault_tenant_id", "target_tenant_id", "targets", "role_home_target", "target_client_id", "operator_object_id", "state_account_name", "sub_claim_prefix", "workflow_refs", "custody", "pilot_end_date", "container_retention_fallback", "backup_writers_enabled", "host_deallocator_role_ids"}
TRUST_DEALLOCATOR_ROLES = "config/receipts/trust-deallocator-roles.json"
# The trust module's SF VM Deallocator permissions (terraform/modules/trust/main.tf locals.roles.deallocator), sorted.
DEALLOCATOR_ACTIONS = ["Microsoft.Compute/virtualMachines/deallocate/action", "Microsoft.Compute/virtualMachines/read"]
# (attempts, seconds between them) for a read that Azure answers late; --attempts and --retry-delay replace them.
RETRY = (6, 5)
# A new role can need 10 minutes: https://learn.microsoft.com/en-us/azure/storage/blobs/assign-azure-role-data-access
ROLE_WAIT = (49, 15)
# A new feature needs "a few minutes": https://learn.microsoft.com/en-us/azure/virtual-machines/linux/disks-enable-host-based-encryption-cli
FEATURE_WAIT = (61, 15)
# Two waits, 60 seconds for each read. Measured on 2026-12-27: after 4 cost requests in about 20 seconds, the limit "entity-requests" of the cost
# API was empty, and Azure asked for a wait of up to 32 seconds. There are more limits, and `az rest` does not show the wait that Azure asks for.
BUSY_WAIT = (3, 30)
HOST_VARIABLES = {"name", "resource_group_name", "subscription_resource_id", "location", "rg_managed_by", "ssh_public_key", "bootstrap_custom_data", "protocol_tags", "apps", "vm_size", "shutdown_time", "always_on", "backup_time", "timezone", "allow_disk_destroy", "parked", "tags", "deallocator_role_id", "operator_email", "tenant_id", "budget_webhook", "alert_application", "pilot_monthly_cap", "headroom", "override_cost", "monthly_credit", "billing_month_verified"}
# Settings of the host file that only the workflows read. The private file keeps them, Terraform does not get them.
HOST_SETTINGS = {"allowed_vm_sizes"}
# Union of reusable job permissions (workflow_policy C6), checked by ops tests.
OPS_CALLER_PERMISSIONS = {'ph-backup-verify.yml': {'contents': 'read',
                          'id-token': 'write',
                          'issues': 'write',
                          'statuses': 'read'},
 'ph-cost-guard.yml': {'actions': 'write',
                       'contents': 'read',
                       'id-token': 'write',
                       'issues': 'write',
                       'pull-requests': 'read',
                       'statuses': 'read'},
 'ph-ops.yml': {'actions': 'read',
                'contents': 'read',
                'id-token': 'write',
                'issues': 'write',
                'pull-requests': 'read',
                'statuses': 'read'},
 'ph-power.yml': {'actions': 'read',
                  'contents': 'read',
                  'id-token': 'write',
                  'issues': 'write',
                  'pull-requests': 'read',
                  'statuses': 'read'}}
VAULT_PLANE_CALLERS = ("ph-deploy.yml", "ph-restore.yml", "ph-move.yml", "ph-vault-move.yml", "ph-teardown.yml", "ph-rotate-age.yml", "ph-selftest.yml")
# GitHub lists a dispatched run within minutes. After this time a round without its run was interrupted before the dispatch.
BARRIER_RUN_WAIT = 3600  # seconds
VAULT_RECOVERY = ("sf-bootstrap.sh vault-move --phase barrier --apply", "sf-bootstrap.sh vault-move --phase backups --apply")
# ph-selftest test 2 writes selftest/<target>-<run>-<attempt>.bin in the backups container (sfwf/selftest.py); no lifecycle
# rule deletes it and WORM keeps it. It is no backup or receipt: the vault move neither copies nor requires it.
SELFTEST_OBJECT = re.compile(r"selftest/[a-z0-9][a-z0-9-]{0,30}-[1-9][0-9]{0,19}-[1-9][0-9]{0,19}\.bin")
ZERO_GUID = "00000000-0000-0000-0000-000000000000"
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PROVIDERS = ("Microsoft.Compute", "Microsoft.Network", "Microsoft.Logic", "Microsoft.Insights", "Microsoft.Consumption", "Microsoft.DevTestLab", "Microsoft.ManagedIdentity", "Microsoft.Storage", "Microsoft.KeyVault")
TERRAFORM_STOP = 600  # seconds that an interrupted Terraform gets to save its state and release the lock
INTERRUPTS = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
CHILD_ENV = {"PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "XDG_CONFIG_HOME", "AZURE_CONFIG_DIR"}
# Subscription types without cost data in Cost Management. CSP_2015-05-01 is not here: a type with cost data has the same ID.
# https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data#supported-microsoft-azure-offers
NO_COST_DATA = {"AzureForStudents_2018-01-01", "DreamSpark_2015-02-01", "Sponsored_2016-01-01"}
CHECK_NUMBERS = ("hours", "monthly_credit", "headroom", "pilot_monthly_cap")
CHECK_OPTIONS = ("prefix", "state_account", "currency", "vm_size", *CHECK_NUMBERS)
# The workflow_refs of a first install. The ops refs follow at the handoff (docs/operator/first-deploy.md, step B6).
FIRST_REFS = {"plan": {"phPlanR1": "ph-plan.yml", "phTailnetImportR1": "ph-tailnet-import.yml"},
              **{identity: {"phDeployR1": "ph-deploy.yml", "phTeardownR1": "ph-teardown.yml"} for identity in ("deploy", "mint")}}
# What to say about a setting of the host file that settings does not know.
IN_INSTANCE = "set it in config/instance.tfvars.json, then run this command again"
HOST_FILL = {"ssh_public_key": "the one line of the .pub file of a key pair for this server, never the private key",
             "deallocator_role_id": "trust --apply writes it to " + TRUST_DEALLOCATOR_ROLES + ". Run that first, then this command again",
             "operator_email": "an inbox that you read. Azure sends the budget mails to it",
             "alert_application": "the line that tools/alert-app.py prints. You do not need it with budget_webhook false",
             "headroom": IN_INSTANCE, "monthly_credit": IN_INSTANCE, "shutdown_time": IN_INSTANCE,
             "pilot_monthly_cap": "the most that the server may cost in a month: docs/operator/cost.md",
             "timezone": "your time zone, for example Europe/London, or UTC"}
OUTPUT_FAILED = False


def _utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def progress(*args, **kwargs):
    """Logging must never prevent a mutation or its cleanup after terminal loss."""
    global OUTPUT_FAILED
    if OUTPUT_FAILED:
        return
    stream = kwargs.get("file", sys.stdout)
    try:
        print(*args, **{**kwargs, "flush": True})
    except OSError:
        OUTPUT_FAILED = True
        # Interpreter shutdown also flushes stdout. Redirect its descriptor so
        # a broken pipe cannot fail that final flush after successful cleanup.
        try:
            with open(os.devnull, "w", encoding="utf-8") as sink:
                os.dup2(sink.fileno(), stream.fileno())
        except (OSError, ValueError):
            pass


def child_environment(adapter=False):
    allowed = {"PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ"} if adapter else CHILD_ENV
    return {k: v for k, v in os.environ.items() if k in allowed}


@contextlib.contextmanager
def terminal_restored():
    """An adapter that a signal ends while it asks for a passphrase leaves the terminal without echo."""
    try:
        terminal = open("/dev/tty", "rb", buffering=0)
    except OSError:
        yield  # No terminal, as in CI.
        return
    with terminal:
        saved = termios.tcgetattr(terminal)
        try:
            yield
        finally:
            with contextlib.suppress(termios.error):
                termios.tcsetattr(terminal, termios.TCSADRAIN, saved)


class Refusal(Exception):
    pass


class Unread(Refusal):
    """A read gave no answer, so nothing is known about what it asks."""


class Busy(Unread):
    """Azure answered 429: too many requests now. The same request can work a little later."""


def azure_cause(error):
    """The HTTP status and the error code in an error of `az rest`, for example "403, AuthorizationFailed".

    Never more of the text than these two, because it may contain secrets. `az rest` prints "<reason phrase>(<body>)".
    """
    phrase = re.search(rb"^(?:ERROR: )?([A-Z][A-Za-z -]{1,40})\(", error, re.M)
    status = [str(item.value) for item in HTTPStatus if phrase and item.phrase.encode() == phrase[1]]
    code = re.search(rb'"code"\s*:\s*"([A-Za-z][A-Za-z0-9]{2,59}|[45][0-9]{2})"', error)
    return ", ".join(dict.fromkeys(status + ([code[1].decode()] if code else []))) or "no error code"


def require(test, message):
    if not test:
        raise Refusal(message)


def selftest_object(item):
    return isinstance(item, dict) and isinstance(item.get("name"), str) and SELFTEST_OBJECT.fullmatch(item["name"]) is not None


def backup_writers_enabled(variables):
    """6.11: absent or a JSON boolean. Terraform would read the string "false" as false, so any other value refuses."""
    value = variables.get("backup_writers_enabled", True)
    require(type(value) is bool, "backup_writers_enabled must be the JSON boolean true or false")
    return value


def workflow_file(ref):
    require(isinstance(ref, str) and REF.fullmatch(ref), "Workflow ref requires owner/repo/.github/workflows/file@40hex")
    return ref.rsplit("/", 1)[1].split("@", 1)[0]


def ref_parts(ref):
    """Split a validated ref into (owner/repo, path, sha); a repository may itself be named `.github`."""
    workflow_file(ref)
    owner, name, rest = ref.split("/", 2)
    path, sha = rest.split("@", 1)
    return f"{owner}/{name}", path, sha


def allowlist():
    return json.loads((HERE.parent / "terraform/modules/trust/federation-allowlist.json").read_text())


def primary_environments():
    """The checked map; federation_contract in the trust module refuses the same maps with the same messages."""
    allow = allowlist()
    primary, identities = allow["primary_environments"], allow["identities"]
    differ = sorted(set(primary) ^ set(identities))
    require(not differ, f"primary_environments and identities differ in federation-allowlist.json: {', '.join(differ)}. "
            "Every identity requires exactly one primary environment; changing it renames credentials.")
    unused = sorted(f"{identity}/{env}" for identity, env in primary.items()
                    if not any(env in envs for envs in identities[identity].values()))
    require(not unused, "primary_environments in federation-allowlist.json names an environment that no file of the "
            f"identity uses: {', '.join(unused)}. It would rename every credential of the identity.")
    return primary


# A primary environment keeps the short credential key, as in the trust module, so list order never renames one.
# Primary environments also drive the harmless initial reviewer probe.
ENV = primary_environments()

def envs_for(identity, ref):
    file = workflow_file(ref)
    envs = allowlist()["identities"].get(identity, {}).get(file, [])
    require(envs, f"Identity {identity} file {file} is not allowlisted")
    return envs


# Schema-valid placeholders for reusable workflows whose required inputs the probe caller must still pass;
# with probe_only only the probe job runs, and it reads none of them.
PROBE_INPUTS = {"ph-rotate-age.yml": {"target": "probe", "fingerprint": "0" * 64}, "ph-selftest.yml": {"target": "probe"}}
# Every probe caller job grants at least this; the called file's own requests are added (issue #87).
PROBE_BASELINE = {"contents": "read", "id-token": "write", "statuses": "read"}
LEVELS = {"none": 0, "read": 1, "write": 2}
# `read-all` expands to the documented scopes that have a read level (id-token and copilot-requests
# have none): https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#permissions
READ_ALL_SCOPES = ("actions", "artifact-metadata", "attestations", "checks", "code-quality", "contents", "deployments",
                   "discussions", "issues", "packages", "pages", "pull-requests", "security-events", "statuses",
                   "vulnerability-alerts")
# Every scope a workflow may name, with the levels GitHub documents for it; an unknown name or an
# undocumented level (such as `id-token: read` or `vulnerability-alerts: write`) is refused before the
# caller is written.
SCOPE_LEVELS = {**{scope: ("read", "write", "none") for scope in READ_ALL_SCOPES},
                "vulnerability-alerts": ("read", "none"), "id-token": ("write", "none"), "copilot-requests": ("write", "none")}
# Hand-maintained from the workflow-syntax docs: when a ph-* workflow needs a scope GitHub added later,
# the probe refuses with "unknown permission scope"; add the scope and its levels here.
KNOWN_SCOPES = frozenset(SCOPE_LEVELS)


def permission_union(text, baseline=PROBE_BASELINE):
    """Caller permissions for one reusable workflow: the baseline plus every level its file declares.

    GitHub validates, when a run starts, that the calling job grants every permission each called job
    (an `if:`-skipped job included) and the called file's top-level `permissions` request; a called
    workflow can only downgrade the caller's GITHUB_TOKEN. `read-all` adds read on every readable scope;
    `write-all` is refused, because the probe caller must never grant every write scope.
    """
    import yaml  # PyYAML is a documented bootstrap prerequisite; only the probe caller needs it.
    from workflow_policy import _load  # Refuses duplicate keys, anchors and aliases, as the workflow policy does.
    try:
        data, _ = _load(text)
    except yaml.YAMLError as exc:
        raise Refusal("Called workflow is not valid YAML") from exc
    except ValueError as exc:
        raise Refusal(f"Called workflow YAML is refused: {exc}") from exc
    require(isinstance(data, dict) and isinstance(data.get("jobs"), dict) and data["jobs"],
            "Called workflow has no jobs mapping")
    union = dict(baseline)

    def add(scope, level):
        require(isinstance(scope, str) and re.fullmatch(r"[a-z][a-z-]*", scope) and isinstance(level, str) and level in LEVELS,
                "Called workflow declares an invalid permission")
        require(scope in KNOWN_SCOPES, f"Called workflow declares an unknown permission scope {scope}")
        require(level in SCOPE_LEVELS[scope],
                f"Called workflow declares {scope}: {level}; GitHub allows only {'|'.join(SCOPE_LEVELS[scope])}")
        if LEVELS[level] > LEVELS.get(union.get(scope, "none"), 0):
            union[scope] = level

    def declared(value, where):
        if value is None:
            return
        if value == "read-all":
            for scope in READ_ALL_SCOPES:
                add(scope, "read")
            return
        require(value != "write-all", f"Called workflow {where} requests write-all; the probe caller refuses to grant every scope")
        require(isinstance(value, dict), f"Called workflow {where} has invalid permissions")
        for scope, level in value.items():
            add(scope, level)

    declared(data.get("permissions"), "top level")
    for job_id, job in data["jobs"].items():
        require(isinstance(job, dict), "Called workflow has an invalid job")
        # A nested reusable call without explicit permissions would need the nested file's union too.
        require("uses" not in job or "permissions" in job,
                f"Called workflow job {job_id} calls a nested workflow without explicit permissions")
        # Without its own or a top-level `permissions`, a called job inherits the caller's whole grant,
        # which is now the union of every job's writes: refuse, so each job stays least-privilege.
        require("permissions" in job or "permissions" in data,
                f"Called workflow job {job_id} declares no permissions and the file has no top-level permissions")
        declared(job.get("permissions"), f"job {job_id}")
    return union


def credential_entries(refs, probe=False):
    for identity, entries in refs.items():
        require(identity in ENV, f"Unknown identity {identity}")
        for key, ref in entries.items():
            require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key), "Invalid workflow entry name")
            file = workflow_file(ref)
            if probe and file == "sf-merge-gate.yml":
                continue
            envs = [ENV[identity]] if probe and file == "sf-oidc-probe.yml" else envs_for(identity, ref)
            for env in envs:
                yield identity, key if env == ENV[identity] else key + "-" + env, ref, env


def tailscale_claims(receipt):
    for identity, entries in receipt["claims"].items():
        for key, claim in entries.items():
            env = claim["environment"]
            if (workflow_file(claim["job_workflow_ref"]) in allowlist()["tailscale"].get(identity, []) and
                    env == {"plan": "plan", "deploy": "production"}.get(identity)):
                yield identity, key, claim


def pack(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def tool(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE.parent / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def subset(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and subset(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return False
        remaining = list(actual)
        for item in expected:
            found = next((i for i, candidate in enumerate(remaining) if subset(item, candidate)), None)
            if found is None:
                return False
            remaining.pop(found)
        return True
    return expected == actual


def leaves(value, path=()):
    """(path, value) of every value in nested objects. An empty object inside another one counts as a value."""
    if isinstance(value, dict) and (value or not path):
        for key, item in value.items():
            yield from leaves(item, (*path, key))
    else:
        yield path, value


LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")


def codeowners_text(owners, mode):
    # Last matching pattern, including an empty owner list:
    # https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners
    if mode not in ("carve-out", "operator-only"):
        raise ValueError("invalid CODEOWNERS mode")
    # The two root files hold the recorded reviewer, source and release, and the preset that Renovate runs.
    return (f".github/** {owners}\nconfig/** {owners}\n/bootstrap.json {owners}\n/renovate.json {owners}\n" + gate.CARVE_OUT_LINE
            + ("" if mode == "carve-out" else " " + owners) + "\n")


# The callers.parse source pattern; the release SHA and tag forms of the merge gate.
SOURCE_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
RELEASE_SHA = re.compile(r"[0-9a-f]{40}")
RELEASE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
CALLED_SHA = re.compile(r"(?m)^ *(?:- )?uses: *[^\s@#]+@([0-9a-f]{40})\b")
TEMPLATE_CALLER = re.compile(r"    uses: agenticcodingops/software-factory/\.github/workflows/(ph-[a-z-]+\.yml)@0{40} # v0\.0\.0")
# https://docs.renovatebot.com/config-presets/ (github>owner/repo//path/name#tag reads path/name.json at the tag)
TEMPLATE_PRESET = "github>agenticcodingops/software-factory//renovate/instance#v0.0.0"


ACTIONS_REFUSAL = "Change org Actions allowed_actions to explicitly allow the pinned source workflows"
# https://docs.github.com/en/rest/orgs/orgs#get-an-organization
# https://docs.github.com/en/rest/actions/permissions#get-github-actions-permissions-for-an-organization
ORG_SCOPE = ("you must be an organization owner, and your gh login needs the scope admin:org: "
             "run gh auth refresh --hostname github.com --scopes admin:org, then rerun this command")


def template_callers():
    """Names of the reusable workflows the template callers pin (one ph-*.yml caller each)."""
    return sorted(path.name for path in (ROOT / "templates/instance/.github/workflows").glob("ph-*.yml"))


def valid_source(source):
    return (isinstance(source, str) and SOURCE_REPO.fullmatch(source) is not None
            and all(part.strip(".") for part in source.split("/")))


def render_template(relative, text, *, source, sha, tag):
    """Substitute the verified release into one templates/instance file (init)."""
    if (not valid_source(source) or not isinstance(sha, str) or not RELEASE_SHA.fullmatch(sha) or sha == "0" * 40
            or not isinstance(tag, str) or not RELEASE_TAG.fullmatch(tag) or tag == "v0.0.0"):
        raise ValueError("invalid release reference")
    invalid = ValueError(f"template placeholder invalid: {relative}")
    folder, _, name = relative.rpartition("/")
    if folder == ".github/workflows" and re.fullmatch(r"ph-[a-z-]+\.yml", name):
        lines = text.split("\n")
        found = [index for index, line in enumerate(lines) if TEMPLATE_CALLER.fullmatch(line)]
        if len(found) != 1 or TEMPLATE_CALLER.fullmatch(lines[found[0]])[1] != name:
            raise invalid
        lines[found[0]] = f"    uses: {source}/.github/workflows/{name}@{sha} # {tag}"
        result = "\n".join(lines)
        if len(re.findall(r"(?m)^ *uses: ", result)) != 1:
            raise invalid
    elif relative == "renovate.json":
        try:
            data = json.loads(text)
        except ValueError:
            raise invalid from None
        if not isinstance(data, dict) or data.get("extends") != [TEMPLATE_PRESET] or text.count(TEMPLATE_PRESET) != 1:
            raise invalid
        result = text.replace(TEMPLATE_PRESET, f"github>{source}//renovate/instance#{tag}")
        if json.loads(result).get("extends") != [f"github>{source}//renovate/instance#{tag}"]:
            raise invalid
    else:
        return text
    if re.search(r"0{40}", result) or "v0.0.0" in result:
        raise invalid
    return result


def ops_stanza(caller, target, uses, version):
    """One canonical target-<name> ops caller job (the sfwf/callers.py parse grammar)."""
    from sfwf import callers
    return (f"  target-{target}:\n    if: inputs.target == '' || inputs.target == '{target}'\n    permissions:\n"
            + "".join(f"      {key}: {level}\n" for key, level in sorted(OPS_CALLER_PERMISSIONS[caller].items()))
            + f"    uses: {uses} # {version}\n    with:\n      target: {target}\n"
            + "".join(f"      {key}: {value}\n" for key, value in callers.WITH[caller]))


class Bootstrap:
    def __init__(self, args):
        self.a = args
        self.home = Path(args.instance_dir).resolve()
        require(not self.home.is_relative_to(ROOT), "Select a private --instance-dir outside the public checkout")
        self.config = self.load("bootstrap.json", {})
        self.ledger = self.load("assignments.json", [])
        self.lock_ledger = self.load("locks.json", [])
        self.token = None
        self.tf_session = None
        self.tf_trees = {}
        self.tf_run = None
        self.trust_inventory = None
        self.gh_verified = False
        self.interrupted = False  # set by the signal handler: a caught read error may really be the operator's interrupt
        self.pending_files = {}
        self.create_only = set()
        self.publish_base = None
        self.checked_files = {}

    def load(self, name, default=None):
        path = self.home / name
        require(path.resolve().is_relative_to(self.home), "Private configuration path escapes instance directory")
        if not path.exists():
            return default
        # The operator edits some of these files by hand. The name, the position and the keys are not secret.
        def once(pairs):
            value = {}
            for key, item in pairs:
                require(key not in value, f'{name} has the key "{key}" twice. Keep one of them and run the same command again')
                value[key] = item
            return value
        try:
            return json.loads(path.read_text(), object_pairs_hook=once)
        except json.JSONDecodeError as error:
            raise Refusal(f"{name} is not valid JSON: line {error.lineno}, column {error.colno}. Look there for a missing or an extra "
                          "comma, quote or bracket") from None

    def save(self, name, value, plain=False):
        require(self.a.apply, "Internal error: write in dry-run")
        path = self.home / name
        require(path.parent.resolve().is_relative_to(self.home), "Private configuration path escapes instance directory")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(not path.is_symlink(), "Refusing symlink destination")
        temporary = path.with_name(path.name + ".new-" + uuid.uuid4().hex)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(value.encode() if plain else pack(value) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            require((path.read_text() if plain else json.loads(path.read_bytes())) == value, "Local configuration readback failed")
        finally:
            temporary.unlink(missing_ok=True)

    def run(self, *args, data=None, change=False, raw=False, pass_fds=(), env=None, not_found=False, empty_on=None, cause=False):
        """empty_on: a pattern in the error text of the command that means "there is nothing yet", not a failure.

        cause: the refusal has azure_cause as its text, and it is Busy for a 429.
        """
        progress(("APPLY " if change else "READ ") + shlex.join(map(str, args)) +
              (" < [in-memory stdin]" if data is not None else ""), flush=True)
        if change and not self.a.apply:
            return b"" if raw else {}
        environment = child_environment() if env is None else env.copy()
        if args[0] in ("az", "terraform"):
            environment.update(AZURE_LOGGING_ENABLE_LOG_FILE="false", AZURE_CORE_COLLECT_TELEMETRY="false")
        if args[0] == "terraform":
            if "apply" in args:
                progress("Terraform works now and prints nothing. This can take several minutes. Do not stop it and do not close this window", flush=True)
            proc = self.run_terraform(list(map(str, args)), data, environment)
        else:
            proc = subprocess.run(list(map(str, args)), input=data, stdin=subprocess.DEVNULL if data is None else None, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, check=False, pass_fds=pass_fds, env=environment)
        if proc.returncode and empty_on and re.search(empty_on, proc.stderr):
            return b"" if raw else {}
        if proc.returncode and cause:
            text = azure_cause(proc.stderr)
            raise (Busy if text.startswith("429") else Unread)(text)
        # The azurerm backend writes this. Terraform puts a frame around its errors, colors them also in a pipe, and breaks long lines.
        plain = re.sub(rb"\x1b\[[0-9;]*m", b"", proc.stderr) if proc.returncode and args[0] == "terraform" else b""
        if re.search(rb"state\W+blob\W+is\W+already\W+locked", plain):
            blob = re.search(rb"Path:\s+(tfstate/[A-Za-z0-9_.-]+)", plain)
            lock = re.search(rb"ID:\s+(" + GUID.pattern.encode() + rb")", plain)
            raise Refusal(f"The Terraform state {blob[1].decode() if blob else 'of this stack'} is locked"
                          f"{' (lock ID ' + lock[1].decode() + ')' if lock else ''}. Another run uses it now, or an earlier run was cut off. "
                          "First make sure that no other bootstrap command and no workflow of the instance repository runs. If none runs, "
                          "docs/operator/first-install.md step A8 says how to remove the lock")
        if proc.returncode and not (not_found and re.match(rb"HTTP/\S+ 404[ \r\n]", proc.stdout)):
            raise Unread(f"{args[0]} operation failed (diagnostics withheld; may contain secrets)")
        if raw:
            return proc.stdout
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    @staticmethod
    def run_terraform(command, data, environment):
        """Like subprocess.run, but an interrupt lets Terraform finish what it does now, save its state and release the lock.

        subprocess.run would kill it. The state lock is a blob lease without an end, so it would stay and stop every later run.
        """
        # A second SIGINT makes Terraform exit at once. In its own session it does not get the Ctrl+C of the terminal.
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=environment, start_new_session=True)
        try:
            output, errors = process.communicate(data)
        except BaseException:
            progress(f"INTERRUPTED: Terraform saves its state and releases the lock now. This can take {TERRAFORM_STOP // 60} minutes. "
                     "Do not close this window", flush=True)
            process.send_signal(signal.SIGINT)
            try:
                process.communicate(timeout=TERRAFORM_STOP)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, output, errors)

    def az(self, *args, **kwargs):
        return self.run("az", *args, "--only-show-errors", "--output", "json", **kwargs)

    def gh(self, path, method="GET", body=None, raw=False, missing_ok=False):
        require(not missing_ok or (method == "GET" and "/releases/tags/" in path and not raw),
                "Optional GitHub response is restricted to release-by-tag reads")
        if method != "GET" and not self.gh_verified:
            expected = self.cfg("operator_login")
            user = self.run("gh", "api", "--hostname", "github.com", "user")
            require(user.get("type") == "User" and user.get("login", "").casefold() == expected.casefold(),
                    "GitHub operator login mismatch; use the operator's own gh auth login")
            self.gh_verified = True
        args = ["gh", "api", "--method", method, path]
        args += ["--hostname", "github.com"]
        if body is not None:
            args += ["--input", "/dev/stdin"]
        if missing_ok:
            # https://cli.github.com/manual/gh_api (--include exposes HTTP status).
            response = self.run(*args, "--include", raw=True, not_found=True)
            header, payload = re.split(rb"\r?\n\r?\n", response, maxsplit=1)
            status = re.match(rb"HTTP/\S+ ([0-9]{3})[ \r\n]", header)
            require(status and status[1] in (b"200", b"404"), "Unexpected release HTTP status")
            return None if status[1] == b"404" else json.loads(payload)
        return self.run(*args, data=pack(body) if body is not None else None,
                        change=method != "GET", raw=raw)

    def gh_pages(self, path, key=None):
        """Every entry of a paged GitHub listing, or a refusal: only a page with fewer than 100 entries is the last one."""
        # https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api
        entries = []
        for number in range(1, 101):
            page = self.gh(f"{path}?per_page=100&page={number}")
            page = page.get(key) if key else page
            require(isinstance(page, list), f"GitHub listing is unreadable: {path}")
            entries += page
            if len(page) < 100:
                return entries
        raise Refusal(f"GitHub listing has more than 100 pages: {path}")

    def setting(self, path, body):
        if "/actions/variables/" in path:
            parent, name = path.rsplit("/", 1)
            variables = self.gh(parent + "?per_page=100")
            require(variables.get("total_count", 0) < 100, "Variable inventory needs pagination")
            old = next((v for v in variables.get("variables", []) if v["name"] == name), None)
            if old != body:
                self.gh(path if old else parent, "PATCH" if old else "POST", body)
            if self.a.apply:
                require(subset(body, self.gh(path)), "Variable readback mismatch")
            return
        current = self.gh(path)
        if not subset(body, current):
            self.gh(path, "PUT", body)
        if self.a.apply:
            require(subset(body, self.gh(path)), "GitHub setting readback mismatch")

    def cfg(self, name):
        value = getattr(self.a, name, None) or self.config.get(name)
        require(value is not None and value != "", f"Missing --{name.replace('_', '-')} or bootstrap.json {name}")
        return value

    def source_repo(self):
        """Return the source that authorises privileged refs: once bootstrap.json records it, a flag cannot override it."""
        recorded = self.config.get("source_repo")
        flag = getattr(self.a, "source_repo", None)
        require(not (recorded and flag and flag != recorded),
                f"--source-repo {flag} differs from source_repo {recorded} recorded in bootstrap.json; the recorded source authorises privileged refs")
        return self.cfg("source_repo")

    def repo(self):
        return f"{self.cfg('org')}/{self.cfg('instance_repo')}"

    def operator(self, subscription):
        account = self.az("account", "show", "--subscription", subscription)
        require(account.get("user", {}).get("type") == "user", "Operator's own az user login required: run az login with your own user")
        # `az ad` has no --subscription and asks the tenant of the default subscription. The token of this subscription
        # asks its own tenant, where a guest operator has another object ID.
        # https://learn.microsoft.com/en-us/graph/api/user-get
        token = self.az("account", "get-access-token", "--subscription", subscription, "--resource", "https://graph.microsoft.com/")["accessToken"]
        user = self.http("GET", "https://graph.microsoft.com/v1.0/me", token)
        roles = self.az("role", "assignment", "list", "--assignee-object-id", user["id"],
                        "--scope", f"/subscriptions/{subscription}", "--include-inherited", "--subscription", subscription)
        require(any(r.get("roleDefinitionName") == "Owner" for r in roles), "Operator must be Owner: give the Owner role on the "
                "subscription to your own user, not only to a group that you are in")
        return user["id"], account["tenantId"]

    def retry(self, fn, wait=RETRY, on=Refusal, waiting=None):
        """on: the refusals that are worth another attempt. waiting: a line to print before each wait."""
        attempts = wait[0] if self.a.attempts is None else self.a.attempts
        delay = wait[1] if self.a.retry_delay is None else self.a.retry_delay
        interrupted = self.interrupted
        for attempt in range(attempts):
            try:
                return fn()
            except on:
                # An interrupt is a refusal too: end the wait. Cleanup after an interrupt still retries.
                if attempt + 1 == attempts or self.interrupted != interrupted:
                    raise
                if waiting:
                    progress(waiting, flush=True)
                time.sleep(delay)

    def role_ready(self, fn):
        """Wait until a data role that this run has just assigned works: fn is a read that needs the role."""
        told = []
        def read():
            try:
                return fn()
            except Refusal:
                if not told and not self.interrupted:
                    told.append(True)
                    progress("WAITING for the new Azure role to work. This can take 10 minutes; the read is repeated until then", flush=True)
                raise
        try:
            return self.retry(read, ROLE_WAIT)
        except Refusal:
            if self.interrupted:
                raise
            raise Refusal("A new Azure role does not work yet (Azure can need 10 minutes and sometimes more). Wait a few minutes and run the "
                          "same command again. If it refuses here again, check that your network reaches Azure Storage and Key Vault") from None

    def grant(self, scope, role, subscription):
        principal, _ = self.operator(subscription)
        # Record the deterministic assignment ID BEFORE sending a mutation. Even
        # a lost HTTP response or SIGTERM leaves enough information for cleanup.
        name = str(uuid.uuid4())
        assignment = f"{scope}/providers/Microsoft.Authorization/roleAssignments/{name}"
        entry = {"id": assignment, "subscription": subscription}
        self.ledger.append(entry)
        if self.a.apply:
            self.save("assignments.json", self.ledger)
        self.az("role", "assignment", "create", "--name", name, "--assignee-object-id", principal,
                "--assignee-principal-type", "User", "--role", role, "--scope", scope,
                "--subscription", subscription, change=True)
        if self.a.apply:
            def verify():
                result = self.az("role", "assignment", "list", "--scope", scope, "--subscription", subscription)
                require(any(r.get("id", "").lower() == assignment.lower() and
                            r.get("principalId") == principal and r.get("roleDefinitionName") == role and
                            r.get("scope", "").lower() == scope.lower() for r in result), "Temporary grant has not propagated")
            self.retry(verify)

    def storage_grant(self, resource, role, subscription):
        # Account deletion locks inherit down to container RBAC assignments.
        # A temporary grant must be removable without touching those locks.
        match = re.fullmatch(r"(/subscriptions/[^/]+/resourceGroups/[^/]+)(?:/providers/Microsoft.Storage/storageAccounts/[^/]+(?:/blobServices/default/containers/[^/]+)?)?", resource)
        require(match and match[1].startswith(f"/subscriptions/{subscription}/"), "Invalid temporary storage grant boundary")
        rg = match[1]
        locks = self.az("lock", "list", "--subscription", subscription)
        require(not any(lock.get("id", "").lower().split("/providers/microsoft.authorization/locks/")[0]
                        in (f"/subscriptions/{subscription}".lower(), rg.lower()) for lock in locks),
                "Temporary storage grant requires an unlocked vault RG with no inherited lock")
        self.grant(rg, role, subscription)

    def restore_locks(self):
        failures = []
        for entry in list(reversed(self.lock_ledger)):
            try:
                self.az("rest", "--method", "put", "--url",
                        "https://management.azure.com" + entry["id"] + "?api-version=2016-09-01",
                        "--body", json.dumps({"properties": entry["properties"]}),
                        "--subscription", entry["subscription"], change=True)
                def restored():
                    locks = self.az("lock", "list", "--subscription", entry["subscription"])
                    require(any(lock.get("id", "").lower() == entry["id"].lower() and
                                subset(entry["properties"], lock) for lock in locks), "Storage lock restoration readback failed")
                self.retry(restored)
                self.lock_ledger.remove(entry)
                self.save("locks.json", self.lock_ledger)
            except (Refusal, ValueError, KeyError, OSError, subprocess.SubprocessError):
                failures.append(entry)
        require(not failures, "Storage lock restoration readback failed: rerun cleanup --apply using locks.json before continuing")

    def unlock_role_scopes(self, scopes):
        # CanNotDelete locks inherit to RBAC assignments. Persist recovery data
        # before unlocking, and restore in cleanup even after a failed destroy.
        affected = []
        for subscription in sorted({scope.split("/")[2] for scope in scopes}):
            locks = self.az("lock", "list", "--subscription", subscription)
            for lock in locks:
                lock_scope = lock["id"].lower().split("/providers/microsoft.authorization/locks/")[0]
                if not any(scope.lower() == lock_scope or scope.lower().startswith(lock_scope + "/") for scope in scopes):
                    continue
                require(lock.get("level") == "CanNotDelete" and re.fullmatch(
                    r"/subscriptions/[^/]+/resourcegroups/[^/]+/providers/microsoft.storage/storageaccounts/[^/]+", lock_scope),
                    "Revocation can temporarily remove only storage account CanNotDelete locks")
                affected.append({"id": lock["id"], "subscription": subscription,
                                 "properties": {k: lock[k] for k in ("level", "notes", "owners") if lock.get(k) is not None}})
        # Validate the entire inventory and operator access before any unlock.
        for subscription in sorted({entry["subscription"] for entry in affected}):
            self.operator(subscription)
        for entry in affected:
            self.lock_ledger.append(entry)
            self.save("locks.json", self.lock_ledger)
            self.az("lock", "delete", "--ids", entry["id"], "--subscription", entry["subscription"], change=True)
            def absent():
                locks = self.az("lock", "list", "--subscription", entry["subscription"])
                require(not any(lock.get("id", "").lower() == entry["id"].lower() for lock in locks),
                        "Storage lock removal readback failed")
            self.retry(absent)

    def cleanup(self):
        if not self.a.apply:
            if self.lock_ledger:
                progress("DRY-RUN: restore every storage lock in locks.json and verify its level/notes before clearing the ledger")
            for entry in reversed(self.ledger):
                self.az("role", "assignment", "delete", "--ids", entry["id"], "--subscription", entry["subscription"], change=True)
            if self.ledger:
                progress("DRY-RUN: read back removal of every temporary assignment; retain ledger if cleanup fails")
            return
        lock_failure = None
        try:
            self.restore_locks()
        except Refusal as exc:
            lock_failure = exc
        failures = []
        for entry in list(reversed(self.ledger)):
            try:
                self.az("role", "assignment", "delete", "--ids", entry["id"],
                        "--subscription", entry["subscription"], change=True)
                def absent():
                    remaining = self.az("role", "assignment", "list", "--scope", entry["id"].split("/providers/Microsoft.Authorization")[0],
                                        "--subscription", entry["subscription"])
                    require(not any(r.get("id", "").lower() == entry["id"].lower() for r in remaining),
                            "Temporary assignment still present")
                self.retry(absent)
                self.ledger.remove(entry)
                self.save("assignments.json", self.ledger)
            except (Refusal, ValueError, KeyError, OSError, subprocess.SubprocessError):
                failures.append(entry)
        if lock_failure:
            raise lock_failure
        require(not failures, "CLEANUP FAILED: rerun cleanup --apply using assignments.json before continuing")

    def gate_check(self):
        receipt = self.load("config/receipts/bootstrap.json", {})
        require(receipt.get("gates_verified") is True, "init reviewer probe must be verified first")
        self.check_environments(receipt["reviewers"])
        template = self.gh(f"repos/{self.repo()}/actions/oidc/customization/sub")
        require(template.get("include_claim_keys") == CLAIMS and template.get("use_immutable_subject") is True,
                "OIDC template/immutable subject readback mismatch")

    def configure_environments(self, reviewers):
        """init: OIDC subject template, environments, reviewers and main-only deployment branches (idempotent)."""
        self.setting(f"repos/{self.repo()}/actions/oidc/customization/sub",
                     {"use_default": False, "include_claim_keys": CLAIMS, "use_immutable_subject": True})
        for env in sorted(set(ENV.values())):
            body = {"deployment_branch_policy": None if env == "plan" else {"protected_branches": False, "custom_branch_policies": True}}
            if env != "plan":
                body["can_admins_bypass"] = False
            if env in ("production", "restore"):
                body.update(reviewers=[{"type": "User", "id": u} for u in reviewers],
                            prevent_self_review=len(reviewers) >= 2)
            self.gh(f"repos/{self.repo()}/environments/{env}", "PUT", body)
            if env != "plan":
                path = f"repos/{self.repo()}/environments/{env}/deployment-branch-policies"
                branches = self.gh(path).get("branch_policies", [])
                require(not any(b["name"] != "main" or b.get("type", "branch") != "branch" for b in branches), "Unexpected deployment branch policy")
                if not branches:
                    self.gh(path, "POST", {"name": "main", "type": "branch"})

    def check_selected_actions(self, selected, source, sha, exists):
        """init: the probe and the reusable of every caller init will stage (absent on the instance's main) must be allowed,
        and so must the actions that these workflows use."""
        import fnmatch
        present = set()
        if exists:
            try:
                tree = self.gh(f"repos/{self.repo()}/git/trees/main?recursive=1")
                present = set() if tree.get("truncated") else {e["path"] for e in tree.get("tree", [])}
            except Refusal:
                present = set()  # unreadable: every caller may be staged, so check them all
        pinned = ["sf-oidc-probe.yml", *(n for n in template_callers() if f".github/workflows/{n}" not in present)]
        def allowed(action):
            return any(fnmatch.fnmatchcase(action, p) for p in selected.get("patterns_allowed", []))
        require(all(allowed(f"{source}/.github/workflows/{name}@{sha}") for name in pinned), ACTIONS_REFUSAL)
        # "Allow actions created by GitHub" covers the organizations actions and github:
        # https://docs.github.com/en/organizations/managing-organization-settings/disabling-or-limiting-github-actions-for-your-organization
        used = {action for name in pinned for action in
                re.findall(r"(?m)^\s*(?:- )?uses: ([\w.-]+/[^\s@]+@\S+)", (ROOT / ".github/workflows" / name).read_text())}
        refused = sorted(a for a in used if not (allowed(a) or selected.get("github_owned_allowed") is True and a.startswith(("actions/", "github/"))))
        require(not refused, "The organization allows only selected Actions, and not these that the pinned workflows use: " + ", ".join(refused)
                + "; select 'Allow actions created by GitHub' in the organization's Actions settings, or allow each one, for example with actions/checkout@*")

    def check_environments(self, reviewers):
        for env in sorted(set(ENV.values())):
            result = self.gh(f"repos/{self.repo()}/environments/{env}")
            policy = result.get("deployment_branch_policy")
            if env == "plan":
                require(policy is None, "plan must have no branch restriction")
            else:
                require(result.get("can_admins_bypass") is False, "Environment admin bypass must be disabled")
                require(policy == {"protected_branches": False, "custom_branch_policies": True}, "Branch protection readback mismatch")
                branches = self.gh(f"repos/{self.repo()}/environments/{env}/deployment-branch-policies")["branch_policies"]
                require([(b["name"], b.get("type", "branch")) for b in branches] == [("main", "branch")], "Only main may deploy")
            rules = result.get("protection_rules", [])
            review = [r for r in rules if r.get("type") == "required_reviewers"]
            if env in ("production", "restore"):
                require(len(review) == 1 and review[0].get("prevent_self_review") == (len(reviewers) >= 2)
                        and sorted(r["reviewer"]["id"] for r in review[0]["reviewers"]) == sorted(reviewers),
                        "Reviewer protection-rule readback mismatch")
            else:
                require(not review, "plan/ops must remain unattended")

    def machine_user(self, required=False):
        machine = self.cfg("machine_user") if required else self.a.machine_user or self.config.get("machine_user")
        if machine is not None:
            require(isinstance(machine, str) and LOGIN.fullmatch(machine), "Invalid machine user login")
            owners = [self.cfg("operator_login"), *(self.a.reviewer or self.config.get("reviewer", "")).split(",")]
            require(machine.casefold() not in {u.casefold() for u in owners},
                    "Machine user must not be the operator or a reviewer")
        return machine

    def machine_role(self, machine):
        """The machine user's role when it is below maintain, else None."""
        # Legacy permission maps maintain to write; use role_name (probe P23).
        # https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user
        try:
            role = self.gh(f"repos/{self.repo()}/collaborators/{machine}/permission").get("role_name")
            return role if role in ("read", "triage", "write") else None
        except Exception:
            return None

    def ruleset_body(self, stem, source_id, sha, team, solo_id=None):
        """Share the security-sensitive payload construction with rulesets apply."""
        body = json.loads((HERE.parent / "rulesets" / (stem + ".json")).read_text())
        body["enforcement"] = "active"
        if stem == "instance-repo" and solo_id is not None:
            # One named account and pull requests only: a role or OrganizationAdmin would also cover later admins and
            # owners, and "pull_request" still blocks a direct push, a force push and deletion of main for the operator.
            # https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset
            # https://github.blog/changelog/2026-05-07-repository-rulesets-user-bypass-and-branch-renaming/
            body["bypass_actors"] = [{"actor_id": solo_id, "actor_type": "User", "bypass_mode": "pull_request"}]
        if stem == "org-merge-gate":
            body["conditions"]["repository_name"]["include"] = [self.cfg("instance_repo")]
            body["rules"][0]["parameters"]["workflows"][0].update(repository_id=source_id, sha=sha)
        if stem == "public-release-tags":
            require(isinstance(team, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", team), "Invalid release team slug")
            owner = self.source_repo().split("/")[0]
            # https://docs.github.com/en/rest/teams/teams#get-a-team-by-name
            try:
                team_id = self.gh(f"orgs/{owner}/teams/{team}").get("id")
            except Refusal:
                raise Refusal(f"release team {team} lookup failed") from None
            require(type(team_id) is int and team_id > 0, f"release team {team} is unresolved")
            for actor in body["bypass_actors"]:
                if actor["actor_type"] == "Team":
                    actor["actor_id"] = team_id
        return body

    def only_operator_reviews(self):
        """Whether the reviewers that init recorded (and wrote to CODEOWNERS) are the operator alone."""
        operator = self.a.operator_login or self.config.get("operator_login") or ""
        return operator != "" and [u.casefold() for u in self.config.get("reviewer", "").split(",")] == [operator.casefold()]

    def merge_mode(self, machine):
        reason = "no rulesets receipt"
        try:
            if not (self.home / "config/receipts/rulesets.json").exists():
                return "operator-only", reason
            reason = "rulesets receipt invalid"
            receipt = gate.load_receipt(self.load("config/receipts/rulesets.json"))
            rules = receipt.get("rulesets", {})
            for stem in ("org-merge-gate", "public-release-tags"):
                reason = "receipt lacks " + stem
                require(stem in rules, reason)
            reason = "source repository ID differs"
            source = self.source_repo()
            source_id = self.gh(f"repos/{source}").get("id")
            require(gate.positive(source_id) and source_id == receipt["source_repository_id"], reason)
            reason = "org merge-gate ruleset readback mismatch"
            actual = self.gh(f"orgs/{self.cfg('org')}/rulesets/{rules['org-merge-gate']}")
            expected = self.ruleset_body("org-merge-gate", source_id, receipt["gate_sha"], None)
            conditions = actual["conditions"]
            selector = conditions["repository_name"]
            expected.pop("conditions")
            ref_condition = json.loads((HERE.parent / "rulesets/org-merge-gate.json").read_text())["conditions"]["ref_name"]
            require(type(actual.get("id")) is int and actual["id"] == rules["org-merge-gate"]
                    and subset(expected, actual) and actual.get("bypass_actors") == []
                    and conditions.get("ref_name") == ref_condition and selector.get("protected") is False
                    and isinstance(selector["include"], list) and isinstance(selector["exclude"], list)
                    and self.cfg("instance_repo") in selector["include"] and self.cfg("instance_repo") not in selector["exclude"], reason)
            reason = "branch rules do not list the receipt's gate rule"
            require(gate.rule_active(self.repo(), receipt, lambda path: self.gh(path.lstrip("/"))), reason)
            reason = "public-release-tags ruleset inactive"
            actual = self.gh(f"repos/{source}/rulesets/{rules['public-release-tags']}")
            require(type(actual.get("id")) is int and actual["id"] == rules["public-release-tags"]
                    and actual.get("enforcement") == "active" and actual.get("target") == "tag", reason)
            reason = "public-release-tags ruleset readback mismatch"
            expected = self.ruleset_body("public-release-tags", source_id, receipt["gate_sha"], self.config.get("release_team"))
            require(subset(expected, actual), reason)
            reason = "instance ruleset readback mismatch"
            require("instance-repo" in rules, reason)
            actual = self.gh(f"repos/{self.repo()}/rulesets/{rules['instance-repo']}")
            require(type(actual.get("id")) is int and actual["id"] == rules["instance-repo"]
                    and subset(self.ruleset_body("instance-repo", source_id, receipt["gate_sha"], None), actual), reason)
            reason = "no machine user configured"
            require(machine is not None, reason)
            reason = "machine user role is not below maintain"
            role = self.machine_role(machine)
            require(role, reason)
            # The carve-out removes the CODEOWNER, so this approval must count: only write access gives that.
            # https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets
            reason = f"machine user role {role} cannot give a required approval; grant it the write role and rerun init"
            require(role == "write", reason)
            return "required-workflow", None
        except Exception:
            # An interrupted read says nothing about the carve-out: do not go on and stage operator-only CODEOWNERS.
            require(not self.interrupted, "Interrupted while reading the merge mode; no CODEOWNERS was staged")
            return "operator-only", reason

    def pending_carve_out(self):
        """Name each open bootstrap pull request of an earlier run that still removes the code owner of the callers."""
        # The operator decides: merge_mode also fails on a read error, so init never closes a pull request itself.
        # https://docs.github.com/en/rest/pulls/pulls#list-pull-requests (without a state it lists the open ones)
        endpoint = f"repos/{self.repo()}"
        for pull in self.gh_pages(f"{endpoint}/pulls"):
            head = pull["head"]
            # The branch of a fork can have the same name.
            if (not re.fullmatch(r"sf-bootstrap-[0-9a-f]{20}", head["ref"])
                    or (head.get("repo") or {}).get("id") != pull["base"]["repo"]["id"]):
                continue
            # Only a change relative to the merge base counts: an inherited CODEOWNERS changes nothing on main.
            changed = self.gh(f"{endpoint}/compare/main...{head['ref']}").get("files")
            require(isinstance(changed, list) and len(changed) < 300, "Bootstrap PR comparison incomplete")
            if (any(f["filename"] == ".github/CODEOWNERS" and f["status"] in ("added", "modified") for f in changed)
                    and gate.codeowners_mode(self.head_file(head["ref"], ".github/CODEOWNERS")) == "carve-out"):
                progress(f"NOTICE do not merge pull request {pull['number']} ({head['ref']}): it removes the code owner of the ph-* callers, "
                         "but the MERGE MODE line above says why that is not allowed now. Close it, or correct the reason and rerun init")

    def head_sha(self):
        # https://docs.github.com/en/rest/git/refs#get-a-reference
        head = self.gh(f"repos/{self.repo()}/git/ref/heads/main")["object"]["sha"]
        require(gate.valid_sha(head), "clearance value invalid")
        return head

    def head_file(self, head, path):
        # SHA-pinned contents reads avoid the fixture's intentionally minimal trees.
        # https://docs.github.com/en/rest/repos/contents#get-repository-content
        value = self.gh(f"repos/{self.repo()}/contents/{path}?ref={head}")
        return base64.b64decode(value["content"].replace("\n", ""), validate=True).decode("utf-8")

    def clearance_variables(self):
        # https://docs.github.com/en/rest/actions/variables
        return self.bounded_inventory(f"repos/{self.repo()}/actions/variables", "variables", "Variable inventory needs pagination")

    def bounded_inventory(self, path, key, message):
        value = self.gh(path + "?per_page=100")
        items, total = value.get(key), value.get("total_count")
        require(type(total) is int and 0 <= total < 100 and isinstance(items, list) and len(items) == total
                and all(isinstance(v, dict) and isinstance(v.get("name"), str) for v in items)
                and len({v["name"].casefold() for v in items}) == total, message)
        return items

    def no_clearance_shadow(self):
        # Environment variables take precedence over repository variables (probe P23).
        # https://docs.github.com/en/rest/deployments/environments#list-environments
        # https://docs.github.com/en/actions/reference/workflows-and-actions/variables
        envs = self.bounded_inventory(f"repos/{self.repo()}/environments", "environments", "Environment inventory needs pagination")
        for env in envs:
            name = urllib.parse.quote(env["name"], safe="")
            values = self.bounded_inventory(f"repos/{self.repo()}/environments/{name}/variables", "variables", "Environment variable inventory needs pagination")
            require(not any(v["name"].casefold() == gate.CLEARANCE_VARIABLE.casefold() for v in values),
                    "an environment defines SF_MERGE_GATE_CLEARANCE")

    def clearance_value(self, mode, head, receipt):
        try:
            rule = gate.gate_rule(self.repo(), "main", lambda path: self.gh(path.lstrip("/"))) if mode == "carve-out" else None
            if mode == "carve-out":
                require(rule is not None and rule["ruleset_id"] == receipt["rulesets"]["org-merge-gate"]
                        and rule["sha"] == receipt["gate_sha"] and rule["repository_id"] == receipt["source_repository_id"],
                        "clearance value invalid")
            return gate.format_clearance(mode=mode, anchor=head, ruleset_id=rule["ruleset_id"] if rule else None,
                gate_sha=rule["sha"] if rule else None, cleared_at=_utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"))
        except Exception:
            raise Refusal("clearance value invalid") from None

    def clearance_text(self):
        """The live clearance variable's value, or None when the variable does not exist."""
        return next((v.get("value") for v in self.clearance_variables() if v["name"] == gate.CLEARANCE_VARIABLE), None)

    def set_clearance(self, text):
        self.setting(f"repos/{self.repo()}/actions/variables/{gate.CLEARANCE_VARIABLE}", {"name": gate.CLEARANCE_VARIABLE, "value": text})

    def record_clearance(self):
        """Remember that a first clearance was attempted or seen: init never writes one again, only gate-clear does."""
        if self.a.apply and self.config.get("clearance_initialized") is not True:
            self.config["clearance_initialized"] = True
            self.save("bootstrap.json", self.config)

    def first_clearance(self, mode, receipt, anchor=None):
        old = next((v for v in self.clearance_variables() if v["name"] == gate.CLEARANCE_VARIABLE), None)
        if old is not None:
            self.record_clearance()
            progress("NOTICE SF_MERGE_GATE_CLEARANCE exists; replace it only with sf-bootstrap.sh gate-clear")
            parsed = gate.parse_clearance(old.get("value"))
            if parsed is None or parsed["mode"] != mode:
                progress("NOTICE clearance mode differs from CODEOWNERS mode or is not canonical: logins refuse until sf-bootstrap.sh gate-clear")
            return
        if self.config.get("clearance_initialized") is True:
            progress("NOTICE SF_MERGE_GATE_CLEARANCE missing; restore it only with sf-bootstrap.sh gate-clear")
            return
        self.no_clearance_shadow()
        head = self.head_sha()
        # The anchor must be the commit at which CODEOWNERS and the rulesets receipt were last verified (issue #108).
        require(anchor in (None, head), "main moved after bootstrap verified CODEOWNERS and the rulesets receipt; rerun the same command")
        require(not gate.latch_statuses(self.repo(), head, lambda path: self.gh(path.lstrip("/"))),
                "the new anchor carries a latch status; wait for the next commit")
        text = self.clearance_value(mode, head, receipt)
        # Recorded first: after an interrupted write only the Owner's gate-clear continues, never a second first clearance.
        self.record_clearance()
        # Create, never update: a clearance that another writer added after the check above is not replaced.
        # https://docs.github.com/en/rest/actions/variables#create-a-repository-variable
        variables = f"repos/{self.repo()}/actions/variables"
        self.gh(variables, "POST", {"name": gate.CLEARANCE_VARIABLE, "value": text})
        require(self.gh(f"{variables}/{gate.CLEARANCE_VARIABLE}").get("value") == text, "Variable readback mismatch")
        progress("CLEARANCE written " + text)

    def review_commits(self, previous, head, get):
        """Commits for the Owner to read, newest first: each one that touches a workflow or a CODEOWNERS file."""
        owners = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
        if previous and previous["anchor"] == head:
            return []
        why = "no old anchor to start from"
        if previous:
            import gate_history
            root = f"/repos/{self.repo()}"
            # https://docs.github.com/en/rest/commits/commits#compare-two-commits
            try:
                ahead = get(f"{root}/compare/{previous['anchor']}...{head}?per_page=1").get("status") == "ahead"
                why = f"the old anchor {previous['anchor']} is not on main"
            except Refusal:
                if self.interrupted:
                    raise
                ahead, why = False, f"GitHub could not compare the old anchor {previous['anchor']} with main"
            if ahead:
                # The interval and each commit's own file list, as the login check reads them (gate_history): commit
                # dates and path-list order cannot hide a commit, and an incomplete answer refuses.
                try:
                    commits = []
                    for sha in gate_history._interval(root, previous["anchor"], head, get):
                        files = gate.pages(f"{root}/commits/{sha}", get, key="files")
                        # GitHub lists at most 3000 files of a commit: a list that long may be cut, so show the commit.
                        # https://docs.github.com/en/rest/commits/commits#get-a-commit
                        if len(files) >= 3000 or any(name in owners or name.startswith(".github/workflows/")
                                for file in files for name in (file["filename"], file.get("previous_filename") or "")):
                            commits.append(sha)
                    return commits[::-1]
                except Exception:
                    raise Refusal("Commit review listing incomplete") from None
        progress(f"NOTICE {why}: the review list covers the whole history")
        # Path-filtered lists are newest first; merge by committer date when provided.
        # https://docs.github.com/en/rest/commits/commits#list-commits
        commits = {}
        for path in (".github/workflows", *owners):
            for number in range(1, gate.PAGE_CAP + 1):
                batch = self.gh(f"repos/{self.repo()}/commits?sha=main&path={path}&per_page=100&page={number}")
                require(isinstance(batch, list) and len(batch) <= 100, "Commit review listing incomplete")
                for commit in batch:
                    sha = commit.get("sha")
                    require(gate.valid_sha(sha), "Commit review listing invalid")
                    commits.setdefault(sha, commit.get("commit", {}).get("committer", {}).get("date", ""))
                if len(batch) < 100:
                    break
            else:
                raise Refusal("Commit review listing incomplete")
        return sorted(commits, key=lambda sha: commits[sha], reverse=True)

    def gate_clear(self):
        # https://docs.github.com/en/rest/users/users#get-the-authenticated-user
        # https://docs.github.com/en/rest/repos/repos#get-a-repository
        login = self.gh("user").get("login")
        repo = self.repo()
        require(isinstance(login, str) and LOGIN.fullmatch(login)
                and self.gh(f"repos/{repo}").get("permissions", {}).get("admin") is True,
                "gate-clear requires an instance admin login")
        machine = self.a.machine_user or self.config.get("machine_user")
        if machine is not None:
            require(isinstance(machine, str) and LOGIN.fullmatch(machine), "Invalid machine user login")
            require(machine.casefold() != login.casefold(), "gate-clear must not run as the machine user")
            self.machine_user(required=True)
        head = self.head_sha()
        require(machine is None or self.machine_role(machine), "machine user role must be below maintain (decision 12)")
        try:
            codeowners = self.head_file(head, ".github/CODEOWNERS")
            receipt = gate.load_receipt(json.loads(self.head_file(head, "config/receipts/rulesets.json")))
            mode = gate.codeowners_mode(codeowners)
            if mode == "carve-out":
                require({"org-merge-gate", "public-release-tags"} <= receipt.get("rulesets", {}).keys(), "invalid")
        except Exception:
            raise Refusal("rulesets receipt missing or invalid in the instance repository") from None
        # In operator-only mode a CODEOWNER approves every caller change, so no machine user has to exist. The mode is
        # read from main, and a login refuses a clearance whose mode differs from CODEOWNERS (gate._latched).
        require(machine is not None or mode == "operator-only", "Missing --machine-user or bootstrap.json machine_user")
        get = lambda path: self.gh(path.lstrip("/"))
        old = self.clearance_text()
        # After a refresh that died before its latch check, the anchor and latches to review are those of the value it replaced.
        pending = self.config.get("clearance_refresh")
        previous = gate.parse_clearance(pending["previous"] if pending and old == pending["text"] else old)
        self.no_clearance_shadow()
        for sha in self.review_commits(previous, head, get):
            progress("REVIEW commit " + sha)
        # Two anchors only after such a refresh: a latch job reads the live value, so it posts at that value's anchor.
        for anchor in dict.fromkeys(value["anchor"] for value in (previous, gate.parse_clearance(old)) if value):
            for status in gate.latch_statuses(repo, anchor, get):
                creator = status.get("creator")
                fields = [(creator.get("login") if isinstance(creator, dict) else None, LOGIN.pattern),
                    (status.get("created_at"), r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"),
                    (status.get("state"), r"error|failure|pending|success"),
                    (status.get("target_url"), r"https://github\.com/" + re.escape(repo) + r"/actions/runs/[0-9]+"),
                    (status.get("description"), r"[A-Za-z0-9 .,:;()_/-]{0,140}")]
                values = [value if isinstance(value, str) and re.fullmatch(pattern, value) else
                          "<none>" if i == 3 and value is None else "<unprintable>"
                          for i, (value, pattern) in enumerate(fields)]
                progress("REVIEW latch " + " ".join(values))
        progress("REVIEW the API does not show who last wrote SF_MERGE_GATE_CLEARANCE; confirm you wrote the old value")
        # After the lists: the Owner needs them while the window is still open, to decide what to revert.
        require(mode != "carve-out" or gate.rule_active(repo, receipt, get),
                "merge gate window is open; restore the rule or re-run init --apply first")
        if not self.a.apply:
            progress(f"DRY-RUN: confirm with --confirm {head} --apply")
            return
        require(self.a.confirm, "--apply requires --confirm")
        require(self.a.confirm == head, f"--confirm must equal the default-branch head {head}")
        require(not gate.latch_statuses(repo, head, get), "the new anchor carries a latch status; wait for the next commit")
        text = self.clearance_value(mode, head, receipt)
        require(self.clearance_text() == old, "SF_MERGE_GATE_CLEARANCE changed during the review; run gate-clear again and review the new value")
        self.record_clearance()
        self.set_clearance(text)
        self.pending_refresh(None)
        progress("CLEARANCE " + text)
        progress("NEXT: the monitor resolves the merge-gate-missing alert on its next clean run")

    def withdraw_clearance(self, text, previous):
        """Put the previous clearance back, but only in place of the value this run wrote; say what is left."""
        # GitHub has no conditional variable update, so read the value just before the write. The previous value
        # refuses logins: its gate_sha or rule ID no longer matches the re-pinned rule.
        # https://docs.github.com/en/rest/actions/variables#update-a-repository-variable
        current = self.clearance_text()
        if current == text:
            self.set_clearance(previous)
            return "the previous clearance was restored"
        return ("the previous clearance is still in place" if current == previous else
                "another writer changed the clearance and it was left as it is")

    def pending_refresh(self, value):
        """Record a refresh that is written but not yet checked for latches (None: finished), so that a kill -9 cannot hide it."""
        if self.config.get("clearance_refresh") != value:
            self.config["clearance_refresh"] = value
            self.save("bootstrap.json", self.config)

    def replace_clearance(self, anchor, head, previous, text, get, written=False):
        """Write the refreshed clearance and keep it only when no latch appeared meanwhile."""
        if not written:
            if self.clearance_text() != previous:
                progress("NOTICE SF_MERGE_GATE_CLEARANCE changed during the refresh and was left as it is; review it with sf-bootstrap.sh gate-clear")
                return
            self.pending_refresh({"anchor": anchor, "head": head, "previous": previous, "text": text})
        failure = "latch status could not be posted at the new anchor"
        try:
            try:
                if not written:
                    self.set_clearance(text)
            except Exception as error:
                # A failed readback, a lost answer or a signal: the value may be live without its latch check.
                failure = f"the clearance refresh did not finish ({error if isinstance(error, Refusal) else 'invalid response'})"
                raise
            # A latch job holding the old clearance may post between the check and the write.
            try:
                clean = not gate.latch_statuses(self.repo(), anchor, get) and not gate.latch_statuses(self.repo(), head, get)
            except Exception:
                clean = False
            if self.interrupted:
                # The signal ended a status read, which is no sign of a latch: post no permanent status for it.
                failure = "the clearance refresh was interrupted during its latch check"
                raise Refusal(failure)
            if clean:
                self.pending_refresh(None)
                progress("CLEARANCE refreshed " + text)
                return
            require(gate.mark_latched(self.repo(), text, None, lambda path, body: self.gh(path.lstrip("/"), "POST", body)), failure)
        except Exception:
            # Twice: a signal raises only once (main), so it cannot stop the second attempt.
            for final in (False, True):
                try:
                    left = self.withdraw_clearance(text, previous)
                    break
                except Exception:
                    require(not final, f"{failure} and the previous clearance could not be restored; logins may accept the new clearance; run sf-bootstrap.sh gate-clear now")
            self.pending_refresh(None)
            raise Refusal(f"{failure}; {left}; run sf-bootstrap.sh gate-clear") from None
        self.pending_refresh(None)
        progress("NOTICE a latch status appeared during the clearance refresh; logins stay refused; run sf-bootstrap.sh gate-clear")

    def refresh_clearance(self, receipt):
        old = next((v for v in self.clearance_variables() if v["name"] == gate.CLEARANCE_VARIABLE), None)
        pending = self.config.get("clearance_refresh")
        if pending and old is not None and old.get("value") == pending["text"]:
            # An earlier run died between this write and its latch check: do the check now.
            self.replace_clearance(**pending, get=lambda path: self.gh(path.lstrip("/")), written=True)
        elif pending:
            self.pending_refresh(None)
        if old is not None:
            previous = gate.parse_clearance(old.get("value"))
            if previous is None:
                progress("NOTICE merge-gate clearance is not canonical; run sf-bootstrap.sh gate-clear")
            elif previous["mode"] == "carve-out" and (previous["ruleset_id"], previous["gate_sha"]) != (receipt["rulesets"].get("org-merge-gate"), receipt["gate_sha"]):
                # An external source's receipt has no org-merge-gate: clearance_value then refuses the refresh.
                try:
                    import gate_history
                    require(self.gh(f"repos/{self.repo()}").get("default_branch") == "main", "unsafe clearance refresh")
                    head = self.head_sha()
                    get = lambda path: self.gh(path.lstrip("/"))
                    require(gate.codeowners_mode(self.head_file(head, ".github/CODEOWNERS")) == "carve-out"
                            and not gate.latch_statuses(self.repo(), previous["anchor"], get)
                            and not gate.latch_statuses(self.repo(), head, get)
                            and gate_history.gate_runs_cover(self.repo(), previous["anchor"], head, previous["gate_sha"], get) is True,
                            "unsafe clearance refresh")
                    text = self.clearance_value("carve-out", head, receipt)
                except Exception:
                    progress("NOTICE org-merge-gate re-pinned: the clearance was not refreshed; run sf-bootstrap.sh gate-clear")
                else:
                    self.replace_clearance(previous["anchor"], head, old["value"], text, get)
        try:
            published = gate.load_receipt(json.loads(self.head_file(self.head_sha(), "config/receipts/rulesets.json")))
        except Exception:
            published = None
        if published != receipt:
            progress("NOTICE re-run init --apply to publish the rulesets receipt; instance logins refuse until its bootstrap PR merges")

    def check_plan(self, org):
        organization = self.gh(f"orgs/{org}")
        # GitHub leaves the plan out for a login that may not see it, so a missing plan says nothing about the plan.
        if not organization.get("plan"):
            raise Unread("GitHub did not show the plan of the organization: " + ORG_SCOPE)
        require(organization["plan"].get("name") == "enterprise", "Verified GitHub Enterprise required; Free/Pro/Team/unknown refused. "
                "Use an organization on GitHub Enterprise")

    def init(self):
        if getattr(self.a, "source_repo", None):
            # Refuse before any write: init records source_repo, the source that probe and trust are bound to.
            self.source_repo()
        # Publishing the receipt is what lets logins accept a refreshed clearance.
        require(not (self.a.apply and self.config.get("clearance_refresh")),
                "An interrupted clearance refresh was not checked for latches: rerun rulesets --apply or run gate-clear first")
        machine = self.machine_user()
        org = self.cfg("org")
        self.check_plan(org)
        try:
            policy = self.gh(f"orgs/{org}/actions/permissions")
        except Refusal:
            raise Refusal("GitHub did not show the Actions policy of the organization: " + ORG_SCOPE) from None
        require(policy.get("enabled_repositories") in ("all", "selected"), "Change org Actions enabled_repositories to selected or all")
        selected = None
        if policy.get("allowed_actions") == "selected":
            source = self.a.source_repo or self.config.get("source_repo")
            sha = self.a.release_sha or self.config.get("release_sha")
            if source and sha:
                selected = self.gh(f"orgs/{org}/actions/permissions/selected-actions")
        require(policy.get("allowed_actions") == "all" or selected is not None, ACTIONS_REFUSAL)
        # The template callers and renovate.json name a published release: resolve its tag
        # before any write (only GETs ran so far), and again just before staging (apply).
        source = self.a.source_repo or self.config.get("source_repo")
        sha = self.a.release_sha or self.config.get("release_sha")
        require(source and sha, "init needs --source-repo and --release-sha naming a published vX.Y.Z release of the source repository")
        require(valid_source(source) and isinstance(sha, str) and RELEASE_SHA.fullmatch(sha) and sha != "0" * 40,
                "Invalid --source-repo or --release-sha")
        tag = self.template_release(source, sha)
        self.template_reusables(source, sha)
        reviewers = [self.gh(f"users/{u}")["id"] for u in self.cfg("reviewer").split(",")]
        require(1 <= len(reviewers) <= 6 and len(reviewers) == len(set(reviewers)), "Select one to six distinct reviewers")
        existing = self.gh_pages(f"orgs/{org}/repos")
        matches = [r for r in existing if r["name"] == self.cfg("instance_repo")]
        if selected is not None:
            self.check_selected_actions(selected, source, sha, bool(matches))
        if not matches:
            self.gh(f"orgs/{org}/repos", "POST", {"name": self.cfg("instance_repo"), "private": True, "auto_init": True})
            if not self.a.apply:
                progress("DRY-RUN: create missing template files, CODEOWNERS, immutable OIDC template; configure plan/ops/production/restore; read back protections and dispatch reviewer probe")
                return
        if self.a.apply:
            repo = self.gh(f"repos/{self.repo()}")
            require(repo.get("private") is True, "Instance repository must be private")
            if policy["enabled_repositories"] == "selected":
                enabled = self.gh_pages(f"orgs/{org}/actions/permissions/repositories", "repositories")
                require(any(r["id"] == repo["id"] for r in enabled), "Change org Actions selected repositories to enable this instance")
            if not matches and repo.get("default_branch") != "main":
                self.gh(f"repos/{self.repo()}/branches/{repo['default_branch']}/rename", "POST", {"new_name": "main"})
                repo = self.gh(f"repos/{self.repo()}")
            require(repo.get("default_branch") == "main", "Instance default branch must be main")
            # Check-then-write: the tag must still be the one resolved above. Only the local render,
            # the environment gates (which do not depend on the tag) and the config save follow.
            try:
                again = self.release_for_sha(source, sha)
            except Refusal:
                again = None
            require(again == tag, f"Release SHA {sha}: release tag changed during init; rerun init")
            rendered = {}
            for path in sorted((ROOT / "templates/instance").rglob("*")):
                if path.is_file():
                    relative = path.relative_to(ROOT / "templates/instance").as_posix()
                    try:
                        rendered[relative] = render_template(relative, path.read_text(), source=source, sha=sha, tag=tag)
                    except ValueError as exc:
                        raise Refusal(str(exc)) from None
            # Reviewers before any staged file: merging the bootstrap PR can start a staged caller
            # (ph-deploy runs on push to main), and a job naming a missing environment creates it
            # without reviewers. A readback failure here refuses before the PR exists.
            self.configure_environments(reviewers)
            self.check_environments(reviewers)
            self.config.update(org=org, instance_repo=self.cfg("instance_repo"), operator_login=self.cfg("operator_login"))
            for key in ("source_repo", "release_sha"):
                if getattr(self.a, key):
                    self.config[key] = getattr(self.a, key)
            self.save("bootstrap.json", self.config)
            for relative, content in rendered.items():
                self.put_file(relative, content, create_only=True)
            self.name_other_callers(rendered, sha, tag)
            if self.load("config/instance.tfvars.json") is None:
                self.save("config/instance.tfvars.json", json.loads((ROOT / "templates/instance/config/instance.tfvars.json").read_text()))
        # https://docs.github.com/en/rest/actions/permissions#set-default-workflow-permissions-for-a-repository
        try:
            self.setting(f"repos/{self.repo()}/actions/permissions/workflow",
                         {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False})
        except Refusal:
            raise Refusal("Actions workflow permissions readback mismatch: set default_workflow_permissions read and can_approve_pull_request_reviews false (an organization or enterprise policy may prevent it)") from None
        merge_mode, reason = self.merge_mode(machine)
        progress("MERGE MODE " + merge_mode + (": " + reason if reason else ""))
        if merge_mode == "operator-only":
            self.pending_carve_out()
        if self.config.get("solo_operator") is True and self.cfg("reviewer").casefold() != self.cfg("operator_login").casefold():
            progress("NOTICE the operator can still merge without an approval: merge the bootstrap pull request that changes CODEOWNERS, then run rulesets --no-solo-operator --apply")
        if self.a.apply:
            if machine is not None:
                self.config["machine_user"] = machine
            self.config["reviewer"] = self.cfg("reviewer")
            self.save("bootstrap.json", self.config)
            try:
                receipt = gate.load_receipt(self.load("config/receipts/rulesets.json"))
            except Exception:
                receipt = None
            if receipt is not None:
                self.put_file("config/receipts/rulesets.json", pack(receipt).decode() + "\n")
            else:
                progress("NOTICE no valid rulesets receipt: instance Azure logins refuse with merge-gate-missing until rulesets --apply and init --apply publish one (first-install.md, step A11)")
            mode = "carve-out" if merge_mode == "required-workflow" else "operator-only"
            owners = " ".join("@" + u for u in self.cfg("reviewer").split(","))
            self.put_file(".github/CODEOWNERS", codeowners_text(owners, mode))
            anchor = self.publish_files()
            self.first_clearance(mode, receipt, anchor)
            progress("MACHINE USER TOKEN: use a fine-grained token with Variables read-only and no Variables, Environments or Administration write; the operator confirms this with live probe P23")
        if not self.a.apply:
            self.configure_environments(reviewers)
            progress("DRY-RUN: verify environment readbacks, reviewer wait probe, then completed OIDC probes; no receipt")
            return
        self.check_environments(reviewers)
        self.save("config/receipts/setup.json", {"reviewers": reviewers, "merge_mode": merge_mode})
        if not self.a.probe_run:
            self.dispatch_probe(initial=True)
            self.save("config/receipts/bootstrap.json", {"gates_verified": False, "merge_mode": merge_mode})
            raise Refusal("Setup incomplete: rerun init --probe-run RUN after both production and restore are waiting for review")
        run = self.probe_metadata(self.a.probe_run)
        pending = self.gh(f"repos/{self.repo()}/actions/runs/{run['id']}/pending_deployments")
        require({p["environment"]["name"] for p in pending} == {"production", "restore"}, "Harmless probe did not wait for both reviewer gates")
        require(all(p.get("reviewers") for p in pending), "Reviewer probe has no reviewers")
        self.save("config/receipts/bootstrap.json", {"gates_verified": True, "reviewers": reviewers,
                                                     "probe_run": run["id"], "merge_mode": merge_mode})
        progress("Reviewer gates verified. Approve the harmless probe, then run oidc-probe --probe-run RUN to collect claims.")

    def name_other_callers(self, rendered, sha, tag):
        """init never changes a caller that is on main already: name each one that calls another release."""
        others = []
        for path in rendered:
            if path.startswith(".github/workflows/ph-") and path not in self.pending_files:
                current = self.gh(f"repos/{self.repo()}/contents/{path}?ref={self.publish_base}")
                called = CALLED_SHA.findall(base64.b64decode(current["content"]).decode("utf-8", "replace"))
                if called != [sha]:
                    others.append(path.rpartition("/")[2])
        if others:
            progress(f"NOTICE init does not change these callers on main, and they do not call the release {tag} ({sha}): " + ", ".join(others)
                     + ". Azure and Tailscale refuse a caller of a release that they do not trust. See 'Change to a later release before "
                     "A8' in docs/operator/first-install.md, or docs/operator/upgrade.md after that step")

    def put_file(self, path, content, create_only=False, ref=None):
        # Every file staged for one bootstrap PR is compared at one pinned main commit, and publish_files
        # creates the bootstrap branch from that commit (issue #108). A file that lands on main after the
        # check is then absent from the branch: the PR adds it on both sides and conflicts, so merging
        # cannot silently replace it. With no ref, the first staged file pins main's head.
        if ref is None:
            ref = self.publish_base
        if ref is None:
            ref = self.gh(f"repos/{self.repo()}/git/ref/heads/main")["object"]["sha"]
        require(gate.valid_sha(ref), "Main SHA unreadable")
        require(self.publish_base in (None, ref), "Internal error: bootstrap files compared at different main commits")
        self.publish_base = ref
        self.checked_files[path] = (content, create_only)
        if self.needs_staging(path, content, create_only, ref):
            self.pending_files[path] = base64.b64encode(content.encode()).decode()
            if create_only:
                self.create_only.add(path)

    def needs_staging(self, path, content, create_only, ref):
        # Listing parent directories avoids interpreting any API failure as 404.
        entries = self.gh(f"repos/{self.repo()}/git/trees/{ref}?recursive=1")
        require(not entries.get("truncated"), "Repository tree is truncated")
        old = next((v for v in entries["tree"] if v["path"] == path), None)
        if old and create_only:
            return False
        if old:
            current = self.gh(f"repos/{self.repo()}/contents/{path}?ref={ref}")
            if base64.b64decode(current["content"]) == content.encode():
                return False
        return True

    def publish_files(self):
        """Stage a deterministic PR and resume only once its contents are on main.

        With nothing to stage, return the main commit at which every checked file is verified."""
        files, base, create_only = self.pending_files, self.publish_base, self.create_only
        checked = self.checked_files
        self.pending_files, self.publish_base, self.create_only, self.checked_files = {}, None, set(), {}
        if not files:
            if not checked:
                return None
            # Nothing staged is a decision made at the pinned commit. If main has moved since, a reviewed
            # change to CODEOWNERS or the rulesets receipt may have landed: the decision holds only if every
            # checked file still needs nothing at the live head, which then becomes the anchor (issue #108).
            head = self.gh(f"repos/{self.repo()}/git/ref/heads/main")["object"]["sha"]
            require(gate.valid_sha(head), "Main SHA unreadable")
            if head != base:
                require(not any(self.needs_staging(path, content, once, head) for path, (content, once) in sorted(checked.items())),
                        "main changed a bootstrap-managed file after bootstrap checked it; rerun the same command")
            return head
        require(gate.valid_sha(base), "Main SHA unreadable")
        branch = "sf-bootstrap-" + digest(pack(files))[:20]
        endpoint = f"repos/{self.repo()}"
        refs = self.gh(f"{endpoint}/git/matching-refs/heads/{branch}")
        exists = any(r["ref"] == "refs/heads/" + branch for r in refs)
        if not self.a.apply:
            progress(f"DRY-RUN: stage {len(files)} file(s) on {branch} ({'existing' if exists else 'new'} branch), open a bootstrap PR, then merge before dispatching the probe")
            return
        if not exists:
            # From the commit the files were compared at, never a later head (issue #108).
            self.gh(f"{endpoint}/git/refs", "POST", {"ref": "refs/heads/" + branch, "sha": base})
        tree = self.gh(f"{endpoint}/git/trees/{branch}?recursive=1")
        require(not tree.get("truncated"), "Bootstrap PR tree is truncated")
        entries = {e["path"]: e for e in tree["tree"]}
        added, proposed = set(), set()
        if exists and files.keys() & entries.keys():
            # A branch left by an earlier run may be based on a later main: a copy it holds may be inherited,
            # not proposed, so merging would not put it on main. Only a file the branch changes relative to its
            # merge base with main counts; a create-only file must be added there.
            # https://docs.github.com/en/rest/commits/commits#compare-two-commits
            changed = self.gh(f"{endpoint}/compare/main...{branch}").get("files")
            require(isinstance(changed, list) and len(changed) < 300, "Bootstrap PR comparison incomplete")
            status = {f.get("filename"): f.get("status") for f in changed if isinstance(f, dict)}
            added = {path for path, kind in status.items() if kind == "added"}
            proposed = {path for path, kind in status.items() if kind in ("added", "modified")}
        stale = ("Bootstrap branch {branch} holds {path} without proposing the template file; "
                 "delete branch {branch} (closing its pull request) and rerun the same command")
        for path, encoded in files.items():
            body = {"message": "chore: configure operator bootstrap", "content": encoded, "branch": branch}
            if path in entries:
                current = self.gh(f"{endpoint}/contents/{path}?ref={branch}")
                same = base64.b64decode(current["content"]) == base64.b64decode(encoded)
                if path in create_only:
                    # Create-only never replaces a file, on main or on the branch (issue #108).
                    require(same and path in added, stale.format(branch=branch, path=path))
                    continue
                if same:
                    # An equal copy inherited from the branch's base proposes nothing (issue #108 review).
                    require(path in proposed, stale.format(branch=branch, path=path))
                    continue
                body["sha"] = entries[path]["sha"]
            self.gh(f"{endpoint}/contents/{path}", "PUT", body)
            if self.a.apply:
                require(base64.b64decode(self.gh(f"{endpoint}/contents/{path}?ref={branch}")["content"]) == base64.b64decode(encoded),
                        "Bootstrap PR file readback mismatch")
        if exists:
            # A write can restore the merge base's copy and drop the file from the PR's diff, so check the final
            # proposal: every staged file must still be a change relative to the merge base with main.
            changed = self.gh(f"{endpoint}/compare/main...{branch}").get("files")
            require(isinstance(changed, list) and len(changed) < 300, "Bootstrap PR comparison incomplete")
            status = {f.get("filename"): f.get("status") for f in changed if isinstance(f, dict)}
            for path in files:
                require(status.get(path) == "added" if path in create_only else status.get(path) in ("added", "modified"),
                        stale.format(branch=branch, path=path))
        pulls = self.gh(f"{endpoint}/pulls?state=open&head={self.cfg('org')}:{branch}&base=main")
        if not pulls:
            self.gh(f"{endpoint}/pulls", "POST", {"title": "chore: configure operator bootstrap", "head": branch, "base": "main",
                    "body": "Review the bootstrap configuration and pinned probe caller, then merge through the repository rules. Rerun bootstrap after merging."})
        raise Refusal(f"Merge bootstrap pull request from {branch} into main, then rerun the same command")

    def dispatch_probe(self, initial=False):
        # The recorded source decides which refs may raise the caller's grants; refuse a per-run override before any read.
        source = self.source_repo()
        refs = ({i: {"bootstrap": f"{source}/.github/workflows/sf-oidc-probe.yml@{self.cfg('release_sha')}"} for i in ENV}
                if initial else self.load("config/instance.tfvars.json", {}).get("workflow_refs", {}))
        require(refs, "Owner must supply workflow_refs before probing")
        # The caller grants each called file's own permissions, so privileged refs must name the source, as trust requires.
        self.validate_source_refs(refs)
        pending = self.load("probe-pending.json", {})
        nonce = pending["nonce"] if pending.get("refs") == refs else str(uuid.uuid4())
        if self.a.apply:
            self.save("probe-pending.json", {"nonce": nonce, "refs": refs})
        entries, seen, job_ids = [], set(), set()
        for identity, key, ref, env in credential_entries(refs, probe=True):
            if (env, ref) in seen:
                continue
            seen.add((env, ref))
            job_id = f"{identity}-{key}"
            require(job_id not in job_ids, "Credential keys collide after environment expansion; use distinct workflow_refs keys")
            job_ids.add(job_id)
            entries.append((job_id, ref, env))
        require(entries, "No reusable refs to probe; collect sf-merge-gate with oidc-probe --gate-run")
        jobs, unions = [], {}
        for job_id, ref, env in entries:
            if ref not in unions:
                unions[ref] = self.probe_permissions(ref)
            extra = "".join(f"      {name}: '{value}'\n" for name, value in PROBE_INPUTS.get(workflow_file(ref), {}).items())
            # GitHub checks at run start that the caller grants what every called job requests, skipped jobs
            # included; a called workflow can only downgrade them (issue #87).
            grants = "".join(f"      {scope}: {level}\n" for scope, level in sorted(unions[ref].items()))
            jobs.append(f"  {job_id}:\n    permissions:\n{grants}    uses: {ref} # v1.0.0\n"
                        f"    with:\n      environment: {env}\n      probe_only: true\n      nonce: {nonce}\n" + extra)
        text = "name: Bootstrap OIDC probe\non: workflow_dispatch\npermissions: {}\njobs:\n" + "".join(jobs)
        # Compare the caller at one pinned main commit, and record that commit, so a caller that lands later
        # cannot be recorded as the checked one.
        main = f"repos/{self.repo()}/git/ref/heads/main"
        caller = self.gh(main)["object"]["sha"]
        require(re.fullmatch(r"[0-9a-f]{40}", caller), "Main SHA unreadable")
        self.put_file(".github/workflows/sf-bootstrap-probe.yml", text, ref=caller)
        self.publish_files()
        if not self.a.apply:
            progress("DRY-RUN: after the probe caller is merged, dispatch on main and collect the approved run's claims; no receipt")
            return
        if self.a.apply:
            require(self.gh(main)["object"]["sha"] == caller, "main moved after the probe caller was checked; rerun")
            # The dispatch API takes a branch, not a commit. A commit that lands on main after this check
            # gives the run another head_sha, which probe_metadata refuses against caller_sha.
            self.save("probe-request.json", {"nonce": nonce, "refs": refs, "caller_sha": caller})
        self.gh(f"repos/{self.repo()}/actions/workflows/sf-bootstrap-probe.yml/dispatches", "POST", {"ref": "main"})
        if self.a.apply:
            (self.home / "probe-pending.json").unlink(missing_ok=True)
        progress("Probe dispatched on main. Inspect its run ID; no federation is enabled yet.")

    def probe_permissions(self, ref):
        """Read the called workflow at its pinned SHA and return the probe caller job's permissions."""
        repo, path, sha = ref_parts(ref)
        # https://docs.github.com/en/rest/repos/contents#get-repository-content
        try:
            value = self.gh(f"repos/{repo}/contents/{path}?ref={sha}")
            require(isinstance(value, dict) and value.get("type", "file") == "file" and value.get("encoding", "base64") == "base64"
                    and isinstance(value.get("content"), str), "unexpected contents response")
            text = base64.b64decode(value["content"].replace("\n", ""), validate=True).decode("utf-8")
        except (Refusal, ValueError) as exc:
            raise Refusal(f"Cannot read called workflow {ref} to derive probe permissions") from exc
        try:
            union = permission_union(text)
        except Refusal as exc:
            raise Refusal(f"Cannot derive probe permissions from {ref}: {exc}") from exc
        # Only the configured source is authorised to raise the probe caller's token above the baseline:
        # a plan or restore ref may name another repository, but then it gets no extra grant (issue #87).
        extra = sorted(f"{scope}: {level}" for scope, level in union.items() if PROBE_BASELINE.get(scope) != level)
        source = self.source_repo()
        require(repo == source or not extra,
                f"Probe refused: {ref} is outside source_repo {source} and requests {', '.join(extra)} beyond the probe baseline")
        return union

    def probe_metadata(self, run_id):
        run = self.gh(f"repos/{self.repo()}/actions/runs/{run_id}")
        require(str(run.get("id")) == str(run_id) and run.get("event") == "workflow_dispatch" and
                run.get("head_branch") == "main" and run.get("path") == ".github/workflows/sf-bootstrap-probe.yml",
                "Untrusted probe run metadata")
        request = self.load("probe-request.json", {})
        require(request.get("caller_sha") == run.get("head_sha"), "Probe caller commit differs from dispatched request")
        expected = {ref for _, _, ref, _ in credential_entries(request["refs"], probe=True)}
        actual = {r["path"] for r in run.get("referenced_workflows", [])}
        require(expected == actual, "Run does not reference exactly the Owner-authorized probe workflows")
        return run

    def collect_claims(self):
        request = self.load("probe-request.json", {})
        require(request, "Missing locally dispatched probe request")
        run = self.probe_metadata(self.cfg("probe_run"))
        require(run.get("conclusion") == "success", "OIDC probe must complete successfully after approval")
        archive = self.gh(f"repos/{self.repo()}/actions/runs/{run['id']}/logs", raw=True)
        records = []
        with zipfile.ZipFile(io.BytesIO(archive)) as logs:
            for name in logs.namelist():
                # GitHub includes both per-step and per-job logs; deduplicate records.
                for line in logs.read(name).decode().splitlines():
                    marker = "SF_OIDC_CLAIMS="
                    if marker in line and line.split(marker, 1)[1].startswith("{"):
                        value = json.loads(line.split(marker, 1)[1])
                        if value not in records:
                            records.append(value)
        require(records, "No OIDC claim records in probe logs")
        expected = list(credential_entries(request["refs"], probe=True))
        require(len(records) == len({(env, ref) for _, _, ref, env in expected}), "Unexpected or missing probe claim records")
        repo = self.gh(f"repos/{self.repo()}")
        # The prefix is TAKEN FROM THE TOKEN; numeric IDs are checked against repo API.
        prefixes, resolved = set(), {}
        for identity, key, ref, env in expected:
            found = [c for c in records if c.get("environment") == env and c.get("job_workflow_ref") == ref]
            require(len(found) == 1, "Probe workflow/environment mismatch")
            claim = found[0]
            require(claim.get("nonce") == request["nonce"] and claim.get("iss") == ISSUER and claim.get("aud") == AUD,
                    "Probe nonce/issuer/audience mismatch")
            suffix = f":environment:{env}:job_workflow_ref:{ref}"
            require(claim.get("sub", "").endswith(suffix), "Probe sub does not bind exact workflow ref")
            prefix = claim["sub"][:-len(suffix)]
            require(prefix == f"repo:{repo['owner']['login']}@{repo['owner']['id']}/{repo['name']}@{repo['id']}",
                    "Probe must resolve immutable repository IDs")
            prefixes.add(prefix)
            resolved.setdefault(identity, {})[key] = {"sub": claim["sub"], "job_workflow_ref": ref, "environment": env}
        require(len(prefixes) == 1, "Inconsistent repository subjects")
        result = {"run_id": run["id"], "sub_claim_prefix": prefixes.pop(), "claims": resolved}
        # Keep real required-workflow gate evidence across reusable probe collections.
        previous = self.load("config/receipts/oidc.json", {})
        current = self.load("config/instance.tfvars.json", {}).get("workflow_refs", {}).get("plan", {})
        retained_gate = False
        if previous.get("sub_claim_prefix") == result["sub_claim_prefix"]:
            for key, ref in current.items():
                if workflow_file(ref) != "sf-merge-gate.yml":
                    continue
                for claim in previous.get("claims", {}).get("plan", {}).values():
                    if (claim.get("job_workflow_ref") == ref and
                            claim.get("sub") == f"{result['sub_claim_prefix']}:environment:plan:job_workflow_ref:{ref}"):
                        result["claims"].setdefault("plan", {})[key] = dict(claim, environment="plan")
                        retained_gate = True
        if retained_gate:
            for field in ("gate_run_id", "gate_job_context"):
                if field in previous:
                    result[field] = previous[field]
        if self.a.apply:
            self.save("config/receipts/oidc.json", result)
        return result

    def collect_gate_claims(self):
        # https://docs.github.com/en/rest/actions/workflow-runs (metadata and logs)
        # https://docs.github.com/en/actions/reference/security/oidc (public claims)
        receipt = self.load("config/receipts/rulesets.json")
        require(receipt is not None, "run rulesets --apply first")
        receipt = gate.load_receipt(receipt)
        source = self.source_repo()
        source_id = self.gh(f"repos/{source}").get("id")
        require(type(source_id) is int and source_id == receipt["source_repository_id"],
                "P2 rulesets receipt source repository ID differs")
        sha = receipt["gate_sha"]
        ref = f"{source}/{gate.GATE_PATH}@{sha}"
        run = self.gh(f"repos/{self.repo()}/actions/runs/{self.a.gate_run}")
        require(isinstance(run, dict), "untrusted gate run metadata (live probe P15)")
        repository = run.get("repository")
        references = run.get("referenced_workflows", [])
        matches = [entry for entry in references if isinstance(entry, dict) and entry.get("path") == ref] if isinstance(references, list) else []
        referenced = len(matches) == 1 and ("sha" not in matches[0] or matches[0]["sha"] == sha)
        require(str(run.get("id")) == str(self.a.gate_run) and run.get("event") == "pull_request" and
                run.get("conclusion") == "success" and isinstance(repository, dict) and repository.get("full_name") == self.repo() and
                (run.get("path") == ref or referenced), "untrusted gate run metadata (live probe P15)")
        archive = self.gh(f"repos/{self.repo()}/actions/runs/{run['id']}/logs", raw=True)
        records, contexts = [], set()
        with zipfile.ZipFile(io.BytesIO(archive)) as logs:
            for name in logs.namelist():
                for line in logs.read(name).decode().splitlines():
                    marker = "SF_OIDC_CLAIMS="
                    if marker in line:
                        # Refuse on purpose: nothing in the gate job echoes this marker, so any other text after it
                        # is a broken or forged claim. The probe's log does echo its script; collect_claims skips that.
                        try:
                            claim = json.loads(line.split(marker, 1)[1])
                        except ValueError:
                            raise Refusal("P2 invalid gate claim record") from None
                        require(isinstance(claim, dict), "P2 gate claim record must be an object")
                        if claim not in records:
                            records.append(claim)
                    marker = "SF_JOB_CONTEXT="
                    if marker in line:
                        payload = line.split(marker, 1)[1].rstrip()
                        # https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context
                        # P12: echoed scripts contain the marker too; keep only whole JSON objects.
                        if payload.startswith("{"):
                            try:
                                value = json.loads(payload)
                            except ValueError:
                                continue
                            if isinstance(value, dict):
                                contexts.add(payload)
        repo = self.gh(f"repos/{self.repo()}")
        prefix = f"repo:{repo['owner']['login']}@{repo['owner']['id']}/{repo['name']}@{repo['id']}"
        result = self.load("config/receipts/oidc.json")
        require(result is not None, "run oidc-probe --probe-run first")
        require(result.get("sub_claim_prefix") == prefix, "P2 gate immutable subject prefix differs")
        require(len(records) == 1, "P2 expected exactly one distinct real gate claim")
        claim = records[0]
        require(claim.get("iss") == ISSUER and claim.get("aud") == AUD and
                claim.get("job_workflow_ref") == ref and claim.get("environment") == "plan" and
                claim.get("sub") == f"{prefix}:environment:plan:job_workflow_ref:{ref}", "P2 gate claim mismatch")
        key = "sf-merge-gate-" + sha[:12]
        claims = result["claims"].setdefault("plan", {})
        require(key not in claims or claims[key].get("job_workflow_ref") == ref, "P2 gate claim key collision")
        require(contexts, "P12 no job context evidence in gate logs")
        claims[key] = {field: claim[field] for field in ("sub", "job_workflow_ref", "environment")}
        result.update(gate_run_id=run["id"], gate_job_context=sorted(contexts))
        if self.a.apply:
            self.save("config/receipts/oidc.json", result)
        else:
            progress(f"DRY-RUN: {key}: {ref}; {len(contexts)} job context line(s); no receipt")
        return result

    def oidc_probe(self):
        self.gate_check()
        require(not (self.a.probe_run and self.a.gate_run), "Choose probe-run or gate-run")
        if self.a.gate_run:
            self.collect_gate_claims()
        elif self.a.probe_run:
            self.collect_claims()
        else:
            self.dispatch_probe()

    def federation(self):
        self.gate_check()
        receipt = self.load("config/receipts/oidc.json", {})
        require(receipt, "Run and collect environment-scoped oidc-probe first; collect sf-merge-gate with oidc-probe --gate-run RUN")
        variables = self.load("config/instance.tfvars.json", {})
        refs = variables.get("workflow_refs", {})
        require(refs, "Owner-authorized workflow_refs required")
        expanded = list(credential_entries(refs))
        counts = {identity: sum(i == identity for i, _, _, _ in expanded) for identity in ENV}
        for identity, count in counts.items():
            progress(f"{identity}: {count} credential(s)")
        require(all(count <= 20 for count in counts.values()),
                "Above 20 credentials per identity; prune obsolete workflow_refs SHAs after handoff before adding releases")
        resolved, names, subjects = {}, set(), set()
        for identity, key, ref, env in expanded:
            require((identity, key) not in names, "Credential keys collide after environment expansion")
            names.add((identity, key))
            require((identity, ref, env) not in subjects, "Duplicate identity/ref/environment; prune duplicate workflow_refs entries")
            subjects.add((identity, ref, env))
            claim = receipt.get("claims", {}).get(identity, {}).get(key, {})
            # Gate evidence may have been recorded with another local entry key.
            if workflow_file(ref) == "sf-merge-gate.yml":
                claim = next((c for c in receipt.get("claims", {}).get("plan", {}).values()
                              if c.get("job_workflow_ref") == ref and
                              c.get("sub") == f"{receipt['sub_claim_prefix']}:environment:{env}:job_workflow_ref:{ref}"), {})
                require(claim, f"Gate ref {ref} has no recorded claim; run oidc-probe --gate-run RUN")
            require(claim.get("job_workflow_ref") == ref and
                    claim.get("sub") == f"{receipt['sub_claim_prefix']}:environment:{env}:job_workflow_ref:{ref}",
                    "Owner allowlist differs from real probe claims; re-probe before federation")
            resolved.setdefault(identity, {})[key] = dict(claim, environment=env)
        receipt["claims"] = resolved
        return receipt, variables

    def print_subject(self):
        receipt, _ = self.federation()
        for identity, _, claim in tailscale_claims(receipt):
            progress(json.dumps(dict(claim, scopes=self.ts_scopes(identity),
                                    tags=[] if identity == "plan" else ["tag:pc-deployer"])))

    @staticmethod
    def ts_scopes(identity):
        # The reason for each scope is in ADR 0001, section "Tailscale". Tailscale's list:
        # https://tailscale.com/docs/reference/trust-credentials#scopes
        # Every Terraform plan reads the DNS preferences and all tailnet settings, also under production.
        reads = ["dns:read", "feature_settings:read", "networking_settings:read", "logs:network:read"]
        return (["policy_file:read", "devices:posture_attributes:read", "devices:core:read", "auth_keys:read", *reads] if identity == "plan" else
                ["policy_file", "devices:posture_attributes", "devices:core:read", "auth_keys", "devices:core", *reads])

    @staticmethod
    def ts_differences(body, key):
        """Fields of a Tailscale federated identity that do not have the rights and claims in body."""
        def comparable(values):
            # Tailscale shows a credential without tags with no tags field. "x" includes all of "x:read":
            # https://tailscale.com/docs/reference/trust-credentials#scopes
            scopes = values.get("scopes") or []
            return dict(values, tags=values.get("tags") or [],
                        scopes=[s for s in scopes if not s.endswith(":read") or s.removesuffix(":read") not in scopes])
        expected, actual = comparable(body), comparable(key)
        return sorted(name for name, value in expected.items() if not subset(value, actual.get(name)))

    def tf(self, stack, *args, data=None, variables=None, change=False):
        environment = child_environment()
        environment.update(ARM_USE_CLI="true", ARM_USE_OIDC="false", ARM_USE_MSI="false", ARM_STORAGE_USE_AZUREAD="true", TF_IN_AUTOMATION="true")
        session = self.tf_session or "operator"
        if self.a.apply:
            if session not in self.tf_trees:
                if self.tf_run is None:
                    self.tf_run = Path(tempfile.mkdtemp(prefix="terraform-run-", dir=self.home))
                base = self.tf_run / ("terraform" if session == "operator" else "terraform-sessions/" + session)
                source = HERE.parent / "terraform"
                for parent, directories, files in os.walk(source, followlinks=False):
                    directories[:] = [name for name in directories if name != ".terraform"]
                    require(all((Path(parent) / name).resolve().is_relative_to(source)
                                for name in directories + files if (Path(parent) / name).is_symlink()),
                            "Terraform source symlink escapes renderer source")
                inventory = self.trust_inventory or self.load("config/instance.tfvars.json", {}).get("targets")
                if stack == "trust":
                    require(inventory, "Trust rendering requires the complete registered target inventory")
                    tool("render-trust").render(source, base, inventory)
                else:
                    tool("render-host").render(source, base)
                self.tf_trees[session] = base
            directory = self.tf_trees[session] / "stacks" / stack
        else:
            directory = ROOT / "hosting/paperclip-hermes/terraform/stacks" / stack
            progress("DRY-RUN: render fresh contained Terraform tree with all target subscriptions; preserve disk protection")
        var_path = None
        try:
            if variables is not None:
                if not self.a.apply:
                    progress("DRY-RUN: supply variables using a private 0600 .tfvars.json file, then delete it")
                    return self.run("terraform", f"-chdir={directory}", *args, change=True, env=environment, raw=True)
                fd, name = tempfile.mkstemp(suffix=".tfvars.json", dir=self.tf_run)
                var_path = Path(name)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(pack(variables))
                args = (*args, "-var-file=" + name)
                data = None
            try:
                return self.run("terraform", f"-chdir={directory}", *args, data=data, change=change, env=environment, raw=True)
            except (Refusal, OSError, subprocess.SubprocessError):
                self.recover_errored_state(directory)
                raise
        finally:
            if var_path:
                var_path.unlink(missing_ok=True)

    def recover_errored_state(self, directory):
        state = directory / "errored.tfstate"
        if state.exists():
            recovery = self.home / "recovery" / f"{directory.name}-{uuid.uuid4().hex}"
            recovery.mkdir(parents=True, mode=0o700)
            os.chmod(recovery.parent, 0o700)
            destination = recovery / "errored.tfstate"
            state.rename(destination)
            os.chmod(destination, 0o600)
            raise Refusal(f"Terraform could not save the state of the {directory.name} stack. The file {destination} is the only copy of what "
                          "Terraform has just created. Do not delete, share or commit it: stop and report this text. Every bootstrap command "
                          "except cleanup refuses until the state is recovered")

    def remove_tf_tree(self):
        if self.tf_run is not None:
            recovery_failure = None
            try:
                # Catch fallback state even when a signal interrupted the call.
                for state in self.tf_run.rglob("errored.tfstate"):
                    try:
                        self.recover_errored_state(state.parent)
                    except Refusal as exc:
                        recovery_failure = exc
                        progress("REFUSED: " + str(exc), file=sys.stderr)
            finally:
                shutil.rmtree(self.tf_run)
                self.tf_run = None
                self.tf_trees.clear()
            if recovery_failure:
                raise recovery_failure

    def trust_vars(self, variables):
        return {k: v for k, v in variables.items() if k in TRUST_VARIABLES}

    def host_stack_vars(self, values, target, instance):
        """Host inputs for Terraform, with always_on as the workflows decide it. The private file keeps what the operator wrote."""
        from sfwf import config as sfconfig
        values = {k: v for k, v in values.items() if k in HOST_VARIABLES}
        return sfconfig.host_variables(values, target, instance, self.load(f"config/targets/{target}.json", {}))

    def deallocator_role(self, role, targets):
        """A host's deallocator_role_id, once Azure shows it is an SF VM Deallocator custom role in a target subscription."""
        match = re.fullmatch(r"/subscriptions/([0-9a-fA-F-]{36})/providers/Microsoft\.Authorization/roleDefinitions/([0-9a-fA-F-]{36})", role)
        subscriptions = {t["subscription_resource_id"].split("/")[2].lower() for t in targets.values()}
        require(match and match[1].lower() in subscriptions, f"Host deallocator_role_id {role} is not a role definition in a registered target subscription")
        subscription = match[1].lower()
        found = self.az("role", "definition", "list", "--name", match[2].lower(), "--scope", "/subscriptions/" + subscription,
                        "--subscription", subscription)
        definition = found[0] if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else {}
        permissions = definition.get("permissions")
        expected = {"actions": DEALLOCATOR_ACTIONS, "notActions": [], "dataActions": [], "notDataActions": []}
        require(str(definition.get("id", "")).lower() == role.lower() and definition.get("roleType") == "CustomRole"
                and str(definition.get("roleName", "")).endswith(" SF VM Deallocator")
                and isinstance(permissions, list) and len(permissions) == 1 and isinstance(permissions[0], dict)
                and {key: sorted(permissions[0].get(key) or []) for key in expected} == expected,
                f"Host deallocator_role_id {role} is not an SF VM Deallocator custom role; refusing to let deploy assign it")
        return role

    def backend(self, stack, value, migrate=False, options=()):
        for key in ("storage_account_name", "resource_group_name", "subscription_id", "tenant_id", "key"):
            require(value.get(key), f"Missing backend {key}")
        # Backend config has only non-secret IDs, no access keys or SAS.
        require(set(value) <= {"storage_account_name", "resource_group_name", "subscription_id", "tenant_id", "key", "container_name"}, "Credential/backend option not permitted")
        require(value.get("container_name", "tfstate") == "tfstate", "State backend must use tfstate container")
        hcl = "\n".join(f"{key} = {json.dumps(val)}" for key, val in value.items() if key != "container_name")
        hcl += '\ncontainer_name = "tfstate"\nuse_oidc = false\nuse_azuread_auth = true\n'
        return self.tf(stack, "init", "-migrate-state" if migrate else "-reconfigure", "-force-copy" if migrate else "-input=false",
                       "-lockfile=readonly", "-backend-config=/dev/stdin", *options, data=hcl.encode(), change=True)

    def check_region(self, subscription, location):
        """Refuse, before anything is created, a region without a paired region: the state and the backups use Standard_GRS."""
        # `az account list-locations` gives the same data, but it cannot select a subscription.
        # https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/list-locations
        try:
            answer = self.az("rest", "--method", "get", "--url",
                             f"https://management.azure.com/subscriptions/{subscription}/locations?api-version=2022-12-01")
            regions = {r["name"]: (r.get("metadata") or {}).get("pairedRegion") for r in answer["value"]}
        except (Refusal, ValueError, LookupError, TypeError, AttributeError):  # no answer, or not a list of regions
            if self.interrupted:
                raise
            regions = None
        if not regions:
            raise Unread(f"Azure did not give its list of regions, so it is not known if {location} has a paired region. "
                         "This run has created nothing. Run the same command again")
        name = location.replace(" ", "").lower()
        require(name in regions, f"Azure does not list the region {location} for the vault subscription. Check location in config/instance.tfvars.json")
        require(regions[name], f"The region {location} has no paired region, and the storage of the state and the backups "
                "needs one. Choose another region for location in config/instance.tfvars.json and for --location")

    def check_names(self, subscription, rg, location, accounts, vault):
        """Refuse, before anything is created, a storage account or vault name that is already taken. rg: None while it is missing."""
        root = f"https://management.azure.com/subscriptions/{subscription}"
        def available(provider, kind, version, name):
            # `az keyvault check-name` checks managed HSM names only.
            # https://learn.microsoft.com/en-us/rest/api/keyvault/keyvault/vaults/check-name-availability
            # https://learn.microsoft.com/en-us/rest/api/storagerp/storage-accounts/check-name-availability
            return self.az("rest", "--method", "post", "--url", f"{root}/providers/{provider}/checkNameAvailability?api-version={version}",
                           "--body", json.dumps({"name": name, "type": f"{provider}/{kind}"})).get("nameAvailable") is True
        def vaults(path):
            return self.az("rest", "--method", "get", "--url", f"{root}/{path}?api-version=2024-11-01").get("value") or []
        def region(name):
            return str(name).replace(" ", "").lower()
        existing = {a["name"] for a in self.az("storage", "account", "list", "--resource-group", rg, "--subscription", subscription)} if rg else set()
        taken = [name for name in accounts if name not in existing and not available("Microsoft.Storage", "storageAccounts", "2023-05-01", name)]
        if (not (rg and any(v.get("name") == vault for v in vaults(f"resourceGroups/{rg}/providers/Microsoft.KeyVault/vaults")))
                and not available("Microsoft.KeyVault", "vaults", "2024-11-01", vault)
                # The azurerm provider recovers a deleted vault of this subscription and region, so that name is not lost.
                # https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/guides/features-block
                and not any(v.get("name") == vault and region(v.get("properties", {}).get("location")) == region(location)
                            for v in vaults("providers/Microsoft.KeyVault/deletedVaults"))):
            taken.append(vault)
        require(not taken, f"Azure cannot give you the name {' and the name '.join(taken)}: it is already taken. These names must be unique in the "
                "whole of Azure, not only in your subscription. Choose another name in config/instance.tfvars.json: state_account_name for the "
                "state account, prefix for a name that contains the prefix. If an earlier run already created the state account, a new prefix "
                "also needs a new state_account_name")

    def subscription(self, subscription):
        # `az account show` prints the local profile, which has no spending limit; only Azure Resource Manager returns it.
        # https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/get
        return self.az("rest", "--method", "get", "--url", f"https://management.azure.com/subscriptions/{subscription}?api-version=2022-12-01")

    def check_spending(self, answer):
        """A vault in the subscription of the host must not go off together with it when the credit is used up."""
        require((answer.get("subscriptionPolicies") or {}).get("spendingLimit") in ("Off", "CurrentPeriodOff") or self.a.accept_vault_risk,
                "Spending-limited same-subscription vault refused; --accept-vault-risk required. A separate vault subscription is "
                "better: docs/operator/first-install.md step A8")

    @staticmethod
    def check_account_names(prefix, state):
        require(prefix and re.fullmatch(r"[a-z0-9]{1,17}", prefix), "Supply a 1-17 lowercase alphanumeric prefix in instance.tfvars.json")
        require(state and re.fullmatch(r"[a-z0-9]{3,24}", state), "Supply state_account_name: 3-24 lowercase letters and digits")

    def cost_read(self, subscription, kind, body, patient=True):
        """kind "query": the cost so far. kind "forecast". Both are a POST that only reads. {}: Azure has no answer yet.

        A refusal has azure_cause as its text. It is Busy when Azure still answers 429 after BUSY_WAIT, or at once without patient; `az rest` itself does not repeat a request.
        """
        # Forecast answers with an error, not with empty rows, while the subscription has too little cost history, and with
        # SubscriptionNotFound in the first 48 hours of a subscription.
        # https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/cost-management-error-codes#faileddependency
        return self.retry(lambda: self.az(
            "rest", "--method", "post", "--url", f"https://management.azure.com/subscriptions/{subscription}/providers/Microsoft.CostManagement/{kind}?api-version=2025-03-01",
            "--body", "@/dev/stdin", data=body, empty_on=rb"Failed ?Dependency|SubscriptionNotFound", cause=True),
            BUSY_WAIT, on=Busy if patient else (), waiting="WAITING: Azure is busy. The read is repeated for up to 60 seconds")

    def compute_list(self, subscription, path, query):
        """A listing of Microsoft.Compute. `az vm list-skus` and `az vm list-usage` would register a missing provider; `az rest` does not.

        https://github.com/Azure/azure-sdk-for-python/blob/main/sdk/core/azure-mgmt-core/azure/mgmt/core/policies/_base.py
        """
        url, entries = f"https://management.azure.com/subscriptions/{subscription}/providers/Microsoft.Compute/{path}?{query}", []
        for _ in range(100):
            page = self.az("rest", "--method", "get", "--url", url)
            entries += page["value"]
            url = page.get("nextLink")
            if not url:
                return entries
            require(url.startswith("https://management.azure.com/"), "Azure gave an unsafe address for the next page")
        raise Unread("An Azure listing has more than 100 pages")

    def check(self):
        """Read everything that would stop the first install later, and report it together. This command only reads.

        A point that could not be read is NOT KNOWN, never OK.
        """
        from sfwf import config as sfconfig, cost, ops, plan
        missing = [name for name in ("org", "operator_login", "vault_subscription", "subscription", "location", "prefix", "state_account",
                                     "currency", *CHECK_NUMBERS) if getattr(self.a, name) in (None, "")]
        require(not missing, "check needs " + ", ".join("--" + name.replace("_", "-") for name in missing))
        org, vault, target, location, prefix = self.a.org, self.a.vault_subscription, self.a.subscription, self.a.location, self.a.prefix
        size = self.a.vm_size or sfconfig.base_size({})
        numbers = {name: getattr(self.a, name) for name in CHECK_NUMBERS}
        require(all(0 < value < float("inf") for value in numbers.values()), "The numbers for check must be greater than 0")
        require(numbers["hours"] <= 14 or numbers["hours"] == 24,
                "--hours: a server runs at most 14 hours a day, or 24 with always_on")
        # Any day does: only the answer counts here, not the amount. docs/operator/cost.md sets override_cost for a server with always_on.
        always_on = numbers["hours"] == 24
        require(not (always_on and self.a.no_budget_webhook), "--no-budget-webhook: a server that runs 24 hours a day needs the budget webhook")
        settings = {**numbers, "billing_period_start_day": 1, "override_cost": always_on or self.a.override_cost}
        start, end, credit, budget = ops.cost_settings(None, _utcnow(), lambda _target, name, default=None: settings.get(name, default))
        budget = min(budget, plan.azure_budget(settings))  # Azure gets a whole number.
        results, sku = [], {}

        def point(label, read, unknown, options=None):
            """options: what to change here, for a check whose text names the configuration file."""
            try:
                results.append(("OK", label, read()))
            except Exception as error:
                if self.interrupted:
                    raise
                failed = isinstance(error, Refusal) and not isinstance(error, Unread)
                hint = f". If you have no config/instance.tfvars.json yet, change {options} and your list of values" if options else ""
                results.append(("FAILED", label, str(error) + hint) if failed else
                               ("NOT KNOWN", label, str(error) if isinstance(error, Busy) else unknown))

        def enterprise():
            self.check_plan(org)
            return "GitHub Enterprise"

        def organization_owner():
            # https://docs.github.com/en/rest/orgs/members#get-an-organization-membership-for-the-authenticated-user
            member = self.gh(f"user/memberships/orgs/{org}")
            require(member["user"]["login"].casefold() == self.a.operator_login.casefold(),
                    "gh is signed in as another user than --operator-login. Run gh auth login with your own login")
            require((member["role"], member["state"]) == ("admin", "active"),
                    "your login is not an owner of the organization. An owner must make you one")
            return "your login is an owner"

        def owner(subscription):
            self.operator(subscription)
            return "your login has the role"

        def kind(subscription):
            answer = self.subscription(subscription)
            state, policies = answer["state"], answer["subscriptionPolicies"]
            quota, limit = policies["quotaId"], policies["spendingLimit"]
            # https://learn.microsoft.com/en-us/azure/cost-management-billing/manage/subscription-states
            require(state in ("Enabled", "PastDue"), f"the state of the subscription is {state}, so Azure creates nothing in it. "
                    "Open the subscription in the Azure portal, which says why, or use another one")
            require(subscription != target or quota not in NO_COST_DATA, f"Azure gives no cost data for a subscription of the type {quota}, "
                    "and the workflows need it. Use a subscription of another type")
            if vault == target:
                self.check_spending(answer)
            return f"{quota}, spending limit {limit}"

        busy = []

        def read_cost(name, body):
            try:
                # One minute of waiting is enough for one check: after a read that stayed busy, the next one does not wait.
                return self.cost_read(target, name, pack(body), patient=not busy)
            except Busy as error:
                busy.append(name)
                raise Busy(f"Azure is busy ({error}). Wait a few minutes and run check again") from None
            except Refusal as error:
                if self.interrupted:
                    raise
                raise Refusal(f"Azure refused the request or did not answer ({error}). Run check again. If it stays: in an Enterprise Agreement the "
                              "setting Account owners can view charges must be on") from None

        def cost_data():
            # https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage
            read_cost("query", {"type": "ActualCost", "timeframe": "MonthToDate", "dataset": {
                "granularity": "None", "aggregation": {"totalCost": {"name": "PreTaxCost", "function": "Sum"}}}})["properties"]["rows"]
            return "Azure gives it"

        def forecast():
            answer = read_cost("forecast", ops.forecast_body(start, end))
            if not answer["properties"]["rows"] or not ops.has_forecast(answer):
                raise Unread("no forecast")
            return "Azure gives one"

        def vm_size():
            require(sfconfig.vm_size_valid(size), f"this product cannot use {size}: {sfconfig.VM_SIZE_FAMILIES}")
            # https://learn.microsoft.com/en-us/rest/api/compute/resource-skus/list
            found = [item for item in self.compute_list(target, "skus", f"api-version=2021-07-01&$filter=location%20eq%20'{location}'")
                     if item["resourceType"] == "virtualMachines" and item["name"].lower() == size.lower()]
            require(found, f"Azure does not offer {size} in {location}. Choose another size or another region")
            sku.update(family=found[0]["family"], vcpus=next(int(c["value"]) for c in found[0]["capabilities"] if c["name"] == "vCPUs"))
            # The host uses no availability zone, so a restriction of zones does not stop it. az vm list-skus decides in the same way:
            # https://github.com/Azure/azure-cli/blob/dev/src/azure-cli/azure/cli/command_modules/vm/_vm_utils.py (is_sku_available)
            restrictions = found[0].get("restrictions") or []
            require(all(item["type"] == "Zone" for item in restrictions), f"Azure restricts {size} in {location} for this subscription. "
                    "Choose another size or another region, or ask Azure support for access")
            return f"{size} is offered in {location}" + (". Azure restricts only its zones, and this product uses none" if restrictions else "")

        def quota():
            # https://learn.microsoft.com/en-us/rest/api/compute/usage/list
            free = {item["name"]["value"].lower(): int(item["limit"]) - int(item["currentValue"])
                    for item in self.compute_list(target, f"locations/{location}/usages", "api-version=2024-07-01")}
            family, need = sku["family"], sku["vcpus"]
            text = f"{size} needs {need} vCPUs. Free: {free['cores']} in the region, {free[family.lower()]} in the family {family}"
            require(need <= min(free["cores"], free[family.lower()]),
                    text + ". Ask for more: https://learn.microsoft.com/en-us/azure/quotas/per-vm-quota-requests")
            return text

        def region():
            self.check_region(vault, location)
            return f"{location} has a paired region"

        def account_names():
            self.check_account_names(prefix, self.a.state_account)
            rg = f"rg-{prefix}-vault"
            # check_names lists the accounts of the group with a command that would register a missing provider.
            exists = any(group["name"] == rg for group in self.az("group", "list", "--subscription", vault)) and self.az(
                "provider", "show", "--namespace", "Microsoft.Storage", "--subscription", vault)["registrationState"] == "Registered"
            self.check_names(vault, rg if exists else None, location, (self.a.state_account, prefix + "backups", prefix + "staging"), "kv-" + prefix)
            return "all four are free, or yours already"

        def budget_fits():
            currency = self.a.currency.upper()
            progress(f"READ HTTPS GET {plan.PRICES_ENDPOINT}", flush=True)
            monthly = plan.hourly_price(size, location, currency) * numbers["hours"] * 30
            text = f"{size} costs {currency} {monthly:.2f} for 30 days with {numbers['hours']:g} hours a day, without its disks and its IP address"
            if always_on:
                text += ". A server with always_on needs override_cost true in its host file, and this line counts with it"
            elif self.a.override_cost:
                text += ". This line counts with override_cost true: write it in the host file too"
            limits = ["35 days cost more than " + limit for limit in plan.limits_passed(monthly, credit, budget)]
            if cost.headroom(credit, 0, monthly) < numbers["headroom"]:
                limits.append("less than headroom is left of monthly_credit")
            require(not limits, f"{text}. But {', and '.join(limits)}. Change these numbers or plan fewer hours: docs/operator/cost.md")
            return text

        point("GitHub plan", enterprise, "GitHub did not show the plan of the organization: " + ORG_SCOPE)
        point("GitHub organization owner", organization_owner, "GitHub did not show your role in the organization: " + ORG_SCOPE)
        names = {vault: "vault subscription", target: "target subscription"}
        for subscription, name in ({vault: "vault and target subscription"} if vault == target else names).items():
            unread = "Azure did not answer. Run az login, compare the subscription ID and run check again"
            point("Azure Owner role, " + name, lambda subscription=subscription: owner(subscription), unread)
            point("Azure subscription type, " + name, lambda subscription=subscription: kind(subscription), unread)
        point("Azure cost data", cost_data, "Azure has none yet. This is normal in the first 48 hours of a subscription. Run check again later")
        point("Azure cost forecast", forecast, "Azure has none yet. This is normal until about a week after the first charges. "
              "docs/operator/first-install.md step A8 says how to go on without one")
        point("VM size", vm_size, "Azure did not answer. This is normal in a subscription that has never used a VM. Clear this line before "
              f"step A8, because you cannot change the region after it: run az vm list-skus --location {location} --size {size} "
              f"--subscription {target} -o table, which registers Microsoft.Compute or says what is wrong. Then run check again")
        point("vCPU quota", quota, "Azure did not answer. Run check again" if sku else
              "the vCPUs of the size are not known. Do first what the line VM size says")
        point("Paired region", region, "Azure did not give its list of regions. Run check again", "--location")
        point("Names of the storage accounts and the key vault", account_names, "Azure did not answer. This is normal in a subscription "
              "that has never used storage or Key Vault. Step A8 checks the names before it creates anything", "--prefix or --state-account")
        point("Budget", budget_fits, f"no price for {size} in {location}. Compare --location and --currency with Azure's price list, or run check again")
        for status, label, text in results:
            progress(f"{status}: {label}: {text}")
        if self.a.no_budget_webhook:
            progress("NOTICE " + sfconfig.WEBHOOK_OFF)
        count = {status: sum(result[0] == status for result in results) for status in ("OK", "FAILED", "NOT KNOWN")}
        progress(f"CHECK: {count['OK']} OK, {count['FAILED']} FAILED, {count['NOT KNOWN']} NOT KNOWN. NOT KNOWN is not OK: read the line. Nothing was changed")
        require(not count["FAILED"], "At least one point of the check failed. Do what its line says, then run check again before you go on")

    def settings(self):
        """Write the settings that the bootstrap knows already: of the instance, or with --target of one host after trust.

        A value that is there is never replaced. One that differs refuses before anything is written.
        """
        require(not (self.a.target and (self.a.vault_subscription or self.a.subscription)),
                "settings takes --target alone (after trust), or the two subscriptions without --target (before trust)")
        files, fill, account = self.host_settings(self.a.target) if self.a.target else self.instance_settings()
        lines, differs, changed = [], [], []
        for name, current, known in files:
            before = len(lines)
            for path, value in leaves(known):
                node = current
                for key in path[:-1]:
                    node = node.setdefault(key, {})
                    require(isinstance(node, dict), f"{name}: {key} must be an object")
                label, key = f"{name}: {'.'.join(path)}", path[-1]
                if key not in node:
                    node[key] = value
                    lines.append(f"{label} = {json.dumps(value)}")
                elif node[key] != value:
                    differs.append(f"{label} is {json.dumps(node[key])}, expected {json.dumps(value)}")
            if len(lines) > before:
                changed.append((name, current))
        create = False
        if account:
            old = next((v.get("value") for v in self.clearance_variables() if v["name"] == "SF_RECEIPT_ACCOUNT"), None)
            create = old is None
            if create:
                lines.append(f"repository variable SF_RECEIPT_ACCOUNT = {json.dumps(account)}")
            elif old != account:
                differs.append(f"repository variable SF_RECEIPT_ACCOUNT is {json.dumps(old)}, expected {json.dumps(account)}")
        require(not differs, "Nothing was written, because a value that is there differs from the one that the bootstrap knows: " + "; ".join(differs)
                + ". Find out which one is right and correct it by hand. If cost-query.json is from an earlier billing period, delete it. "
                "Then run the same command again")
        for line in lines:
            progress("SET " + line)
        for line in fill:
            progress("FILL IN " + line)
        if self.a.apply:
            for name, value in changed:
                self.save(name, json.dumps(value, indent=2) + "\n", plain=True)
        if create:
            # Create, never update: a value that another writer added after the read above is not replaced.
            # https://docs.github.com/en/rest/actions/variables#create-a-repository-variable
            variables = f"repos/{self.repo()}/actions/variables"
            self.gh(variables, "POST", {"name": "SF_RECEIPT_ACCOUNT", "value": account})
            if self.a.apply:
                require(self.gh(f"{variables}/SF_RECEIPT_ACCOUNT").get("value") == account, "Variable readback mismatch")
        if not lines:
            progress("Nothing to write: this command has no value to add")
        elif not self.a.apply:
            progress("DRY-RUN: nothing was written. Add --apply to write the SET lines")

    def instance_settings(self):
        """workflow_refs and vault_mode until trust has used them, and the cost query of the current billing period."""
        from datetime import timedelta
        from sfwf import ops
        name = "config/instance.tfvars.json"
        variables, known, fill = self.load(name, {}), {}, []
        require(variables, f"{name} is missing: run init first")
        vault, target, mode = self.a.vault_subscription, self.a.subscription, None
        if vault and target:
            require(GUID.fullmatch(vault) and GUID.fullmatch(target), "--vault-subscription and --subscription must be subscription IDs in lowercase")
            mode = "same-subscription" if vault == target else "separate-subscription"
        if variables.get("targets"):
            progress(f"KEEP {name}: trust has used workflow_refs and vault_mode, so this command does not change them")
            current = variables.get("vault_mode", "separate-subscription")
            # Only a notice: another target can have another subscription, and --vault-mode can replace the value for one run.
            if mode and current != mode:
                progress(f"NOTICE {name}: vault_mode is {json.dumps(current)}, but these two subscriptions need {json.dumps(mode)}. "
                         f"Change it by hand, or add --vault-mode {mode} to every trust command for them")
        else:
            source, sha = self.config.get("source_repo"), self.config.get("release_sha")
            require(source and sha, "bootstrap.json has no source_repo or no release_sha: run init first")
            known["workflow_refs"] = {identity: {key: f"{source}/.github/workflows/{file}@{sha}" for key, file in entries.items()}
                                      for identity, entries in FIRST_REFS.items()}
            list(credential_entries(known["workflow_refs"]))  # Refuses a malformed ref.
            if mode:
                known["vault_mode"] = mode
                if vault == target:
                    progress("NOTICE both subscriptions are the same, so the vault goes into the subscription of the host and vault_mode "
                             "must be same-subscription. If you want two subscriptions, correct the IDs")
                    # init wrote the value of the template. It is not a choice of the operator, so it counts as not set.
                    if variables.get("vault_mode") == "separate-subscription":
                        del variables["vault_mode"]
            else:
                fill.append(f"{name}: vault_mode: not compared. Add --vault-subscription and --subscription to this command")
        files, day = [(name, variables, known)], variables.get("billing_period_start_day")
        if day is None:
            fill.append(f"{name}: billing_period_start_day: the first day of your billing period. Then run this command again, for cost-query.json")
        else:
            require(type(day) is int and 1 <= day <= 28, f"{name}: billing_period_start_day must be a whole number from 1 to 28")
            # Only the dates count here, so every amount is 1.
            start, end, _, _ = ops.cost_settings(None, _utcnow(), lambda _target, key, default=None:
                                                 {"billing_period_start_day": day, "override_cost": False}.get(key, 1))
            files.append(("cost-query.json", self.load("cost-query.json", {}),
                          dict(ops.forecast_body(start, end - timedelta(seconds=1)), includeFreshPartialCost=False)))
        return files, fill, None

    def host_settings(self, target):
        """The host file with every value that must equal one that trust or the operator wrote, and the receipt account."""
        require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", target), "Invalid target name")
        entry, variables = self.load(f"config/targets/{target}.json", {}), self.load("config/instance.tfvars.json", {})
        require(entry.get("status") == "active" and entry.get("is_drill") is not True,
                f"config/targets/{target}.json names no active host: run trust --apply for this target first (docs/operator/first-install.md step A8)")
        name = f"config/host-{target}.tfvars.json"
        current, stop = self.load(name, {}), variables.get("shutdown_time")
        known = {"$schema": "../schemas/host.tfvars.schema.json", "name": target,
                 **{key: entry.get(key) for key in ("resource_group_name", "subscription_resource_id", "location", "rg_managed_by")},
                 "deallocator_role_id": self.load(TRUST_DEALLOCATOR_ROLES, {}).get(variables.get("state_account_name"), {}).get("deallocator_role_id"),
                 "tenant_id": entry.get("tenant"), **{key: variables.get(key) for key in ("headroom", "monthly_credit", "timezone", "shutdown_time")}}
        # These two need not equal anything, so a value that is there stays. The nightly backup starts 45 minutes before the stop.
        if "pilot_monthly_cap" not in current:
            known["pilot_monthly_cap"] = variables.get("pilot_monthly_cap")
        if "backup_time" not in current and isinstance(stop, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3])[0-5][0-9]", stop):
            known["backup_time"] = "{:02}{:02}".format(*divmod((int(stop[:2]) * 60 + int(stop[2:]) - 45) % 1440, 60))
        known = {key: value for key, value in known.items() if value is not None}
        fill = [f"{name}: {key}: {text}" for key, text in HOST_FILL.items() if key not in known and key not in current
                and (key != "alert_application" or current.get("budget_webhook") is not False)]
        # The rule of sfwf/config.py: the receipts are in the source vault until the switch of a vault move.
        prefix, move = variables.get("prefix"), variables.get("vault_move") or {}
        self.check_account_names(prefix, variables.get("state_account_name"))
        account = move["destination"]["account"] if move.get("state") == "switched" else prefix + "backups"
        return [(name, current, known)], fill, account

    def trust(self):
        from sfwf import config as sfconfig
        private = self.load("config/instance.tfvars.json", {})
        # Drill targets are config only (6.11): never federated, never a foreign tenant. Refuse before any Azure call.
        name = self.a.target or self.config.get("target")
        if isinstance(name, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            require(name != private.get("drill_target", "drill") and
                    (self.load(f"config/targets/{name}.json", {}) or {}).get("is_drill") is not True,
                    "drill targets are config only: use sf-bootstrap.sh target --drill NAME")
        if not backup_writers_enabled(private):
            # 6.11 (amendment 1): fail closed before any grant goes; the barrier preconditions run first.
            migration = self.load("migration.json", {})
            require((private.get("vault_move") or {}).get("state") == "fencing", "backup_writers_enabled=false only during a vault move barrier")
            require(self.cfg("vault_subscription") == migration.get("source", {}).get("subscription"),
                    "backup_writers_enabled=false applies to the source trust only")
            self.vault_preconditions(migration, private)
        oidc, variables = self.federation()
        target = self.cfg("target")
        require(re.fullmatch(r"[a-z][a-z0-9-]*", target), "Invalid target name")
        # The rule of config.host in tools/sfwf. Azure allows more, but the host workflows refuse such a name, and ph-plan
        # refuses a pull request that changes it later.
        require(self.a.remove_target or re.fullmatch(r"[A-Za-z0-9_.-]{0,89}[A-Za-z0-9_-]", self.cfg("resource_group")),
                "Invalid --resource-group: use at most 90 letters, digits, hyphens, underscores and periods, no parentheses, no period at the end")
        vault, sub = self.cfg("vault_subscription"), self.cfg("subscription")
        operator, vault_tenant = self.operator(vault)
        _, target_tenant = self.operator(sub)
        mode = self.a.vault_mode or variables.get("vault_mode", self.config.get("vault_mode", "separate-subscription"))
        require((mode == "same-subscription") == (vault == sub), "vault_mode and selected subscriptions disagree")
        if mode == "same-subscription":
            self.check_spending(self.subscription(sub))
        targets = variables.setdefault("targets", {})
        variables["custody"] = self.a.custody or variables.get("custody", "operator")
        previous = json.loads(json.dumps(targets))
        home = variables.get("role_home_target") or self.a.role_home_target
        require(not variables.get("role_home_target") or not self.a.role_home_target or variables["role_home_target"] == self.a.role_home_target,
                "role_home_target is immutable")
        require(not previous or home, "Existing targets require explicit --role-home-target selecting the original trust home")
        variables["role_home_target"] = home or target
        if self.a.remove_target:
            require(target != variables["role_home_target"], "The trust home must remain registered after host decommission")
            destroyed = self.load(f"config/receipts/destroy-{target}.json", {})
            require(destroyed.get("destroyed") is True and destroyed.get("target") == target, "Verified destruction receipt required before --remove-target")
            require(target in targets and len(targets) > 1, "Cannot remove unknown or last target")
            removed = targets.pop(target)
        else:
            owner = ("host" if self.a.scope == "subscription" else "trust") if self.a.scope else previous.get(target, {}).get("rg_managed_by", "trust")
            targets[target] = {"subscription_resource_id": f"/subscriptions/{sub}", "resource_group_name": self.cfg("resource_group"),
                               "location": self.cfg("location"), "rg_managed_by": owner}
        if self.a.apply:
            releases = self.validate_ops_refs(variables)
            ops_refs = variables.get("workflow_refs", {}).get("ops", {})
            caller_refs = (self.ops_caller_refs(target, ops_refs, variables)
                           if ops_refs and not self.a.remove_target else None)
            if self.a.remove_target:
                self.require_no_vm(removed)
        require(variables.get("target_tenant_id", target_tenant) == target_tenant, "Multiple foreign target tenants require an Owner-reviewed root composition")
        require(variables["role_home_target"] in targets, "Trust home must be a registered target")
        if home in previous:
            require(all(previous[home][k] == targets[home][k] for k in ("subscription_resource_id", "location")), "Trust home subscription and region are immutable")
        self.trust_inventory = {**previous, **targets}
        # Owner CLI authentication must never select an OIDC plan twin's client.
        variables["target_client_id"] = None
        if self.a.close_pilot:
            self.pilot_config(variables)
            if self.a.apply:
                self.save("config/receipts/pilot-closure.json", {"inventory_verified": False, "temporary_roles_removed": False})

        prefix, state = variables.get("prefix"), variables.get("state_account_name")
        self.check_account_names(prefix, state)
        self.check_region(vault, variables["location"])
        rg = f"rg-{prefix}-vault"
        scope = f"/subscriptions/{vault}/resourceGroups/{rg}/providers/Microsoft.Storage/storageAccounts/{state}"
        unregistered = set()
        for subscription in sorted({vault, *(t["subscription_resource_id"].split("/")[2] for t in targets.values())}):
            self.operator(subscription)
            for provider in PROVIDERS:
                result = self.az("provider", "show", "--namespace", provider, "--subscription", subscription)
                if result.get("registrationState") != "Registered":
                    unregistered.add((subscription, provider))
                    self.az("provider", "register", "--namespace", provider, "--subscription", subscription, "--wait", change=True)
                    if self.a.apply:
                        self.retry(lambda: require(self.az("provider", "show", "--namespace", provider, "--subscription", subscription).get("registrationState") == "Registered", "Provider registration readback failed"))
        for subscription in sorted({t["subscription_resource_id"].split("/")[2] for t in targets.values()}):
            feature = self.az("feature", "show", "--namespace", "Microsoft.Compute", "--name", "EncryptionAtHost", "--subscription", subscription)
            if feature.get("properties", {}).get("state") != "Registered":
                self.az("feature", "register", "--namespace", "Microsoft.Compute", "--name", "EncryptionAtHost", "--subscription", subscription, change=True)
                if self.a.apply:
                    self.retry(lambda: require(self.az("feature", "show", "--namespace", "Microsoft.Compute", "--name", "EncryptionAtHost", "--subscription", subscription).get("properties", {}).get("state") == "Registered", "EncryptionAtHost registration has not completed; rerun Owner bootstrap"), FEATURE_WAIT)
            # Azure requires re-registration of Compute after feature registration.
            self.az("provider", "register", "--namespace", "Microsoft.Compute", "--subscription", subscription, "--wait", change=True)
            if self.a.apply:
                self.retry(lambda: require(self.az("provider", "show", "--namespace", "Microsoft.Compute", "--subscription", subscription).get("registrationState") == "Registered", "Compute registration has not completed"))
        groups = self.az("group", "list", "--subscription", vault)
        vault_group = any(g["name"] == rg for g in groups)
        if not self.a.apply and unregistered & {(vault, "Microsoft.Storage"), (vault, "Microsoft.KeyVault")}:
            progress("DRY-RUN: register the providers, then refuse if a storage account name or the key vault name is already taken in Azure")
        else:
            self.check_names(vault, rg if vault_group else None, variables["location"], (state, prefix + "backups", prefix + "staging"), "kv-" + prefix)
        if not vault_group:
            self.az("group", "create", "--name", rg, "--location", variables["location"], "--subscription", vault, change=True)
            if self.a.apply:
                require(self.az("group", "show", "--name", rg, "--subscription", vault).get("name") == rg, "Vault RG readback failed")
        # A dry run did not create a missing group, and Azure refuses to list the accounts of a missing group.
        accounts = self.az("storage", "account", "list", "--resource-group", rg, "--subscription", vault) if vault_group or self.a.apply else []
        if not any(a["name"] == state for a in accounts):
            self.az("storage", "account", "create", "--name", state, "--resource-group", rg, "--subscription", vault,
                    "--location", variables["location"], "--sku", "Standard_GRS", "--kind", "StorageV2",
                    "--public-network-access", "Enabled", "--default-action", "Allow", "--bypass", "None",
                    "--allow-shared-key-access", "false", "--allow-blob-public-access", "false", "--https-only", "true", "--min-tls-version", "TLS1_2", change=True)
        # `az storage account create` has no option for this property. Every run sets it, so an interrupted first run is repaired.
        # https://learn.microsoft.com/en-us/rest/api/storagerp/storage-accounts/update
        self.az("rest", "--method", "patch", "--url", f"https://management.azure.com{scope}?api-version=2025-01-01",
                "--body", '{"properties":{"defaultToOAuthAuthentication":true}}', change=True)
        if self.a.apply:
            actual = self.az("storage", "account", "show", "--name", state, "--resource-group", rg, "--subscription", vault)
            require(subset({"allowSharedKeyAccess": False, "allowBlobPublicAccess": False, "enableHttpsTrafficOnly": True, "minimumTlsVersion": "TLS1_2", "sku": {"name": "Standard_GRS"}, "publicNetworkAccess": "Enabled", "networkRuleSet": {"defaultAction": "Allow"}, "defaultToOAuthAuthentication": True}, actual), "Unsafe state storage readback")
        self.az("storage", "account", "blob-service-properties", "update", "--account-name", state, "--resource-group", rg,
                "--subscription", vault, "--enable-versioning", "true", "--enable-delete-retention", "true", "--delete-retention-days", "7",
                "--enable-container-delete-retention", "true", "--container-delete-retention-days", "7", change=True)
        if self.a.apply:
            require(subset({"isVersioningEnabled": True, "deleteRetentionPolicy": {"enabled": True, "days": 7}, "containerDeleteRetentionPolicy": {"enabled": True, "days": 7}},
                           self.az("storage", "account", "blob-service-properties", "show", "--account-name", state, "--resource-group", rg, "--subscription", vault)), "State retention readback mismatch")
        container_scope = scope + "/blobServices/default/containers/tfstate"
        # Management-plane container create avoids an account-wide data grant. `az resource create` would read the group in
        # the default subscription and send a location, which a container does not have.
        # https://learn.microsoft.com/en-us/rest/api/storagerp/blob-containers/create
        self.az("rest", "--method", "put", "--url", f"https://management.azure.com{container_scope}?api-version=2025-01-01",
                "--body", '{"properties":{"publicAccess":"None"}}', change=True)
        if self.a.apply:
            require(self.az("resource", "show", "--ids", container_scope, "--subscription", vault).get("properties", {}).get("publicAccess") == "None", "State container readback failed")
        self.az("lock", "create", "--name", "state-cannot-delete", "--lock-type", "CanNotDelete", "--resource", scope, "--subscription", vault, change=True)
        if self.a.apply:
            require(any(x.get("name") == "state-cannot-delete" and x.get("level") == "CanNotDelete" for x in self.az("lock", "list", "--resource", scope, "--subscription", vault)), "State lock readback failed")
        self.storage_grant(scope, "Storage Blob Data Contributor", vault)
        # KV may not exist on first apply. Its RG scope includes only this instance.
        self.grant(f"/subscriptions/{vault}/resourceGroups/{rg}", "Key Vault Secrets Officer", vault)
        if self.a.apply:
            self.role_ready(lambda: self.az("storage", "blob", "list", "--account-name", state, "--container-name", "tfstate", "--auth-mode", "login", "--subscription", vault))
        if self.a.close_pilot:
            self.pilot_lock(variables, vault)
        variables.update(vault_subscription_id=vault, vault_tenant_id=vault_tenant, target_tenant_id=target_tenant,
                         operator_object_id=operator, sub_claim_prefix=oidc["sub_claim_prefix"])
        backend = {"storage_account_name": state, "resource_group_name": rg, "subscription_id": vault,
                   "tenant_id": vault_tenant, "key": "trust.tfstate"}
        self.backend("trust", backend)
        # The deploy identity's RBAC Administrator condition also accepts the deallocator roles the hosts' guardrail
        # assignments use: after a vault move they are the source trust's, which the destination must delete or recreate.
        # A placeholder (host inputs before the host-owned RG step records the role) is not a role and is left out.
        # Every other value must be an SF VM Deallocator custom role in a registered target subscription with exactly
        # the deallocator's permissions: a built-in Owner or User Access Administrator ID in a host input would
        # otherwise become assignable by the deploy identity. A decommissioned host has no guardrail assignment left
        # and is skipped, as the vault switch and the old-trust gate skip it: its role may already be deleted.
        hosts = {name: self.load(f"config/host-{name}.tfvars.json", {}) for name in targets
                 if self.load(f"config/targets/{name}.json", {}).get("status", "active") != "decommissioned"}
        for name, values in hosts.items():
            if values.get("budget_webhook") is False:
                progress(f"NOTICE {name}: {sfconfig.WEBHOOK_OFF}")
        roles = sorted({self.deallocator_role(role, targets) for role in
                        (values.get("deallocator_role_id") for values in hosts.values())
                        if isinstance(role, str) and role.startswith("/subscriptions/")})
        if roles:
            variables["host_deallocator_role_ids"] = roles
        else:
            variables.pop("host_deallocator_role_ids", None)
        tfvars = self.trust_vars(variables)
        if not self.a.remove_target and targets[target]["rg_managed_by"] == "host":
            groups = self.az("group", "list", "--subscription", sub)
            if not any(g["name"] == self.cfg("resource_group") for g in groups):
                host_vars = self.load(f"config/host-{target}.tfvars.json", {})
                host_vars = {k: v for k, v in host_vars.items() if k in HOST_VARIABLES | HOST_SETTINGS}
                host_backend = self.config.get("backends", {}).get("host-" + target)
                require(host_vars and host_backend, "Subscription scope needs private host variables/backend to create the host-owned RG before scoped grants")
                require(host_vars.get("rg_managed_by") == "host" and host_vars.get("resource_group_name") == self.cfg("resource_group")
                        and host_vars.get("subscription_resource_id") == f"/subscriptions/{sub}", "Host RG bootstrap configuration mismatch")
                self.tf("trust", "apply", "-input=false", "-auto-approve", "-target=module.trust.azurerm_role_definition.target",
                        variables=tfvars, change=True)
                if self.a.apply:
                    role_id = json.loads(self.tf("trust", "output", "-json", "deallocator_role_id"))
                    require(isinstance(role_id, str) and role_id.startswith("/subscriptions/"), "Invalid deallocator role ID")
                    host_vars["deallocator_role_id"] = role_id
                    self.save(f"config/host-{target}.tfvars.json", host_vars)
                else:
                    progress("DRY-RUN: record trust deallocator_role_id in private host inputs before host RG initialization")
                stack_vars = self.host_stack_vars(host_vars, target, private)
                # This setting selects a module source, so init needs it too.
                self.backend("host", host_backend, options=["-var=budget_webhook=false"] if stack_vars.get("budget_webhook") is False else [])
                self.tf("host", "apply", "-input=false", "-auto-approve", "-target=module.host.module.workload_rg[0]",
                        variables=stack_vars, change=True)
                if self.a.apply:
                    require(self.az("group", "show", "--name", self.cfg("resource_group"), "--subscription", sub).get("name") == self.cfg("resource_group"),
                            "Host RG creation readback failed")
        # The barrier apply deletes the ops/mint writer grants on the backup account and its backups container. The
        # account's CanNotDelete lock blocks deleting those RBAC assignments, so lift it for this apply only, with
        # locks.json as the recovery ledger, and restore and read it back even if the apply fails. A later apply finds
        # no such grant and keeps the lock. If a grant is there that the read did not show, Azure refuses its delete.
        writer_scopes = []
        if not backup_writers_enabled(tfvars) and self.writer_grants_present(migration["source"]):
            backup_account = f"/subscriptions/{vault}/resourceGroups/{rg}/providers/Microsoft.Storage/storageAccounts/{prefix}backups"
            writer_scopes = [backup_account, backup_account + "/blobServices/default/containers/backups"]
            if self.a.apply:
                self.unlock_role_scopes(writer_scopes)
            else:
                progress("DRY-RUN: lift the backup account CanNotDelete lock for the writer-grant delete, then restore and read it back")
        # Without refresh, Terraform keeps the lifted lock in state and cannot plan to recreate it before the
        # writer-grant deletes run; restore_locks puts back the same lock ID, and the refresh plan below reads it back.
        refresh = ["-refresh=false"] if writer_scopes else []
        try:
            if self.a.apply and self.a.remove_target:
                self.require_no_vm(removed)  # again: a reinstall admitted since the first check may have created its VM
            self.tf("trust", "apply", "-input=false", "-auto-approve", *refresh, variables=tfvars, change=True)
        finally:
            if writer_scopes and self.a.apply:
                self.restore_locks()
        if self.a.apply:
            # A no-diff refresh plan reads all settings back through the providers.
            self.tf("trust", "plan", "-input=false", "-detailed-exitcode", variables=tfvars)
            auth = json.loads(self.tf("trust", "output", "-json", "authorization"))
            for identity, key, _, _ in credential_entries(variables["workflow_refs"]):
                credential = auth["federations"][identity][key]
                require(credential["subject"] == oidc["claims"][identity][key]["sub"] and
                        credential["issuer"] == ISSUER and credential["audience"] == [AUD], "Azure federation differs from probe")
            # Per trust (keyed by its state account): the deallocator roles its deploy condition now accepts. The
            # vault-move switch checks the destination trust's entry, and old-trust-destroy waits for every host to use
            # the destination's own role (README "Vault migration").
            own = json.loads(self.tf("trust", "output", "-json", "deallocator_role_id"))
            require(isinstance(own, str) and own.startswith("/subscriptions/"), "Invalid deallocator role ID")
            accepted = self.load(TRUST_DEALLOCATOR_ROLES, {})
            accepted[state] = {"vault_subscription_id": vault, "deallocator_role_id": own,
                               "accepted_role_ids": sorted({own, *variables.get("host_deallocator_role_ids", [])}),
                               # Every role assignment of this trust, for audit. The provider can add "|" and a tenant to an ID.
                               "role_assignment_ids": sorted(r["values"]["id"].split("|")[0] for r in self.trust_roles())}
            self.save(TRUST_DEALLOCATOR_ROLES, accepted)
            clients = {"vault": {}, "target": {}}
            for identity in ENV:
                vault_identity = self.az("identity", "show", "--name", "id-sf-" + identity, "--resource-group", rg, "--subscription", vault)
                clients["vault"][identity] = vault_identity["clientId"]
                if identity == "mint":
                    continue
                target_provider_subscription = targets[variables["role_home_target"]]["subscription_resource_id"].split("/")[2]
                target_identity = (vault_identity if vault_tenant == target_tenant else
                                   self.az("identity", "show", "--name", "id-sf-" + identity, "--resource-group", f"rg-{prefix}-trust", "--subscription", target_provider_subscription))
                clients["vault"][identity] = vault_identity["clientId"]
                clients["target"][identity] = target_identity["clientId"]
            self.role_ready(lambda: self.az("keyvault", "secret", "list", "--vault-name", "kv-" + prefix, "--subscription", vault))
            backends = self.config.setdefault("backends", {})
            backends["trust"] = backend
            # Only missing entries: a state key must never change after its first use.
            backends.setdefault("tailnet", dict(backend, key="tailnet.tfstate"))
            if not self.a.remove_target:
                backends.setdefault("host-" + target, dict(backend, subscription_id=sub, tenant_id=target_tenant,
                                                           key="host-" + target + ".tfstate"))
            # The first init of a stack writes its empty state. The plan identity can only read, so ph-tailnet-import and
            # ph-plan fail while the blob is missing. An init with an existing state only reads it. A vault move can have
            # sent a backend to another account, where this run has no role; a backend in another tenant needs its own login.
            for name in ("tailnet", *(() if self.a.remove_target else ("host-" + target,))):
                if (backends[name].get("storage_account_name"), backends[name].get("tenant_id")) == (state, vault_tenant):
                    self.backend(name.partition("-")[0], backends[name])
            self.config.update(vault_subscription=vault, subscription=vault, backup_account=prefix + "backups", staging_account=prefix + "staging", key_vault_name="kv-" + prefix,
                               key_vault_id=f"/subscriptions/{vault}/resourceGroups/{rg}/providers/Microsoft.KeyVault/vaults/kv-{prefix}")
            self.save("bootstrap.json", self.config)
            self.save("config/instance.tfvars.json", variables)
            ops_refs = variables.get("workflow_refs", {}).get("ops", {})
            # A fenced server must stay off. Only a reviewed change makes its target active again, never this command.
            status = "fenced" if self.load(f"config/targets/{target}.json", {}).get("status") == "fenced" else "active"
            self.save(f"config/targets/{target}.json", dict(targets.get(target, {}), status="removed" if self.a.remove_target else status,
                                                         tenant=target_tenant, client_ids=clients, role_home_target=variables["role_home_target"],
                                                         plan_inputs={"vault": {"client_id": clients["vault"]["plan"]}, "target": {"target_client_id": clients["target"]["plan"]}}, authorization=auth,
                                                         ops_workflow_refs=ops_refs))
            if caller_refs is not None or self.a.remove_target:
                self.ops_callers(target, caller_refs or {}, self.a.remove_target, prepared=True, releases=releases)
        if self.a.close_pilot:
            self.close_pilot(variables, vault)
        usage = self.az("vm", "list-usage", "--location", self.cfg("location"), "--subscription", sub)
        progress("vCPU headroom: " + json.dumps([{ "family": x["name"]["value"], "available": int(x["limit"]) - int(x["currentValue"])} for x in usage]))
        # Fail closed on absent cost data; never report zero for auth errors.
        require(variables.get("monthly_credit") is not None, "Verified cost forecast and monthly_credit required for cost headroom: set monthly_credit")
        query = pack(self.load("cost-query.json", {}))
        try:
            # The reads above show that the subscription exists.
            cost = self.cost_read(sub, "forecast", query)
        except Busy:
            raise Refusal("Verified cost forecast and monthly_credit required for cost headroom: Azure is busy. Wait a few minutes and run the "
                          "same command again") from None
        except Refusal as error:
            if self.interrupted:
                raise
            raise Refusal("Verified cost forecast and monthly_credit required for cost headroom: Azure refused the forecast request "
                          f"({error}). This is not the normal "
                          "answer of the first week. docs/operator/first-install.md step A8 says what to check") from None
        rows, columns = cost.get("properties", {}).get("rows", []), cost.get("properties", {}).get("columns", [])
        # The rule of ops.has_forecast: rows that are all marked as cost so far forecast nothing.
        status = next((i for i, c in enumerate(columns) if c.get("name", "").lower() == "coststatus"), None)
        if status is not None and not any(str(row[status]).lower() == "forecast" for row in rows):
            rows = []
        require(rows, "Verified cost forecast and monthly_credit required for cost headroom: Azure gave no forecast. This is normal until about a week after the "
                "first charges in the target subscription. " + ("The vault, the identities and the configuration files are ready"
                if self.a.apply else "The rest of this dry run is complete") + ". docs/operator/first-install.md step A8 says how to go on")
        amounts = [i for i, c in enumerate(columns) if c.get("name", "").lower() in ("cost", "totalcost", "pretaxcost")]
        require(len(amounts) == 1, "Forecast must identify exactly one cost amount column")
        progress(f"Cost headroom: {variables['monthly_credit'] - sum(float(row[amounts[0]]) for row in rows):.2f}")

    def pilot_config(self, variables):
        end = tool("lock-backup-versions").timestamp(variables["pilot_end_date"])
        require(end <= _utcnow(), "Pilot has not ended")
        config = self.load("pilot-closure.json", {})
        require(config.get("paused") is True and config.get("lock_id"), "Pilot closure requires paused uploads/workflows and the instance lease")
        return config

    def pilot_lock(self, variables, vault):
        config = self.pilot_config(variables)
        args = ("--account-name", variables["state_account_name"], "--container-name", "tfstate", "--auth-mode", "login", "--subscription", vault)
        lock = self.az("storage", "blob", "show", *args, "--name", "migration.lock")
        require(lock.get("properties", {}).get("lease", {}).get("status") == "locked", "Remote instance lock is not held; keep uploads paused")
        self.az("storage", "blob", "lease", "renew", *args, "--blob-name", "migration.lock", "--lease-id", config["lock_id"], change=True)

    def close_pilot(self, variables, vault):
        # Terraform locks account/container defaults. Existing version policies
        # must be locked separately without extending their original expiries.
        scope = f"/subscriptions/{vault}/resourceGroups/rg-{variables['prefix']}-vault"
        self.storage_grant(scope, "Storage Blob Data Owner", vault)
        if not self.a.apply:
            progress("DRY-RUN: enumerate all retained versions, lock unexpired Unlocked policies preserving expiry, verify complete inventory; keep uploads paused until cleanup")
            return
        account = variables["prefix"] + "backups"
        def request(method, path, headers):
            self.pilot_lock(variables, vault)
            return self.retry(lambda: self.http(method, f"https://{account}.blob.core.windows.net" + path, self.blob_token(vault),
                              headers={"x-ms-version": "2023-11-03", **headers}, change=method != "GET", response_headers=True))
        self.role_ready(lambda: self.az("storage", "blob", "list", "--account-name", account, "--container-name", "backups", "--num-results", "1",
                                        "--auth-mode", "login", "--subscription", vault))
        try:
            count = tool("lock-backup-versions").lock_versions(request, variables["pilot_end_date"], apply=True)
        except (ValueError, ET.ParseError) as exc:
            raise Refusal("Pilot version locking incomplete; keep uploads paused and rerun after investigation") from exc
        # Publish completion only after every temporary grant is removed.
        self.cleanup()
        self.save("config/receipts/pilot-closure.json", {"account": account, "pilot_end_date": variables["pilot_end_date"],
                  "versions_locked": count, "inventory_verified": True, "temporary_roles_removed": True,
                  "lock_id": self.pilot_config(variables)["lock_id"]})

    def require_no_vm(self, target):
        """The destruction receipt names the target, not the VM: an old one must not remove a reinstalled host's trust."""
        subscription, group = target["subscription_resource_id"].split("/")[2], target["resource_group_name"]
        exists = self.az("group", "exists", "--name", group, "--subscription", subscription)
        require(isinstance(exists, bool), "Resource group existence could not be read uniquely")
        if exists:
            require(self.az("vm", "list", "--resource-group", group, "--subscription", subscription) == [],
                    "A VM exists in the target's resource group; destroy it before --remove-target")

    def live_target_tags(self, target):
        vm = self.live_target_vm(target)
        return None if vm is None else vm.get("tags", {})

    def live_target_vm(self, target):
        subscription = target["subscription_resource_id"].split("/")[2]
        # Protocol tags belong to the VM, never to alert text or local receipts.
        # https://learn.microsoft.com/en-us/cli/azure/group#az-group-exists
        exists = self.az("group", "exists", "--name", target["resource_group_name"], "--subscription", subscription)
        require(isinstance(exists, bool), "Resource group existence could not be read uniquely")
        if not exists:
            return None
        vms = self.az("vm", "list", "--resource-group", target["resource_group_name"], "--subscription", subscription)
        require(isinstance(vms, list), "Target VM inventory could not be read uniquely")
        if not vms:
            return None
        require(len(vms) == 1, "Expected exactly one live target VM for approval tags")
        return self.az("vm", "show", "--ids", vms[0]["id"], "--subscription", subscription)

    def release_for_sha(self, source, sha):
        # https://docs.github.com/en/rest/releases/releases#get-a-release-by-tag-name
        tags = self.gh(f"repos/{source}/tags?per_page=100")
        require(len(tags) < 100, f"Ops SHA {sha}: tag inventory needs pagination")
        for tag in tags:
            name = tag["name"]
            if not re.fullmatch(r"v[0-9]+[.][0-9]+[.][0-9]+", name) or tag["commit"]["sha"] != sha:
                continue
            obj = self.gh(f"repos/{source}/git/ref/tags/{name}")["object"]
            seen = set()
            while obj.get("type") == "tag":
                require(obj["sha"] not in seen and len(seen) < 10, f"Ops SHA {sha}: invalid tag chain")
                seen.add(obj["sha"])
                obj = self.gh(f"repos/{source}/git/tags/{obj['sha']}")["object"]
            require(obj.get("type") == "commit" and obj.get("sha") == sha, f"Ops SHA {sha}: release tag differs")
            release = self.gh(f"repos/{source}/releases/tags/{name}", missing_ok=True)
            if release is None:
                continue
            if (release.get("tag_name") == name and release.get("draft") is False and
                    release.get("prerelease") is False and release.get("published_at")):
                comparison = self.gh(f"repos/{source}/compare/{sha}...main")
                require(comparison.get("status") in ("ahead", "identical"), f"Ops SHA {sha}: release is not on main")
                return name
        raise Refusal(f"Ops SHA {sha}: no published non-prerelease vX.Y.Z release")

    def template_release(self, source, sha):
        """init: the tag of a published release at sha; sha is validated 40-hex by the caller."""
        try:
            tag = self.release_for_sha(source, sha)
        except Refusal:
            raise Refusal(f"Release SHA {sha}: no published non-prerelease vX.Y.Z release; init stages no template files") from None
        require(isinstance(tag, str) and RELEASE_TAG.fullmatch(tag),
                f"Release SHA {sha}: no published non-prerelease vX.Y.Z release; init stages no template files")
        return tag

    def template_reusables(self, source, sha):
        """init: the callers come from this checkout, so each reusable they pin and the Renovate preset must exist at the release."""
        # https://docs.github.com/en/rest/repos/contents#get-repository-content
        for name in template_callers():
            try:
                value = self.gh(f"repos/{source}/contents/.github/workflows/{name}?ref={sha}")
            except Refusal:
                value = None
            require(isinstance(value, dict) and value.get("type") == "file",
                    f"Release SHA {sha}: .github/workflows/{name} is missing or unreadable at that release; "
                    "run init from a checkout of the release (or retry if GitHub failed); init stages no template files")
        # renovate.json extends github>{source}//renovate/instance#{tag}: the preset must exist at the release too.
        try:
            preset = self.gh(f"repos/{source}/contents/renovate/instance.json?ref={sha}")
        except Refusal:
            preset = None
        require(isinstance(preset, dict) and preset.get("type") == "file",
                f"Release SHA {sha}: renovate/instance.json is missing or unreadable at that release; "
                "init stages no template files")

    def validate_source_refs(self, refs):
        for identity in ("ops", "mint", "deploy"):
            for ref in refs.get(identity, {}).values():
                source = self.source_repo()
                require(ref_parts(ref)[0] == source,
                        f"Identity {identity} ref {ref} must name configured source_repo {source}")

    def validate_ops_refs(self, variables):
        from datetime import datetime, timedelta
        self.validate_source_refs(variables.get("workflow_refs", {}))
        groups = {}
        for key, ref in variables.get("workflow_refs", {}).get("ops", {}).items():
            envs_for("ops", ref)
            groups.setdefault(ref.rsplit("@", 1)[1], []).append((key, ref))
        if not groups:
            return {}
        expected = set(allowlist()["identities"]["ops"])
        for sha, entries in groups.items():
            require({workflow_file(ref) for _, ref in entries} == expected,
                    f"Ops SHA {sha}: register all four ops-plane files together")
        approved, now = set(), _utcnow()
        entries = []
        for key, target in variables.get("targets", {}).items():
            status = self.load(f"config/targets/{key}.json", {}).get("status", "active")
            if status != "active":
                continue
            entries.append(target)
        # A SHA approved only on a valid, active drill target is not stale (6.11 item 4).
        drill = variables.get("drill_target", "drill")
        if drill not in variables.get("targets", {}):
            entry = self.drill_entry(drill, variables)
            if entry is not None:
                entries.append(entry)
        for target in entries:
            tags = self.live_target_tags(target) or {}
            if re.fullmatch(r"[a-f0-9]{40}", tags.get("sf-approved-sha", "")):
                approved.add(tags["sf-approved-sha"])
            try:
                deadline = datetime.fromisoformat(tags.get("sf-recovery-until", "").replace("Z", "+00:00"))
                if (now < deadline <= now + timedelta(hours=24) and
                        re.fullmatch(r"[a-f0-9]{40}", tags.get("sf-recovery-sha", ""))):
                    approved.add(tags["sf-recovery-sha"])
            except (ValueError, TypeError):
                pass
        stale = []
        for sha, entries in groups.items():
            if sha not in approved:
                remove = "; ".join(f"workflow_refs.ops.{key} = {json.dumps(ref)}" for key, ref in entries)
                stale.append(f"{sha}: remove {remove}")
        require(not stale, "Stale ops SHAs (no active approved tag or unexpired <=24 h recovery): " + " | ".join(stale))
        releases = {}
        for sha, entries in groups.items():
            for source in {ref_parts(ref)[0] for _, ref in entries}:
                try:
                    releases[(source, sha)] = self.release_for_sha(source, sha)
                except Refusal as exc:
                    if str(exc).startswith(f"Ops SHA {sha}:"):
                        raise
                    raise Refusal(f"Ops SHA {sha}: release metadata read failed") from exc
        return releases

    def ops_caller_refs(self, target, refs, variables):
        # Run live-tag refusals before trust mutates Azure or saves state.
        self.validate_source_refs({**variables.get("workflow_refs", {}), "ops": refs})
        tags = self.live_target_tags(self.caller_target(target, variables))
        if tags is None:
            progress(f"Target {target} has no live sf-approved-sha; callers cannot be staged")
            return None
        sha = tags.get("sf-approved-sha", "")
        require(re.fullmatch(r"[a-f0-9]{40}", sha), f"Target {target} has no live sf-approved-sha; callers cannot be staged")
        selected = {workflow_file(ref).removesuffix(".yml"): ref for ref in refs.values() if ref.endswith("@" + sha)}
        require(set(selected) == {f.removesuffix(".yml") for f in allowlist()["identities"]["ops"]},
                f"Target {target} live approved SHA {sha} needs all four authorized ops refs")
        return selected

    def drill_entry(self, name, variables):
        """The drill target file when valid (P-B): the instance drill_target, is_drill true, status active, the vault
        subscription and rg-<prefix>-drill. None otherwise."""
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name):
            return None
        if name != variables.get("drill_target", "drill"):
            return None
        entry = self.load(f"config/targets/{name}.json", None)
        vault, prefix = variables.get("vault_subscription_id"), variables.get("prefix")
        if not isinstance(entry, dict) or not isinstance(vault, str) or not isinstance(prefix, str):
            return None
        subscription = entry.get("subscription_resource_id")
        if (entry.get("is_drill") is not True or entry.get("status") != "active" or not isinstance(subscription, str)
                or subscription.lower() != f"/subscriptions/{vault}".lower() or entry.get("resource_group_name") != f"rg-{prefix}-drill"):
            return None
        return entry

    def caller_target(self, target, variables):
        if target in variables.get("targets", {}):
            return variables["targets"][target]
        entry = self.drill_entry(target, variables)
        require(entry is not None, f"Target {target} is neither a registered target nor a valid drill target")
        return entry

    def target(self):
        """Register a config-only drill target (6.11): one target file in the vault subscription, no trust or Terraform."""
        name = self.a.drill
        require(name is not None, "target mode needs --drill NAME")
        require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name), "Invalid drill target name")
        variables = self.load("config/instance.tfvars.json", {})
        require(name == variables.get("drill_target", "drill"),
                f"set drill_target to {name} in config/instance.tfvars.json through review first")
        require(name not in variables.get("targets", {}), f"Target {name} is a trust target; drill targets are config only")
        path = f"config/targets/{name}.json"
        existing = self.load(path, None)
        require(existing is None or (isinstance(existing, dict) and existing.get("is_drill") is True),
                f"{path} exists and is not a drill target")
        keys = ("vault_subscription_id", "vault_tenant_id", "prefix", "role_home_target", "location")
        require(all(isinstance(variables.get(key), str) and variables[key] for key in keys), "run sf-bootstrap.sh trust first")
        vault, tenant, prefix, home, location = (variables[key] for key in keys)
        require(self.a.location is None or self.a.location == location, f"the drill resource group is in {location}")
        recorded = ((self.load(f"config/targets/{home}.json", {}) or {}).get("client_ids") or {}).get("vault")
        require(isinstance(recorded, dict) and set(recorded) == set(ENV), "run sf-bootstrap.sh trust first")
        # The same vault-tenant reads trust makes; the drill always uses the vault tenant.
        rg = f"rg-{prefix}-vault"
        live = {identity: self.az("identity", "show", "--name", "id-sf-" + identity, "--resource-group", rg,
                                  "--subscription", vault).get("clientId") for identity in ENV}
        require(live == recorded, f"Live vault-tenant client IDs differ from config/targets/{home}.json; run sf-bootstrap.sh trust first")
        refs = variables.get("workflow_refs", {}).get("ops", {})
        entry = {"subscription_resource_id": f"/subscriptions/{vault}", "resource_group_name": f"rg-{prefix}-drill",
                 "location": location, "rg_managed_by": "trust", "status": "active", "is_drill": True, "tenant": tenant,
                 "client_ids": {"vault": dict(live), "target": {identity: live[identity] for identity in ENV if identity != "mint"}},
                 "role_home_target": home,
                 "plan_inputs": {"vault": {"client_id": live["plan"]}, "target": {"target_client_id": live["plan"]}},
                 "ops_workflow_refs": refs}
        sha = None
        if refs:
            tags = self.live_target_tags(entry) or {}
            if re.fullmatch(r"[a-f0-9]{40}", tags.get("sf-approved-sha", "")):
                sha = tags["sf-approved-sha"]
            else:
                progress(f"Target {name} has no live sf-approved-sha; callers cannot be staged")
        if not self.a.apply:
            progress(f"DRY-RUN: write {path} (drill target; config only, no trust or Terraform change)")
            if sha:
                progress(f"DRY-RUN: stage the four ops caller entries for {name} at live sf-approved-sha {sha}")
            return
        self.save(path, entry)
        if sha:
            self.ops_callers(name, refs, False)

    def ops_callers(self, target, refs, removing, *, prepared=False, releases=None):
        # Stage a reviewable local change. Never overwrite other targets' current
        # approved refs with stale local copies, and never push callers to main.
        variables = self.load("config/instance.tfvars.json", {})
        try:
            self.validate_source_refs({**variables.get("workflow_refs", {}), "ops": refs})
        except Refusal as exc:
            raise Refusal(f"Caller entry target-{target}: {exc}") from exc
        # Load the shared grammar by path, as for tool(); register dataclass metadata.
        spec = importlib.util.spec_from_file_location("sf_ops_callers", HERE.parent / "tools/sfwf/callers.py")
        callers = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = callers
        spec.loader.exec_module(callers)
        source = self.source_repo()
        if not removing and not prepared:
            refs = self.ops_caller_refs(target, refs, variables)
            if refs is None:
                return
        # Validate every reference before staging any file.
        versions = {}
        if not removing:
            for caller in callers.CALLERS:
                workflow = caller.removesuffix(".yml")
                ref = refs[workflow]
                require(ref.startswith(source + "/.github/workflows/" + caller + "@"),
                        f"{caller} entry target-{target}: caller source must be {source}")
                sha = ref.rsplit("@", 1)[1]
                try:
                    release = releases[(source, sha)] if prepared else self.release_for_sha(source, sha)
                except Refusal as exc:
                    raise Refusal(f"{caller} entry target-{target}: {exc}") from exc
                require(isinstance(release, str) and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", release),
                        f"{caller} entry target-{target}: release must be vX.Y.Z")
                versions[caller] = release
        tree = self.gh(f"repos/{self.repo()}/git/trees/main?recursive=1")
        require(not tree.get("truncated"), "Caller inventory is truncated")
        paths = {entry["path"] for entry in tree["tree"]}
        staged = {}
        for caller in callers.CALLERS:
            workflow = caller.removesuffix(".yml")
            path = f".github/workflows/{caller}"
            header = callers.header(caller)
            text = (base64.b64decode(self.gh(f"repos/{self.repo()}/contents/{path}?ref=main")["content"]).decode("ascii")
                    if path in paths else header)
            restaged = False
            if not text.startswith(header):
                lines = text.splitlines(keepends=True)
                first = next((i for i, line in enumerate(lines) if line.startswith("  target-")), len(lines))
                text = header + "".join(lines[first:])
                restaged = True
                progress(f"{caller} header restaged for CODEOWNER review")
            def parse(value):
                try:
                    return callers.parse(value, caller, source=source)
                except ValueError as exc:
                    entries = ", ".join(line.strip().removesuffix(":") for line in value.splitlines()
                                        if line.startswith("  target-")) or "target-" + target
                    raise Refusal(f"{caller} entry {entries}: {exc}") from exc
            entries = parse(text) if text != header else []
            current = next((entry for entry in entries if entry.target == target), None)
            if current and not removing:
                existing_ref = current.uses
                progress(f"Preserving existing {target}/{workflow} caller {existing_ref} for reviewed deployment handoff")
                if restaged:
                    staged[path] = text
                continue
            if removing:
                if not current:
                    if restaged and entries:
                        staged[path] = text
                    continue
                require(len(entries) > 1, "Review deletion of the final caller file manually")
                lines = text.splitlines(keepends=True)
                del lines[current.start:current.end]
                text = "".join(lines)
            else:
                text += ops_stanza(caller, target, refs[workflow], versions[caller])
            result = parse(text)
            require((all(entry.target != target for entry in result) if removing else
                     next((entry.uses for entry in result if entry.target == target), None) == refs[workflow]),
                    f"{caller} entry target-{target}: staged caller readback mismatch")
            staged[path] = text
        for path, text in staged.items():
            self.save(path, text, plain=True)
        progress("Static caller changes staged in the private instance directory; submit them for CODEOWNER review.")

    def vault_info(self, side=None):
        value = self.config if side is None else self.load("migration.json", {}).get(side, {})
        for key in ("subscription", "key_vault_id", "key_vault_name"):
            require(value.get(key), f"Missing {side or 'bootstrap'} {key}")
        self.validate_vault(value)
        self.operator(value["subscription"])
        return value

    @staticmethod
    def validate_vault(value):
        require(re.fullmatch(r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft.KeyVault/vaults/[^/]+", value["key_vault_id"]) and
                value["key_vault_id"].startswith(f"/subscriptions/{value['subscription']}/") and
                value["key_vault_id"].endswith("/vaults/" + value["key_vault_name"]), "Key Vault role scope must be the exact instance vault")

    def age_recipient(self, key):
        value = self.run("age-keygen", "-y", data=key, raw=True).decode().strip()
        # The same form as sfwf/envelope.py, the kit and the instance schema: a post-quantum recipient (age1pq1...) has
        # about 2,000 characters, and the host's age 1.1.1 cannot encrypt to it.
        require(re.fullmatch(r"age1[02-9ac-hj-np-z]{58}", value),
                "The backup key is not a classic X25519 age key; make one with `age-keygen -pq=false` (age before 1.4: `age-keygen`)")
        return value

    def age_generate(self):
        key = self.run("age-keygen", raw=True)
        # age 1.4 makes a post-quantum key by default. Releases before 1.3 do not know -pq, so ask only when it is needed.
        if self.run("age-keygen", "-y", data=key, raw=True).startswith(b"age1pq1"):
            key = self.run("age-keygen", "-pq=false", raw=True)
        return key

    def key_write(self, vault, key, fp, expected):
        result = self.az("keyvault", "secret", "set", "--vault-name", vault["key_vault_name"], "--name", "age-" + fp,
                         "--subscription", vault["subscription"], "--file", "/dev/stdin", "--encoding", "utf-8",
                         "--query", "{id:id, enabled:attributes.enabled}", data=key, change=True)
        if not self.a.apply:
            return None
        require(result.get("enabled") is True and result.get("id", "").startswith(f"https://{vault['key_vault_name']}.vault.azure.net/secrets/age-{fp}/"), "Missing enabled exact secret version URI")
        readback = self.az("keyvault", "secret", "show", "--id", result["id"], "--subscription", vault["subscription"])
        require(readback.get("attributes", {}).get("enabled") is True and
                self.age_recipient(readback["value"].encode()) == expected, "Key Vault secret readback/recipient mismatch")
        return result["id"]

    @staticmethod
    def adapter_args(option, command):
        args = shlex.split(command)
        require(args and shutil.which(args[0]), f"{option}: the program does not exist or is not executable; give its absolute path")
        return args

    def adapter(self, option, command, **options):
        """Run --escrow-cmd or --key-cmd. The adapter reports to the terminal itself; its stderr stays withheld."""
        args = self.adapter_args(option, command)
        try:
            with terminal_restored():
                return self.run(*args, raw=True, env=child_environment(adapter=True), **options)
        except Refusal as error:
            if self.interrupted:
                raise
            raise Refusal(f"The {option} command failed; if it wrote a reason, it is on the terminal above (its error output is withheld, it may contain secrets)") from error

    @staticmethod
    def pending_age_help(fingerprint):
        return (f"config/age-pending.json records an unfinished backup key, fingerprint {fingerprint}, that nothing uses yet. "
                "If the key was stored, run the same command again and add --key-cmd with a command that prints it. "
                "If it was not stored, or you are not sure, run age-key --discard-pending --apply, which removes that file, and then start again")

    def age_discard(self):
        """Give up an unfinished key. age_key publishes a key only after it is in age-keys.json, so check that, the
        instance configuration and the live variables: no backup can then have been encrypted to the key."""
        require(not (self.a.escrow_cmd or self.a.key_cmd or self.a.rotate), "--discard-pending takes no other age-key option")
        pending = self.load("config/age-pending.json", {})
        require(pending, "There is no unfinished backup key: config/age-pending.json does not exist")
        recipient, fingerprint = pending.get("recipient"), pending.get("fingerprint")
        variables = self.load("config/instance.tfvars.json", {})
        live = self.gh(f"repos/{self.repo()}/actions/variables?per_page=100")
        require(live.get("total_count", 0) < 100, "Variable inventory needs pagination")
        require(pending.get("status") == "escrow" and recipient and fingerprint == digest(recipient.encode())
                and fingerprint not in self.load("config/age-keys.json", {})
                and fingerprint != variables.get("age_fingerprint") and recipient != variables.get("age_recipient")
                and not any(v.get("value") in (recipient, fingerprint) for v in live.get("variables", [])),
                "This backup key is already recorded or published, so it must not be discarded; run the age-key command again to finish")
        progress(("Discarding" if self.a.apply else "DRY-RUN: would discard") + " the unfinished backup key, fingerprint " + fingerprint)
        if pending.get("custody") == "vault":
            progress("NOTICE Key Vault may hold an unused secret age-" + fingerprint)
        if self.a.apply:
            (self.home / "config/age-pending.json").unlink()

    def age_key(self):
        if self.a.discard_pending:
            self.age_discard()
            return
        custody = self.a.custody or self.load("config/instance.tfvars.json", {}).get("custody", "operator")
        require(self.a.escrow_cmd, "--escrow-cmd required: private keys must never be printed")
        # Before a key exists: a mistyped path must not leave an unfinished key behind.
        self.adapter_args("--escrow-cmd", self.a.escrow_cmd)
        if self.a.key_cmd:
            self.adapter_args("--key-cmd", self.a.key_cmd)
        variables = self.load("config/instance.tfvars.json", {})
        pending = self.load("config/age-pending.json", {})
        keys = self.load("config/age-keys.json", {})
        if (pending and pending.get("status") == "escrow" and pending.get("operation") and
                keys.get(pending["fingerprint"], {}).get("operation") == pending["operation"]):
            variables.update(age_recipient=pending["recipient"], age_fingerprint=pending["fingerprint"], custody=pending["custody"])
            pending["status"] = "publish"
            if self.a.apply:
                self.save("config/instance.tfvars.json", variables)
                self.save("config/age-pending.json", pending)
        resuming = pending and pending.get("status") == "escrow"
        if pending and pending.get("status") != "publish":
            require(self.a.key_cmd, "No new key was generated: " + self.pending_age_help(pending["fingerprint"]))
            custody = pending["custody"]
        if not resuming and (pending or (variables.get("age_recipient") and not self.a.rotate)):
            recipient = pending.get("recipient", variables.get("age_recipient"))
            fingerprint = digest(recipient.encode())
            require(keys.get(fingerprint, {}).get("recipient") == recipient and keys[fingerprint].get("enabled") is True,
                    "Existing age recipient has no enabled fingerprint inventory")
            self.publish_age(recipient, fingerprint, pending.get("rotate", False))
            return
        if custody == "vault" and (variables.get("vault_move") or {}).get("state") == "switched":
            # After the vault-move switch the restore identity reads only the destination vault; a key written to the
            # source vault through a stale bootstrap.json could never be restored. The destination may share the source's
            # subscription, so the vault itself must be the one the switch published (the receipt's destination).
            moved = self.load("config/receipts/vault-move.json", {}).get("destination") or {}
            require(str(self.config.get("subscription", "")).lower() == str(variables.get("vault_subscription_id", "")).lower()
                    and isinstance(moved.get("key_vault_id"), str)
                    and str(self.config.get("key_vault_id", "")).lower() == moved["key_vault_id"].lower(),
                    "bootstrap.json names a vault other than the switched destination vault; pull the merged sf/vault-switch branch first")
        vault = self.vault_info() if custody == "vault" else None
        if vault:
            self.grant(vault["key_vault_id"], "Key Vault Secrets Officer", vault["subscription"])
            if self.a.apply:
                # Verify data-plane propagation without exposing any key values.
                self.role_ready(lambda: self.az("keyvault", "secret", "list", "--vault-name", vault["key_vault_name"], "--subscription", vault["subscription"]))
        if not self.a.apply:
            progress("DRY-RUN: age-keygen in memory -> escrow stdin -> verify escrow-derived recipient; publish public recipient/fingerprint")
            if vault:
                self.az("keyvault", "secret", "set", "--vault-name", vault["key_vault_name"], "--name", "age-<fingerprint>", "--file", "/dev/stdin", change=True)
            return
        key = self.adapter("--key-cmd", self.a.key_cmd) if resuming else self.age_generate()
        recipient = self.age_recipient(key)
        fingerprint = digest(recipient.encode())
        require(not resuming or (pending["recipient"] == recipient and pending["fingerprint"] == fingerprint), "Recovered escrow key differs from pending fingerprint")
        rotate = pending.get("rotate", self.a.rotate)
        operation = pending.get("operation", uuid.uuid4().hex)
        self.save("config/age-pending.json", {"status": "escrow", "recipient": recipient, "fingerprint": fingerprint, "custody": custody, "rotate": rotate, "operation": operation})
        # The escrow adapter must store stdin and return ONLY the public recipient
        # after retrieving/deriving it. This provides readback without disclosure.
        try:
            returned = self.adapter("--escrow-cmd", self.a.escrow_cmd, data=key, change=True)
            require(returned.decode("ascii", "replace").strip() == recipient, "Escrow readback must return the stored key's public recipient")
        except Refusal as error:
            raise Refusal(f"{error}. {self.pending_age_help(fingerprint)}") from error
        uri = self.key_write(vault, key, fingerprint, recipient) if vault else None
        keys = self.load("config/age-keys.json", {})
        keys[fingerprint] = {"recipient": recipient, "version_uri": uri, "enabled": True, "operation": operation}
        self.save("config/age-keys.json", keys)
        variables.update(age_recipient=recipient, age_fingerprint=fingerprint, custody=custody)
        self.save("config/instance.tfvars.json", variables)
        self.save("config/age-pending.json", {"status": "publish", "recipient": recipient, "rotate": rotate})
        self.publish_age(recipient, fingerprint, rotate)

    def publish_age(self, recipient, fingerprint, rotate):
        for name, value in (("AGE_RECIPIENT", recipient), ("AGE_FINGERPRINT", fingerprint)):
            self.setting(f"repos/{self.repo()}/actions/variables/{name}", {"name": name, "value": value})
        if rotate:
            # One dispatch per active target (the trust-validation loop's rule: status active or absent).
            targets = self.load("config/instance.tfvars.json", {}).get("targets", {})
            active = sorted(key for key in targets
                            if self.load(f"config/targets/{key}.json", {}).get("status", "active") == "active")
            for target in active:
                self.gh(f"repos/{self.repo()}/actions/workflows/ph-rotate-age.yml/dispatches", "POST",
                        {"ref": "main", "inputs": {"target": target, "fingerprint": fingerprint}})
            if active:
                progress("NOTICE ph-rotate-age refuses until the instance configuration carrying this recipient is on main; dispatch it again after merging")
            else:
                progress("NOTICE no active targets: no ph-rotate-age dispatch")
        if self.a.apply:
            (self.home / "config/age-pending.json").unlink(missing_ok=True)
        progress("Public recipient: " + recipient + "; fingerprint: " + fingerprint)

    def http(self, method, url, token, body=None, headers=None, change=False, binary=False, status_only=False, response_headers=False):
        # curl receives BOTH authentication and request data via anonymous pipes.
        # No headers, signed URLs or response diagnostics are echoed to the user.
        import threading
        require(url.startswith("https://") and not any(c in url for c in '\r\n"'), "Invalid HTTPS endpoint")
        require(not any(c in token for c in '\r\n"'), "Invalid bearer token encoding")
        progress(f"{'APPLY' if change else 'READ'} HTTPS {method} " + url.split("?", 1)[0], flush=True)
        if change and not self.a.apply:
            return b"" if binary else {}
        settings = [f'url = "{url}"', f'request = "{method}"', f'header = "Authorization: Bearer {token}"']
        if ".blob.core.windows.net/" in url:
            from email.utils import formatdate
            headers = {"x-ms-date": formatdate(usegmt=True), **(headers or {})}
        for key, value in (headers or {}).items():
            require(not any(c in str(value) for c in '\r\n"'), "Invalid HTTP header")
            settings.append(f'header = "{key}: {value}"')
        descriptors = ()
        writer = None
        if body is not None:
            read_fd, write_fd = os.pipe()
            descriptors = (read_fd,)
            settings.append(f'data-binary = "@/dev/fd/{read_fd}"')
            def send():
                with os.fdopen(write_fd, "wb") as pipe:
                    try:
                        pipe.write(body)
                    except BrokenPipeError:
                        pass
            writer = threading.Thread(target=send, daemon=True)
            writer.start()
        try:
            flags = ["--silent", "--show-error", "--max-time", "120"]
            flags += ["--output", "/dev/null", "--write-out", "%{http_code}"] if status_only else ["--fail"]
            if response_headers:
                flags.append("--include")
            output = self.run("curl", "--disable", *flags, "--config", "/dev/stdin",
                              data=("\n".join(settings) + "\n").encode(), raw=True, pass_fds=descriptors)
        finally:
            for fd in descriptors:
                os.close(fd)
            if writer:
                writer.join(timeout=1)
        if status_only:
            return int(output)
        if response_headers:
            # Skip any interim HTTP responses before the final headers/body.
            require(output.startswith(b"HTTP/"), "Missing WORM service response headers")
            while output.startswith(b"HTTP/"):
                header, output = output.split(b"\r\n\r\n", 1)
                if not output.startswith(b"HTTP/"):
                    break
            require(header.splitlines()[0].split()[1] in (b"200", b"201"), "Unexpected WORM service response")
            return {k.decode().lower(): v.decode().strip() for k, v in
                    (line.split(b":", 1) for line in header.split(b"\r\n")[1:] if b":" in line)}, output
        return output if binary else (json.loads(output) if output.strip() else {})

    def ts(self, path, method="GET", body=None):
        return self.http(method, "https://api.tailscale.com/api/v2/" + path, self.token,
                         pack(body) if body is not None else None, {"Content-Type": "application/json"}, change=method != "GET")

    def revoke_token(self):
        if self.token and self.a.apply:
            # Access token IDs are non-secret; never put the full token in a URL.
            found = re.fullmatch(r"tskey-api-([A-Za-z0-9]+)-[A-Za-z0-9]+", self.token)
            require(found, "Cannot resolve API token ID for revocation")
            key_id = found[1]
            self.ts(f"tailnet/-/keys/{key_id}", "DELETE")
            status = self.http("GET", "https://api.tailscale.com/api/v2/tailnet/-/keys", self.token, status_only=True)
            require(status == 401, "API token revocation must read back as HTTP 401")
            self.token = None

    def tailscale(self):
        if self.a.print_subject:
            self.print_subject()
            return
        receipt, _ = self.federation()
        require(self.a.token_stdin, "tailscale requires --token-stdin")
        if not self.a.apply:
            progress("DRY-RUN: read short-lived API token from stdin; GET settings/DNS; create/read exact federations; revoke/read token")
            return
        self.token = sys.stdin.read().strip()
        require(re.fullmatch(r"tskey-api-[A-Za-z0-9]+-[A-Za-z0-9]+", self.token), "Expected short-lived Tailscale API access token")
        for _, key, claim in tailscale_claims(receipt):
            # https://tailscale.com/api, createKey: a description has at most 50 letters, digits, hyphens and spaces.
            name = "sf-" + claim["environment"] + "-" + key
            require(re.fullmatch(r"[A-Za-z0-9-]{1,50}", name), f"Tailscale does not allow the name {name}: use only letters, digits and hyphens, at most 50; "
                    f"rename the workflow_refs entry {key} and repeat oidc-probe (first-install.md, A6)")
        require(self.ts("tailnet/-/settings").get("httpsEnabled") is True, "HTTPS certificates must be enabled")
        require(self.ts("tailnet/-/dns/preferences").get("magicDNS") is True, "MagicDNS must be enabled")
        existing = [self.ts(f"tailnet/-/keys/{entry['id']}") for entry in self.ts("tailnet/-/keys").get("keys", [])]
        authorized = {"sf-" + claim["environment"] + "-" + key for _, key, claim in tailscale_claims(receipt)}
        for key in existing:
            description = key.get("description", "")
            if description.startswith(("sf-plan-", "sf-production-")) and description not in authorized:
                self.ts(f"tailnet/-/keys/{key['id']}", "DELETE")
                require(not any(k["id"] == key["id"] for k in self.ts("tailnet/-/keys").get("keys", [])), "Withdrawn federation deletion readback mismatch")
                variable = "TAILSCALE_" + re.sub(r"\W", "_", description).upper()
                variables_path = f"repos/{self.repo()}/actions/variables"
                inventory = self.gh(variables_path + "?per_page=100")
                require(inventory.get("total_count", 0) < 100, "Variable inventory needs pagination")
                if any(v["name"] == variable for v in inventory.get("variables", [])):
                    self.gh(f"{variables_path}/{variable}", "DELETE")
                require(not any(v["name"] == variable for v in self.gh(variables_path + "?per_page=100").get("variables", [])), "Withdrawn federation variable deletion readback mismatch")
        result = {}
        for identity, key, claim in tailscale_claims(receipt):
            description = "sf-" + claim["environment"] + "-" + key
            body = {"keyType": "federated", "description": description, "issuer": ISSUER, "subject": claim["sub"],
                    "scopes": self.ts_scopes(identity), "customClaimRules": {"job_workflow_ref": claim["job_workflow_ref"]}}
            if identity != "plan":
                body["tags"] = ["tag:pc-deployer"]
            matches = [k for k in existing if k.get("description") == description]
            require(len(matches) <= 1, "Ambiguous federated identity")
            if matches and self.ts_differences(body, matches[0]):
                self.ts(f"tailnet/-/keys/{matches[0]['id']}", "DELETE")
                require(not any(k["id"] == matches[0]["id"] for k in self.ts("tailnet/-/keys").get("keys", [])), "Obsolete federation deletion readback mismatch")
                matches = []
            if not matches:
                # No policy write or tag ownership changes, even on API rejection.
                try:
                    created = self.ts("tailnet/-/keys", "POST", body)
                except Refusal:
                    raise Refusal(f"Tailscale did not create {description}: check that the policy file defines tag:pc-deployer and "
                                  "tag:pcpilot, and that the API access token belongs to an admin of the tailnet") from None
                key_id = created["id"]
            else:
                key_id = matches[0]["id"]
            readback = self.ts(f"tailnet/-/keys/{key_id}")
            differences = self.ts_differences(body, readback) + ([] if readback.get("audience") else ["audience"])
            require(not differences, f"Tailscale federation readback mismatch in {description}: {', '.join(differences)}; use --print-subject fallback")
            result[description] = {"client_id": key_id, "audience": readback["audience"], **claim}
        remaining = [self.ts(f"tailnet/-/keys/{entry['id']}") for entry in self.ts("tailnet/-/keys").get("keys", [])]
        managed = [k for k in remaining if k.get("description", "").startswith(("sf-plan-", "sf-production-"))]
        require({k["id"] for k in managed} == {v["client_id"] for v in result.values()}, "Managed Tailscale federation inventory readback mismatch")
        self.save("config/tailnet/federation.json", result)
        for name, value in result.items():
            variable = "TAILSCALE_" + re.sub(r"\W", "_", name).upper()
            self.setting(f"repos/{self.repo()}/actions/variables/{variable}", {"name": variable, "value": json.dumps(value)})

    def rulesets(self):
        require(not (self.a.check and self.a.apply), "Choose --check or --apply")
        repo = self.repo()
        source = self.source_repo()
        org = self.cfg("org")
        owner, source_name = source.split("/")
        sha = self.cfg("release_sha")
        team = getattr(self.a, "release_team", None) or self.config.get("release_team")
        require(team is None or isinstance(team, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", team),
                "Invalid release team slug")
        external = self.a.external_source or self.config.get("external_source") is True
        if external:
            # Someone else's public source: its owner protects it, and this instance pins full commit SHAs. The merge
            # mode stays operator-only, because a required workflow has to come from the instance's own organization.
            require(team is None, "--external-source manages no source-side rulesets, so it takes no release team")
            require(not set((self.load("config/receipts/rulesets.json", {}) or {}).get("rulesets", {})) - {"instance-repo"},
                    "This instance already manages source-side rulesets; --external-source would drop them from its receipt")
        elif source != gate.SOURCE:
            progress(f"NOTICE the merge gate accepts only {gate.SOURCE}: with {source} as its source it refuses every pull request "
                     "of the instance, and nobody can bypass it; use --external-source")
        require(self.a.solo_operator is None or not self.a.check, "--check verifies the recorded choice; leave out --solo-operator")
        solo = self.config.get("solo_operator") is True if self.a.solo_operator is None else self.a.solo_operator
        if solo:
            require(external, "--solo-operator needs --external-source: the organization merge gate asks for a CODEOWNER approval, "
                              "which the author of a pull request cannot give")
            require(self.only_operator_reviews(), "--solo-operator needs the operator as the only recorded reviewer: run init --reviewer first, "
                                                  "or rulesets --no-solo-operator --apply if a second person reviews now")
        elif self.only_operator_reviews():
            progress("NOTICE nobody can approve the operator's own pull requests: add a reviewer with init --reviewer, or see rulesets --solo-operator")
        require(re.fullmatch(r"[a-f0-9]{40}", sha) and sha != "0" * 40, "Rulesets require a full non-placeholder release SHA")
        tags = self.gh(f"repos/{source}/tags?per_page=100")
        require(any(t["commit"]["sha"] == sha and re.fullmatch(r"v\d+\.\d+\.\d+", t["name"]) for t in tags), "Gate SHA must be a tagged release")
        self.gh(f"repos/{source}/contents/.github/workflows/sf-merge-gate.yml?ref={sha}")
        source_id = self.gh(f"repos/{source}")["id"]
        require(type(source_id) is int and source_id > 0, "Source repository ID is unresolved")
        solo_id = None
        if solo:
            # https://docs.github.com/en/rest/users/users#get-a-user
            solo_id = self.gh(f"users/{self.cfg('operator_login')}").get("id")
            require(gate.positive(solo_id), "Operator account ID is unresolved")
        if external and not self.a.check and self.a.solo_operator is None:
            # One record alone never turns the bypass on or off, whoever changed it.
            require((self.load("config/receipts/rulesets.json", {}) or {}).get("solo_operator") == solo_id,
                    "bootstrap.json and config/receipts/rulesets.json record different solo operator choices: "
                    "find out why, then add --solo-operator or --no-solo-operator")
        if solo:
            progress(f"SOLO OPERATOR: {self.cfg('operator_login')} can merge pull requests in {repo} without an approval; nobody else can")
        targets = (("public-repo", f"repos/{source}/rulesets"),
                   ("org-merge-gate", f"orgs/{org}/rulesets"),
                   ("instance-repo", f"repos/{repo}/rulesets"),
                   ("org-release-notes-gate", f"orgs/{owner}/rulesets"),
                   ("public-release-tags", f"repos/{source}/rulesets"))
        require({stem for stem, _ in targets} == gate.RULESET_STEMS, "Managed ruleset stems differ from gate contract")
        if external:
            progress("EXTERNAL SOURCE: only instance-repo is managed; " + source + " is protected by its own owner")
            targets = tuple(entry for entry in targets if entry[0] == "instance-repo")
        unmanaged = sorted(p.name for p in (HERE.parent / "rulesets").glob("*.json")
                           if not p.name.endswith(".pin.json") and p.stem not in gate.RULESET_STEMS)
        if unmanaged:
            progress("NOT APPLIED by rulesets (operator applies by hand, see rulesets/README.md): " + ", ".join(unmanaged))
        # The merge mode and the merge gate trust the IDs in the receipt, so a recreated ruleset is no match. No receipt
        # yet means nothing to compare; an unreadable one matches nothing.
        recorded = receipt = None
        if self.a.check:
            try:
                receipt = self.load("config/receipts/rulesets.json")
                recorded = None if receipt is None else gate.load_receipt(receipt).get("rulesets", {})
            except (Refusal, ValueError):  # load() refuses a file that is not JSON
                recorded = {}
            if recorded is None:
                progress("NOTICE no rulesets receipt: live ruleset IDs are not compared; rulesets --apply writes it")
        planned, statuses = [], []
        # Resolve every body and read every existing object before the first write.
        for template, endpoint in targets:
            if template == "public-release-tags" and team is None:
                if self.a.check:
                    statuses.append((template, "skipped"))
                else:
                    progress("SKIPPED public-release-tags: no release team configured (pass --release-team SLUG once the dedicated release team exists; see rulesets/README.md)")
                continue
            body = self.ruleset_body(template, source_id, sha, team, solo_id)
            if template == "org-release-notes-gate":
                workflow = body["rules"][0]["parameters"]["workflows"][0]
                pin = json.loads((HERE.parent / "rulesets/org-release-notes-gate.pin.json").read_text())
                require(isinstance(pin, dict) and pin.get("path") == workflow["path"] and
                        gate.valid_sha(pin.get("blob_sha")), "release-notes workflow pin is unresolved")
                path = pin["path"]
                # Newest-first path-filtered commits and Git blob identity:
                # https://docs.github.com/en/rest/commits/commits#list-commits
                # https://docs.github.com/en/rest/repos/contents#get-repository-content
                commits = self.gh(f"repos/{source}/commits?sha=main&path={path}&per_page=1")
                commit = commits[0].get("sha") if isinstance(commits, list) and commits and isinstance(commits[0], dict) else None
                require(gate.valid_sha(commit), "release-notes workflow commit is unresolved")
                require(self.gh(f"repos/{source}/contents/{path}?ref={commit}").get("sha") == pin["blob_sha"],
                        "release-notes workflow at main differs from the reviewed pin")
                # https://docs.github.com/en/rest/commits/commits#compare-two-commits
                require(self.gh(f"repos/{source}/compare/{commit}...{sha}").get("status") in ("ahead", "identical"),
                        "release-notes workflow changed after the release tag; cut a new release")
                workflow.update(repository_id=source_id, sha=commit)
                body["conditions"]["repository_name"].update(include=[source_name], exclude=[])
            # List and full-object GET contracts; repository lists exclude inherited rulesets:
            # https://docs.github.com/en/rest/orgs/rules
            # https://docs.github.com/en/rest/repos/rules
            try:
                current = self.gh(endpoint + "?per_page=100" + ("&includes_parents=false" if endpoint.startswith("repos/") else ""))
                require(len(current) < 100, f"Ruleset listing needs pagination: {endpoint}")
                matches = [r for r in current if r["name"] == body["name"]]
                require(len(matches) <= 1, "Duplicate managed ruleset name")
                rule_id = matches[0]["id"] if matches else None
                existing = self.gh(f"{endpoint}/{rule_id}") if matches else None
            except Refusal as error:
                if not self.a.check:
                    raise
                progress(f"NOTICE {template} is unreadable: {error}")
                statuses.append((template, "unreadable"))
                continue
            if template in ("org-merge-gate", "org-release-notes-gate"):
                selector = body["conditions"]["repository_name"]
                if existing:
                    previous = existing["conditions"]["repository_name"]
                    selector["include"] = sorted(set(previous["include"]) | set(selector["include"]))
                    selector["exclude"] = list(previous.get("exclude", []))
                if template == "org-merge-gate":
                    selector["exclude"] = sorted(set(selector["exclude"]) | {source_name})
                    old = existing["rules"][0]["parameters"]["workflows"][0]["sha"] if existing else sha
                    if old != sha:
                        require(gate.valid_sha(old), "Existing gate pin invalid")
                        progress(f"NOTICE org-merge-gate re-pinned from {old} to {sha}")
                else:
                    require(source_name not in selector["exclude"], "release-notes source repository is excluded")
            if self.a.check:
                status = "drift" if existing is None else ("disabled" if existing.get("enforcement") != "active" else
                                                          "drift" if not subset(body, existing) else
                                                          "match" if recorded is None or recorded.get(template) == rule_id else "receipt-id-mismatch")
                statuses.append((template, status))
            planned.append((template, endpoint, body, existing, rule_id))
        if self.a.check:
            # Both records must hold the same choice. An unreadable receipt holds none.
            choice = receipt.get("solo_operator") if isinstance(receipt, dict) else None
            if choice is not None or solo:
                statuses.append(("solo-operator", "match" if choice == solo_id else "drift"))
            for template, status in statuses:
                progress(f"{template}: {status}")
            advice = ""
            if ("public-release-tags", "skipped") in statuses:
                advice += "; pass --release-team SLUG to check public-release-tags"
            if any(status == "receipt-id-mismatch" for _, status in statuses):
                advice += "; rerun rulesets --apply to record the live ruleset IDs, then init --apply to publish them"
            require(all(status == "match" for _, status in statuses), "Rulesets check did not match " + ("the instance payload" if external else "all five payloads") + advice)
            return
        if self.a.apply and not solo and self.config.pop("solo_operator", None) is not None:
            # Before the ruleset write: a rerun after an interruption must never add the bypass again.
            self.save("bootstrap.json", self.config)
        applied = {}
        for template, endpoint, body, existing, rule_id in planned:
            if existing is None or not subset(body, existing):
                result = self.gh(f"{endpoint}/{rule_id}" if existing else endpoint,
                                 "PUT" if existing else "POST", body)
                if existing is None:
                    rule_id = result.get("id")
            if self.a.apply:
                require(type(rule_id) is int and rule_id > 0, "Full ruleset readback mismatch: ruleset ID is unresolved")
                readback = self.gh(f"{endpoint}/{rule_id}")
                require(type(readback.get("id")) is int and readback["id"] == rule_id and subset(body, readback),
                        "Full ruleset readback mismatch")
                applied[template] = readback["id"]
        if self.a.apply:
            receipt = gate.load_receipt({"gate_sha": sha, "source_repository_id": source_id, "rulesets": applied,
                                         **({"solo_operator": solo_id} if solo else {})})
            self.save("config/receipts/rulesets.json", receipt)
            if team is not None:
                self.config["release_team"] = team
                self.save("bootstrap.json", self.config)
            if external and self.config.get("external_source") is not True:
                self.config["external_source"] = True
                self.save("bootstrap.json", self.config)
            if solo and self.config.get("solo_operator") is not True:
                self.config["solo_operator"] = True
                self.save("bootstrap.json", self.config)
            self.refresh_clearance(receipt)

    @staticmethod
    def event_rules(policy, path):
        """Return the allowed events of each active event rule that covers the workflow path."""
        import fnmatch
        target = (policy.get("conditions") or {}).get("workflow_path") or {}
        # No condition or an empty include means every workflow. In fnmatch "*" also matches "/".
        include, exclude = target.get("include") or ["~ALL"], target.get("exclude") or []
        if policy["enforcement"] != "active" or any(fnmatch.fnmatchcase(path, p) for p in exclude) or not any(
                p == "~ALL" or fnmatch.fnmatchcase(path, p) for p in include):
            return []
        return [set(rule["parameters"]["allowed_events"]) for rule in policy.get("rules", [])
                if rule["type"] == "restrict_action_events"]

    def policy_details(self, source, entry):
        """Return a listed policy with its conditions and rules, which the listing documents as optional."""
        if "conditions" in entry and "rules" in entry:
            return entry
        # https://docs.github.com/en/rest/actions/policies#get-an-organization-actions-policy
        owner = {"Repository": "repos/" + source, "Organization": "orgs/" + str(entry["source"])}.get(entry["source_type"])
        require(owner and re.fullmatch(r"[A-Za-z0-9._/-]+", owner), "Actions policy details are not readable at this level")
        return self.gh(f"{owner}/actions/policies/{entry['id']}")

    def actions_policies(self):
        require(not (self.a.check and self.a.apply), "Choose --check or --apply")
        require(self.config.get("external_source") is not True,
                "The source repository's owner manages its Actions policy; this instance does not")
        source = self.source_repo()
        # The scope is one repository, so no payload holds an ID:
        # https://docs.github.com/en/rest/actions/policies#list-repository-actions-policies
        endpoint = f"repos/{source}/actions/policies"
        payloads = [json.loads(p.read_text()) for p in sorted((HERE.parent / "actions-policies").glob("*.json"))]
        require(payloads, "No committed Actions policy payload")
        planned, lines, healthy, changed = [], [], True, {}
        # Resolve every payload before the first write.
        for body in payloads:
            wanted = {key: value for key, value in body.items() if key != "name"}
            paths = body["conditions"]["workflow_path"]["include"]
            events = {e for rule in body["rules"] for e in rule["parameters"]["allowed_events"]}
            policy_id = existing = None
            try:
                # The listing includes inherited policies.
                listed = self.gh(endpoint + "?per_page=100")["policies"]
                require(len(listed) < 100, "Actions policy listing needs pagination")
                named = [p for p in listed if p["name"] == body["name"] and p["source_type"] == "Repository"]
                require(len(named) <= 1, "Duplicate managed Actions policy name")
                if named:
                    policy_id = named[0]["id"]
                    existing = self.gh(f"{endpoint}/{policy_id}")
            except Refusal:
                if not self.a.check:
                    raise
                lines.append(f"{body['name']}: unreadable")
                healthy = False
                continue
            others = []
            for p in listed:
                # A policy that is not active neither allows nor blocks anything.
                if p in named or p["enforcement"] != "active":
                    continue
                try:
                    others.append(self.policy_details(source, p))
                except Refusal:
                    progress(f"NOTICE {body['name']}: the active policy {p['name']!r} ({p['source_type']}) is not readable with this login; "
                             "ask an owner at that level whether it allows the event")
                    healthy = False
            matching = existing
            if existing is not None:
                status = "match" if subset(body, existing) else "drift"
            elif matching := next((p for p in others if subset(wanted, p)), None):
                status = "match"
                progress(f"NOTICE {body['name']}: an equivalent active policy with another name is already in place")
            else:
                # A wider policy that also lets the event through is left alone; apply adds the narrow one beside it.
                wider = any(all(any(events <= allowed for allowed in self.event_rules(p, path)) for path in paths) for p in others)
                status = "drift" if wider else "missing"
            lines.append(f"{body['name']}: {status}")
            healthy = healthy and status == "match"
            changed.update({path: (matching or {}).get("updated_at") for path in paths})
            # Policies layer, so another one that omits the event still stops the workflow:
            # https://docs.github.com/en/actions/how-tos/administer/control-workflow-execution
            for p in others:
                if any(not events <= allowed for path in paths for allowed in self.event_rules(p, path)):
                    progress(f"NOTICE {body['name']}: blocked by the active policy {p['name']!r} ({p['source_type']}), which omits the event")
                    healthy = False
            if status != "match":
                planned.append((body, policy_id))
        if self.a.check:
            for path in (path for body in payloads for path in body["conditions"]["workflow_path"]["include"]):
                line, started = self.workflow_startup(source, path, changed.get(path))
                lines.append(line)
                healthy = healthy and started
            for line in lines:
                progress(line)
            require(healthy, "Actions policies check failed: every policy must match, no other policy may block the event, "
                             "and the newest run must have started under the current policy")
            return
        for body, policy_id in planned:
            # https://docs.github.com/en/rest/actions/policies#create-a-repository-actions-policy
            # https://docs.github.com/en/rest/actions/policies#update-a-repository-actions-policy
            result = self.gh(f"{endpoint}/{policy_id}" if policy_id else endpoint, "PUT" if policy_id else "POST", body)
            if self.a.apply:
                policy_id = policy_id or result.get("id")
                require(type(policy_id) is int and policy_id > 0, "Actions policy readback mismatch: policy ID is unresolved")
                require(subset(body, self.gh(f"{endpoint}/{policy_id}")), "Actions policy readback mismatch")

    def workflow_startup(self, source, path, since=None):
        """Report whether the newest completed run started: GitHub shows a blocked event only as startup_failure.

        A run from before since, the last change of the policy, proves nothing about that policy.
        """
        from datetime import datetime
        name = path.rsplit("/", 1)[1]
        label = name.rsplit(".", 1)[0] + " startup: "
        try:
            # Newest first: https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-workflow
            runs = self.gh(f"repos/{source}/actions/workflows/{name}/runs?per_page=20")["workflow_runs"]
        except Refusal:
            return label + "unreadable", False
        run = next((r for r in runs if r["status"] == "completed"), None)
        if run is None:
            return label + "no completed run", False
        stamp = lambda text: datetime.fromisoformat(text.replace("Z", "+00:00"))
        if since and stamp(run["created_at"]) < stamp(since):
            return f"{label}no run since the policy changed ({run['html_url']})", False
        started = run["conclusion"] != "startup_failure"
        return f"{label}{'ok' if started else 'startup_failure'} ({run['html_url']})", started

    def blob_token(self, subscription):
        return self.az("account", "get-access-token", "--subscription", subscription,
                       "--resource", "https://storage.azure.com/")["accessToken"]

    def blob(self, account, container, name, token, data=None, metadata=None, version=None):
        from urllib.parse import quote
        require(re.fullmatch(r"[a-z0-9]{3,24}", account), "Invalid storage account")
        url = f"https://{account}.blob.core.windows.net/{container}/" + quote(name, safe="/")
        if version:
            url += "?versionid=" + quote(version, safe="")
        headers = {"x-ms-version": "2025-01-05"}
        if data is not None:
            headers.update({"x-ms-blob-type": "BlockBlob", "If-None-Match": "*"})
            for key, val in (metadata or {}).items():
                headers["x-ms-meta-" + key] = val
        return self.http("GET" if data is None else "PUT", url, token, data, headers,
                         change=data is not None, binary=True)

    def restore_assist(self):
        require(self.cfg("ephemeral_recipient").startswith("age1"), "Ephemeral recipient required")
        require(self.a.key_cmd, "--key-cmd required: key must arrive through an in-memory pipe")
        source = self.cfg("blob")
        destination = self.cfg("staging_blob")
        staging_account = self.cfg("staging_account")
        require(staging_account != self.cfg("backup_account"), "Restore staging must use the separate staging account outside backup WORM")
        require(source.startswith("backups/") and destination.startswith("restore/"), "Expected backup and unique restore staging prefixes")
        if self.a.version:
            # `az storage blob show` cannot read a version, but a listing gives the metadata of each one.
            listed = self.az("storage", "blob", "list", "--account-name", self.cfg("backup_account"), "--container-name", "backups", "--prefix", source,
                             "--include", "mv", "--num-results", "*", "--auth-mode", "login", "--subscription", self.cfg("subscription"))
            found = [item for item in listed if item.get("name") == source and item.get("versionId") == self.a.version]
            require(len(found) == 1, "The backup version does not exist: check --blob and --version")
        else:
            found = [self.az("storage", "blob", "show", "--account-name", self.cfg("backup_account"), "--container-name", "backups", "--name", source,
                             "--auth-mode", "login", "--subscription", self.cfg("subscription"))]
        fp = found[0]["metadata"]["recipient_fp"]
        keys = self.load("config/age-keys.json", {})
        require(fp in keys and keys[fp].get("enabled") is True and digest(keys[fp]["recipient"].encode()) == fp,
                "Unknown/unreadable historical recipient fingerprint")
        if not self.a.apply:
            progress("DRY-RUN: ciphertext download | age decrypt with key pipe | age encrypt to ephemeral | restore-staging upload; verify ciphertext hash")
            return
        key = self.adapter("--key-cmd", self.a.key_cmd)
        require(self.age_recipient(key) == keys[fp]["recipient"], "Historical key recipient mismatch")
        token = self.blob_token(self.cfg("subscription"))
        encrypted = self.blob(self.cfg("backup_account"), "backups", source, token, version=self.a.version)
        # Decrypted archive goes directly from age to age via a kernel pipe. The
        # parent's Python heap never contains the plaintext archive.
        staged = self.reencrypt(encrypted, key, self.cfg("ephemeral_recipient"))
        self.blob(staging_account, "restore-staging", destination, token, staged,
                  {"source_recipient_fp": fp, "sha256": digest(staged)})
        require(digest(self.blob(staging_account, "restore-staging", destination, token)) == digest(staged), "Staged ciphertext hash mismatch")
        self.save("config/receipts/restore-assist.json", {"blob": source, "version": self.a.version, "staging_blob": destination,
                                                       "staging_account": staging_account, "staging_container": "restore-staging",
                                                       "sha256": digest(staged), "recipient_fp": fp})

    def reencrypt(self, ciphertext, key, recipient):
        import threading
        identity_read, identity_write = os.pipe()
        # age identities are small (< PIPE_BUF), so no temporary identity file.
        os.write(identity_write, key)
        os.close(identity_write)
        decrypt = subprocess.Popen(["age", "-d", "-i", f"/dev/fd/{identity_read}"], pass_fds=(identity_read,),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_environment(adapter=True))
        os.close(identity_read)
        encrypt = subprocess.Popen(["age", "-r", recipient], stdin=decrypt.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=child_environment(adapter=True))
        decrypt.stdout.close()
        def feed():
            try:
                decrypt.stdin.write(ciphertext)
            except BrokenPipeError:
                pass
            finally:
                decrypt.stdin.close()
        writer = threading.Thread(target=feed, daemon=True)
        writer.start()
        try:
            result, _ = encrypt.communicate(timeout=300)
            writer.join(timeout=1)
            require(decrypt.wait(timeout=10) == 0 and encrypt.returncode == 0, "age re-encryption failed")
            return result
        finally:
            for process in (decrypt, encrypt):
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def vault_move(self):
        migration = self.load("migration.json", {})
        phase = self.cfg("phase")
        # 6.15: the pause applies only to state and keys; prepare, barrier and backups run while workflows run.
        require(phase not in ("state", "keys") or migration.get("paused") is True, "Pause state-changing workflows and acquire migration lock first")
        receipt = self.load("config/receipts/vault-move.json", {"states": {}, "blobs": {}, "keys": {}})
        variables = self.load("config/instance.tfvars.json", {})
        src, dst = migration.get("source", {}), migration.get("destination", {})
        require(src and dst and src != dst, "Distinct migration endpoints required")
        for side in (src, dst):
            require(re.fullmatch(r"[a-z0-9]{1,17}", side.get("prefix", "")), "Migration endpoint requires its instance prefix for custom role names")
            for account, scope, container in (("state_account", "state_scope", "tfstate"), ("backup_account", "backups_scope", "backups")):
                require(re.fullmatch(r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft.Storage/storageAccounts/[^/]+/blobServices/default/containers/[^/]+", side[scope]) and
                        side[scope].startswith(f"/subscriptions/{side['subscription']}/") and
                        side[scope].endswith(f"/storageAccounts/{side[account]}/blobServices/default/containers/{container}"), "Temporary data roles must use the exact storage container")
            self.validate_vault(side)
            self.operator(side["subscription"])
        require(migration.get("lock_id"), "An instance-wide migration lock receipt is required")
        self.storage_grant(src["state_scope"], "Storage Blob Data Contributor", src["subscription"])
        if self.a.apply:
            self.role_ready(lambda: self.az("storage", "blob", "list", "--account-name", src["state_account"],
                                      "--container-name", "tfstate", "--auth-mode", "login", "--subscription", src["subscription"]))
        # Confirm the remote lease is still held, not merely a caller boolean.
        lock = self.az("storage", "blob", "show", "--account-name", src["state_account"], "--container-name", "tfstate",
                       "--name", "migration.lock", "--auth-mode", "login", "--subscription", src["subscription"])
        require(lock.get("properties", {}).get("lease", {}).get("status") == "locked", "Remote migration lock is not held")
        self.az("storage", "blob", "lease", "renew", "--account-name", src["state_account"], "--container-name", "tfstate",
                "--blob-name", "migration.lock", "--lease-id", migration["lock_id"], "--auth-mode", "login", "--subscription", src["subscription"], change=True)
        if phase == "prepare":
            return self.prepare(migration, variables)
        if phase == "barrier":
            return self.barrier(migration, variables, receipt)
        if phase == "state":
            self.storage_grant(dst["state_scope"], "Storage Blob Data Contributor", dst["subscription"])
            if self.a.apply:
                self.role_ready(lambda: self.az("storage", "blob", "list", "--account-name", dst["state_account"], "--container-name", "tfstate",
                                                "--auth-mode", "login", "--subscription", dst["subscription"]))
            keys = set(src["backends"])
            require(keys == set(dst["backends"]) and {"trust", "tailnet"} <= keys and
                    any(k == "host" or k.startswith("host-") for k in keys) and
                    all(k in ("trust", "host", "tailnet") or re.fullmatch(r"host-[a-z][a-z0-9-]*", k) for k in keys),
                    "Migration must enumerate matching trust, every host and tailnet backend")
            targets = self.load("config/instance.tfvars.json", {}).get("targets", {})
            require(len(targets) <= 1 or {"host-" + t for t in targets} <= keys, "Enumerate a host backend for every registered target")
            for state_key in ["trust", *sorted(k for k in keys if k.startswith("host")), "tailnet"]:
                stack = "host" if state_key.startswith("host") else state_key
                self.tf_session = "migration-" + state_key
                old, new = src["backends"][state_key], dst["backends"][state_key]
                if not self.a.apply:
                    progress(f"DRY-RUN: {state_key}: inspect destination/source lineage, serial and inventory; migrate only matching source into empty destination and verify")
                    continue
                prior = receipt["states"].get(state_key)
                if prior:
                    require(prior["backend"] == new, "Migration destination changed from receipt")
                    summary = prior
                else:
                    self.backend(stack, old)
                    before_state = json.loads(self.tf(stack, "state", "pull"))
                    summary = {"lineage": before_state["lineage"], "serial": before_state["serial"],
                               "inventory_hash": digest(pack(before_state["resources"])), "backend": new, "status": "pending"}
                # Reconfigure without migration to inspect BEFORE force-copy.
                # An exact copy is safe to adopt; any other nonempty state is refused.
                self.backend(stack, new)
                right = json.loads(self.tf(stack, "state", "pull") or b"{}")
                if prior and prior.get("status") == "verified" and self.state_matches(prior, right):
                    # ph-vault-move switch refuses while a source state moved on after the verified copy; copy the
                    # later snapshot of the same lineage over this run's own verified copy, never anything else.
                    self.backend(stack, old)
                    left = json.loads(self.tf(stack, "state", "pull"))
                    if self.state_matches(prior, left):
                        self.backend(stack, new)
                    else:
                        require(left.get("lineage") == prior["lineage"] and isinstance(left.get("serial"), int)
                                and left["serial"] > prior["serial"],
                                "Source state lineage changed or serial went back since the verified copy; refusing migration")
                        # "replaces" lets a retry after a failed copy overwrite the same verified copy again.
                        summary = {"lineage": left["lineage"], "serial": left["serial"],
                                   "inventory_hash": digest(pack(left["resources"])), "backend": new, "status": "pending",
                                   "replaces": {k: prior[k] for k in ("lineage", "serial", "inventory_hash")}}
                        receipt["states"][state_key] = summary
                        self.save("config/receipts/vault-move.json", receipt)
                        progress(f"{state_key}: source serial {prior['serial']} -> {left['serial']} since the verified copy; copying again")
                        self.backend(stack, new, migrate=True)
                elif not self.state_matches(summary, right):
                    require(self.state_empty(right) or (isinstance(summary.get("replaces"), dict) and self.state_matches(summary["replaces"], right)),
                            "Destination state is nonempty and differs from source; refusing migration")
                    require(not prior or prior.get("status") == "pending", "Previously verified destination state is missing")
                    self.backend(stack, old)
                    left = json.loads(self.tf(stack, "state", "pull"))
                    require(self.state_matches(summary, left), "Source state changed since pending migration; workflows must stay paused")
                    receipt["states"][state_key] = summary
                    self.save("config/receipts/vault-move.json", receipt)
                    self.backend(stack, new, migrate=True)
                if self.a.apply:
                    right = json.loads(self.tf(stack, "state", "pull"))
                    require(self.state_matches(summary, right),
                            "Migrated state lineage/serial/inventory mismatch; workflows must stay paused")
                    receipt["states"][state_key] = {k: v for k, v in dict(summary, status="verified").items() if k != "replaces"}
                    self.save("config/receipts/vault-move.json", receipt)
        elif phase == "backups":
            if (variables.get("vault_move") or {}).get("state") == "switched" and not self.a.apply:
                return self.backups_switched_check(src, receipt)
            self.storage_grant(src["backups_scope"], "Storage Blob Data Reader", src["subscription"])
            self.storage_grant(dst["backups_scope"], dst["prefix"] + " SF Backup Migration Writer", dst["subscription"])
            for side in (src, dst):
                if self.a.apply:
                    self.role_ready(lambda side=side: self.az("storage", "blob", "list", "--account-name", side["backup_account"], "--container-name", "backups", "--auth-mode", "login", "--subscription", side["subscription"]))
            blobs = self.az("storage", "blob", "list", "--account-name", src["backup_account"], "--container-name", "backups", "--include", "vm", "--num-results", "*", "--auth-mode", "login", "--subscription", src["subscription"])
            if not self.a.apply:
                progress("DRY-RUN: copy every retained blob/version; compare both ciphertext hashes and destination WORM; preserve metadata and source")
                return
            selftest = {blob["name"] for blob in blobs if selftest_object(blob)}
            blobs = [blob for blob in blobs if not selftest_object(blob)]
            source_token, destination_token = self.blob_token(src["subscription"]), self.blob_token(dst["subscription"])
            destination_inventory = self.az("storage", "blob", "list", "--account-name", dst["backup_account"], "--container-name", "backups", "--num-results", "*", "--auth-mode", "login", "--subscription", dst["subscription"])
            existing_names = {blob["name"] for blob in destination_inventory}
            source_expiry = self.retention(src["backup_account"], source_token)
            mapping = self.load("config/migration/map.json", {"barrier_at": None, "entries": {}, "source_etags": {}})
            barrier_at = (receipt.get("barrier") or {}).get("barrier_at")
            mapping["barrier_at"] = barrier_at
            counts = {}
            for blob in blobs:
                counts[blob.get("name")] = counts.get(blob.get("name"), 0) + 1
            for blob in blobs:
                name, version = blob["name"], blob.get("versionId")
                require(counts[name] == 1, f"Ambiguous source versions for {name}")
                _, etag = self.server_time(blob)
                source_key = pack([name, version]).decode()
                if re.fullmatch(r"receipts/[a-z0-9][a-z0-9-]{0,30}/[A-Za-z0-9_.-]+", name):
                    # 6.14: receipts keep their name; an existing destination object must hash equal.
                    content = self.blob(src["backup_account"], "backups", name, source_token, version=version)
                    if name not in existing_names and source_key not in receipt["blobs"]:
                        self.blob(dst["backup_account"], "backups", name, destination_token, content, blob.get("metadata", {}))
                    copied = self.blob(dst["backup_account"], "backups", name, destination_token)
                    require(digest(content) == digest(copied), f"Receipt name collision: {name}")
                    receipt["blobs"][source_key] = {"name": name, "sha256": digest(copied)}
                    mapping["entries"][name], mapping["source_etags"][name] = name, etag
                    self.save("config/receipts/vault-move.json", receipt)
                    self.save("config/migration/map.json", mapping)
                    continue
                require(name.startswith("backups/"), f"Unexpected source object {name}")
                require(blob.get("metadata", {}).get("recipient_fp"), "Retained backup version is missing recipient_fp metadata")
                destination = "backups/migrated/" + digest(source_key.encode()) + ".age"
                # Delta copies re-verify existing receipts, never overwrite WORM.
                content = self.blob(src["backup_account"], "backups", name, source_token, version=version)
                copied_before = source_key in receipt["blobs"] or destination in existing_names
                if not copied_before:
                    self.blob(dst["backup_account"], "backups", destination, destination_token, content, blob.get("metadata", {}))
                copied = self.blob(dst["backup_account"], "backups", destination, destination_token)
                require(digest(content) == digest(copied), "Copied ciphertext hash mismatch")
                result = self.az("storage", "blob", "show", "--account-name", dst["backup_account"], "--container-name", "backups", "--name", destination, "--auth-mode", "login", "--subscription", dst["subscription"])
                require(result.get("metadata", {}) == blob.get("metadata", {}), "Copied metadata mismatch")
                # The CLI keeps the policy at the top level, and Azure returns the mode in lower case here.
                # https://learn.microsoft.com/en-us/rest/api/storageservices/get-blob-properties
                policy = result.get("immutabilityPolicy") or {}
                mode = str(policy.get("policyMode")).lower()
                require(mode in ("locked", "unlocked") and policy.get("expiryTime"), "Destination retention missing")
                from datetime import datetime, timedelta
                expiry = datetime.fromisoformat(policy["expiryTime"].replace("Z", "+00:00"))
                minimum = _utcnow() + (timedelta() if copied_before else timedelta(days=29))
                require((name, version) in source_expiry, f"Source retention missing for {name}: its policy could not be read; rerun backups")
                minimum = max(minimum, source_expiry[name, version])
                require(expiry >= minimum, "Destination retention is shorter than required WORM")
                end = self.load("config/instance.tfvars.json", {}).get("pilot_end_date")
                if end and datetime.fromisoformat(end.replace("Z", "+00:00")) <= _utcnow():
                    require(mode == "locked", "Destination WORM must be Locked after pilot end")
                receipt["blobs"][source_key] = {"name": destination, "sha256": digest(copied), "version": result.get("versionId"), "retention": policy}
                mapping["entries"][name], mapping["source_etags"][name] = destination, etag
                self.save("config/receipts/vault-move.json", receipt)
                self.save("config/migration/map.json", mapping)
            # 6.14 item 4: completeness against a fresh listing.
            again = self.az("storage", "blob", "list", "--account-name", src["backup_account"], "--container-name", "backups", "--include", "vm", "--num-results", "*", "--auth-mode", "login", "--subscription", src["subscription"])
            require(isinstance(again, list), "Source listing failed")
            selftest |= {blob["name"] for blob in again if selftest_object(blob)}
            again = [blob for blob in again if not selftest_object(blob)]
            post = []
            for blob in again:
                require(blob.get("name") in mapping["entries"], f"Source object {blob.get('name')} not copied; rerun backups")
                when, _ = self.server_time(blob)
                if barrier_at and when > self.iso(barrier_at):
                    post.append({"name": blob["name"], "server_time": when.isoformat()})
            receipt["backups"] = {"completed_at": _utcnow().isoformat(), "complete": True, "objects": len(again), "post_barrier": post,
                                  "selftest": sorted(selftest)}
            self.save("config/receipts/vault-move.json", receipt)
            for item in post:
                progress(f"POST-BARRIER {item['name']} {item['server_time']}")
            if post:
                for line in (*VAULT_RECOVERY, "dispatch ph-vault-move phase=switch target=" + next(iter(sorted(variables.get("targets", {}))), "<t>")):
                    progress(line)
        elif phase == "keys":
            require(self.load("config/instance.tfvars.json", {}).get("custody") == "vault", "Key migration requires vault custody")
            keys = self.load("config/age-keys.json", {})
            require(keys, "Missing historical fingerprint/version inventory")
            for fp in keys:
                self.grant(src["key_vault_id"] + "/secrets/age-" + fp, "Key Vault Secrets User", src["subscription"])
            self.grant(dst["key_vault_id"], "Key Vault Secrets Officer", dst["subscription"])
            if self.a.apply:
                inventory = self.role_ready(lambda: self.az("keyvault", "secret", "list", "--vault-name", dst["key_vault_name"], "--subscription", dst["subscription"]))
                require(all(s["name"] in {"age-" + fp for fp in keys} for s in inventory), "Destination vault must contain only this instance's age secrets")
            for fp, entry in keys.items():
                require(entry.get("version_uri") and entry.get("enabled") is True and digest(entry["recipient"].encode()) == fp,
                        "Unknown/unreadable historical key version")
                require(entry["version_uri"].startswith(f"https://{src['key_vault_name']}.vault.azure.net/secrets/age-{fp}/"),
                        "Historical key version is outside the scoped source secret")
                if not self.a.apply:
                    progress("DRY-RUN: exact source secret version -> memory -> enabled destination version stdin; verify derived recipient")
                    continue
                secret = self.role_ready(lambda: self.az("keyvault", "secret", "show", "--id", entry["version_uri"], "--subscription", src["subscription"]))
                require(secret.get("attributes", {}).get("enabled") is True and self.age_recipient(secret["value"].encode()) == entry["recipient"], "Historical key fingerprint/recipient mismatch")
                if fp in receipt["keys"]:
                    check = self.az("keyvault", "secret", "show", "--id", receipt["keys"][fp]["destination_version_uri"], "--subscription", dst["subscription"])
                    require(check.get("attributes", {}).get("enabled") is True and self.age_recipient(check["value"].encode()) == entry["recipient"], "Resumed migrated key mismatch")
                    continue
                uri = self.key_write(dst, secret["value"].encode(), fp, entry["recipient"])
                receipt["keys"][fp] = {"source_version_uri": entry["version_uri"], "destination_version_uri": uri, "recipient": entry["recipient"]}
                self.save("config/receipts/vault-move.json", receipt)
        if self.a.apply:
            receipt.update(destination=dst, lock_id=migration["lock_id"], last_phase=phase, source_authoritative=True)
            self.save("config/receipts/vault-move.json", receipt)

    # ---------------------------------------------------------------- vault move (ADR "Moving the vault")

    def callers_module(self):
        # Load the shared grammar by path, as for tool(); register dataclass metadata.
        spec = importlib.util.spec_from_file_location("sf_ops_callers", HERE.parent / "tools/sfwf/callers.py")
        callers = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = callers
        spec.loader.exec_module(callers)
        return callers

    def retention(self, account, token):
        """{(name, version): expiry} of every version in a backups container. `az storage blob list` cannot return it."""
        try:
            return {(name, version): expiry for name, version, _, expiry in tool("lock-backup-versions").inventory(
                lambda method, path, headers: self.http(method, f"https://{account}.blob.core.windows.net" + path, token,
                                                        headers={"x-ms-version": "2023-11-03", **headers}, response_headers=True))}
        except (ValueError, ET.ParseError) as exc:
            raise Refusal(f"Source retention missing: a version in {account} has no readable immutability policy; investigate before the copy") from exc

    @staticmethod
    def server_time(item):
        """max(creationTime, lastModified) and the ETag of a listed blob (server-side values only, never content)."""
        from datetime import datetime
        props = item.get("properties") if isinstance(item, dict) else None
        require(isinstance(props, dict), "Source listing lacks blob properties")
        times = [datetime.fromisoformat(props[key].replace("Z", "+00:00")) for key in ("creationTime", "lastModified")
                 if isinstance(props.get(key), str)]
        require(times and all(t.tzinfo for t in times) and isinstance(props.get("etag"), str) and props["etag"],
                "Source listing lacks server times or ETags")
        return max(times), props["etag"]

    @staticmethod
    def iso(value):
        from datetime import datetime
        require(isinstance(value, str), "Timestamp required")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(parsed.tzinfo is not None, "Timezone-aware timestamp required")
        return parsed

    def vault_block(self, variables, *states):
        block = variables.get("vault_move")
        require(isinstance(block, dict) and isinstance(block.get("destination"), dict),
                "config/instance.tfvars.json needs the vault_move block")
        require(block.get("state") in states, "vault_move.state must be " + " or ".join(states))
        return block

    def fence_valid(self, name, block):
        from sfwf import config as sfconfig
        manifest = self.load(f"config/receipts/vault-fence-{name}.json")
        return sfconfig.fence_manifest_valid(name, manifest, block["destination"].get("account")), manifest

    def vault_preconditions(self, migration, variables, *, fences=True):
        """6.13 step 1, shared by prepare, trust with backup_writers_enabled=false and every barrier invocation."""
        from datetime import datetime
        block = variables.get("vault_move") or {}
        source = self.source_repo()
        callers = self.callers_module()
        now = _utcnow()
        capable = {}

        def selector_capable(file, entry, sha):
            # https://docs.github.com/en/rest/repos/contents#get-repository-content (404 refuses as not capable)
            if sha not in capable:
                try:
                    self.gh(f"repos/{source}/contents/hosting/paperclip-hermes/tools/sfwf/vaultmove.py?ref={sha}")
                    capable[sha] = True
                except Refusal:
                    capable[sha] = False
            require(capable[sha], f"Barrier refused: {file} entry {entry} SHA {sha} is not selector-capable")

        tree = self.gh(f"repos/{self.repo()}/git/trees/main?recursive=1")
        require(isinstance(tree, dict) and not tree.get("truncated"), "Caller inventory is truncated")
        paths = {entry["path"] for entry in tree["tree"]}
        texts = {}
        for file in callers.CALLERS + VAULT_PLANE_CALLERS:
            path = f".github/workflows/{file}"
            if path in paths:
                texts[file] = base64.b64decode(self.gh(f"repos/{self.repo()}/contents/{path}?ref=main")["content"]).decode("ascii")
        text = texts.get("ph-backup-verify.yml")
        probe_ok = text is not None and text.startswith(callers.header("ph-backup-verify.yml"))
        entries = {}
        for file in callers.CALLERS:
            try:
                entries[file] = callers.parse(texts[file], file, source=source) if file in texts else []
            except ValueError:
                require(file != "ph-backup-verify.yml", "Barrier refused: ph-backup-verify caller on main lacks the delegation_probe input")
                raise Refusal(f"Barrier refused: {file} caller on main is malformed") from None
        require(probe_ok, "Barrier refused: ph-backup-verify caller on main lacks the delegation_probe input")
        pattern = re.compile(r"uses: (" + re.escape(source) + r"/\.github/workflows/(ph-[a-z-]+\.yml))@([0-9a-f]{40})")
        vault_refs = [m for m in pattern.finditer(texts.get("ph-vault-move.yml", "")) if m[2] == "ph-vault-move.yml"]
        require(len(vault_refs) == 1, "Barrier refused: ph-vault-move caller on main needs exactly one ph-vault-move.yml uses line")
        for file in VAULT_PLANE_CALLERS:
            for match in pattern.finditer(texts.get(file, "")):
                selector_capable(file, "main", match[3])
        for file in callers.CALLERS:
            for entry in entries[file]:
                selector_capable(file, entry.target, entry.uses.rsplit("@", 1)[1])
        active, absent, tags_by = [], [], {}
        for name in sorted(variables.get("targets", {})):
            require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name), "Invalid target name")
            if self.load(f"config/targets/{name}.json", {}).get("status", "active") == "decommissioned":
                continue
            active.append(name)
            tags = self.live_target_tags(variables["targets"][name])
            tags_by[name] = tags
            if tags is None:
                absent.append(name)  # no VM: writer-absent, no fence needed
                continue
            recovery = tags.get("sf-recovery-sha")
            if recovery:
                try:
                    deadline = datetime.fromisoformat(tags.get("sf-recovery-until", "").replace("Z", "+00:00"))
                    unexpired = deadline > now
                except (ValueError, TypeError):
                    unexpired = True
                if unexpired:
                    require(re.fullmatch(r"[a-f0-9]{40}", recovery), f"Barrier refused: handoff unresolved for {name}")
                    selector_capable("sf-recovery-sha", name, recovery)
            unresolved = bool(recovery)
            for file in callers.CALLERS:
                entry = next((e for e in entries[file] if e.target == name), None)
                unresolved |= entry is None or entry.uses.rsplit("@", 1)[1] != tags.get("sf-approved-sha")
            require(not unresolved, f"Barrier refused: handoff unresolved for {name}")
        if fences:
            dst = migration["destination"]
            fenced = [name for name in active if tags_by[name] is not None]
            manifests = {}
            for name in fenced:
                valid, manifests[name] = self.fence_valid(name, block)
                require(valid, f"Barrier refused: active target {name} has no fence receipt")
            if fenced:
                # A temporary destination reader, removed by the ledger cleanup.
                self.storage_grant(dst["backups_scope"], "Storage Blob Data Reader", dst["subscription"])
                if self.a.apply:
                    self.role_ready(lambda: self.az("storage", "blob", "list", "--account-name", dst["backup_account"], "--container-name", "backups",
                                                    "--num-results", "1", "--auth-mode", "login", "--subscription", dst["subscription"]))
            for name in fenced:
                manifest = manifests[name]
                try:
                    self.az("storage", "blob", "show", "--account-name", dst["backup_account"], "--container-name", "backups",
                            "--name", manifest["blob"], "--auth-mode", "login", "--subscription", dst["subscription"])
                except Refusal:
                    raise Refusal(f"Barrier refused: active target {name} has no fence receipt") from None
        mints = {json.dumps(self.load(f"config/targets/{name}.json", {}).get("client_ids", {}).get("vault", {}).get("mint")) for name in active}
        require(len(mints) <= 1 and "null" not in mints, "Barrier refused: active targets disagree on the vault mint client")
        return {"active": active, "writer_absent": absent, "vault_ref": vault_refs[0][1] + "@" + vault_refs[0][3],
                "ops_refs": {entry.uses for entry in entries["ph-backup-verify.yml"]}}

    def writer_grants_present(self, src):
        """6.13 step 2: ARM readback under the operator's login; never removes grants itself."""
        account_id = src["backups_scope"].split("/blobServices/", 1)[0]
        found = False
        for scope, role in ((src["backups_scope"], f"{src['prefix']} SF Backup Writer"), (account_id, f"{src['prefix']} SF Delegation Key")):
            # https://learn.microsoft.com/en-us/cli/azure/role/assignment#az-role-assignment-list
            roles = self.az("role", "assignment", "list", "--scope", scope, "--include-inherited", "--subscription", src["subscription"])
            require(isinstance(roles, list), "Role assignment readback failed")
            found |= any(isinstance(r, dict) and r.get("roleDefinitionName") == role for r in roles)
        return found

    def prepare(self, migration, variables):
        dst = migration["destination"]
        block = self.vault_block(variables, "none", "fencing")
        destination = block["destination"]
        require(destination.get("account") == dst["backup_account"] and destination.get("subscription_id") == dst["subscription"]
                and destination.get("state_account_name") == dst["state_account"],
                "vault_move destination differs from migration.json destination")
        require(destination.get("tenant_id") == variables.get("vault_tenant_id"), "vault move across tenants needs a login change (follow-up)")
        clients = destination.get("client_ids") or {}
        require(set(clients) == {"plan", "ops", "deploy", "restore", "mint"} and all(isinstance(v, str) and GUID.fullmatch(v) for v in clients.values()),
                "vault_move destination client IDs are invalid")
        require(ZERO_GUID not in clients.values(), "vault_move destination client IDs are placeholders; apply trust on the destination and fill them first")
        self.vault_preconditions(migration, variables, fences=False)
        if block["state"] == "none":
            staged = dict(variables, vault_move=dict(block, state="fencing"))
            if self.a.apply:
                self.save("config/instance.tfvars.json", staged)
            else:
                progress("DRY-RUN: stage vault_move.state=fencing for review")
        progress("NEXT review and merge config/instance.tfvars.json; then approve ph-vault-move phase=fence for each active target")

    def barrier(self, migration, variables, receipt):
        from datetime import timedelta
        src, dst = migration["source"], migration["destination"]
        block = self.vault_block(variables, "fencing")
        pre = self.vault_preconditions(migration, variables)
        self.revocation_target(src, block)  # fail closed before any round is evaluated or saved
        present = self.writer_grants_present(src)
        disabled = not backup_writers_enabled(variables)
        if not self.a.apply and (present or not disabled):
            progress("PRECONDITIONS PASSED; source writer grants still present: the Owner applies the source trust with backup_writers_enabled=false next")
            return
        require(not present, "Barrier refused: source writer grants still present")
        require(disabled, "Barrier refused: config/instance.tfvars.json must carry backup_writers_enabled: false")
        now = _utcnow()
        barrier = receipt.get("barrier")
        history = receipt.setdefault("barrier_history", [])
        if barrier and barrier.get("stage") == "complete":
            history.append(barrier)
            barrier = None
        if barrier is None:
            limit = block.get("barrier_probe_limit_hours", 24)
            require(type(limit) is int and 1 <= limit <= 24, "vault_move barrier_probe_limit_hours must be 1-24")
            barrier = {"started_at": now.isoformat(), "limit_at": (now + timedelta(hours=limit)).isoformat(), "stage": "probe-before-revoke",
                       "rounds": [], "revocations": [], "barrier_at": None, "evidence": [], "writer_absent": pre["writer_absent"]}
        if now >= self.iso(barrier["limit_at"]):
            if self.a.apply:
                history.append(dict(barrier, expired=True))
                receipt["barrier"] = None
                self.save("config/receipts/vault-move.json", receipt)
            raise Refusal("Barrier evidence limit reached; rerun sf-bootstrap.sh vault-move --phase barrier --apply for a fresh 24 h limit")
        barrier["writer_absent"] = pre["writer_absent"]
        receipt["barrier"] = barrier
        if not self.a.apply:
            progress(f"DRY-RUN: barrier stage {barrier['stage']}: dispatch or evaluate one probe round, revoke delegation keys when denied")
            return
        rounds = barrier["rounds"]
        if rounds and rounds[-1].get("verdict") is None:
            verdict = self.barrier_round(rounds[-1], migration, variables, pre)
            if verdict is None:
                self.save("config/receipts/vault-move.json", receipt)
                return
            barrier["evidence"].append({"round": len(rounds), "kind": rounds[-1]["kind"], "verdict": verdict, "runs": rounds[-1]["evidence"]})
            if verdict != "denied" and barrier["stage"] == "probe-after-revoke":
                # A key may have been issued in between: also a failed run, or one with no readable result, can have got one.
                barrier["stage"] = "revoke"  # saved with the verdict so a restart revokes
            self.save("config/receipts/vault-move.json", receipt)
            if verdict != "denied" and barrier["stage"] != "revoke":
                progress("NEXT rerun sf-bootstrap.sh vault-move --phase barrier --apply for a new probe round")
                return
            elif barrier["stage"] == "probe-before-revoke":
                barrier["stage"] = "revoke"
                self.save("config/receipts/vault-move.json", receipt)
            elif barrier["stage"] == "probe-after-revoke":
                last = self.iso(barrier["revocations"][-1]["revoked_at"])
                self.storage_grant(src["backups_scope"], "Storage Blob Data Reader", src["subscription"])
                items = self.role_ready(lambda: self.az(
                    "storage", "blob", "list", "--account-name", src["backup_account"], "--container-name", "backups",
                    "--include", "v", "--num-results", "*", "--auth-mode", "login", "--subscription", src["subscription"]))
                require(isinstance(items, list), "Source listing failed")
                for item in items:
                    when, _ = self.server_time(item)
                    if when >= last:
                        barrier["stage"] = "revoke"  # amendment 3 (c): the rerun revokes again for a later barrier_at
                        self.save("config/receipts/vault-move.json", receipt)
                        raise Refusal(f"Source object {item.get('name')} created at {when.isoformat()} after the final revocation; rerun the barrier")
                barrier["barrier_at"] = barrier["revocations"][-1]["revoked_at"]
                barrier["stage"] = "complete"
                self.save("config/receipts/vault-move.json", receipt)
                progress(f"BARRIER COMPLETE barrier_at={barrier['barrier_at']}")
                for entry in barrier["evidence"]:
                    for run in entry["runs"]:
                        progress(f"EVIDENCE {run['workflow']} run {run['run_id']} attempt {run['run_attempt']} {entry['verdict']}")
                return
        if barrier["stage"] == "revoke":
            self.revoke_keys(migration, block, barrier, receipt)
        self.dispatch_round(barrier, receipt, pre)

    @staticmethod
    def revocation_target(src, block, barrier=None):
        """The source backup account only: never the destination, never an account a probe record did not name."""
        name, rg, subscription = src["backup_account"], f"rg-{src['prefix']}-vault", src["subscription"]
        accounts = {record["account"] for entry in (barrier or {}).get("rounds", []) for record in entry.get("records", [])}
        require(name == src["prefix"] + "backups" and name != block["destination"].get("account") and accounts <= {name}
                and src["backups_scope"].startswith(f"/subscriptions/{subscription}/resourceGroups/{rg}/providers/Microsoft.Storage/storageAccounts/{name}/"),
                "Barrier refused: revocation target is not the source backup account")
        return name, rg, subscription

    def revoke_keys(self, migration, block, barrier, receipt):
        name, rg, subscription = self.revocation_target(migration["source"], block, barrier)
        barrier["revocations"].append({"revoking_at": _utcnow().isoformat()})
        self.save("config/receipts/vault-move.json", receipt)
        # https://learn.microsoft.com/en-us/cli/azure/storage/account#az-storage-account-revoke-delegation-keys
        self.az("storage", "account", "revoke-delegation-keys", "--name", name, "--resource-group", rg, "--subscription", subscription, change=True)
        barrier["revocations"][-1]["revoked_at"] = _utcnow().isoformat()
        barrier["stage"] = "probe-after-revoke"
        self.save("config/receipts/vault-move.json", receipt)
        progress(f"Delegation keys revoked on {name}")

    def dispatch_round(self, barrier, receipt, pre):
        # https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event
        caller = self.gh(f"repos/{self.repo()}/git/ref/heads/main")["object"]["sha"]
        require(re.fullmatch(r"[0-9a-f]{40}", caller), "Main SHA unreadable")
        first = pre["active"][0] if pre["active"] else ""
        current = {"kind": barrier["stage"], "dispatched_at": _utcnow().isoformat(), "caller_sha": caller, "target": first,
                   "expected": {"ph-vault-move.yml": [pre["vault_ref"]], "ph-backup-verify.yml": sorted(pre["ops_refs"])},
                   "active": pre["active"], "runs": {}, "verdict": None}
        barrier["rounds"].append(current)
        self.save("config/receipts/vault-move.json", receipt)  # rule 18: the round before the dispatch
        bodies = (("ph-vault-move.yml", {"ref": "main", "inputs": {"phase": "barrier-check", "target": first}}),
                  ("ph-backup-verify.yml", {"ref": "main", "inputs": {"target": "", "delegation_probe": "true"}}))
        for workflow, body in bodies:
            try:
                self.gh(f"repos/{self.repo()}/actions/workflows/{workflow}/dispatches", "POST", body)
            except Refusal:
                current["runs"][workflow] = {"status": "dispatch-rejected"}
        self.save("config/receipts/vault-move.json", receipt)
        progress("NEXT approve the ph-vault-move barrier-check run and the ph-backup-verify run, then rerun sf-bootstrap.sh vault-move --phase barrier --apply")

    def barrier_round(self, current, migration, variables, pre):
        """Evaluate an open round; None while a run is pending, else "denied" or "not-denied" (P-L, rule 19)."""
        src = migration["source"]
        destination_clients = set((variables["vault_move"]["destination"].get("client_ids") or {}).values())
        source = self.source_repo()
        reasons, evidence, records_all, pending = [], [], [], False

        def not_denied(workflow, run, attempt, identity, target, reason):
            reasons.append(reason)
            progress(f"NOT DENIED {workflow} run {run} attempt {attempt} {identity} {target}: {reason}")

        for workflow in ("ph-vault-move.yml", "ph-backup-verify.yml"):
            if current["runs"].get(workflow, {}).get("status") == "dispatch-rejected":
                not_denied(workflow, "-", "-", "-", "-", "dispatch rejected")
                continue
            query = urllib.parse.urlencode({"event": "workflow_dispatch", "branch": "main", "created": ">=" + current["dispatched_at"], "per_page": 100})
            listing = self.gh(f"repos/{self.repo()}/actions/workflows/{workflow}/runs?{query}")
            runs = listing.get("workflow_runs") if isinstance(listing, dict) else None
            if not isinstance(runs, list):
                not_denied(workflow, "-", "-", "-", "-", "untrusted run metadata (live probe P15)")
                continue
            matches = [r for r in runs if isinstance(r, dict) and r.get("head_sha") == current["caller_sha"]]
            if not matches and (_utcnow() - self.iso(current["dispatched_at"])).total_seconds() >= BARRIER_RUN_WAIT:
                not_denied(workflow, "-", "-", "-", "-", "no run found")
                continue
            if not matches:
                pending = True
                progress(f"NOT DENIED {workflow} run - attempt - - -: pending")
                continue
            if len(matches) > 1:
                not_denied(workflow, "-", "-", "-", "-", "ambiguous runs")
                continue
            run_id = matches[0].get("id")
            if type(run_id) is not int:
                not_denied(workflow, "-", "-", "-", "-", "untrusted run metadata (live probe P15)")
                continue
            run = self.gh(f"repos/{self.repo()}/actions/runs/{run_id}")
            attempt = run.get("run_attempt") if isinstance(run, dict) else None
            references = run.get("referenced_workflows") if isinstance(run, dict) else None
            ref_shape = re.compile(re.escape(source) + r"/\.github/workflows/ph-[a-z-]+\.yml@([0-9a-f]{40})")
            if (not isinstance(run, dict) or type(attempt) is not int or attempt < 1 or not isinstance(references, list)
                    or not all(isinstance(r, dict) and isinstance(r.get("path"), str) and ref_shape.fullmatch(r["path"])
                               and ("sha" not in r or r["sha"] == r["path"].rsplit("@", 1)[1]) for r in references)):
                not_denied(workflow, run_id, attempt if type(attempt) is int else "-", "-", "-", "untrusted run metadata (live probe P15)")
                continue
            if run.get("status") != "completed":
                pending = True
                progress(f"NOT DENIED {workflow} run {run_id} attempt {attempt} - -: pending")
                continue
            paths = {r["path"] for r in references}
            if (str(run.get("id")) != str(run_id) or run.get("event") != "workflow_dispatch" or run.get("head_branch") != "main"
                    or run.get("path") != f".github/workflows/{workflow}" or run.get("head_sha") != current["caller_sha"]
                    or paths != set(current["expected"][workflow]) or run.get("conclusion") != "success"):
                not_denied(workflow, run_id, attempt, "-", "-", "run checks failed")
                continue
            evidence.append({"workflow": workflow, "run_id": run_id, "run_attempt": attempt, "head_sha": run["head_sha"],
                             "ref_sha": sorted(p.rsplit("@", 1)[1] for p in paths)})
            archive = self.gh(f"repos/{self.repo()}/actions/runs/{run_id}/attempts/{attempt}/logs", raw=True)
            records = []
            with zipfile.ZipFile(io.BytesIO(archive)) as logs:
                for name in logs.namelist():
                    for line in logs.read(name).decode().splitlines():
                        marker = "SF_BARRIER_PROBE="
                        if marker not in line:
                            continue
                        payload = line.split(marker, 1)[1].rstrip()
                        # Echoed scripts contain the marker too; keep only whole JSON objects (collect_claims).
                        if not payload.startswith("{"):
                            continue
                        try:
                            value = json.loads(payload)
                        except ValueError:
                            continue
                        if isinstance(value, dict) and value not in records:
                            records.append(value)
            identity = "mint" if workflow == "ph-vault-move.yml" else "ops"
            expected_targets = [current["target"]] if identity == "mint" else current["active"]
            shas = {p.rsplit("@", 1)[1] for p in paths}
            for record in records:
                target = record.get("target")
                clients = self.load(f"config/targets/{target}.json", {}).get("client_ids", {}).get("vault", {}) if isinstance(target, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", target) else {}
                valid = (set(record) == {"account", "at", "attempt", "client_id", "identity", "result", "run_id", "target", "workflow_sha"}
                         and record["identity"] == identity and record["account"] == src["backup_account"]
                         and record["run_id"] == str(run_id) and record["attempt"] == str(attempt)
                         and record["result"] in ("denied", "allowed") and record["workflow_sha"] in shas
                         and isinstance(record["client_id"], str) and record["client_id"] == clients.get(identity)
                         and record["client_id"] not in destination_clients)
                if not valid:
                    not_denied(workflow, run_id, attempt, identity, target if isinstance(target, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", target) else "-", "invalid probe record")
                elif record["result"] == "allowed":
                    current["allowed"] = True
                    not_denied(workflow, run_id, attempt, identity, target, "delegation key allowed")
                else:
                    records_all.append(record)
            for target in expected_targets:
                found = [r for r in records if r.get("identity") == identity and r.get("target") == target]
                if len(found) != 1:
                    not_denied(workflow, run_id, attempt, identity, target, "missing probe record" if not found else "more than one probe record")
        if pending:
            return None  # also with a reason: a run that still waits could get a key after the next revocation
        current["records"] = records_all
        current["evidence"] = evidence
        current["verdict"] = "not-denied" if reasons else "denied"
        return current["verdict"]

    def backups_switched_check(self, src, receipt):
        """6.14 item 7: dry-run post-switch source check; no copy, no save."""
        mapping = self.load("config/migration/map.json")
        require(isinstance(mapping, dict) and isinstance(mapping.get("entries"), dict) and isinstance(mapping.get("source_etags"), dict),
                "config/migration/map.json missing or malformed")
        barrier_at = self.iso(mapping.get("barrier_at"))
        self.storage_grant(src["backups_scope"], "Storage Blob Data Reader", src["subscription"])
        items = self.az("storage", "blob", "list", "--account-name", src["backup_account"], "--container-name", "backups",
                        "--include", "v", "--num-results", "*", "--auth-mode", "login", "--subscription", src["subscription"])
        require(isinstance(items, list), "Source listing failed")
        items = [item for item in items if not selftest_object(item)]
        findings = []
        for item in items:
            when, etag = self.server_time(item)
            name = item.get("name")
            if when > barrier_at or (name in mapping["source_etags"] and mapping["source_etags"][name] != etag):
                findings.append(f"POST-BARRIER {name} {when.isoformat()}")
            elif name not in mapping["entries"]:
                findings.append(f"UNCOPIED {name} {when.isoformat()}")
        for line in findings:
            progress(line)
        require(not findings, "Source objects after the barrier or not copied; see the lines above")
        progress(f"SOURCE QUIESCENT barrier_at={mapping['barrier_at']} objects={len(items)}")

    def trust_roles(self):
        """Every role assignment in the state of the trust stack."""
        def resources(module):
            yield from module.get("resources", [])
            for child in module.get("child_modules", []):
                yield from resources(child)
        state = json.loads(self.tf("trust", "show", "-json"))
        return [r for r in resources(state["values"]["root_module"]) if r["type"] == "azurerm_role_assignment"]

    def audit(self):
        """Find temporary roles, storage locks and protocol tags that stayed behind. This command only reads.

        A point that could not be read is NOT KNOWN, never CLEAN.
        """
        self.ledger, self.lock_ledger = [], []  # in memory only: the cleanup in main has nothing to do for a command that reads
        with contextlib.ExitStack() as stack:
            path = self.home / ".bootstrap.lock"
            if path.exists():
                try:
                    fcntl.flock(stack.enter_context(open(path, encoding="utf-8")), fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise Refusal("Another bootstrap command works now, and its temporary roles are normal. Wait until it ends, "
                                  "then run audit again") from exc
            self.find_leftovers()

    def find_leftovers(self):
        from datetime import timedelta
        from sfwf import azure, envelope, timeguard
        ledger, locks = self.load("assignments.json", []), self.load("locks.json", [])
        variables = self.load("config/instance.tfvars.json", {})
        trusts, current = self.load(TRUST_DEALLOCATOR_ROLES, {}), variables.get("state_account_name")
        # During a vault move both trusts exist, and their roles are normal.
        if (variables.get("vault_move") or {}).get("old_trust_destroyed") is True:
            trusts = {key: trust for key, trust in trusts.items() if key == current}
        require(current in trusts and all(trust.get("role_assignment_ids") for trust in trusts.values()), "audit compares Azure with the "
                f"roles that trust --apply records in {TRUST_DEALLOCATOR_ROLES}, and that list is missing. Run trust --apply with this "
                "release, then run audit again")
        def name(assignment):
            return assignment.lower().rsplit("/", 1)[1]
        def guid_set(key):
            return {name(value) for trust in trusts.values() for value in trust[key]}
        permanent, webhook_roles, temporary = guid_set("role_assignment_ids"), guid_set("accepted_role_ids"), {name(entry["id"]) for entry in ledger}
        recorded = [value.lower() for trust in trusts.values() for value in trust["role_assignment_ids"]]
        groups = {match[0] for match in (re.match(r"/subscriptions/[^/]+/resourcegroups/[^/]+(?=/)", value) for value in recorded) if match}
        answers, results = {}, []
        for subscription in sorted({value.split("/")[2] for value in recorded}):
            answers[subscription] = None
            try:
                # --all: every scope in the subscription. The names of people are not needed, so they are not read.
                # https://learn.microsoft.com/en-us/cli/azure/role/assignment#az-role-assignment-list
                answer = self.az("role", "assignment", "list", "--all", "--fill-principal-name", "false", "--subscription", subscription)
                # An answer without one role of the trust comes from a wrong sign-in or a wrong directory, or follows --revoke.
                if isinstance(answer, list) and any(name(r["id"]) in permanent for r in answer):
                    answers[subscription] = answer
            except (Refusal, ValueError, LookupError, TypeError, AttributeError):
                if self.interrupted:
                    raise
        operator = variables.get("operator_object_id")
        identities = {r["principalId"] for answer in answers.values() for r in answer or [] if name(r["id"]) in permanent} - {operator}

        def point(label, read, unknown):
            before = len(results)
            try:
                for text in read():
                    results.append(("FOUND", label, text))
            except Exception as error:
                if self.interrupted:
                    raise
                results.append(("NOT KNOWN", label, str(error) if isinstance(error, Refusal) and not isinstance(error, Unread) else unknown))
            if len(results) == before:
                results.append(("CLEAN", label, "nothing stayed behind"))

        def cut_off():
            if ledger or locks:
                yield (f"an earlier run was cut off. Its lists hold {len(ledger)} temporary roles and {len(locks)} storage locks to put back. "
                       "Clean up with: sf-bootstrap.sh cleanup --apply")

        def roles(subscription):
            require(answers[subscription] is not None, "Azure did not give the roles that trust recorded. Run az login with a user who has "
                    "at least the role Reader on the subscription, check --instance-dir and run audit again")
            def text(r):
                who = ("your own user" if r["principalId"] == operator else "an identity of the workflows" if r["principalId"] in identities
                       else f"an unknown {r.get('principalType') or 'principal'}")
                return (f"{r.get('roleDefinitionName') or 'a deleted role'} for {who} on {r['scope']}, created {r.get('createdOn') or 'at an unknown time'}. "
                        "The design does not have this role. If nobody gave it on purpose, and no bootstrap command works on another computer, "
                        f"remove it with: az role assignment delete --ids {shlex.quote(r['id'])} --subscription {subscription}")
            webhooks = []
            for r in answers[subscription]:
                scope = r["scope"].lower()
                if name(r["id"]) in permanent | temporary:
                    continue
                if scope in groups and name(r["roleDefinitionId"]) in webhook_roles:
                    webhooks.append(r)
                # Outside our groups, only our identities and our own custom roles count: the Owner role of the operator, other people
                # and what a management group gives are not ours.
                elif (any((scope + "/").startswith(group + "/") for group in groups) or r["principalId"] in identities
                      or str(r.get("roleDefinitionName")).startswith(f"{variables['prefix']} SF ")):
                    yield text(r)
            for r in webhooks:
                # The Logic App of the budget webhook has this role as long as it exists.
                # https://learn.microsoft.com/en-us/rest/api/logic/workflows/list-by-resource-group
                answer = self.az("rest", "--method", "get", "--url",
                                 f"https://management.azure.com{r['scope']}/providers/Microsoft.Logic/workflows?api-version=2019-05-01")
                if not isinstance(answer.get("value"), list) or answer.get("nextLink"):
                    raise Unread("Logic App listing")
                if r["principalId"] not in [(app.get("identity") or {}).get("principalId") for app in answer["value"]]:
                    yield text(r)

        def tags(target, entry):
            vm = self.live_target_vm(entry)
            if vm is None:
                return
            live, now = {key.lower(): value for key, value in azure.live_tags(vm.get("tags") or {}).items()}, _utcnow()
            finish = f"gh workflow run ph-deploy.yml --repo {self.repo()} --ref main -f target={target}"
            def delete(key):
                return (f"Remove it with: az tag update --resource-id {shlex.quote(vm['id'])} --operation Delete "
                        f"--tags {shlex.quote(key + '=' + live[key])} --subscription {entry['subscription_resource_id'].split('/')[2]}")
            bad = {key for key in ("sf-approved-sha", "sf-recovery-sha") if key in live and not RELEASE_SHA.fullmatch(live[key])}
            bad |= {key for key in ("sf-delivery-recipient",) if key in live and not envelope.parse_recipient_tag(live[key])}
            ends, late = {}, set()
            for key, cap in (("sf-recovery-until", timeguard.RECOVERY_CAP), ("sf-maintenance-until", timeguard.MAINTENANCE_CAP),
                             ("expires", timeguard.EXPIRY)):
                try:
                    ends[key] = timeguard.instant(live[key]) if key in live else None
                    if ends[key] and ends[key] > now + cap + timedelta(minutes=5):  # 5 minutes for a clock that is late
                        late.add(key)
                except ValueError:
                    bad.add(key)
            for key in sorted(bad):
                yield f"the tag {key} has a value that no run writes. " + (
                    f"Write a new date with: {finish}" if key == "expires" else
                    "Do not change it by hand: stop and report it" if key in ("sf-approved-sha", "sf-delivery-recipient") else
                    delete(key))
            # A clock that is more than 5 minutes late gives the same result for a correct date, so no command that deletes the tag.
            for key in sorted(late):
                yield (f"the tag {key} has a date that is too late: {live[key]}. Check the clock of this computer and run audit again. If the "
                       "line stays, " + (f"write a new date with: {finish}" if key == "expires" else "stop and report it"))
            # A date in the past is normal in sf-maintenance-until, which no run removes, and in expires, which ph-ops handles.
            recovery = [key for key in azure.RECOVERY_TAGS if key in live]
            if recovery and not (bad | late) & set(recovery) and (len(recovery) == 1 or ends["sf-recovery-until"] <= now):
                yield (("only the tag " + recovery[0] + " of the two recovery tags is there" if len(recovery) == 1 else
                        f"the recovery window ended at {live['sf-recovery-until']}, and the recovery tags are still there")
                       + f". Finish the upgrade as docs/operator/upgrade.md steps 6 and 7 say. Its last command removes the tags: {finish} -f finalize_handoff=true")

        point("Interrupted bootstrap runs", cut_off, "the lists of the private directory are not readable")
        for subscription in answers:
            point("Roles, subscription " + subscription, lambda subscription=subscription: roles(subscription),
                  "Azure did not answer all questions. Run audit again")
        targets, drill = dict(variables.get("targets", {})), variables.get("drill_target", "drill")
        if drill not in targets and self.drill_entry(drill, variables):
            targets[drill] = self.drill_entry(drill, variables)
        for target, entry in targets.items():
            point("Tags, target " + target, lambda target=target, entry=entry: tags(target, entry),
                  "Azure did not answer. Run az login, then run audit again")
        for status, label, text in results:
            progress(f"{status}: {label}: {text}")
        count = {status: sum(result[0] == status for result in results) for status in ("CLEAN", "FOUND", "NOT KNOWN")}
        progress(f"AUDIT: {count['CLEAN']} CLEAN, {count['FOUND']} FOUND, {count['NOT KNOWN']} NOT KNOWN. NOT KNOWN is not clean: read the line. Nothing was changed")
        require(not count["FOUND"], "The audit found something that stayed behind. If the last trust --apply stopped early, run it again "
                "before anything else, because its new roles are not recorded yet. Read each line with FOUND before you run its command")
        if count["NOT KNOWN"]:
            raise Unread("The audit could not read everything, so it cannot say that nothing stayed behind")

    def revoke(self):
        # Select ONLY actual leaf authorization addresses from state. Never target
        # a module: that could delete storage/identities and their dependencies.
        backend = self.config.get("backends", {}).get("trust")
        require(backend, "Revocation requires the existing private trust backend")
        scope = (f"/subscriptions/{backend['subscription_id']}/resourceGroups/{backend['resource_group_name']}"
                 f"/providers/Microsoft.Storage/storageAccounts/{backend['storage_account_name']}/blobServices/default/containers/tfstate")
        self.storage_grant(scope, "Storage Blob Data Contributor", backend["subscription_id"])
        if not self.a.apply:
            progress("DRY-RUN: initialize trust backend, list authorization leaves, destroy only those leaves and verify removal")
            return
        self.role_ready(lambda: self.az("storage", "blob", "list", "--account-name", backend["storage_account_name"], "--container-name", "tfstate", "--auth-mode", "login", "--subscription", backend["subscription_id"]))
        self.backend("trust", backend)
        addresses = self.tf("trust", "state", "list").decode().splitlines()
        selected = [s for s in addresses if re.search(r"\.(?:azurerm_federated_identity_credential|azurerm_role_assignment)\.", s)]
        require(selected, "No revocable leaf authorization resources in initialized private trust backend")
        require(all(s.startswith("module.trust.") for s in selected), "Unexpected authorization state addresses")
        roles = [r for r in self.trust_roles() if r["address"] in selected]
        require({r["address"] for r in roles} == {s for s in selected if ".azurerm_role_assignment." in s},
                "Missing revocation role scope inventory")
        scopes = [r["values"]["scope"] for r in roles]
        require(all(re.match(r"/subscriptions/[^/]+(?:/|$)", scope) for scope in scopes), "Invalid revocation role scope")
        self.unlock_role_scopes(scopes)
        variables = self.load("config/instance.tfvars.json", {})
        # Trust variables may include non-Terraform operator settings; select the
        # same public contract and private temporary JSON file as trust apply.
        self.tf("trust", "destroy", "-input=false", "-auto-approve",
                *[f"-target={s}" for s in selected], variables=self.trust_vars({**variables, "target_client_id": None}), change=True)
        if self.a.apply:
            remaining = self.tf("trust", "state", "list").decode().splitlines()
            require(not set(selected).intersection(remaining), "Revocation readback failed")

    @staticmethod
    def state_empty(state):
        # Azure's StateMgr creates a serial-zero snapshot on first access.
        # A lineage alone is therefore not evidence of an existing deployment.
        return state == {} or (state.get("serial") == 0 and bool(state.get("lineage")) and
                               state.get("resources") == [] and state.get("outputs", {}) == {} and
                               state.get("check_results") is None)

    @staticmethod
    def state_matches(summary, state):
        return (summary["lineage"] == state.get("lineage") and summary["serial"] == state.get("serial") and
                summary["inventory_hash"] == digest(pack(state.get("resources"))))


def parser():
    p = argparse.ArgumentParser(description="Operator bootstrap; dry-run unless --apply. Private config stays outside this checkout.")
    p.add_argument("mode", nargs="?", choices=["init", "trust", "target", "age-key", "vault-move", "tailscale", "actions-policies", "rulesets", "gate-clear", "restore-assist", "oidc-probe", "cleanup", "check", "settings", "audit"])
    action = p.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true")
    action.add_argument("--dry-run", action="store_true")
    p.add_argument("--instance-dir", default=os.environ.get("SF_INSTANCE_DIR", "../sf-instance-private"))
    for name in ("org", "operator-login", "instance-repo", "reviewer", "source-repo", "release-sha", "release-team", "machine-user", "confirm", "vault-subscription", "subscription", "target", "role-home-target", "resource-group", "location", "escrow-cmd", "probe-run", "gate-run", "key-cmd", "blob", "version", "backup-account", "staging-account", "staging-blob", "ephemeral-recipient"):
        p.add_argument("--" + name)
    for name in CHECK_OPTIONS:
        p.add_argument("--" + name.replace("_", "-"), type=float if name in CHECK_NUMBERS else str, help="check mode")
    p.add_argument("--override-cost", action="store_true", help="check: count with override_cost true in the host file, so that headroom does not lower the budget")
    p.add_argument("--no-budget-webhook", action="store_true",
                   help="check mode: you plan budget_webhook false, because you cannot get the Entra role Application Administrator")
    p.add_argument("--drill", metavar="NAME", help="target mode: register the config-only drill target NAME")
    p.add_argument("--vault-mode", choices=["separate-subscription", "same-subscription"])
    p.add_argument("--scope", choices=["resource-group", "subscription"], help="resource-group by default; preserve existing target ownership when omitted")
    p.add_argument("--custody", choices=["operator", "vault"])
    p.add_argument("--phase", choices=["prepare", "state", "barrier", "backups", "keys"])
    for name in ("accept-vault-risk", "remove-target", "rotate", "token-stdin", "print-subject", "revoke", "close-pilot", "check", "external-source"):
        p.add_argument("--" + name, action="store_true")
    p.add_argument("--discard-pending", action="store_true",
                   help="age-key mode: remove config/age-pending.json after a failed attempt; refused once the key is recorded or published")
    p.add_argument("--solo-operator", action=argparse.BooleanOptionalAction, default=None,
                   help="rulesets mode, with --external-source: let the operator, as the only reviewer, merge pull requests in the instance repository without an approval; recorded until --no-solo-operator")
    p.add_argument("--attempts", type=int, help="replaces every built-in number of attempts")
    p.add_argument("--retry-delay", type=float, help="seconds between attempts; replaces every built-in delay")
    return p


def main():
    args = parser().parse_args()
    require(args.mode or args.print_subject or args.revoke, "Select a mode")
    require(args.drill is None or args.mode == "target", "--drill applies to target mode only")
    require(not args.external_source or args.mode == "rulesets", "--external-source applies to rulesets mode only")
    require(not args.discard_pending or args.mode == "age-key", "--discard-pending applies to age-key mode only")
    require(args.solo_operator is None or args.mode == "rulesets", "--solo-operator applies to rulesets mode only")
    require(args.mode == "check" or all(getattr(args, name) is None for name in CHECK_OPTIONS),
            ", ".join("--" + name.replace("_", "-") for name in CHECK_OPTIONS) + " apply to check mode only")
    require(args.mode == "check" or not args.override_cost, "--override-cost applies to check mode only")
    require(args.mode == "check" or not args.no_budget_webhook, "--no-budget-webhook applies to check mode only")
    require(args.mode not in ("check", "audit") or not args.apply, f"{args.mode} only reads: leave out --apply")
    require((args.attempts is None or args.attempts >= 1) and (args.retry_delay is None or 0 <= args.retry_delay <= 30), "Invalid retry bounds")
    app = Bootstrap(args)
    # A process lock prevents local concurrent use of the same assignment ledger.
    # Remote instance migration leases remain mandatory for vault-move.
    with contextlib.ExitStack() as stack:
        if args.apply:
            app.home.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock = stack.enter_context(open(app.home / ".bootstrap.lock", "a", encoding="utf-8"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Refusal("Another bootstrap process holds the local lock") from exc
        require(not app.lock_ledger or args.mode in ("cleanup", "audit"), "Unrestored storage locks: run cleanup --apply before resuming")
        require(not app.ledger or args.mode in ("cleanup", "audit"), "Unfinished assignment ledger: run cleanup --apply before resuming")
        require(args.mode == "cleanup" or not list((app.home / "recovery").glob("*/errored.tfstate")), "The recovery folder of the private directory holds an errored.tfstate file: the only copy of what Terraform created in an earlier run. "
                "Do not delete, share or commit it: stop and report. Every command except cleanup refuses until the state is recovered")
        interruption = {"raised": False}
        def interrupted(signum, _frame):
            if interruption["raised"]:
                return
            interruption["raised"] = app.interrupted = True
            raise Refusal(f"Interrupted by signal {signum}; running cleanup")
        for sig in INTERRUPTS:
            signal.signal(sig, interrupted)
        try:
            if args.revoke:
                app.revoke()
            elif args.print_subject and args.mode != "tailscale":
                app.print_subject()
            elif args.mode != "cleanup":
                getattr(app, args.mode.replace("-", "_"))()
        finally:
            interruption["raised"] = True
            signal.pthread_sigmask(signal.SIG_BLOCK, INTERRUPTS)
            # A second interruption must not skip ledger persistence/cleanup.
            for sig in INTERRUPTS:
                signal.signal(sig, signal.SIG_IGN)
            try:
                try:
                    app.revoke_token()
                except (Refusal, ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
                    raise Refusal("TOKEN CLEANUP FAILED: revoke the short-lived API token in the Tailscale console") from exc
            finally:
                try:
                    app.cleanup()
                finally:
                    app.remove_tf_tree()
        if args.apply and not args.print_subject:
            receipt = {"mode": "revoke" if args.revoke else args.mode, "success": True, "temporary_roles_removed": True}
            app.save("config/receipts/last-bootstrap-operation.json", receipt)
            progress(json.dumps(receipt, sort_keys=True))


def cli():
    # A key can be in memory while an adapter asks a question. "ulimit -c 0" in sf-bootstrap.sh does not stop a core dump
    # that a program takes, as in WSL: https://man7.org/linux/man-pages/man5/core.5.html (Piping core dumps to a program)
    ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE
    try:
        main()
    except (Refusal, KeyError, ValueError, TypeError, AttributeError, OSError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        # Never interpolate SDK responses or arbitrary exception text.
        progress("REFUSED: " + (str(error) if isinstance(error, Refusal) else "Invalid configuration or tool response; no secret diagnostics emitted"), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    cli()
