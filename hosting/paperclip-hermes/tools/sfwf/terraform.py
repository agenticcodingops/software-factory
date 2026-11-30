"""Saved-plan host operations. Plan-guard is always the merged standalone CLI."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from . import azure, context

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
VM_ADDRESS = 'module.host.module.vm[0].azapi_resource.this[0]'


@dataclass(frozen=True)
class HostApplyResult:
    pre_vm_id: str | None
    plan_creates_vm: bool
    apply_ok: bool
    apply_vm_id: str | None
    rendered_agent_sha256: str | None
    custom_data_source: str
    custom_data: str
    stamp: tuple
    apply_vm_id_source: str = "immediate-post-apply-vm-show"
    derived_agent_sha256: str | None = None
    installation_complete: bool | None = None
    kit_commit: str | None = None


@dataclass
class HostPlan:
    path: Path
    data: dict
    variables: dict
    working_dir: Path
    directory: object

    def close(self):
        self.directory.cleanup()


def tf(working_dir, *args):
    version = subprocess.run(["terraform", "version", "-json"], check=True, capture_output=True, text=True)
    if json.loads(version.stdout).get("terraform_version") != (ROOT / ".terraform-version").read_text().strip():
        raise context.WorkflowError("invalid-state", "Terraform version mismatch")
    result = subprocess.run(["terraform", "-chdir=" + str(working_dir), *args], capture_output=True, text=True)
    if result.returncode:
        raise context.WorkflowError("terraform-failed", "saved plan operation")
    return result.stdout


def _saved_plan(working_dir, variables, *, speculative=False, env="production"):
    directory = tempfile.TemporaryDirectory(prefix="sf-host-plan-")
    try:
        path = Path(directory.name) / "host.tfplan"
        var_file = Path(directory.name) / "variables.json"
        var_file.write_text(json.dumps(variables))
        args = ["plan", "-input=false", "-out=" + str(path), "-var-file=" + str(var_file)]
        if env == "plan" or speculative:
            args.append("-lock=false")
        if speculative:
            args.append("-refresh=false")
        tf(working_dir, *args)
        data = json.loads(tf(working_dir, "show", "-json", str(path)))
        return HostPlan(path, data, variables, Path(working_dir), directory)
    except Exception:
        directory.cleanup()
        raise


def _guard(plan, override_replace=False):
    path = plan.path.with_suffix(".json")
    path.write_text(json.dumps(plan.data))
    args = [sys.executable, "-I", str(TOOLS / "plan-guard.py"), str(path)]
    if override_replace:
        args.append("--override-replace")
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise context.WorkflowError("plan-refused", "plan-guard rejected saved plan")


def host_plan(target, *, env, apply, override_replace, destroy_path=False, restore_mode=False,
              working_dir=None, variables=None, custom_data=None, render_for_new_vm=False, protocol_tags=None):
    context.require_host(target)
    if env not in ("plan", "production", "restore") or env == "plan" and apply:
        raise context.WorkflowError("invalid-request", "host environment/apply")
    if destroy_path and context.job()[0] != "ph-teardown.yml":
        raise context.WorkflowError("invalid-request", "disk destroy path")
    directory = Path(working_dir or TOOLS.parent / "terraform/stacks/host")
    # Destruction additionally needs a tree authorized by the merged render-host.py.
    if destroy_path and "prevent_destroy = false" not in (directory.parent.parent / "modules/host/main.tf").read_text():
        raise context.WorkflowError("invalid-request", "authorized isolated destroy tree required")
    if env == "production":
        entry = azure._login_entry(target, "deploy")
        child_env = dict(os.environ, AZURE_CONFIG_DIR=entry["directory"])
        result = subprocess.run(["bash", str(TOOLS / "check-azure-prerequisites.sh"), azure.config.host(target)["subscription_id"]], env=child_env, capture_output=True)
        if result.returncode:
            raise context.WorkflowError("prerequisites-failed")
    tags = azure.vm_tags(target) if protocol_tags is None else protocol_tags
    values = dict(variables or {})
    if restore_mode:
        # Host preparation/start ordering is a kit contract; the stack has no restore_mode input.
        if env not in ("production", "restore"):
            raise context.WorkflowError("invalid-request", "restore environment")
    values.update(bootstrap_custom_data=custom_data, bootstrap_render_for_new_vm=render_for_new_vm,
                  protocol_tags={key: value for key, value in tags.items() if key in azure.PROTOCOL},
                  allow_disk_destroy=bool(destroy_path))
    plan = _saved_plan(directory, values, env=env)
    try:
        _guard(plan, override_replace)
    except Exception:
        plan.close()
        raise
    return plan


def _invariants(plan):
    value = plan.data.get("planned_values", {}).get("outputs", {}).get("invariants", {}).get("value")
    if not isinstance(value, dict):
        value = plan.data.get("output_changes", {}).get("invariants", {}).get("after")
    if not isinstance(value, dict) or not isinstance(value.get("custom_data"), str):
        raise context.WorkflowError("invalid-state", "unknown host invariants")
    return value


def _speculative_render(working_dir, variables):
    values = dict(variables or {}, bootstrap_custom_data=None, bootstrap_render_for_new_vm=True, protocol_tags={}, allow_disk_destroy=False)
    plan = _saved_plan(working_dir, values, speculative=True)
    try:
        matches = [entry for entry in plan.data.get("resource_changes", []) if entry.get("address") == "module.host.terraform_data.invariants"]
        if len(matches) != 1:
            raise ValueError()
        change = matches[0]["change"]
        unknown = change.get("after_unknown", {})
        if unknown is True or not isinstance(unknown, dict) or unknown.get("input"):
            raise ValueError()
        value = change["after"]["input"]
        if not isinstance(value, str):
            raise ValueError()
        return value
    except (KeyError, TypeError, ValueError):
        raise context.WorkflowError("invalid-state", "unknown speculative render invariants") from None
    finally:
        plan.close()


def _vm_resource(resource):
    values = resource.get("change", {}).get("after") or resource.get("change", {}).get("before") or resource.get("values", {})
    return (resource.get("address", "").startswith("module.host.module.vm[")
            and resource.get("type") == "azapi_resource"
            and str(values.get("type", "")).split("@", 1)[0].lower() == "microsoft.compute/virtualmachines")


def _creates_vm(data):
    return any(_vm_resource(resource) and "create" in resource.get("change", {}).get("actions", []) for resource in data.get("resource_changes", []))


def _state_has_vm(directory, vm):
    addresses = tf(directory, "state", "list").splitlines()
    if not addresses:
        return False
    state = json.loads(tf(directory, "show", "-json"))
    def resources(module):
        yield from module.get("resources", [])
        for child in module.get("child_modules", []):
            yield from resources(child)
    return any(_vm_resource(resource) and resource.get("address") in addresses
               and str(resource.get("values", {}).get("id", "")).lower() == vm["id"].lower()
               for resource in resources(state.get("values", {}).get("root_module", {})))


def host_apply(target, *, receipt_custom_data, render_records, holds_mint, override_replace,
               env="production", working_dir=None, variables=None, destroy_path=False, restore_mode=False,
               completed_installation=None, kit_commit=None):
    from . import receipts
    context.require_host(target)
    stamp = context.stamp()
    pre = azure.vm_show(target)
    directory = Path(working_dir or TOOLS.parent / "terraform/stacks/host")
    if pre and not _state_has_vm(directory, pre):
        raise context.WorkflowError("invalid-state", "orphan-vm", "delete the orphan VM, keep the data disk, re-run")
    tags = pre["tags"] if pre else {}
    source, plan, rendered_digest = "fresh-render", None, None
    common = dict(env=env, apply=True, override_replace=override_replace, destroy_path=destroy_path,
                  restore_mode=restore_mode, working_dir=directory, variables=variables, protocol_tags=tags)
    try:
        if pre is None:
            plan = host_plan(target, **common, custom_data=None, render_for_new_vm=True)
            invariants = _invariants(plan)
            accepted, rendered_digest = invariants["custom_data"], invariants.get("agent_sha256")
            if rendered_digest != azure.agent_digest(accepted):
                raise context.WorkflowError("invalid-state", "fresh plan digest mismatch")
            if holds_mint:
                receipts.write_render(target, {"custom_data": accepted, "agent_sha256": rendered_digest})
        elif receipt_custom_data is not None:
            if not isinstance(receipt_custom_data, str):
                raise context.WorkflowError("invalid-request", "receipt custom_data bytes required")
            accepted, source = receipt_custom_data, "render-record"
            plan = host_plan(target, **common, custom_data=accepted)
        else:
            # This flag-true plan is read and discarded, never guarded or applied.
            candidate = _speculative_render(directory, variables)
            def candidates():
                yield "resume-render", candidate
                records = list(render_records())
                records.sort(key=lambda item: (int(item["run_id"]), int(item["attempt"])), reverse=True)
                for record in records:
                    yield "render-record", record.get("custom_data")
            for candidate_source, candidate in candidates():
                if not isinstance(candidate, str):
                    continue
                try:
                    plan = host_plan(target, **common, custom_data=candidate)
                except context.WorkflowError as exc:
                    if exc.outcome == "plan-refused":
                        continue
                    raise
                accepted, source = candidate, candidate_source
                break
            if plan is None:
                raise context.WorkflowError("refused", "no accepted custom_data candidate", "resume from the interrupted run's SHA (Re-run failed jobs) or rebuild")
        derived = azure.agent_digest(accepted)
        creates = _creates_vm(plan.data)
        tf(directory, "apply", "-input=false", str(plan.path))
        post = azure.vm_show(target)
        if not post:
            raise context.WorkflowError("invalid-state", "post-apply VM absent")
        complete = completed_installation(target) if completed_installation else None
        if complete is not None and type(complete) is not bool:
            raise context.WorkflowError("invalid-request", "installation lookup must return bool")
        return HostApplyResult(pre["vmId"] if pre else None, creates, True, post["vmId"], rendered_digest,
                               source, accepted, stamp, derived_agent_sha256=derived,
                               installation_complete=complete, kit_commit=kit_commit)
    finally:
        if plan is not None:
            plan.close()


def tailnet_plan(*, working_dir, variables, recipient, age_binary):
    from . import envelope
    plan = _saved_plan(working_dir, variables)
    try:
        _guard(plan)
        tf(working_dir, "apply", "-input=false", str(plan.path))
        # The sensitive value is unknown in a create/rotation plan. Capture state
        # output only in memory and send it directly to age, never diagnostics.
        try:
            output = json.loads(tf(working_dir, "output", "-json", "join_key"))
        except ValueError:
            raise context.WorkflowError("invalid-state", "unknown join key") from None
        if not isinstance(output, str) or not output:
            raise context.WorkflowError("invalid-state", "unknown join key")
        return envelope.encrypt(output.encode(), recipient, binary=age_binary)
    finally:
        plan.close()


def policy_lint(mode, *, policy, operator, operation="plan", baseline_plan=None, live_policy=None):
    if mode not in ("enforcing", "report-only") or mode == "report-only" and (operation != "plan" or not baseline_plan or not live_policy):
        raise context.WorkflowError("invalid-request", "policy lint mode")
    args = [sys.executable, "-I", str(TOOLS / "policy-lint.py"), str(policy), "--operator", operator,
            "--mode", mode, "--operation", operation]
    if baseline_plan:
        args += ["--baseline-plan", str(baseline_plan), "--live-policy", str(live_policy)]
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise context.WorkflowError("refused", "policy-lint")
    return result.stdout
