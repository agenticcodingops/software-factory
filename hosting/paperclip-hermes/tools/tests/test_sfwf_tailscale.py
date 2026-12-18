"""Issue 83 P-U: the Tailscale device-delete client against a local http.server (brief 6.8 item 4, acceptance F)."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from unittest import mock
import urllib.parse
import uuid

from test_sfwf_stdlib import TOOLS  # sets sys.path for sfwf; the module must run on its own
from sfwf import claims, context, deploy, tailscale

TARGET = "demo"
CLIENT_ID = "client-example"
AUDIENCE = "api://example-audience"
JWT = "header.payload.signature-fixture"
ACCESS = "access-token-fixture"


def guid(n):
    return str(uuid.UUID(int=n))


def node_record(n, node_id=None, dns_name=None):
    return {"vm_id": guid(n), "node_id": node_id or "nExample" + str(n) + "CNTRL",
            "dns_name": dns_name or "example" + str(n) + ".example.ts.net", "run_id": "100", "attempt": "1"}


def device(record, **changes):
    value = {"id": "1234", "nodeId": record["node_id"], "name": record["dns_name"], "hostname": "example",
             "tags": ["tag:pcpilot"]}
    value.update(changes)
    return value


class TailscaleTestCase(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.devices = {}  # node ID -> device JSON (present) ; absent when missing
        self.token_response = (200, {"access_token": ACCESS, "token_type": "Bearer", "expires_in": 3600})
        self.overrides = {}  # (method, node ID) -> list of status codes, consumed in order
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                self.handle_request()

            def do_DELETE(self):
                self.handle_request()

            def reply(self, code, value=None, headers=()):
                self.send_response(code)
                for key, item in headers:
                    self.send_header(key, item)
                body = json.dumps(value if value is not None else {}).encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_request(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)).decode()
                outer.calls.append((self.command, self.path, data, dict(self.headers)))
                if self.path == "/redirected":
                    return self.reply(200, {"access_token": ACCESS})
                if self.command == "POST" and self.path == "/api/v2/oauth/token-exchange":
                    code, value = outer.token_response
                    if code in (301, 302, 307):
                        return self.reply(code, {}, (("Location", outer.base + "/redirected"),))
                    return self.reply(code, value)
                prefix = "/api/v2/device/"
                if not self.path.startswith(prefix):
                    return self.reply(400)
                node = urllib.parse.unquote(self.path[len(prefix):])
                queued = outer.overrides.get((self.command, node))
                if queued:
                    code = queued.pop(0)
                    if code in (301, 302, 307):
                        return self.reply(code, {}, (("Location", outer.base + "/redirected"),))
                    if code != 0:
                        return self.reply(code, {"message": "fixture " + ACCESS})
                if self.command == "GET":
                    if node in outer.devices:
                        return self.reply(200, outer.devices[node])
                    return self.reply(404, {"message": "not found"})
                if self.command == "DELETE":
                    outer.devices.pop(node, None)
                    return self.reply(200, {})
                return self.reply(405)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:" + str(self.server.server_port)
        self.requested = []
        for patch in (mock.patch.object(tailscale, "API", self.base + "/api/v2"),
                      mock.patch.object(tailscale, "TOKEN_EXCHANGE", self.base + "/api/v2/oauth/token-exchange"),
                      mock.patch.object(tailscale, "TIMEOUT", 5),
                      mock.patch.object(deploy, "tailnet_federation", lambda: (CLIENT_ID, AUDIENCE)),
                      mock.patch.object(claims, "request_token", self.request_token)):
            patch.start()
            self.addCleanup(patch.stop)
        self.records = {}

    def request_token(self, audience=claims.AUDIENCE):
        self.requested.append(audience)
        return JWT

    def use_records(self, *records, extra=()):
        self.records = {"tailnet-node-" + record["vm_id"] + ".json": record for record in records}
        names = sorted(self.records) + list(extra)
        for patch in (mock.patch.object(deploy, "record_names", lambda target: list(names)),
                      mock.patch.object(deploy, "read_record", lambda target, short: dict(self.records[short]))):
            patch.start()
            self.addCleanup(patch.stop)

    def methods(self):
        return [(method, path) for method, path, _, _ in self.calls]

    def assert_no_secret(self, text):
        for secret in (ACCESS, JWT):
            self.assertNotIn(secret, text)


class AccessTokenTests(TailscaleTestCase):
    def test_exchange_posts_client_id_and_jwt(self):
        token = tailscale.access_token()
        self.assertEqual(token, ACCESS)
        self.assertEqual(self.requested, [AUDIENCE])
        [(method, path, body, headers)] = self.calls
        self.assertEqual((method, path), ("POST", "/api/v2/oauth/token-exchange"))
        self.assertEqual(urllib.parse.parse_qs(body), {"client_id": [CLIENT_ID], "jwt": [JWT]})
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertNotIn("Authorization", headers)
        self.assertNotIn(JWT, path)

    def test_exchange_failures_are_fixed_errors(self):
        for name, response in (("401", (401, {"message": "bad " + JWT})), ("500", (500, {})),
                               ("missing token", (200, {"token_type": "Bearer"})), ("empty token", (200, {"access_token": ""})),
                               ("not a dict", (200, [ACCESS])), ("redirect", (302, {}))):
            with self.subTest(name):
                self.calls.clear()
                self.token_response = response
                with self.assertRaises(tailscale.TailscaleError) as caught:
                    tailscale.access_token()
                self.assertEqual(str(caught.exception), "token-exchange-failed")
                self.assertIsNone(caught.exception.__cause__)
                self.assert_no_secret(repr(caught.exception))
                self.assertNotIn(("POST", "/redirected"), self.methods())
                self.assertNotIn(("GET", "/redirected"), self.methods())


class DeviceTests(TailscaleTestCase):
    def test_device_get_and_absent(self):
        record = node_record(1)
        self.devices[record["node_id"]] = device(record)
        self.assertEqual(tailscale.device(record["node_id"], ACCESS)["nodeId"], record["node_id"])
        self.assertIsNone(tailscale.device("nAbsentCNTRL", ACCESS))
        for method, path, _, headers in self.calls:
            self.assertEqual(headers["Authorization"], "Bearer " + ACCESS)
            self.assertNotIn(ACCESS, path)

    def test_device_errors_hide_the_bearer(self):
        record = node_record(1)
        self.devices[record["node_id"]] = device(record)
        for code in (401, 403, 500, 302):
            with self.subTest(code):
                self.calls.clear()
                self.overrides[("GET", record["node_id"])] = [code]
                with self.assertRaises(tailscale.TailscaleError) as caught:
                    tailscale.device(record["node_id"], ACCESS)
                self.assertEqual(str(caught.exception), "device-read-failed")
                self.assertIsNone(caught.exception.__cause__)
                self.assert_no_secret(repr(caught.exception))
                self.assertEqual(self.methods(), [("GET", "/api/v2/device/" + record["node_id"])])
        with self.subTest("delete refused"):
            self.overrides[("DELETE", record["node_id"])] = [403]
            with self.assertRaises(tailscale.TailscaleError) as caught:
                tailscale.delete(record["node_id"], ACCESS)
            self.assertEqual(str(caught.exception), "device-delete-failed")
            self.assert_no_secret(repr(caught.exception))

    def test_malformed_node_id_refused_before_any_request(self):
        for value in ("../x", "", "n/x", "n x", "n" * 65, None, 7):
            with self.subTest(value=value):
                for call in (tailscale.device, tailscale.delete):
                    with self.assertRaises(tailscale.TailscaleError):
                        call(value, ACCESS)
        self.assertEqual(self.calls, [])


class DeleteRecordedTests(TailscaleTestCase):
    def test_no_records_means_no_request(self):
        self.use_records(extra=["install-" + guid(1) + ".json"])
        self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "no-node-record")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.requested, [])

    def test_verified_delete(self):
        record = node_record(1)
        self.use_records(record)
        self.devices[record["node_id"]] = device(record)
        self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "deleted")
        path = "/api/v2/device/" + record["node_id"]
        self.assertEqual(self.methods(), [("POST", "/api/v2/oauth/token-exchange"), ("GET", path), ("DELETE", path), ("GET", path)])
        self.assertEqual(self.devices, {})

    def test_absent_device_is_deleted_without_a_delete(self):
        record = node_record(1)
        self.use_records(record)
        self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "deleted")
        self.assertEqual([m for m, _ in self.methods()], ["POST", "GET"])

    def test_unverified_device_is_not_deleted(self):
        record = node_record(1)
        for name, changes in (("tag", {"tags": ["tag:other"]}), ("no tags", {"tags": None}), ("name", {"name": "other.example.ts.net"}),
                              ("node id", {"nodeId": "nOtherCNTRL"}), ("not a dict", None)):
            with self.subTest(name):
                self.calls.clear()
                self.use_records(record)
                self.devices = {record["node_id"]: device(record, **changes) if changes is not None else [1]}
                self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "device-unverified")
                self.assertNotIn("DELETE", [m for m, _ in self.methods()])
                self.assertIn(record["node_id"], self.devices)

    def test_read_and_delete_failures(self):
        record = node_record(1)
        for name, overrides, expected in ((("GET 403"), {("GET", record["node_id"]): [403]}, "device-unverified"),
                                          (("GET 500"), {("GET", record["node_id"]): [500]}, "device-unverified"),
                                          (("DELETE 403"), {("DELETE", record["node_id"]): [403]}, "delete-refused"),
                                          (("DELETE 500"), {("DELETE", record["node_id"]): [500]}, "delete-refused"),
                                          (("readback 200"), {("DELETE", record["node_id"]): [204]}, "delete-unverified"),
                                          (("readback 500"), {("GET", record["node_id"]): [0, 500]}, "delete-unverified")):
            with self.subTest(name):
                self.calls.clear()
                self.use_records(record)
                self.devices = {record["node_id"]: device(record)}
                self.overrides = overrides
                self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), expected)

    def test_token_failure_is_helper_failed(self):
        record = node_record(1)
        self.use_records(record)
        self.token_response = (403, {})
        self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "helper-failed")
        self.assertEqual([m for m, _ in self.methods()], ["POST"])

    def test_malformed_record_refused_before_any_request(self):
        for name, record, extra in (("node id", node_record(1, node_id="../x"), ()),
                                    ("dns name", node_record(1, dns_name="example.example.com"), ()),
                                    ("vm id", dict(node_record(1), vm_id=guid(2)), ()),
                                    ("name pattern", None, ("tailnet-node-../x.json",))):
            with self.subTest(name):
                self.calls.clear()
                if record is None:
                    self.use_records(node_record(1), extra=extra)
                elif name == "vm id":
                    self.records = {}
                    names = ["tailnet-node-" + guid(1) + ".json"]
                    for patch in (mock.patch.object(deploy, "record_names", lambda target: list(names)),
                                  mock.patch.object(deploy, "read_record", lambda target, short: dict(record))):
                        patch.start()
                        self.addCleanup(patch.stop)
                else:
                    self.use_records(record)
                self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "device-unverified")
                self.assertEqual(self.calls, [])

    def test_unreadable_records_raise(self):
        def unreadable(target):
            raise context.WorkflowError("invalid-state", "install-state-unreadable")
        with mock.patch.object(deploy, "record_names", unreadable), self.assertRaises(context.WorkflowError):
            tailscale.delete_recorded(TARGET, guid(1))
        self.assertEqual(self.calls, [])

    def test_several_recorded_nodes(self):
        first, second = node_record(1), node_record(2)
        self.use_records(first, second)
        self.devices = {first["node_id"]: device(first), second["node_id"]: device(second)}
        self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "deleted")
        self.assertEqual(self.devices, {})
        # Every node is verified before the first delete.
        self.assertEqual([m for m, _ in self.methods()], ["POST", "GET", "GET", "DELETE", "GET", "DELETE", "GET"])
        self.assertEqual(self.methods().count(("POST", "/api/v2/oauth/token-exchange")), 1)
        with self.subTest("one unverified node stops the delete"):
            self.calls.clear()
            self.devices = {first["node_id"]: device(first), second["node_id"]: device(second, tags=["tag:other"])}
            self.assertEqual(tailscale.delete_recorded(TARGET, guid(1)), "device-unverified")
            self.assertEqual(set(self.devices), {first["node_id"], second["node_id"]})
            self.assertNotIn("DELETE", [m for m, _ in self.methods()])

    def test_destroyed_vm_without_its_own_record(self):
        # A rebuilt VM whose join recorded no node: older recorded nodes are still deleted, but the destroyed VM's own
        # device was never checked, so the result is never "deleted".
        record = node_record(1)
        self.use_records(record)
        self.devices[record["node_id"]] = device(record)
        self.assertEqual(tailscale.delete_recorded(TARGET, guid(2)), "no-node-record")
        self.assertEqual(self.devices, {})
        with self.subTest("an absent older device"):
            self.calls.clear()
            self.assertEqual(tailscale.delete_recorded(TARGET, guid(2)), "no-node-record")
            self.assertNotIn("DELETE", [m for m, _ in self.methods()])
        with self.subTest("no destroyed VM GUID"):
            self.calls.clear()
            self.assertEqual(tailscale.delete_recorded(TARGET, None), "no-node-record")
        with self.subTest("the destroyed VM's record among others"):
            self.calls.clear()
            second = node_record(2)
            self.use_records(record, second)
            self.devices = {second["node_id"]: device(second)}
            self.assertEqual(tailscale.delete_recorded(TARGET, guid(2)), "deleted")
            self.assertEqual(self.devices, {})


if __name__ == "__main__":
    unittest.main()
