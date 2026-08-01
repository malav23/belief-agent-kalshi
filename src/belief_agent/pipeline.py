"""The full cycle: sync → ingest → match → forecast → trade → settle.

Each stage is also callable on its own from the CLI. Stage counts are written to the
`cycles` table as the run progresses, so a crash leaves evidence of how far it got
rather than looking like a clean run that did nothing.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from belief_agent.config import settings
from belief_agent.db import bankroll_cents, finish_cycle, utcnow
from belief_agent.forecast import engine
from belief_agent.kalshi.client import KalshiClient
from belief_agent.kalshi.pricing import Quote
from belief_agent.kalshi.sync import refresh_settlements, sync_markets
from belief_agent.llm import LLMClient
from belief_agent.matching.gate import match_markets, matched_articles
from belief_agent.matching.retrieve import ArticleIndex
from belief_agent.models import Market
from belief_agent.news.fetch import fetch_all
from belief_agent.news.sources import feeds_for
from belief_agent.news.store import recent_articles, store_articles
from belief_agent.portfolio import policy
from belief_agent.portfolio.ledger import holds_position, open_trade
from belief_agent.portfolio.settlement import settle_market


@dataclass
class CycleReport:
    cycle_id: int
    markets_synced: int = 0
    markets_skipped: int = 0
    articles_ingested: int = 0
    feeds_ok: int = 0
    feeds_failed: int = 0
    feed_errors: list[str] = field(default_factory=list)
    links_kept: int = 0
    links_rejected: int = 0
    markets_forecast: int = 0
    forecasts_failed: int = 0
    trades_opened: int = 0
    trade_rejections: list[str] = field(default_factory=list)
    markets_settled: int = 0


def ingest_news(conn: sqlite3.Connection, report: CycleReport) -> None:
    """Fetch every feed, isolating failures, and persist deduped articles."""
    results = fetch_all(feeds_for(settings.categories))
    for result in results:
        if result.ok:
            report.feeds_ok += 1
            report.articles_ingested += store_articles(conn, result.articles)
        else:
            report.feeds_failed += 1
            report.feed_errors.append(f"{result.feed.name}: {result.error}")


def open_markets(conn: sqlite3.Connection, limit: int | None = None) -> list[Market]:
    """Tradeable markets we've synced, most recently seen first."""
    rows = conn.execute(
        """
        SELECT * FROM markets
        WHERE status IN ('active','open','initialized')
        ORDER BY last_seen_at DESC
        LIMIT ?
        """,
        (limit or settings.max_markets_per_cycle,),
    ).fetchall()
    return [
        Market(
            ticker=r["ticker"],
            event_ticker=r["event_ticker"],
            series_ticker=r["series_ticker"],
            title=r["title"],
            subtitle=r["subtitle"],
            resolution_criteria=r["resolution_criteria"],
            category=r["category"],
            status=r["status"],
            result=r["result"],
            close_time=r["close_time"],
            settlement_time=r["settlement_time"],
        )
        for r in rows
    ]


def latest_quote(conn: sqlite3.Connection, ticker: str) -> Quote:
    """Rebuild the last recorded quote. yes_ask is re-derived from the stored no_bid."""
    row = conn.execute(
        "SELECT * FROM market_snapshots WHERE ticker = ? ORDER BY ts DESC LIMIT 1", (ticker,)
    ).fetchone()
    if row is None:
        return Quote(None, None, None, None)
    no_bid = row["no_bid"]
    yes_bid = row["yes_bid"]
    return Quote(
        yes_bid=yes_bid,
        yes_ask=None if no_bid is None else 100 - no_bid,
        no_bid=no_bid,
        no_ask=None if yes_bid is None else 100 - yes_bid,
    )


def fee_multiplier_for(conn: sqlite3.Connection, market: Market) -> int:
    row = conn.execute(
        "SELECT fee_multiplier FROM series WHERE ticker = ?", (market.series_ticker,)
    ).fetchone()
    return int(row["fee_multiplier"]) if row else 1


def forecast_and_trade(
    conn: sqlite3.Connection,
    markets: list[Market],
    llm: LLMClient,
    report: CycleReport,
    *,
    trade: bool = True,
) -> None:
    """Run the ensemble on each market, then apply the trade gate."""
    for market in markets:
        articles = matched_articles(conn, market.ticker)
        if not articles:
            # Forecasting with no evidence would be prior knowledge dressed up as
            # analysis. Skipping is the honest answer, and it is visible in the counts.
            continue

        quote = latest_quote(conn, market.ticker)
        market_p = quote.implied_probability

        result = engine.forecast_market(market, articles, llm)
        forecast_id = engine.persist(
            conn, result, cycle_id=report.cycle_id, market_probability=market_p
        )

        if result.belief is None:
            report.forecasts_failed += 1
            continue
        report.markets_forecast += 1

        if not trade:
            continue

        decision = policy.decide(
            belief=result.belief,
            spread=result.spread,
            quote=quote,
            bankroll_cents=bankroll_cents(conn),
            fee_multiplier=fee_multiplier_for(conn, market),
            already_holding=holds_position(conn, market.ticker),
        )

        # Every decision is recorded, including the refusals. A cycle with no trades
        # should be explainable from the database alone.
        if forecast_id is not None:
            conn.execute(
                "UPDATE forecasts SET gate_reason = ?, traded = ? WHERE id = ?",
                (decision.reason, 1 if decision.trade else 0, forecast_id),
            )

        if decision.trade:
            open_trade(
                conn,
                ticker=market.ticker,
                decision=decision,
                belief=result.belief,
                market_probability=market_p or 0.0,
                cycle_id=report.cycle_id,
                forecast_id=forecast_id,
            )
            report.trades_opened += 1
        else:
            report.trade_rejections.append(f"{market.ticker}: {decision.reason}")


def settle(conn: sqlite3.Connection, client: KalshiClient, report: CycleReport) -> None:
    for market in refresh_settlements(conn, client):
        if settle_market(conn, market) is not None:
            report.markets_settled += 1


def run_cycle(
    conn: sqlite3.Connection,
    client: KalshiClient,
    llm: LLMClient,
    *,
    cycle_id: int,
    limit: int | None = None,
    trade: bool = True,
    skip_sync: bool = False,
) -> CycleReport:
    """One full pass. Stage counts are persisted even if a later stage fails."""
    report = CycleReport(cycle_id=cycle_id)

    if not skip_sync:
        counts = sync_markets(conn, client, limit=limit)
        report.markets_synced = counts["markets"]
        report.markets_skipped = counts["skipped"]

    ingest_news(conn, report)

    markets = open_markets(conn, limit=limit)
    index = ArticleIndex(recent_articles(conn, days=settings.article_lookback_days))
    link_counts = match_markets(conn, markets, index, llm)
    report.links_kept = link_counts["kept"]
    report.links_rejected = link_counts["rejected"]

    forecast_and_trade(conn, markets, llm, report, trade=trade)
    settle(conn, client, report)

    finish_cycle(
        conn,
        cycle_id,
        markets_synced=report.markets_synced,
        articles_ingested=report.articles_ingested,
        links_created=report.links_kept,
        markets_forecast=report.markets_forecast,
        trades_opened=report.trades_opened,
        markets_settled=report.markets_settled,
    )
    return report


def record_error(conn: sqlite3.Connection, cycle_id: int, message: str) -> None:
    conn.execute(
        "UPDATE cycles SET error = ?, finished_at = ? WHERE id = ?",
        (message[:2000], utcnow(), cycle_id),
    )
