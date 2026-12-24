#!/usr/bin/env python3
"""Create the Entra app that protects the budget webhook, once per target tenant. Dry-run unless --apply.

Steps and reasons: https://learn.microsoft.com/en-us/azure/azure-monitor/alerts/action-groups#configure-authentication-for-secure-webhook
Run it signed in with `az login --tenant TENANT` as an Application Administrator. It can be run again: it reuses the
app, role and assignment that exist, adds only what is missing, and never adds an owner or a credential.
"""

import argparse
import json
import re
import subprocess
import sys
import uuid

GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ROLE = "ActionGroupsSecureWebhook"
GRAPH = "https://graph.microsoft.com/v1.0/"


class Refusal(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def az(*args):
    result = subprocess.run(["az", *args, "--only-show-errors", "--output", "json"], capture_output=True, text=True, check=False)
    require(result.returncode == 0, "az " + " ".join(args[:3]) + " failed: " + result.stderr.strip()[:500])
    return json.loads(result.stdout) if result.stdout.strip() else None


def only(values, what):
    require(isinstance(values, list) and len(values) <= 1, "more than one " + what + "; remove the wrong one by hand")
    return values[0] if values else None


def service_principal(app_id, what):
    return only(az("ad", "sp", "list", "--filter", f"appId eq '{app_id}'"), what + " service principal")


def run(args):
    name = f"sf-{args.prefix}-budget-webhook"
    account = az("account", "show")
    require(account.get("tenantId", "").lower() == args.tenant, "az is signed in to another tenant; run az login --tenant " + args.tenant)
    app = only(az("ad", "app", "list", "--filter", f"displayName eq '{name}'"), "app named " + name)
    if app is not None:
        require(not app.get("passwordCredentials") and not app.get("keyCredentials"), name + " has a credential, which it must not have")
        require((app.get("api") or {}).get("requestedAccessTokenVersion") in (None, 1),
                name + " asks for version 2 tokens; the Logic App accepts only version 1")
        require(app.get("identifierUris") in (None, [], ["api://" + app["appId"]]),
                name + " has other identifier URIs, which --apply would remove; check who uses the app")
    if not args.apply:
        print("DRY-RUN: " + ("reuse" if app else "create") + f" {name}, set its api:// identifier, add the app role {ROLE}, and "
              "assign that role to Azure Monitor. Nothing was changed; add --apply.")
        return
    if app is None:
        app = az("ad", "app", "create", "--display-name", name, "--sign-in-audience", "AzureADMyOrg")
    app_id, object_id = app["appId"], app["id"]
    require(re.fullmatch(GUID, app_id) and re.fullmatch(GUID, object_id), "az returned an unexpected app")
    uri = "api://" + app_id
    if app.get("identifierUris") != [uri]:
        az("ad", "app", "update", "--id", app_id, "--identifier-uris", uri)
    roles = [role for role in app.get("appRoles") or [] if role.get("value") == ROLE]
    role = only(roles, "app role " + ROLE)
    if role is None:
        role = dict(allowedMemberTypes=["Application"], description="Azure Monitor action groups", displayName=ROLE,
                    isEnabled=True, value=ROLE, id=str(uuid.uuid4()))
        az("ad", "app", "update", "--id", app_id, "--app-roles", json.dumps([*(app.get("appRoles") or []), role]))
    own = service_principal(app_id, name) or az("ad", "sp", "create", "--id", app_id)
    monitor = (service_principal(args.monitor_application_id, "Azure Monitor")
               or az("ad", "sp", "create", "--id", args.monitor_application_id))
    assignments = GRAPH + f"servicePrincipals/{monitor['id']}/appRoleAssignments"
    granted = (az("rest", "--method", "GET", "--uri", assignments) or {}).get("value", [])
    if not any(item.get("resourceId") == own["id"] and item.get("appRoleId") == role["id"] for item in granted):
        az("rest", "--method", "POST", "--uri", assignments, "--headers", "Content-Type=application/json", "--body",
           json.dumps(dict(principalId=monitor["id"], resourceId=own["id"], appRoleId=role["id"])))
    check = az("ad", "app", "show", "--id", app_id)
    require(check.get("identifierUris") == [uri] and any(item.get("value") == ROLE for item in check.get("appRoles") or []),
            "readback differs; wait a minute and run the same command again")
    print("Put this in config/host-<target>.tfvars.json:")
    print('"alert_application": ' + json.dumps(dict(object_id=object_id, identifier_uri=uri,
                                                    monitor_application_id=args.monitor_application_id)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tenant", required=True, type=str.lower, help="the target tenant ID")
    parser.add_argument("--prefix", required=True, help="the instance prefix")
    parser.add_argument("--monitor-application-id", required=True, type=str.lower,
                        help="the fixed AzNS AAD Webhook application ID, copied from Microsoft's secure webhook page")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        require(re.fullmatch(GUID, args.tenant), "--tenant must be a GUID")
        require(re.fullmatch(GUID, args.monitor_application_id), "--monitor-application-id must be a GUID")
        require(re.fullmatch(r"[a-z0-9]{1,17}", args.prefix), "--prefix must be the instance prefix")
        run(args)
    except (Refusal, KeyError, TypeError, ValueError) as error:
        print("REFUSED: " + (str(error) if isinstance(error, Refusal) else "unexpected az output"), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
