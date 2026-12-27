"""ph-selftest: ADR self-tests 1-9 for one target (WF-ph-selftest).

Tests 1, 8 and 9 run in the host job, 2, 4 and 7 in the hostless production
job, 3, 5 and 6 in the hostless plan job (test 3 reads the backup account with
the plan identity's Reader on the vault resource group; deploy has no read there). Each test is a function over an injected
transport and returns (result, reason) with result pass, fail or unavailable and
a fixed reason; any exception is fail. Tests 4-7 use the private saved-plan
helpers plan.py uses (terraform._saved_plan and terraform._guard): host_plan
needs a host job and tailnet_plan applies. Tests 5 and 6 plan as ph-plan does.
Tests 4 and 7 make a speculative plan, without a refresh. Test 4 proves a plan
of the tag:pcpilot key, not a live mint, and test 7 a plan of the BillingMonth
budget, not that Azure accepts it (two recorded weakenings).

https://learn.microsoft.com/en-us/rest/api/storageservices/put-block
https://learn.microsoft.com/en-us/rest/api/storageservices/put-block-list
https://learn.microsoft.com/en-us/cli/azure/storage/account#az-storage-account-show
https://learn.microsoft.com/en-us/cli/azure/storage/container-rm#az-storage-container-rm-show
https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command-managed
https://learn.microsoft.com/en-us/azure/azure-monitor/platform/activity-log-schema
"""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import urllib.parse
import urllib.request
import uuid

from . import alerts, azure, backupcheck, config, context, deploy, envelope, ops, plan as planmod, push as pushmod, runcmd, selfref, status, terraform, timeguard

# {test_number: (instance.tfvars.json key, value)}. No fallback key is documented anywhere (P-H).
FALLBACKS = {}
HOST_TESTS, PRODUCTION_TESTS, PLAN_TESTS = (1, 8, 9), (2, 4, 7), (3, 5, 6)
WORKFLOW = "ph-selftest.yml"
# The Status section of each job. The jobs run side by side and an update replaces a whole section.
SECTIONS = {"host": WORKFLOW, "production": "ph-selftest-production.yml", "plan": "ph-selftest-plan.yml"}
KEY_ADDRESS = "module.tailnet.tailscale_tailnet_key.join[0]"
X_MS_VERSION = "2023-11-03"


def now():
    return datetime.now(timezone.utc)


class Transport:
    """Live operations; tests inject a fake with the same methods."""

    def __init__(self, target):
        self.target = target

    def sas(self, permissions, expires):
        return azure.user_delegation_sas(self.target, ops.account(self.target), "backups", expires=expires, now=now(),
                                         permissions=permissions, identity="mint")

    def put(self, url, data, headers):
        request = urllib.request.Request(url, data=data, headers=headers, method="PUT")
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status

    def az(self, *args, identity, side):
        return azure.az(*args, target=self.target, identity=identity, side=side)

    def tailnet_plan(self, *, issue_join_key, environment):
        variables, imports = deploy.tailnet_variables(issue_join_key=issue_join_key)
        identity = "plan" if environment == "plan" else "deploy"
        matcher = planmod.tailnet_environment if environment == "plan" else deploy.tailnet_environment
        with matcher(), planmod.stack_copy("tailnet") as directory:
            planmod.terraform_path()
            (directory / "imports.tf").write_text(imports, encoding="ascii")
            if identity == "plan":
                planmod.init(directory, "tailnet", self.target, "vault")
                # Not speculative: without a refresh the provider never reads the settings, so no scope for them is tested.
                return _guarded(planmod.saved(directory, variables, self.target, "vault"))
            deploy._init(directory, "tailnet", self.target, "vault")
            return _speculative(directory, variables, self.target, identity, "vault")

    def host_plan(self):
        with deploy.host_stack(self.target) as directory:
            state = json.loads(terraform.tf(directory, "show", "-json", target=self.target, identity="deploy", side="target"))
            vm = [r for r in terraform.state_resources(state) if terraform._vm_resource(r)]
            variables = config.load_host_variables(self.target)
            if "allowed_vm_sizes" in variables:
                # The size in the state, not azure.vm_show: that needs a host job, and this job has none.
                size = azure.live_size((vm[0]["values"].get("body") or {}).get("properties") or {}) if vm else None
                variables = deploy.sized(variables, size)
            variables = dict(variables, billing_month_verified=True, allow_disk_destroy=False,
                             source_repository=selfref.verify()["workflow_repository"])
            if vm:
                tags = vm[0].get("values", {}).get("tags") or {}
                variables.update(bootstrap_custom_data=terraform.stored_custom_data(state), bootstrap_render_for_new_vm=False,
                                 protocol_tags=azure.live_tags(tags))
            else:
                variables.update(bootstrap_custom_data=None, bootstrap_render_for_new_vm=True, protocol_tags={})
            return _speculative(directory, variables, self.target, "deploy", "target")

    def echo_check(self, value, name):
        """(what Azure answered, the result of the script) for a command with value as its protected parameter."""
        answers = []
        result = runcmd.RunCommand(self.target, name).run([runcmd.ECHO_CHECK], protected=envelope.Ciphertext(value), answers=answers)
        return answers, result

    def activity(self, start):
        host = config.host(self.target)
        return azure.activity_log(host["subscription_id"], host["resource_group_name"], start, now())

    def vm(self):
        return azure.vm_show(self.target)

    def receipts(self):
        names = deploy.record_names(self.target)
        return [(name, deploy.read_record(self.target, name)) for name in names if re.fullmatch(r"sas-[A-Za-z0-9_-]+\.json", name)]

    def scan(self, vm):
        return deploy.port_scan(deploy.public_ip(self.target, vm))


