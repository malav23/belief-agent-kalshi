"""Command-line entrypoint.

Every pipeline stage is a standalone command. That is what makes a failed cycle
debuggable — you can re-run one stage without repeating the expensive ones.
"""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

from belief_agent import pipeline
from belief_agent.config import settings
from belief_agent.db import (
    bankroll_cents,
    ensure_opening_balance,
    finish_cycle,
    session,
    start_cycle,
)
from belief_agent.kalshi.client import KalshiClient
from belief_agent.kalshi.sync import sync_markets
from belief_agent.llm import AnthropicClient, LLMError
from belief_agent.matching.gate import match_markets
from belief_agent.matching.retrieve import ArticleIndex
from belief_agent.news.store import recent_articles, source_counts
from belief_agent.scoring import metrics

app = typer.Typer(
    help="News-driven forecasting and paper trading on Kalshi.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()


def _llm():
    try:
        return AnthropicClient()
    except LLMError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(code=1) from exc


# --- stages -----------------------------------------------------------------


@app.command()
def sync(
    limit: int | None = typer.Option(None, "--limit", "-n", help="Cap markets synced."),
    no_orderbooks: bool = typer.Option(False, "--no-orderbooks", help="Skip orderbook fetches."),
) -> None:
    """Pull in-scope open markets and record a price snapshot for each."""
    with session() as conn:
        ensure_opening_balance(conn)
        cycle_id = start_cycle(conn, settings.belief_agent_mode)

        with KalshiClient() as client, console.status("Fetching series catalogue..."):
            counts = sync_markets(conn, client, limit=limit, fetch_orderbooks=not no_orderbooks)

        finish_cycle(conn, cycle_id, markets_synced=counts["markets"])
        console.print(
            f"[green]Synced {counts['markets']} markets[/] from {counts['series']} series "
            f"([yellow]{counts['skipped']} skipped[/]) — cycle {cycle_id}"
        )
        if counts["markets"] == 0:
            console.print(
                "[yellow]Nothing synced.[/] Check `categories` in config.py — "
                "category lives on the series, not the market."
            )


@app.command()
def ingest() -> None:
    """Fetch every news feed and persist deduped articles."""
    with session() as conn:
        report = pipeline.CycleReport(cycle_id=0)
        with console.status("Fetching feeds..."):
            pipeline.ingest_news(conn, report)

        console.print(
            f"[green]{report.articles_ingested} new articles[/] "
            f"from {report.feeds_ok} feeds ([yellow]{report.feeds_failed} failed[/])"
        )
        for err in report.feed_errors:
            console.print(f"  [yellow]{err}[/]")


@app.command()
def match(limit: int | None = typer.Option(None, "--limit", "-n")) -> None:
    """Link recent articles to markets via BM25 retrieval plus the relevance gate."""
    llm = _llm()
    with session() as conn:
        markets = pipeline.open_markets(conn, limit=limit)
        index = ArticleIndex(recent_articles(conn, days=settings.article_lookback_days))
        console.print(f"Matching {len(markets)} markets against {len(index)} articles...")

        counts = match_markets(conn, markets, index, llm)
        console.print(
            f"[green]{counts['kept']} kept[/] / {counts['rejected']} rejected "
            f"from {counts['considered']} candidates"
            + (f" ([red]{counts['errors']} gate errors[/])" if counts["errors"] else "")
        )


@app.command()
def forecast(
    limit: int | None = typer.Option(None, "--limit", "-n"),
    no_trade: bool = typer.Option(False, "--no-trade", help="Forecast without trading."),
) -> None:
    """Run the ensemble on matched markets, then apply the trade gate."""
    llm = _llm()
    with session() as conn:
        ensure_opening_balance(conn)
        cycle_id = start_cycle(conn, settings.belief_agent_mode)
        report = pipeline.CycleReport(cycle_id=cycle_id)
        markets = pipeline.open_markets(conn, limit=limit)

        with console.status(f"Forecasting {len(markets)} markets..."):
            pipeline.forecast_and_trade(conn, markets, llm, report, trade=not no_trade)

        finish_cycle(
            conn,
            cycle_id,
            markets_forecast=report.markets_forecast,
            trades_opened=report.trades_opened,
        )
        _print_report(report)


@app.command()
def run(
    limit: int | None = typer.Option(None, "--limit", "-n", help="Cap markets per cycle."),
    no_trade: bool = typer.Option(False, "--no-trade"),
    skip_sync: bool = typer.Option(False, "--skip-sync", help="Reuse already-synced markets."),
) -> None:
    """One full cycle: sync, ingest, match, forecast, trade, settle."""
    llm = _llm()
    with session() as conn:
        ensure_opening_balance(conn)
        cycle_id = start_cycle(conn, settings.belief_agent_mode)
        try:
            with console.status("Running cycle..."):
                report = pipeline.run_cycle(
                    conn,
                    KalshiClient(),
                    llm,
                    cycle_id=cycle_id,
                    limit=limit,
                    trade=not no_trade,
                    skip_sync=skip_sync,
                )
        except Exception as exc:
            # Record the failure so the cycle isn't left looking like a clean no-op.
            pipeline.record_error(conn, cycle_id, f"{type(exc).__name__}: {exc}")
            console.print(f"[red]Cycle {cycle_id} failed:[/] {exc}")
            raise typer.Exit(code=1) from exc

        _print_report(report)


@app.command()
def settle() -> None:
    """Re-check markets with open positions and realize any that resolved."""
    with session() as conn:
        report = pipeline.CycleReport(cycle_id=0)
        with KalshiClient() as client:
            pipeline.settle(conn, client, report)
        console.print(f"[green]{report.markets_settled} markets settled[/]")


# --- reporting --------------------------------------------------------------


def _print_report(report: pipeline.CycleReport) -> None:
    table = Table(title=f"Cycle {report.cycle_id}", show_header=False)
    table.add_row("markets synced", str(report.markets_synced))
    table.add_row("markets skipped", str(report.markets_skipped))
    table.add_row("articles ingested", str(report.articles_ingested))
    table.add_row("feeds ok / failed", f"{report.feeds_ok} / {report.feeds_failed}")
    table.add_row("links kept / rejected", f"{report.links_kept} / {report.links_rejected}")
    table.add_row("markets forecast", str(report.markets_forecast))
    table.add_row("forecasts failed", str(report.forecasts_failed))
    table.add_row("trades opened", str(report.trades_opened))
    table.add_row("markets settled", str(report.markets_settled))
    console.print(table)

    for err in report.feed_errors:
        console.print(f"  [yellow]feed: {err}[/]")
    # Refusals are the interesting output when a cycle trades nothing.
    for reason in report.trade_rejections[:10]:
        console.print(f"  [dim]no trade — {reason}[/]")


@app.command()
def score() -> None:
    """Brier, log loss, calibration, and the agent-vs-market baseline."""
    with session() as conn:
        card = metrics.score(conn)
        console.print(f"\n[bold]{card.verdict()}[/]\n")

        if card.n:
            table = Table(show_header=True)
            table.add_column("metric")
            table.add_column("agent", justify="right")
            table.add_column("market", justify="right")
            table.add_row(
                "Brier",
                f"{card.brier:.4f}",
                f"{card.market_brier:.4f}" if card.market_brier else "—",
            )
            table.add_row(
                "log loss",
                f"{card.log_loss:.4f}",
                f"{card.market_log_loss:.4f}" if card.market_log_loss else "—",
            )
            table.add_row(
                "accuracy", f"{card.accuracy:.1%}" if card.accuracy is not None else "—", "—"
            )
            console.print(table)

            bins = metrics.calibration_bins(conn)
            if bins:
                cal = Table(title="Calibration by decile")
                cal.add_column("bucket")
                cal.add_column("n", justify="right")
                cal.add_column("predicted", justify="right")
                cal.add_column("observed", justify="right")
                for b in bins:
                    cal.add_row(
                        f"{b['bin_low']:.0%}–{b['bin_high']:.0%}",
                        str(b["n"]),
                        f"{b['predicted']:.1%}",
                        f"{b['observed']:.1%}",
                    )
                console.print(cal)


@app.command()
def status() -> None:
    """Show what is currently in the database."""
    with session() as conn:
        ensure_opening_balance(conn)
        counts = {
            name: conn.execute(f"SELECT COUNT(*) AS n FROM {name}").fetchone()["n"]
            for name in (
                "series",
                "markets",
                "market_snapshots",
                "articles",
                "article_market_links",
                "forecast_runs",
                "forecasts",
                "trades",
                "positions",
            )
        }

        table = Table(title="Belief Agent", show_header=False)
        table.add_row("database", str(settings.belief_agent_db))
        table.add_row("mode", settings.belief_agent_mode)
        for name, n in counts.items():
            table.add_row(name, str(n))
        table.add_row("bankroll", f"${bankroll_cents(conn) / 100:,.2f}")
        console.print(table)

        row = conn.execute("SELECT * FROM cycles ORDER BY started_at DESC LIMIT 1").fetchone()
        if row is None:
            console.print("[yellow]No cycles run yet.[/]")
            return

        last = Table(title=f"Last cycle (#{row['id']})", show_header=False)
        last.add_row("started", row["started_at"])
        last.add_row("finished", row["finished_at"] or "[yellow]incomplete[/]")
        for field in (
            "markets_synced",
            "articles_ingested",
            "links_created",
            "markets_forecast",
            "trades_opened",
            "markets_settled",
        ):
            last.add_row(field, str(row[field]))
        if row["error"]:
            last.add_row("error", f"[red]{row['error']}[/]")
        console.print(last)


@app.command()
def feeds() -> None:
    """Per-source article counts — the first thing to check when ingest looks thin."""
    with session() as conn:
        rows = source_counts(conn, days=7)
        if not rows:
            console.print("[yellow]No articles in the last 7 days.[/]")
            return
        table = Table(title="Sources (7 days)")
        table.add_column("source")
        table.add_column("articles", justify="right")
        table.add_column("last fetched")
        for r in rows:
            table.add_row(r["source"], str(r["n"]), (r["last_seen"] or "")[:16])
        console.print(table)


@app.command()
def markets(limit: int = typer.Option(20, "--limit", "-n")) -> None:
    """List tracked markets with their latest recorded price."""
    with session() as conn:
        rows = conn.execute(
            """
            SELECT m.ticker, m.category, m.status, m.title, s.yes_bid, s.yes_ask
            FROM markets m
            LEFT JOIN market_snapshots s ON s.id = (
                SELECT id FROM market_snapshots WHERE ticker = m.ticker ORDER BY ts DESC LIMIT 1
            )
            ORDER BY m.last_seen_at DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()

    if not rows:
        console.print("[yellow]No markets synced yet. Run `belief-agent sync`.[/]")
        return

    table = Table()
    for col in ("ticker", "cat", "status"):
        table.add_column(col)
    table.add_column("bid", justify="right")
    table.add_column("ask", justify="right")
    table.add_column("title")
    for r in rows:
        table.add_row(
            r["ticker"],
            r["category"] or "-",
            r["status"],
            "-" if r["yes_bid"] is None else f"{r['yes_bid']}c",
            "-" if r["yes_ask"] is None else f"{r['yes_ask']}c",
            (r["title"] or "")[:52],
        )
    console.print(table)


@app.command()
def serve(
    host: str = typer.Option(None, "--host"),
    port: int = typer.Option(None, "--port"),
) -> None:
    """Run the read-only dashboard."""
    import uvicorn

    from belief_agent.web.app import app as web_app

    h, p = host or settings.host, port or settings.port
    console.print(f"[green]Dashboard:[/] http://{h}:{p}")
    uvicorn.run(web_app, host=h, port=p, log_level="warning")


if __name__ == "__main__":
    app()
