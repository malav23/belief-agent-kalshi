"""SQLite schema and connection.

One file holds the whole pipeline's state. Every stage reads and writes here, which is
what makes stages independently runnable and a failed cycle debuggable after the fact.

Conventions: money and prices are integer cents; probabilities are REAL in [0, 1];
timestamps are ISO-8601 UTC strings.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from belief_agent.config import settings

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- One row per pipeline run. Stage counts make an empty result diagnosable.
CREATE TABLE IF NOT EXISTS cycles (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    mode              TEXT NOT NULL,
    markets_synced    INTEGER NOT NULL DEFAULT 0,
    articles_ingested INTEGER NOT NULL DEFAULT 0,
    links_created     INTEGER NOT NULL DEFAULT 0,
    markets_forecast  INTEGER NOT NULL DEFAULT 0,
    trades_opened     INTEGER NOT NULL DEFAULT 0,
    markets_settled   INTEGER NOT NULL DEFAULT 0,
    error             TEXT
);

-- Kalshi puts `category` on the series, not the market, so scope filtering starts
-- here. The series also carries the fee metadata the trade simulation needs.
CREATE TABLE IF NOT EXISTS series (
    ticker         TEXT PRIMARY KEY,
    title          TEXT NOT NULL DEFAULT '',
    category       TEXT,
    fee_type       TEXT,
    fee_multiplier INTEGER NOT NULL DEFAULT 1,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_series_category ON series(category);

CREATE TABLE IF NOT EXISTS markets (
    ticker              TEXT PRIMARY KEY,
    event_ticker        TEXT,
    series_ticker       TEXT,
    title               TEXT NOT NULL,
    subtitle            TEXT,
    resolution_criteria TEXT NOT NULL DEFAULT '',
    category            TEXT,
    status              TEXT NOT NULL,
    result              TEXT,
    open_time           TEXT,
    close_time          TEXT,
    settlement_time     TEXT,
    first_seen_at       TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_markets_status ON markets(status);
CREATE INDEX IF NOT EXISTS idx_markets_category ON markets(category);

-- Price history. Required for scoring: a forecast is only meaningful against the
-- price that prevailed when it was made.
CREATE TABLE IF NOT EXISTS market_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker     TEXT NOT NULL REFERENCES markets(ticker),
    ts         TEXT NOT NULL,
    yes_bid    INTEGER,
    yes_ask    INTEGER,
    no_bid     INTEGER,
    last_price INTEGER,
    volume     INTEGER,
    UNIQUE(ticker, ts)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_ticker_ts ON market_snapshots(ticker, ts DESC);

CREATE TABLE IF NOT EXISTS articles (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    title         TEXT NOT NULL,
    url           TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    summary       TEXT NOT NULL DEFAULT '',
    published_at  TEXT,
    fetched_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_articles_published ON articles(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_articles_source ON articles(source);

-- Retrieval score AND gate verdict are both kept, so "nothing matched" can be
-- diagnosed as either a retrieval miss or a gate rejection.
CREATE TABLE IF NOT EXISTS article_market_links (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker       TEXT NOT NULL REFERENCES markets(ticker),
    article_id   TEXT NOT NULL REFERENCES articles(id),
    score        REAL NOT NULL,
    gate_verdict INTEGER,
    gate_reason  TEXT,
    created_at   TEXT NOT NULL,
    UNIQUE(ticker, article_id)
);
CREATE INDEX IF NOT EXISTS idx_links_ticker ON article_market_links(ticker);

-- One row per framing per market. prompt_version is what keeps an old belief
-- explainable after a prompt changes.
CREATE TABLE IF NOT EXISTS forecast_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id            INTEGER REFERENCES cycles(id),
    ticker              TEXT NOT NULL REFERENCES markets(ticker),
    framing             TEXT NOT NULL,
    prompt_version      INTEGER NOT NULL,
    model               TEXT NOT NULL,
    effort              TEXT,
    probability         REAL NOT NULL CHECK(probability >= 0 AND probability <= 1),
    reasoning           TEXT NOT NULL DEFAULT '',
    key_evidence        TEXT NOT NULL DEFAULT '[]',
    biggest_uncertainty TEXT NOT NULL DEFAULT '',
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    error               TEXT,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_ticker ON forecast_runs(ticker, created_at DESC);

-- The aggregate. market_probability is captured at forecast time so the vs-market
-- baseline is computable later.
CREATE TABLE IF NOT EXISTS forecasts (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id           INTEGER REFERENCES cycles(id),
    ticker             TEXT NOT NULL REFERENCES markets(ticker),
    belief             REAL NOT NULL CHECK(belief >= 0 AND belief <= 1),
    spread             REAL NOT NULL,
    market_probability REAL,
    edge               REAL,
    gate_reason        TEXT NOT NULL DEFAULT '',
    traded             INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forecasts_ticker ON forecasts(ticker, created_at DESC);

CREATE TABLE IF NOT EXISTS trades (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id           INTEGER REFERENCES cycles(id),
    ticker             TEXT NOT NULL REFERENCES markets(ticker),
    forecast_id        INTEGER REFERENCES forecasts(id),
    side               TEXT NOT NULL CHECK(side IN ('yes','no')),
    contracts          INTEGER NOT NULL CHECK(contracts > 0),
    entry_price_cents  INTEGER NOT NULL,
    fee_cents          INTEGER NOT NULL,
    cost_cents         INTEGER NOT NULL,
    belief             REAL NOT NULL,
    market_probability REAL NOT NULL,
    opened_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades_ticker ON trades(ticker);

CREATE TABLE IF NOT EXISTS positions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker             TEXT NOT NULL REFERENCES markets(ticker),
    side               TEXT NOT NULL CHECK(side IN ('yes','no')),
    contracts          INTEGER NOT NULL,
    avg_entry_cents    INTEGER NOT NULL,
    fees_cents         INTEGER NOT NULL DEFAULT 0,
    opened_at          TEXT NOT NULL,
    closed_at          TEXT,
    realized_pnl_cents INTEGER
);
CREATE INDEX IF NOT EXISTS idx_positions_open ON positions(closed_at);

CREATE TABLE IF NOT EXISTS settlements (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker             TEXT NOT NULL REFERENCES markets(ticker),
    settled_yes        INTEGER NOT NULL,
    settled_at         TEXT NOT NULL,
    payout_cents       INTEGER NOT NULL,
    realized_pnl_cents INTEGER NOT NULL,
    recorded_at        TEXT NOT NULL,
    UNIQUE(ticker)
);

-- Append-only cash ledger. Bankroll is derived by summing, never stored as a
-- mutable balance that can drift out of sync with the trade log.
CREATE TABLE IF NOT EXISTS ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    ticker      TEXT,
    note        TEXT
);
"""


