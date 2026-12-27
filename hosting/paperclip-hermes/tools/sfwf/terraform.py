"""Saved-plan host operations. Plan-guard is always the merged standalone CLI."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from . import azure, config, context, selfref

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
# ci/check-terraform.sh runs the readers of these addresses on the mocked plans and states of the pinned modules.
VM_ADDRESS = "module.host.module.vm[0].azapi_resource.this_linux_virtual_machine[0]"
INVARIANTS_ADDRESS = "module.host.terraform_data.invariants"
DATA_DISK_ADDRESS = "module.host.azurerm_managed_disk.data"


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
    created_data_disk: str | None = None  # the name of the data disk the applied plan created, else None


@dataclass
class HostPlan:
    path: Path
    data: dict
    variables: dict
    working_dir: Path
    directory: object

    def close(self):
        self.directory.cleanup()


def _environment(target, identity, side):
    if identity not in ("plan", "ops", "deploy", "restore", "mint") or side not in ("target", "vault"):
        raise context.WorkflowError("invalid-request", "Terraform session identity/side")
    entry = azure._login_entry(target, identity, side)
    if side == "target":
        subscription = azure.config.host(target)["subscription_id"]
        tenant = azure.config.target(target)["tenant"]
    elif side == "vault":
        vault = azure.config.vault_for(target)
        subscription, tenant = vault["vault_subscription_id"], vault["vault_tenant_id"]
    else:
        raise context.WorkflowError("invalid-request", "Terraform session side")
    # CLI authentication for both providers and the backend. No ambient service
    # principal, OIDC, MSI, CLI arguments or logging may override this session.
    # https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs/guides/azure_cli
    # https://registry.terraform.io/providers/hashicorp/azuread/latest/docs/guides/azure_cli
    # https://developer.hashicorp.com/terraform/language/backend/azurerm
    child = {key: value for key, value in os.environ.items()
             if not key.upper().startswith(("ARM_", "AZURE_", "TF_LOG", "TF_CLI_ARGS"))}
    child.update(AZURE_CONFIG_DIR=entry["directory"],
                 ARM_SUBSCRIPTION_ID=azure.config.guid(subscription), ARM_TENANT_ID=azure.config.guid(tenant),
                 ARM_USE_CLI="true", ARM_USE_OIDC="false", ARM_USE_MSI="false",
                 ARM_USE_AKS_WORKLOAD_IDENTITY="false", ARM_USE_AZUREAD="true")
    return child


def _backend_location(working_dir):
    # Initialization records partial backend configuration here. Preserve only
    # its state address when replacing cached authentication with our session.
    # https://developer.hashicorp.com/terraform/language/backend#initialization
    directory = Path(os.environ.get("TF_DATA_DIR", ".terraform"))
    if not directory.is_absolute():
        directory = Path(working_dir) / directory
    path = directory / "terraform.tfstate"
    if not path.exists():
        return []
    try:
        backend = json.loads(path.read_text())["backend"]
        if backend["type"] != "azurerm" or not isinstance(backend["config"], dict):
            raise ValueError()
        args = []
        for key in ("storage_account_name", "resource_group_name", "container_name", "key"):
            value = backend["config"].get(key)
            if value is not None:
                if not isinstance(value, str) or not value:
                    raise ValueError()
                args.append("-backend-config=" + key + "=" + value)
        return args
    except (OSError, ValueError, KeyError, TypeError):
        raise context.WorkflowError("invalid-state", "invalid initialized backend configuration") from None


def _safe_cause(stderr):
    """The part of a Terraform error that may be printed: Azure error codes or Tailscale's refusal of the policy, else "".

    Everything else stays withheld. azapi prints "ERROR CODE: <code>" on a line of its own, azurerm "with error: <code>:
    <message>". The instance prints its policy in the run summary already, so Tailscale's text about it adds no secret.
    Terraform wraps long lines, and it draws colours and a left rule also when the output is not a terminal.
    https://github.com/hashicorp/terraform/blob/v1.17.2/internal/command/format/diagnostic.go
    https://github.com/Azure/azure-sdk-for-go/blob/main/sdk/azcore/internal/exported/response_error.go
    https://github.com/hashicorp/go-azure-sdk/blob/main/sdk/client/client.go
    https://github.com/tailscale/terraform-provider-tailscale/blob/v0.30.0/tailscale/resource_acl.go
    """
    text = re.sub(r"^[│╷╵] ?", "", re.sub(r"\x1b\[[0-9;]*m", "", stderr), flags=re.M)
    for error in re.split(r"^(?=(?:Error|Warning): )", text, flags=re.M):
        title, *parts = error.split("\n\n")
        if title.strip() == "Error: Invalid ACL":
            if parts and parts[0].startswith("  "):
                del parts[0]  # the source lines
            detail = " ".join(" ".join(parts).split())
            if detail.isprintable() and re.match(r"ACL validation failed: |.+ \(400\)$", detail):
                return "Invalid ACL: " + detail[:800]
    codes = re.findall(r"\b(?:ERROR CODE:\s+(?=[A-Za-z]+[ \t]*$)|with\s+error:\s+(?=[A-Za-z]+:))([A-Z][A-Za-z]{2,59})\b", text, re.M)
    return "Azure error code " + ", ".join(list(dict.fromkeys(codes))[:3]) if codes else ""


def tf(working_dir, *args, target, identity, side="target"):
    child = _environment(target, identity, side)
    version = subprocess.run(["terraform", "version", "-json"], env=child, capture_output=True, text=True)
    if version.returncode:
        raise context.WorkflowError("terraform-failed", "version check")
    if json.loads(version.stdout).get("terraform_version") != (ROOT / ".terraform-version").read_text().strip():
        raise context.WorkflowError("invalid-state", "Terraform version mismatch")
    if args and args[0] == "init":
        # Override the stacks' OIDC defaults and discard any previously cached
        # backend authentication; all later state access uses this CLI session.
        args = (*args, *_backend_location(working_dir), "-reconfigure", "-backend-config=use_oidc=false", "-backend-config=use_cli=true",
                "-backend-config=use_msi=false", "-backend-config=use_azuread_auth=true",
                "-backend-config=subscription_id=" + child["ARM_SUBSCRIPTION_ID"],
                "-backend-config=tenant_id=" + child["ARM_TENANT_ID"])
    result = subprocess.run(["terraform", "-chdir=" + str(working_dir), *args], env=child, capture_output=True, text=True)
    if result.returncode:
        raise context.WorkflowError("terraform-failed", "saved plan operation", _safe_cause(result.stderr))
    return result.stdout


def _saved_plan(working_dir, variables, *, target, identity, side="target", speculative=False, env="production"):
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
        auth = dict(target=target, identity=identity, side=side)
        # This setting selects a module source, which init must know. The default needs no option.
        # https://developer.hashicorp.com/terraform/language/modules/configuration
        webhook = ["-var=budget_webhook=false"] if variables.get("budget_webhook") is False else []
        tf(working_dir, "init", "-input=false", *webhook, **auth)
        tf(working_dir, *args, **auth)
        data = json.loads(tf(working_dir, "show", "-json", str(path), **auth))
        return HostPlan(path, data, variables, Path(working_dir), directory)
    except Exception:
        directory.cleanup()
        raise


def _guard(plan, override_replace=False):
    # show JSON can contain a previous sensitive key even when the new key is
    # unknown. Feed the merged guard through stdin without another disk copy.
    args = [sys.executable, "-I", str(TOOLS / "plan-guard.py"), "/dev/stdin"]
    if override_replace:
        args.append("--override-replace")
    result = subprocess.run(args, input=json.dumps(plan.data), capture_output=True, text=True)
    if result.returncode:
        raise context.WorkflowError("plan-refused", "plan-guard rejected saved plan")


def host_plan(target, *, env, apply, override_replace, destroy_path=False, restore_mode=False,
              working_dir=None, variables=None, custom_data=None, render_for_new_vm=False, protocol_tags=None,
              identity=None, side="target"):
    context.require_host(target)
    if env not in ("plan", "production", "restore") or env == "plan" and apply:
        raise context.WorkflowError("invalid-request", "host environment/apply")
    # The disk destroy path: any ph-teardown job, and exactly the ph-move decommission job (teardown.DESTROY_JOBS).
    if destroy_path and context.job()[0] != "ph-teardown.yml" and context.job() != ("ph-move.yml", "decommission", "production"):
        raise context.WorkflowError("invalid-request", "disk destroy path")
    directory = Path(working_dir or TOOLS.parent / "terraform/stacks/host")
    # Destruction additionally needs a tree authorized by the merged render-host.py.
    if destroy_path and "prevent_destroy = false" not in (directory.parent.parent / "modules/host/main.tf").read_text():
        raise context.WorkflowError("invalid-request", "authorized isolated destroy tree required")
    auth = dict(target=target, identity=identity or ("plan" if env == "plan" else "restore" if env == "restore" else "deploy"), side=side)
    if env == "production":
        child_env = _environment(**auth)
        result = subprocess.run(["bash", str(TOOLS / "check-azure-prerequisites.sh"), azure.config.host(target)["subscription_id"]], env=child_env, capture_output=True)
        if result.returncode:
            # The script's own line. Azure's error text, which may follow it, stays withheld.
            missing = re.search(r"^Owner bootstrap required: register (Microsoft\.[A-Za-z]+(?:/[A-Za-z]+)?)\b",
                                result.stderr.decode("utf-8", "replace"), re.M)
            raise context.WorkflowError("prerequisites-failed", missing[1] + " is not registered" if missing else "")
    tags = azure.vm_tags(target) if protocol_tags is None else protocol_tags
    values = dict(variables or {})
    if restore_mode:
        # Host preparation/start ordering is a kit contract; the stack has no restore_mode input.
        if env not in ("production", "restore"):
            raise context.WorkflowError("invalid-request", "restore environment")
    values.update(bootstrap_custom_data=custom_data, bootstrap_render_for_new_vm=render_for_new_vm,
                  protocol_tags=azure.live_tags(tags),
                  allow_disk_destroy=bool(destroy_path), source_repository=selfref.verify()["workflow_repository"])
    plan = _saved_plan(directory, values, env=env, **auth)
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


def _planned_input(data):
    """The custom_data that a plan gives to terraform_data.invariants."""
    (entry,) = [entry for entry in data.get("resource_changes", []) if entry.get("address") == INVARIANTS_ADDRESS]
    unknown = entry["change"].get("after_unknown", {})
    if unknown is True or not isinstance(unknown, dict) or unknown.get("input"):
        raise ValueError()
    value = entry["change"]["after"]["input"]
    if not isinstance(value, str):
        raise ValueError()
    return value


def _speculative_render(working_dir, variables, **auth):
    values = dict(variables or {}, bootstrap_custom_data=None, bootstrap_render_for_new_vm=True, protocol_tags={}, allow_disk_destroy=False,
                  source_repository=selfref.verify()["workflow_repository"])
    plan = _saved_plan(working_dir, values, speculative=True, **auth)
    try:
        return _planned_input(plan.data)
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


def _created_data_disk(data):
    """The name of the empty data disk this plan creates, else None (kept, replaced, copied or absent)."""
    for resource in data.get("resource_changes", []):
        change = resource.get("change", {})
        after = change.get("after") or {}
        if (resource.get("address") == DATA_DISK_ADDRESS and change.get("actions") == ["create"]
                and after.get("create_option") == "Empty" and isinstance(after.get("name"), str)):
            return after["name"]
    return None


def state_resources(state):
    def walk(module):
        yield from module.get("resources", [])
        for child in module.get("child_modules", []):
            yield from walk(child)
    return list(walk(((state or {}).get("values") or {}).get("root_module") or {}))


def stored_custom_data(state, *, vm_required=True):
    """The accepted custom_data bytes in host state (`terraform show -json`), or a refusal; the bytes are never printed.

    The VM itself never holds them: AVM 0.22.1 sends them in its write-only sensitive_body. The host module keeps them in
    terraform_data.invariants (modules/host/variables.tf). The VM keeps AVM's fingerprint of its custom_data (and of a
    password, which this host never has), so the bytes of another VM do not match it and are refused.
    https://github.com/Azure/terraform-azurerm-avm-res-compute-virtualmachine/blob/v0.22.1/locals.linux_vm.tf
    vm_required=False also accepts a state without a VM: a parked target keeps the bytes of its last VM.
    """
    try:
        resources = state_resources(state)
        (value,) = [r["values"]["input"] for r in resources if r.get("address") == INVARIANTS_ADDRESS]
        vms = [r for r in resources if _vm_resource(r)]
        if not isinstance(value, str) or not value or len(vms) > 1 or vm_required and not vms:
            raise ValueError()
        if vms and vms[0]["values"]["replace_triggers_external_values"][0] != hashlib.sha256(("|" + value).encode()).hexdigest():
            raise ValueError()
        return value
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise context.WorkflowError("invalid-state", "host state custom_data unavailable: terraform_data.invariants") from None


def _state_has_vm(directory, vm, **auth):
    tf(directory, "init", "-input=false", **auth)
    addresses = tf(directory, "state", "list", **auth).splitlines()
    if not addresses:
        return False
    state = json.loads(tf(directory, "show", "-json", **auth))
    return any(_vm_resource(resource) and resource.get("address") in addresses
               and str(resource.get("values", {}).get("id", "")).lower() == vm["id"].lower()
               for resource in state_resources(state))


def host_apply(target, *, receipt_custom_data, render_records, holds_mint, override_replace,
               env="production", working_dir=None, variables=None, destroy_path=False, restore_mode=False,
               completed_installation=None, kit_commit=None, identity=None, side="target"):
    from . import receipts
    context.require_host(target)
    stamp = context.stamp()
    pre = azure.vm_show(target)
    directory = Path(working_dir or TOOLS.parent / "terraform/stacks/host")
    auth = dict(target=target, identity=identity or ("plan" if env == "plan" else "restore" if env == "restore" else "deploy"), side=side)
    if pre and not _state_has_vm(directory, pre, **auth):
        raise context.WorkflowError("invalid-state", "orphan-vm", "delete the orphan VM, keep the data disk, re-run")
    tags = pre["tags"] if pre else {}
    source, plan, rendered_digest = "fresh-render", None, None
    common = dict(env=env, apply=True, override_replace=override_replace, destroy_path=destroy_path,
                  restore_mode=restore_mode, working_dir=directory, variables=variables, protocol_tags=tags,
                  identity=auth["identity"], side=side)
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
            candidate = _speculative_render(directory, variables, **auth)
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
        config.refuse_fenced(target, creates=creates)
        tf(directory, "apply", "-input=false", str(plan.path), **auth)
        post = azure.vm_show(target)
        if not post:
            raise context.WorkflowError("invalid-state", "post-apply VM absent")
        complete = completed_installation(target) if completed_installation else None
        if complete is not None and type(complete) is not bool:
            raise context.WorkflowError("invalid-request", "installation lookup must return bool")
        return HostApplyResult(pre["vmId"] if pre else None, creates, True, post["vmId"], rendered_digest,
                               source, accepted, stamp, derived_agent_sha256=derived,
                               installation_complete=complete, kit_commit=kit_commit,
                               created_data_disk=_created_data_disk(plan.data) if creates else None)
    finally:
        if plan is not None:
            plan.close()


def tailnet_plan(*, target, identity, side, working_dir, variables, recipient, age_binary):
    from . import envelope
    auth = dict(target=target, identity=identity, side=side)
    plan = _saved_plan(working_dir, variables, **auth)
    try:
        _guard(plan)
        tf(working_dir, "apply", "-input=false", str(plan.path), **auth)
        # The sensitive value is unknown in a create/rotation plan. Capture state
        # output only in memory and send it directly to age, never diagnostics.
        try:
            output = json.loads(tf(working_dir, "output", "-json", "join_key", **auth))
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
