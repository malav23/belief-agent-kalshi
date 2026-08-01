"""Kalshi client: pagination, normalization of real field shapes, retry.

Fixtures are real captured API responses. Where a scenario cannot be captured live
(a settled market, a second page), the real payload is minimally mutated rather than
invented from scratch.
"""

import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
import respx

from belief_agent.kalshi.client import BASE_URL, KalshiClient

FIXTURES = Path(__file__).parent / "fixtures" / "kalshi"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def client():
    # sleep is stubbed so retry tests don't actually wait.
    with KalshiClient(sleep=lambda _: None) as c:
        yield c


def paged(name: str, cursor: str) -> dict:
    """The real payload, re-cursored so pagination can be exercised."""
    payload = deepcopy(load(name))
    payload["cursor"] = cursor
    return payload


# --- pagination -------------------------------------------------------------


@respx.mock
def test_iter_markets_follows_the_cursor_to_exhaustion(client):
    route = respx.get(f"{BASE_URL}/markets").mock(
        side_effect=[
            httpx.Response(200, json=paged("markets_real.json", "PAGE2")),
            httpx.Response(200, json=paged("markets_real.json", "")),
        ]
    )

    markets = list(client.iter_markets())

    assert route.call_count == 2
    assert len(markets) == 4  # 2 per page
    assert route.calls[0].request.url.params.get("cursor") is None
    assert route.calls[1].request.url.params["cursor"] == "PAGE2"


@respx.mock
def test_stops_on_empty_cursor_not_empty_page(client):
    """An empty cursor terminates. A full final page must not loop."""
    respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=load("markets_real.json"))
    )
    assert len(list(client.iter_markets())) == 2


@respx.mock
def test_repeated_cursor_terminates_instead_of_looping_forever(client):
    """A server echoing the same cursor must not hang the agent."""
    route = respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=paged("markets_real.json", "SAME"))
    )

    markets = list(client.iter_markets())

    # The cursor is only knowably stale on its second appearance, so two pages are
    # fetched before the loop stops. The point is that it stops at all.
    assert route.call_count == 2
    assert len(markets) == 4


@respx.mock
def test_pagination_is_bounded_by_max_pages(client):
    """Absolute backstop: distinct-but-endless cursors still terminate, loudly."""
    counter = {"n": 0}

    def endless(request):
        counter["n"] += 1
        return httpx.Response(200, json={"cursor": f"C{counter['n']}", "markets": []})

    respx.get(f"{BASE_URL}/markets").mock(side_effect=endless)

    with pytest.raises(RuntimeError, match="pagination exceeded"):
        list(client.iter_markets(max_pages=5))
    assert counter["n"] == 5


@respx.mock
def test_iter_markets_passes_filters_through(client):
    route = respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=load("markets_real.json"))
    )
    list(client.iter_markets(status="open", series_ticker="KXRECSSNBER", limit=200))

    params = route.calls[0].request.url.params
    assert params["status"] == "open"
    assert params["series_ticker"] == "KXRECSSNBER"
    assert params["limit"] == "200"


# --- normalization of the real payload --------------------------------------


@respx.mock
def test_dollar_prices_are_normalized_to_cents(client):
    """Live prices are 4dp dollar strings; nothing downstream should ever see them."""
    respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=load("markets_real.json"))
    )
    m = next(iter(client.iter_markets()))

    assert m.ticker == "KXRECSSNBER-27"
    assert m.yes_bid == 36  # "0.3600"
    assert m.yes_ask == 37  # "0.3700"
    assert m.no_bid == 63  # "0.6300"
    assert m.last_price == 37
    assert m.volume == 85566  # "85566.49" truncated


@respx.mock
def test_status_active_is_recognized_as_open(client):
    """Kalshi spells a tradeable market `active`, not `open`."""
    respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=load("markets_real.json"))
    )
    m = next(iter(client.iter_markets()))

    assert m.status == "active"
    assert m.is_open is True
    assert m.is_settled is False


@respx.mock
def test_resolution_criteria_and_close_time_survive(client):
    """The framings settle on these two; losing them silently ruins forecasts."""
    respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=load("markets_real.json"))
    )
    m = next(iter(client.iter_markets()))

    assert "negative GDP growth" in m.resolution_criteria
    assert m.close_time is not None
    assert m.close_time.tzinfo is not None  # tz-aware UTC


