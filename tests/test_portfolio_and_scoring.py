"""Trade policy, ledger, settlement, and scoring.

These are the pure-arithmetic parts where a silent error is most costly: a wrong fill
price or a dropped fee manufactures profit that never existed.
"""

from datetime import UTC, datetime

import pytest

from belief_agent import db
from belief_agent.config import settings
from belief_agent.kalshi.pricing import Quote
from belief_agent.models import Market
from belief_agent.portfolio import policy
from belief_agent.portfolio.ledger import holds_position, open_trade, total_fees_cents
from belief_agent.portfolio.settlement import mark_to_market_cents, settle_market
from belief_agent.scoring import metrics

BANKROLL = 100_000  # $1,000 in cents

# Real-shaped book: yes 36/37, no 63/64.
QUOTE = Quote(yes_bid=36, yes_ask=37, no_bid=63, no_ask=64)


def add_market(conn, ticker="KXFED-26SEP", status="active"):
    conn.execute(
        """INSERT INTO markets (ticker,title,status,first_seen_at,last_seen_at)
           VALUES (?,?,?,'now','now')""",
        (ticker, "Test market", status),
    )


def a_settled_market(ticker="KXFED-26SEP", *, yes: bool):
    return Market(
        ticker=ticker,
        title="t",
        status="settled",
        result="yes" if yes else "no",
        settlement_time=datetime(2026, 9, 17, tzinfo=UTC),
    )


# --- Kelly ------------------------------------------------------------------


def test_kelly_is_zero_without_edge():
    assert policy.kelly_fraction(0.40, 0.40) == 0
    assert policy.kelly_fraction(0.30, 0.40) == 0  # negative edge clamps to zero


def test_kelly_grows_with_edge():
    small = policy.kelly_fraction(0.45, 0.40)
    large = policy.kelly_fraction(0.70, 0.40)
    assert 0 < small < large


def test_kelly_handles_degenerate_prices():
    assert policy.kelly_fraction(0.5, 0.0) == 0
    assert policy.kelly_fraction(0.5, 1.0) == 0


# --- the two gates ----------------------------------------------------------


def test_trades_when_edge_and_agreement_both_pass():
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.trade is True
    assert d.side == "yes"
    assert d.contracts > 0


