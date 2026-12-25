"""Import live tailnet values with two read-only plans; publish files in summary.

The reviewed import block IDs and provider runtime federation are documented at:
https://registry.terraform.io/providers/tailscale/tailscale/0.30.0/docs
https://developer.hashicorp.com/terraform/language/import
No state-changing CLI import command or join-key issuance is used.
"""

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile

from . import config, context, plan, push, status, terraform

IMPORTS = {"module.tailnet.tailscale_acl.this": "acl",
           "module.tailnet.tailscale_tailnet_settings.this": "tailnet_settings",
           "module.tailnet.tailscale_dns_preferences.this": "dns_preferences"}
SETTINGS = {
    "acls_externally_managed_on": bool, "acls_external_link": str,
    "devices_approval_on": bool, "devices_auto_updates_on": bool,
    "devices_key_duration_days": float, "users_approval_on": bool,
    "users_role_allowed_to_join_external_tailnet": str,
    "posture_identity_collection_on": bool, "https_enabled": bool,
    "network_flow_logging_on": bool, "route_selection": str,
}
SCOPES = "run sf-bootstrap.sh tailscale again (first-install.md, A10), it replaces an identity that has other scopes"
FILES = frozenset({"config/tailnet/policy.hujson", "config/tailnet/import.json"})


@dataclass
class Baseline:
    policy: str
    manifest: dict
    data: dict


def render_imports(manifest):
    """Closed manifest grammar; nothing from it can inject HCL."""
    try:
        if (not isinstance(manifest, dict) or set(manifest) != {"version", "imports", "settings", "magic_dns"}
                or type(manifest["version"]) is not int or manifest["version"] != 1
                or manifest["imports"] != IMPORTS or type(manifest["magic_dns"]) is not bool
                or not isinstance(manifest["settings"], dict) or set(manifest["settings"]) != set(SETTINGS)
                or not json.dumps(manifest, ensure_ascii=False).isascii()):
            raise ValueError()
        for key, kind in SETTINGS.items():
            value = manifest["settings"][key]
            # Optional object attributes may be known null, but never absent.
            if value is None:
                continue
            if kind is float:
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError()
            elif type(value) is not kind:
                raise ValueError()
        return "".join('import {\n  to = ' + address + '\n  id = "' + identity + '"\n}\n' for address, identity in IMPORTS.items())
    except (KeyError, TypeError, ValueError):
        raise context.WorkflowError("invalid-request", "tailnet import manifest") from None


def placeholder():
    return {"version": 1, "imports": dict(IMPORTS), "settings": {k: None for k in SETTINGS}, "magic_dns": True}


def _before(data, address):
    matches = [r for r in data["resource_changes"] if r.get("address") == address]
    if len(matches) != 1:
        raise context.WorkflowError("invalid-state", "missing imported live resource")
    change = matches[0]["change"]
    value = change.get("before")
    if not isinstance(value, dict) or change.get("before_unknown"):
        raise context.WorkflowError("invalid-state", "unknown imported live resource")
    return value


def _complete(settings):
    """Refuse values that only a token without the scope of a setting can give: the provider reads a left-out setting as "", 0 or false."""
    # https://tailscale.com/api#tag/tailnetsettings/GET/tailnet/{tailnet}/settings
    missing = [key for key in ("users_role_allowed_to_join_external_tailnet", "route_selection", "devices_key_duration_days") if not settings[key]]
    if missing:
        raise context.WorkflowError("refused", "Tailscale left out tailnet settings (" + ", ".join(missing) +
                                    "): the plan identity needs feature_settings:read; " + SCOPES)
    if settings["https_enabled"] is not True:
        raise context.WorkflowError("refused", "HTTPS certificates read as off: turn them on in the Tailscale admin console, page DNS; "
                                    "if they are on, the plan identity needs networking_settings:read; " + SCOPES)


def lint(policy, data, live_policy, operator):
    # The merged helper expects filenames, not the JSON/text values themselves.
    with tempfile.TemporaryDirectory(prefix="sf-baseline-lint-") as directory:
        root = Path(directory)
        policy_path, data_path, live_path = (root / name for name in ("policy.hujson", "plan.json", "live.hujson"))
        policy_path.write_text(policy, encoding="ascii")
        data_path.write_text(json.dumps(data), encoding="ascii")
        live_path.write_text(live_policy, encoding="ascii")
        return terraform.policy_lint("report-only", policy=policy_path, operator=operator, baseline_plan=data_path, live_policy=live_path)


