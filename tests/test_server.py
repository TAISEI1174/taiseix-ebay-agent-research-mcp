"""Offline tests for server.py: no eBay keys and no network needed.

eBay HTTP calls are replaced with fakes, so these run in CI and locally with
`pip install -r requirements.txt -r requirements-dev.txt && pytest`.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# server.py reads MCP_API_KEY once at import time, so set it before importing.
os.environ["MCP_API_KEY"] = "test-key"

import server  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


# --------------------------------------------------------------------------- helpers


def card_item(**overrides):
    item = {
        "itemId": "v1|123|0",
        "title": "Pikachu Promo",
        "price": {"value": "12.50", "currency": "USD"},
        "itemWebUrl": "https://www.ebay.com/itm/123",
        "seller": {"username": "goodseller", "feedbackScore": 500, "feedbackPercentage": "99.5"},
        "categoryPath": "Toys & Hobbies|Collectible Card Games|CCG Individual Cards",
        "itemLocation": {"city": "Austin", "country": "US"},
    }
    item.update(overrides)
    return item


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in server.CONFIG_KEYS + [
        "RENDER_EXTERNAL_HOSTNAME",
        "MCP_PUBLIC_HOST",
        "MCP_PUBLIC_URL",
        "MCP_ALLOWED_HOSTS",
        "MCP_ALLOWED_ORIGINS",
    ]:
        monkeypatch.delenv(key, raising=False)
    server._token_cache.update({"access_token": None, "expires_at": 0.0})
    yield


@pytest.fixture
def ebay_keys(monkeypatch):
    monkeypatch.setenv("EBAY_APP_ID", "app")
    monkeypatch.setenv("EBAY_CERT_ID", "cert")


# --------------------------------------------------------------------------- ids


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", []),
        ("v1|1|0", ["v1|1|0"]),
        ("ebay_item|v1|1|0", ["v1|1|0"]),
        ("a, b; a\nc", ["a", "b", "c"]),
        ('["ebay_item|a", "b", "a"]', ["a", "b"]),
        ('{"ids": ["a", "b"]}', ["a", "b"]),
        ('{"id": "ebay_item|a"}', ["a"]),
        ("[not json", ["[not json"]),
    ],
)
def test_extract_item_ids(raw, expected):
    assert server.extract_item_ids(raw) == expected


def test_prefix_round_trip():
    assert server.prefixed_item_id("x") == "ebay_item|x"
    assert server.prefixed_item_id("ebay_item|x") == "ebay_item|x"
    assert server.strip_item_prefix(server.prefixed_item_id("x")) == "x"


# --------------------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    "value,expected",
    [(None, None), ("", None), ("1,234", 1234), ("7.9", 7), ("abc", None), ("inf", None), ("1e400", None), ("nan", None)],
)
def test_parse_int(value, expected):
    assert server.parse_int(value) == expected


@pytest.mark.parametrize(
    "value,expected", [(None, None), ("98.5%", 98.5), (100, 100.0), ("n/a", None), ("nan", None), ("inf%", None)]
)
def test_parse_percentage(value, expected):
    assert server.parse_percentage(value) == expected


def test_best_price_falls_back_to_current_bid():
    item = {"currentBidPrice": {"value": "3.00", "currency": "USD"}}
    assert server.best_price(item) == ("3.00", "USD")
    assert server.best_price({}) == ("", "")


def test_first_image_url_prefers_main_image():
    assert server.first_image_url({"image": {"imageUrl": "a"}, "thumbnailImages": [{"imageUrl": "b"}]}) == "a"
    assert server.first_image_url({"thumbnailImages": [{"imageUrl": "b"}]}) == "b"
    assert server.first_image_url({}) == ""


def test_hostname_from_value():
    assert server.hostname_from_value("https://x.onrender.com/mcp") == "x.onrender.com"
    assert server.hostname_from_value("x.onrender.com") == "x.onrender.com"
    assert server.hostname_from_value("") is None


# --------------------------------------------------------------------------- seller filter / risk


def test_seller_filter_keeps_good_seller():
    assert server.seller_filter_exclusion_reason(card_item()) is None


def test_seller_filter_excludes_low_score_and_percentage():
    reason = server.seller_filter_exclusion_reason(
        card_item(seller={"username": "x", "feedbackScore": 10, "feedbackPercentage": "90"})
    )
    assert "score 10" in reason and "90%" in reason


def test_risk_low_for_us_trading_card_from_good_seller():
    risk = server.evaluate_research_risk(card_item())
    assert risk["research_risk"] == "LOW"
    assert (risk["seller_risk"], risk["category_risk"], risk["location_risk"]) == ("LOW", "LOW", "LOW")


def test_risk_high_for_china_location():
    risk = server.evaluate_research_risk(card_item(itemLocation={"country": "CN"}))
    assert risk["location_risk"] == "HIGH"
    assert risk["research_risk"] == "HIGH"


def test_unreadable_seller_numbers_are_missing_not_a_crash_or_a_pass():
    risk = server.evaluate_research_risk(card_item(seller={"feedbackScore": "inf", "feedbackPercentage": "nan"}))
    assert risk["seller_risk"] == "MEDIUM"
    assert "missing" in risk["reason"]


@pytest.mark.parametrize(
    "location,expected",
    [
        ({"country": "CN"}, True),
        ({"countryName": "China"}, True),
        ({"city": "Shenzhen", "stateOrProvince": "Guangdong, China"}, True),
        ({"city": "Chinandega", "country": "NI"}, False),
        ({"city": "Chinatown", "country": "US"}, False),
    ],
)
def test_is_china_location(location, expected):
    assert server.is_china_location({"itemLocation": location}) is expected


def test_risk_high_for_non_card_category():
    risk = server.evaluate_research_risk(card_item(categoryPath="Clothing|Shoes"))
    assert risk["category_risk"] == "HIGH"


def test_risk_medium_when_seller_data_missing():
    risk = server.evaluate_research_risk(card_item(seller={}))
    assert risk["seller_risk"] == "MEDIUM"
    assert "missing" in risk["reason"]


def test_risk_medium_outside_us():
    risk = server.evaluate_research_risk(card_item(itemLocation={"country": "JP"}))
    assert risk["location_risk"] == "MEDIUM"


def test_build_research_text_shape():
    text = server.build_research_text([card_item(), card_item(itemId="v1|2|0")], query="pikachu\npromo")
    lines = text.splitlines()
    assert lines[0] == "EBAY_PRODUCT_RESEARCH_START"
    assert lines[-1] == "EBAY_PRODUCT_RESEARCH_END"
    assert "QUERY: pikachu promo" in lines
    assert "RESULT_COUNT: 2" in lines
    assert "[2]" in lines
    assert "ResearchRisk: LOW" in lines


# --------------------------------------------------------------------------- eBay HTTP (faked)


def test_token_is_cached(monkeypatch, ebay_keys):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(url)
        return FakeResponse(payload={"access_token": "tok", "expires_in": 7200})

    monkeypatch.setattr(server.requests, "post", fake_post)
    assert server.get_ebay_access_token() == "tok"
    assert server.get_ebay_access_token() == "tok"
    assert len(calls) == 1


def test_token_requires_keys():
    with pytest.raises(server.ConfigurationError):
        server.get_ebay_access_token()


def test_token_error_is_reported(monkeypatch, ebay_keys):
    monkeypatch.setattr(server.requests, "post", lambda url, **kw: FakeResponse(401, text="bad creds"))
    with pytest.raises(server.EbayApiError, match="status=401"):
        server.get_ebay_access_token()


def test_safe_http_error_truncates_body():
    msg = server.safe_http_error("x", FakeResponse(500, text="a" * 1000))
    assert msg.endswith("...") and len(msg) < 600


def fake_ebay(monkeypatch, items, item_lookup=None):
    monkeypatch.setattr(server, "get_ebay_access_token", lambda: "tok")
    seen = {}

    def fake_get(url, headers=None, params=None, timeout=None):
        seen["url"], seen["params"], seen["headers"] = url, params, headers
        if url.endswith("/item_summary/search"):
            return FakeResponse(payload={"itemSummaries": items})
        item_id = url.rsplit("/", 1)[1]
        if item_lookup and item_id in item_lookup:
            return FakeResponse(payload=item_lookup[item_id])
        return FakeResponse(404, text="not found")

    monkeypatch.setattr(server.requests, "get", fake_get)
    return seen


def test_browse_search_clamps_limit_and_rejects_empty(monkeypatch):
    seen = fake_ebay(monkeypatch, [])
    server.browse_search("pikachu", limit=999)
    assert seen["params"]["limit"] == server.EBAY_SEARCH_API_LIMIT
    assert seen["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    with pytest.raises(ValueError):
        server.browse_search("   ")


def test_browse_get_item_url_encodes_id(monkeypatch):
    seen = fake_ebay(monkeypatch, [], {"v1%7C1%7C0": card_item()})
    server.browse_get_item("v1|1|0")
    assert seen["url"].endswith("/item/v1%7C1%7C0")


def test_search_tool_filters_bad_sellers(monkeypatch):
    bad = card_item(itemId="bad", seller={"feedbackScore": 1, "feedbackPercentage": "50"})
    fake_ebay(monkeypatch, [card_item(), bad, card_item(itemId="nourl", itemWebUrl=None)])
    payload = json.loads(server.search("pikachu")[0].text)
    assert [r["id"] for r in payload["results"]] == ["ebay_item|v1|123|0"]
    assert payload["metadata"]["excluded_count"] == 1


def test_fetch_tool_reports_partial_failures(monkeypatch):
    fake_ebay(monkeypatch, [], {"good": card_item(itemId="good")})
    payload = json.loads(server.fetch('["good", "missing"]')[0].text)
    assert payload["id"] == "ebay_item|good"
    assert payload["metadata"]["result_count"] == 1
    assert payload["metadata"]["failed_items"][0]["id"] == "ebay_item|missing"


def test_fetch_tool_raises_when_nothing_fetched(monkeypatch):
    fake_ebay(monkeypatch, [], {})
    with pytest.raises(server.EbayApiError):
        server.fetch("missing")


def test_ebay_product_research_respects_limit(monkeypatch):
    fake_ebay(monkeypatch, [card_item(itemId=str(i)) for i in range(5)])
    text = server.ebay_product_research("pikachu", limit=2)
    assert "RESULT_COUNT: 2" in text


# --------------------------------------------------------------------------- HTTP app / auth


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
AUTH = {**MCP_HEADERS, "Authorization": "Bearer test-key"}


@pytest.fixture(scope="module")
def client():
    # The MCP session manager can start only once per process, so all HTTP tests share one client
    # on the real `server.app` (the object uvicorn serves on Render).
    with TestClient(server.app, base_url="http://localhost") as c:
        yield c


def test_health_is_public(client):
    assert client.get("/").status_code == 200


def test_mcp_requires_key(client):
    assert client.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code == 401
    wrong = {**MCP_HEADERS, "Authorization": "Bearer wrong"}
    assert client.post("/mcp", json=INIT, headers=wrong).status_code == 401


@pytest.mark.parametrize("path", ["//mcp", "/./mcp", "/MCP", "/%2Fmcp", "/mcp%2F"])
def test_path_tricks_do_not_reach_mcp_without_key(client, path):
    status = client.post(path, json=INIT, headers=MCP_HEADERS).status_code
    assert status in (401, 404), (path, status)


def test_mcp_lists_tools_with_key(client):
    assert client.post("/mcp", json=INIT, headers=AUTH).status_code == 200
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=AUTH)
    assert resp.status_code == 200
    for tool in ("ebay_product_research", "fetch", "fetch_ebay_item", "search"):
        assert f'"name":"{tool}"' in resp.text.replace(" ", "")


def test_foreign_host_is_rejected(client):
    assert client.post("/mcp", json=INIT, headers={**AUTH, "Host": "evil.example"}).status_code == 421


def test_middleware_returns_503_without_configured_key():
    async def inner(scope, receive, send):  # pragma: no cover - must not be reached
        raise AssertionError("request passed the auth middleware")

    guarded = server.BearerAuthMiddleware(inner, api_key=None)
    c = TestClient(guarded)  # no `with`: skip the lifespan scope, which the middleware passes through
    assert c.post("/mcp", json=INIT).status_code == 503


def test_middleware_leaves_other_paths_alone():
    async def inner(scope, receive, send):
        await server.JSONResponse({"ok": True})(scope, receive, send)

    guarded = server.BearerAuthMiddleware(inner, api_key="k")
    c = TestClient(guarded)
    assert c.get("/").json() == {"ok": True}
    assert c.get("/mcpx").json() == {"ok": True}
    assert c.get("/mcp/anything").status_code == 401


def test_render_hostname_is_allowed(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "svc.onrender.com")
    settings = server.build_transport_security_settings()
    assert "svc.onrender.com" in settings.allowed_hosts
    assert "https://svc.onrender.com" in settings.allowed_origins


# --------------------------------------------------------------------------- money: what the buyer would actually pay


def ship(value, currency="USD", cost_type="FIXED"):
    return {"shippingCost": {"value": value, "currency": currency}, "shippingCostType": cost_type}


def research_line(item, label):
    lines = server.build_research_text([item], query="q").splitlines()
    return next(line for line in lines if line.startswith(f"{label}: "))[len(label) + 2 :]


@pytest.mark.parametrize(
    "item,expected",
    [
        (card_item(shippingOptions=[ship("4.99")]), "17.49 USD"),
        (card_item(shippingOptions=[ship("0.00")]), "12.50 USD"),  # free shipping
        (card_item(shippingOptions=[ship("9.00"), ship("3.25"), ship("6.00")]), "15.75 USD"),  # cheapest option
        (card_item(price={"value": "0.10", "currency": "USD"}, shippingOptions=[ship("0.20")]), "0.30 USD"),  # no float error
        (card_item(shippingOptions=[ship("1,000.00")]), "1012.50 USD"),
        (card_item(), ""),  # no shipping quoted: unknown, not "price only"
        (card_item(shippingOptions=[{"shippingCostType": "CALCULATED"}]), ""),
        (card_item(shippingOptions=[ship("500", "JPY")]), ""),  # never add two currencies
        (card_item(shippingOptions=[ship("-1.00")]), ""),
        (card_item(shippingOptions=[ship("nan")]), ""),
        (card_item(price={}, shippingOptions=[ship("4.99")]), ""),
    ],
)
def test_total_with_shipping(item, expected):
    assert server.total_with_shipping(item) == expected
    assert research_line(item, "TotalWithShipping") == expected


def test_auction_total_uses_current_bid_not_start_price():
    item = card_item(
        buyingOptions=["AUCTION"],
        price={"value": "0.99", "currency": "USD"},
        currentBidPrice={"value": "45.00", "currency": "USD"},
        shippingOptions=[ship("5.00")],
    )
    assert research_line(item, "CurrentBid") == "45.00 USD"
    assert research_line(item, "TotalWithShipping") == "50.00 USD"


def test_auction_with_buy_it_now_totals_the_buy_it_now_price():
    item = card_item(
        buyingOptions=["AUCTION", "FIXED_PRICE"],
        price={"value": "60.00", "currency": "USD"},
        currentBidPrice={"value": "1.00", "currency": "USD"},
        shippingOptions=[ship("5.00")],
    )
    assert research_line(item, "CurrentBid") == "1.00 USD"
    assert research_line(item, "TotalWithShipping") == "65.00 USD"


def test_fixed_price_item_has_empty_current_bid():
    assert research_line(card_item(buyingOptions=["FIXED_PRICE"]), "CurrentBid") == ""


def test_converted_price_shows_the_sellers_own_currency():
    item = card_item(price={"value": "33.50", "currency": "USD", "convertedFromValue": "5000", "convertedFromCurrency": "JPY"})
    assert research_line(item, "Price") == "33.50"
    assert research_line(item, "PriceBeforeConversion") == "5000 JPY"
    assert research_line(card_item(), "PriceBeforeConversion") == ""


def test_money_lines_sit_next_to_price_in_every_item_block():
    text = server.build_research_text([card_item(), card_item(itemId="v1|2|0")], query="q")
    labels = [line.split(":", 1)[0] for line in text.splitlines()]
    block = labels[labels.index("Price") : labels.index("Price") + 5]
    assert block == ["Price", "Currency", "PriceBeforeConversion", "CurrentBid", "TotalWithShipping"]
    assert labels.count("TotalWithShipping") == 2
