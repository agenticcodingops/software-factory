"""Cost query, forecast and Retail Prices; authorization errors never mean zero."""

from datetime import datetime, timedelta, timezone
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import azure, config, context


# The wait that Azure asks for. Measured on 2026-12-27: after 4 cost requests in about 20 seconds came a 429 with up to 32 seconds in the entity form.
# https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/manage-automation
RETRY_HEADERS = ("Retry-After", *(f"x-ms-ratelimit-microsoft.costmanagement-{name}-retry-after" for name in ("entity", "qpu", "tenant", "clienttype")))


class CostAuthz(RuntimeError):
    pass


class Waits:
    """The waits of one run for an API that is busy (HTTP 429): at most 60 seconds each, and 2 minutes together."""

    def __init__(self, clock=lambda: datetime.now(timezone.utc), sleep=time.sleep, deadline=lambda: None):
        self.clock, self.sleep, self.deadline, self.left = clock, sleep, deadline, 120

    def wait(self, headers):
        """Wait as long as Azure asks, or 15 seconds. False, without a wait: no time is left, so the 429 is the answer."""
        asked = [int(value) for value in (headers.get(name, "").strip() for name in RETRY_HEADERS) if re.fullmatch(r"[0-9]{1,6}", value)]
        # Not less than 5 seconds: an API that says 0 and stays busy would get hundreds of requests.
        delay = min(60, max(5, *asked)) if asked else 15
        deadline = self.deadline()
        if delay > self.left or deadline is not None and self.clock() + timedelta(seconds=delay) >= deadline:
            return False
        self.left -= delay
        print(f"WAITING: the cost API of Azure is busy. The request is repeated in {delay} seconds", file=sys.stderr, flush=True)
        self.sleep(delay)
        return True


waits = Waits()  # ops.Run sets its own, with its clock and its deadline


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
    while True:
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
            # Busy is no answer about the cost: a 429 that stays is an error, as every other status.
            if exc.code != 429 or not waits.wait(exc.headers):
                raise
            exc.close()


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
