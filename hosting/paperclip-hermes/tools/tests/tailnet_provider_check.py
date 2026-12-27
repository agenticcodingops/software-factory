#!/usr/bin/env python3
"""Run the tailnet stack with the real, pinned Tailscale provider against a local fake of the Tailscale API.

  python3 tailnet_provider_check.py PROVIDERS

PROVIDERS is .terraform/providers of an initialized terraform/stacks/tailnet; ci/check-terraform.sh runs this check
after its init, in about a minute. All other tests replace Terraform or mock the provider, so they cannot show what
the provider makes of an answer. Here Terraform, the provider, plan-guard and policy-lint are real, and the calls are
those of ph-tailnet-import, ph-plan and ph-deploy: import, no-diff check, hardening, join key, plan with the key in the
state, second deploy. Only GitHub, the Azure session, the state backend (a local file) and age are replaced.

The fake follows the public API reference. An access token has the scopes of its federated identity, and a call whose
scope is missing answers 403:
https://api.tailscale.com/api/v2 (OpenAPI schema with ?outputOpenapiSchema=true)
https://tailscale.com/docs/reference/trust-credentials#scopes
https://github.com/tailscale/tailscale-client-go-v2/blob/v2.12.0/identityfederation.go
"""

import base64
import copy
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock
import urllib.parse
import uuid

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
from sfwf import config, context, deploy, plan, selfref, selftest, tailnet, terraform

OPERATOR = "operator@example.com"
SHA = "a" * 40
REF = "example-org/example-instance/.github/workflows/fixture.yml@" + SHA
RECIPIENT = "age1" + "q" * 58
KEY_ADDRESS = "module.tailnet.tailscale_tailnet_key.join[0]"
LIVE_POLICY = """// Comments and trailing commas are part of the live policy.
{
  "tagOwners": {"tag:pc-deployer": ["operator@example.com"], "tag:pcpilot": ["tag:pc-deployer"]},
  "grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]},],
}
"""
HARDENED_POLICY = """// The reviewed hardening keeps its comments.
{
  "tagOwners": {"tag:pc-deployer": ["operator@example.com"], "tag:pcpilot": ["tag:pc-deployer"]},
  "grants": [{"src": ["operator@example.com"], "dst": ["tag:pcpilot"], "ip": ["tcp:22", "tcp:443", "tcp:9443"]},],
  "ssh": [{"action": "check", "src": ["operator@example.com"], "dst": ["tag:pcpilot"], "users": ["admin"]}],
  "tests": [
    {"src": "operator@example.com", "accept": ["tag:pcpilot:22", "tag:pcpilot:443", "tag:pcpilot:9443"], "deny": []},
    {"src": "tag:pcpilot", "accept": [], "deny": ["tag:pc-deployer:22"]},
  ],
  "sshTests": [{"src": "operator@example.com", "dst": ["tag:pcpilot"], "check": ["admin"]}],
}
"""
# What the import must make of Tailnet.settings.
IMPORTED = {"acls_externally_managed_on": False, "acls_external_link": "", "devices_approval_on": True, "devices_auto_updates_on": False,
            "devices_key_duration_days": 180, "users_approval_on": True, "users_role_allowed_to_join_external_tailnet": "admin",
            "network_flow_logging_on": True, "route_selection": "active-passive-failover", "posture_identity_collection_on": False,
            "https_enabled": True}
# Read scope of each field (getTailnetSettings); the same name without :read allows a change (updateTailnetSettings).
FEATURE, NETWORKING, FLOW, POLICY = "feature_settings:read", "networking_settings:read", "logs:network:read", "policy_file:read"
SETTING_SCOPES = {"aclsExternallyManagedOn": POLICY, "aclsExternalLink": POLICY, "httpsEnabled": NETWORKING, "networkFlowLoggingOn": FLOW}
# Scopes that no request of this stack needs. Tailscale wants the first two next to policy_file, and devices:core reads
# and deletes the host's device in ph-teardown.
COMPANIONS = {"plan": {"devices:posture_attributes:read", "devices:core:read"},
              "production": {"devices:posture_attributes", "devices:core:read", "devices:core"}}


