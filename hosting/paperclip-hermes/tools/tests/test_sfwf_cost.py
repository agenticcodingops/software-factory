"""Cost authorization and malformed amounts fail closed against local HTTP."""

import json
import urllib.error
from unittest import mock

from test_sfwf_stdlib import TOOLS
from test_sfwf_config import FakeAPITestCase, target_config
from sfwf import cost


class CostTests(FakeAPITestCase):
    def test_cost_authz(self):
        for code in (401, 403):
            with self.subTest(code=code):
                self.respond = lambda *args: (code, {})
                with self.assertRaises(cost.CostAuthz):
                    cost._request(self.base + "/cost", body={})

    def test_management_204_is_explicit_no_data(self):
        self.respond = lambda *args: (204, b"")
        for call in (cost.query, cost.forecast):
            with self.subTest(call=call.__name__), mock.patch.object(cost.config, "host", return_value={"subscription_id": "fixture-subscription"}), mock.patch.object(cost.azure, "az", return_value={"accessToken": "fixture"}):
                request = cost._request
                with mock.patch.object(cost, "_request", side_effect=lambda url, **kw: request(self.base + "/cost", **kw)):
                    self.assertIsNone(call("demo", {}))

    def test_bearer_requests_refuse_all_redirects(self):
        # A real redirect handler sees a local fake response; no remote hop is made.
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        calls = []
        destination = ""
        code = 302
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                calls.append(self.path)
                self.send_response(code)
                self.send_header("Location", destination)
                self.end_headers()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:" + str(server.server_port)
        # No-network guard still lets the default redirect handler reveal leakage.
        original = cost.urllib.request.HTTPHandler.http_open
        def local_only(handler, request):
            if request.full_url != url + "/cost":
                raise AssertionError("Authorization forwarded to " + request.full_url)
            return original(handler, request)
        def no_https(handler, request):
            raise AssertionError("Authorization forwarded to " + request.full_url)
        for code in (301, 302, 303, 307, 308):
            for destination in (url + "/redirected", "https://example.invalid/cost", "http://example.invalid/cost", "https://management.azure.com/cost"):
                with self.subTest(code=code, destination=destination), mock.patch.object(cost.urllib.request.HTTPHandler, "http_open", local_only), mock.patch.object(cost.urllib.request.HTTPSHandler, "https_open", no_https):
                    calls.clear()
                    with self.assertRaises(urllib.error.HTTPError):
                        cost._request(url + "/cost", token="fixture")
                    self.assertEqual(calls, ["/cost"])

    def test_retail_pagination_accepts_only_equivalent_origin(self):
        for next_url, accepted in (("https://prices.azure.com:443/api/retail/prices?page=2", True),
                                   ("https://prices.azure.com:444/api/retail/prices?page=2", False),
                                   ("https://prices.azure.com:0/api/retail/prices?page=2", False),
                                   ("https://example.invalid/api/retail/prices?page=2", False),
                                   ("http://prices.azure.com/api/retail/prices?page=2", False),
                                   ("https://prices.azure.com/other?page=2", False),
                                   ("https://fixture" + "@" + "prices.azure.com/api/retail/prices?page=2", False)):
            with self.subTest(next_url=next_url), mock.patch.object(cost, "_request", side_effect=[{"Items": [1], "NextPageLink": next_url}, {"Items": [2]}]) as request:
                if accepted:
                    self.assertEqual(cost.retail_prices("fixture"), [1, 2])
                    self.assertEqual(request.call_count, 2)
                    self.assertEqual(request.call_args_list, [
                        mock.call("https://prices.azure.com/api/retail/prices?%24filter=fixture"),
                        mock.call(next_url)])
                else:
                    with self.assertRaises(cost.context.WorkflowError):
                        cost.retail_prices("fixture")
                    self.assertEqual(request.call_count, 1)
        with mock.patch.object(cost, "_request", return_value=None), self.assertRaisesRegex(cost.context.WorkflowError, "invalid-state"):
            cost.retail_prices("fixture")
        first = "https://prices.azure.com/api/retail/prices?%24filter=fixture"
        with mock.patch.object(cost, "_request", return_value={"Items": [], "NextPageLink": first}), self.assertRaises(cost.context.WorkflowError):
            cost.retail_prices("fixture")

    def test_retail_prices_and_headroom(self):
        self.respond = lambda method, path, body: (200, {"Items": [{"retailPrice": 1}], "NextPageLink": self.base + "/retail?page=2" if "page=2" not in path else None})
        self.assertEqual(len(cost.retail_prices("armRegionName eq 'westeurope'", endpoint=self.base + "/retail")), 2)
        self.assertEqual(cost.headroom(100, 30, 20), 50)
        for value in (-1, True, float("nan"), float("inf"), "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                cost.headroom(value, 0)

    def test_a_price_is_only_taken_in_the_requested_currency(self):
        from sfwf import plan
        items = [{"retailPrice": .1, "unitOfMeasure": "1 Hour", "currencyCode": "USD"}, {"retailPrice": .2, "unitOfMeasure": "1 Hour", "currencyCode": "GBP"}]
        with mock.patch.object(cost, "_request", return_value={"Items": items}) as request:
            self.assertEqual(plan.hourly_price("Standard_B4as_v2", "uksouth"), .1)
            self.assertNotIn("currencyCode", request.call_args.args[0])
            self.assertEqual(plan.hourly_price("Standard_B4as_v2", "uksouth", "GBP"), .2)
            self.assertIn("&currencyCode=GBP", request.call_args.args[0])
            for wrong in ("EUR", "GBP&x=1"):
                with self.subTest(wrong), self.assertRaises(ValueError):
                    plan.hourly_price("Standard_B4as_v2", "uksouth", wrong)

    def test_query_and_forecast_use_target_subscription(self):
        from sfwf import azure, config
        with mock.patch.object(config, "host", return_value={"subscription_id": "fixture-subscription"}), mock.patch.object(azure, "az", return_value={"accessToken": "fixture"}), mock.patch.object(cost, "_request", return_value={}) as request:
            cost.query("demo", {"type": "Usage"})
            self.assertIn("/fixture-subscription/", request.call_args.args[0])
            self.assertIn("/query?", request.call_args.args[0])
            cost.forecast("demo", {"type": "Usage"})
            self.assertIn("/forecast?", request.call_args.args[0])
