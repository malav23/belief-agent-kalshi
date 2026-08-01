"""Schema behavior and the series-driven market sync stage."""

import json
import sqlite3
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
import respx

from belief_agent import db
from belief_agent.config import settings
from belief_agent.kalshi.client import BASE_URL, KalshiClient, market_from_payload
from belief_agent.kalshi.sync import is_eligible, record_snapshot, sync_markets, upsert_market

FIXTURES = Path(__file__).parent / "fixtures" / "kalshi"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def a_market(**overrides):
    payload = deepcopy(load("markets_real.json")["markets"][0]) | overrides
    return market_from_payload(payload)


@pytest.fixture
def kalshi():
    with KalshiClient(sleep=lambda _: None) as c:
        yield c


def mock_api(series_json=None, markets_json=None, orderbook_json=None):
    respx.get(f"{BASE_URL}/series").mock(
        return_value=httpx.Response(200, json=series_json or load("series_real.json"))
    )
    respx.get(f"{BASE_URL}/markets").mock(
        return_value=httpx.Response(200, json=markets_json or load("markets_real.json"))
    )
    return respx.get(url__regex=rf"{BASE_URL}/markets/.+/orderbook").mock(
        return_value=httpx.Response(200, json=orderbook_json or load("orderbook_real.json"))
    )


# --- schema -----------------------------------------------------------------


def test_schema_is_idempotent(tmp_path):
    path = tmp_path / "x.db"
    db.connect(path).close()
    db.connect(path).close()  # must not raise


def test_probability_outside_zero_one_is_rejected(conn):
    """The DB is the last line of defence against a malformed belief."""
    upsert_market(conn, a_market())
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
        conn.execute(
            "INSERT INTO forecasts (ticker, belief, spread, created_at) VALUES (?,?,?,?)",
            ("KXRECSSNBER-27", 1.4, 0.1, db.utcnow()),
        )