class Tailnet:
    """Live state of the fake tailnet, its federated identities, and which scopes their requests needed."""

    def __init__(self):
        self.policy, self.magic_dns = LIVE_POLICY, True
        # No link is an empty string. The settings that are on cannot look right when they go missing.
        self.settings = {"aclsExternallyManagedOn": False, "aclsExternalLink": "", "devicesApprovalOn": True, "devicesAutoUpdatesOn": False,
                         "devicesKeyDurationDays": 180, "usersApprovalOn": True, "usersRoleAllowedToJoinExternalTailnets": "admin",
                         "networkFlowLoggingOn": True, "regionalRoutingOn": False, "routeSelection": "active-passive-failover",
                         "postureIdentityCollectionOn": False, "httpsEnabled": True}
        self.scopes, self.used, self.keys, self.writes = {}, {}, {}, []
        self.leave_out = False  # The reference does not say if a setting without its scope is refused or left out.

    def identity(self, name, scopes):
        for scope in ("policy_file", "policy_file:read"):
            suffix = scope.removeprefix("policy_file")
            if scope in scopes:
                assert {"devices:posture_attributes" + suffix, "devices:core:read"} <= set(scopes), name + ": policy_file without its companions"
        self.scopes[name], self.used[name] = list(scopes), set()

    def allowed(self, client, scope):
        if scope not in self.scopes[client] and scope.removesuffix(":read") not in self.scopes[client]:
            return False
        self.used[client].add(scope)
        return True

    def answer(self, client, method, path, body):
        """(status, JSON value or text) of one API call."""
        denied = 403, {"message": "calling actor does not have enough permissions to perform this function"}
        if (method, path) == ("GET", "acl"):
            return (200, self.policy) if self.allowed(client, POLICY) else denied
        if (method, path) == ("POST", "acl/validate"):
            return (200, "") if self.allowed(client, POLICY) else denied
        if (method, path) == ("POST", "acl") and self.allowed(client, "policy_file"):
            self.policy = body.decode()
            self.writes.append((client, "acl"))
            return 200, self.policy
        if (method, path) == ("GET", "settings"):
            seen = {key: value for key, value in self.settings.items() if self.allowed(client, SETTING_SCOPES.get(key, FEATURE))}
            return (200, seen) if self.leave_out or len(seen) == len(self.settings) else denied
        if (method, path) == ("PATCH", "settings"):
            changes = {key: value for key, value in json.loads(body).items() if value is not None}
            if not all(self.allowed(client, SETTING_SCOPES.get(key, FEATURE).removesuffix(":read")) for key in changes):
                return denied
            self.settings.update(changes)
            self.writes.append((client, changes))
            return 200, self.settings
        if (method, path) == ("GET", "dns/preferences"):
            return (200, {"magicDNS": self.magic_dns}) if self.allowed(client, "dns:read") else denied
        if (method, path) == ("POST", "keys") and self.allowed(client, "auth_keys"):
            now, value = datetime.now(timezone.utc).replace(microsecond=0), json.loads(body)
            key = {"id": "k" + str(len(self.keys) + 1) + "CNTRL", "keyType": "auth", "expirySeconds": value["expirySeconds"],
                   "created": now.isoformat(), "expires": (now + timedelta(seconds=value["expirySeconds"])).isoformat(),
                   "capabilities": value["capabilities"], "description": value["description"]}
            self.keys[key["id"]] = key
            self.writes.append((client, "key"))
            return 200, dict(key, key="fixture-" + key["id"])
        if path.startswith("keys/"):
            if not self.allowed(client, "auth_keys:read" if method == "GET" else "auth_keys"):
                return denied
            key = self.keys.get(path[5:]) if method == "GET" else self.keys.pop(path[5:], None)
            if method == "DELETE":
                self.writes.append((client, "key deleted"))
            return (200, key) if key else (404, {"message": "not found"})
        return denied


