"""Local fake contents API records the caller repository and immutable ref."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import unittest
from unittest import mock
import urllib.parse
import uuid

from test_sfwf_stdlib import TOOLS
from sfwf import config, context


def guid(n):
    return str(uuid.UUID(int=n))


def target_config():
    return {"subscription_resource_id": "/subscriptions/" + guid(1), "resource_group_name": "rg-demo", "location": "westeurope", "status": "active", "tenant": guid(2),
        "client_ids": {"target": {k: guid(n) for k, n in (("plan", 3), ("ops", 4), ("deploy", 5), ("restore", 6))},
                       "vault": {k: guid(n) for k, n in (("plan", 3), ("ops", 4), ("deploy", 5), ("restore", 6), ("mint", 7))}}}


class FakeAPITestCase(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.respond = lambda method, path, body: (200, {})
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                self.handle_request()

            def do_PATCH(self):
                self.handle_request()

            def handle_request(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(data) if data else None
                outer.calls.append((self.command, self.path, body, dict(self.headers)))
                code, response = outer.respond(self.command, self.path, body)
                self.send_response(code)
                self.end_headers()
                self.wfile.write(response if isinstance(response, bytes) else json.dumps(response).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:" + str(self.server.server_port)
        patch = mock.patch.dict(os.environ, GITHUB_API_URL=self.base, GITHUB_TOKEN="fixture-placeholder", GITHUB_REPOSITORY="example-org/example-instance")
        patch.start()
        self.addCleanup(patch.stop)


class ConfigTests(FakeAPITestCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(context, "trusted_config_sha", return_value="a" * 40)
        patch.start()
        self.addCleanup(patch.stop)
        self.value = target_config()
        self.respond = lambda method, path, body: (200, self.value)

    def test_contents_api_at_trusted_sha(self):
        self.assertEqual(config.host("demo")["subscription_id"], guid(1))
        method, path, _, headers = self.calls[-1]
        self.assertEqual(method, "GET")
        parsed = urllib.parse.urlsplit(path)
        self.assertEqual(parsed.path, "/repos/example-org/example-instance/contents/config/targets/demo.json")
        self.assertEqual(urllib.parse.parse_qs(parsed.query), {"ref": ["a" * 40]})
        self.assertEqual(headers["Accept"], "application/vnd.github.raw+json")

    def test_config_errors(self):
        for code, value in ((404, {}), (500, {}), (200, b"not json"), (200, [])):
            with self.subTest(code=code, value=value):
                self.respond = lambda *args: (code, value)
                with self.assertRaises(config.ConfigError):
                    config.target("demo")

    def test_only_not_found_is_config_missing(self):
        # Callers that read an absent file as "nothing recorded" must not read a transient failure that way.
        self.respond = lambda *args: (404, {})
        with self.assertRaises(config.ConfigMissing):
            config.load("config/host-demo.tfvars.json")
        for code, value in ((500, {}), (403, {}), (429, {}), (200, b"not json"), (200, [])):
            with self.subTest(code=code, value=value):
                self.respond = lambda *args: (code, value)
                with self.assertRaises(config.ConfigError) as caught:
                    config.load("config/host-demo.tfvars.json")
                self.assertNotIsInstance(caught.exception, config.ConfigMissing)
        with self.subTest("an unresolved trusted SHA"), \
                mock.patch.object(context, "trusted_config_sha", side_effect=context.WorkflowError("untrusted-context", "x")):
            with self.assertRaises(config.ConfigError) as caught:
                config.load("config/host-demo.tfvars.json")
            self.assertNotIsInstance(caught.exception, config.ConfigMissing)
        with self.subTest("a timeout"), mock.patch.object(context, "github", side_effect=TimeoutError()):
            with self.assertRaises(config.ConfigError) as caught:
                config.load("config/host-demo.tfvars.json")
            self.assertNotIsInstance(caught.exception, config.ConfigMissing)

    def test_host_keys(self):
        for key in ("subscription_resource_id", "resource_group_name", "location"):
            for value in (None, 4, "", "bad/value"):
                with self.subTest(key=key, value=value):
                    self.value = dict(target_config(), **{key: value})
                    with self.assertRaises(config.ConfigError):
                        config.host("demo")
            self.value = target_config()
            del self.value[key]
            with self.subTest(missing=key), self.assertRaises(config.ConfigError):
                config.host("demo")
        self.value = dict(target_config(), subscription_resource_id="/subscriptions/" + "-" * 36)
        with self.assertRaises(config.ConfigError):
            config.host("demo")

    def test_client_id_real_schema(self):
        for side in ("vault", "target"):
            for identity in ("plan", "ops", "deploy", "restore"):
                with self.subTest(side=side, identity=identity):
                    self.assertEqual(config.client_id("demo", identity, side), self.value["client_ids"][side][identity])
        with self.assertRaises(config.ConfigError):
            config.client_id("demo", "mint", "target")
        self.value["client_ids"]["target"].pop("deploy")
        with self.assertRaises(config.ConfigError):
            config.client_id("demo", "deploy", "target")
