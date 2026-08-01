"""Settle resolved markets and realize P&L."""

from __future__ import annotations

import sqlite3

from belief_agent.db import utcnow
from belief_agent.models import Market

# A contract pays out its full notional on a win and nothing on a loss.
PAYOUT_CENTS = 100


def settle_market(conn: sqlite3.Connection, market: Market) -> int | None:
    """Close every open position in a settled market and book the result.

    Returns realized P&L in cents, or None if the market isn't actually settled.

    A market can be `closed` — untradeable — well before it resolves, so this
    deliberately requires a real result and never infers the outcome from price.
    """
    if not market.is_settled:
        return None

    settled_yes = market.settled_yes
    assert settled_yes is not None

    positions = conn.execute(
        "SELECT * FROM positions WHERE ticker = ? AND closed_at IS NULL", (market.ticker,)
    ).fetchall()
    if not positions:
        return None

    now = utcnow()
    total_payout = 0
    total_pnl = 0

    for pos in positions:
        won = (pos["side"] == "yes") == settled_yes
        payout = pos["contracts"] * PAYOUT_CENTS if won else 0
        outlay = pos["contracts"] * pos["avg_entry_cents"] + pos["fees_cents"]
        pnl = payout - outlay

        conn.execute(
            "UPDATE positions SET closed_at = ?, realized_pnl_cents = ? WHERE id = ?",
            (now, pnl, pos["id"]),
        )
        if payout:
            conn.execute(
                "INSERT INTO ledger (ts, kind, amount_cents, ticker, note) VALUES (?,?,?,?,?)",
                (now, "settlement", payout, market.ticker, f"{pos['contracts']} {pos['side']} won"),
            )
        total_payout += payout
        total_pnl += pnl

    conn.execute(
        """
        INSERT INTO settlements
            (ticker, settled_yes, settled_at, payout_cents, realized_pnl_cents, recorded_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(ticker) DO NOTHING
        """,
        (
            market.ticker,
            1 if settled_yes else 0,
            (market.settlement_time or market.close_time or "").isoformat()
            if market.settlement_time or market.close_time
            else now,
            total_payout,
            total_pnl,
            now,
        ),
    )
    return total_pnl


def mark_to_market_cents(conn: sqlite3.Connection) -> int:
    """Current value of open positions, marked at the conservative side of the book.

    Long YES is marked at the yes *bid* — what could actually be sold into, not the
    mid. Marking at mid flatters an open book.
    """
    rows = conn.execute(
        """
        SELECT p.*, s.yes_bid, s.yes_ask
        FROM positions p
        LEFT JOIN market_snapshots s ON s.id = (
            SELECT id FROM market_snapshots WHERE ticker = p.ticker ORDER BY ts DESC LIMIT 1
        )
        WHERE p.closed_at IS NULL
        """
    ).fetchall()

    value = 0
    for row in rows:
        if row["side"] == "yes":
            price = row["yes_bid"]
        else:
            # Selling NO means buying back YES at the ask; the NO bid is 100 - yes_ask.
            price = None if row["yes_ask"] is None else 100 - row["yes_ask"]
        if price is not None:
            value += row["contracts"] * price
    return value