def test_trade_side_is_constrained(conn):
    upsert_market(conn, a_market())
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
        conn.execute(
            """INSERT INTO trades (ticker, side, contracts, entry_price_cents,
                                   fee_cents, cost_cents, belief,
                                   market_probability, opened_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("KXRECSSNBER-27", "maybe", 10, 45, 2, 450, 0.6, 0.45, db.utcnow()),
        )


# --- bankroll ---------------------------------------------------------------


def test_bankroll_is_derived_from_the_ledger(conn):
    db.ensure_opening_balance(conn)
    assert db.bankroll_cents(conn) == settings.starting_bankroll_cents

    conn.execute(
        "INSERT INTO ledger (ts, kind, amount_cents) VALUES (?,?,?)",
        (db.utcnow(), "trade_open", -5_000),
    )
    assert db.bankroll_cents(conn) == settings.starting_bankroll_cents - 5_000


def test_opening_balance_is_seeded_only_once(conn):
    for _ in range(3):
        db.ensure_opening_balance(conn)
    assert db.bankroll_cents(conn) == settings.starting_bankroll_cents


# --- upsert -----------------------------------------------------------------


def test_upsert_updates_without_duplicating(conn):
    upsert_market(conn, a_market())
    upsert_market(conn, a_market(status="closed", title="Updated title"))

    rows = conn.execute("SELECT * FROM markets").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "closed"
    assert rows[0]["title"] == "Updated title"


def test_upsert_preserves_first_seen_at(conn):
    """first_seen_at must survive updates — it is how market age is known."""
    upsert_market(conn, a_market())
    original = conn.execute("SELECT first_seen_at FROM markets").fetchone()[0]

    upsert_market(conn, a_market(title="Later"))
    assert conn.execute("SELECT first_seen_at FROM markets").fetchone()[0] == original


def test_snapshot_records_the_no_bid_for_later_audit(conn):
    """Storing no_bid lets yes_ask be re-derived and checked after the fact."""
    m = a_market()
    upsert_market(conn, m)
    record_snapshot(conn, m)

    row = conn.execute("SELECT * FROM market_snapshots").fetchone()
    assert row["yes_bid"] == 36
    assert row["no_bid"] == 63
    assert row["yes_ask"] == 37


# --- eligibility ------------------------------------------------------------


def test_open_linear_cent_market_with_rules_is_eligible():
    ok, reason = is_eligible(a_market())
    assert ok is True
    assert reason == ""


def test_closed_market_is_skipped_with_a_reason():
    ok, reason = is_eligible(a_market(status="settled"))
    assert ok is False
    assert "settled" in reason


def test_deci_cent_market_is_skipped():
    """Sub-cent pricing cannot be stored as integer cents without rounding money."""
    ok, reason = is_eligible(a_market(price_level_structure="deci_cent"))
    assert ok is False
    assert "deci_cent" in reason


def test_market_without_resolution_criteria_is_skipped():
    """The framings must answer the settlement question, not the headline."""
    ok, reason = is_eligible(a_market(rules_primary=""))
    assert ok is False
    assert "resolution criteria" in reason


# --- sync stage -------------------------------------------------------------


@respx.mock
def test_sync_filters_to_in_scope_categories(conn):
    """Sports, Crypto, and Weather series must never enter the pipeline."""
    mock_api()

    counts = sync_markets(conn, KalshiClient(sleep=lambda _: None), categories=["Economics"])

    cats = {r["category"] for r in conn.execute("SELECT DISTINCT category FROM series")}
    assert cats == {"Economics"}
    assert counts["series"] >= 1


@respx.mock
def test_sync_stamps_the_series_category_onto_markets(conn):
    """Markets carry no category of their own; it must be joined from the series."""
    mock_api()
    sync_markets(conn, KalshiClient(sleep=lambda _: None), categories=["Economics"], limit=1)

    row = conn.execute("SELECT category FROM markets LIMIT 1").fetchone()
    assert row["category"] == "Economics"


@respx.mock
def test_sync_limit_caps_orderbook_requests(conn):
    """--limit is the cost guard; it must bound requests, not just rows written."""
    book = mock_api()
    counts = sync_markets(
        conn, KalshiClient(sleep=lambda _: None), categories=["Economics"], limit=1
    )

    assert counts["markets"] == 1
    assert book.call_count == 1


@respx.mock
def test_sync_prefers_orderbook_prices_over_the_markets_endpoint(conn):
    """The markets endpoint's bid/ask can lag; the orderbook is authoritative."""
    stale = deepcopy(load("markets_real.json"))
    stale["markets"][0]["yes_bid_dollars"] = "0.1000"
    stale["markets"][0]["yes_ask_dollars"] = "0.1100"
    mock_api(markets_json=stale)

    sync_markets(conn, KalshiClient(sleep=lambda _: None), categories=["Economics"], limit=1)

    row = conn.execute("SELECT * FROM market_snapshots LIMIT 1").fetchone()
    assert row["yes_bid"] == 36  # from the orderbook, not the stale 10
    assert row["yes_ask"] == 37


@respx.mock
def test_sync_without_orderbooks_makes_no_orderbook_requests(conn):
    book = mock_api()
    sync_markets(
        conn,
        KalshiClient(sleep=lambda _: None),
        categories=["Economics"],
        fetch_orderbooks=False,
    )
    assert book.call_count == 0


@respx.mock
def test_sync_counts_skipped_markets_rather_than_hiding_them(conn):
    """'Nothing synced' must be diagnosable, not mysterious."""
    ineligible = deepcopy(load("markets_real.json"))
    for m in ineligible["markets"]:
        m["rules_primary"] = ""
    mock_api(markets_json=ineligible)

    counts = sync_markets(conn, KalshiClient(sleep=lambda _: None), categories=["Economics"])

    assert counts["markets"] == 0
    assert counts["skipped"] > 0


# --- cycle bookkeeping ------------------------------------------------------


def test_cycle_records_stage_counts(conn):
    cycle_id = db.start_cycle(conn, "fixtures")
    db.finish_cycle(conn, cycle_id, markets_synced=12, articles_ingested=340)

    row = conn.execute("SELECT * FROM cycles WHERE id = ?", (cycle_id,)).fetchone()
    assert row["markets_synced"] == 12
    assert row["articles_ingested"] == 340
    assert row["finished_at"] is not None


def test_unfinished_cycle_is_visible_as_incomplete(conn):
    """A crashed stage must leave evidence, not look like a clean run."""
    db.start_cycle(conn, "live")
    row = conn.execute("SELECT * FROM cycles ORDER BY id DESC LIMIT 1").fetchone()
    assert row["finished_at"] is None
