"""Kalshi public market-data client.

All endpoints used here are **public and unauthenticated**. This project only paper
trades, so there is no account, API key, or RSA request signing — and none should be
added. A test asserts no credential headers are sent.

Field shapes verified against the live API on 2026-08-01. See the `kalshi-api` skill
for the full contract, including the quirks this module papers over.
"""

from __future__ import annotations

import random
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import httpx

from belief_agent.kalshi.pricing import (
    Quote,
    decimal_to_int,
    dollars_to_cents,
    is_linear_cent,
    quote_from_orderbook,
)
from belief_agent.models import Market, Series

BASE_URL = "https://external-api.kalshi.com/trade-api/v2"

RETRY_STATUSES = {429, 500, 502, 503, 504}
DEFAULT_MAX_RETRIES = 4
DEFAULT_TIMEOUT = 30.0
# Absolute bound on cursor pagination. Hitting it means the cursor is not advancing.
MAX_PAGES = 1000

USER_AGENT = "belief-agent/0.1 (portfolio project; paper trading only)"

# Kalshi reports a market as "active" while it is tradeable. The `status` query
# parameter separately accepts "open". Both spellings are treated as tradeable.
OPEN_STATUSES = {"active", "open", "initialized"}


def _parse_ts(value: Any) -> datetime | None:
    """Kalshi returns UTC ISO-8601. Keep it tz-aware; never localize on the way in."""
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def market_from_payload(payload: dict[str, Any]) -> Market:
    """Normalize a raw Kalshi market into the project's own model.

    This is the only place that knows Kalshi's field names. Nothing downstream ever
    sees a raw Kalshi dict, so an upstream rename breaks exactly one file.

    Live prices are dollar-denominated decimal strings (``"0.3600"``). Sub-cent
    markets raise from ``dollars_to_cents``; callers should skip them via
    ``Market.prices_in_whole_cents``.
    """
    result = (payload.get("result") or "").strip() or None
    whole_cents = is_linear_cent(payload)

    def price(field: str) -> int | None:
        if not whole_cents:
            return None
        return dollars_to_cents(payload.get(f"{field}_dollars", payload.get(field)))

    return Market(
        ticker=payload["ticker"],
        event_ticker=payload.get("event_ticker"),
        series_ticker=payload.get("series_ticker"),
        title=payload.get("title", ""),
        subtitle=payload.get("yes_sub_title") or payload.get("subtitle"),
        # `rules_primary` holds the settlement rules the framings must answer against.
        resolution_criteria=payload.get("rules_primary") or "",
        status=payload.get("status", "unknown"),
        result=result,
        prices_in_whole_cents=whole_cents,
        open_time=_parse_ts(payload.get("open_time")),
        close_time=_parse_ts(payload.get("close_time")),
        settlement_time=_parse_ts(payload.get("settlement_time") or payload.get("expiration_time")),
        yes_bid=price("yes_bid"),
        yes_ask=price("yes_ask"),
        no_bid=price("no_bid"),
        last_price=price("last_price"),
        volume=decimal_to_int(payload.get("volume_fp", payload.get("volume"))),
        open_interest=decimal_to_int(payload.get("open_interest_fp", payload.get("open_interest"))),
    )


def series_from_payload(payload: dict[str, Any]) -> Series:
    """Normalize a raw Kalshi series.

    The series is where `category` lives — markets themselves carry no category — and
    it also carries the fee metadata (`fee_type`, `fee_multiplier`).
    """
    return Series(
        ticker=payload["ticker"],
        title=payload.get("title", ""),
        category=payload.get("category"),
        fee_type=payload.get("fee_type"),
        fee_multiplier=payload.get("fee_multiplier", 1),
    )