def live_read(*, target=None):
    """Read change.before, then prove the exact live baseline has no resource diff."""
    if target is None:
        targets = config.active_targets()
        target = config.instance().get("role_home_target") or (targets[0] if targets else None)
    if not target:
        raise context.WorkflowError("instance-setting-missing", "role_home_target")
    plan.terraform_path()
    manifest = placeholder()
    variables = plan.tailnet_variables(baseline=True)
    variables.update(policy="{}\n", settings=manifest["settings"], magic_dns=True)
    with plan.tailnet_environment():
        for pass_number in (1, 2):
            with plan.stack_copy("tailnet") as directory:
                (directory / "imports.tf").write_text(render_imports(manifest), encoding="ascii")
                plan.init(directory, "tailnet", target, "vault")
                try:
                    result = plan.saved(directory, variables, target, "vault")
                except context.WorkflowError as exc:
                    if exc.outcome != "terraform-failed":
                        raise
                    raise context.WorkflowError("terraform-failed", "Terraform could not read the tailnet or its state; "
                                                "if a Tailscale scope is missing, " + SCOPES, exc.guidance) from None
                try:
                    terraform._guard(result)
                    if pass_number == 1:
                        acl = _before(result.data, "module.tailnet.tailscale_acl.this")
                        settings = _before(result.data, "module.tailnet.tailscale_tailnet_settings.this")
                        dns = _before(result.data, "module.tailnet.tailscale_dns_preferences.this")
                        policy = acl["acl"]
                        if not isinstance(policy, str):
                            raise context.WorkflowError("invalid-state", "unknown live policy")
                        if not policy.isascii():
                            number = next(n for n, line in enumerate(policy.split("\n"), 1) if not line.isascii())
                            raise context.WorkflowError("refused", f"the live policy is not ASCII, first in line {number}: replace such characters "
                                                        "in the Tailscale admin console, page Access controls, then run this workflow again")
                        manifest["settings"] = {k: settings[k] for k in SETTINGS}
                        manifest["magic_dns"] = dns["magic_dns"]
                        render_imports(manifest)
                        _complete(manifest["settings"])
                        variables.update(policy=policy, settings=manifest["settings"], magic_dns=manifest["magic_dns"])
                    else:
                        if not plan.no_diff(result.data) or not all(any(r.get("address") == address for r in result.data["resource_changes"]) for address in IMPORTS):
                            raise context.WorkflowError("plan-refused", "live values could not be reproduced without a diff")
                        return Baseline(policy, manifest, result.data)
                finally:
                    result.close()
    raise context.WorkflowError("invalid-state", "baseline unavailable")


def push_files(files, *, refresh):
    """Library-only P-D seam; no workflow invokes it until a channel is registered."""
    if not isinstance(files, dict) or set(files) != FILES:
        raise context.WorkflowError("invalid-request", "exactly the two tailnet baseline files required")
    push.push_branch("sf/tailnet-import", files, refresh=refresh)


def main():
    context.trusted_config_sha()  # Event validation before login or notification.
    lines = []
    try:
        targets = config.active_targets()
        home = config.instance().get("role_home_target") or (targets[0] if targets else None)
        if not home:
            raise context.WorkflowError("instance-setting-missing", "role_home_target")
        plan.login(home, "vault")
        baseline = live_read(target=home)
        lines.extend(plan.plan_lines(baseline.data))
        # The two policy arguments are the same text on purpose: the import publishes
        # the live policy itself. The lint still checks the plan against it, and
        # ph-plan compares the committed file with a new live read.
        lines.append(lint(baseline.policy, baseline.data, baseline.policy, plan.tailnet_operator()))
        files = {"config/tailnet/policy.hujson": baseline.policy,
                 "config/tailnet/import.json": json.dumps(baseline.manifest, indent=2, sort_keys=True) + "\n"}
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="ascii") as stream:
            stream.write("Create branch sf/tailnet-import with exactly these two files (ph-plan re-verifies them against the live tailnet)\n\n")
            for path, value in sorted(files.items()):
                # Longer fences cannot be closed by untrusted live policy bytes.
                closers = [re.fullmatch(r" {0,3}(`{3,})[ \t]*", part) for part in value.splitlines()]
                fence = "`" * max(3, max((len(match[1]) for match in closers if match), default=0) + 1)
                stream.write(path + " SHA-256 " + hashlib.sha256(value.encode("ascii")).hexdigest() + "\n\n" + fence + "\n" + value + ("" if value.endswith("\n") else "\n") + fence + "\n\n")
        plan.summary("ph-tailnet-import.yml", lines)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, context.WorkflowError) else "live baseline unavailable"
        plan.summary("ph-tailnet-import.yml", lines + [reason])
        raise context.WorkflowError("tailnet-import-refused", "baseline unavailable") from None
