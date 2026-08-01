"""Stage 1 — pull markets and price snapshots into SQLite.

Scope is **series-driven**, because Kalshi puts `category` on the series and not on
the market. The flow is: fetch the series catalogue once, keep the categories we care
about, then fetch markets per series. That also yields each series' fee metadata,
which the trade simulation needs.
"""

from __future__ import annotations

import sqlite3

from belief_agent.config import settings
from belief_agent.db import utcnow
from belief_agent.kalshi.client import KalshiClient
from belief_agent.models import Market, Series


def _iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def upsert_series(conn: sqlite3.Connection, series: Series) -> None:
    conn.execute(
        """
        INSERT INTO series (ticker, title, category, fee_type, fee_multiplier, updated_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(ticker) DO UPDATE SET
            title = excluded.title,
            category = excluded.category,
            fee_type = excluded.fee_type,
            fee_multiplier = excluded.fee_multiplier,
            updated_at = excluded.updated_at
        """,
        (
            series.ticker,
            series.title,
            series.category,
            series.fee_type,
            series.fee_multiplier,
            utcnow(),
        ),
    )


def upsert_market(conn: sqlite3.Connection, market: Market) -> None:
    now = utcnow()
    conn.execute(
        """
        INSERT INTO markets (
            ticker, event_ticker, series_ticker, title, subtitle,
            resolution_criteria, category, status, result,
            open_time, close_time, settlement_time, first_seen_at, last_seen_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(ticker) DO UPDATE SET
            title = excluded.title,
            subtitle = excluded.subtitle,
            resolution_criteria = excluded.resolution_criteria,
            category = excluded.category,
            status = excluded.status,
            result = excluded.result,
            close_time = excluded.close_time,
            settlement_time = excluded.settlement_time,
            last_seen_at = excluded.last_seen_at
        """,
        (
            market.ticker,
            market.event_ticker,
            market.series_ticker,
            market.title,
            market.subtitle,
            market.resolution_criteria,
            market.category,
            market.status,
            market.result,
            _iso(market.open_time),
            _iso(market.close_time),
            _iso(market.settlement_time),
            now,
            now,
        ),
    )


def record_snapshot(conn: sqlite3.Connection, market: Market) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO market_snapshots
            (ticker, ts, yes_bid, yes_ask, no_bid, last_price, volume)
        VALUES (?,?,?,?,?,?,?)
        """,
        (
            market.ticker,
            utcnow(),
            market.yes_bid,
            market.yes_ask,
            market.no_bid,
            market.last_price,
            market.volume,
        ),
    )


def is_eligible(market: Market) -> tuple[bool, str]:
    """Whether a market should enter the pipeline, and why not if it shouldn't.

    Returning the reason rather than a bare bool keeps "nothing synced" diagnosable
    instead of mysterious.
    """
    if not market.is_open:
        return False, f"status={market.status}"
    if not market.prices_in_whole_cents:
        # Sub-cent pricing; integer-cent storage would silently round real money.
        return False, "deci_cent pricing"
    if not market.resolution_criteria.strip():
        # The framings must answer the settlement question exactly. Without rules
        # text they would answer the headline instead, which is a different question.
        return False, "no resolution criteria"
    return True, ""


def sync_markets(
    conn: sqlite3.Connection,
    client: KalshiClient,
    *,
    limit: int | None = None,
    fetch_orderbooks: bool = True,
    categories: list[str] | None = None,
) -> dict[str, int]:
    """Sync in-scope open markets and record a price snapshot for each.

    Returns stage counts. Orderbook fetches are one request per market, so `limit`
    bounds both cost and wall-clock while developing.
    """
    wanted = categories if categories is not None else settings.categories
    counts = {"series": 0, "markets": 0, "skipped": 0}

    series_list = client.series_in_categories(wanted) if wanted else list(client.iter_series())
    for series in series_list:
        upsert_series(conn, series)
    counts["series"] = len(series_list)

    for series in series_list:
        if limit is not None and counts["markets"] >= limit:
            break

        for market in client.iter_markets(status="open", series_ticker=series.ticker):
            if limit is not None and counts["markets"] >= limit:
                break

            eligible, _reason = is_eligible(market)
            if not eligible:
                counts["skipped"] += 1
                continue

            # Category comes from the series; the market payload has none.
            market = market.model_copy(update={"category": series.category})
            upsert_market(conn, market)

            if fetch_orderbooks:
                quote = client.get_quote(market.ticker)
                # The orderbook is authoritative for tradeable prices; the markets
                # endpoint's own bid/ask can lag.
                if quote.yes_bid is not None or quote.no_bid is not None:
                    market = market.model_copy(
                        update={
                            "yes_bid": quote.yes_bid,
                            "yes_ask": quote.yes_ask,
                            "no_bid": quote.no_bid,
                        }
                    )

            record_snapshot(conn, market)
            counts["markets"] += 1

    return counts


def refresh_settlements(conn: sqlite3.Connection, client: KalshiClient) -> list[Market]:
    """Re-check markets we hold positions in for a settled result.

    A market can be closed well before it settles, so this keeps polling until an
    actual result appears. The outcome is never inferred from the last traded price.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT p.ticker FROM positions p
        LEFT JOIN settlements s ON s.ticker = p.ticker
        WHERE p.closed_at IS NULL AND s.ticker IS NULL
        """
    ).fetchall()

    settled: list[Market] = []
    for row in rows:
        market = client.get_market(row["ticker"])
        upsert_market(conn, market)
        if market.is_settled:
            settled.append(market)
    return settled