def _speculative(directory, variables, target, identity, side):
    return _guarded(terraform._saved_plan(directory, variables, target=target, identity=identity, side=side, speculative=True))


def _guarded(saved):
    try:
        terraform._guard(saved)
        return saved.data
    finally:
        saved.close()


def _changes(data, kind):
    return [r for r in data.get("resource_changes", []) if r.get("type") == kind]


# ---------------------------------------------------------------- tests

def test1(transport):
    # A dummy, not a secret: random hex digits, so that JSON changes no character. The bytes before them are the form that
    # runcmd accepts. dummy is what the parameter ends with after base64. No reason below may contain it.
    dummy = secrets.token_hex(24)
    value = base64.b64decode(base64.b64encode(b"age-encryption.org/v1\n--") + dummy.encode("ascii"))
    name, start = runcmd.ECHO_CHECK + "-" + uuid.uuid4().hex, now() - timedelta(minutes=5)
    answers, result = transport.echo_check(value, name)
    if dummy in json.dumps(answers):
        return "fail", "the answer of Azure shows a protected parameter"
    output = result.stdout.split()
    if result.exit_code or len(output) != 2 or output[0] != hashlib.sha256(dummy.encode("ascii")).hexdigest() or output[1] not in ("0", "1"):
        return "fail", "the search on the server did not end"
    if output[1] == "0":
        return "fail", "/var/lib/waagent on the server shows a protected parameter"
    # The log is late, so it proves something only when it shows that this command was created (as azure._read_watermarks).
    for attempt in range(azure.WATERMARK_READS):
        if attempt:
            deploy.sleep(azure.WATERMARK_INTERVAL)
        events = transport.activity(start)
        if dummy in json.dumps(events):
            return "fail", "the Activity Log shows a protected parameter"
        if any(operation.endswith("/runcommands/write") and state == "succeeded" and resource.endswith("/runcommands/" + name)
               for operation, state, _, resource, *_ in map(azure._event_fields, events)):
            return "pass", "no echo of a protected parameter in the answer of Azure, the Activity Log or /var/lib/waagent"
    return "unavailable", "no echo in the answer of Azure or on the server, but the Activity Log did not show the command within 20 minutes"


def test2(transport):
    run, attempt, _ = context.stamp()
    if ops.fence_pending(transport.target):
        # 6.3: no fresh source SAS while this target's vault fence is pending; refuse before any mint.
        return "fail", "vault-fence-pending: " + ops.fence_pending_guidance(transport.target)
    # One account value mints the SAS and builds the URL (the vault-move selector).
    storage_account = ops.account(transport.target)
    sas = transport.sas("cw", now() + timedelta(minutes=15))
    url = "https://" + storage_account + ".blob.core.windows.net/backups/selftest/" + transport.target + "-" + run + "-" + attempt + ".bin"
    block = base64.b64encode(b"sf-selftest-block-0001").decode("ascii")
    headers = {"x-ms-version": X_MS_VERSION}
    first = transport.put(url + "?comp=block&blockid=" + urllib.parse.quote(block, safe="") + "&" + sas, b"sf-selftest", headers)
    body = ("<?xml version=\"1.0\" encoding=\"utf-8\"?><BlockList><Latest>" + block + "</Latest></BlockList>").encode()
    second = transport.put(url + "?comp=blocklist&" + sas, body, dict(headers, **{"Content-Type": "application/xml"}))
    return ("pass", "put block and put block list returned 201") if (first, second) == (201, 201) else ("fail", "upload not created")


