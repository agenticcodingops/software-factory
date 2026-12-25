"""The answers of the Cost Management Forecast API, for the fakes of cost.forecast.

https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage
https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/cost-management-error-codes
"""

import io
import json
import urllib.error


def refusal(status, code):
    return urllib.error.HTTPError("https://management.azure.com/fixture", status, code, {}, io.BytesIO(json.dumps({"error": {"code": code}}).encode()))


def forecast(body, value):
    """One row for the cost so far and one for the days to come, value in all. Only the documented request is answered."""
    dataset = body["dataset"]
    if (body["type"] != "Usage" or body["includeActualCost"] is not True or dataset["granularity"] not in ("Daily", "Monthly")
            or dataset["aggregation"] != {"totalCost": {"name": "Cost", "function": "Sum"}}):
        raise refusal(400, "BadRequest")
    return {"properties": {"nextLink": None, "columns": [{"name": "PreTaxCost"}, {"name": "UsageDate"}, {"name": "CostStatus"}, {"name": "Currency"}],
                           "rows": [[value / 2, 20261101, "Actual", "GBP"], [value / 2, 20261130, "Forecast", "GBP"]]}}
