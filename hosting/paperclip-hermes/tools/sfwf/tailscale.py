"""Issue 83 P-U: delete the recorded tailnet devices of a destroyed target (dormant behind teardown.DEVICE_DELETE).

The first install records the node that sfctl join-tailnet reports (deploy.record_tailnet_node, receipts
tailnet-node-<vmGuid>.json, mint); for a rebuilt VM, ph-deploy's re-authorization records it. A destroy deletes exactly
those nodes, never a device found by hostname, and only after it has verified each one: the node ID, tag:pcpilot, the
recorded DNS name, and the target's own host name from the reviewed configuration, because the record holds what a host
reported about itself (issue 125). "deleted" means every recorded node was read back absent.

ph-teardown mode=probe-device runs the same exchange, reads and checks under the same identity and deletes nothing.

The access token comes from a Tailscale workload identity federation exchange of a GitHub OIDC token with the
production federation's audience. The token, the OIDC JWT and the bearer header never reach argv, stdout, alerts,
records or exception text; every failure is a fixed string.

Interfaces and live assumptions (live probe Q-F under the production credential):
https://tailscale.com/api (POST /api/v2/oauth/token-exchange with client_id and jwt, read access_token;
GET and DELETE /api/v2/device/{deviceId}, fields nodeId, name, hostname and tags)
https://tailscale.com/docs/concepts/machine-names (the machine name comes from the OS host name; a second machine of the
same name gets a number)
https://docs.python.org/3/library/urllib.request.html#urllib.request.HTTPRedirectHandler
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from . import claims, config, deploy

API = "https://api.tailscale.com/api/v2"
TOKEN_EXCHANGE = API + "/oauth/token-exchange"
TIMEOUT = 30
TAG = "tag:pcpilot"
RECORD = re.compile(r"tailnet-node-([A-Za-z0-9_-]{1,255})\.json")
REASONS = ("no-node-record", "device-unverified", "delete-refused", "delete-unverified", "helper-failed")


class TailscaleError(Exception):
    """A fixed reason; never a token, URL or response body."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never send a bearer token or a JWT to a second hop.
        return None


def _open(request):
    """(status, parsed JSON or None); HTTP errors return their status. Anything else raises TailscaleError."""
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=TIMEOUT) as response:
            status, data = response.status, response.read(1048577)
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        return status, None
    except Exception:
        raise TailscaleError("request-failed") from None
    if len(data) > 1048576:
        raise TailscaleError("request-failed")
    try:
        return status, json.loads(data) if data else None
    except ValueError:
        return status, None


