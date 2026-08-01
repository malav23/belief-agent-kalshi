"""Trades, positions, and the cash ledger.

Cash is an append-only ledger and the bankroll is derived by summing it, never stored
as a mutable balance. A stored balance drifts out of sync with the trade log and then
there is no way to tell which is right.
"""

from __future__ import annotations

import sqlite3

from belief_agent.db import utcnow
from belief_agent.portfolio.policy import TradeDecision


def open_trade(
    conn: sqlite3.Connection,
    *,
    ticker: str,
    decision: TradeDecision,
    belief: float,
    market_probability: float,
    cycle_id: int | None = None,
    forecast_id: int | None = None,
) -> int:
    """Record a simulated fill: trade row, position, and the cash movement."""
    if not decision.trade or decision.side is None:
        raise ValueError("open_trade called with a non-trading decision")

    now = utcnow()
    cur = conn.execute(
        """
        INSERT INTO trades
            (cycle_id, ticker, forecast_id, side, contracts, entry_price_cents,
             fee_cents, cost_cents, belief, market_probability, opened_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            cycle_id,
            ticker,
            forecast_id,
            decision.side,
            decision.contracts,
            decision.entry_price_cents,
            decision.fee_cents,
            decision.cost_cents,
            belief,
            market_probability,
            now,
        ),
    )
    trade_id = int(cur.lastrowid)

    conn.execute(
        """
        INSERT INTO positions
            (ticker, side, contracts, avg_entry_cents, fees_cents, opened_at)
        VALUES (?,?,?,?,?,?)
        """,
        (
            ticker,
            decision.side,
            decision.contracts,
            decision.entry_price_cents,
            decision.fee_cents,
            now,
        ),
    )

    # Cost and fee are separate ledger lines so fee drag is visible in its own right.
    conn.execute(
        "INSERT INTO ledger (ts, kind, amount_cents, ticker, note) VALUES (?,?,?,?,?)",
        (now, "trade_open", -decision.cost_cents, ticker, f"{decision.contracts} {decision.side}"),
    )
    if decision.fee_cents:
        conn.execute(
            "INSERT INTO ledger (ts, kind, amount_cents, ticker, note) VALUES (?,?,?,?,?)",
            (now, "fee", -decision.fee_cents, ticker, "entry fee"),
        )
    return trade_id


def open_positions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM positions WHERE closed_at IS NULL").fetchall()


def holds_position(conn: sqlite3.Connection, ticker: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM positions WHERE ticker = ? AND closed_at IS NULL LIMIT 1", (ticker,)
    ).fetchone()
    return row is not None


def total_fees_cents(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COALESCE(-SUM(amount_cents), 0) AS f FROM ledger WHERE kind = 'fee'"
    ).fetchone()
    return int(row["f"])


def realized_pnl_cents(conn: sqlite3.Connection) -> int:
    """Net of everything except the opening balance — i.e. actual performance."""
    row = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) AS p FROM ledger WHERE kind != 'opening_balance'"
    ).fetchone()
    return int(row["p"])
