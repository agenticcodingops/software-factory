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

    def test_a_run_reads_on_main_whether_its_target_is_fenced_now(self):
        with mock.patch.object(config.time, "sleep"):
            config.refuse_fenced("demo", creates=True)
            self.assertEqual(self.calls[-1][1], "/repos/example-org/example-instance/contents/config/targets/demo.json")  # no ref: the default branch
            self.value["status"] = "fenced"
            for creates in (False, True):
                with self.subTest(creates=creates), self.assertRaisesRegex(context.WorkflowError, "target-fenced: .* on main says fenced(?!.*new run)"):
                    config.refuse_fenced("demo", creates=creates)
            with mock.patch.dict(os.environ, SF_WORKFLOW="ph-move.yml", GITHUB_JOB="decommission"):
                config.refuse_fenced("demo")  # the last backup before the destroy
            # An outage is asked three times. It never keeps a server off, and no VM is created on a guess.
            for code, reads in ((503, 3), (404, 1)):
                with self.subTest(code=code):
                    self.respond = lambda *args: (code, {})
                    self.calls.clear()
                    config.refuse_fenced("demo")
                    self.assertEqual(len(self.calls), reads)
                    with self.assertRaisesRegex(context.WorkflowError, "main-unreadable"):
                        config.refuse_fenced("demo", creates=True)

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


class VmSizeTests(unittest.TestCase):
    LIST = ["Standard_B2as_v2", "Standard_B4as_v2", "Standard_B8as_v2"]

    def test_only_the_three_families_are_sizes_of_this_host(self):
        good = ["Standard_" + size for size in (
            *(f"B{n}as_v2" for n in (2, 4, 8, 16, 32)), *(f"D{n}as_v5" for n in (2, 4, 8, 16, 32, 48, 64, 96)),
            *(f"E{n}as_v5" for n in (2, 4, 8, 16, 20, 32, 48, 64, 96)))]
        bad = ["Standard_B2als_v2", "Standard_B2ats_v2", "Standard_B2s", "Standard_B2ps_v2", "Standard_B64as_v2", "Standard_D4ps_v6",
               "Standard_D4as_v6", "Standard_D4ads_v5", "Standard_D4s_v5", "Standard_E4-2as_v5", "Standard_E112ias_v5", "Standard_D20as_v5",
               "standard_b2as_v2", "Standard_B2as_v2 ", "Standard_B2as_v2\n", "x Standard_B2as_v2", "", "B2as_v2", None, 4, ["Standard_B2as_v2"]]
        for size in good:
            with self.subTest(size):
                self.assertTrue(config.vm_size_valid(size))
                self.assertEqual(config.wanted_size({"vm_size": size}), (size, ""))
        for size in bad:
            with self.subTest(size):
                self.assertFalse(config.vm_size_valid(size))
                if size is not None:
                    with self.assertRaisesRegex(config.ConfigError, "Basv2.*Dasv5.*Easv5"):
                        config.wanted_size({"vm_size": size})

    def test_the_default_follows_the_apps(self):
        for values, expected in (({}, "Standard_B4as_v2"), ({"vm_size": None, "apps": ["hermes", "paperclip"]}, "Standard_B4as_v2"),
                                 ({"apps": ["hermes"]}, "Standard_B2as_v2"), ({"apps": ["hermes", "hermes"]}, "Standard_B2as_v2"),
                                 ({"apps": ["hermes"], "vm_size": "Standard_D4as_v5"}, "Standard_D4as_v5")):
            with self.subTest(values):
                self.assertEqual(config.wanted_size(values)[0], expected)

    def test_the_decision(self):
        values = {"vm_size": "Standard_B2as_v2", "allowed_vm_sizes": self.LIST}
        plain = {"vm_size": "Standard_B2as_v2"}
        for name, args, size, words in (
                ("the input wins", (values, "Standard_B4as_v2", "Standard_B8as_v2"), "Standard_B8as_v2", ["input vm_size"]),
                ("a listed live size stays", (values, "Standard_B8as_v2"), "Standard_B8as_v2", ["kept", "Standard_B2as_v2"]),
                ("another spelling", (values, "standard_b8as_v2"), "Standard_B8as_v2", ["kept"]),
                ("the live size is the configured one", (values, "Standard_B2as_v2"), "Standard_B2as_v2", []),
                ("a live size that left the list", (values, "Standard_B16as_v2"), "Standard_B2as_v2",
                 ["Standard_B16as_v2", "not in allowed_vm_sizes", "to the configured size Standard_B2as_v2"]),
                ("no VM", (values, None), "Standard_B2as_v2", []),
                ("no list", (plain, "Standard_B8as_v2"), "Standard_B2as_v2", ["Standard_B8as_v2", "to the configured size Standard_B2as_v2"]),
                ("no list, equal", (plain, "Standard_B2as_v2"), "Standard_B2as_v2", [])):
            with self.subTest(name):
                found, reason = config.wanted_size(*args)
                self.assertEqual((found, bool(reason)), (size, bool(words)))
                for word in words:
                    self.assertIn(word, reason)
                self.assertNotIn("\n", reason)

    def test_what_is_refused(self):
        for values, requested in (({"allowed_vm_sizes": "Standard_B2as_v2"}, ""), ({"allowed_vm_sizes": []}, ""), ({"allowed_vm_sizes": None}, ""),
                                  ({"allowed_vm_sizes": ["Standard_B2as_v2", "Standard_D4ps_v6"]}, ""), ({"allowed_vm_sizes": [None]}, ""),
                                  ({}, "Standard_B2as_v2"), ({"allowed_vm_sizes": self.LIST}, "Standard_B16as_v2"),
                                  ({"allowed_vm_sizes": self.LIST}, "nonsense")):
            with self.subTest(values=values, requested=requested), self.assertRaisesRegex(config.ConfigError, "vm_size"):
                config.wanted_size(values, "Standard_B2as_v2", requested)

    def test_variables_change_only_with_a_list_or_an_input(self):
        plain = {"vm_size": "Standard_B2as_v2", "name": "x"}
        self.assertIs(config.sized_variables(plain, {"vm_size": "Standard_B8as_v2"}), plain)
        self.assertIs(config.sized_variables(plain, {}), plain)
        listed = dict(plain, allowed_vm_sizes=self.LIST)
        self.assertEqual(config.sized_variables(listed, {"vm_size": "Standard_B8as_v2"}), dict(listed, vm_size="Standard_B8as_v2"))
        self.assertEqual(config.sized_variables(listed, None), listed)
        with self.assertRaisesRegex(config.ConfigError, "did not return the size"):
            config.sized_variables(listed, {"id": "x"})