def _exchange():
    """(status, parsed body) of the exchange of a GitHub OIDC token under the production federation; the body is secret."""
    client_id, audience = deploy.tailnet_federation()
    try:
        jwt = claims.request_token(audience=audience)
        body = urllib.parse.urlencode({"client_id": client_id, "jwt": jwt}).encode("ascii")
        del jwt
        request = urllib.request.Request(TOKEN_EXCHANGE, data=body, method="POST",
                                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        del body
        return _open(request)
    except Exception:
        raise TailscaleError("token-exchange-failed") from None


def _token(status, value):
    token = value.get("access_token") if status == 200 and isinstance(value, dict) else None
    if not isinstance(token, str) or not token:
        raise TailscaleError("token-exchange-failed")
    return token


def access_token():
    """A Tailscale API access token for the production federation."""
    return _token(*_exchange())


def _device_url(node_id):
    if not isinstance(node_id, str) or not re.fullmatch(deploy.TAILNET_NODE_ID, node_id):
        raise TailscaleError("node-id-invalid")
    return API + "/device/" + urllib.parse.quote(node_id, safe="")


def _read(node_id, token):
    return _open(urllib.request.Request(_device_url(node_id), headers={"Authorization": "Bearer " + token}))


def device(node_id, token):
    """The device as a dict on 200, None on 404; anything else raises a fixed error."""
    status, value = _read(node_id, token)
    if status == 404:
        return None
    if status != 200 or not isinstance(value, dict):
        raise TailscaleError("device-read-failed")
    return value


def delete(node_id, token):
    url = _device_url(node_id)
    status, _ = _open(urllib.request.Request(url, method="DELETE", headers={"Authorization": "Bearer " + token}))
    if not 200 <= status < 300:
        raise TailscaleError("device-delete-failed")


def recorded_nodes(target):
    """Every tailnet-node record of the target as (vm GUID, node ID, DNS name), validated; None when any is malformed."""
    nodes = []
    for name in deploy.record_names(target):
        if not name.startswith("tailnet-node-"):
            continue
        match = RECORD.fullmatch(name)
        if not match:
            return None
        value = deploy.read_record(target, name)
        node_id, dns_name = value.get("node_id"), value.get("dns_name")
        if (value.get("vm_id") != match.group(1) or not isinstance(node_id, str)
                or not re.fullmatch(deploy.TAILNET_NODE_ID, node_id) or not isinstance(dns_name, str)
                or not re.fullmatch(deploy.TAILNET_DNS_NAME, dns_name)):
            return None
        nodes.append((match.group(1), node_id, dns_name))
    return nodes


def _host_name(target):
    name = config.load("config/host-" + target + ".tfvars.json").get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", name.lower()):
        raise ValueError()
    return name.lower()


def expected_host(target):
    """The machine name that the target's device must have: its VM name, from the reviewed host configuration.

    The host module names the VM so, the VM module makes that the computer name, and join-tailnet passes no --hostname.
    A name that another target also has binds nothing. A device that a move cutover renames (issues 97 to 99) no longer
    matches, so it is left to the operator.
    """
    try:
        expected = _host_name(target)
        for other in config.instance()["targets"].keys() - {target}:
            try:
                if _host_name(other) == expected:
                    raise ValueError()
            except config.ConfigMissing:
                continue
        return expected
    except (config.ConfigError, KeyError, TypeError, ValueError, AttributeError):
        raise TailscaleError("host-name-unproven") from None


def _checks(value, node_id, dns_name, expected):
    """{check: passed}. Every one must pass: the record's values, the tag, and the two that no record can choose.

    The label of the DNS name may end in the number that Tailscale adds while an older device holds the name. The host
    name must then still match exactly, so that target "demo" never accepts the device of target "demo-1".
    """
    value = value if isinstance(value, dict) else {}
    tags, name, hostname = value.get("tags"), value.get("name"), value.get("hostname")
    return {"nodeId": value.get("nodeId") == node_id, "name": name == dns_name,
            "hostname": isinstance(hostname, str) and hostname.lower() == expected,
            TAG: isinstance(tags, list) and TAG in tags,
            "target name": isinstance(name, str) and re.fullmatch(re.escape(expected) + r"(-[0-9]+)?", name.split(".")[0]) is not None}


def delete_recorded(target, vm_guid):
    """(result, deleted). The result is "deleted" when every recorded node is confirmed absent and one of them is
    vm_guid's; else one fixed REASONS value. deleted holds the DNS names that nobody must look for: those that this call
    deleted and read back absent, and those that were absent before. A name can pass to a newer device, so a name that was
    absent before counts only when vm_guid has a record and no device that is still there has that name.

    vm_guid is the destroyed VM's. A rebuilt VM whose join recorded no node leaves only older records: those nodes are
    still deleted, but the destroyed VM's own device was never checked, so the result is "no-node-record".
    """
    nodes = recorded_nodes(target)
    if nodes is None:
        return "device-unverified", ()
    if not nodes:
        return "no-node-record", ()
    own, deleted = any(guid == vm_guid for guid, _, _ in nodes), []
    try:
        expected = expected_host(target)
    except TailscaleError:
        return "device-unverified", ()
    try:
        token = access_token()
    except TailscaleError:
        return "helper-failed", ()
    try:
        present, absent = [], []
        for _, node_id, dns_name in nodes:
            try:
                value = device(node_id, token)
            except TailscaleError:
                return "device-unverified", ()
            if value is None:
                absent.append(dns_name)
                continue
            if not all(_checks(value, node_id, dns_name, expected).values()):
                return "device-unverified", ()
            present.append((node_id, dns_name))
        if own:
            deleted.extend(name for name in absent if name not in [dns_name for _, dns_name in present])
        for node_id, dns_name in present:
            try:
                delete(node_id, token)
            except TailscaleError:
                return "delete-refused", tuple(deleted)
            try:
                if device(node_id, token) is not None:
                    return "delete-unverified", tuple(deleted)
            except TailscaleError:
                return "delete-unverified", tuple(deleted)
            deleted.append(dns_name)
        return "deleted" if own else "no-node-record", tuple(deleted)
    finally:
        del token


def probe(target, vm_guid, line):
    """Live probe Q-F, the part that only reads: the exchange and the checks of delete_recorded, for the running host.

    vm_guid is the live VM's, or None. line gets status codes, field names and true or false, never a token, a URL or a
    response body. It refuses unless the live VM's recorded node passes every check.
    """
    def failed(what):
        return deploy.refused("tailnet-probe-failed", what + "; the probe changed nothing")
    try:
        status, value = _exchange()
    except TailscaleError:
        raise failed("the token exchange got no answer") from None
    fields = sorted(key for key in value if re.fullmatch(r"[A-Za-z_]{1,40}", key)) if isinstance(value, dict) else []
    line("token exchange: HTTP " + str(status) + "; fields: " + (", ".join(fields) or "none"))
    try:
        token = _token(status, value)
    except TailscaleError:
        raise failed("the token exchange gave no token") from None
    finally:
        del value
    try:
        nodes = recorded_nodes(target)
        if nodes is None:
            raise failed("a tailnet-node record is malformed")
        try:
            expected = expected_host(target)
        except TailscaleError:
            raise failed("the host configuration does not give this target a machine name of its own") from None
        passed = None
        for number, (guid, node_id, dns_name) in enumerate(nodes, 1):
            label = "node " + str(number) + (" (the live VM)" if guid == vm_guid else " (an earlier VM)")
            try:
                status, value = _read(node_id, token)
            except TailscaleError:
                status, value = "no answer", None
            checks = _checks(value, node_id, dns_name, expected) if status == 200 else {}
            line(label + ": HTTP " + str(status) + "".join("; " + key + ": " + str(ok).lower() for key, ok in checks.items()))
            if guid == vm_guid:
                passed = bool(checks) and all(checks.values())
        if passed is None:
            raise deploy.refused("tailnet-probe-inconclusive", "the running VM has no tailnet-node record; the probe changed nothing")
        if not passed:
            raise failed("the running VM's recorded device did not pass every check")
    finally:
        del token
    line("tailnet probe: passed; nothing was changed, and the right to delete was not tested")
