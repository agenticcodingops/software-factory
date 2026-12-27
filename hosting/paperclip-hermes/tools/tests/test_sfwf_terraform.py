"""Offline Terraform stub, real merged plan-guard and saved-plan provenance."""

import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import host_state_fixture as host_state
from test_sfwf_stdlib import TOOLS, ROOT
from test_sfwf_azure import CUSTOM, DIGEST, RESOURCE
from test_sfwf_config import guid, target_config
from sfwf import azure, claims, config, context, envelope, receipts, selfref, terraform

FORK = "example-fork/software-factory"

STUB = r'''
import hashlib, json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as out:
    out.write(json.dumps(['terraform', *args]) + '\n')
if os.environ.get('STUB_ENV_LOG'):
    with open(os.environ['STUB_ENV_LOG'], 'a') as out:
        out.write(json.dumps({'args': args, 'env': dict(os.environ)}) + '\n')
if args[0] == 'version':
    print(json.dumps({'terraform_version': os.environ['TF_VERSION']})); sys.exit()
args = args[1:]
if args[:2] == ['state', 'list']:
    print('' if os.environ.get('ORPHAN') else os.environ['VM_ADDRESS']); sys.exit()
if args[0] == 'plan':
    variables = json.loads(pathlib.Path(next(a.split('=',1)[1] for a in args if a.startswith('-var-file='))).read_text())
    if variables.get('issue_join_key'):
        actions = ['delete', 'create'] if variables.get('join_generation') else ['create']
        value = {'resource_changes': [{'address': 'module.tailnet.tailscale_tailnet_key.join[0]', 'type': 'tailscale_tailnet_key', 'change': {'actions': actions, 'after': {}, 'after_unknown': {'key': True}}}], 'planned_values': {'outputs': {'join_key': {'sensitive': True}}}, 'output_changes': {'join_key': {'after_unknown': True, 'after_sensitive': True}}}
        if os.environ.get('REJECT_TAILNET'):
            value['resource_changes'].append({'type': 'tailscale_acl', 'change': {'actions': ['delete'], 'before': {'acl': 'fixture policy'}, 'after': None}})
        path = pathlib.Path(next(a.split('=',1)[1] for a in args if a.startswith('-out=')))
        path.write_text(json.dumps(value))
        sys.exit()
    raw = variables['bootstrap_custom_data']
    custom = os.environ['RENDER_DATA'] if raw is None else raw
    before = {} if os.environ.get('NEW_VM') else {'type':'Microsoft.Compute/virtualMachines@2024-07-01', 'tags': variables['protocol_tags'], 'replace_triggers_external_values':[hashlib.sha256(('|' + os.environ['STATE_DATA']).encode()).hexdigest()]}
    after = {'type':'Microsoft.Compute/virtualMachines@2024-07-01', 'tags':variables['protocol_tags'], 'replace_triggers_external_values':[hashlib.sha256(('|' + custom).encode()).hexdigest()]}
    value = {'resource_changes':[{'address':os.environ['VM_ADDRESS'], 'type':'azapi_resource', 'change':{'actions':json.loads(os.environ.get('ACTIONS','["no-op"]')), 'before':before, 'after':after}}, {'address':'module.host.terraform_data.invariants', 'type':'terraform_data', 'change':{'actions':['update'], 'after': {'input':custom}, 'after_unknown': {'input':bool(os.environ.get('UNKNOWN_RENDER'))}}}], 'planned_values':{'outputs':{'invariants':{'value':{'custom_data':custom, 'agent_sha256':os.environ['DIGEST'] if raw is None else None}}}}}
    if os.environ.get('MISSING_RENDER'): value['resource_changes'].pop()
    path = pathlib.Path(next(a.split('=',1)[1] for a in args if a.startswith('-out=')))
    path.write_text(json.dumps(value))
    with open(os.environ['STUB_LOG'], 'a') as out: out.write(json.dumps(['variables', variables, str(path)]) + '\n')
elif args[:2] == ['show','-json']:
    if len(args) == 2:
        print(json.dumps({'values':{'root_module':{'resources':[{'address':os.environ['VM_ADDRESS'], 'type':'azapi_resource', 'values':{'type':'Microsoft.Compute/virtualMachines@2024-07-01', 'id':os.environ['VM_RESOURCE']}}]}}}))
    else:
        print(pathlib.Path(args[-1]).read_text())
elif args[0] == 'output':
    if not pathlib.Path(os.environ['STUB_LOG'] + '.applied').exists(): sys.exit(1)
    print(json.dumps(None if os.environ.get('EMPTY_JOIN_KEY') else 'join-' + 'fixture'))
elif args[0] == 'apply':
    if os.environ.get('APPLY_FAIL'): print(os.environ.get('APPLY_STDERR', ''), file=sys.stderr); sys.exit(1)
    pathlib.Path(os.environ['STUB_LOG'] + '.applied').touch()
elif args[0] == 'init':
    pass
elif args[0] != 'apply':
    sys.exit(1)
'''


class TerraformTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log = self.root / "calls"
        self.log.touch()
        binary = self.root / "terraform"
        binary.write_text("#!" + sys.executable + "\n" + STUB)
        binary.chmod(0o755)
        az = self.root / "az"
        az.write_text("#!" + sys.executable + "\n" + "import json, os, sys\nwith open(os.environ['STUB_LOG'], 'a') as out: out.write(json.dumps(['az', *sys.argv[1:]]) + '\\n')\nif os.environ.get('PREREQ_FAIL'): print(os.environ.get('PREREQ_STDERR', ''), file=sys.stderr); sys.exit(1)\nprint(os.environ.get('PREREQ_STATE', 'Registered'))\n")
        az.chmod(0o755)
        self.patchers = [mock.patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"], STUB_LOG=str(self.log),
            TF_VERSION=(ROOT / ".terraform-version").read_text().strip(), VM_ADDRESS=terraform.VM_ADDRESS, VM_RESOURCE=RESOURCE, RENDER_DATA=CUSTOM, STATE_DATA=CUSTOM, DIGEST=DIGEST,
            SF_JOB_KIND="host", SF_TARGET="demo", SF_WORKFLOW="ph-deploy.yml", GITHUB_RUN_ID="100", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="deploy"),
            mock.patch.object(config, "target", return_value=target_config()),
            mock.patch.object(config, "status_on_main", return_value="active"), mock.patch.object(selfref, "verify", return_value={"workflow_repository": FORK}),
            mock.patch.object(azure, "_login_entry", return_value={"directory": str(self.root), "client_id": guid(5)})]
        for patch in self.patchers:
            patch.start()
            self.addCleanup(patch.stop)
        self.vm = dict(id=RESOURCE, vmId=guid(10), timeCreated="2026-11-30T10:00:00Z", tags={"sf-delivery-recipient": "opaque-old-binding"})
        self.reads = 0
        self.pre = copy.deepcopy(self.vm)
        def read(target):
            self.reads += 1
            with self.log.open("a") as stream:
                stream.write(json.dumps(["vm_show", self.reads]) + "\n")
            return copy.deepcopy(self.pre if self.reads == 1 else self.vm)
        patch = mock.patch.object(azure, "vm_show", side_effect=read)
        patch.start()
        self.addCleanup(patch.stop)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def apply(self, receipt=CUSTOM, records=lambda: [], mint=False, **kwargs):
        return terraform.host_apply("demo", receipt_custom_data=receipt, render_records=records, holds_mint=mint,
            override_replace=kwargs.pop("override_replace", False), working_dir=self.root, completed_installation=lambda target: False, **kwargs)

    def test_host_apply_result(self):
        for actions in (["create"], ["delete", "create"], ["no-op"]):
            with self.subTest(actions=actions), mock.patch.dict(os.environ, ACTIONS=json.dumps(actions)):
                self.reads = 0
                self.pre = None if actions == ["create"] else copy.deepcopy(self.vm)
                self.log.write_text("")
                if self.pre is None:
                    with mock.patch.dict(os.environ, NEW_VM="1"):
                        result = self.apply(receipt=None)
                elif actions == ["delete", "create"]:
                    # Merged plan-guard refuses replacements even with its override.
                    with self.assertRaisesRegex(context.WorkflowError, "plan-guard"):
                        self.apply(override_replace=True)
                    self.assertTrue(terraform._creates_vm({"resource_changes": [{"address": terraform.VM_ADDRESS, "type": "azapi_resource", "change": {"actions": actions, "after": {"type": "Microsoft.Compute/virtualMachines@2024-07-01"}}}]}))
                    continue
                else:
                    result = self.apply()
                self.assertEqual(result.plan_creates_vm, "create" in actions)
                self.assertEqual(result.stamp, context.stamp())
                self.assertEqual(result.pre_vm_id, self.pre["vmId"] if self.pre else None)
                self.assertEqual(result.apply_vm_id, guid(10))
                self.assertEqual(result.apply_vm_id_source, "immediate-post-apply-vm-show")
                self.assertEqual(self.calls()[0], ["vm_show", 1])
                self.assertTrue(result.apply_ok)

    def test_stored_custom_data_belongs_to_the_vm_in_the_state(self):
        vm, invariants = host_state.vm(CUSTOM), host_state.invariants(CUSTOM)
        self.assertEqual((terraform.VM_ADDRESS, terraform.INVARIANTS_ADDRESS, terraform.DATA_DISK_ADDRESS),
                         (host_state.VM, host_state.INVARIANTS, host_state.DATA_DISK))
        self.assertEqual(terraform.stored_custom_data(host_state.state(vm, invariants)), CUSTOM)
        self.assertEqual(terraform.stored_custom_data(host_state.state(invariants), vm_required=False), CUSTOM)
        with self.assertRaises(context.WorkflowError):
            terraform.stored_custom_data(host_state.state(invariants))
        no_fingerprint = copy.deepcopy(vm)
        del no_fingerprint["values"]["replace_triggers_external_values"]
        old_shape = copy.deepcopy(vm)
        old_shape["values"]["custom_data"] = CUSTOM
        for name, resources in {
                "no invariants": [vm], "two invariants": [vm, invariants, invariants], "invariants of an older VM": [host_state.vm("other"), invariants],
                "no input": [vm, {"address": host_state.INVARIANTS, "type": "terraform_data", "values": {}}],
                "empty input": [host_state.vm(""), host_state.invariants("")], "input is no text": [vm, host_state.invariants(7)],
                "no values": [vm, {"address": host_state.INVARIANTS, "type": "terraform_data"}],
                "two VMs": [vm, vm, invariants], "no fingerprint": [no_fingerprint, invariants],
                "empty fingerprint": [host_state.vm(CUSTOM, replace_triggers_external_values=[]), invariants],
                "custom_data only in the VM": [old_shape]}.items():
            for vm_required in (True, False):
                with self.subTest(name, vm_required=vm_required), self.assertRaises(context.WorkflowError) as failure:
                    terraform.stored_custom_data(host_state.state(*resources), vm_required=vm_required)
                self.assertNotIn(CUSTOM, str(failure.exception))
        for state in (None, {}, {"values": {}}):
            with self.subTest(state=state), self.assertRaises(context.WorkflowError):
                terraform.stored_custom_data(state, vm_required=False)

    def test_resume_custom_data_candidates(self):
        records = [{"run_id": "8", "attempt": "1", "custom_data": CUSTOM}, {"run_id": "9", "attempt": "1", "custom_data": "rejected-forged-record"}]
        with mock.patch.dict(os.environ, RENDER_DATA="rejected-job-render"):
            result = self.apply(receipt=None, records=lambda: records)
        self.assertEqual(result.custom_data_source, "render-record")
        self.assertEqual(result.custom_data, CUSTOM)
        self.assertEqual(result.derived_agent_sha256, DIGEST)
        variables = [call for call in self.calls() if call[0] == "variables"]
        self.assertEqual([call[1]["bootstrap_custom_data"] for call in variables], [None, "rejected-job-render", "rejected-forged-record", CUSTOM])
        self.assertEqual(variables[0][1]["protocol_tags"], {})
        self.assertTrue(variables[0][1]["bootstrap_render_for_new_vm"])
        plans = [call for call in self.calls() if call[0] == "terraform" and "plan" in call]
        self.assertIn("-refresh=false", plans[0])
        self.assertIn("-lock=false", plans[0])
        applies = [call for call in self.calls() if call[0] == "terraform" and "apply" in call]
        self.assertEqual(len(applies), 1)
        self.assertEqual(applies[0][-1], variables[-1][2])
        self.assertFalse(any(Path(call[2]).exists() for call in variables))
        self.reads = 0
        self.log.write_text("")
        with mock.patch.dict(os.environ, RENDER_DATA=CUSTOM), mock.patch.object(terraform, "_guard", wraps=terraform._guard) as guard:
            result = self.apply(receipt=None)
            self.assertEqual(result.custom_data_source, "resume-render")
            # Only the real candidate plan is guarded; the speculative plan is discarded.
            self.assertEqual(guard.call_count, 1)
        self.reads = 0
        self.log.write_text("")
        with mock.patch.dict(os.environ, RENDER_DATA="rejected-job-render"), self.assertRaisesRegex(context.WorkflowError, "Re-run failed jobs"):
            self.apply(receipt=None, records=lambda: [{"run_id": "1", "attempt": "1", "custom_data": "forged"}])
        self.assertFalse(any("apply" in call for call in self.calls()))
        for marker in ("MISSING_RENDER", "UNKNOWN_RENDER"):
            self.reads = 0
            with self.subTest(marker=marker), mock.patch.dict(os.environ, **{marker: "1"}), self.assertRaisesRegex(context.WorkflowError, "invalid-state"):
                self.apply(receipt=None)

    def test_source_repository_is_always_the_verified_workflow_repository(self):
        settings = {"source_repository": "example-other/software-factory"}
        # A resumed VM: the speculative render, then the plan with its candidate.
        self.assertEqual(self.apply(receipt=None, variables=settings).custom_data_source, "resume-render")
        self.pre, self.reads = None, 0
        with mock.patch.dict(os.environ, NEW_VM="1", ACTIONS='["create"]'):
            self.assertEqual(self.apply(receipt=None, variables=settings).custom_data_source, "fresh-render")
        plans = [call[1] for call in self.calls() if call[0] == "variables"]
        self.assertEqual([plan["bootstrap_render_for_new_vm"] for plan in plans], [True, False, True])
        self.assertEqual([plan["source_repository"] for plan in plans], [FORK] * 3)

    def test_no_apply_for_a_target_that_main_calls_fenced_now(self):
        new = dict(NEW_VM="1", ACTIONS='["create"]')
        for name, vm, env, status, reason in (("a new VM", None, new, "fenced", "target-fenced"), ("a VM that exists", self.vm, {}, "fenced", "target-fenced"),
                                              ("a new VM, main not readable", None, new, None, "main-unreadable"),
                                              ("a VM that exists, main not readable", self.vm, {}, None, None)):
            with self.subTest(name), mock.patch.dict(os.environ, env), mock.patch.object(config, "status_on_main", return_value=status):
                self.pre, self.reads = copy.deepcopy(vm), 0
                self.log.write_text("")
                if reason:
                    with self.assertRaisesRegex(context.WorkflowError, reason):
                        self.apply(receipt=None if vm is None else CUSTOM)
                else:
                    self.apply()
                self.assertEqual(any("apply" in call for call in self.calls()), reason is None)

    def test_orphan_vm_refused(self):
        with mock.patch.dict(os.environ, ORPHAN="1"), self.assertRaisesRegex(context.WorkflowError, "orphan-vm.*delete the orphan VM"):
            self.apply()
        self.assertFalse(any("import" in call or "plan" in call for call in self.calls()))

    def test_fresh_render_record_before_apply(self):
        self.pre = None
        def write(target, record):
            self.assertEqual(record, {"custom_data": CUSTOM, "agent_sha256": DIGEST})
            self.assertFalse(any("apply" in call for call in self.calls()))
        with mock.patch.dict(os.environ, NEW_VM="1", ACTIONS='["create"]'), mock.patch.object(receipts, "write_render", side_effect=write) as writer:
            result = self.apply(receipt=None, mint=True)
        writer.assert_called_once()
        self.assertEqual(result.rendered_agent_sha256, DIGEST)

    def test_host_plan_preservation_guards_and_prerequisites(self):
        plan = terraform.host_plan("demo", env="plan", apply=False, override_replace=False, working_dir=self.root, custom_data=CUSTOM)
        try:
            self.assertEqual(plan.variables["protocol_tags"], self.vm["tags"])
            self.assertFalse(plan.variables["allow_disk_destroy"])
            self.assertTrue(any("-lock=false" in call for call in self.calls()))
        finally:
            plan.close()
        with self.assertRaises(context.WorkflowError):
            terraform.host_plan("demo", env="plan", apply=True, override_replace=False)
        with mock.patch.object(context, "job", return_value=("ph-deploy.yml", "host", "production")), self.assertRaises(context.WorkflowError):
            terraform.host_plan("demo", env="production", apply=True, override_replace=True, destroy_path=True)
        # PR12 (P-K): exactly the ph-move decommission job joins ph-teardown on the disk destroy path.
        for job in (("ph-move.yml", "prepare", "production"), ("ph-move.yml", "cutover", "production"),
                    ("ph-move.yml", "decommission", "restore"), ("ph-deploy.yml", "host", "production")):
            with self.subTest(refused=job), mock.patch.object(context, "job", return_value=job):
                with self.assertRaisesRegex(context.WorkflowError, "disk destroy path"):
                    terraform.host_plan("demo", env="production", apply=True, override_replace=True, destroy_path=True)
        tree = self.root / "authorized"
        (tree / "stacks/host").mkdir(parents=True)
        (tree / "modules/host").mkdir(parents=True)
        (tree / "modules/host/main.tf").write_text("lifecycle {\n  prevent_destroy = false\n}\n")
        decommission = ("ph-move.yml", "decommission", "production")
        with self.subTest(accepted="ph-move decommission"), mock.patch.object(context, "job", return_value=decommission):
            # Both destroy guards pass; the sentinel stops the plan at its first later step.
            with mock.patch.object(terraform, "_environment", side_effect=RuntimeError("past both destroy guards")):
                with self.assertRaisesRegex(RuntimeError, "past both destroy guards"):
                    terraform.host_plan("demo", env="production", apply=True, override_replace=True, destroy_path=True,
                                        working_dir=tree / "stacks/host")
        with self.assertRaisesRegex(context.WorkflowError, "plan-guard"):
            terraform.host_plan("demo", env="production", apply=True, override_replace=True, working_dir=self.root, custom_data="changed")

    def test_production_prerequisites_precede_plan_and_failure_refuses(self):
        for env in ("plan", "production"):
            with self.subTest(env=env):
                self.log.write_text("")
                plan = terraform.host_plan("demo", env=env, apply=False, override_replace=False, working_dir=self.root, custom_data=CUSTOM)
                plan.close()
                calls = self.calls()
                prerequisites = [i for i, call in enumerate(calls) if call[0] == "az"]
                first_plan = next(i for i, call in enumerate(calls) if call[0] == "terraform" and "plan" in call)
                if env == "production":
                    self.assertEqual(len(prerequisites), 8)
                    self.assertLess(max(prerequisites), first_plan)
                    self.assertIn("EncryptionAtHost", calls[prerequisites[-1]])
                else:
                    self.assertEqual(prerequisites, [])
        self.log.write_text("")
        with mock.patch.dict(os.environ, PREREQ_FAIL="1"), self.assertRaisesRegex(context.WorkflowError, "prerequisites-failed"):
            terraform.host_plan("demo", env="production", apply=False, override_replace=False, working_dir=self.root, custom_data=CUSTOM)
        self.assertTrue(any(call[0] == "az" for call in self.calls()))
        self.assertFalse(any(call[0] == "terraform" and ("plan" in call or "apply" in call) for call in self.calls()))

        for name, extra, reason in (("missing", {"PREREQ_STATE": "NotRegistered"}, "Microsoft.Compute is not registered"),
                                    ("az", {"PREREQ_FAIL": "1", "PREREQ_STDERR": "ERROR: private-detail"}, "")):
            with self.subTest(name), mock.patch.dict(os.environ, extra), self.assertRaises(context.WorkflowError) as caught:
                terraform.host_plan("demo", env="production", apply=False, override_replace=False, working_dir=self.root, custom_data=CUSTOM)
            self.assertEqual((caught.exception.outcome, caught.exception.reason), ("prerequisites-failed", reason))

    # The two layouts of terraform/internal/command/format/diagnostic.go v1.17.2: with colours and a left rule, and plain.
    @staticmethod
    def ruled(text):
        red, reset = "\x1b[31m", "\x1b[0m"
        body = "".join(red + "│" + reset + (" " + line if line else "") + "\n" for line in text.splitlines())
        return red + "╷" + reset + "\n" + body.replace("Error: ", "\x1b[1m" + red + "Error: " + reset, 1) + red + "╵" + reset + "\n"

    def test_only_a_safe_part_of_a_terraform_error_is_printed(self):
        secret = "Secr3t0fixture/value"
        source = "  with module.host.x,\n  on main.tf line 5, in resource \"x\" \"y\":\n   5:   name = \"" + secret + "\"\n\n"
        azapi = ("Error: Failed to create/update resource\n\n" + source + "creating/updating Resource " + secret + ": PUT\nhttps://example.test/\n" + "-" * 80
                 + "\nRESPONSE 409: 409 Conflict\nERROR CODE: AllocationFailed\n" + "-" * 80
                 + '\n{\n  "error": {\n    "code": "AllocationFailed",\n    "message": "' + secret + '"\n  }\n}\n')
        azurerm = ("Error: creating Managed Disk\n\n" + source + "performing CreateOrUpdate: unexpected status 403 (403 Forbidden) with\nerror: "
                   "RequestDisallowedByPolicy: Resource " + secret + " was disallowed\nby policy.\n")
        acl = ("Error: Invalid ACL\n\n" + source + "ACL validation failed: test(s) failed; [{operator@example.com [address\n\"tag:pcpilot:443\": want: Drop, got: Accept]}]\n")
        syntax = "Error: Invalid ACL\n\n" + source + "invalid access controls: line 3, column 5 (400)\n"
        for name, text, expected in (
                ("azapi", azapi, "Azure error code AllocationFailed"), ("azurerm", azurerm, "Azure error code RequestDisallowedByPolicy"),
                ("two errors", azapi + "\n" + azurerm + "\n" + azapi, "Azure error code AllocationFailed, RequestDisallowedByPolicy"),
                ("policy test", acl, 'Invalid ACL: ACL validation failed: test(s) failed; [{operator@example.com [address "tag:pcpilot:443": want: Drop, got: Accept]}]'),
                ("policy syntax", syntax, "Invalid ACL: invalid access controls: line 3, column 5 (400)"),
                ("policy among others", azurerm + "\n" + acl + "\nError: Other\n\n" + secret + "\n", 'Invalid ACL: ACL validation failed: test(s) failed; '
                 '[{operator@example.com [address "tag:pcpilot:443": want: Drop, got: Accept]}]'),
                ("policy without a right to read", "Error: Invalid ACL\n\n" + source + secret + " (403)\n", ""),
                ("policy without an answer", "Error: Invalid ACL\n\n" + source + "Post " + secret + ": connection refused\n", ""),
                ("a value in the place of a code", "Error: x\n\nstatus 400 with error: " + secret + ": text\nERROR CODE: " + secret + "\nwith error: The " + secret + "\n", ""),
                ("anything else", "Error: Other\n\n" + secret + "\n", "")):
            for layout, shown in (("plain", text), ("ruled", "".join(map(self.ruled, re.split(r"\n(?=Error: )", text))))):
                with self.subTest(name, layout=layout), mock.patch.dict(os.environ, APPLY_FAIL="1", APPLY_STDERR=shown):
                    with self.assertRaises(context.WorkflowError) as caught:
                        terraform.tf(self.root, "apply", "fixture", target="demo", identity="deploy")
                    self.assertEqual(caught.exception.guidance, expected)
                    self.assertEqual(caught.exception.reason, "saved plan operation")
                    self.assertNotIn(secret, str(caught.exception))

    def test_tailnet_unknown_join_key_applied_then_encrypted(self):
        for generation in (0, 1):
            with self.subTest(generation=generation):
                self.log.write_text("")
                Path(str(self.log) + ".applied").unlink(missing_ok=True)
                def encrypt(plaintext, recipient, *, binary):
                    self.assertEqual(plaintext, b"join-" + b"fixture")
                    self.assertEqual((recipient, binary), ("fixture recipient", "fixture-age"))
                    calls = [call for call in self.calls() if call[0] == "terraform"]
                    apply_call = next(call for call in calls if "apply" in call)
                    plan_call = next(call for call in calls if "plan" in call)
                    path = next(arg.split("=", 1)[1] for arg in plan_call if arg.startswith("-out="))
                    self.assertEqual(apply_call[-1], path)
                    self.assertIn("-input=false", apply_call)
                    self.assertLess(calls.index(apply_call), next(i for i, call in enumerate(calls) if "output" in call))
                    # The helper must never persist or export the sensitive output.
                    for item in self.root.rglob("*"):
                        if item.is_file():
                            self.assertNotIn(plaintext, item.read_bytes())
                    for item in Path(path).parent.rglob("*"):
                        if item.is_file():
                            self.assertNotIn(plaintext, item.read_bytes())
                    self.assertFalse(any(plaintext.decode() in value for value in os.environ.values()))
                    return "fixture ciphertext"
                real_guard = terraform._guard
                def guarded(plan):
                    self.assertFalse(any("apply" in call or "output" in call for call in self.calls()))
                    real_guard(plan)
                with mock.patch.object(terraform, "_guard", side_effect=guarded) as guard, mock.patch.object(envelope, "encrypt", side_effect=encrypt) as encryptor:
                    result = terraform.tailnet_plan(target="demo", identity="deploy", side="target", working_dir=self.root, variables={"issue_join_key": True, "join_generation": generation}, recipient="fixture recipient", age_binary="fixture-age")
                self.assertEqual(result, "fixture ciphertext")
                guard.assert_called_once()
                encryptor.assert_called_once()
                self.assertFalse(guard.call_args.args[0].path.exists())

    def test_guard_does_not_persist_sensitive_plan_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "saved.tfplan"
            path.write_bytes(b"saved plan fixture")
            data = {"resource_changes": [], "planned_values": {"outputs": {"join_key": {"sensitive": True, "value": "join-" + "fixture"}}}}
            plan = terraform.HostPlan(path, data, {}, self.root, None)
            terraform._guard(plan)
            for item in Path(directory).iterdir():
                self.assertNotIn(b"join-" + b"fixture", item.read_bytes())

    def test_tailnet_guard_or_apply_failure_never_delivers(self):
        for marker, outcome in (("REJECT_TAILNET", "plan-refused"), ("APPLY_FAIL", "terraform-failed"), ("EMPTY_JOIN_KEY", "invalid-state")):
            with self.subTest(marker=marker), mock.patch.dict(os.environ, **{marker: "1"}), mock.patch.object(envelope, "encrypt") as encryptor:
                self.log.write_text("")
                with self.assertRaises(context.WorkflowError) as failure:
                    terraform.tailnet_plan(target="demo", identity="deploy", side="target", working_dir=self.root, variables={"issue_join_key": True}, recipient="fixture recipient", age_binary="fixture-age")
                self.assertEqual(failure.exception.outcome, outcome)
                encryptor.assert_not_called()
                if marker == "REJECT_TAILNET":
                    self.assertFalse(any("apply" in call or "output" in call for call in self.calls()))
                elif marker == "APPLY_FAIL":
                    self.assertFalse(any("output" in call for call in self.calls()))
                plan_call = next(call for call in self.calls() if "plan" in call)
                path = next(arg.split("=", 1)[1] for arg in plan_call if arg.startswith("-out="))
                self.assertFalse(Path(path).parent.exists())

    def test_host_terraform_environment_ignores_ambient_credentials(self):
        env_log = self.root / "environments"
        for environment, identity in (("plan", "plan"), ("production", "deploy"), ("restore", "restore")):
            with self.subTest(environment=environment), mock.patch.dict(os.environ, STUB_ENV_LOG=str(env_log), AZURE_CONFIG_DIR="ambient-directory", ARM_CLIENT_SECRET="ambient-fixture"):
                env_log.write_text("")
                plan = terraform.host_plan("demo", env=environment, apply=False, override_replace=False, working_dir=self.root, custom_data=CUSTOM)
                plan.close()
                if environment != "plan":
                    self.reads = 0
                    self.apply(receipt=None, env=environment)
                records = [json.loads(line) for line in env_log.read_text().splitlines()]
                self.assertTrue(records)
                for record in records:
                    self.assertEqual(record["env"]["AZURE_CONFIG_DIR"], str(self.root))
                    self.assertNotIn("ARM_CLIENT_SECRET", record["env"])
                azure._login_entry.assert_any_call("demo", identity, "target")

    def test_terraform_selected_session_environment(self):
        # Use real login/session selection with only federation and az stubbed.
        self.patchers[-1].stop()
        env_log = self.root / "environments"
        Path(str(self.log) + ".applied").touch()
        contamination = {key: "ambient-fixture" for key in (
            "ARM_CLIENT_ID", "ARM_CLIENT_SECRET", "ARM_CLIENT_CERTIFICATE_PATH", "ARM_CLIENT_CERTIFICATE_PASSWORD",
            "ARM_USE_MSI", "ARM_USE_OIDC", "ARM_OIDC_TOKEN", "ARM_OIDC_TOKEN_FILE_PATH", "ARM_OIDC_REQUEST_TOKEN",
            "ARM_OIDC_REQUEST_URL", "ARM_USE_AKS_WORKLOAD_IDENTITY", "ARM_SUBSCRIPTION_ID", "ARM_TENANT_ID",
            "AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_CLIENT_SECRET", "AZURE_FEDERATED_TOKEN_FILE",
            "AZURE_AUTHORITY_HOST", "AZURE_CONFIG_DIR", "ARM_ACCESS_KEY", "ARM_SAS_TOKEN",
            "TF_LOG", "TF_LOG_PATH", "TF_CLI_ARGS", "TF_CLI_ARGS_init", "TF_CLI_ARGS_plan")}
        with mock.patch.dict(azure.LOGINS, {}, clear=True), mock.patch.object(config, "vault_for", return_value={"vault_subscription_id": guid(21), "vault_tenant_id": guid(22)}), mock.patch.object(context, "trusted"), mock.patch.object(claims, "request_token", return_value="federation-fixture"), mock.patch.dict(os.environ, SF_IDENTITIES="plan deploy restore", RUNNER_TEMP=str(self.root), **contamination):
            sessions = {}
            for identity in ("plan", "deploy", "restore"):
                for side in ("target", "vault"):
                    sessions[identity, side] = azure.login(identity, side)
            for identity in ("plan", "deploy", "restore"):
                for side in ("target", "vault"):
                    with self.subTest(identity=identity, side=side):
                        env_log.write_text("")
                        with mock.patch.dict(os.environ, STUB_ENV_LOG=str(env_log)):
                            for args in (("init", "-input=false"), ("plan", "-input=false"), ("apply", "fixture.tfplan"), ("output", "-json", "join_key")):
                                if args[0] == "plan":
                                    # Exercise the high-level saved-plan path, including init/show.
                                    plan = terraform._saved_plan(self.root, {"issue_join_key": True}, target="demo", identity=identity, side=side)
                                    plan.close()
                                elif args[0] == "output":
                                    with mock.patch.object(envelope, "encrypt", return_value="fixture ciphertext"):
                                        terraform.tailnet_plan(target="demo", identity=identity, side=side, working_dir=self.root, variables={"issue_join_key": True}, recipient="fixture recipient", age_binary="fixture-age")
                                else:
                                    terraform.tf(self.root, *args, target="demo", identity=identity, side=side)
                        records = [json.loads(line) for line in env_log.read_text().splitlines()]
                        self.assertTrue(records)
                        self.assertTrue(any(record["args"] == ["version", "-json"] for record in records))
                        for record in records:
                            child = record["env"]
                            self.assertEqual(child["AZURE_CONFIG_DIR"], sessions[identity, side])
                            self.assertEqual(child["ARM_SUBSCRIPTION_ID"], guid(1 if side == "target" else 21))
                            self.assertEqual(child["ARM_TENANT_ID"], guid(2 if side == "target" else 22))
                            self.assertEqual(child["ARM_USE_CLI"], "true")
                            self.assertEqual(child["ARM_USE_OIDC"], "false")
                            self.assertEqual(child["ARM_USE_MSI"], "false")
                            self.assertEqual(child["ARM_USE_AKS_WORKLOAD_IDENTITY"], "false")
                            self.assertEqual(child["ARM_USE_AZUREAD"], "true")
                            self.assertFalse(any(value == "ambient-fixture" for key, value in child.items() if key.startswith(("ARM_", "AZURE_", "TF_LOG", "TF_CLI_ARGS"))))
                            self.assertNotIn("ARM_CLIENT_ID", child)
                            self.assertFalse(any("federation-fixture" in value for value in child.values()))
                            if "init" in record["args"]:
                                for option in ("use_oidc=false", "use_cli=true", "use_msi=false", "use_azuread_auth=true", "tenant_id=" + child["ARM_TENANT_ID"], "subscription_id=" + child["ARM_SUBSCRIPTION_ID"]):
                                    self.assertIn("-backend-config=" + option, record["args"])
                                self.assertIn("-reconfigure", record["args"])
            self.assertEqual(os.environ["ARM_CLIENT_SECRET"], "ambient-fixture")
            with mock.patch.dict(azure.LOGINS, {}, clear=True), self.assertRaisesRegex(context.WorkflowError, "login required"):
                terraform.tf(self.root, "version", target="demo", identity="deploy", side="target")

    def test_backend_reconfigure_preserves_only_state_location(self):
        directory = self.root / ".terraform"
        directory.mkdir()
        location = dict(storage_account_name="fixturestate", resource_group_name="rg-state", container_name="tfstate", key="host.tfstate")
        cached = dict(location, client_secret="cached-fixture", oidc_token="cached-token", use_oidc=True)
        (directory / "terraform.tfstate").write_text(json.dumps({"backend": {"type": "azurerm", "config": cached}}))
        terraform.tf(self.root, "init", "-input=false", target="demo", identity="deploy")
        call = next(call for call in self.calls() if "init" in call)
        for key, value in location.items():
            self.assertIn("-backend-config=" + key + "=" + value, call)
        self.assertFalse(any("cached-fixture" in arg or "cached-token" in arg for arg in call))

    def test_only_a_host_without_the_budget_webhook_gives_init_an_option(self):
        for value, expected in ((False, 1), (True, 0), (None, 0)):
            with self.subTest(value=value):
                self.log.write_text("")
                variables = {"bootstrap_custom_data": CUSTOM, "protocol_tags": {}} | ({} if value is None else {"budget_webhook": value})
                terraform._saved_plan(self.root, variables, target="demo", identity="deploy").close()
                init = next(call for call in self.calls() if "init" in call)
                self.assertEqual(init.count("-var=budget_webhook=false"), expected)

    def test_terraform_requires_explicit_valid_identity_and_side(self):
        for identity, side in ((None, "target"), ("", "target"), ("unknown", "vault"), ("deploy", "other")):
            with self.subTest(identity=identity, side=side), self.assertRaises(context.WorkflowError):
                terraform.tf(self.root, "version", target="demo", identity=identity, side=side)
        self.assertEqual(self.calls(), [])

    def test_policy_lint_refusals(self):
        with self.assertRaises(context.WorkflowError):
            terraform.policy_lint("report-only", policy="unused", operator="operator@example.com", operation="join")
