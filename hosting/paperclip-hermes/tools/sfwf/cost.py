"""Cost query, forecast and Retail Prices; authorization errors never mean zero."""

import json
import urllib.error
import urllib.parse
import urllib.request

from . import azure, config, context


class CostAuthz(RuntimeError):
    pass


def _request(url, *, token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers, data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            value = json.load(response)
        if not isinstance(value, dict):
            raise ValueError("malformed cost response")
        return value
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise CostAuthz("cost-authz") from None
        raise


def _management(target, kind, body):
    host = config.host(target)
    token = azure.az("account", "get-access-token", "--resource", "https://management.azure.com/", target=target)["accessToken"]
    # https://learn.microsoft.com/en-us/rest/api/cost-management/query/usage
    # https://learn.microsoft.com/en-us/rest/api/cost-management/forecast/usage
    url = f'https://management.azure.com/subscriptions/{host["subscription_id"]}/providers/Microsoft.CostManagement/{kind}?api-version=2025-03-01'
    return _request(url, token=token, body=body)


def query(target, body):
    return _management(target, "query", body)


def forecast(target, body):
    return _management(target, "forecast", body)


def retail_prices(filter_text, *, endpoint="https://prices.azure.com/api/retail/prices"):
    # https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices
    url = endpoint + "?" + urllib.parse.urlencode({"$filter": filter_text})
    origin = urllib.parse.urlsplit(endpoint)
    values, seen = [], set()
    while url:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme, parsed.netloc, parsed.path) != (origin.scheme, origin.netloc, origin.path) or url in seen:
            raise context.WorkflowError("invalid-state", "unsafe Retail Prices next page")
        seen.add(url)
        page = _request(url)
        if not isinstance(page.get("Items"), list):
            raise ValueError("Retail Prices Items required")
        values.extend(page["Items"])
        url = page.get("NextPageLink")
    return values


def headroom(credit, other_forecast, pilot_forecast=0):
    values = (credit, other_forecast, pilot_forecast)
    if any(type(value) not in (int, float) or value < 0 or not value < float("inf") for value in values):
        raise ValueError("nonnegative finite cost required")
    return credit - other_forecast - pilot_forecast
