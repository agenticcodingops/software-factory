"""Offline worlds for test_ph_move.py (ph-move, brief PR12).

MoveMixin adds ph-move's inputs, per-target configuration, committed manifests, main's caller entries at a main SHA
distinct from the event SHA, the instance's ph-move caller line, the subscription read and Retail Prices through a
local http.server on 127.0.0.1, and the Activity Log and instance view reads. MoveWorld composes it with the restore
fixture's RestoreWorld; MoveTeardownWorld with TeardownWorld (decommission runs the ph-teardown destroy protocol).
Neither base fixture is edited. The touched target is always the base fixtures' "demo": destination phases move
primary -> demo, source phases demo -> sample, and a drill uses "demo" as the instance's drill_target. Identifiers
are placeholders built at import time; nothing leaves the process except requests to 127.0.0.1.
"""

import base64
import copy
from datetime import datetime, timedelta
import http.server
import json
import os
from pathlib import Path
import sys
import threading
import time
import urllib.error
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
sys.path.insert(0, str(HERE.parent / "deploy"))
sys.path.insert(0, str(HERE.parent / "restore"))

import azure_cli  # noqa: E402
from sfwf import callers, config, context  # noqa: E402
import restore_world as rw  # noqa: E402
import world as w  # noqa: E402

TARGET, NOW, RUN, ATTEMPT = w.TARGET, w.NOW, w.RUN, w.ATTEMPT
MAIN = "9" * 40  # main's head; the event SHA is "e" * 40
S = w.NEW  # the source's approved release (TAGS v0.2.0)
TAG = "v0.2.0"
HOSTNAME, DOMAIN = "paperclip", "example.ts.net"
IDENTITIES = {"prepare": "deploy mint", "fence": "deploy mint", "restore": "deploy restore", "authorize": "deploy mint",
              "release-source": "deploy", "cutover": "deploy", "decommission": "deploy mint"}
SOURCE_PHASES = ("fence", "release-source", "decommission")
BACKUP_AT = "2026-11-30T10:00:00+00:00"
FENCED_AT = "2026-11-30T10:30:00+00:00"


def guid(n):
    return str(uuid.UUID(int=n))


VAULT, VAULT_TENANT = guid(30), guid(31)


def entry(name, rg):
    return {"status": "active", "resource_group_name": rg, "location": "eastus",
            "subscription_resource_id": "/subscriptions/" + w.SUBSCRIPTION}


def fence_manifest(f="primary", t="demo", **changes):
    value = dict(from_target=f, to_target=t, fence_skipped=False, subscription_state="Enabled", vm_id=w.vm_id(f),
                 backup={"blob": rw.BLOB, "backup_id": rw.BACKUP_ID, "completed_at": BACKUP_AT}, source_approved_sha=S,
                 tailnet_node_id=None, messaging="off", fenced_at=FENCED_AT, receipt_blob="receipts/" + f + "/move-fence-7-1.json",
                 run_id="7", attempt="1", workflow_sha=S)
    value.update(changes)
    return value


def skipped_manifest(f="primary", t="demo", state="Disabled", **changes):
    return fence_manifest(f, t, fence_skipped=True, subscription_state=state, vm_id=None, source_approved_sha=None,
                          messaging=None, receipt_blob=None, **changes)


def prepare_manifest(f="demo", t="sample", **changes):
    value = dict(from_target=f, to_target=t, vm_id=w.vm_id(t), vm_guid=guid(77), prepared_at="2026-11-29T10:00:00+00:00",
                 run_id="5", attempt="1", workflow_sha=S)
    value.update(changes)
    return value


def fence_receipt(f="primary", t="demo", **changes):
    """PR15 (issue 98): the vault fence receipt the fence wrote for fence_manifest(f, t) (run 7, attempt 1)."""
    manifest = fence_manifest(f, t)
    value = {key: manifest[key] for key in manifest if key != "receipt_blob"}
    value.update(vm_guid=guid(78), stop_operation_id=value["run_id"] + "-" + value["attempt"])
    value.update(changes)
    return value


def release_manifest(f="primary", t="demo", **changes):
    """PR15 (issue 97): release-source's RELEASE manifest for fence_manifest(f, t)'s fence (run 7, attempt 1)."""
    value = dict(from_target=f, to_target=t, fence_run_id="7", fence_attempt="1", backup_id=rw.BACKUP_ID, fenced_at=FENCED_AT,
                 source_approved_sha=S, device="deleted", released_at="2026-11-30T11:30:00+00:00", run_id="8", attempt="1",
                 workflow_sha=S)
    value.update(changes)
    return value