class KalshiClient:
    """Synchronous client with cursor pagination and bounded retry."""

    def __init__(
        self,
        base_url: str = BASE_URL,
        *,
        client: httpx.Client | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: float = DEFAULT_TIMEOUT,
        sleep=time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self._sleep = sleep
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    # --- lifecycle ----------------------------------------------------------

    def __enter__(self) -> KalshiClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    # --- transport ----------------------------------------------------------

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET with retry on 429/5xx *and* on transport errors.

        The transport retry is not defensive boilerplate: this host intermittently
        resets connections mid-handshake (observed roughly 1 request in 8 during
        development). Without it, a routine sync fails outright every few minutes.
        Client errors (4xx other than 429) are never retried.
        """
        url = f"{self.base_url}{path}"
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.get(url, params=params)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt == self.max_retries:
                    break
                self._sleep(self._backoff(attempt))
                continue

            if response.status_code not in RETRY_STATUSES:
                response.raise_for_status()
                return response.json()

            last_error = httpx.HTTPStatusError(
                f"{response.status_code} from {url}",
                request=response.request,
                response=response,
            )
            if attempt == self.max_retries:
                break
            self._sleep(self._backoff(attempt, response))

        assert last_error is not None
        raise last_error

    @staticmethod
    def _backoff(attempt: int, response: httpx.Response | None = None) -> float:
        """Exponential backoff with jitter, honoring Retry-After when present."""
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None:
                try:
                    return max(0.0, float(retry_after))
                except ValueError:
                    pass
        return (2**attempt) * 0.5 + random.uniform(0, 0.25)

    def _paginate(
        self, path: str, key: str, params: dict[str, Any], max_pages: int
    ) -> Iterator[dict[str, Any]]:
        """Follow Kalshi's cursor to exhaustion, with anti-hang guards.

        Terminates on an empty cursor — not on an empty page, since a full final page
        still ends iteration. Two guards prevent a non-advancing cursor from hanging
        the agent: a repeated cursor stops the loop, and `max_pages` bounds it.
        """
        cursor: str | None = None
        seen: set[str] = set()

        for _ in range(max_pages):
            page_params = dict(params)
            if cursor:
                page_params["cursor"] = cursor

            payload = self._get(path, page_params)
            yield from payload.get(key) or []

            cursor = payload.get("cursor") or None
            if not cursor or cursor in seen:
                return
            seen.add(cursor)

        raise RuntimeError(f"{path} pagination exceeded {max_pages} pages — refusing to continue")

    # --- series -------------------------------------------------------------

    def iter_series(self, *, max_pages: int = MAX_PAGES) -> Iterator[Series]:
        """Iterate all series.

        Note the endpoint **ignores `category` and `limit` filters** — it returns the
        full catalogue (~12k series, ~15MB) regardless. Filter client-side; call this
        once per cycle and cache, never per market.
        """
        for raw in self._paginate("/series", "series", {}, max_pages):
            yield series_from_payload(raw)

    def series_in_categories(self, categories: list[str]) -> list[Series]:
        """All series whose category is in `categories`, filtered client-side."""
        wanted = set(categories)
        return [s for s in self.iter_series() if s.category in wanted]

    # --- markets ------------------------------------------------------------

    def iter_markets(
        self,
        *,
        status: str | None = "open",
        series_ticker: str | None = None,
        event_ticker: str | None = None,
        limit: int = 200,
        max_pages: int = MAX_PAGES,
    ) -> Iterator[Market]:
        """Iterate markets, following the cursor to exhaustion."""
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if series_ticker:
            params["series_ticker"] = series_ticker
        if event_ticker:
            params["event_ticker"] = event_ticker

        for raw in self._paginate("/markets", "markets", params, max_pages):
            yield market_from_payload(raw)

    def get_market(self, ticker: str) -> Market:
        payload = self._get(f"/markets/{ticker}")
        return market_from_payload(payload.get("market", payload))

    def get_quote(self, ticker: str) -> Quote:
        """Fetch the orderbook and derive a two-sided quote.

        The response contains bids only; the ask side is computed. See
        ``kalshi.pricing`` for the derivation.
        """
        return quote_from_orderbook(self._get(f"/markets/{ticker}/orderbook"))