def test_refuses_when_framings_disagree_even_with_huge_edge():
    """Wide disagreement means the question is contested — the worst time to be sure."""
    d = policy.decide(belief=0.95, spread=0.60, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.trade is False
    assert "disagree" in d.reason


def test_refuses_when_edge_is_inside_the_noise():
    d = policy.decide(belief=0.37, spread=0.02, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.trade is False
    assert "below threshold" in d.reason


def test_refuses_when_spread_is_unmeasurable():
    """Fewer than two framings survived, so the confidence signal doesn't exist."""
    d = policy.decide(belief=0.90, spread=None, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.trade is False
    assert "unavailable" in d.reason


def test_refuses_an_untradeable_quote():
    one_sided = Quote(yes_bid=15, yes_ask=None, no_bid=None, no_ask=85)
    d = policy.decide(belief=0.90, spread=0.05, quote=one_sided, bankroll_cents=BANKROLL)
    assert d.trade is False


def test_refuses_when_already_holding():
    d = policy.decide(
        belief=0.90, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL, already_holding=True
    )
    assert d.trade is False
    assert "already holding" in d.reason


def test_every_refusal_carries_a_reason():
    """A cycle with no trades must be explainable from the database alone."""
    for kwargs in (
        {"belief": 0.37, "spread": 0.02},
        {"belief": 0.95, "spread": 0.60},
        {"belief": 0.90, "spread": None},
    ):
        d = policy.decide(quote=QUOTE, bankroll_cents=BANKROLL, **kwargs)
        assert d.reason.strip()


# --- side selection and fills -----------------------------------------------


def test_buys_no_when_the_market_looks_overpriced():
    d = policy.decide(belief=0.15, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.trade is True
    assert d.side == "no"
    assert d.entry_price_cents == 64  # the derived no ask


def test_fills_cross_the_spread_at_the_ask_never_the_mid():
    """Filling at mid is one of the two classic ways to fake a profitable backtest."""
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.entry_price_cents == QUOTE.yes_ask == 37
    assert d.entry_price_cents != QUOTE.mid


def test_every_fill_pays_a_fee():
    """The other classic way to fake profit is to drop the fee."""
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.fee_cents > 0
    assert d.total_outlay_cents == d.cost_cents + d.fee_cents


# --- sizing -----------------------------------------------------------------


def test_position_is_capped_as_a_fraction_of_bankroll():
    """Fractional Kelly plus a hard cap: full Kelly is ruinous on a wrong estimate."""
    d = policy.decide(belief=0.99, spread=0.01, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.cost_cents <= BANKROLL * settings.max_position_fraction + QUOTE.yes_ask


def test_tiny_bankroll_produces_no_trade_rather_than_zero_contracts():
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=50)
    assert d.trade is False
    assert "zero contracts" in d.reason


# --- ledger -----------------------------------------------------------------


def test_opening_a_trade_debits_cost_and_fee_separately(conn):
    add_market(conn)
    db.ensure_opening_balance(conn)
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)

    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.60, market_probability=0.365)

    assert db.bankroll_cents(conn) == BANKROLL - d.cost_cents - d.fee_cents
    assert total_fees_cents(conn) == d.fee_cents  # fee drag visible in its own right
    assert holds_position(conn, "KXFED-26SEP") is True


def test_bankroll_stays_derived_from_the_ledger(conn):
    add_market(conn)
    db.ensure_opening_balance(conn)
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.6, market_probability=0.365)

    summed = conn.execute("SELECT SUM(amount_cents) s FROM ledger").fetchone()["s"]
    assert db.bankroll_cents(conn) == summed


# --- settlement -------------------------------------------------------------


def test_winning_position_pays_full_notional(conn):
    add_market(conn)
    db.ensure_opening_balance(conn)
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.6, market_probability=0.365)

    pnl = settle_market(conn, a_settled_market(yes=True))

    expected = d.contracts * 100 - (d.contracts * d.entry_price_cents + d.fee_cents)
    assert pnl == expected
    assert pnl > 0
    assert holds_position(conn, "KXFED-26SEP") is False


def test_losing_position_loses_cost_plus_fee(conn):
    add_market(conn)
    db.ensure_opening_balance(conn)
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.6, market_probability=0.365)

    pnl = settle_market(conn, a_settled_market(yes=False))

    assert pnl == -(d.contracts * d.entry_price_cents + d.fee_cents)
    assert db.bankroll_cents(conn) == BANKROLL + pnl


def test_no_side_wins_when_the_market_resolves_no(conn):
    add_market(conn)
    db.ensure_opening_balance(conn)
    d = policy.decide(belief=0.15, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    assert d.side == "no"
    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.15, market_probability=0.365)

    assert settle_market(conn, a_settled_market(yes=False)) > 0


def test_closed_but_unsettled_market_does_not_settle(conn):
    """There is a lag between close and resolution; never infer from price."""
    add_market(conn)
    db.ensure_opening_balance(conn)
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.6, market_probability=0.365)

    unresolved = Market(ticker="KXFED-26SEP", title="t", status="closed", result=None)
    assert settle_market(conn, unresolved) is None
    assert holds_position(conn, "KXFED-26SEP") is True


def test_mark_to_market_uses_the_bid_not_the_mid(conn):
    """Marking an open book at mid flatters it; the bid is what could be sold into."""
    add_market(conn)
    db.ensure_opening_balance(conn)
    conn.execute(
        """INSERT INTO market_snapshots (ticker, ts, yes_bid, yes_ask, no_bid)
           VALUES ('KXFED-26SEP','2026-08-01T00:00:00+00:00',36,37,63)"""
    )
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.6, market_probability=0.365)

    assert mark_to_market_cents(conn) == d.contracts * 36


# --- scoring ----------------------------------------------------------------