def serve(live):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self):
            url = urllib.parse.urlsplit(self.path)
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
            status, value = 404, {"message": "not found"}
            if url.path == "/oidc" and bearer == "fixture-request":  # The GitHub runner's ID token service.
                claims = {"aud": urllib.parse.parse_qs(url.query)["audience"][0], "exp": int(time.time()) + 300}
                part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
                status, value = 200, {"value": "e30." + part + ".fixture"}
            elif url.path == "/api/v2/oauth/token-exchange":
                form = {key: values[0] for key, values in urllib.parse.parse_qs(body.decode()).items()}
                part = form["jwt"].split(".")[1]
                audience = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["aud"]
                if form["client_id"] in live.scopes and audience == "audience-" + form["client_id"]:
                    status, value = 200, {"access_token": form["client_id"], "token_type": "Bearer", "expires_in": 3600}
                else:
                    status, value = 401, {"message": "invalid identity token"}
            elif url.path.startswith("/api/v2/tailnet/-/") and bearer in live.scopes:
                status, value = live.answer(bearer, self.command, url.path.removeprefix("/api/v2/tailnet/-/"), body)
            data = value.encode() if isinstance(value, str) else json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_DELETE = reply

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def bootstrap_scopes(identity):
    """The scopes that sf-bootstrap.sh tailscale really asks for."""
    spec = importlib.util.spec_from_file_location("bootstrap", TOOLS.parent / "bootstrap/bootstrap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Bootstrap.ts_scopes(identity)


class Check:
    def __init__(self, providers, root):
        self.providers, self.root, self.failure = Path(providers).resolve(), root, ""
        self.live = Tailnet()
        self.live.identity("plan", bootstrap_scopes("plan"))
        self.live.identity("production", bootstrap_scopes("deploy"))
        subscription, tenant = (str(uuid.uuid5(uuid.NAMESPACE_DNS, name + ".example.test")) for name in ("vault", "tenant"))
        backend = dict(storage_account_name="examplestate", resource_group_name="rg-example-vault", subscription_id=subscription,
                       tenant_id=tenant, key="tailnet.tfstate")
        self.files = {
            "bootstrap.json": {"backends": {"tailnet": backend}},
            "config/targets/a.json": {"status": "active", "tenant": tenant},
            "config/instance.tfvars.json": {"vault_subscription_id": subscription, "vault_tenant_id": tenant, "targets": {"a": {}},
                                            "tailnet_operator_login": OPERATOR, "non_operator_login": None, "mode": "baseline",
                                            "hardening_applied": False, "isolation_destinations": ["tag:pc-deployer:22"]},
            "config/tailnet/federation.json": {name: {"client_id": name, "audience": "audience-" + name, "environment": name,
                                                      "job_workflow_ref": REF} for name in ("plan", "production")}}

    def terraform(self, directory, *args, target, identity, side="target"):
        """terraform.tf without the Azure session: a local state file and the installed provider."""
        if args[0] == "init":
            path = json.dumps(str(self.root / "tailnet.tfstate"))
            (Path(directory) / "backend_override.tf").write_text('terraform {\n  backend "local" {\n    path = ' + path + "\n  }\n}\n")
            args = ("init", "-input=false", "-plugin-dir=" + str(self.providers))
        result = subprocess.run(["terraform", "-chdir=" + str(directory), *args, *(["-no-color"] if args[0] != "output" else [])],
                                capture_output=True, text=True)
        if result.returncode:
            self.failure = result.stderr
            raise context.WorkflowError("terraform-failed", "saved plan operation")
        return result.stdout

    def load(self, path):
        if path not in self.files:
            raise config.ConfigMissing("configuration absent: " + path)
        return copy.deepcopy(self.files[path])

    def read_file(self, sha, path):
        value = self.files[path]
        return value.encode("ascii") if isinstance(value, str) else json.dumps(value).encode("ascii")

    def changes(self):
        """What ph-plan does with the tailnet stack, under the plan identity: {address: change} without the no-ops."""
        variables, imports = deploy.tailnet_variables(issue_join_key=False)
        with plan.tailnet_environment(), plan.stack_copy("tailnet") as directory:
            (directory / "imports.tf").write_text(imports, encoding="ascii")
            plan.init(directory, "tailnet", "a", "vault")
            result = plan.saved(directory, variables, "a", "vault")
            try:
                terraform._guard(result)
                return {r["address"]: r["change"] for r in result.data["resource_changes"] if r["change"]["actions"] != ["no-op"]}
            finally:
                result.close()

    def refused(self, text, call, *, without):
        """call must refuse with text while the plan identity lacks one of its scopes."""
        before = self.live.scopes["plan"]
        self.live.scopes["plan"] = [s for s in before if s != without]
        try:
            call()
        except context.WorkflowError as exc:
            assert text in str(exc) + self.failure, f"expected {text!r} without {without}, got: {exc}\n{self.failure}"
        else:
            raise AssertionError("no refusal without " + without)
        finally:
            self.live.scopes["plan"], self.failure = before, ""

    def run(self):
        live = self.live
        self.step("import: a missing scope is named, never imported as a wrong value")
        self.refused("sf-bootstrap.sh tailscale", tailnet.live_read, without="dns:read")
        live.leave_out = True
        self.refused("feature_settings:read", tailnet.live_read, without="feature_settings:read")
        self.refused("networking_settings:read", tailnet.live_read, without="networking_settings:read")
        live.leave_out = False

        self.step("import: every live value comes back, and the second plan has no diff")
        baseline = tailnet.live_read()
        assert baseline.policy == LIVE_POLICY, "the policy bytes changed"
        assert baseline.manifest["settings"] == IMPORTED, baseline.manifest["settings"]
        tailnet.lint(baseline.policy, baseline.data, baseline.policy, OPERATOR)
        assert live.writes == [], live.writes
        self.files.update({"config/tailnet/policy.hujson": baseline.policy, "config/tailnet/import.json": baseline.manifest})
        assert self.changes() == {}, "the baseline pull request has a diff"

        self.step("hardening: the plan changes the policy and the editor lock only")
        self.files["config/instance.tfvars.json"].update(mode="hardening", hardening_applied=True)
        self.files["config/tailnet/policy.hujson"] = HARDENED_POLICY
        changes = self.changes()
        assert changes.pop("module.tailnet.terraform_data.join_generation[0]")["actions"] == ["create"]
        assert {address: change["actions"] for address, change in changes.items()} == {
            "module.tailnet.tailscale_acl.this": ["update"], "module.tailnet.tailscale_tailnet_settings.this": ["update"]}, changes

        self.step("first deploy: apply, read-back and join key")
        job = deploy.Job("a", "ph-deploy.yml")
        deploy.policy_lint(job)
        deploy.apply_tailnet(job, first_install=True)
        assert live.policy == HARDENED_POLICY and job.applied_policy_sha256 == hashlib.sha256(live.policy.encode()).hexdigest()
        deploy.join_key(job, RECIPIENT)
        # Terraform writes the policy and the editor lock in any order; the key always comes after both.
        hardened = [("production", "acl"), ("production", {"aclsExternallyManagedOn": True})]
        assert live.writes in ([*hardened, ("production", "key")], [*reversed(hardened), ("production", "key")]), live.writes

        self.step("ph-plan while the state holds the join key")
        self.refused("Failed to fetch key", self.changes, without="auth_keys:read")
        assert {address: change["actions"] for address, change in self.changes().items()} == {KEY_ADDRESS: ["delete"]}

        self.step("second deploy: the key leaves the state, and nothing else changes")
        deploy.apply_tailnet(job)
        deploy.verify_applied_policy(job)
        assert live.keys == {} and live.writes[3:] == [("production", "key deleted")], live.writes
        assert self.changes() == {}

        self.step("self-tests 5 and 6: a plan with the scopes, and a refusal without them")
        transport = selftest.Transport("a")
        assert [selftest.evaluate([number], transport)[number][0] for number in (5, 6)] == ["pass", "pass"], self.failure
        for text, scope in (("Failed to fetch tailnet settings", "feature_settings:read"), ("Failed to fetch ACL", "policy_file:read")):
            self.refused(text, lambda: transport.tailnet_plan(issue_join_key=False, environment="plan"), without=scope)
        live.leave_out, scopes = True, live.scopes["plan"]
        for scope, setting in (("feature_settings:read", "devices_approval_on"), ("networking_settings:read", "https_enabled"),
                               ("logs:network:read", "network_flow_logging_on")):
            live.scopes["plan"] = [s for s in scopes if s != scope]
            result, reason = selftest.evaluate([6], transport)[6]
            assert result == "fail" and setting in reason, (scope, result, reason)
        live.leave_out, live.scopes["plan"] = False, scopes

        self.step("least privilege: every scope is needed")
        for name, companions in COMPANIONS.items():
            idle = {s for s in live.scopes[name] if s not in live.used[name] and s + ":read" not in live.used[name]}
            assert idle == companions, f"{name}: no request needed {sorted(idle)}, expected {sorted(companions)}"

    def step(self, text):
        print("tailnet provider check: " + text, flush=True)


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    with tempfile.TemporaryDirectory(prefix="sf-tailnet-provider-") as directory:
        root = Path(directory)
        check = Check(sys.argv[1], root)
        age = root / "sf-bin/age"
        age.parent.mkdir()
        age.write_text('#!/bin/sh\n[ "$1" = --version ] && { echo v1.2.1; exit; }\necho age-encryption.org/v1; sha256sum\n')
        age.chmod(0o755)
        server = serve(check.live)
        url = f"http://127.0.0.1:{server.server_port}"
        environment = {key: value for key, value in os.environ.items() if not key.startswith(("TAILSCALE_", "TF_", "OAUTH_", "IDENTITY_TOKEN"))}
        environment.update(RUNNER_TEMP=directory, TAILSCALE_BASE_URL=url, ACTIONS_ID_TOKEN_REQUEST_URL=url + "/oidc?api-version=2",
                           ACTIONS_ID_TOKEN_REQUEST_TOKEN="fixture-request", CHECKPOINT_DISABLE="1")
        try:
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(terraform, "tf", check.terraform), \
                    mock.patch.object(config, "load", check.load), mock.patch.object(plan, "read_file", check.read_file), \
                    mock.patch.object(context, "trusted_config_sha", lambda: SHA), \
                    mock.patch.object(selfref, "verify", lambda: {"workflow_ref": REF}):
                check.run()
        except Exception:
            print(check.failure, file=sys.stderr)
            raise
        finally:
            server.shutdown()
    print("tailnet provider check: passed")


if __name__ == "__main__":
    main()
