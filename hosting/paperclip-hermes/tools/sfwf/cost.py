"""Cost query, forecast and Retail Prices; authorization errors never mean zero."""

import json
import urllib.error
import urllib.parse
import urllib.request

from . import azure, config, context


class CostAuthz(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never send a bearer token to a second hop, regardless of scheme/host.
        # https://docs.python.org/3/library/urllib.request.html#urllib.request.HTTPRedirectHandler
        return None


def _request(url, *, token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers, data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=30) as response:
            if response.status == 204:
                return None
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


def retail_prices(filter_text, *, endpoint="https://prices.azure.com/api/retail/prices", currency="USD"):
    # https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices
    url = endpoint + "?" + urllib.parse.urlencode({"$filter": filter_text, **({} if currency == "USD" else {"currencyCode": currency})})
    origin = urllib.parse.urlsplit(endpoint)
    values, seen = [], set()
    while url:
        parsed = urllib.parse.urlsplit(url)
        def address(parts):
            return parts.scheme, parts.hostname, (parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)), parts.path
        if (parsed.username is not None or parsed.password is not None
                or address(parsed) != address(origin) or url in seen):
            raise context.WorkflowError("invalid-state", "unsafe Retail Prices next page")
        seen.add(url)
        page = _request(url)
        # _request returns None for 204; Retail Prices does not document 204, so a missing page is
        # an invalid state, never "no prices".
        if page is None:
            raise context.WorkflowError("invalid-state", "Retail Prices returned no page")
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
