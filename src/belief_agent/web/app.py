"""Read-only FastAPI dashboard over the pipeline's SQLite database.

This app never triggers a cycle and never writes. It exists to make the agent's
reasoning inspectable: what it believed, why, what it traded, and — crucially —
whether it is actually beating the market.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from belief_agent import db
from belief_agent.config import settings
from belief_agent.portfolio.ledger import realized_pnl_cents, total_fees_cents
from belief_agent.portfolio.settlement import mark_to_market_cents
from belief_agent.scoring import metrics
from belief_agent.web import charts

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="Belief Agent", docs_url=None, redoc_url=None)


def get_conn() -> sqlite3.Connection:
    conn = db.connect()
    conn.row_factory = sqlite3.Row
    return conn


def cents(value: int | None) -> str:
    if value is None:
        return "—"
    return f"${value / 100:,.2f}"


def pct(value: float | None, places: int = 1) -> str:
    return "—" if value is None else f"{value * 100:.{places}f}%"


templates.env.filters["cents"] = cents
templates.env.filters["pct"] = pct


def render(request: Request, template: str, **context) -> HTMLResponse:
    return templates.TemplateResponse(request, template, context)


@app.get("/", response_class=HTMLResponse)
def overview(request: Request):
    conn = get_conn()
    try:
        db.ensure_opening_balance(conn)
        card = metrics.score(conn)
        curve = metrics.equity_curve(conn)
        open_marks = mark_to_market_cents(conn)
        cash = db.bankroll_cents(conn)

        counts = {
            name: conn.execute(f"SELECT COUNT(*) n FROM {name}").fetchone()["n"]
            for name in ("markets", "articles", "forecasts", "trades")
        }
        positions = conn.execute(
            """
            SELECT p.*, m.title FROM positions p
            JOIN markets m ON m.ticker = p.ticker
            WHERE p.closed_at IS NULL ORDER BY p.opened_at DESC
            """
        ).fetchall()
        recent = conn.execute("SELECT * FROM cycles ORDER BY started_at DESC LIMIT 5").fetchall()

        return render(
            request,
            "overview.html",
            card=card,
            counts=counts,
            cash=cash,
            open_marks=open_marks,
            equity=cash + open_marks,
            pnl=realized_pnl_cents(conn),
            fees=total_fees_cents(conn),
            positions=positions,
            cycles=recent,
            equity_chart=charts.timeseries(
                [([{"ts": p["ts"], "v": p["balance_cents"] / 100} for p in curve], 1, "Equity")],
                y_label_suffix="",
            ),
        )
    finally:
        conn.close()


@app.get("/markets", response_class=HTMLResponse)
def markets(request: Request):
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT m.ticker, m.title, m.category, m.status, m.close_time,
                   f.belief, f.spread, f.market_probability, f.edge,
                   f.gate_reason, f.traded, f.created_at
            FROM markets m
            LEFT JOIN forecasts f ON f.id = (
                SELECT id FROM forecasts WHERE ticker = m.ticker
                ORDER BY created_at DESC LIMIT 1
            )
            ORDER BY (f.edge IS NULL), ABS(COALESCE(f.edge, 0)) DESC
            """
        ).fetchall()
        return render(request, "markets.html", rows=rows)
    finally:
        conn.close()


@app.get("/markets/{ticker}", response_class=HTMLResponse)
def market_detail(request: Request, ticker: str):
    conn = get_conn()
    try:
        market = conn.execute("SELECT * FROM markets WHERE ticker = ?", (ticker,)).fetchone()
        if market is None:
            raise HTTPException(status_code=404, detail=f"unknown market {ticker}")

        forecast = conn.execute(
            "SELECT * FROM forecasts WHERE ticker = ? ORDER BY created_at DESC LIMIT 1",
            (ticker,),
        ).fetchone()
        runs = conn.execute(
            """
            SELECT * FROM forecast_runs WHERE ticker = ?
              AND created_at = (SELECT MAX(created_at) FROM forecast_runs WHERE ticker = ?)
            ORDER BY framing
            """,
            (ticker, ticker),
        ).fetchall()
        articles = conn.execute(
            """
            SELECT a.*, l.score, l.gate_verdict, l.gate_reason
            FROM article_market_links l JOIN articles a ON a.id = l.article_id
            WHERE l.ticker = ? ORDER BY l.gate_verdict DESC, l.score DESC
            """,
            (ticker,),
        ).fetchall()
        snapshots = conn.execute(
            "SELECT ts, yes_bid, yes_ask FROM market_snapshots WHERE ticker = ? ORDER BY ts",
            (ticker,),
        ).fetchall()
        beliefs = conn.execute(
            "SELECT created_at, belief FROM forecasts WHERE ticker = ? ORDER BY created_at",
            (ticker,),
        ).fetchall()
        trades = conn.execute(
            "SELECT * FROM trades WHERE ticker = ? ORDER BY opened_at DESC", (ticker,)
        ).fetchall()

        price_series = [
            {"ts": s["ts"], "v": (s["yes_bid"] + s["yes_ask"]) / 2}
            for s in snapshots
            if s["yes_bid"] is not None and s["yes_ask"] is not None
        ]
        belief_series = [{"ts": b["created_at"], "v": b["belief"] * 100} for b in beliefs]

        return render(
            request,
            "market_detail.html",
            market=market,
            forecast=forecast,
            runs=[dict(r) | {"evidence": json.loads(r["key_evidence"] or "[]")} for r in runs],
            articles=articles,
            trades=trades,
            history_chart=charts.timeseries(
                [(belief_series, 1, "Belief"), (price_series, 2, "Market mid")],
                y_label_suffix="%",
                y_min=0,
                y_max=100,
            ),
        )
    finally:
        conn.close()


@app.get("/trades", response_class=HTMLResponse)
def trades(request: Request):
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT t.*, m.title, s.settled_yes, p.realized_pnl_cents, p.closed_at
            FROM trades t
            JOIN markets m ON m.ticker = t.ticker
            LEFT JOIN settlements s ON s.ticker = t.ticker
            LEFT JOIN positions p ON p.ticker = t.ticker AND p.opened_at = t.opened_at
            ORDER BY t.opened_at DESC
            """
        ).fetchall()
        return render(
            request,
            "trades.html",
            rows=rows,
            fees=total_fees_cents(conn),
            pnl=realized_pnl_cents(conn),
        )
    finally:
        conn.close()


@app.get("/calibration", response_class=HTMLResponse)
def calibration(request: Request):
    conn = get_conn()
    try:
        card = metrics.score(conn)
        bins = metrics.calibration_bins(conn)
        return render(
            request,
            "calibration.html",
            card=card,
            bins=bins,
            chart=charts.calibration(bins),
        )
    finally:
        conn.close()


@app.get("/news", response_class=HTMLResponse)
def news(request: Request):
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT a.*, COUNT(l.id) AS matches,
                   SUM(COALESCE(l.gate_verdict, 0)) AS kept
            FROM articles a
            LEFT JOIN article_market_links l ON l.article_id = a.id
            GROUP BY a.id
            ORDER BY COALESCE(a.published_at, a.fetched_at) DESC
            LIMIT 200
            """
        ).fetchall()
        sources = conn.execute(
            """
            SELECT source, COUNT(*) n, MAX(fetched_at) last_seen
            FROM articles GROUP BY source ORDER BY n DESC
            """
        ).fetchall()
        return render(request, "news.html", rows=rows, sources=sources)
    finally:
        conn.close()


def serve() -> None:  # pragma: no cover - entrypoint
    import uvicorn

    uvicorn.run(app, host=settings.host, port=settings.port)
