"""Read-only plans from trusted source HCL and separately validated instance data.

Instance files are never executable inputs. Source layout preserves local modules:
https://developer.hashicorp.com/terraform/language/modules/sources#local-paths
Private saved-plan helpers are necessary because host_plan requires a host job
and tailnet_plan applies. Neither is used here.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.parse

from . import alerts, azure, config, context, cost, gate, ops, selfref, squat, status, terraform

SOURCE_TREE = Path(__file__).resolve().parents[2] / "terraform"
PRICES_ENDPOINT = "https://prices.azure.com/api/retail/prices"
PROTECTED = frozenset("subscription_resource_id subscription_id resource_group_name tenant tenant_id target_tenant_id client_ids target_client_id deallocator_role_id host_deallocator_role_ids vault_subscription_id vault_tenant_id prefix state_account_name backends workflow_refs role_home_target".split())
TRUST_KEYS = frozenset("prefix location vault_subscription_id vault_tenant_id target_tenant_id targets role_home_target target_client_id operator_object_id state_account_name sub_claim_prefix workflow_refs custody pilot_end_date container_retention_fallback backup_writers_enabled host_deallocator_role_ids".split())
TRUST_REQUIRED = TRUST_KEYS - {"target_client_id", "workflow_refs", "custody", "container_retention_fallback", "backup_writers_enabled",
                               "host_deallocator_role_ids"}
ADVISORY = "This failure is advisory: no required status check exists, by design. Logins stay refused until the Owner runs `sf-bootstrap.sh gate-clear`."


def now():
    return datetime.now(timezone.utc)


@contextmanager
def environment(**values):
    old = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def instance_setting(name):
    """P-C publication seam; bootstrap.json is always read at the trusted SHA."""
    try:
        value = config.load("bootstrap.json")[name]
        if name == "backends" and isinstance(value, dict):
            return value
    except (config.ConfigError, KeyError, TypeError):
        pass
    raise context.WorkflowError("instance-setting-missing", name)


# Issue 130: the Tailscale operator user (name@domain, the form policy-lint
# accepts) is its own instance setting. bootstrap.json operator_login is the
# bare GitHub login that bootstrap checks against `gh api user`; never the tailnet's.
TAILNET_OPERATOR = re.compile(r"[^@\s:*]+@[^@\s:*]+")


def tailnet_operator():
    """config/instance.tfvars.json tailnet_operator_login, read at the trusted SHA; missing or malformed fails closed."""
    try:
        value = config.instance()["tailnet_operator_login"]
    except (config.ConfigError, KeyError, TypeError):
        value = None
    if not isinstance(value, str) or not TAILNET_OPERATOR.fullmatch(value):
        raise context.WorkflowError("instance-setting-missing", "tailnet_operator_login")
    return value


def setting(target, key, default=None):
    # Mirror merged ops.py:65-83; instance first, host tfvars next, ConfigError
    # defaults. daily_run_hours also uses ph-power's min(14, value), :990.
    values = config.instance()
    if key in values:
        return values[key]
    try:
        return config.load(f"config/host-{target}.tfvars.json").get(key, default)
    except config.ConfigError:
        return default


def positive(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("positive setting required")
    return value


def trust_variables(values):
    """Pure bootstrap.trust_vars projection; equality tested on bootstrap fixture."""
    return {key: value for key, value in values.items() if key in TRUST_KEYS}


def trust_inputs(values):
    result = trust_variables(values)
    for key in sorted(TRUST_REQUIRED):
        if key not in result or result[key] is None:
            raise context.WorkflowError("instance-setting-missing", "trust." + key)
    return result


def terraform_path():
    # install.install returns a path but the preceding workflow step cannot
    # persist PATH; prefer its documented RUNNER_TEMP destination explicitly.
    directory = str(Path(os.environ["RUNNER_TEMP"]) / "sf-bin")
    os.environ.pop("TF_DATA_DIR", None)
    os.environ.pop("TF_WORKSPACE", None)
    os.environ["PATH"] = directory + os.pathsep + os.environ.get("PATH", "")


@contextmanager
def stack_copy(stack):
    with tempfile.TemporaryDirectory(prefix="sf-readonly-") as directory:
        destination = Path(directory) / "terraform"
        shutil.copytree(SOURCE_TREE, destination, ignore=shutil.ignore_patterns(".terraform", "*.tfstate", "*.tfstate.*"))
        yield destination / "stacks" / stack


def backend_settings(backend_name, target, side):
    """The checked backend for plan.init and deploy._init. A refusal names the file and the setting, never a value."""
    def refuse(detail):
        raise context.WorkflowError("instance-setting-missing", detail) from None

    entry = "backends." + backend_name
    try:
        backend = instance_setting("backends")[backend_name]
    except (KeyError, context.WorkflowError):
        refuse(entry)
    required = ("storage_account_name", "resource_group_name", "subscription_id", "tenant_id", "key")
    if not isinstance(backend, dict) or set(backend) - {*required, "container_name"}:
        refuse(entry + " in bootstrap.json must have only the settings " + ", ".join(required) + " and container_name")
    for key in required:
        if not isinstance(backend.get(key), str) or not backend[key]:
            refuse(f"{entry}.{key} in bootstrap.json")
    if backend.get("container_name", "tfstate") != "tfstate":
        refuse(entry + ".container_name in bootstrap.json must be tfstate")
    try:
        if side == "vault":
            path, names = "config/instance.tfvars.json", ("vault_subscription_id", "vault_tenant_id")
            vault = config.vault_for(target)
            values = vault["vault_subscription_id"], vault["vault_tenant_id"]
        else:
            path, names = "config/targets/" + target + ".json", ("subscription_resource_id", "tenant")
            values = config.host(target)["subscription_id"], config.target(target).get("tenant")
    except config.ConfigError as exc:
        refuse(str(exc))  # config.py writes this text itself: it names the file and the setting, and holds no value
    for key, name, value in zip(("subscription_id", "tenant_id"), names, values):
        ids = []
        for item, where in ((backend[key], f"{entry}.{key} in bootstrap.json"), (value, f"{name} in {path}")):
            try:
                ids.append(config.guid(item))
            except config.ConfigError:
                refuse(where + " must be a GUID")
        if ids[0] != ids[1]:
            refuse(f"{entry}.{key} in bootstrap.json and {name} in {path} are different")
    return backend


def init(directory, backend_name, target, side):
    backend = backend_settings(backend_name, target, side)
    # Session subscription/tenant are forcibly appended by terraform.tf.
    # https://developer.hashicorp.com/terraform/language/backend/azurerm
    try:
        terraform.tf(directory, "init", "-input=false",
                     "-backend-config=storage_account_name=" + backend["storage_account_name"],
                     "-backend-config=resource_group_name=" + backend["resource_group_name"],
                     "-backend-config=container_name=tfstate", "-backend-config=key=" + backend["key"],
                     target=target, identity="plan", side=side)
    except context.WorkflowError as exc:
        if exc.outcome != "terraform-failed":
            raise
        # init writes an empty state when there is none, and the plan identity may only read. It also downloads the providers.
        # https://github.com/hashicorp/terraform/blob/v1.17.2/internal/backend/remote-state/azure/backend_state.go
        raise context.WorkflowError("terraform-failed", "Terraform could not open the state of " + backend_name + ": it is missing, "
                                    "the plan identity cannot read it, or a download failed; run this workflow again once; if it fails "
                                    "again, run the trust command of first-install.md, A8, again with --apply, it creates a missing "
                                    "state, then run this workflow again", exc.guidance) from None


@contextmanager
def tailnet_environment():
    verified = selfref.verify()["workflow_ref"]
    values = config.load("config/tailnet/federation.json")
    matches = [v for v in values.values() if isinstance(v, dict) and v.get("environment") == "plan" and v.get("job_workflow_ref") == verified]
    if len(matches) != 1 or any(not isinstance(matches[0].get(k), str) or not matches[0][k] for k in ("client_id", "audience")):
        raise context.WorkflowError("instance-setting-missing", "tailnet.federation")
    # Provider discovers runtime OIDC itself; no token is passed to Terraform.
    # https://registry.terraform.io/providers/tailscale/tailscale/0.30.0/docs
    with environment(TAILSCALE_OAUTH_CLIENT_ID=matches[0]["client_id"], TAILSCALE_AUDIENCE=matches[0]["audience"]):
        yield


def tailnet_variables(*, baseline=False):
    values = config.instance()
    # The stack variable keeps its name; it is fed the Tailscale login, not the GitHub one.
    result = {"operator_login": tailnet_operator(), "issue_join_key": False}
    for key in ("non_operator_login", "isolation_destinations", "mode", "hardening_applied"):
        if key not in values:
            raise context.WorkflowError("instance-setting-missing", "tailnet." + key)
        result[key] = values[key]
    if (result["mode"] not in ("baseline", "hardening") or type(result["hardening_applied"]) is not bool
            or not isinstance(result["isolation_destinations"], list) or not result["isolation_destinations"]
            or any(not isinstance(v, str) for v in result["isolation_destinations"])
            or result["non_operator_login"] is not None and not isinstance(result["non_operator_login"], str)):
        raise context.WorkflowError("instance-setting-missing", "tailnet.variables")
    if baseline:
        result.update(mode="baseline", hardening_applied=False)
    return result


def redact(text):
    text = re.sub(r"/subscriptions/[^\s`\"<>]+", "<resource-id>", str(text), flags=re.I)
    text = re.sub(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", "<guid>", text, flags=re.I)
    return text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def plan_lines(data):
    return [redact(str(r["address"]) + ": " + ", ".join(r["change"]["actions"])) for r in data["resource_changes"]]


def no_diff(data):
    return (isinstance(data, dict) and isinstance(data.get("resource_changes"), list)
            and not data.get("errored") and not data.get("deferred_changes") and data.get("complete") is not False
            and all(r.get("change", {}).get("actions") == ["no-op"] for r in data["resource_changes"]))


def summary(writer, lines):
    text = redact("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
        stream.write(text + "\n")
    status.update(writer, "all", text)


def gate_report(instance, ref, get):
    """Recompute display evidence; never read an alert or use its old body."""
    try:
        evidence = "positive missing-gate evidence" if gate.gate_missing(instance, get, ref=ref) else "gate present"
    except Exception:
        evidence = "gate evidence unavailable"
    lines = [evidence, ADVISORY]
    try:
        # https://docs.github.com/en/rest/commits/commits#list-commits
        # https://docs.github.com/en/rest/commits/commits#compare-two-commits
        path = f"/repos/{instance}"
        branch = get(path)["default_branch"]
        path = f"/repos/{instance}/git/ref/heads/{urllib.parse.quote(branch, safe='')}"
        head = get(path)["object"]["sha"]
        path = f"/repos/{instance}/commits?" + urllib.parse.urlencode({"sha": head, "path": ".github/CODEOWNERS", "per_page": 1})
        anchor = get(path)[0]["sha"]
        commits = []
        if anchor != head:
            for page in range(1, 4):
                path = f"/repos/{instance}/compare/{anchor}...{head}?per_page=100&page={page}"
                comparison = get(path)
                if comparison["status"] != "ahead" or comparison["merge_base_commit"]["sha"] != anchor:
                    raise ValueError()
                batch = comparison["commits"]
                if not isinstance(batch, list):
                    raise ValueError()
                commits.extend(batch[:250 - len(commits)])
                if comparison["total_commits"] > 250:
                    if page == 3:
                        lines.append("touching commits truncated at 250 commits")
                if len(commits) >= min(250, comparison["total_commits"]):
                    break
                if len(batch) != 100:
                    raise ValueError()
        for commit in commits:
            sha = commit["sha"]
            if not gate.valid_sha(sha):
                raise ValueError()
            path = f"/repos/{instance}/commits/{sha}"
            files = gate.pages(path, get, key="files")
            touched = [name for file in files for name in (file["filename"], file.get("previous_filename", ""))
                       if name == ".github/CODEOWNERS" or re.fullmatch(r"\.github/workflows/ph-[^/]*\.ya?ml", name)]
            if touched:
                lines.append(sha + ": " + ", ".join(sorted(set(touched))))
    except Exception:
        lines.append("touching commit evidence unavailable")
    return "\n".join(lines)


def read_file(sha, path):
    # JSON-decoding raw contents transport cannot return arbitrary file bytes.
    # https://docs.github.com/en/rest/git/trees
    # https://docs.github.com/en/rest/git/blobs
    return gate.read_blob(os.environ["GITHUB_REPOSITORY"], sha, path, gate.rest_get)


def tree_files(sha):
    """Every file path of one commit. A listing that is not proven complete raises."""
    # https://docs.github.com/en/rest/git/trees
    tree = context.github(f"{context.repo_path()}/git/trees/{sha}?recursive=1")
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise context.WorkflowError("invalid-state", "tree unavailable")
    return {entry["path"] for entry in tree["tree"]}


def never_on_main(sha, path):
    """True only when no commit up to sha touched path, a file or a folder: removing it later leaves its commits."""
    # https://docs.github.com/en/rest/commits/commits#list-commits
    query = urllib.parse.urlencode({"sha": sha, "path": path, "per_page": 1})
    return context.github(f"{context.repo_path()}/commits?{query}") == []


def before_bootstrap(base):
    """True only for the base of the very first bootstrap pull request, which has no gate that could be missing.

    A missing CODEOWNERS file alone proves nothing: removing it is what an
    attacker would do. So main must hold no workflow, no configuration and no
    bootstrap.json either, and the clearance variable, which bootstrap writes
    after that first merge, must not exist. Then no workflow can start from main
    and nothing is installed that a login could reach.
    """
    try:
        return (not context.gate_clearance_text()
                and not any(path == "bootstrap.json" or path.startswith((".github/", "config/")) for path in tree_files(base)))
    except Exception:
        return False


def active_targets(sha):
    """The active targets at sha, the trusted commit, or None while main has never named one (first-install.md, before A12 is merged).

    Target files without a targets mapping, or an earlier commit that had some, are no new instance and still refuse.
    """
    try:
        return config.active_targets()
    except config.ConfigError:
        files = tree_files(sha)
        if (any(path.startswith("config/targets/") for path in files)
                or "config/instance.tfvars.json" in files and "targets" in config.instance()
                or not never_on_main(sha, "config/targets")):
            raise
        return None


def classify(base):
    if os.environ["GITHUB_EVENT_NAME"] != "pull_request":
        return None, [], False, True
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    pr = event["pull_request"]
    head = pr["head"]["sha"]
    if not gate.valid_sha(head):
        raise context.WorkflowError("untrusted-context", "head SHA")
    try:
        path = f"{context.repo_path()}/compare/{base}...{head}"
        files = context.github(path)["files"]
        if (not isinstance(files, list) or len(files) >= 300
                or any(not isinstance(f, dict) or not isinstance(f.get("filename"), str) or not isinstance(f.get("status"), str) for f in files)):
            raise ValueError()
        names = {name for f in files for name in (f["filename"], f.get("previous_filename", "")) if name}
        baseline = (pr["head"]["ref"] == "sf/tailnet-import" and pr["head"].get("repo", {}).get("full_name") == os.environ["GITHUB_REPOSITORY"]
                    and bool(names) and names <= {"config/tailnet/policy.hujson", "config/tailnet/import.json"})
        touches = any(n.startswith(".github/") or n in ("CODEOWNERS", "docs/CODEOWNERS") for n in names)
        return head, files, baseline, touches
    except Exception:
        return head, [], False, True


def _protected_changes(base, head):
    """Include protected descendants when a container is added or removed."""
    if isinstance(base, (dict, list)) and isinstance(head, (dict, list)) and type(base) is not type(head):
        return _protected_changes(base, None) or _protected_changes(None, head)
    missing = object()
    if isinstance(base, dict) or isinstance(head, dict):
        old_map = base if isinstance(base, dict) else {}
        new_map = head if isinstance(head, dict) else {}
        for key in old_map.keys() | new_map.keys():
            old, new = old_map.get(key, missing), new_map.get(key, missing)
            if key in PROTECTED and old != new or _protected_changes(old, new):
                return True
    elif isinstance(base, list) or isinstance(head, list):
        old_items = base if isinstance(base, list) else []
        new_items = head if isinstance(head, list) else []
        for index in range(max(len(old_items), len(new_items))):
            old = old_items[index] if index < len(old_items) else missing
            new = new_items[index] if index < len(new_items) else missing
            if _protected_changes(old, new):
                return True
    return False


def _trusted_values(base, head):
    """Equal protected fields still enter variables from the trusted base."""
    if isinstance(base, dict) and isinstance(head, dict):
        return {key: base[key] if key in PROTECTED else _trusted_values(base.get(key), value)
                for key, value in head.items()}
    if isinstance(base, list) and isinstance(head, list):
        return [_trusted_values(base[index] if index < len(base) else None, value)
                for index, value in enumerate(head)]
    return head


def head_inputs(base, head, targets):
    paths = ["config/instance.tfvars.json", "bootstrap.json"]
    paths += [f"config/targets/{t}.json" for t in targets] + [f"config/host-{t}.tfvars.json" for t in targets]
    result = {}
    if head:
        inventories = []
        for sha in (base, head):
            path = f"{context.repo_path()}/git/trees/{sha}?recursive=1"
            tree = context.github(path)
            if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
                raise context.WorkflowError("invalid-state", "configuration tree unavailable")
            inventories.append({e["path"] for e in tree["tree"] if re.fullmatch(r"config/(targets/[^/]+\.json|host-[^/]+\.tfvars\.json)", e["path"])})
        # A pull request may add the missing host file of an active target: that repairs the base.
        if inventories[0] != inventories[1] - ({f"config/host-{t}.tfvars.json" for t in targets} - inventories[0]):
            raise context.WorkflowError("untrusted-context", "target file set changed")
        paths = sorted(set(paths) | inventories[1])
    for path in paths:
        try:
            old = json.loads(read_file(base, path))
        except Exception:
            if path == "bootstrap.json":
                # P-C absence affects only stacks needing bootstrap settings.
                old = {}
            else:
                old = None
        if not isinstance(old, dict):
            if not path.startswith("config/host-"):
                raise context.WorkflowError("instance-setting-missing", path)
            # P-C: a missing or malformed base host file affects that stack alone.
            # Its protected values have no trusted source, so the host is not planned.
            old = None
            if not head or path not in inventories[1]:
                result[path] = None
                continue
        try:
            new = json.loads(read_file(head, path)) if head else old
        except Exception:
            if path == "bootstrap.json" and not old:
                new = {}
            else:
                raise context.WorkflowError("instance-setting-missing", path) from None
        if not isinstance(new, dict) or old is not None and _protected_changes(old, new):
            raise context.WorkflowError("untrusted-context", "credential configuration changed: " + path)
        result[path] = None if old is None else _trusted_values(old, new)
    return result


def vm_listing(target):
    """Hostless read, restricted to trusted target RG; never call azure.az('vm')."""
    host = config.host(target)
    env = dict(os.environ, AZURE_CONFIG_DIR=azure._login_entry(target, "plan", "target")["directory"])
    # https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/list
    result = subprocess.run(["az", "vm", "list", "--subscription", host["subscription_id"], "--resource-group", host["resource_group_name"],
                             "--output", "json", "--only-show-errors"], env=env, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise context.WorkflowError("azure-error", "VM list unavailable")
    try:
        values = json.loads(result.stdout)
        if not isinstance(values, list) or len(values) > 1:
            raise ValueError()
        if not values:
            return None
        value = values[0]
        props = value.get("properties", value)
        config.guid(props["vmId"])
        instant = datetime.fromisoformat(props["timeCreated"].replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError()
        prefix = f'/subscriptions/{host["subscription_id"]}/resourceGroups/{host["resource_group_name"]}/providers/Microsoft.Compute/virtualMachines/'
        resource, tags = value["id"], value["tags"]
        if (not isinstance(resource, str) or not resource.lower().startswith(prefix.lower())
                or not re.fullmatch(r"[A-Za-z0-9_.-]+", resource[len(prefix):]) or not isinstance(tags, dict)
                or any(not isinstance(k, str) or not isinstance(v, str) for k, v in tags.items())):
            raise ValueError()
        return {"tags": azure.live_tags(tags), **azure.live_size(props)}
    except (KeyError, TypeError, ValueError, AttributeError):
        raise context.WorkflowError("invalid-state", "missing or malformed VM fields") from None


def login(target, side):
    with environment(SF_TARGET=target):
        azure.login("plan", side)


def saved(directory, variables, target, side):
    return terraform._saved_plan(directory, variables, target=target, identity="plan", side=side, env="plan")


def hourly_price(size, location, currency="USD"):
    """The Linux retail price of a size per hour. Raises when there is none."""
    if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_]+", v) for v in (size, location, currency)):
        raise ValueError()
    filter_text = f"serviceName eq 'Virtual Machines' and armRegionName eq '{location}' and armSkuName eq '{size}' and priceType eq 'Consumption'"
    # https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices
    prices = cost.retail_prices(filter_text, endpoint=PRICES_ENDPOINT, currency=currency)
    rates = [positive(p["retailPrice"]) for p in prices if p.get("unitOfMeasure") == "1 Hour" and p.get("currencyCode") == currency and "Windows" not in p.get("productName", "") and not any(x in p.get("meterName", "") for x in ("Spot", "Low Priority"))]
    if not rates:
        raise ValueError()
    return min(rates)


HOST_CAP = 35  # the default of pilot_monthly_cap in stacks/host/variables.tf


def azure_budget(host):
    """The amount of the Azure budget of the host, as modules/guardrails/main.tf (rg_budget) sets it from the host file."""
    cap, headroom = ops.number(host.get("pilot_monthly_cap", HOST_CAP)), ops.number(host["headroom"])
    return max(5, math.floor(cap if host.get("override_cost", False) else min(cap, headroom)))


def limits_passed(monthly, credit, budget):
    """The limits that a server passes which costs monthly in 30 days."""
    # A month of 31 days, and the four days that ph-cost-guard counts ahead (ops.thresholds).
    return [text for limit, text in ((.8 * budget, "80 % of the budget of the host"),
                                     (.85 * credit, "85 % of monthly_credit")) if monthly * 35 / 30 > limit]


def size_costs(target, sizes, location, *, always_on, host, read=None):
    """What two VM sizes cost, beside the budget of the host and monthly_credit. sizes: (label, size) of the old and the new one.

    Two limits stop the host: the Azure budget, which follows the host file (host) alone, and ph-cost-guard, which reads the
    instance file first (ops.setting). When they differ, the lower one is shown.
    Nothing here fails a run: a price or a setting that cannot be read is a line. read is as in ops.cost_settings.
    """
    lines, monthly = [], None
    try:
        hours = 24 if always_on else min(14, positive((read or ops.setting)(target, "daily_run_hours", default=14)))
    except (ValueError, config.ConfigError):
        hours = 14
    for label, size in sizes:
        monthly = None
        try:
            price = hourly_price(size, location)
            monthly = price * hours * 30
            lines.append(f"{target}: {label} {size}: USD {price:.4f} an hour, USD {monthly:.2f} for 30 days with {hours:g} hours a day")
        except Exception:
            lines.append(f"{target}: {label} {size}: price unavailable")
    try:
        _, _, credit, budget = ops.cost_settings(target, now(), read)
        credit, budget = min(credit, ops.number(host["monthly_credit"])), min(budget, azure_budget(host))
    except Exception:
        return lines + [target + ": budget and monthly_credit unavailable: check the cost settings"]
    lines.append(f"{target}: budget of the host {budget:.2f}, monthly_credit {credit:.2f}, both in the billing currency of the subscription. "
                 "The prices above are in USD, for the server without its disks: if your currency is not USD, convert them first")
    limits = [] if monthly is None else limits_passed(monthly, credit, budget)
    if limits:
        lines.append(f"{target}: WARNING: {sizes[-1][1]} costs more than " + " and more than ".join(limits)
                     + " in 35 days, also without the disks. ph-cost-guard stops the host about four days before a limit: raise the limits first "
                     "(docs/operator/cost.md), or use a smaller size")
    return lines


def costs(target, values, *, always_on=False):
    lines = []
    try:
        size, location = values["vm_size"], values["location"]
        hours = 24 if always_on else min(14, positive(setting(target, "daily_run_hours", 14)))
        lines.append(f"{target}: Retail Prices estimate USD {hourly_price(size, location) * hours * 30:.2f}/30 days" + (", always_on: 24 hours a day" if always_on else ""))
    except Exception:
        lines.append(target + ": Retail Prices estimate unavailable: vm_size/location/prices")
    missing = [key for key in ("billing_period_start_day", "monthly_credit", "pilot_monthly_cap", "headroom") if setting(target, key) is None]
    day = setting(target, "billing_period_start_day")
    if day is not None and (type(day) is not int or not 1 <= day <= 28):
        missing.append("billing_period_start_day")
    for key in ("monthly_credit", "pilot_monthly_cap", "headroom"):
        try:
            positive(setting(target, key))
        except ValueError:
            if key not in missing:
                missing.append(key)
    if missing:
        return lines + [target + ": headroom/projected spending-limit date unavailable: " + key for key in missing]
    try:
        current = now()
        start = current.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
        if start > current:
            start = (start.replace(day=1) - timedelta(days=1)).replace(day=day)
        body = {"type": "ActualCost", "timeframe": "Custom", "timePeriod": {"from": start.isoformat(), "to": current.isoformat()},
                "dataset": {"granularity": "None", "aggregation": {"totalCost": {"name": "PreTaxCost", "function": "Sum"}}}}
        # https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage
        credit = positive(setting(target, "monthly_credit"))
        projected = ops.forecast(target, start, (start.replace(day=28) + timedelta(days=4)).replace(day=day), credit)
        spent = ops.amount(cost.query(target, body))  # 0 while the period has no cost yet: Azure then returns no row
        lines.append(f"{target}: headroom {cost.headroom(credit, projected):.2f}")
        rate = spent / max(1, (current - start).total_seconds() / 86400)
        lines.append(target + ": projected spending-limit date " + ((start + timedelta(days=credit / rate)).date().isoformat() if rate > 0 else "unavailable: daily run rate"))
    except cost.CostAuthz:
        lines.append(target + ": headroom/projected spending-limit date unavailable: cost-authz")
    except ops.NoForecast as exc:
        lines.append(target + ": headroom/projected spending-limit date unavailable: " + str(exc))
    except Exception:
        lines.append(target + ": headroom/projected spending-limit date unavailable: cost read")
    return lines


def release_lines(base, head, files, inputs, targets):
    from . import callers
    lines = []
    if not head:
        return lines
    for file in files:
        path = file["filename"]
        if not re.fullmatch(r"\.github/workflows/ph-[^/]+\.ya?ml", path) or file["status"] == "removed":
            continue
        try:
            old, new = read_file(base, path).decode("ascii").splitlines(), read_file(head, path).decode("ascii").splitlines()
            old_refs = [squat.USES.fullmatch(line) for line in old]
            old_refs = [m for m in old_refs if m]
            new_refs = [squat.USES.fullmatch(line) for line in new]
            new_refs = [m for m in new_refs if m]
            for left, right in zip(old_refs, new_refs):
                if left[0] != right[0]:
                    lines.append(f"release notes: {left[5]} -> {right[5]} https://github.com/{callers.SOURCE}/releases/tag/{right[5]}")
        except Exception:
            lines.append("release notes unavailable: " + path)
    lines.extend("no base values: " + path + " is missing or malformed on the base; the host is not planned"
                 for path, value in sorted(inputs.items()) if value is None)
    for target in targets:
        path = f"config/host-{target}.tfvars.json"
        if inputs[path] is None:
            continue
        old = json.loads(read_file(base, path))
        if old.get("apps") != inputs[path].get("apps"):
            lines.append(target + ": apps " + json.dumps(inputs[path].get("apps"), sort_keys=True))
    return lines


def main():
    base = context.trusted_config_sha()  # Must precede alerts, OIDC and Terraform.
    head, files, baseline, touches = classify(base)
    lines, failures = [], []
    if head and not files:
        failures.append("changed files unavailable or empty")
        lines.append("changed files unavailable or empty: workflow integrity unproven")
    instance = os.environ["GITHUB_REPOSITORY"]
    def failure(label, exc):
        failures.append(label)
        # config.py writes the text of a ConfigError itself. It says which setting to correct.
        reason = str(exc) if isinstance(exc, (context.WorkflowError, config.ConfigError)) else "evidence unavailable"
        lines.append(label + ": " + reason)
    if touches and gate.window_open(instance, gate.rest_get, ref=gate.trusted_base_sha()):
        if head and before_bootstrap(base):
            lines.append("merge gate not checked: main has no workflow and no CODEOWNERS yet, and this pull request adds the first ones")
        else:
            body = gate_report(instance, base, gate.rest_get)
            alerts.open_or_update("merge-gate-missing", "all", "gate", "Merge gate missing", body)
            lines.append(body)
            if head:
                failures.append("merge-gate-missing")
    if head and touches:
        for file in files:
            path = file["filename"]
            if not path.startswith(".github/workflows/"):
                continue
            if file["status"] == "removed":
                lines.append("removed workflow: " + path)
                continue
            try:
                data = read_file(head, path)
            except Exception:
                data = None
            try:
                default = read_file(base, path)
            except Exception:
                default = None
            # The self-verify step of this job checked these fields against the OIDC claims.
            job = json.loads(os.environ["SF_JOB_CONTEXT"])
            if not (squat.accepted(path, data, default, gate.rest_get) or squat.staged(path, data, default, job, gate.rest_get)):
                key = "pr-" + str(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["number"]) + "-" + hashlib.sha256(path.encode()).hexdigest()[:16]
                text = path + ": unaccepted workflow shape or source binding; " + squat.diagnostics(data)
                alerts.open_or_update("group-squat-suspect", "all", key, "Workflow shape suspect", text)
                failures.append("group-squat-suspect")
                lines.append(text)
    targets = active_targets(base)
    if targets is None:
        lines.append("nothing planned: main names no target yet (normal until step A12 of first-install.md is merged)")
        summary("ph-plan.yml", lines)
        if failures:
            raise context.WorkflowError("plan-refused", ", ".join(failures))
        return
    home = config.instance().get("role_home_target") or (targets[0] if targets else None)
    sessions = set()
    for target, side in [(t, "target") for t in targets] + ([(home, "vault")] if home else []):
        try:
            login(target, side)
            sessions.add((target, side))
        except Exception as exc:
            failure("login " + target + " " + side, exc)
    try:
        inputs = head_inputs(base, head, targets)
        lines.extend(release_lines(base, head, files, inputs, targets))
        if "always_on" in inputs["config/instance.tfvars.json"]:
            lines.append(config.ALWAYS_ON_IGNORED)
        for target in targets:
            values = inputs[f"config/host-{target}.tfvars.json"]
            if isinstance(values, dict) and type(values.get("always_on", False)) is not bool:
                lines.append(target + ": always_on has no effect: write true without quotes; the daily stop stays")
            if isinstance(values, dict) and type(values.get("budget_webhook", True)) is not bool:
                lines.append(target + ": budget_webhook has no effect: write false without quotes; the webhook stays")
            elif isinstance(values, dict) and values.get("budget_webhook") is False:
                lines.append(target + ": " + config.WEBHOOK_OFF)
                if "alert_application" in json.loads(read_file(base, f"config/host-{target}.tfvars.json")).keys() - values.keys():
                    lines.append(target + ": alert_application is removed: v0.11.0 and older need it for a rollback; put the line back")
    except Exception as exc:
        failure("head configuration refused", exc)
        summary("ph-plan.yml", lines)
        raise context.WorkflowError("plan-refused", "head configuration") from None
    terraform_path()
    policy = None
    try:
        policy = read_file(head or base, "config/tailnet/policy.hujson").decode("ascii")
    except Exception:
        # Only a tree proving absence permits the not-imported fallback.
        path = f"{context.repo_path()}/git/trees/{head or base}?recursive=1"
        tree = context.github(path)
        if tree.get("truncated") is not False or any(e.get("path") == "config/tailnet/policy.hujson" for e in tree.get("tree", [])):
            failure("tailnet policy unavailable", context.WorkflowError("invalid-state", "policy unreadable"))
            summary("ph-plan.yml", lines)
            raise context.WorkflowError("plan-refused", "policy unreadable") from None
        lines.append("tailnet not imported yet: run ph-tailnet-import")
    with tempfile.TemporaryDirectory(prefix="sf-policy-") as temp:
        policy_path = Path(temp) / "policy.hujson"
        if policy is not None:
            policy_path.write_text(policy, encoding="ascii")
            if not baseline:
                try:
                    operator = tailnet_operator()
                except context.WorkflowError as exc:
                    # P-C outranks stack ordering: without this input, tailnet
                    # cannot lint or plan, but independent stacks still run.
                    failure("tailnet inputs", exc)
                    policy = None
                else:
                    try:
                        lines.append(terraform.policy_lint("enforcing", policy=policy_path, operator=operator))
                    except Exception as exc:
                        failure("policy-lint", exc)
                        summary("ph-plan.yml", lines)
                        raise context.WorkflowError("plan-refused", "policy-lint") from None
        if policy is not None:
            try:
                from . import tailnet
                if (home, "vault") not in sessions:
                    raise context.WorkflowError("login-failed", "tailnet")
                manifest = json.loads(read_file(head or base, "config/tailnet/import.json"))
                imports = tailnet.render_imports(manifest)
                variables = tailnet_variables(baseline=baseline)
                variables.update(policy=policy, settings=manifest["settings"], magic_dns=manifest["magic_dns"])
                with tailnet_environment(), stack_copy("tailnet") as directory:
                    (directory / "imports.tf").write_text(imports, encoding="ascii")
                    init(directory, "tailnet", home, "vault")
                    result = saved(directory, variables, home, "vault")
                    try:
                        lines.append("tailnet")
                        lines.extend(plan_lines(result.data))
                        terraform._guard(result)
                        if baseline:
                            if not no_diff(result.data):
                                raise context.WorkflowError("plan-refused", "baseline has a diff")
                            live = tailnet.live_read(target=home)
                            lines.append(tailnet.lint(policy, result.data, live.policy, tailnet_operator()))
                    finally:
                        result.close()
            except Exception as exc:
                failure("tailnet", exc)
        sizes = {}
        for target in targets:
            try:
                if config.target(target).get("tenant") != config.vault_for(target)["vault_tenant_id"]:
                    raise context.WorkflowError("instance-setting-missing", f"host plan unavailable: tenant in config/targets/{target}.json and "
                                                "vault_tenant_id in config/instance.tfvars.json must be the same (no cross-tenant state read)")
                if (target, "target") not in sessions:
                    raise context.WorkflowError("login-failed", "host")
                if not isinstance(inputs[f"config/host-{target}.tfvars.json"], dict):
                    raise context.WorkflowError("instance-setting-missing", f"config/host-{target}.tfvars.json")
                values = config.host_variables(inputs[f"config/host-{target}.tfvars.json"], target, inputs["config/instance.tfvars.json"],
                                               inputs[f"config/targets/{target}.json"])
                problem = config.always_on_refusal(values, target)
                if problem is not None:
                    raise context.WorkflowError("instance-setting-missing", problem)
                vm = vm_listing(target)
                tags = None if vm is None else vm["tags"]
                live = (vm or {}).get("vm_size")
                size, reason = config.wanted_size(values, live)
                sizes[target] = (live, size, reason)
                values = config.sized_variables(values, vm)
                with stack_copy("host") as directory:
                    init(directory, "host-" + target, target, "target")
                    # The plan identity reads the state, not the receipts. Without proven bytes, the host is not planned.
                    # https://developer.hashicorp.com/terraform/cli/commands/show
                    raw = None if tags is None else terraform.stored_custom_data(json.loads(terraform.tf(directory, "show", "-json", target=target, identity="plan", side="target")))
                    variables = dict(values, protocol_tags=tags or {}, bootstrap_custom_data=raw,
                                     bootstrap_render_for_new_vm=tags is None, allow_disk_destroy=False,
                                     source_repository=selfref.verify()["workflow_repository"])
                    result = saved(directory, variables, target, "target")
                    try:
                        lines.append("host " + target)
                        lines.extend(plan_lines(result.data))
                        terraform._guard(result)
                    finally:
                        result.close()
            except Exception as exc:
                failure("host " + target, exc)
        try:
            variables = trust_inputs(inputs["config/instance.tfvars.json"])
            if (home, "vault") not in sessions:
                raise context.WorkflowError("login-failed", "trust")
            with stack_copy("trust") as directory:
                init(directory, "trust", home, "vault")
                result = saved(directory, variables, home, "vault")
                try:
                    lines.append("trust")
                    lines.extend(plan_lines(result.data))
                    changed = [r["address"] for r in result.data["resource_changes"] if r["change"]["actions"] != ["no-op"]]
                    guard_error = None
                    try:
                        terraform._guard(result)
                    except context.WorkflowError as exc:
                        guard_error = exc
                    if os.environ["GITHUB_EVENT_NAME"] == "schedule":
                        if changed:
                            alerts.open_or_update("trust-drift", "all", "trust", "Trust drift", redact(
                                "If a pull request that changes `config/instance.tfvars.json` is open after a trust run, merge it first. "
                                "Otherwise run `sf-bootstrap.sh trust --apply`. The next daily run without a change closes this issue.\n"
                                + "\n".join(changed)))
                        elif guard_error is None:
                            alerts.resolve("trust-drift", "all", "trust")
                    if guard_error is not None:
                        raise guard_error
                finally:
                    result.close()
        except Exception as exc:
            failure("trust", exc)
    for target in targets:
        values = inputs[f"config/host-{target}.tfvars.json"]
        always_on = config.always_on_value(values, target, inputs["config/instance.tfvars.json"], inputs[f"config/targets/{target}.json"])
        live, size, reason = sizes.get(target, (None, None, ""))
        if reason:
            def read(_, key, *, default=None):
                """ops.setting on the values of this plan, which may be those of a pull request."""
                return inputs["config/instance.tfvars.json"].get(key, values.get(key, default))
            old = ("configured size", config.base_size(values)) if live.lower() == size.lower() else ("size now", live)
            lines.append(target + ": " + reason)
            lines.extend(size_costs(target, [old, ("planned size", size)], values.get("location"), always_on=always_on, host=values, read=read))
            values = config.sized_variables(values, {"vm_size": live})
        lines.extend(costs(target, values, always_on=always_on))
    summary("ph-plan.yml", lines)
    if failures:
        raise context.WorkflowError("plan-refused", ", ".join(failures))