def utcnow() -> str:
    """Current time as an ISO-8601 UTC string, the project's storage format."""
    return datetime.now(UTC).isoformat()


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open a connection with the schema applied.

    Safe to call repeatedly — the schema is idempotent.
    """
    db_path = Path(path) if path is not None else settings.belief_agent_db
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def session(path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Wrap writes so a failed stage doesn't leave a half-written cycle behind."""
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# --- cycle bookkeeping ------------------------------------------------------


def start_cycle(conn: sqlite3.Connection, mode: str) -> int:
    cur = conn.execute("INSERT INTO cycles (started_at, mode) VALUES (?, ?)", (utcnow(), mode))
    return int(cur.lastrowid)


def finish_cycle(conn: sqlite3.Connection, cycle_id: int, **counts: int | str) -> None:
    if not counts:
        conn.execute("UPDATE cycles SET finished_at = ? WHERE id = ?", (utcnow(), cycle_id))
        return
    columns = ", ".join(f"{k} = ?" for k in counts)
    conn.execute(
        f"UPDATE cycles SET finished_at = ?, {columns} WHERE id = ?",
        (utcnow(), *counts.values(), cycle_id),
    )


def bankroll_cents(conn: sqlite3.Connection) -> int:
    """Current cash, derived from the append-only ledger."""
    row = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) AS total FROM ledger").fetchone()
    return int(row["total"])


def ensure_opening_balance(conn: sqlite3.Connection) -> None:
    """Seed the starting bankroll exactly once."""
    row = conn.execute("SELECT COUNT(*) AS n FROM ledger WHERE kind = 'opening_balance'").fetchone()
    if row["n"] == 0:
        conn.execute(
            "INSERT INTO ledger (ts, kind, amount_cents, note) VALUES (?,?,?,?)",
            (utcnow(), "opening_balance", settings.starting_bankroll_cents, "seed"),
        )