def test3(transport):
    storage_account = ops.account(getattr(transport, "target", None))
    account = transport.az("storage", "account", "show", "--name", storage_account, identity="plan", side="vault")
    container = transport.az("storage", "container-rm", "show", "--storage-account", storage_account, "--name", "backups",
                             identity="plan", side="vault")
    days = account["immutableStorageWithVersioning"]["immutabilityPolicy"]["immutabilityPeriodSinceCreationInDays"]
    enabled = container["immutableStorageWithVersioning"]["enabled"]
    if days == 30 and enabled is True:
        return "pass", "container inherits 30-day version-level immutability"
    return "fail", "retention inheritance not shown"


def test4(transport):
    data = transport.tailnet_plan(issue_join_key=True, environment="production")
    keys = [r for r in _changes(data, "tailscale_tailnet_key") if r.get("address") == KEY_ADDRESS]
    if len(keys) == 1 and (keys[0]["change"].get("after") or {}).get("tags") == ["tag:pcpilot"]:
        return "pass", "speculative plan of the tag:pcpilot key (not a live mint)"
    return "fail", "key for tag:pcpilot not planned"


def _plan_identity(transport, kind):
    changes = _changes(transport.tailnet_plan(issue_join_key=False, environment="plan"), kind)
    if len(changes) != 1:
        return "fail", kind + " not planned"
    # The provider reads a setting that Tailscale leaves out as "", 0 or false. That shows only where another value is configured.
    before, after = changes[0]["change"].get("before"), changes[0]["change"].get("after") or {}
    # Only a mocked plan (check-mock-plans.py) has no live values: the import blocks always give them.
    left_out = [] if before is None else sorted(key for key, value in after.items() if value and not before.get(key))
    if left_out:
        return "fail", "Tailscale left out, or has another value than your configuration: " + ", ".join(left_out)
    return "pass", kind + " planned under the plan identity"


def test5(transport):
    return _plan_identity(transport, "tailscale_acl")


def test6(transport):
    return _plan_identity(transport, "tailscale_tailnet_settings")


def test7(transport):
    data = transport.host_plan()
    budgets = _changes(data, "azurerm_consumption_budget_subscription")
    if len(budgets) == 1 and (budgets[0]["change"].get("after") or {}).get("time_grain") == "BillingMonth":
        return "pass", "speculative plan of the BillingMonth budget (Azure was not asked)"
    return "fail", "BillingMonth budget not planned"


def _renewal_due(target, vm, values):
    """From when on ph-ops renews the credential of a deployment, until it had time for a run that may do it; else None.

    The rule of ops.remint: it waits until the newest credential of this VM ends within REMINT_BELOW, but it replaces it at
    once when a receipt of the last 7 days is not for this VM and recipient. It does so only from 07:00 to 23:00 local time,
    like the catch-up backup, so it can need CATCH_UP longer.
    """
    try:
        recent = [value for value in values if now() - timeguard.instant(value["minted_at"]) <= timedelta(days=7)]
        times = [(*ops.sas_receipt_times(value, target, vm, now()), value) for value in recent]
        _, expiry, newest = max(times, key=lambda entry: entry[0])
    except (KeyError, TypeError, ValueError):
        return None
    due = expiry - ops.REMINT_BELOW
    return due if newest.get("writer") != "ph-ops" and now() <= due + backupcheck.CATCH_UP else None


def test8(transport):
    # The read SAS proves mint works; it is never printed, logged or kept.
    token = transport.sas("r", now() + timedelta(minutes=5))
    if not isinstance(token, str) or not token:
        return "fail", "mint unavailable"
    del token
    vm = transport.vm()
    values = [value for _, value in transport.receipts()]
    result, reason = _ops_canary(transport.target, vm, values)
    due = _renewal_due(transport.target, vm, values) if result == "fail" else None
    if due is not None:
        return "unavailable", ("the newest backup credential is from a deployment or a move; ph-ops renews it in its first run after "
                               + due.strftime("%Y-%m-%d %H:%M") + " UTC that is between 07:00 and 23:00 server time; run this again after that run")
    return result, reason


def _ops_canary(target, vm, values):
    expected = envelope.fingerprint(vm["tags"]["sf-delivery-recipient"].split(";vm=", 1)[0])
    newest = None
    for value in values:
        if value.get("writer") != "ph-ops":
            continue  # ph-deploy receipts and receipts without a writer are not ph-ops canary evidence
        minted = timeguard.instant(value["minted_at"])
        if newest is None or minted > newest[0]:
            newest = (minted, value)
    if newest is None:
        return "fail", "no ph-ops SAS receipt"
    minted, value = newest
    if value.get("canary") is not True:
        return "fail", "latest ph-ops SAS receipt records no canary upload"
    if (value.get("target") != target or value.get("vm_id") != vm["id"] or value.get("vm_guid") != vm["vmId"]
            or value.get("recipient_fp") != expected or not timedelta(0) <= now() - minted <= timedelta(days=7)
            or not now() <= timeguard.instant(value["expires_at"]) <= minted + timedelta(days=7)):
        return "fail", "latest SAS receipt not bound to this VM and recipient within 7 days"
    return "pass", "mint works; latest ph-ops SAS receipt binds a canary upload"