@respx.mock
def test_deci_cent_market_is_flagged_and_prices_suppressed(client):
    """Sub-cent markets must not be silently rounded into integer cents."""
    payload = deepcopy(load("markets_real.json"))
    payload["markets"][0]["price_level_structure"] = "deci_cent"
    payload["markets"][0]["yes_bid_dollars"] = "0.0250"
    respx.get(f"{BASE_URL}/markets").mock(return_value=httpx.Response(200, json=payload))

    m = next(iter(client.iter_markets()))
    assert m.prices_in_whole_cents is False
    assert m.yes_bid is None  # suppressed rather than rounded to 2 or 3


# --- series -----------------------------------------------------------------


@respx.mock
def test_series_carry_category_and_fee_metadata(client):
    """Category lives on the series; markets have none. Fees live here too."""
    respx.get(f"{BASE_URL}/series").mock(
        return_value=httpx.Response(200, json=load("series_real.json"))
    )
    series = list(client.iter_series())

    assert len(series) > 0
    assert all(s.ticker for s in series)
    assert {s.category for s in series} - {None}  # categories present
    assert all(s.fee_multiplier in (0, 1) for s in series)


@respx.mock
def test_series_are_filtered_by_category_client_side(client):
    """The endpoint ignores ?category=, so filtering must happen here."""
    respx.get(f"{BASE_URL}/series").mock(
        return_value=httpx.Response(200, json=load("series_real.json"))
    )
    picked = client.series_in_categories(["Economics", "Elections"])

    assert picked  # the fixture contains both
    assert {s.category for s in picked} == {"Economics", "Elections"}


# --- orderbook --------------------------------------------------------------


@respx.mock
def test_get_quote_returns_a_derived_quote(client):
    respx.get(f"{BASE_URL}/markets/ABC/orderbook").mock(
        return_value=httpx.Response(200, json=load("orderbook_real.json"))
    )
    q = client.get_quote("ABC")
    assert q.yes_ask == 37  # derived from the no bid, not read


# --- settlement -------------------------------------------------------------


@respx.mock
def test_settled_market_exposes_status_and_result(client):
    payload = deepcopy(load("markets_real.json"))
    m = payload["markets"][0]
    m["status"], m["result"] = "settled", "yes"
    respx.get(f"{BASE_URL}/markets/X").mock(return_value=httpx.Response(200, json={"market": m}))

    market = client.get_market("X")
    assert market.is_settled is True
    assert market.settled_yes is True


@respx.mock
def test_closed_but_unsettled_market_is_not_treated_as_resolved(client):
    """There is a lag between close and settlement. Never infer from price."""
    payload = deepcopy(load("markets_real.json"))
    m = payload["markets"][0]
    m["status"], m["result"] = "closed", ""
    respx.get(f"{BASE_URL}/markets/X").mock(return_value=httpx.Response(200, json={"market": m}))

    market = client.get_market("X")
    assert market.is_settled is False
    assert market.settled_yes is None
    assert market.result is None


# --- retry ------------------------------------------------------------------


@respx.mock
def test_retries_on_429_then_succeeds(client):
    route = respx.get(f"{BASE_URL}/markets/ABC/orderbook").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json=load("orderbook_real.json")),
        ]
    )
    assert client.get_quote("ABC").yes_ask == 37
    assert route.call_count == 2


@respx.mock
def test_retries_on_connection_reset(client):
    """This host intermittently resets connections; a reset must not fail the sync."""
    route = respx.get(f"{BASE_URL}/markets/ABC/orderbook").mock(
        side_effect=[
            httpx.ConnectError("[Errno 54] Connection reset by peer"),
            httpx.Response(200, json=load("orderbook_real.json")),
        ]
    )
    assert client.get_quote("ABC").yes_ask == 37
    assert route.call_count == 2


@respx.mock
def test_gives_up_after_max_retries_on_transport_error(client):
    respx.get(f"{BASE_URL}/markets/ABC/orderbook").mock(side_effect=httpx.ConnectError("reset"))
    with pytest.raises(httpx.ConnectError):
        client.get_quote("ABC")


@respx.mock
def test_gives_up_after_max_retries_on_server_error(client):
    respx.get(f"{BASE_URL}/markets/ABC/orderbook").mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        client.get_quote("ABC")


@respx.mock
def test_does_not_retry_client_errors(client):
    route = respx.get(f"{BASE_URL}/markets/NOPE").mock(return_value=httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        client.get_market("NOPE")
    assert route.call_count == 1


# --- no auth ----------------------------------------------------------------


@respx.mock
def test_sends_no_authentication_headers(client):
    """These endpoints are public. Sending credentials would be a bug, not caution."""
    route = respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=load("markets_real.json"))
    )
    list(client.iter_markets())

    headers = route.calls[0].request.headers
    assert "authorization" not in headers
    assert "kalshi-access-key" not in headers
    assert "kalshi-access-signature" not in headers