def cutover_manifest(f="demo", t="sample", at=None, **changes):
    value = dict(from_target=f, to_target=t, sha=S, cutover_at=(at or NOW - timedelta(days=8)).isoformat(), run_id="9",
                 attempt="1", workflow_sha=S)
    value.update(changes)
    return value


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        world = self.server.world
        world.http_requests.append(self.path)
        status, body, headers, delay = world.http_response(self.path)
        if delay:
            time.sleep(delay)
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # The timeout case: the client gave up before the delayed answer.
            pass

    def log_message(self, *args):
        pass


class MoveMixin:
    """Mixin before a restore-fixture world: call setup_world() in setUp, then use_phase(<job>[, drill=True])."""

    workflow = "ph-move.yml"
    job_id = "prepare"

    def setup_world(self):
        self.files, self.http_requests, self.github_writes = {}, [], []
        self.unreadable = set()  # paths whose read fails with a plain ConfigError (a 5xx, a timeout)
        self.drill_mode = False
        super().setup_world()
        self.values.update(vault_subscription_id=VAULT, vault_tenant_id=VAULT_TENANT, tailnet_hostname=HOSTNAME,
                           tailnet_domain=DOMAIN)
        self.target_files = {"demo": entry("demo", "rg-example"), "primary": entry("primary", "rg-primary"),
                             "sample": entry("sample", "rg-sample")}
        # "other" keeps every caller file non-empty when a test removes a target's entries.
        self.main_entries = {"primary": {caller: S for caller in callers.CALLERS}, "other": {caller: w.OLD for caller in callers.CALLERS}}
        self.move_pin = (S, TAG)
        self.subscription = (200, {"state": "Enabled"})
        self.subscription_delay = 0
        self.prices = [{"retailPrice": 0.05, "unitOfMeasure": "1 Hour", "currencyCode": "USD", "productName": "Virtual Machines BS Series",
                        "meterName": "B2as v2"},
                       {"retailPrice": 0.02, "unitOfMeasure": "1 Hour", "currencyCode": "USD", "productName": "Virtual Machines BS Series Windows",
                        "meterName": "B2as v2"},
                       {"retailPrice": 0.01, "unitOfMeasure": "1 Hour", "currencyCode": "USD", "productName": "Virtual Machines BS Series",
                        "meterName": "B2as v2 Spot"}]
        # provisioned_at: the ProvisioningState time, which the fence's own deallocation set (not after fenced_at).
        self.activity, self.deallocated_at, self.provisioned_at = [], FENCED_AT, FENCED_AT
        self.renamed = False
        # PR15 (issue 98): GitHub run attempts and their jobs ({(run, attempt): {"run": ..., "jobs": [...]}}), and receipt
        # blob versions ({short name: [(version ID, content)]}; content None cannot be downloaded; default: the current record).
        self.fence_runs, self.receipt_versions = {}, {}
        self.endpoint = self.start_http()

    # ------------------------------------------------------------ phases

    def use_phase(self, phase, *, drill=False):
        self.job_id = phase
        self.environment = "restore" if phase == "restore" else "production"
        os.environ.update(GITHUB_JOB=phase, SF_IDENTITIES=IDENTITIES[phase], SF_WORKFLOW=self.workflow, SF_TARGET=TARGET)
        if phase in SOURCE_PHASES:
            self.inputs = {"phase": phase, "from_target": "demo", "to_target": "sample"}
        elif drill:
            self.inputs = {"phase": phase, "from_target": "primary", "drill": True, "drill_target": "demo"}
        else:
            self.inputs = {"phase": phase, "from_target": "primary", "to_target": "demo"}
        if phase == "restore":
            self.inputs["blob"] = rw.BLOB

    def drill(self, phase):
        """demo is the instance's drill_target: is_drill true, the vault subscription, rg-<prefix>-drill (P-B)."""
        self.values["drill_target"] = "demo"
        self.target_files["demo"].update(is_drill=True, subscription_resource_id="/subscriptions/" + VAULT,
                                         resource_group_name="rg-example-drill")
        self.use_phase(phase, drill=True)

    def commit(self, path, value):
        self.files[path] = copy.deepcopy(value)

    def fence_run(self, run, attempt, fenced_at, *, name="run / fence", conclusion="success",
                  path=".github/workflows/ph-move.yml", targets=" demo to sample"):
        """A ph-move run attempt whose fence job ran from 30 minutes before fenced_at to 5 minutes after it."""
        at = datetime.fromisoformat(fenced_at)
        self.fence_runs[(str(run), str(attempt))] = {
            "run": {"id": int(run), "run_attempt": int(attempt), "path": path, "status": "completed", "conclusion": conclusion},
            "jobs": [{"name": "run / resolve" + targets, "conclusion": "success", "started_at": (at - timedelta(minutes=40)).isoformat(),
                      "completed_at": (at - timedelta(minutes=35)).isoformat()},
                     {"name": name, "conclusion": conclusion, "started_at": (at - timedelta(minutes=30)).isoformat(),
                      "completed_at": (at + timedelta(minutes=5)).isoformat()}]}

    def trusted_receipt(self, f="primary", t="demo", **changes):
        """A fence receipt in the vault with its successful fence run; returns its short name."""
        value = fence_receipt(f, t, **changes)
        short = "move-fence-" + value["run_id"] + "-" + value["attempt"] + ".json"
        self.records[short] = value
        self.fence_run(value["run_id"], value["attempt"], value["fenced_at"],
                       targets=" " + value["from_target"] + " to " + value["to_target"])
        return short

    def restored(self):
        """The destination after the move restore: pinned, kit at the job SHA, last-op a completed restore."""
        self.rebuilt()
        self.kit = {"last-op": {"protocol": 1, "operation": "restore", "phase": "complete", "completed_at": NOW.isoformat()},
                    "last-backup": None, "service-op": None}

    # ------------------------------------------------------------ configuration and GitHub

    def config_target(self, name=None):
        name = name or os.environ.get("SF_TARGET")
        if name not in self.target_files:
            raise config.ConfigError("missing target")
        value = super().config_target(name)
        value.update(copy.deepcopy(self.target_files[name]))
        return value

    def config_load(self, path):
        if path in self.unreadable:
            raise config.ConfigError("configuration unavailable or malformed: " + path)
        if path in self.files:
            return copy.deepcopy(self.files[path])
        if path == "config/host-" + TARGET + ".tfvars.json":
            return {"vm_size": "Standard_B2as_v2", "location": "eastus"}
        if path.startswith("config/receipts/move-"):
            # The contents API's 404: an uncommitted manifest is absent, not unreadable.
            raise config.ConfigMissing("configuration absent: " + path)
        return super().config_load(path)

    def caller_file(self, caller):
        jobs = ""
        for name in sorted(self.main_entries):
            sha = self.main_entries[name].get(caller)
            if sha:
                jobs += w.caller_text(caller, sha).split("jobs:\n", 1)[1].replace(TARGET, name)
        return callers.header(caller) + jobs

    def github(self, path, *args, **kwargs):
        if args and args[0] not in (None, "GET") or kwargs.get("method") not in (None, "GET"):
            self.github_writes.append(path)
            raise AssertionError("ph-move never writes to GitHub")
        if "/actions/runs/" in path:
            # PR15 (issue 98): run attempts and their jobs; an unknown run is GitHub's 404.
            self.log.append(("github", path))
            if "runs-unreadable" in self.failing:
                raise RuntimeError("fixture")
            run, attempt = path.split("/actions/runs/", 1)[1].split("?", 1)[0].split("/attempts/")
            attempt, _, jobs = attempt.partition("/")
            entry = self.fence_runs.get((run, attempt))
            if entry is None:
                raise urllib.error.HTTPError(path, 404, "fixture", None, None)
            return copy.deepcopy({"jobs": entry["jobs"], "total_count": len(entry["jobs"])} if jobs else entry["run"])
        if path.endswith("/git/ref/heads/main"):
            self.log.append(("github", path))
            if "main-ref" in self.failing:
                raise RuntimeError("fixture")
            return {"object": {"type": "commit", "sha": MAIN}}
        if "/contents/.github/workflows/" in path and "ref=" + MAIN in path:
            self.log.append(("github", path))
            name = path.split("/contents/.github/workflows/", 1)[1].split("?", 1)[0]
            return {"content": base64.b64encode(self.caller_file(name).encode()).decode()}
        if "/contents/.github/workflows/ph-move.yml" in path:
            self.log.append(("github", path))
            text = ("name: ph-move\non: workflow_dispatch\npermissions: {}\njobs:\n  move:\n"
                    f"    uses: {w.SOURCE}/.github/workflows/ph-move.yml@{self.move_pin[0]} # {self.move_pin[1]}\n")
            return {"content": base64.b64encode(text.encode()).decode()}
        return super().github(path, *args, **kwargs)

    # ------------------------------------------------------------ Azure and the host

    def backup(self, completed, *, vm=None):
        value = super().backup(completed, vm=vm)
        value["blob"] = "backups/paperclip-hermes-" + completed.strftime("%Y%m%dT%H%M%SZ") + "-" + value["backup_id"] + ".tar.age"
        return value

    def host_command(self, argv, protected):
        if argv[:2] == ["sfctl", "set-hostname"]:
            # set-hostname only rewrites TAILSCALE_HOSTNAME and restarts Compose: the node keeps its join name.
            self.hook("set-hostname")
            return self.result(1 if "set-hostname" in self.failing else 0)
        if argv[:2] == ["sfctl", "messaging"] and "messaging" in self.failing:
            return self.result(1)
        return super().host_command(argv, protected)

    def az(self, *args, target=None, identity=None, side="target", timeout=None):
        azure_cli.check(args)
        a = list(args)
        if a[:2] == ["account", "get-access-token"]:
            self.log.append(("token", target))
            if "token" in self.failing:
                raise context.WorkflowError("azure-error", "CLI request failed")
            return {"accessToken": "fixture-management-token"}
        if a[:3] == ["monitor", "activity-log", "list"]:
            start, end, cap = rw.option(a, "--start-time"), rw.option(a, "--end-time"), rw.option(a, "--max-events")
            self.log.append(("activity-list", rw.option(a, "--resource-id"), start, end, cap))
            if "activity" in self.failing:
                raise context.WorkflowError("azure-error", "CLI request failed")
            self.hook("activity-list")
            # The CLI's window: without --end-time it ends --offset (default 6 h) after --start-time; at most
            # --max-events (default 50) events. An event without a readable timestamp is always listed.
            low = datetime.fromisoformat(start)
            high = datetime.fromisoformat(end) if end else low + timedelta(hours=6)

            def inside(event):
                try:
                    return low <= datetime.fromisoformat(event["eventTimestamp"]) <= high
                except (KeyError, TypeError, ValueError):
                    return True
            return copy.deepcopy([event for event in self.activity if inside(event)][:int(cap or 50)])
        if a[:3] == ["storage", "blob", "list"] and "--include" in a and (rw.option(a, "--prefix") or "").startswith("receipts/"):
            # PR15 (issue 98): the versions of one receipt blob.
            name = rw.option(a, "--prefix")
            self.log.append(("versions", name, identity, side))
            short = name.split("/", 2)[2]
            return [{"name": name, "versionId": version, "isCurrentVersion": index == len(self.versions(short)) - 1}
                    for index, (version, _) in enumerate(self.versions(short))]
        if a[:3] == ["storage", "blob", "download"] and (rw.option(a, "--name") or "").startswith("receipts/") and "--version-id" in a:
            name, version = rw.option(a, "--name"), rw.option(a, "--version-id")
            self.log.append(("read-version", name, version))
            content = dict(self.versions(name.split("/", 2)[2]))[version]
            if content is None:
                raise context.WorkflowError("azure-error", "CLI request failed")
            Path(rw.option(a, "--file")).write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
            return None
        if a[:2] == ["vm", "get-instance-view"]:
            self.log.append(("instance-view",))
            status = {"code": "PowerState/" + (self.power or "deallocated")}
            if self.deallocated_at:
                status["time"] = self.deallocated_at
            provisioning = {"code": "ProvisioningState/succeeded"}
            if self.provisioned_at:
                provisioning["time"] = self.provisioned_at
            return {"instanceView": {"statuses": [provisioning, status]}}
        return super().az(*args, target=target, identity=identity, side=side, timeout=timeout)

    def versions(self, short):
        if short in self.receipt_versions:
            return self.receipt_versions[short]
        if short in self.records:
            return [("2026-11-30T10:30:00.1234567Z", self.records[short])]
        return []

    # ------------------------------------------------------------ local HTTP fakes (Retail Prices, subscription read)

    def start_http(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        server.world = self
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
        self.addCleanup(stop)
        return "http://127.0.0.1:" + str(server.server_address[1])

    def http_response(self, path):
        if path == "/redirected":
            # A followed redirect lands here and reads Enabled, so it changes the fence result.
            return 200, json.dumps({"state": "Enabled"}).encode(), [], 0
        if path.startswith("/subscriptions/"):
            status, body = self.subscription
            headers = [("Location", self.endpoint + "/redirected")] if 300 <= status < 400 else []
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            return status, payload, headers, self.subscription_delay
        if path.startswith("/prices"):
            return 200, json.dumps({"Items": self.prices, "NextPageLink": None}).encode(), [], 0
        return 404, b"{}", [], 0


class MoveWorld(MoveMixin, rw.RestoreWorld):
    pass


class MoveTeardownWorld(MoveMixin, rw.TeardownWorld):
    pass


__all__ = ["MoveWorld", "MoveTeardownWorld"]
