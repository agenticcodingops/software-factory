#!/usr/bin/env python3
"""Verify mechanical caller bumps or current-head CODEOWNER approval, GET only."""

from dataclasses import dataclass
from datetime import datetime
import functools
import json
import os
from pathlib import Path
import re
import sys
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate_history
from sfwf import azure, callers, config, context, gate, timeguard

gate.register_history(gate_history.gate_runs_cover)
NON_OPS = frozenset(name + ".yml" for name in "ph-plan ph-deploy ph-restore ph-move ph-vault-move ph-teardown ph-rotate-age ph-tailnet-import ph-selftest ph-host-monitor".split())
BUMP = re.compile(r"^( *)uses: (" + re.escape(callers.SOURCE) + r"/\.github/workflows/(ph-[a-z-]+\.ya?ml))@([0-9a-f]{40}) # (v[0-9]+\.[0-9]+\.[0-9]+)$")
MONITOR_REASON = "the monitor ref becomes gate-verifiable once a target's ops handoff to this SHA has merged; then close and reopen the PR, because a re-run keeps the old base commit; sf-handoff.py monitor --target <T> opens a new one"
REPIN_REASON = "the gate rule was re-pinned during this run; close and reopen the PR"
RERUN = "after approving, re-run this job, or close and reopen the PR"


@dataclass(frozen=True)
class Verdict:
    kind: str
    reasons: tuple


def gated(path):
    return path.startswith(".github/") or path in ("CODEOWNERS", "docs/CODEOWNERS")


def paths(file):
    name = file["filename"]
    previous = file.get("previous_filename")
    if not isinstance(name, str) or (previous is not None and not isinstance(previous, str)):
        raise ValueError("malformed file")
    return (name, previous) if previous is not None else (name,)


def _published(sha, tag, get):
    root = f"/repos/{callers.SOURCE}"
    obj = get(root + "/git/ref/tags/" + urllib.parse.quote(tag, safe=""))["object"]
    seen = set()
    for _ in range(20):
        if obj["type"] == "commit":
            break
        if obj["type"] != "tag" or not gate.valid_sha(obj["sha"]) or obj["sha"] in seen:
            return False
        seen.add(obj["sha"])
        obj = get(root + "/git/tags/" + obj["sha"])["object"]
    else:
        return False
    if obj["sha"] != sha:
        return False
    release = get(root + "/releases/tags/" + urllib.parse.quote(tag, safe=""))
    branch = get(root + "/git/ref/heads/main")["object"]
    if branch["type"] != "commit" or not gate.valid_sha(branch["sha"]):
        return False
    return (release["draft"] is False and release["prerelease"] is False and release["tag_name"] == tag
            and get(root + f"/compare/{sha}...{branch['sha']}")["status"] in ("ahead", "identical"))


def _version(tag):
    return tuple(int(part) for part in tag[1:].split("."))


def _text(instance, sha, path, get):
    entry = gate.blob_entry(instance, sha, path, get)
    if entry.get("mode") != "100644":
        raise ValueError("nonregular caller")
    data = gate.read_blob(instance, sha, path, get)
    if any(byte != 10 and not 32 <= byte <= 126 for byte in data):
        raise ValueError("nonprintable caller")
    return data.decode("ascii")


