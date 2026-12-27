"""Offline reusable planning acceptance: real CLI, local HTTP and POSIX stubs."""

import ast
import base64
import copy
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
import unittest
from unittest import mock
import urllib.parse
import urllib.request

import yaml

import cost_fixture
import host_state_fixture as host_state
from test_sfwf_config import FakeAPITestCase, guid, target_config
from test_sfwf_stdlib import ROOT, TOOLS
from sfwf import alerts, azure, callers, claims, config, context, gate, install, plan, selfref, squat, status, terraform
import workflow_policy

BASE, HEAD, PIN, NEW = (c * 40 for c in "bcad")
CUSTOM = "private-existing-custom-data"
CLOCK = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
LIVE = json.loads((TOOLS / "tests/fixtures/tailnet-import/live.json").read_text())

# A real subprocess binary writes its initialized backend cache, so _saved_plan's
# second init tests the merged location-cache behavior rather than mocking it.
TF_STUB = r'''
import hashlib, json, os, pathlib, sys
args = sys.argv[1:]
if args[0] == 'version':
    print(json.dumps({'terraform_version':os.environ['TF_VERSION']})); sys.exit()
directory = pathlib.Path(args.pop(0).split('=',1)[1])
stack = directory.name
record = {'kind':'terraform', 'argv':args, 'directory':str(directory), 'binary':sys.argv[0],
 'env':{k:v for k,v in os.environ.items() if k.startswith(('ARM_', 'TAILSCALE_'))}}
if args[0] == 'init':
    backend = dict(a[len('-backend-config='):].split('=',1) for a in args if a.startswith('-backend-config='))
    cache = directory/'.terraform/terraform.tfstate'; cache.parent.mkdir(exist_ok=True)
    cache.write_text(json.dumps({'backend':{'type':'azurerm','config':backend}}))
    record['backend']=backend
if args[0] == 'plan':
    values=json.loads(pathlib.Path(next(a.split('=',1)[1] for a in args if a.startswith('-var-file='))).read_text())
    record['variables']=values
    tree=directory.parents[1]
    record['files']={str(p.relative_to(tree)):hashlib.sha256(p.read_bytes()).hexdigest() for p in tree.rglob('*') if p.is_file() and '.terraform' not in p.parts}
    action=json.loads(os.environ.get('PLAN_ACTIONS','{}')).get(stack,['no-op'])
    live=json.loads(os.environ['LIVE'])
    if stack == 'tailnet' and values['policy'] == live['policy'] and 'PASS2_ACTIONS' in os.environ:
        action=json.loads(os.environ['PASS2_ACTIONS'])
    if stack == 'tailnet':
        changes=[]
        for typ, field, before, after in [('tailscale_acl','acl',live['policy'],values['policy']),
            ('tailscale_tailnet_settings',None,live['settings'],values['settings']),
            ('tailscale_dns_preferences','magic_dns',live['magic_dns'],values['magic_dns'])]:
            changes.append({'address':'module.tailnet.'+typ+'.this','type':typ,'change':{'actions':action,
                'before':{field:before} if field else before, 'after':{field:after} if field else after}})
    elif stack == 'host':
        raw=values['bootstrap_custom_data']
        after={'type':'Microsoft.Compute/virtualMachines@2024-11-01', 'tags':values['protocol_tags'],
            'replace_triggers_external_values':[hashlib.sha256(('|'+(raw or '')).encode()).hexdigest()]}
        before=dict(after)
        if raw is not None:
            before['replace_triggers_external_values']=next(r for m in json.loads(os.environ['STATE'])['values']['root_module']['child_modules']
                for r in m['resources'] if r['address']==os.environ['VM_ADDRESS'])['values']['replace_triggers_external_values']
        changes=[{'address':os.environ['VM_ADDRESS'],'type':'azapi_resource','change':{'actions':action,'before':before,'after':after}}]
    else:
        typ='azurerm_storage_container_immutability_policy' if os.environ.get('BAD_TRUST') else 'terraform_data'
        changes=[{'address':'module.trust.fixture','type':typ,'change':{'actions':action, 'before':{}, 'after':{'fixture':True} if typ!='terraform_data' else {}}}]
    if os.environ.get('SENSITIVE_PLAN'):
        changes[0]['change']['before']['private']='sensitive-attribute-value'
        changes[0]['address'] += '/subscriptions/'+os.environ['GUID']+'/private'
    data={'resource_changes':changes}
    pathlib.Path(next(a.split('=',1)[1] for a in args if a.startswith('-out='))).write_text(json.dumps(data))
if args[:2] == ['show','-json']:
    if len(args)>2:print(pathlib.Path(args[-1]).read_text())
    else: print(os.environ['STATE'])
with open(os.environ['STUB_LOG'],'a') as f:f.write(json.dumps(record)+'\n')
'''
AZ_STUB = r'''
import json, os, sys
args=sys.argv[1:]
with open(os.environ['STUB_LOG'],'a') as f:f.write(json.dumps({'kind':'az','argv':args})+'\n')
if args[:2]==['vm','list']:print(os.environ.get('VMS','[]'))
elif args[:2]==['account','get-access-token']:print(json.dumps({'accessToken':'fixture'}))
elif args[:2]!=['login','--service-principal']:sys.exit(9)
'''


