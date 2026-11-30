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

    def test_retail_prices_and_headroom(self):
        self.respond = lambda method, path, body: (200, {"Items": [{"retailPrice": 1}], "NextPageLink": self.base + "/retail?page=2" if "page=2" not in path else None})
        self.assertEqual(len(cost.retail_prices("armRegionName eq 'westeurope'", endpoint=self.base + "/retail")), 2)
        self.assertEqual(cost.headroom(100, 30, 20), 50)
        for value in (-1, True, float("nan"), float("inf"), "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                cost.headroom(value, 0)

    def test_query_and_forecast_use_target_subscription(self):
        from sfwf import azure, config
        with mock.patch.object(config, "host", return_value={"subscription_id": "fixture-subscription"}), mock.patch.object(azure, "az", return_value={"accessToken": "fixture"}), mock.patch.object(cost, "_request", return_value={}) as request:
            cost.query("demo", {"type": "Usage"})
            self.assertIn("/fixture-subscription/", request.call_args.args[0])
            self.assertIn("/query?", request.call_args.args[0])
            cost.forecast("demo", {"type": "Usage"})
            self.assertIn("/forecast?", request.call_args.args[0])