def _mechanical(file, instance, base, head, get, ops_check, *, file_count, merge_base):
    try:
        path = file["filename"]
        basename = path.rsplit("/", 1)[-1]
        if (file["status"] != "modified" or len(paths(file)) != 1
                or not re.fullmatch(r"\.github/workflows/ph-[a-z-]+\.ya?ml", path)
                or basename not in callers.CALLERS and basename not in NON_OPS):
            return False
        old, new = (_text(instance, sha, path, get) for sha in (merge_base, head))
        left, right = old.splitlines(keepends=True), new.splitlines(keepends=True)
        if len(left) != len(right):
            return False
        changes = []
        for index, (a, b) in enumerate(zip(left, right)):
            if a == b:
                continue
            # Preserve LF delimiters as well as indentation and dependency name.
            if a.endswith("\n") != b.endswith("\n"):
                return False
            before, after = BUMP.fullmatch(a.removesuffix("\n")), BUMP.fullmatch(b.removesuffix("\n"))
            if not before or not after or before.groups()[:3] != after.groups()[:3] or after[3] != basename:
                return False
            if not _published(after[4], after[5], get):
                return False
            changes.append((index, before, after))
        if not changes:
            return False
        if basename not in callers.CALLERS and not callers.uses_only(old.encode("ascii"), new.encode("ascii"), path):
            return False
        if basename in callers.CALLERS:
            old_jobs, new_jobs = callers.parse(old, basename, source=callers.SOURCE), callers.parse(new, basename, source=callers.SOURCE)
            if [job.target for job in old_jobs] != [job.target for job in new_jobs]:
                return False
            for index, _, after in changes:
                entries = [job for job in new_jobs if job.start <= index < job.end]
                if len(entries) != 1 or ops_check(entries[0].target, basename, after[4]) is not True:
                    return False
            return True
        if basename == "ph-host-monitor.yml":
            if file_count != 1 or len(changes) != 1:
                return False
            after = changes[0][2]
            matching = False
            for caller in callers.CALLERS:
                text = _text(instance, base, ".github/workflows/" + caller, get)
                jobs = callers.parse(text, caller, source=callers.SOURCE)
                for job in jobs:
                    for line in text.splitlines()[job.start:job.end]:
                        match = BUMP.fullmatch(line)
                        if match and match.groups()[3:5] == after.groups()[3:5]:
                            matching = True
            return matching
        return all(_version(after[5]) > _version(before[5]) for _, before, after in changes)
    except Exception:
        return False