def cli():
    spec = importlib.util.spec_from_file_location("ph_readonly_cli", TOOLS / "sf-workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def canonical(caller, target="a", sha=PIN):
    return (callers.header(caller) + f"  target-{target}:\n    if: inputs.target == '' || inputs.target == '{target}'\n    permissions:\n      contents: read\n"
            + f"    uses: {callers.SOURCE}/.github/workflows/{caller}@{sha} # v0.1.0\n    with:\n      target: {target}\n"
            + "".join(f"      {k}: {v}\n" for k, v in callers.WITH[caller]))


def plain(caller="ph-plan.yml", sha=PIN):
    return f"name: fixture\non: workflow_dispatch\npermissions: {{}}\njobs:\n  run:\n    uses: {callers.SOURCE}/.github/workflows/{caller}@{sha} # v0.1.0\n"


def check_shape(case, workflow, main_job, timeout):
    path = ROOT / ".github/workflows" / workflow
    text = path.read_text()
    data = yaml.load(text, Loader=yaml.BaseLoader)
    case.assertEqual(data["permissions"], {})
    case.assertEqual(set(data["on"]), {"workflow_call"})
    inputs = data["on"]["workflow_call"]["inputs"]
    case.assertEqual(set(inputs), {"environment", "nonce", "probe_only"})
    case.assertEqual({k: v["type"] for k, v in inputs.items()}, dict(environment="string", nonce="string", probe_only="boolean"))
    case.assertEqual(inputs["probe_only"]["default"], "false")
    latch = workflow != "ph-tailnet-import.yml"
    case.assertEqual(set(data["jobs"]), {"probe", main_job} | ({"latch"} if latch else set()))
    fragment = yaml.load((TOOLS.parent / "workflows/self-checkout.yml").read_text(), Loader=yaml.BaseLoader)
    for name, job in data["jobs"].items():
        with case.subTest(job=name):
            oidc = name == "probe" or workflow != "ph-host-monitor.yml" and name == main_job
            env = dict(SF_JOB_KIND="probe" if name == "probe" else "hostless", SF_IDENTITIES="plan" if oidc and workflow != "ph-host-monitor.yml" else "",
                       SF_WORKFLOW=workflow, GITHUB_TOKEN="${{ github.token }}")
            if name == "probe":env["SF_NONCE"] = "${{ inputs.nonce }}"
            case.assertEqual(job["env"], env)
            permissions = {"contents": "read", "statuses": "read" if name != "latch" else "write"}
            if oidc:permissions["id-token"] = "write"
            if name == main_job:
                permissions.update(actions="write" if workflow == "ph-host-monitor.yml" else "read", issues="write")
                if workflow != "ph-host-monitor.yml":permissions["pull-requests"] = "read"
            case.assertEqual(job["permissions"], permissions)
            case.assertEqual(job.get("environment"), ("${{ inputs.environment }}" if name == "probe" else "plan") if oidc else None)
            case.assertEqual(job["if"], "${{ inputs.probe_only }}" if name == "probe" else "${{ !inputs.probe_only }}")
            case.assertNotIn("needs", job)
            case.assertEqual(job["runs-on"], "ubuntu-24.04")
            case.assertEqual(job["timeout-minutes"], str(5 if name in ("probe", "latch") else timeout))
            opening = fragment if oidc else fragment[:2]
            command = "print-claims" if name == "probe" else "gate-latch" if name == "latch" else {"plan": "plan", "import": "tailnet-import", "monitor": "monitor"}[main_job]
            commands = (["install terraform"] if name == main_job and oidc else []) + [command]
            case.assertEqual(job["steps"], opening + [{"run": workflow_policy.CLI + c} for c in commands])
            case.assertEqual(job.get("concurrency"), workflow_policy.MONITOR_GROUP if name == "monitor" else None)
    case.assertNotIn("concurrency", data)
    case.assertEqual(workflow_policy.check(path, root=ROOT), [])


class ReadonlyTestCase(FakeAPITestCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log = self.root / "calls.jsonl"
        self.log.touch()
        self.summary_path = self.root / "summary"
        self.summary_path.touch()
        self.bin = self.root / "sf-bin"
        self.bin.mkdir()
        self.decoy = self.root / "decoy"
        self.decoy.mkdir()
        for path, script in ((self.bin / "terraform", TF_STUB), (self.decoy / "az", AZ_STUB), (self.decoy / "terraform", "raise SystemExit(99)\n")):
            path.write_text("#!" + sys.executable + "\n" + script)
            path.chmod(0o755)
        self.files = {BASE: {}, HEAD: {}}
        self.overrides, self.issues, self.runs, self.run_jobs = {}, [], [], {}
        self.compare_status, self.pr_files = "ahead", []
        self.unseen = set()  # paths that no commit on main ever touched
        self.live = copy.deepcopy(LIVE)
        target = target_config()
        target["status"] = "active"
        target["resource_group_name"] = "rg-a"
        self.instance = dict(prefix="fixture", location="westeurope", vault_subscription_id=guid(1), vault_tenant_id=guid(2), target_tenant_id=guid(2),
            targets={"a": {k: target[k] for k in ("subscription_resource_id", "resource_group_name", "location")}}, role_home_target="a",
            operator_object_id=guid(8), state_account_name="sfstate", sub_claim_prefix="fixture", workflow_refs={}, pilot_end_date="2027-01-01T00:00:00Z",
            mode="hardening", hardening_applied=False, non_operator_login=None, isolation_destinations=["example-instance:443"], daily_run_hours=2,
            tailnet_operator_login="operator@example.com",
            monthly_credit=100, pilot_monthly_cap=30, headroom=50, billing_period_start_day=1)
        host = dict(name="a", vm_size="Standard_B2as_v2", location="westeurope", apps={"fixture": "v1"}, resource_group_name="rg-a", subscription_resource_id="/subscriptions/" + guid(1), tenant_id=guid(2))
        backend = dict(storage_account_name="sfstate", resource_group_name="rg-vault", subscription_id=guid(1), tenant_id=guid(2))
        # Issue 130: bootstrap.json operator_login is the bare GitHub login; the tailnet operator is instance tailnet_operator_login.
        bootstrap = dict(operator_login="octocat", backends={key: dict(backend, key=key + ".tfstate") for key in ("tailnet", "host-a", "trust")})
        initial = {"config/instance.tfvars.json": self.instance, "config/targets/a.json": target, "config/host-a.tfvars.json": host, "bootstrap.json": bootstrap,
                   "config/tailnet/import.json": dict(version=1, imports={"module.tailnet." + t + ".this": identity for t, identity in (("tailscale_acl", "acl"), ("tailscale_tailnet_settings", "tailnet_settings"), ("tailscale_dns_preferences", "dns_preferences"))}, settings=self.live["settings"], magic_dns=True),
                   "config/receipts/rulesets.json": {"gate_sha": PIN, "source_repository_id": 1}}
        for path, value in initial.items():self.put(BASE, path, value)
        self.put(BASE, "config/tailnet/policy.hujson", self.live["policy"])
        self.put(BASE, ".github/CODEOWNERS", "* owner\n")
        for caller in callers.CALLERS:self.put(BASE, ".github/workflows/" + caller, canonical(caller))
        for caller in ("ph-plan.yml", "ph-deploy.yml", "ph-host-monitor.yml", "ph-restore.yml", "ph-move.yml"):
            self.put(BASE, ".github/workflows/" + caller, plain(caller, NEW))
        self.files[HEAD] = copy.deepcopy(self.files[BASE])
        self.event = dict(repository=dict(default_branch="main"), number=7, pull_request=dict(base=dict(ref="main", sha=BASE), head=dict(sha=HEAD, ref="feature", repo=dict(full_name="example-org/example-instance"))))
        self.event_path = self.root / "event.json"
        self.event_path.write_text(json.dumps(self.event))
        self.workflow = "ph-plan.yml"
        self.clock_patch = mock.patch.object(plan, "now", return_value=CLOCK)
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)
        self.previous_history = gate.HISTORY
        self.addCleanup(gate.register_history, self.previous_history)
        gate.register_history(lambda *a: True)
        azure.LOGINS.clear()
        self.addCleanup(azure.LOGINS.clear)
        clearance = gate.format_clearance(mode="operator-only", anchor=BASE, ruleset_id=None, gate_sha=None, cleared_at="2026-12-01T00:00:00Z")
        values = dict(PATH=str(self.decoy) + os.pathsep + os.environ["PATH"], RUNNER_TEMP=str(self.root), STUB_LOG=str(self.log),
                      TF_VERSION=(ROOT / ".terraform-version").read_text().strip(), LIVE=json.dumps(self.live), VM_ADDRESS=terraform.VM_ADDRESS,
                      GUID=guid(8), STATE=json.dumps(host_state.state(host_state.vm(CUSTOM), host_state.invariants(CUSTOM))),
                      GITHUB_EVENT_PATH=str(self.event_path), GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_SHA=BASE, GITHUB_REF="refs/heads/main",
                      GITHUB_RUN_ID="999", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="plan", GITHUB_ENV=str(self.root / "env"), GITHUB_OUTPUT=str(self.root / "output"),
                      GITHUB_STEP_SUMMARY=str(self.summary_path), GITHUB_SERVER_URL="https://github.com", SF_GATE_CLEARANCE=clearance,
                      SF_WORKFLOW=self.workflow, SF_JOB_KIND="hostless", SF_IDENTITIES="plan", ACTIONS_ID_TOKEN_REQUEST_URL=self.base + "/oidc", ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture")
        patch = mock.patch.dict(os.environ, values)
        patch.start()
        self.addCleanup(patch.stop)
        self.job_context()
        self.respond = self.serve
        patch = mock.patch.object(install, "install", return_value=self.bin / "terraform")
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(plan, "PRICES_ENDPOINT", self.base + "/prices")
        patch.start()
        self.addCleanup(patch.stop)
        original = urllib.request.OpenerDirector.open
        outer = self
        def local_only(opener, request, *args, **kwargs):
            url = request.full_url if isinstance(request, urllib.request.Request) else request
            outer.assertEqual(urllib.parse.urlsplit(url).hostname, "127.0.0.1", url)
            return original(opener, request, *args, **kwargs)
        patch = mock.patch.object(urllib.request.OpenerDirector, "open", local_only)
        patch.start()
        self.addCleanup(patch.stop)
        self.cost_patches = []
        spent = {"properties": {"columns": [{"name": "PreTaxCost"}], "rows": [[10]]}}
        for name, answer in (("query", lambda t, body: spent), ("forecast", lambda t, body: cost_fixture.forecast(body, 20))):
            patch = mock.patch.object(plan.cost, name, side_effect=answer)
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, sha, path, value):
        self.files[sha][path] = value if isinstance(value, bytes) else (value if isinstance(value, str) else json.dumps(value)).encode("ascii")

    def value(self, path, sha=BASE):
        return json.loads(self.files[sha][path])

    def job_context(self, workflow=None, sha=PIN, repository=callers.SOURCE):
        self.workflow = workflow or self.workflow
        value = dict(workflow_repository=repository, workflow_sha=sha, workflow_file_path=".github/workflows/" + self.workflow,
                     workflow_ref=f"{repository}/.github/workflows/{self.workflow}@{sha}")
        os.environ["SF_JOB_CONTEXT"] = json.dumps(value)
        os.environ["SF_WORKFLOW"] = self.workflow
        self.put(BASE, "config/tailnet/federation.json", {"sf-plan-fixture": dict(environment="plan", job_workflow_ref=value["workflow_ref"], client_id="fixture-client", audience="fixture-audience")})
        self.files[HEAD]["config/tailnet/federation.json"] = self.files[BASE]["config/tailnet/federation.json"]

    def event_name(self, name):
        os.environ["GITHUB_EVENT_NAME"] = name
        self.event_path.write_text(json.dumps(self.event))

    def serve(self, method, path, body):
        parsed = urllib.parse.urlsplit(path)
        route, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if path in self.overrides:return self.overrides[path]
        if route in self.overrides:return self.overrides[route]
        root = "/repos/example-org/example-instance"
        def page(values):
            start = (int(query.get("page", ["1"])[0]) - 1) * 100
            return values[start:start + 100]
        if route == "/oidc":
            job = json.loads(os.environ["SF_JOB_CONTEXT"])
            value = dict(aud=claims.AUDIENCE, job_workflow_ref=job["workflow_ref"], job_workflow_sha=job["workflow_sha"], environment="plan")
            token = "e30." + base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=") + ".fixture"
            return 200, {"value": token}
        if route == "/prices":return 200, {"Items": [dict(retailPrice=.1, currencyCode="USD", unitOfMeasure="1 Hour")]}
        if route in (root, "/repos/" + callers.SOURCE):return 200, dict(default_branch="main")
        if route == root + "/git/ref/heads/main":return 200, dict(object=dict(sha=BASE))
        if route.startswith("/repos/" + callers.SOURCE + "/compare/"):return 200, dict(status=self.compare_status)
        if route.startswith(root + "/contents/"):
            name = route[len(root + "/contents/"):]
            value = self.files.get(query.get("ref", [BASE])[0], {}).get(name)
            return (200, value) if value is not None else (404, {})
        if route.startswith(root + "/git/trees/"):
            sha = route.rsplit("/", 1)[1]
            if sha not in self.files:return 404, {}
            return 200, dict(truncated=False, tree=[dict(path=p, type="blob", sha=hashlib.sha1(v).hexdigest()) for p, v in self.files[sha].items()])
        if route.startswith(root + "/git/blobs/"):
            sha = route.rsplit("/", 1)[1]
            matches = [v for files in self.files.values() for v in files.values() if hashlib.sha1(v).hexdigest() == sha]
            return (200, dict(encoding="base64", content=base64.b64encode(matches[0]).decode())) if matches else (404, {})
        if route == root + "/compare/" + BASE + "..." + HEAD:return 200, dict(files=self.pr_files, status="ahead")
        if route.startswith(root + "/compare/"):return 200, dict(status="identical", merge_base_commit=dict(sha=BASE))
        if route.endswith("/statuses"):return 200, []
        if route == root + "/commits":return 200, [] if query.get("path", [""])[0] in self.unseen else [dict(sha=BASE)]
        if route == root + "/actions/runs":
            runs = self.runs
            if "status" in query:runs = [r for r in runs if r["status"] == query["status"][0]]
            return 200, dict(workflow_runs=page(runs))
        if route.endswith("/jobs"):
            run_id = int(route.split("/")[-2])
            jobs = self.run_jobs.get(run_id, [])
            if query.get("filter") == ["latest"]:
                newest = max((j.get("run_attempt", 1) for j in jobs), default=1)
                jobs = [j for j in jobs if j.get("run_attempt", 1) == newest]
            return 200, dict(jobs=page(jobs))
        if route.endswith("/dispatches") and method == "POST":return 204, b""
        if route.endswith("/cancel") and method == "POST":return 202, {}
        if route == "/graphql":return 200, {"data": {"pinIssue": {"issue": {"id": "fixture"}}}}
        if route == root + "/issues":
            if method == "GET":return 200, copy.deepcopy(self.issues)
            issue = dict(body, number=len(self.issues) + 1, user={"login": "github-actions[bot]"}, node_id="fixture")
            self.issues.append(issue)
            return 201, issue
        if route.startswith(root + "/issues/"):
            number = int(route.rsplit("/", 1)[1])
            self.issues[number - 1].update(body)
            return 200, self.issues[number - 1]
        return 404, {}

    def run_cli(self, command="plan"):
        with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
            result = cli().main([command])
        self.error = err.getvalue()
        self.output = self.summary_path.read_text()
        return result

    def records(self, kind=None):
        records = [json.loads(s) for s in self.log.read_text().splitlines()]
        return [r for r in records if kind is None or r["kind"] == kind]

    def alerts_of(self, kind):
        return [i for i in self.issues if i.get("body", "").startswith("<!-- sf-alert kind=" + kind + " ")]

    def reset(self):
        self.log.write_text("")
        self.calls.clear()
        self.issues.clear()
        self.summary_path.write_text("")
        azure.LOGINS.clear()


class PlanTests(ReadonlyTestCase):
    def test_workflow_shapes(self):
        check_shape(self, "ph-plan.yml", "plan", 120)

    def test_refused_before_login(self):
        for event in ("schedule", "workflow_dispatch", "pull_request"):
            with self.subTest(event=event):
                self.reset()
                os.environ["GITHUB_REF"] = "refs/heads/feature"
                self.event["pull_request"]["base"]["ref"] = "feature"
                self.event_name(event)
                self.assertEqual(self.run_cli(), 1)
                self.assertEqual(self.records(), [])
                self.assertEqual(self.issues, [])
                self.assertFalse(any("oidc" in p for _, p, _, _ in self.calls))

    def test_credentials_from_trusted_base(self):
        self.assertEqual(self.run_cli(), 0, self.error)
        logins = [r for r in self.records("az") if r["argv"][0] == "login"]
        self.assertEqual(len(logins), 2)
        for login in logins:
            self.assertEqual(login["argv"][login["argv"].index("--username") + 1], guid(3))
            self.assertEqual(login["argv"][login["argv"].index("--tenant") + 1], guid(2))
        for record in self.records("terraform"):
            self.assertEqual(record["env"]["ARM_SUBSCRIPTION_ID"], guid(1))
        vm = next(r["argv"] for r in self.records("az") if r["argv"][:2] == ["vm", "list"])
        self.assertEqual(vm[vm.index("--subscription") + 1], guid(1))
        self.assertEqual(vm[vm.index("--resource-group") + 1], "rg-a")
        self.event_name("pull_request")
        self.pr_files = [dict(filename="config/host-a.tfvars.json", status="modified")]
        original = self.files[HEAD]["config/host-a.tfvars.json"]
        for key in sorted(plan.PROTECTED):
            for remove in (False, True):
                with self.subTest(key=key, remove=remove):
                    self.reset()
                    old = json.loads(original)
                    old[key] = "trusted-fixture"
                    self.put(BASE, "config/host-a.tfvars.json", old)
                    new = dict(old)
                    if remove:new.pop(key)
                    else:new[key] = "changed-fixture"
                    self.put(HEAD, "config/host-a.tfvars.json", new)
                    self.assertEqual(self.run_cli(), 1)
                    self.assertEqual(self.records("terraform"), [])
                    self.assertIn("credential configuration changed", self.output)
        self.files[BASE]["config/host-a.tfvars.json"] = original

    def always_on(self, value=True, **changes):
        host = dict(self.value("config/host-a.tfvars.json"), always_on=value, operator_email="operator@example.com",
                    alert_application={"object_id": guid(41), "identifier_uri": "api://" + guid(42), "monitor_application_id": guid(43)})
        host.update(changes)
        for ref in (BASE, HEAD):
            self.put(ref, "config/host-a.tfvars.json", host)

    def host_variables(self):
        return next(r["variables"] for r in self.records("terraform") if r["argv"][0] == "plan" and Path(r["directory"]).name == "host")

    def test_always_on_plans_the_decision_and_the_cost_of_24_hours(self):
        original = self.value("config/host-a.tfvars.json")
        self.assertEqual(self.run_cli(), 0, self.error)
        self.assertNotIn("always_on", self.host_variables())
        for value, expected, estimate in ((True, True, "72.00/30 days, always_on: 24 hours a day"), ("true", False, "6.00/30 days"),
                                          (1, False, "6.00/30 days"), (None, False, "6.00/30 days")):
            with self.subTest(value=value):
                self.reset()
                self.always_on(value)
                self.assertEqual(self.run_cli(), 0, self.output)
                self.assertIs(self.host_variables()["always_on"], expected)
                self.assertEqual("always_on has no effect: write true without quotes" in self.output, type(value) is not bool)
                self.assertIn("Retail Prices estimate USD " + estimate, self.output)
                self.assertNotIn(config.ALWAYS_ON_IGNORED, self.output)
        instance = self.value("config/instance.tfvars.json")
        with self.subTest("a drill"):
            self.reset()
            self.always_on()
            for ref in (BASE, HEAD):
                self.put(ref, "config/instance.tfvars.json", dict(instance, drill_target="a"))
            self.assertEqual(self.run_cli(), 0, self.output)
            self.assertIs(self.host_variables()["always_on"], False)
            self.assertIn("Retail Prices estimate USD 6.00", self.output)
        with self.subTest("in the instance file"):
            self.reset()
            for ref in (BASE, HEAD):
                self.put(ref, "config/host-a.tfvars.json", original)
                self.put(ref, "config/instance.tfvars.json", dict(instance, always_on=True))
            self.assertEqual(self.run_cli(), 0, self.output)
            self.assertNotIn("always_on", self.host_variables())
            self.assertEqual(self.output.count(config.ALWAYS_ON_IGNORED), 1)

    def sized(self, live="Standard_B2as_v2", **changes):
        """A host with a live VM; returns the environment with that VM."""
        host = dict(self.value("config/host-a.tfvars.json"), **dict(dict(monthly_credit=100, headroom=50, pilot_monthly_cap=30), **changes))
        for ref in (BASE, HEAD):
            self.put(ref, "config/host-a.tfvars.json", host)
        vm = dict(id="/subscriptions/" + guid(1) + "/resourceGroups/rg-a/providers/Microsoft.Compute/virtualMachines/a",
                  vmId=guid(9), timeCreated="2026-12-01T00:00:00Z", tags={}, **({"hardwareProfile": {"vmSize": live}} if live else {}))
        return mock.patch.dict(os.environ, VMS=json.dumps([vm]))

    def test_the_plan_keeps_the_live_size_or_says_what_changes(self):
        b2, b4, d4 = "Standard_B2as_v2", "Standard_B4as_v2", "Standard_D4as_v5"
        cases = (("no list", b2, {}, b2, None), ("the same size", b2, dict(allowed_vm_sizes=[b2, b4]), b2, None),
                 ("a live size in the list", b4, dict(allowed_vm_sizes=[b2, b4]), b4, "a: VM size: " + b4 + " is kept"),
                 ("a live size that left the list", d4, dict(allowed_vm_sizes=[b2, b4]), b2,
                  "a: VM size: the server has " + d4 + ", which is not in allowed_vm_sizes; ph-deploy changes it to the configured size " + b2),
                 ("a new vm_size", b2, dict(vm_size=b4), b4, "a: VM size: the server has " + b2 + "; ph-deploy changes it to the configured size " + b4),
                 ("no live size and no list", None, {}, b2, None))
        original = self.value("config/host-a.tfvars.json")
        for name, live, changes, planned, line in cases:
            with self.subTest(name):
                self.reset()
                self.put(BASE, "config/host-a.tfvars.json", original)
                with self.sized(live, **changes):
                    self.assertEqual(self.run_cli(), 0, self.output)
                self.assertEqual(self.host_variables()["vm_size"], planned)
                if line is None:
                    self.assertNotIn("VM size:", self.output)
                    self.assertNotIn("planned size", self.output)
                else:
                    self.assertIn(line, self.output)
                    self.assertIn("planned size " + planned + ": USD 0.1000 an hour, USD 6.00 for 30 days with 2 hours a day", self.output)
                    self.assertIn("a: budget of the host 30.00, monthly_credit 100.00", self.output)
                    self.assertNotIn("WARNING: Standard", self.output)

    def test_the_size_warning_uses_the_budget_of_the_plan(self):
        # The Azure budget follows the host file, ph-cost-guard the instance file: the lower limit counts.
        with self.sized("Standard_B2as_v2", vm_size="Standard_B4as_v2", pilot_monthly_cap=7):
            self.assertEqual(self.run_cli(), 0, self.output)
        self.assertIn("a: budget of the host 7.00", self.output)
        self.assertIn("a: WARNING: Standard_B4as_v2 costs more than 80 % of the budget", self.output)
        self.reset()
        for ref in (BASE, HEAD):
            self.put(ref, "config/instance.tfvars.json", dict(self.value("config/instance.tfvars.json"), pilot_monthly_cap=7))
        with self.sized("Standard_B2as_v2", vm_size="Standard_B4as_v2"):
            self.assertEqual(self.run_cli(), 0, self.output)
        self.assertIn("a: WARNING: Standard_B4as_v2 costs more than 80 % of the budget of the host in 35 days", self.output)

    def test_wrong_sizes_are_refused(self):
        original = self.value("config/host-a.tfvars.json")
        for change, text in ((dict(vm_size="Standard_B4ps_v2"), "vm_size in the host file"), (dict(vm_size="Standard_D4as_v6"), "vm_size in the host file"),
                             (dict(vm_size="unknown"), "vm_size in the host file"), (dict(allowed_vm_sizes=[]), "allowed_vm_sizes in the host file"),
                             (dict(allowed_vm_sizes="Standard_B4as_v2"), "allowed_vm_sizes in the host file"),
                             (dict(allowed_vm_sizes=["Standard_B4as_v2", "Standard_B4s_v2"]), "allowed_vm_sizes in the host file")):
            with self.subTest(change):
                self.reset()
                self.put(BASE, "config/host-a.tfvars.json", original)
                with self.sized(**change):
                    self.assertEqual(self.run_cli(), 1)
                self.assertIn("host a: " + text, self.output)
                self.assertIn("Basv2", self.output)
                self.assertFalse([r for r in self.records("terraform") if Path(r["directory"]).name == "host"])
        with self.subTest("a list needs the live size"):
            self.reset()
            self.put(BASE, "config/host-a.tfvars.json", original)
            with self.sized(None, allowed_vm_sizes=["Standard_B2as_v2"]):
                self.assertEqual(self.run_cli(), 1)
            self.assertIn("host a: Azure did not return the size of the VM", self.output)

    def test_always_on_needs_the_mail_address_and_the_webhook_application(self):
        application = {"object_id": guid(41), "identifier_uri": "api://" + guid(42), "monitor_application_id": guid(43)}
        for change, missing in (({"operator_email": "nobody"}, "operator_email"), ({"operator_email": None}, "operator_email"),
                                ({"alert_application": None}, "alert_application.object_id"),
                                ({"alert_application": dict(application, monitor_application_id="")}, "alert_application.monitor_application_id")):
            with self.subTest(change):
                self.reset()
                self.always_on(**change)
                self.assertEqual(self.run_cli(), 1)
                self.assertIn("always_on needs " + missing, self.output)
                self.assertIn("config/host-a.tfvars.json", self.output)
                self.assertFalse([r for r in self.records("terraform") if Path(r["directory"]).name == "host"])
                self.reset()
                self.always_on("true", **change)  # a daily-stop host
                self.assertEqual(self.run_cli(), 0, self.output)

    def test_the_plan_says_what_is_missing_without_the_budget_webhook(self):
        original = self.value("config/host-a.tfvars.json")
        for value, line, options in ((True, None, 0), (False, "a: " + config.WEBHOOK_OFF, 1),
                                     ("false", "a: budget_webhook has no effect: write false without quotes; the webhook stays", 0)):
            with self.subTest(value=value):
                self.reset()
                for ref in (BASE, HEAD):
                    self.put(ref, "config/host-a.tfvars.json", dict(original, budget_webhook=value))
                self.assertEqual(self.run_cli(), 0, self.output)
                self.assertIs(self.host_variables()["budget_webhook"], value is not False)
                self.assertEqual("budget_webhook" in self.output, line is not None)
                self.assertIn(line or "", self.output)
                inits = [r["argv"] for r in self.records("terraform") if Path(r["directory"]).name == "host" and r["argv"][0] == "init"]
                self.assertEqual("-var=budget_webhook=false" in inits[-1], bool(options))
        self.reset()
        self.always_on(budget_webhook=False)
        self.assertEqual(self.run_cli(), 1)
        self.assertIn("always_on needs the budget webhook", self.output)
        self.assertFalse([r for r in self.records("terraform") if Path(r["directory"]).name == "host"])
        self.event_name("pull_request")
        self.pr_files = [dict(filename="config/host-a.tfvars.json", status="modified")]
        for value, change, warned in ((False, "removed", True), (False, "kept", False), (True, "removed", False)):
            with self.subTest(value=value, alert_application=change):
                self.reset()
                old = dict(original, alert_application={})
                self.put(BASE, "config/host-a.tfvars.json", old)
                self.put(HEAD, "config/host-a.tfvars.json", dict(original if change == "removed" else old, budget_webhook=value))
                self.assertEqual(self.run_cli(), 0, self.output)
                self.assertEqual("a: alert_application is removed" in self.output, warned)

    def test_a_refused_host_setting_is_named(self):
        # Azure allows the parentheses. The operator must read why this product refuses them.
        target = self.value("config/targets/a.json")
        target["resource_group_name"] = "rg-(a)"
        self.put(BASE, "config/targets/a.json", target)
        self.assertEqual(self.run_cli(), 1)
        self.assertIn("host a: resource_group_name required", self.output)
        self.assertIn("no parentheses", self.output)
        self.assertFalse([r for r in self.records("az") if r["argv"][:2] == ["vm", "list"]])

    def test_regular_run_plans_all(self):
        self.assertEqual(self.run_cli(), 0, self.error)
        records = [r for r in self.records("terraform") if r["argv"][0] == "plan"]
        self.assertEqual([Path(r["directory"]).name for r in records], ["tailnet", "host", "trust"])
        self.assertEqual(len({r["directory"] for r in records}), 3)
        source = {str(p.relative_to(plan.SOURCE_TREE)): hashlib.sha256(p.read_bytes()).hexdigest() for p in plan.SOURCE_TREE.rglob("*") if p.is_file() and ".terraform" not in p.parts and not p.name.endswith(".tfstate")}
        for record in records:
            with self.subTest(stack=Path(record["directory"]).name):
                self.assertIn("-lock=false", record["argv"])
                self.assertEqual(record["binary"], str(self.bin / "terraform"))
                files = dict(record["files"])
                if Path(record["directory"]).name == "tailnet":
                    self.assertIn("stacks/tailnet/imports.tf", files)
                    del files["stacks/tailnet/imports.tf"]
                    self.assertFalse(record["variables"]["issue_join_key"])
                    self.assertEqual(record["env"]["TAILSCALE_AUDIENCE"], "fixture-audience")
                    self.assertEqual(record["env"]["TAILSCALE_OAUTH_CLIENT_ID"], "fixture-client")
                    self.assertFalse(any("TOKEN" in key for key in record["env"]))
                self.assertEqual(files, source)
        for record in self.records("az"):
            self.assertIn(record["argv"][:2], (["login", "--service-principal"], ["vm", "list"], ["account", "get-access-token"]))
            self.assertFalse(set(record["argv"]) & {"create", "update", "delete", "start", "deallocate", "tag", "set"})
        for stack, action, bad in (("tailnet", ["delete"], False), ("trust", ["update"], True)):
            with self.subTest(guard=stack), mock.patch.dict(os.environ, PLAN_ACTIONS=json.dumps({stack: action}), BAD_TRUST="1" if bad else ""):
                self.reset()
                self.assertEqual(self.run_cli(), 1)
                self.assertEqual(len([r for r in self.records("terraform") if r["argv"][0] == "plan"]), 3)
                self.assertIn("plan-guard", self.output)
        self.reset()
        target = self.value("config/targets/a.json")
        target["tenant"] = guid(22)
        self.put(BASE, "config/targets/a.json", target)
        self.assertEqual(self.run_cli(), 1)
        self.assertIn("cross-tenant state read", self.output)
        self.assertNotIn("host", [Path(r["directory"]).name for r in self.records("terraform")])

    def test_no_instance_hcl(self):
        self.put(BASE, "stacks/host/main.tf", 'resource "malicious" "data" {}')
        self.put(BASE, "config/evil.tf", 'resource "malicious" "data" {}')
        self.assertEqual(self.run_cli(), 0, self.error)
        plans = [r for r in self.records("terraform") if "files" in r]
        self.assertEqual(len(plans), 3)
        for record in plans:
            with self.subTest(stack=Path(record["directory"]).name):
                self.assertFalse(any("config/" in p for p in record["files"]))
                self.assertEqual(record["files"]["stacks/host/main.tf"], hashlib.sha256((plan.SOURCE_TREE / "stacks/host/main.tf").read_bytes()).hexdigest())

    def test_baseline_import_report_only(self):
        self.event["pull_request"]["head"]["ref"] = "sf/tailnet-import"
        self.event_name("pull_request")
        self.pr_files = [dict(filename="config/tailnet/" + f, status="modified") for f in ("policy.hujson", "import.json")]
        broad = '{"acls":[{"action":"accept","src":["*"],"dst":["*:*"]}]}\n'
        self.put(HEAD, "config/tailnet/policy.hujson", broad)
        manifest = self.value("config/tailnet/import.json", HEAD)
        manifest["magic_dns"] = False
        manifest["settings"]["users_approval_on"] = True
        self.put(HEAD, "config/tailnet/import.json", manifest)
        self.live.update(policy=broad, settings=manifest["settings"], magic_dns=False)
        with mock.patch.dict(os.environ, LIVE=json.dumps(self.live)):
            self.assertEqual(self.run_cli(), 0, self.error)
            self.assertIn("report-only", self.output)
            plans = [r for r in self.records("terraform") if "variables" in r and Path(r["directory"]).name == "tailnet"]
            self.assertEqual(len(plans), 3)
            for record in plans:
                self.assertFalse(record["variables"]["issue_join_key"])
                self.assertEqual(record["variables"]["mode"], "baseline")
            self.assertEqual(plans[0]["variables"]["magic_dns"], False)
            self.assertEqual(plans[0]["variables"]["settings"], manifest["settings"])
            self.reset()
            with mock.patch.dict(os.environ, PLAN_ACTIONS=json.dumps({"tailnet": ["update"]})):
                self.assertEqual(self.run_cli(), 1)
                self.assertIn("baseline has a diff", self.output)
        # Bootstrap needs HTTPS on, and no identity may change it: a live value that reads as off is refused.
        off = copy.deepcopy(self.live)
        off["settings"]["https_enabled"] = False
        self.reset()
        with mock.patch.dict(os.environ, LIVE=json.dumps(off)):
            self.assertEqual(self.run_cli(), 1)
            self.assertIn("HTTPS certificates read as off", self.output)
        self.pr_files.append(dict(filename="docs/data.md", status="added"))
        self.reset()
        self.assertEqual(self.run_cli(), 1)
        self.assertIn("policy-lint", self.output)
        self.assertEqual(self.records("terraform"), [])

    def test_summary_redacted(self):
        path = ".github/workflows/ph-plan.yml"
        self.event_name("pull_request")
        self.pr_files = [dict(filename=path, status="modified")]
        self.put(HEAD, path, plain().replace(PIN, NEW).replace("v0.1.0", "v0.2.0"))
        with mock.patch.dict(os.environ, SENSITIVE_PLAN="1"):
            self.assertEqual(self.run_cli(), 0, self.error)
        for value in (guid(8), "/subscriptions/", "sensitive-attribute-value", CUSTOM):
            self.assertNotIn(value, self.output)
        self.assertIn("/releases/tag/v0.2.0", self.output)
        self.assertIn("Retail Prices estimate USD 6.00", self.output)
        self.assertIn("headroom 80.00", self.output)
        self.assertIn("projected spending-limit date 2026-12-11", self.output)
        with mock.patch.object(plan.cost, "query", return_value={"properties": {"nextLink": None, "columns": [{"name": "PreTaxCost"}], "rows": []}}):
            self.reset()
            self.assertEqual(self.run_cli(), 0, self.error)  # no cost yet in this billing period
        self.assertIn("headroom 80.00", self.output)
        self.assertIn("projected spending-limit date unavailable: daily run rate", self.output)
        with mock.patch.object(plan.cost, "forecast", side_effect=cost_fixture.refusal(424, "FailedDependency")):
            self.reset()
            self.assertEqual(self.run_cli(), 0, self.error)
        self.assertIn("headroom/projected spending-limit date unavailable: Azure has no cost forecast", self.output)
        self.reset()
        instance = self.value("config/instance.tfvars.json")
        instance.pop("billing_period_start_day")
        self.put(BASE, "config/instance.tfvars.json", instance)
        self.put(HEAD, "config/instance.tfvars.json", instance)
        self.assertEqual(self.run_cli(), 0, self.error)
        self.assertIn("unavailable: billing_period_start_day", self.output)

    def test_trust_drift(self):
        for event, actions in (("schedule", ["update"]), ("schedule", ["no-op"]), ("pull_request", ["update"])):
            with self.subTest(event=event, actions=actions), mock.patch.dict(os.environ, PLAN_ACTIONS=json.dumps({"trust": actions})):
                self.reset()
                self.pr_files = [dict(filename="docs/data.md", status="modified")]
                self.event_name(event)
                self.assertEqual(self.run_cli(), 0, self.error)
                self.assertEqual(bool(self.alerts_of("trust-drift")), event == "schedule" and actions != ["no-op"])
        self.event_name("schedule")
        with mock.patch.dict(os.environ, PLAN_ACTIONS=json.dumps({"trust": ["update"]})):
            self.assertEqual(self.run_cli(), 0)
        text = self.alerts_of("trust-drift")[0]["body"]
        self.assertLess(text.index("merge it first"), text.index("Otherwise run `sf-bootstrap.sh trust --apply`"))
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.alerts_of("trust-drift")[0]["state"], "closed")
        self.reset()
        with mock.patch.dict(os.environ, PLAN_ACTIONS=json.dumps({"trust": ["update"]}), BAD_TRUST="1"):
            self.assertEqual(self.run_cli(), 1)
        self.assertTrue(self.alerts_of("trust-drift"))
        self.assertIn("plan-guard", self.output)

    def test_merge_gate_missing_on_github_pr(self):
        self.event_name("pull_request")
        self.pr_files = [dict(filename=".github/workflows/ph-plan.yml", status="modified")]
        self.put(BASE, ".github/CODEOWNERS", gate.CARVE_OUT_LINE + "\n")
        for receipt in ({"gate_sha": PIN, "source_repository_id": 1, "rulesets": {"org-merge-gate": 1}}, {"gate_sha": PIN, "source_repository_id": 1}):
            with self.subTest(receipt=receipt):
                self.reset()
                self.put(BASE, "config/receipts/rulesets.json", receipt)
                self.overrides["/repos/example-org/example-instance/rules/branches/main"] = (200, [])
                # The last CODEOWNERS commit precedes the displayed touching commit.
                anchor = "e" * 40
                self.overrides["/repos/example-org/example-instance/commits"] = (200, [dict(sha=anchor)])
                self.overrides[f"/repos/example-org/example-instance/compare/{anchor}...{BASE}"] = (200, dict(status="ahead", total_commits=1, merge_base_commit=dict(sha=anchor), commits=[dict(sha=BASE)]))
                self.overrides[f"/repos/example-org/example-instance/commits/{BASE}"] = (200, dict(files=[dict(filename=".github/workflows/ph-plan.yml")]))
                self.assertEqual(self.run_cli(), 1)
                alert = self.alerts_of("merge-gate-missing")[0]
                self.assertEqual(alert["state"], "open")
                self.assertIn(BASE, alert["body"])
                self.assertIn(plan.ADVISORY, self.output)
                self.assertEqual(self.records("az"), [])
                first_alert = next(i for i, c in enumerate(self.calls) if c[0] == "POST" and c[1].endswith("/issues"))
                self.assertFalse(any("oidc" in c[1] for c in self.calls[:first_alert]))

    def first_pull_request(self):
        """main as a new repository has it, and the first pull request as bootstrap init renders it."""
        spec = importlib.util.spec_from_file_location("ph_bootstrap_templates", TOOLS.parent / "bootstrap/bootstrap.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        template = ROOT / "templates/instance"
        self.files = {BASE: {"README.md": b"# instance\n"}, HEAD: {"README.md": b"# instance\n"}}
        self.unseen = {"config/targets"}
        for path in template.rglob("*"):
            if path.is_file():
                relative = path.relative_to(template).as_posix()
                self.put(HEAD, relative, module.render_template(relative, path.read_text(), source=callers.SOURCE, sha=PIN, tag="v0.1.0"))
        self.put(HEAD, ".github/CODEOWNERS", module.codeowners_text("@owner", "operator-only"))
        self.added()
        self.event_name("pull_request")
        os.environ["SF_GATE_CLEARANCE"] = ""

    def added(self):
        self.pr_files = [dict(filename=path, status="modified" if path in self.files[BASE] else "added")
                         for path, value in self.files[HEAD].items() if self.files[BASE].get(path) != value]

    def test_first_bootstrap_pull_request_opens_no_alert(self):
        self.first_pull_request()
        self.assertEqual(len([f for f in self.pr_files if f["filename"].startswith(".github/workflows/")]), 10)
        self.assertEqual(self.run_cli(), 0, self.error)
        self.assertEqual([issue["title"] for issue in self.issues], ["Status"])
        self.assertIn("merge gate not checked", self.output)
        self.assertIn("nothing planned: main names no target yet", self.output)
        self.assertEqual(self.records(), [])

    def test_missing_codeowners_alone_still_opens_the_gate_alert(self):
        """Each trace of an installed instance keeps the alert: write access could remove CODEOWNERS, not all of them at once."""
        for trace in (".github/workflows/ph-deploy.yml", "config/instance.tfvars.json", "bootstrap.json", "clearance", "truncated"):
            with self.subTest(trace=trace):
                self.reset()
                self.first_pull_request()
                tree = "/repos/example-org/example-instance/git/trees/" + BASE
                if trace == "clearance":os.environ["SF_GATE_CLEARANCE"] = "{}"
                elif trace == "truncated":self.overrides[tree] = (200, dict(truncated=True, tree=[]))
                else:self.files[BASE][trace] = self.files[HEAD].get(trace, b"{}")
                self.assertEqual(self.run_cli(), 1)
                self.assertTrue(self.alerts_of("merge-gate-missing"))
                self.overrides.clear()

    def test_changed_template_caller_is_still_a_squat_suspect(self):
        name = ".github/workflows/ph-restore.yml"
        edits = {"concurrency": lambda t: t + "    concurrency: sf-host-a\n", "other release": lambda t: t.replace(PIN, NEW),
                 "other repository": lambda t: t.replace("uses: agentic", "uses: other"), "comment": lambda t: "# edited\n" + t,
                 "placeholder": lambda t: t.replace(PIN, "0" * 40), "crlf": lambda t: t.replace("\n", "\r\n")}
        for label, edit in edits.items():
            with self.subTest(edit=label):
                self.reset()
                self.first_pull_request()
                text = self.files[HEAD][name].decode()
                self.assertNotEqual(edit(text), text)
                self.put(HEAD, name, edit(text))
                self.assertEqual(self.run_cli(), 1)
                self.assertEqual(len(self.alerts_of("group-squat-suspect")), 1)
                self.assertIn(name, self.alerts_of("group-squat-suspect")[0]["body"])
        # The right text under another name, or over a file that main has, gets no pass either.
        for path, old in ((".github/workflows/ph-other.yml", None), (name, b"name: edited\n")):
            with self.subTest(path=path):
                self.reset()
                self.first_pull_request()
                text = self.files[HEAD][name]
                if old:self.files[BASE][path] = old
                self.put(HEAD, path, text)
                self.added()
                self.assertEqual(self.run_cli(), 1)
                self.assertEqual(len(self.alerts_of("group-squat-suspect")), 1)

    def test_probe_caller_shape(self):
        job = (f"  plan-phPlanR1:\n    permissions:\n      contents: read\n      id-token: write\n    uses: {callers.SOURCE}/.github/workflows/ph-plan.yml@{PIN} # v1.0.0\n"
               f"    with:\n      environment: plan\n      probe_only: true\n      nonce: {guid(7)}\n")
        good = "name: Bootstrap OIDC probe\non: workflow_dispatch\npermissions: {}\njobs:\n" + job
        second = job.replace("phPlanR1", "phPlanR2")
        cases = [("generated", good, "ahead", True), ("replaced", good + second, "ahead", True), ("older release", good.replace(PIN, NEW), "ahead", True),
                 ("foreign commit", good.replace(PIN, NEW), "diverged", False), ("duplicate job", good + job, "ahead", False),
                 ("group", good + "    concurrency: sf-host-a\n", "ahead", False), ("top-level group", good.replace("jobs:", "concurrency: sf-host-a\njobs:"), "ahead", False),
                 ("full run", good.replace("probe_only: true", "probe_only: false"), "ahead", False), ("no jobs", good.replace(job, ""), "ahead", False),
                 ("other trigger", good.replace("on: workflow_dispatch", "on: pull_request"), "ahead", False),
                 ("other repository", good.replace(callers.SOURCE, "example-org/example-instance"), "ahead", False),
                 ("other workflow", good.replace("ph-plan.yml", "claude.yml"), "ahead", False)]
        job_context = json.loads(os.environ["SF_JOB_CONTEXT"])
        for label, text, compare, accepted in cases:
            with self.subTest(case=label):
                self.compare_status = compare
                self.assertEqual(squat.staged(squat.PROBE, text.encode(), None, job_context, gate.rest_get), accepted)
                self.assertEqual(squat.staged(squat.PROBE, text.encode(), b"name: old\n", job_context, gate.rest_get), accepted)
        self.assertFalse(squat.staged(".github/workflows/other.yml", good.encode(), None, job_context, gate.rest_get))
        # The same through ph-plan, on a base without a target, so that nothing is planned.
        self.unseen = {"config/targets"}
        self.files[BASE].pop("config/targets/a.json")
        self.put(BASE, "config/instance.tfvars.json", {})
        self.event_name("pull_request")
        for text, accepted in ((good, True), (good + "    concurrency: sf-host-a\n", False)):
            with self.subTest(accepted=accepted):
                self.reset()
                self.put(HEAD, squat.PROBE, text)
                self.pr_files = [dict(filename=squat.PROBE, status="added")]
                self.assertEqual(self.run_cli(), 0 if accepted else 1, self.error)
                self.assertEqual(bool(self.alerts_of("group-squat-suspect")), not accepted)

    def test_no_target_is_green_only_before_the_first_one(self):
        """Steps A3 to A12: nothing to plan is no failure. Lost targets still are one, also when every trace of them left main."""
        self.unseen = {"config/targets"}
        instance = self.instance
        without = {key: value for key, value in instance.items() if key != "targets"}
        self.files[BASE].pop("config/targets/a.json")
        self.put(BASE, "config/instance.tfvars.json", without)
        for event in ("schedule", "pull_request"):
            with self.subTest(event=event):
                self.reset()
                self.pr_files = [dict(filename="config/instance.tfvars.json", status="modified")]
                self.event_name(event)
                self.assertEqual(self.run_cli(), 0, self.error)
                self.assertIn("nothing planned: main names no target yet", self.output)
                self.assertEqual(self.records(), [])
        self.event_name("schedule")
        for label in ("target file", "malformed", "unreadable", "removed later", "history unreadable"):
            with self.subTest(refused=label):
                self.reset()
                self.overrides.clear()
                self.unseen = set() if label == "removed later" else {"config/targets"}
                self.put(BASE, "config/instance.tfvars.json", dict(without, targets=[]) if label == "malformed" else without)
                self.files[BASE].pop("config/targets/a.json", None)
                if label == "target file":self.put(BASE, "config/targets/a.json", {"status": "active"})
                if label == "history unreadable":self.overrides["/repos/example-org/example-instance/commits"] = (500, {})
                if label == "unreadable":self.overrides["/repos/example-org/example-instance/contents/config/instance.tfvars.json"] = (500, {})
                self.assertEqual(self.run_cli(), 1)
                self.assertNotIn("nothing planned", self.output)

    def test_squat_regex_matches_ref_bump_check(self):
        spec = importlib.util.spec_from_file_location("ph_ref_bump", TOOLS / "ref-bump-check.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        self.assertEqual(squat.USES.pattern, module.BUMP.pattern)

    def test_squat_on_pr(self):
        self.event_name("pull_request")
        for label, head, default, accepted, compare in squat_cases():
            with self.subTest(case=label):
                self.reset()
                self.compare_status = compare
                path = ".github/workflows/" + ("ph-ops.yml" if label.startswith("ops") else "claude.yml" if label == "identical" else "ph-plan.yml")
                self.pr_files = [dict(filename=path, status="modified")]
                if default is None:self.files[BASE].pop(path, None)
                else:self.put(BASE, path, default)
                self.put(HEAD, path, head)
                code = self.run_cli()
                self.assertEqual(code, 0 if accepted else 1, self.error)
                self.assertEqual(bool(self.alerts_of("group-squat-suspect")), not accepted)
        self.reset()
        self.compare_status = "ahead"
        path = ".github/workflows/ph-plan.yml"
        self.put(BASE, path, plain())
        self.put(HEAD, path, plain(sha=NEW))
        self.pr_files = [dict(filename=path, status="modified")]
        self.overrides["/repos/" + callers.SOURCE + "/compare/" + NEW + "...main"] = (500, {})
        self.assertEqual(self.run_cli(), 1)
        self.assertTrue(self.alerts_of("group-squat-suspect"))
        self.assertTrue(any("/compare/" + NEW + "...main" in p for _, p, _, _ in self.calls))
        self.overrides.clear()
        self.reset()
        self.overrides["/repos/example-org/example-instance/git/blobs/" + hashlib.sha1(plain().encode()).hexdigest()] = (500, {})
        self.assertEqual(self.run_cli(), 1)
        self.assertTrue(self.alerts_of("group-squat-suspect"))

    def test_applies_nothing(self):
        self.assertEqual(self.run_cli(), 0, self.error)
        self.assertEqual(sum(r["argv"][0] == "plan" for r in self.records("terraform")), 3)
        for record in self.records("terraform"):
            self.assertFalse(set(record["argv"]) & {"apply", "import", "state"})
        for method, path, _, _ in self.calls:
            self.assertFalse(path.endswith(("/dispatches", "/cancel")))
            self.assertFalse(method == "POST" and "/statuses/" in path)
            self.assertFalse("/git/refs" in path)
        for module in (plan,):
            self.assertNotIn("push_branch", module.__dict__)

    def test_missing_inputs_and_state_refuse_closed(self):
        for missing in ("backends", "tailnet_operator_login", "trust", "state", "receipt"):
            with self.subTest(missing=missing):
                saved_files = copy.deepcopy(self.files)
                self.reset()
                if missing == "backends":
                    bootstrap = self.value("bootstrap.json")
                    bootstrap.pop(missing)
                    self.put(BASE, "bootstrap.json", bootstrap)
                if missing in ("trust", "tailnet_operator_login"):
                    value = self.value("config/instance.tfvars.json")
                    value.pop("operator_object_id" if missing == "trust" else missing)
                    self.put(BASE, "config/instance.tfvars.json", value)
                if missing == "receipt":self.files[BASE].pop("config/receipts/rulesets.json")
                patches = {"VMS": json.dumps([dict(id="/subscriptions/" + guid(1) + "/resourceGroups/rg-a/providers/Microsoft.Compute/virtualMachines/a", vmId=guid(9), timeCreated="2026-12-01T00:00:00Z", tags={})]), "STATE": '{"values":{"root_module":{"resources":[]}}}'} if missing == "state" else {}
                with mock.patch.dict(os.environ, patches):
                    self.assertEqual(self.run_cli(), 1)
                    if missing == "state":self.assertIn("host state custom_data unavailable", self.output)
                    if missing == "receipt":self.assertEqual(self.records("az"), [])
                self.files = saved_files

    def test_a_refusal_names_the_file_and_the_setting(self):
        other = guid(77)
        bootstrap = self.value("bootstrap.json")
        bootstrap["backends"]["tailnet"]["subscription_id"] = bootstrap["backends"]["host-a"]["tenant_id"] = other
        bootstrap["backends"]["trust"]["container_name"] = "wrong-value"
        self.put(BASE, "bootstrap.json", bootstrap)
        self.assertEqual(self.run_cli(), 1)
        for text in ("tailnet: instance-setting-missing: backends.tailnet.subscription_id in bootstrap.json and "
                     "vault_subscription_id in config/instance.tfvars.json are different",
                     "host a: instance-setting-missing: backends.host-a.tenant_id in bootstrap.json and tenant in config/targets/a.json are different",
                     "trust: instance-setting-missing: backends.trust.container_name in bootstrap.json must be tfstate"):
            self.assertIn(text + "\n", self.output)
        for value in (other, "wrong-value"):
            self.assertNotIn(value, self.output + self.error)

    def test_a_wrong_tenant_of_the_target_is_named(self):
        for tenant in (None, "wrong-value", guid(77)):
            with self.subTest(tenant=tenant):
                self.reset()
                target = self.value("config/targets/a.json")
                target.pop("tenant", None)
                if tenant is not None:
                    target["tenant"] = tenant
                self.put(BASE, "config/targets/a.json", target)
                self.assertEqual(self.run_cli(), 1)
                self.assertIn("host a: instance-setting-missing: host plan unavailable: tenant in config/targets/a.json and "
                              "vault_tenant_id in config/instance.tfvars.json must be the same", self.output)
                self.assertNotIn("host", [Path(r["directory"]).name for r in self.records("terraform")])
                if tenant is not None:
                    self.assertNotIn(tenant, self.output + self.error)

    def test_unproven_custom_data_refuses_without_printing_it(self):
        vm = dict(id="/subscriptions/" + guid(1) + "/resourceGroups/rg-a/providers/Microsoft.Compute/virtualMachines/a",
                  vmId=guid(9), timeCreated="2026-12-01T00:00:00Z", tags={})
        for name, resources in (("no invariants", [host_state.vm(CUSTOM)]),
                                ("an older VM's invariants", [host_state.vm("other"), host_state.invariants(CUSTOM)])):
            with self.subTest(name), mock.patch.dict(os.environ, VMS=json.dumps([vm]), STATE=json.dumps(host_state.state(*resources))):
                self.reset()
                self.assertEqual(self.run_cli(), 1)
                self.assertIn("host state custom_data unavailable", self.output)
                self.assertNotIn(CUSTOM, self.output)
                self.assertNotIn("host", [Path(r["directory"]).name for r in self.records("terraform") if r["argv"][0] == "plan"])

    def test_protected_nested_containers(self):
        self.event_name("pull_request")
        self.pr_files = [dict(filename="config/host-a.tfvars.json", status="modified")]
        original = self.value("config/host-a.tfvars.json")
        for before, after in (({"nested": {"tenant_id": guid(2)}}, {"nested": None}),
                              ({"nested": [{"client_ids": {"plan": guid(3)}}]}, {"nested": []}),
                              ({"nested": {}}, {"nested": [{"subscription_id": guid(4)}]})):
            with self.subTest(before=before, after=after):
                self.reset()
                self.put(BASE, "config/host-a.tfvars.json", dict(original, **before))
                self.put(HEAD, "config/host-a.tfvars.json", dict(original, **after))
                self.assertEqual(self.run_cli(), 1)
                self.assertEqual(self.records("terraform"), [])
                self.assertIn("credential configuration changed", self.output)

    def test_missing_stack_input_does_not_skip_other_stacks(self):
        original = copy.deepcopy(self.files)
        for missing, remaining in (("host", {"tailnet", "trust"}),
                                   ("tailnet_operator_login", {"host", "trust"}),
                                   ("mode", {"host", "trust"})):
            with self.subTest(missing=missing):
                self.files = copy.deepcopy(original)
                self.reset()
                if missing == "host":
                    self.files[BASE].pop("config/host-a.tfvars.json")
                else:
                    value = self.value("config/instance.tfvars.json")
                    value.pop(missing)
                    self.put(BASE, "config/instance.tfvars.json", value)
                self.assertEqual(self.run_cli(), 1)
                self.assertIn("instance-setting-missing", self.output)
                self.assertEqual({Path(r["directory"]).name for r in self.records("terraform") if r["argv"][0] == "plan"}, remaining)

    def test_unusable_base_host_file_skips_only_that_host_on_a_pull_request(self):
        path = "config/host-a.tfvars.json"
        instance = self.value("config/instance.tfvars.json")
        instance["targets"]["b"] = dict(instance["targets"]["a"], resource_group_name="rg-b")
        bootstrap = self.value("bootstrap.json")
        bootstrap["backends"]["host-b"] = dict(bootstrap["backends"]["host-a"], key="host-b.tfstate")
        for sha in (BASE, HEAD):
            self.put(sha, "config/instance.tfvars.json", instance)
            self.put(sha, "bootstrap.json", bootstrap)
            self.put(sha, "config/targets/b.json", dict(self.value("config/targets/a.json"), resource_group_name="rg-b"))
            self.put(sha, "config/host-b.tfvars.json", dict(self.value(path), name="b", resource_group_name="rg-b"))
        self.event_name("pull_request")
        self.pr_files = [dict(filename=path, status="modified")]
        good, original = self.files[HEAD][path], copy.deepcopy(self.files)
        # (base, head, planned): a head file must be an object, also when the base has none.
        for base, head, planned in ((None, good, True), (None, None, True), (b"{", good, True), (b"[]", good, True),
                                    (b"{", None, False), (good, None, False), (None, b"{", False), (b"{", b"{", False), (b"{", b"[]", False), (good, b"{", False)):
            with self.subTest(base=base, head=head):
                self.files = copy.deepcopy(original)
                self.reset()
                for sha, value in ((BASE, base), (HEAD, head)):
                    if value is None:
                        self.files[sha].pop(path)
                    else:
                        self.files[sha][path] = value
                self.assertEqual(self.run_cli(), 1)
                plans = [r for r in self.records("terraform") if r["argv"][0] == "plan"]
                self.assertEqual([r["variables"]["name"] for r in plans if Path(r["directory"]).name == "host"], ["b"] if planned else [])
                self.assertEqual({Path(r["directory"]).name for r in plans}, {"tailnet", "host", "trust"} if planned else set())
                self.assertEqual("no base values: " + path in self.output, planned)
                self.assertIn("host a: " if planned else "head configuration refused", self.output)

    def test_tailnet_operator_login_is_separate_from_the_github_login(self):
        """Issue 130: the tailnet gets instance tailnet_operator_login (name@domain), never bootstrap.json operator_login."""
        self.assertEqual(self.value("bootstrap.json")["operator_login"], "octocat")
        self.assertEqual(self.run_cli(), 0, self.error)
        tailnet_plans = [r for r in self.records("terraform") if r["argv"][0] == "plan" and Path(r["directory"]).name == "tailnet"]
        self.assertEqual(len(tailnet_plans), 1)
        self.assertEqual(tailnet_plans[0]["variables"]["operator_login"], "operator@example.com")
        self.assertNotIn("tailnet_operator_login", tailnet_plans[0]["variables"])
        original = copy.deepcopy(self.files)
        for bad in (None, "octocat", "", " ", "operator@example.com@x", "*@example.com", "user:*@example.com",
                    "operator @example.com", "user:user@example.com", "operator@example.com\n", 7, ["operator@example.com"]):
            with self.subTest(value=bad):
                self.files = copy.deepcopy(original)
                self.reset()
                value = self.value("config/instance.tfvars.json")
                if bad is None:
                    value.pop("tailnet_operator_login")
                else:
                    value["tailnet_operator_login"] = bad
                self.put(BASE, "config/instance.tfvars.json", value)
                self.assertEqual(self.run_cli(), 1)
                self.assertIn("instance-setting-missing", self.output)
                self.assertIn("tailnet_operator_login", self.output)
                self.assertEqual({Path(r["directory"]).name for r in self.records("terraform") if r["argv"][0] == "plan"}, {"host", "trust"})
        self.files = original

    def test_tailnet_operator_setting_fails_closed(self):
        """Issue 130: plan.tailnet_operator and tailnet_variables read only instance tailnet_operator_login."""
        values = self.value("config/instance.tfvars.json")
        with mock.patch.object(plan.config, "instance", return_value=dict(values)):
            self.assertEqual(plan.tailnet_operator(), "operator@example.com")
            self.assertEqual(plan.tailnet_variables()["operator_login"], "operator@example.com")
            self.assertEqual(plan.tailnet_variables(baseline=True)["operator_login"], "operator@example.com")
        for bad in (None, "octocat", "", "a@b@c", "*@example.com", "user@example.com:22", "operator @example.com", "operator@example.com\n", 7):
            changed = dict(values)
            if bad is None:
                changed.pop("tailnet_operator_login")
            else:
                changed["tailnet_operator_login"] = bad
            with self.subTest(value=bad), mock.patch.object(plan.config, "instance", return_value=changed):
                for call in (plan.tailnet_operator, plan.tailnet_variables, lambda: plan.tailnet_variables(baseline=True)):
                    with self.assertRaises(context.WorkflowError) as caught:
                        call()
                    self.assertEqual(caught.exception.outcome, "instance-setting-missing")
                    self.assertIn("tailnet_operator_login", str(caught.exception))
        with mock.patch.object(plan.config, "instance", side_effect=plan.config.ConfigError("unreadable")):
            with self.assertRaises(context.WorkflowError) as caught:
                plan.tailnet_operator()
            self.assertEqual(caught.exception.outcome, "instance-setting-missing")

    def test_target_file_set_is_protected(self):
        self.event_name("pull_request")
        self.pr_files = [dict(filename="config/targets/b.json", status="added")]
        for path in ("config/targets/b.json", "config/host-b.tfvars.json"):
            with self.subTest(path=path):
                self.reset()
                self.put(HEAD, path, {})
                self.assertEqual(self.run_cli(), 1)
                self.assertEqual(self.records("terraform"), [])
                self.assertIn("target file set changed", self.output)
                self.files[HEAD].pop(path)

    def test_head_values_are_data(self):
        self.event_name("pull_request")
        self.pr_files = [dict(filename="config/host-a.tfvars.json", status="modified")]
        value = self.value("config/host-a.tfvars.json", HEAD)
        value.update(vm_size="Standard_B4as_v2", apps=["paperclip"])
        self.put(HEAD, "config/host-a.tfvars.json", value)
        self.assertEqual(self.run_cli(), 0, self.error)
        host = next(r for r in self.records("terraform") if r["argv"][0] == "plan" and Path(r["directory"]).name == "host")
        self.assertEqual(host["variables"]["vm_size"], "Standard_B4as_v2")
        self.assertEqual(host["variables"]["apps"], ["paperclip"])
        self.assertEqual(host["env"]["ARM_SUBSCRIPTION_ID"], guid(1))
        self.assertIn('a: apps ["paperclip"]', self.output)

    def test_each_host_has_fresh_backend(self):
        instance = self.value("config/instance.tfvars.json")
        instance["targets"]["b"] = dict(instance["targets"]["a"], resource_group_name="rg-b")
        self.put(BASE, "config/instance.tfvars.json", instance)
        self.put(BASE, "config/targets/b.json", dict(self.value("config/targets/a.json"), resource_group_name="rg-b"))
        self.put(BASE, "config/host-b.tfvars.json", dict(self.value("config/host-a.tfvars.json"), name="b", resource_group_name="rg-b"))
        bootstrap = self.value("bootstrap.json")
        bootstrap["backends"]["host-b"] = dict(bootstrap["backends"]["host-a"], key="host-b.tfstate")
        self.put(BASE, "bootstrap.json", bootstrap)
        self.assertEqual(self.run_cli(), 0, self.error)
        hosts = [r for r in self.records("terraform") if r["argv"][0] == "plan" and Path(r["directory"]).name == "host"]
        self.assertEqual(len(hosts), 2)
        self.assertNotEqual(hosts[0]["directory"], hosts[1]["directory"])
        for host in hosts:
            with self.subTest(target=host["variables"]["name"]):
                inits = [r for r in self.records("terraform") if r["directory"] == host["directory"] and r["argv"][0] == "init"]
                self.assertEqual(len(inits), 2)
                self.assertEqual([r["backend"]["key"] for r in inits], ["host-" + host["variables"]["name"] + ".tfstate"] * 2)

    def test_policy_absence_skips_only_tailnet(self):
        self.files[BASE].pop("config/tailnet/policy.hujson")
        self.assertEqual(self.run_cli(), 0, self.error)
        self.assertIn("tailnet not imported yet: run ph-tailnet-import", self.output)
        self.assertEqual([Path(r["directory"]).name for r in self.records("terraform") if r["argv"][0] == "plan"], ["host", "trust"])

    def test_existing_vm_preserves_state_and_protocol_tags(self):
        tags = {key: "fixture-" + str(index) for index, key in enumerate(azure.PROTOCOL)}
        vm = dict(id="/subscriptions/" + guid(1) + "/resourceGroups/rg-a/providers/Microsoft.Compute/virtualMachines/a",
                  vmId=guid(9), timeCreated="2026-12-01T00:00:00Z", tags=dict(tags, unrelated="omit"))
        with mock.patch.dict(os.environ, VMS=json.dumps([vm])):
            self.assertEqual(self.run_cli(), 0, self.error)
        host = next(r for r in self.records("terraform") if r["argv"][0] == "plan" and Path(r["directory"]).name == "host")
        self.assertEqual(host["variables"]["bootstrap_custom_data"], CUSTOM)
        self.assertFalse(host["variables"]["bootstrap_render_for_new_vm"])
        self.assertEqual(host["variables"]["protocol_tags"], tags)
        self.assertEqual(host["variables"]["source_repository"], callers.SOURCE)
        for bad in ([vm, vm], [dict(vm, tags={"bad": 1})], [dict(vm, id="wrong-resource")]):
            with self.subTest(vms=bad), mock.patch.dict(os.environ, VMS=json.dumps(bad)):
                self.reset()
                self.assertEqual(self.run_cli(), 1)
                self.assertEqual([Path(r["directory"]).name for r in self.records("terraform") if r["argv"][0] == "plan"], ["tailnet", "trust"])

    def test_trust_variables_match_bootstrap(self):
        spec = importlib.util.spec_from_file_location("ph_bootstrap_projection", TOOLS.parent / "bootstrap/bootstrap.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        cls = next(value for value in module.__dict__.values() if isinstance(value, type) and "trust_vars" in value.__dict__)
        fixture = dict(self.instance, extra="not-a-trust-variable", custody="operator", container_retention_fallback=False, target_client_id=None)
        self.assertEqual(plan.trust_variables(fixture), cls.trust_vars(None, fixture))
        self.assertEqual(plan.TRUST_KEYS, module.TRUST_VARIABLES)
        # Also use the bootstrap suite's own init fixture, without importing its
        # fake CLI dispatcher or executing a cloud command.
        directory = self.root / "bootstrap-fixture"
        result = subprocess.run([sys.executable, str(TOOLS.parent / "bootstrap/tests/fixture.py"), "init"],
                                env=dict(os.environ, SF_INSTANCE_DIR=str(directory), FAKE_DB=str(self.root / "bootstrap-db"), CALLS=str(self.root / "bootstrap-calls")),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        fixture = json.loads((directory / "config/instance.tfvars.json").read_text())
        self.assertEqual(plan.trust_variables(fixture), cls.trust_vars(None, fixture))


def squat_cases():
    old, new = plain(), plain(sha=NEW).replace("v0.1.0", "v0.2.0")
    cases = [("identical", b"name: unchanged\njobs: {}\n", b"name: unchanged\njobs: {}\n", True, "ahead"),
             ("bump", new.encode(), old.encode(), True, "ahead"),
             ("ops-valid", canonical("ph-ops.yml").encode(), None, True, "ahead")]
    edits = {
        "escaped-key": '\\u0063oncurrency: {group: sf-host-a}',
        "quoted-key": '"concurrency": {group: "sf-host-a", cancel-in-progress: true}',
        "escaped-group": 'concurrency: {group: "sf-\\x68ost-a"}',
        "anchor": 'fixture: &job {concurrency: sf-host-a}',
        "alias": 'fixture: *job', "merge": 'fixture: {<<: *job}',
        "cancel": 'concurrency: {group: sf-host-a, cancel-in-progress: true}',
        "queue": 'concurrency: {group: sf-host-a}',
    }
    for label, line in edits.items():cases.append((label, (old + line + "\n").encode(), old.encode(), False, "ahead"))
    cases += [("tab", new.replace("    uses", "\tuses").encode(), old.encode(), False, "ahead"),
              ("crlf", new.replace("\n", "\r\n").encode(), old.encode(), False, "ahead"),
              ("new-path", b"name: new\n", None, False, "ahead"),
              ("unreadable-base", new.encode(), None, False, "ahead"),
              ("repository", new.replace(callers.SOURCE, "example-org/example-instance").encode(), old.encode(), False, "ahead"),
              ("basename", new.replace("ph-plan.yml", "ph-power.yml").encode(), old.encode(), False, "ahead"),
              ("diverged", new.encode(), old.encode(), False, "diverged"),
              ("behind", new.encode(), old.encode(), False, "behind"),
              ("ops-repository", canonical("ph-ops.yml").replace(callers.SOURCE, "example-org/example-instance").encode(), None, False, "ahead")]
    return cases
