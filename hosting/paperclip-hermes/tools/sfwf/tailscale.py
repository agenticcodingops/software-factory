"""Issue 83 P-U: delete the recorded tailnet devices of a destroyed target (dormant behind teardown.DEVICE_DELETE).

The first install records the node that sfctl join-tailnet reports (deploy.record_tailnet_node, receipts
tailnet-node-<vmGuid>.json, mint); for a rebuilt VM, ph-deploy's re-authorization records it. A destroy deletes exactly those nodes, never a device found by hostname, and only
after it has verified each one: the node ID, tag:pcpilot and the recorded DNS name. "deleted" means every recorded
node was read back absent.

The access token comes from a Tailscale workload identity federation exchange of a GitHub OIDC token with the
production federation's audience. The token, the OIDC JWT and the bearer header never reach argv, stdout, alerts,
records or exception text; every failure is a fixed string.

Interfaces and live assumptions (live probe Q-F under the production credential):
https://tailscale.com/api (POST /api/v2/oauth/token-exchange with client_id and jwt, read access_token;
GET and DELETE /api/v2/device/{deviceId}, fields nodeId, name and tags)
https://docs.python.org/3/library/urllib.request.html#urllib.request.HTTPRedirectHandler
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from . import claims, deploy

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


def access_token():
    """Exchange a GitHub OIDC token for a Tailscale API access token under the production federation."""
    client_id, audience = deploy.tailnet_federation()
    try:
        jwt = claims.request_token(audience=audience)
        body = urllib.parse.urlencode({"client_id": client_id, "jwt": jwt}).encode("ascii")
        del jwt
        request = urllib.request.Request(TOKEN_EXCHANGE, data=body, method="POST",
                                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        del body
        status, value = _open(request)
        del request
        token = value.get("access_token") if status == 200 and isinstance(value, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError()
        return token
    except Exception:
        raise TailscaleError("token-exchange-failed") from None


def _device_url(node_id):
    if not isinstance(node_id, str) or not re.fullmatch(deploy.TAILNET_NODE_ID, node_id):
        raise TailscaleError("node-id-invalid")
    return API + "/device/" + urllib.parse.quote(node_id, safe="")


def device(node_id, token):
    """The device as a dict on 200, None on 404; anything else raises a fixed error."""
    url = _device_url(node_id)
    status, value = _open(urllib.request.Request(url, headers={"Authorization": "Bearer " + token}))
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


def _verified(value, node_id, dns_name):
    tags = value.get("tags")
    return value.get("nodeId") == node_id and isinstance(tags, list) and TAG in tags and value.get("name") == dns_name


def delete_recorded(target, vm_guid):
    """"deleted" when every recorded node is confirmed absent and one of them is vm_guid's; else one fixed REASONS value.

    vm_guid is the destroyed VM's. A rebuilt VM whose join recorded no node leaves only older records: those nodes are
    still deleted, but the destroyed VM's own device was never checked, so the result is "no-node-record".
    """
    nodes = recorded_nodes(target)
    if nodes is None:
        return "device-unverified"
    if not nodes:
        return "no-node-record"
    own = any(guid == vm_guid for guid, _, _ in nodes)
    try:
        token = access_token()
    except TailscaleError:
        return "helper-failed"
    try:
        present = []
        for _, node_id, dns_name in nodes:
            try:
                value = device(node_id, token)
            except TailscaleError:
                return "device-unverified"
            if value is None:
                continue
            if not _verified(value, node_id, dns_name):
                return "device-unverified"
            present.append(node_id)
        for node_id in present:
            try:
                delete(node_id, token)
            except TailscaleError:
                return "delete-refused"
            try:
                if device(node_id, token) is not None:
                    return "delete-unverified"
            except TailscaleError:
                return "delete-unverified"
        return "deleted" if own else "no-node-record"
    finally:
        del token
