"""Static reusable/caller policy. This check may use PyYAML; the runtime may not."""

import ast
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shlex

import yaml

TOOLS = Path(__file__).resolve().parent
CLI = "python3 -I sf/hosting/paperclip-hermes/tools/sf-workflow.py "
HOST_GROUP = {"group": "sf-host-${{ needs.resolve.outputs.target }}", "cancel-in-progress": "false", "queue": "max"}
MONITOR_GROUP = {"group": "sf-host-monitor", "cancel-in-progress": "false"}
GATE_CLEARANCE = "${{ vars.SF_MERGE_GATE_CLEARANCE }}"
COST_DISPATCH_IF = "${{ !inputs.probe_only && needs.host.outputs.park == 'true' }}"
COST_PARK_OUTPUT = {"park": "${{ steps.cost.outputs.park }}"}
GATE_IFS = {"gate": "needs.classify.outputs.kind == 'instance'"}
HOOKS = {}
FORBIDDEN_PR = re.compile(r"gh\s+pr\s+create|(?:POST|post)[^\n]*/pulls|createPullRequest|create-pull-request")


def _opens_pr(text):
    if FORBIDDEN_PR.search(text):
        return True
    tree = ast.parse(text)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    scope_types = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

    # Map each body statement to its scope once, so scope() stays linear overall.
    body_owner = {}
    for node in ast.walk(tree):
        if isinstance(node, scope_types):
            for child in ([node.body] if isinstance(node, ast.Lambda) else node.body):
                body_owner[child] = node
    scopes = {}

    def scope(start):
        if start not in scopes:
            node, child = start, None
            while True:
                if isinstance(node, scope_types):
                    # Defaults, decorators and annotations execute in the outer scope.
                    if child is None or isinstance(node, ast.Module) or body_owner.get(child) is node:
                        break
                child, node = node, parents[node]
            scopes[start] = node
        return scopes[start]

    # global and nonlocal move a name's assignments to the scope that owns it.
    declared = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            kind = "global" if isinstance(node, ast.Global) else "nonlocal"
            for name in node.names:
                declared.setdefault(scope(node), {})[name] = kind
    assignments = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    assignments.append((scope(node), target.id, node.value))
    # Every binding form makes a name local, not only the assignments tracked above.
    # Comprehension targets are skipped: they may be local to the comprehension, and
    # skipping them only moves a nonlocal write further out, which over-approximates.
    comprehension_targets = {name for node in ast.walk(tree)
                             if isinstance(node, ast.comprehension)
                             for name in ast.walk(node.target) if isinstance(name, ast.Name)}
    local = {}
    for node in ast.walk(tree):
        names = []
        if node in comprehension_targets:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names = [node.id]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [(alias.asname or alias.name).split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names = [node.name]
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names = [node.name]
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names = [node.rest]
        owner = scope(parents[node]) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else scope(node)
        for name in names:
            if name not in declared.get(owner, {}):
                local.setdefault(owner, set()).add(name)

    def enclosing(owner):
        owner = scope(parents[owner])
        # A function closes over enclosing functions, not class attributes.
        while isinstance(owner, ast.ClassDef) and owner in parents:
            owner = scope(parents[owner])
        return owner

    def owner_of(owner, name):
        kind = declared.get(owner, {}).get(name)
        if kind == "global":
            return tree
        if kind == "nonlocal":
            candidate = owner
            while candidate in parents:
                candidate = enclosing(candidate)
                if isinstance(candidate, ast.Module):
                    break
                if name in local.get(candidate, set()):
                    return candidate
                if declared.get(candidate, {}).get(name) == "global":
                    return tree
        return owner

    bindings = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # Parameters shadow outer bindings and have unknown values.
            args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                    node.args.vararg, node.args.kwarg]
            for arg in args:
                if arg is not None:
                    bindings.setdefault(node, {}).setdefault(arg.arg, []).append(ast.Constant(value=""))
                    local.setdefault(node, set()).add(arg.arg)
    for owner, name, value in assignments:
        bindings.setdefault(owner_of(owner, name), {}).setdefault(name, []).append(value)

    def literal(node, seen=()):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.Name):
            # Each scope on the way out applies its own global/nonlocal declarations.
            owner = owner_of(scope(node), node.id)
            while node.id not in bindings.get(owner, {}) and owner in parents:
                owner = owner_of(enclosing(owner), node.id)
            key = (owner, node.id)
            if key not in seen and node.id in bindings.get(owner, {}):
                # Keep every possible value in this scope, including later or
                # conditional assignments; a GET cannot erase a possible POST.
                return set().union(*(literal(value, (*seen, key)) for value in bindings[owner][node.id]))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return {left + right for left in literal(node.left, seen) for right in literal(node.right, seen)}
        if isinstance(node, ast.JoinedStr):
            values = {""}
            for part in node.values:
                values = {left + right for left in values for right in literal(part.value if isinstance(part, ast.FormattedValue) else part, seen)}
            return values
        return {""}

    # Preserve split/implicit GraphQL creation detection without banning reads.
    constants = "".join(node.value for node in ast.walk(tree)
                        if isinstance(node, ast.Constant) and isinstance(node.value, str))
    if "createPullRequest" in constants:
        return True
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        args = [literal(arg) for arg in call.args]
        keywords = {arg.arg: literal(arg.value) for arg in call.keywords}
        if not any("/pulls" in value for values in [*args, *keywords.values()] for value in values):
            continue
        function = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        if function.lower() in ("get", "head", "post", "put", "patch", "delete"):
            methods = {function.upper()}
        elif "method" in keywords:
            methods = {value.upper() for value in keywords["method"]}
        elif function == "github":
            methods = {value.upper() for value in args[1]} if len(args) > 1 else {"GET"}
        elif args and any(value.upper() in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE") for value in args[0]):
            methods = {value.upper() for value in args[0]}
        else:
            methods = {""}  # Unknown operations on PR endpoints fail closed.
        if methods - {"GET", "HEAD"}:
            return True
    return False


def _valid_jobs(jobs):
    if not isinstance(jobs, dict) or not jobs:
        return False
    for job in jobs.values():
        if (not isinstance(job, dict)
                or any(not isinstance(job.get(key, {}), dict) for key in ("env", "permissions"))
                or any(not isinstance(value, str) for key in ("env", "permissions") for value in job.get(key, {}).values())
                or not isinstance(job.get("steps", []), list)):
            return False
        for step in job.get("steps", []):
            if (not isinstance(step, dict)
                    or any(not isinstance(step.get(key, {}), dict) for key in ("env", "with"))
                    or any(not isinstance(step.get(key, ""), str) for key in ("run", "uses"))):
                return False
    return True


@dataclass(frozen=True)
class Hook:
    opening: str
    runs: tuple


def register_hook(name, *, job, opening, runs):
    """PR3 registers a gate-only opening and its exact rule-q run texts."""
    if not name or not job or not isinstance(opening, str) or not opening.endswith("\n") or not isinstance(runs, (list, tuple)) or any(not isinstance(value, str) for value in runs):
        raise ValueError("invalid gate hook")
    HOOKS[(job, name)] = Hook(opening, tuple(runs))


def unregister_hook(name, *, job):
    HOOKS.pop((job, name), None)


def _field(node, key):
    if isinstance(node, yaml.MappingNode):
        return next((value for name, value in node.value if name.value == key), None)
    return None


def _plain(value):
    return value.strip().removeprefix("${{").removesuffix("}}").strip() if isinstance(value, str) else ""


def _needs(job):
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else value if isinstance(value, list) else []


def _phase(job):
    match = re.fullmatch(r"inputs\.phase == '([a-z][a-z-]*)'", _plain(job.get("if")))
    return match[1] if match else None


def _gate_hooks(root, job):
    from sfwf import gate
    if job == "classify":
        return [Hook(gate.classify_opening(), (gate.CLASSIFY_RUN,))]
    if job == "gate":
        return [Hook(gate.gate_opening(_fragment(root)), (gate.GATE_SELF_RUN, gate.REF_BUMP_RUN))]
    return []


def _hooks(root, workflow, job):
    if workflow != "sf-merge-gate.yml":
        return []
    return _gate_hooks(root, job) + [hook for (job_id, _), hook in HOOKS.items() if job_id == job]


def _fragment(root):
    path = root / "hosting/paperclip-hermes/workflows/self-checkout.yml"
    return (path if path.exists() else TOOLS.parent / "workflows/self-checkout.yml").read_bytes().decode("utf-8")


def _opening_matches(text, steps, expected):
    if not isinstance(steps, yaml.SequenceNode) or len(steps.value) < len(yaml.compose(expected).value):
        return False
    count = len(yaml.compose(expected).value)
    lines = text.splitlines(keepends=True)
    start = steps.value[0].start_mark.line
    match = re.match(r"( *)- ", lines[start])
    if not match:
        return False
    end = steps.value[count].start_mark.line if len(steps.value) > count else steps.value[count - 1].end_mark.line
    # End marks can point into the following job key; only whole opening lines count.
    actual = "".join(lines[start:end])
    prefix = " " * (len(match[1]) - yaml.compose(expected).start_mark.column)
    wanted = "".join(prefix + line if line.strip("\n") else line for line in expected.splitlines(keepends=True))
    return actual == wanted


def _load(text):
    """Reject duplicate keys/anchors/aliases instead of silently accepting YAML overrides."""
    tokens = list(yaml.scan(text))
    if any(isinstance(token, (yaml.AliasToken, yaml.AnchorToken)) for token in tokens):
        raise ValueError("anchors and aliases forbidden")
    node = yaml.compose(text, Loader=yaml.BaseLoader)

    def duplicates(node):
        if isinstance(node, yaml.MappingNode):
            keys = [key.value for key, _ in node.value]
            if len(keys) != len(set(keys)):
                raise ValueError("duplicate YAML key")
            for _, value in node.value:
                duplicates(value)
        elif isinstance(node, yaml.SequenceNode):
            for value in node.value:
                duplicates(value)
    duplicates(node)
    data = yaml.load(text, Loader=yaml.BaseLoader)
    if not isinstance(data, dict):
        raise ValueError("workflow mapping required")
    return data, node


def check(path, *, root=None, text=None):
    path = Path(path)
    root = Path(root or TOOLS.parents[2])
    text = path.read_bytes().decode("utf-8") if text is None else text
    workflow = path.name
    reusable = path.parent.name == "workflows" and path.parent.parent.name == ".github" and (workflow.startswith("ph-") or workflow == "sf-merge-gate.yml") and "templates" not in path.parts
    caller = "templates" in path.parts and ".github" in path.parts and path.parent.name == "workflows"
    if not reusable and not caller:
        return []
    findings = []

    def fail(rule, message):
        findings.append(f"{path}: rule {rule}: {message}")
    try:
        data, node = _load(text)
    except (ValueError, yaml.YAMLError):
        return [f"{path}: rule syntax: invalid or ambiguous YAML"]
    if not text.isascii() or "\r" in text or "\t" in text:
        fail("style", "ASCII LF and spaces required")
    if re.search(r"(?:actionlint|zizmor):\s*ignore", text):
        fail("style", "inline lint ignores forbidden")
    jobs = data.get("jobs", {})
    if not isinstance(jobs, dict) or not jobs:
        return findings + [f"{path}: rule syntax: jobs required"]
    if not _valid_jobs(jobs):
        return findings + [f"{path}: rule syntax: invalid job containers"]
    pr_write = any(job.get("permissions", {}).get("pull-requests") == "write" for job in jobs.values())
    if caller:
        if "concurrency" in data or any("concurrency" in job for job in jobs.values()):
            fail("C1", "caller concurrency forbidden")
        from sfwf.callers import CALLERS, LEGACY_RUN_NAMES, run_name
        name = data.get("run-name")
        # A legacy ph-power run-name stays valid until bootstrap restages it (issue 107).
        valid_name = (name in (run_name(workflow), *LEGACY_RUN_NAMES.get(workflow, ())) if workflow in CALLERS else
                      isinstance(name, str) and re.fullmatch(
                          r"ph-[a-z-]+ (?:[a-z0-9][a-z0-9-]{0,30}|\$\{\{ inputs\.target \}\}) (?:[a-z-]+|\$\{\{ inputs\.action \}\})", name))
        if not valid_name:
            fail("C1", "run-name convention")
        if data.get("permissions") != {}:
            fail("C2", "empty top-level permissions required")
        if re.search(r"\bsecrets\s*:|\bsecrets\.", text):
            fail("C3", "secrets forbidden")
        if pr_write or FORBIDDEN_PR.search(text):
            fail("C4", "PR write forbidden")
        for job_id, job in jobs.items():
            if not isinstance(job, dict) or "uses" not in job or any(key in job for key in ("environment", "steps")) or any(key.startswith("SF_") for key in job.get("env", {})) or not re.fullmatch(r"target-[a-z0-9][a-z0-9-]{0,30}|run", job_id):
                fail("C5", "thin reusable caller jobs only")
                continue
            from sfwf.callers import SOURCE
            match = re.fullmatch(re.escape(SOURCE) + r"/\.github/workflows/([\w.-]+\.yml)@[0-9a-f]{40}", job["uses"])
            called = root / ".github/workflows" / (match[1] if match else "missing")
            if not match or not called.is_file():
                fail("C6", "called workflow unavailable")
                continue
            try:
                called_data, _ = _load(called.read_bytes().decode("utf-8"))
                if not _valid_jobs(called_data.get("jobs")):
                    raise ValueError("invalid called jobs")
                union = {}
                for called_job in called_data["jobs"].values():
                    for permission, level in called_job["permissions"].items():
                        if {"none": 0, "read": 1, "write": 2}.get(level, -1) > {"none": 0, "read": 1, "write": 2}.get(union.get(permission, "none"), 0):
                            union[permission] = level
                if job.get("permissions") != union:
                    fail("C6", "caller permissions must equal called union")
            except (KeyError, TypeError, ValueError, yaml.YAMLError):
                fail("C6", "invalid called permissions")
        return findings
    if any(key in data for key in ("env", "defaults")):
        fail("execution", "workflow env/defaults forbidden")
    if "concurrency" in data:
        fail("c", "reusable top-level concurrency forbidden")
    if data.get("permissions") != {}:
        fail("permissions", "empty top-level permissions required")
    trigger = data.get("on")
    expected = "pull_request" if workflow == "sf-merge-gate.yml" else "workflow_call"
    if trigger != expected and (not isinstance(trigger, dict) or set(trigger) != {expected}):
        fail("a", "trigger interface")
    if workflow != "sf-merge-gate.yml":
        call = trigger.get("workflow_call", {}) if isinstance(trigger, dict) else {}
        inputs = call.get("inputs", {}) if isinstance(call, dict) else {}
        if any(inputs.get(key, {}).get("type") != kind for key, kind in (("environment", "string"), ("nonce", "string"), ("probe_only", "boolean"))):
            fail("f", "probe inputs required")
        probes = [job for job in jobs.values() if job.get("env", {}).get("SF_JOB_KIND") == "probe"]
        if len(probes) != 1 or _plain(probes[0].get("if")) != "inputs.probe_only" or not any(step.get("run", "").strip() == CLI + "print-claims" for step in probes[0].get("steps", [])):
            fail("f", "one isolated claims-only probe required")
    if re.search(r"\bsecrets\s*:|\bsecrets\.", text):
        fail("g", "secrets forbidden")
    if pr_write or FORBIDDEN_PR.search(text):
        fail("h", "PR creation/write forbidden")
    from sfwf.selfref import CHECK
    allowlist = json.loads((TOOLS.parent / "terraform/modules/trust/federation-allowlist.json").read_bytes().decode("utf-8"))
    fragment = _fragment(root)
    try:
        fragment_steps = yaml.load(fragment, Loader=yaml.BaseLoader)
        if (not fragment.isascii() or "\r" in fragment or "\t" in fragment
                or not isinstance(fragment_steps, list) or len(fragment_steps) != 3
                or any(not isinstance(step, dict) for step in fragment_steps)):
            raise ValueError()
        if fragment_steps[1].get("with") != {
                "repository": "${{ steps.self.outputs.repo }}", "ref": "${{ steps.self.outputs.sha }}",
                "path": "sf", "persist-credentials": "false"}:
            fail("s", "fragment must preserve verified repository, SHA, path and credential inputs")
        fragment_two = fragment[:fragment.rfind("  - run:")]
        if not re.search(r"^  - uses: actions/checkout@[0-9a-f]{40} # v[0-9]+\.[0-9]+\.[0-9]+$", fragment, re.M):
            fail("s", "fragment checkout must remain Renovate-shaped")
        if (fragment_steps[0].get("run") != CHECK
                or list(fragment_steps[0].get("env", {})) != ["SF_JOB_CONTEXT", "SF_GATE_CLEARANCE"]
                or fragment_steps[0].get("env") != {"SF_JOB_CONTEXT": "${{ toJSON(job) }}", "SF_GATE_CLEARANCE": GATE_CLEARANCE}):
            fail("s", "fragment must preserve strict CHECK and exact self env")
        if not isinstance(fragment_steps, list) or len(fragment_steps) != 3:
            raise ValueError()
    except (ValueError, yaml.YAMLError):
        fail("s", "canonical steps fragment required")
        return findings
    host_jobs = {key: job for key, job in jobs.items() if job.get("env", {}).get("SF_JOB_KIND") == "host"}
    if len(host_jobs) > 1 and (any(not _phase(job) for job in host_jobs.values()) or len({_phase(job) for job in host_jobs.values()}) != len(host_jobs)):
        fail("d", "host paths must have distinct phase conditions")
    if workflow == "sf-merge-gate.yml" and (
            trigger != expected or set(jobs) != {"classify", "gate"} or _needs(jobs["gate"]) != ["classify"]
            or jobs["classify"].get("outputs") != {"kind": "${{ steps.classify.outputs.kind }}"}):
        fail("t", "gate must run on every pull request from the classify output")
    job_nodes = _field(node, "jobs")
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            fail("syntax", "job mapping required")
            continue
        env = job.get("env", {})
        if any(key in job for key in ("defaults", "container", "services")):
            fail("execution", "job execution wrappers forbidden")
        allowed_env = {"SF_JOB_KIND", "SF_IDENTITIES", "SF_WORKFLOW", "GITHUB_TOKEN", "SF_TARGET", "SF_NONCE", "SF_RECEIPT_ACCOUNT", "SF_VM_SIZE"}
        if not isinstance(env, dict) or any(not isinstance(value, str) for value in env.values()):
            fail("execution", "scalar job env mapping required")
            continue
        if set(env) - allowed_env:
            fail("execution", "unregistered job env")
        dispatch = workflow == "ph-cost-guard.yml" and job_id == "dispatch"
        if ("SF_TARGET" in env and env.get("SF_JOB_KIND") != "host"
                and not (dispatch and env["SF_TARGET"] == "${{ needs.resolve.outputs.target }}")
                and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}|\$\{\{ inputs\.target \}\}", env["SF_TARGET"])):
            fail("execution", "target input form")
        if "SF_NONCE" in env and (env.get("SF_JOB_KIND") != "probe" or env["SF_NONCE"] != "${{ inputs.nonce }}"):
            fail("execution", "nonce input form")
        if "SF_RECEIPT_ACCOUNT" in env and not re.fullmatch(r"[a-z0-9]{3,24}|\$\{\{ vars\.SF_RECEIPT_ACCOUNT \}\}", env["SF_RECEIPT_ACCOUNT"]):
            fail("execution", "receipt account input form")
        if "SF_VM_SIZE" in env and (workflow != "ph-deploy.yml" or job_id != "resolve" or env["SF_VM_SIZE"] != "${{ inputs.vm_size }}"):
            fail("execution", "VM size input form")
        permissions = job.get("permissions", {})
        kind = env.get("SF_JOB_KIND")
        identities = env.get("SF_IDENTITIES", "").split()
        environment = job.get("environment")
        id_token = permissions.get("id-token") == "write"
        steps = job.get("steps", [])
        login = id_token or any("azure/login@" in step.get("uses", "") or re.match(re.escape(CLI) + r"login\b", step.get("run", "").strip()) for step in steps)
        if kind not in ("host", "hostless", "probe") or "SF_IDENTITIES" not in env or env.get("SF_WORKFLOW") != workflow or "${{" in env.get("SF_IDENTITIES", ""):
            fail("b", "literal job context env required")
        if env.get("GITHUB_TOKEN") != "${{ github.token }}":
            fail("b", "job GITHUB_TOKEN env required")
        if not isinstance(permissions, dict) or permissions.get("contents") not in ("read", "write") or job.get("runs-on") != "ubuntu-24.04" or not re.fullmatch(r"[1-9][0-9]*", str(job.get("timeout-minutes", ""))):
            fail("style", "runner, timeout and explicit permissions required")
        if dispatch:
            expected_env = {"SF_JOB_KIND": "hostless", "SF_IDENTITIES": "", "SF_WORKFLOW": workflow,
                            "GITHUB_TOKEN": "${{ github.token }}", "SF_TARGET": "${{ needs.resolve.outputs.target }}"}
            if (set(job) != {"if", "runs-on", "timeout-minutes", "permissions", "env", "needs", "steps"}
                    or job.get("needs") != ["resolve", "host"] or env != expected_env
                    or permissions != {"actions": "write", "contents": "read"}
                    or job.get("if") != COST_DISPATCH_IF
                    or jobs.get("host", {}).get("outputs") != COST_PARK_OUTPUT
                    or "host" not in host_jobs):
                fail("d", "only the exact cost-guard dispatch channel is registered")
            if steps != fragment_steps[:2] + [{"run": CLI + "cost-dispatch"}]:
                fail("q", "cost dispatch requires only the canonical opening and cost-dispatch")
        if kind == "host" and "outputs" in job:
            if (workflow != "ph-cost-guard.yml" or job_id != "host" or job["outputs"] != COST_PARK_OUTPUT
                    or [step for step in steps if step.get("id") == "cost"] != [{"id": "cost", "run": CLI + "cost-guard"}]):
                fail("d", "only cost-guard host park from its cost step is registered")
        if kind == "host":
            if _needs(job) != ["resolve"] or job.get("concurrency") != HOST_GROUP:
                fail("c", "host resolve dependency/group")
            # ph-deploy's single host job is `deploy`, matching azure.PIN_JOBS (orchestrator decision P-B).
            expected_id = "deploy" if workflow == "ph-deploy.yml" and len(host_jobs) == 1 else (_phase(job) or "host")
            if job_id != expected_id or "name" in job:
                fail("c", "host ID must match phase or host; no display name")
            if env.get("SF_TARGET") != "${{ needs.resolve.outputs.target }}":
                fail("p", "resolved target env required")
        elif "concurrency" in job and not (workflow == "ph-host-monitor.yml" and job_id == "monitor" and kind == "hostless" and job["concurrency"] == MONITOR_GROUP):
            fail("c", "hostless/probe group forbidden")
        if job_id == "resolve":
            resolve_steps = steps[2:]
            resolve_step = resolve_steps[0] if len(resolve_steps) == 1 else {}
            resolve_id = resolve_step.get("id", "")
            if (environment is not None or permissions != {"contents": "read"}
                    or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", resolve_id)
                    or set(resolve_step) != {"id", "run"}
                    or not resolve_step.get("run", "").startswith(CLI + "resolve ")
                    or job.get("outputs") != {"target": "${{ steps." + resolve_id + ".outputs.target }}"}):
                fail("c", "resolve output must come only from its single resolve step")
        if any(need in host_jobs for need in _needs(job)) and not dispatch:
            fail("d", "no job may nest a host lock dependency")
        if "uses" in job:
            fail("e", "nested reusable workflow forbidden")
        if permissions.get("contents") == "write" and (job_id != "push" or id_token or environment is not None):
            fail("i", "contents write reserved for credential-free push")
        if permissions.get("actions") == "write" and not (workflow == "ph-host-monitor.yml" and job_id == "monitor" or dispatch):
            fail("i", "actions write reserved for monitor/dispatch")
        if id_token:
            if kind != "probe" and (not isinstance(environment, str) or "${{" in environment):
                fail("j", "literal environment required")
            for identity in identities:
                allowed = allowlist["identities"].get(identity, {}).get(workflow, [])
                if not allowed or kind != "probe" and environment not in allowed:
                    fail("j", "identity/environment not federated")
        elif identities:
            fail("j", "identities require OIDC")
        if kind == "probe":
            if env.get("SF_NONCE") != "${{ inputs.nonce }}":
                fail("f", "probe nonce env required")
            if environment != "${{ inputs.environment }}" or steps != fragment_steps + [{"run": CLI + "print-claims"}]:
                fail("f", "probe performs cloud operation or lacks requested environment")
        elif (workflow != "sf-merge-gate.yml" and not dispatch and _plain(job.get("if")) != "!inputs.probe_only"
              and not ("resolve" in _needs(job) and _plain(jobs.get("resolve", {}).get("if")) == "!inputs.probe_only"
                       and (_plain(job.get("if")) == "" or _phase(job)))):
            fail("f", "normal path must be disabled during probe")
        production = workflow in {"ph-deploy.yml", "ph-restore.yml", "ph-move.yml", "ph-vault-move.yml", "ph-teardown.yml", "ph-rotate-age.yml", "ph-selftest.yml"}
        if production and environment == "ops":
            fail("k", "ops forbidden in production-plane workflow")
        if kind != "probe" and workflow == "ph-restore.yml" and environment is not None and (job_id, environment) not in (("rebuild", "production"), ("restore", "restore")):
            fail("k", "restore phase environment")
        if kind != "probe" and workflow == "ph-move.yml" and job_id == "prepare" and environment != "production":
            fail("k", "move preparation requires production")
        if permissions.get("statuses") == "write":
            if workflow not in ("ph-plan.yml", "ph-host-monitor.yml") or job_id != "latch" or permissions != {"contents": "read", "statuses": "write"} or id_token or login or environment is not None or "secrets" in str(job):
                fail("r", "dedicated credential-free latch required")
        if login and permissions.get("statuses") != "read":
            fail("r", "login jobs require statuses read")
        if id_token and permissions.get("statuses") == "write":
            fail("r", "OIDC and status write cannot coexist")
        if workflow == "sf-merge-gate.yml":
            from sfwf import gate
            if (job.get("if") != GATE_IFS.get(job_id) or "continue-on-error" in job
                    or any(key in step for step in steps for key in ("if", "continue-on-error"))):
                fail("t", "gate jobs and steps cannot be skipped or have failures ignored")
            if job_id == "gate" and (not steps or steps[-1] != {"run": gate.REF_BUMP_RUN}):
                fail("t", "gate job must end with ref-bump-check")
        hooks = _hooks(root, workflow, job_id)
        if kind in ("host", "hostless", "probe"):
            job_node = _field(job_nodes, job_id)
            node_steps = _field(job_node, "steps")
            opening = fragment if id_token else fragment_two
            if not _opening_matches(text, node_steps, opening) and not any(_opening_matches(text, node_steps, hook.opening) for hook in hooks):
                fail("n", "canonical byte-identical self checkout required")
        if login:
            first_env = steps[0].get("env", {}) if steps else {}
            if first_env.get("SF_GATE_CLEARANCE") != GATE_CLEARANCE:
                fail("r", "login self step must inherit repository gate clearance")
        for index, step in enumerate(steps):
            if any(key in step for key in ("shell", "working-directory")) or ("env" in step and not (index == 0 and step in [fragment_steps[0], *[yaml.load(hook.opening, Loader=yaml.BaseLoader)[0] for hook in hooks]])):
                fail("execution", "step execution/env override forbidden")
            uses, run = step.get("uses", ""), step.get("run")
            if uses:
                if index != 1 or step != fragment_steps[1]:
                    fail("q", "only the canonical opening checkout action is registered")
                inputs_text = str(step.get("with", {}))
                if re.search(r"tailscale|tailnet", inputs_text.lower()) and not (environment in ("plan", "production") and any(workflow in allowlist["tailscale"].get(identity, []) for identity in identities)):
                    fail("l", "Tailscale action inputs require approved identity/file/environment")
                if re.search(r"allow_disk_destroy\s*(?:=|:)\s*true|sf-(?:approved-sha|recovery-sha|recovery-until|delivery-recipient|maintenance-until)", inputs_text):
                    fail("m", "action inputs cannot write protocol state")
                if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", uses):
                    fail("pin", "immutable action reference required")
                if uses.startswith("actions/checkout@") and step.get("with", {}).get("persist-credentials") != "false":
                    fail("style", "checkout credentials must not persist")
            if "tailscale" in uses.lower() and not (environment in ("plan", "production") and any(workflow in allowlist["tailscale"].get(identity, []) for identity in identities)):
                fail("l", "Tailscale action identity/file/environment")
            if run is not None:
                canonical = fragment_steps[0]["run"]
                single = run.strip().startswith(CLI) and "\n" not in run.strip() and not re.search(r"[|;&<>`]|\$\(|\$\{\{", run)
                if single:
                    try:
                        shlex.split(run)
                    except ValueError:
                        single = False
                if run != canonical and not single and not any(run in hook.runs for hook in hooks):
                    fail("q", "run must use a registered entry point")
                if re.search(r"tailscale|tailnet", run.lower()) and not (environment in ("plan", "production") and any(workflow in allowlist["tailscale"].get(identity, []) for identity in identities)):
                    fail("l", "Tailscale identity/file/environment")
                if re.search(r"allow_disk_destroy\s*(?:=|:)\s*true", run) and workflow != "ph-teardown.yml":
                    fail("m", "disk destruction reserved for teardown")
                if re.search(r"sf-(?:approved-sha|recovery-sha|recovery-until|delivery-recipient|maintenance-until)", run) and not single:
                    fail("m", "protocol tags must use sfwf")
    return findings


def check_repository(root, paths):
    """Include the repository-wide latch and no-PR API assertions."""
    findings = []
    root = Path(root)
    for path in paths:
        relative = path.relative_to(root)
        if path.suffix in (".yml", ".yaml") and ".github/workflows" in relative.as_posix():
            findings.extend(check(path, root=root))
            if relative.parts[:2] == (".github", "workflows"):
                try:
                    data, _ = _load(path.read_bytes().decode("utf-8"))
                    if not _valid_jobs(data.get("jobs")):
                        raise ValueError("invalid job containers")
                    for job_id, job in data["jobs"].items():
                        if job.get("permissions", {}).get("statuses") == "write" and (path.name, job_id) not in (("ph-plan.yml", "latch"), ("ph-host-monitor.yml", "latch"), ("release-notes-gate.yml", "notes")):
                            findings.append(f"{relative}: rule r: repository status writer forbidden")
                except (yaml.YAMLError, ValueError):
                    findings.append(f"{relative}: invalid workflow YAML")
        if path.parent == root / "hosting/paperclip-hermes/tools/sfwf" and path.suffix == ".py" and _opens_pr(path.read_bytes().decode("utf-8")):
            findings.append(f"{relative}: rule h: PR creation API forbidden")
    return findings