def _owners(text, path):
    """Only bootstrap's narrow patterns; ownerless carve-outs do not decide."""
    deciding = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split()
        pattern = fields[0]
        root_file = re.fullmatch(r"/([A-Za-z0-9_.-]+)", pattern)
        if not root_file and not re.fullmatch(r"(?:[A-Za-z0-9_.-]+/)+(?:\*\*|[A-Za-z0-9_.*-]+)", pattern):
            raise ValueError("unsupported CODEOWNERS pattern")
        if root_file:
            regex = re.escape(root_file[1])
        elif pattern.endswith("/**"):
            regex = re.escape(pattern[:-2]) + ".*"
        else:
            # The directory may include nested literal segments.
            regex = re.escape(pattern).replace(r"\*", "[^/]*")
        if len(fields) > 1 and re.fullmatch(regex, path):
            deciding = fields[1:]
    if any(not re.fullmatch(r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", owner) for owner in deciding):
        return []
    return [owner[1:].lower() for owner in deciding]


def _approved(instance, base, head, gated_paths, number, get):
    try:
        text = gate.read_blob(instance, base, ".github/CODEOWNERS", get).decode("utf-8")
        latest = {}
        for review in gate.pages(f"/repos/{instance}/pulls/{number}/reviews", get):
            if review["state"] not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                continue
            login = review["user"]["login"].lower()
            stamp = datetime.strptime(review["submitted_at"], "%Y-%m-%dT%H:%M:%SZ")
            if login in latest and stamp == latest[login][0]:
                # An ambiguous ordering must not grant approval.
                return False
            if login not in latest or stamp > latest[login][0]:
                latest[login] = (stamp, review["state"], review["commit_id"])
        approved = {login for login, (_, state, commit) in latest.items() if state == "APPROVED" and commit == head}
        # Bootstrap names no owner for the other two CODEOWNERS locations; whoever
        # owns the effective file decides them.
        owners = {path: set(_owners(text, ".github/CODEOWNERS" if path in ("CODEOWNERS", "docs/CODEOWNERS") else path))
                  for path in gated_paths}
        writable = set()
        for login in approved.intersection(set().union(*owners.values())):
            try:
                permission = get(f"/repos/{instance}/collaborators/" + urllib.parse.quote(login, safe="") + "/permission")
                if permission["permission"] in ("write", "maintain", "admin"):
                    writable.add(login)
            except Exception:
                pass
        return all(writable.intersection(candidates) for candidates in owners.values())
    except Exception:
        return False


def _arm_list(url, name, side):
    """Bounded ARM pages, constrained to the same collection and origin."""
    origin = urllib.parse.urlsplit(url)
    values, seen = [], set()
    while url:
        current = urllib.parse.urlsplit(url)
        if (current.scheme != "https" or current.netloc != "management.azure.com" or current.path != origin.path
                or current.username or current.password or current.fragment or url in seen or len(seen) >= 100):
            raise ValueError("unsafe ARM pagination")
        seen.add(url)
        page = azure.az("rest", "--method", "get", "--url", url, target=name, identity="plan", side=side)
        if not isinstance(page, dict) or not isinstance(page.get("value"), list) or any(not isinstance(v, dict) for v in page["value"]):
            raise ValueError("malformed ARM collection")
        values.extend(page["value"])
        url = page.get("nextLink")
        if url is not None and (not isinstance(url, str) or not url):
            raise ValueError("invalid ARM nextLink")
    return values


def ops_checker(instance, base, get):
    def check(name, basename, new_sha):
        previous = os.environ.get("SF_TARGET")
        try:
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name) or basename not in callers.CALLERS or not gate.valid_sha(new_sha):
                return False
            def load(path):
                value = json.loads(gate.read_blob(instance, base, path, get))
                if not isinstance(value, dict):
                    raise ValueError("invalid config")
                return value
            target = load("config/targets/" + name + ".json")
            variables = load("config/instance.tfvars.json")
            oidc = load("config/receipts/oidc.json")
            if target["status"] != "active":
                return False
            tenant = config.guid(target["tenant"])
            vault_tenant = config.guid(variables["vault_tenant_id"])
            vault_sub = config.guid(variables["vault_subscription_id"])
            prefix = variables["prefix"]
            if not isinstance(prefix, str) or not re.fullmatch(r"[a-z0-9]{1,17}", prefix):
                return False
            claim_prefix = oidc["sub_claim_prefix"]
            if not isinstance(claim_prefix, str) or not re.fullmatch(r"repo:[A-Za-z0-9_.-]+@[1-9][0-9]*/[A-Za-z0-9_.-]+@[1-9][0-9]*", claim_prefix):
                return False
            role_home = variables["role_home_target"]
            if not isinstance(role_home, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", role_home):
                return False
            def subscription(value):
                sub = value["subscription_resource_id"]
                if not isinstance(sub, str) or not re.fullmatch(r"/subscriptions/[0-9a-fA-F-]{36}", sub):
                    raise ValueError("invalid subscription")
                return config.guid(sub.split("/")[2])
            sub = subscription(target)
            rg = target["resource_group_name"]
            if not isinstance(rg, str) or not re.fullmatch(r"[A-Za-z0-9_().-]{1,90}", rg) or rg.endswith("."):
                return False
            os.environ["SF_TARGET"] = name
            azure.login("plan", "target")
            root = "https://management.azure.com"
            vm_path = f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/virtualMachines"
            def approved_vm():
                """The vmId of the only VM, or None unless its live tag approves new_sha."""
                vms = _arm_list(root + vm_path + "?api-version=2024-07-01", name, "target")
                if len(vms) != 1:
                    return None
                vm = vms[0]
                props = vm.get("properties", vm)
                vm_id = config.guid(props["vmId"])
                timeguard.instant(props["timeCreated"])
                resource = vm["id"]
                if not isinstance(resource, str) or not resource.lower().startswith(vm_path.lower() + "/") or not re.fullmatch(r"[A-Za-z0-9_.-]+", resource[len(vm_path) + 1:]):
                    return None
                tags = vm["tags"]
                if not isinstance(tags, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in tags.items()) or tags.get("sf-approved-sha") != new_sha:
                    return None
                return vm_id
            vm_id = approved_vm()
            if vm_id is None:
                return False
            identities = [(vault_sub, "rg-" + prefix + "-vault", "vault")]
            if tenant != vault_tenant:
                home = load("config/targets/" + role_home + ".json")
                identities.append((subscription(home), "rg-" + prefix + "-trust", "target"))
            subject = claim_prefix + f":environment:ops:job_workflow_ref:{callers.SOURCE}/.github/workflows/{basename}@{new_sha}"
            for subscription_id, group, side in identities:
                azure.login("plan", side)
                url = root + f"/subscriptions/{subscription_id}/resourceGroups/{group}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-sf-ops/federatedIdentityCredentials?api-version=2023-01-31"
                credentials = _arm_list(url, name, side)
                if not any(credential["properties"].get("subject") == subject
                           and credential["properties"].get("issuer") == "https://token.actions.githubusercontent.com"
                           and credential["properties"].get("audiences") == ["api://AzureADTokenExchange"] for credential in credentials):
                    return False
            # The tag and the credentials must have held together.
            return approved_vm() == vm_id
        except Exception:
            return False
        finally:
            if previous is None:
                os.environ.pop("SF_TARGET", None)
            else:
                os.environ["SF_TARGET"] = previous
    return check


def evaluate(event_name, event, get, *, instance, clearance_text, ops_check=None):
    try:
        if event_name != "pull_request":
            return Verdict("blocked", ("pull_request event required",))
        pr = event["pull_request"]
        head, base, branch = pr["head"]["sha"], pr["base"]["sha"], pr["base"]["ref"]
        number = event["number"]
        if not gate.positive(number) or not gate.valid_sha(head) or not gate.valid_sha(base) or branch != event["repository"]["default_branch"]:
            return Verdict("blocked", ("invalid event or base",))
        root = f"/repos/{instance}/pulls/{number}"
        current = get(root)
        if current["head"]["sha"] != head or current["base"]["ref"] != branch or current["base"]["sha"] != base or current["state"] != "open":
            return Verdict("blocked", ("PR changed during evaluation",))
        files = gate.pages(root + "/files", get)
        if len(files) >= 3000 or type(current["changed_files"]) is not int or len(files) != current["changed_files"] or len({f['filename'] for f in files}) != len(files):
            return Verdict("blocked", ("file listing incomplete",))
        gated_paths = {path for file in files for path in paths(file) if gated(path)}
        if not gated_paths:
            verdict = Verdict("not-gated", ())
        else:
            reason = gate.refuses_login(instance, get, ref=base, clearance_text=clearance_text, history=gate.HISTORY)
            check = ops_check if ops_check is not None else ops_checker(instance, base, get)
            mechanical = False
            if reason is None:
                try:
                    merge_base = get(f"/repos/{instance}/compare/{base}...{head}")["merge_base_commit"]["sha"]
                    mechanical = gate.valid_sha(merge_base) and all(_mechanical(file, instance, base, head, get, check,
                        file_count=len(files), merge_base=merge_base) for file in files)
                except Exception:
                    pass
            if mechanical:
                verdict = Verdict("bump-verified", ())
            else:
                reasons = (reason,) if reason is not None else ("CODEOWNER approval of the current head required",)
                if ".github/workflows/ph-host-monitor.yml" in gated_paths:
                    reasons += (MONITOR_REASON,)
                verdict = Verdict("codeowner-approved" if _approved(instance, base, head, gated_paths, number, get) else "blocked", reasons)
        final = get(root)
        if final["head"]["sha"] != head or final["base"]["ref"] != branch or final["base"]["sha"] != base or final["state"] != "open":
            return Verdict("blocked", ("PR changed during evaluation",))
        return verdict
    except Exception:
        return Verdict("blocked", ("gate evidence unavailable or malformed",))


def main():
    # Each ops login repeats the history scan; its commits are immutable, so one answer serves this process.
    gate.register_history(functools.lru_cache(maxsize=None)(gate_history.gate_runs_cover))
    sha, head, number = None, None, 0
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        number = event.get("number", 0)
        if not gate.positive(number):
            number = 0
        head = event.get("pull_request", {}).get("head", {}).get("sha")
        if not gate.valid_sha(head):
            head = None
        instance = os.environ["GITHUB_REPOSITORY"]
        checked_out = os.environ["SF_GATE_SHA"]
        if not gate.valid_sha(checked_out):
            raise ValueError("invalid checked-out SHA")
        sha = checked_out
        if gate.self_sha(instance, event["pull_request"]["base"]["ref"], gate.rest_get) != sha:
            verdict = Verdict("blocked", (REPIN_REASON,))
        else:
            verdict = evaluate(os.environ["GITHUB_EVENT_NAME"], event, gate.rest_get,
                instance=instance, clearance_text=os.environ.get("SF_GATE_CLEARANCE", ""), ops_check=None)
    except Exception:
        verdict = Verdict("blocked", ("gate evidence unavailable or malformed",))
    try:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="ascii") as stream:
            stream.write("Merge gate: " + verdict.kind + "\n\n")
            # Reasons are fixed strings, never remote content or transport errors.
            for reason in verdict.reasons:
                stream.write(reason + "\n\n")
            stream.write(RERUN + "\n")
    except Exception:
        verdict = Verdict("blocked", ("summary unavailable",))
    print("SF_GATE_VERDICT=" + json.dumps(dict(verdict=verdict.kind, head_sha=head, self_sha=sha, pr=number), separators=(",", ":")))
    return 0 if verdict.kind in ("not-gated", "bump-verified", "codeowner-approved") else 1


if __name__ == "__main__":
    raise SystemExit(main())