def test_brier_rewards_confident_correctness():
    assert metrics.brier_score(1.0, True) == 0
    assert metrics.brier_score(0.0, True) == 1
    assert metrics.brier_score(0.5, True) == pytest.approx(0.25)


def test_log_loss_is_finite_at_the_extremes():
    """One overconfident forecast must not swamp every other observation."""
    assert metrics.log_loss(0.0, True) < float("inf")
    assert metrics.log_loss(1.0, False) < float("inf")


def _score_fixture(conn, belief, market_p, outcome_yes, ticker="M1"):
    add_market(conn, ticker)
    conn.execute(
        """INSERT INTO forecasts (ticker, belief, spread, market_probability, created_at)
           VALUES (?,?,?,?,?)""",
        (ticker, belief, 0.05, market_p, db.utcnow()),
    )
    conn.execute(
        """INSERT INTO settlements
             (ticker, settled_yes, settled_at, payout_cents, realized_pnl_cents, recorded_at)
           VALUES (?,?,?,?,?,?)""",
        (ticker, 1 if outcome_yes else 0, db.utcnow(), 0, 0, db.utcnow()),
    )


def test_scorecard_reports_the_market_baseline(conn):
    """Brier alone flatters any forecaster; the baseline is the real headline."""
    _score_fixture(conn, belief=0.90, market_p=0.50, outcome_yes=True)

    card = metrics.score(conn)
    assert card.n == 1
    assert card.brier < card.market_brier
    assert card.beats_market is True
    assert "Beating the market" in card.verdict()


def test_scorecard_says_plainly_when_the_agent_is_losing(conn):
    """An honest negative result is a better portfolio piece than a hidden one."""
    _score_fixture(conn, belief=0.10, market_p=0.50, outcome_yes=True)

    card = metrics.score(conn)
    assert card.beats_market is False
    assert "Losing to the market" in card.verdict()
    assert "better forecast" in card.verdict()


def test_scoring_uses_the_first_forecast_not_a_later_revision(conn):
    """Otherwise the score reflects hindsight, not prediction."""
    add_market(conn, "M1")
    for belief, ts in ((0.20, "2026-01-01T00:00:00+00:00"), (0.99, "2026-06-01T00:00:00+00:00")):
        conn.execute(
            """INSERT INTO forecasts (ticker, belief, spread, market_probability, created_at)
               VALUES ('M1',?,0.05,0.5,?)""",
            (belief, ts),
        )
    conn.execute(
        """INSERT INTO settlements
             (ticker, settled_yes, settled_at, payout_cents, realized_pnl_cents, recorded_at)
           VALUES ('M1',1,'x',0,0,'x')"""
    )

    card = metrics.score(conn)
    assert card.n == 1
    assert card.brier == pytest.approx(metrics.brier_score(0.20, True))


def test_empty_scorecard_is_honest_about_having_no_data(conn):
    card = metrics.score(conn)
    assert card.n == 0
    assert card.beats_market is None
    assert "No settled forecasts" in card.verdict()


def test_calibration_bins_skip_empty_buckets(conn):
    """An empty bin shown as zero looks like severe miscalibration where there's no data."""
    _score_fixture(conn, belief=0.85, market_p=0.5, outcome_yes=True, ticker="M1")
    _score_fixture(conn, belief=0.88, market_p=0.5, outcome_yes=False, ticker="M2")

    bins = metrics.calibration_bins(conn)
    assert len(bins) == 1
    assert bins[0]["n"] == 2
    assert bins[0]["observed"] == pytest.approx(0.5)


def test_equity_curve_accumulates_the_ledger(conn):
    add_market(conn)
    db.ensure_opening_balance(conn)
    d = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=BANKROLL)
    open_trade(conn, ticker="KXFED-26SEP", decision=d, belief=0.6, market_probability=0.365)

    curve = metrics.equity_curve(conn)
    assert curve[0]["balance_cents"] == BANKROLL
    assert curve[-1]["balance_cents"] == db.bankroll_cents(conn)