def test9(transport):
    try:
        return "pass", transport.scan(transport.vm())
    except context.WorkflowError as exc:
        return "fail", deploy.reason_of(exc)


TESTS = {1: test1, 2: test2, 3: test3, 4: test4, 5: test5, 6: test6, 7: test7, 8: test8, 9: test9}


def evaluate(numbers, transport):
    results = {}
    for number in numbers:
        try:
            result = TESTS[number](transport)
            if (not isinstance(result, tuple) or len(result) != 2 or result[0] not in ("pass", "fail", "unavailable")
                    or not isinstance(result[1], str)):
                raise ValueError()
        except Exception:
            result = ("fail", "error or malformed response")
        results[number] = result
    return results


def report(target, results, job, *, lines=None):
    """Alerts per failed test; prints the lines, and writes summary and Status unless lines is the host job's list."""
    run, attempt, _ = context.stamp()
    # The sections of the three jobs can come from different runs.
    own = ["self-tests of the job " + job + ": run " + run + ", attempt " + attempt]
    for number, (result, reason) in sorted(results.items()):
        own.append("test " + str(number) + ": " + result + ": " + reason)
        if result == "fail":
            kind = "port-scan-open" if number == 9 and reason == "port-scan-open" else "selftest-failed"
            try:
                alerts.open_or_update(kind, target, str(number), kind + ": " + target,
                                      "ph-selftest test " + str(number) + " failed: " + reason)
            except Exception:
                own.append("alert for test " + str(number) + " failed")
    text = "\n".join(own)
    print(text)
    if lines is None:
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as stream:
                stream.write(planmod.redact(text) + "\n")
        try:
            status.update(SECTIONS[job], target, planmod.redact(text))
        except Exception:
            print("Status section write failed")
    else:
        lines.extend(own)  # deploy.Job.finish writes them
    return [number for number, (result, _) in results.items() if result == "fail"]


def _hostless(numbers, job, transport=None):
    target = os.environ.get("SF_TARGET", "")
    target_status = config.target(target).get("status")
    if target_status != "active":  # these two jobs do not need the resolve job
        raise config.inactive(target, target_status)
    results = evaluate(numbers, transport or Transport(target))
    failed = report(target, results, job)
    flips = [number for number in failed if number in FALLBACKS]
    mandatory = any(number not in FALLBACKS for number in failed)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as stream:
        stream.write("flips=" + " ".join(str(n) for n in flips) + "\nmandatory=" + str(mandatory).lower() + "\n")
    return results


def production(transport=None):
    return _hostless(PRODUCTION_TESTS, "production", transport)


def plan(transport=None):
    return _hostless(PLAN_TESTS, "plan", transport)


def host(transport=None):
    deploy.install_signal_handler()
    job = deploy.Job(os.environ.get("SF_TARGET", ""), WORKFLOW)
    outcome = {}

    def body(job):
        t = job.target
        context.require_host(t)
        vm = azure.vm_show(t)
        if vm is None:
            raise context.WorkflowError("invalid-state", "vm-absent")
        deploy.prepare(job, vm)
        deploy.host_guard(job, vm, allow_restore=False)
        outcome.update(evaluate(HOST_TESTS, transport or Transport(t)))
        failed = report(t, outcome, "host", lines=job.lines)
        if failed:
            raise context.WorkflowError("selftest-failed", "host tests " + " ".join(str(n) for n in failed))
    deploy.run_job(job, body)
    return outcome


def flip(number):
    if number not in FALLBACKS:
        raise context.WorkflowError("refused", "no documented fallback")
    with open(Path(os.environ["RUNNER_TEMP"]) / "sf-selftest-flips", "a", encoding="ascii") as stream:
        stream.write(str(number) + "\n")


def push():
    path = Path(os.environ["RUNNER_TEMP"]) / "sf-selftest-flips"
    if not path.exists():
        print("no fallback flips")
        return None
    numbers = sorted({int(line) for line in path.read_text(encoding="ascii").split()})
    if any(number not in FALLBACKS for number in numbers):
        raise context.WorkflowError("refused", "no documented fallback")
    values = config.load("config/instance.tfvars.json")
    for number in numbers:
        key, value = FALLBACKS[number]
        values[key] = value
    run = context.stamp()[0]
    text = json.dumps(values, indent=2) + "\n"
    pushmod.push_branch("sf/selftest-" + run, {"config/instance.tfvars.json": text})
    print("fallback flips pushed for tests " + " ".join(str(n) for n in numbers))
    return text


def fail():
    print("mandatory self-test failed")
    raise SystemExit(1)

