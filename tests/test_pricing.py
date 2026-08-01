"""Price derivation from Kalshi's bids-only orderbook, and trading fees.

This is the highest-risk module in the project: getting the ask wrong, or dropping
the fee, silently manufactures profit in the simulated ledger.

Fixtures here are **real captured API responses**, not invented ones.
"""

import json
from pathlib import Path

import pytest

from belief_agent.kalshi.pricing import (
    Quote,
    best_bid,
    decimal_to_int,
    dollars_to_cents,
    is_linear_cent,
    quote_from_orderbook,
    trading_fee,
)

FIXTURES = Path(__file__).parent / "fixtures" / "kalshi"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


# --- unit conversion --------------------------------------------------------


def test_dollar_strings_convert_to_cents():
    """Every price on the wire is a 4dp dollar string, never cents."""
    assert dollars_to_cents("0.3600") == 36
    assert dollars_to_cents("0.0100") == 1
    assert dollars_to_cents("1.0000") == 100
    assert dollars_to_cents("0.6300") == 63


def test_missing_price_is_none_not_zero():
    """A missing quote is unknown, not free."""
    assert dollars_to_cents(None) is None
    assert dollars_to_cents("") is None


def test_sub_cent_price_raises_rather_than_rounding():
    """Silently rounding real money is worse than failing loudly."""
    with pytest.raises(ValueError, match="sub-cent"):
        dollars_to_cents("0.0250")


def test_fractional_quantities_truncate():
    """volume_fp and open_interest_fp arrive as decimals like '85566.49'."""
    assert decimal_to_int("85566.49") == 85566
    assert decimal_to_int("0.00") == 0
    assert decimal_to_int(None) is None


def test_deci_cent_markets_are_identified():
    assert is_linear_cent({"price_level_structure": "linear_cent"}) is True
    assert is_linear_cent({"price_level_structure": "deci_cent"}) is False
    assert is_linear_cent({}) is True  # absent field defaults to whole cents


# --- best_bid ---------------------------------------------------------------


def test_best_bid_takes_the_highest_price():
    # Levels are [price_dollars, size] decimal-string pairs, ascending in practice.
    assert best_bid([["0.3800", "1200"], ["0.4200", "350"], ["0.4000", "800"]]) == 42


def test_best_bid_of_empty_or_missing_side_is_none():
    assert best_bid([]) is None
    assert best_bid(None) is None


def test_best_bid_ignores_zero_size_levels():
    """A zero-size level is not real liquidity."""
    assert best_bid([["0.3800", "1200"], ["0.9000", "0.00"]]) == 38


def test_best_bid_skips_unparseable_levels_rather_than_crashing():
    """One malformed level must not lose the whole book."""
    assert best_bid([["0.3800", "1200"], ["junk", "5"], ["0.4000", "10"]]) == 40


# --- quote derivation (the core of the module) ------------------------------


def test_yes_ask_is_derived_from_the_best_no_bid_on_real_data():
    """The orderbook has no ask side. yes_ask must be 100 - best_no_bid.

    Cross-checked against the live market's own yes_ask_dollars: this book has best
    yes bid 0.36 and best no bid 0.63, and Kalshi reports yes_ask 0.3700.
    """
    q = quote_from_orderbook(load("orderbook_real.json"))

    assert q.yes_bid == 36
    assert q.no_bid == 63
    assert q.yes_ask == 37  # 100 - 63  <-- the whole point
    assert q.no_ask == 64  # 100 - 36
    assert q.is_tradeable is True


def test_derived_ask_matches_the_markets_endpoint():
    """Independent confirmation the derivation is right, not just self-consistent."""
    q = quote_from_orderbook(load("orderbook_real.json"))
    market = load("markets_real.json")["markets"][0]

    assert dollars_to_cents(market["yes_ask_dollars"]) == q.yes_ask
    assert dollars_to_cents(market["yes_bid_dollars"]) == q.yes_bid


def test_mid_sits_between_yes_bid_and_derived_yes_ask():
    q = quote_from_orderbook(load("orderbook_real.json"))
    assert q.mid == pytest.approx(36.5)
    assert q.implied_probability == pytest.approx(0.365)


def test_one_sided_book_yields_no_tradeable_yes_ask():
    """No NO bids means YES cannot be bought. That is None, not 100."""
    q = quote_from_orderbook(
        {"orderbook_fp": {"yes_dollars": [["0.1500", "150"]], "no_dollars": None}}
    )

    assert q.yes_bid == 15
    assert q.no_bid is None
    assert q.yes_ask is None
    assert q.mid is None
    assert q.is_tradeable is False


def test_empty_orderbook_is_all_none():
    q = quote_from_orderbook({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}})
    assert q == Quote(yes_bid=None, yes_ask=None, no_bid=None, no_ask=None)
    assert q.is_tradeable is False


def test_crossed_book_is_rejected_rather_than_priced():
    """yes_bid >= yes_ask is nonsense; refuse to quote rather than emit a fake edge."""
    # yes bid 60 with no bid 55 implies yes_ask 45 -> bid above ask.
    q = quote_from_orderbook(
        {"orderbook_fp": {"yes_dollars": [["0.6000", "100"]], "no_dollars": [["0.5500", "100"]]}}
    )
    assert q.is_tradeable is False
    assert q.mid is None


def test_legacy_orderbook_shape_still_parses():
    """Degrade rather than crash if Kalshi renames the wrapper or side keys back."""
    q = quote_from_orderbook({"orderbook": {"yes": [["0.4200", "10"]], "no": [["0.5500", "10"]]}})
    assert q.yes_bid == 42
    assert q.yes_ask == 45


# --- fees -------------------------------------------------------------------


def test_fee_is_largest_near_fifty_cents():
    """Fee is quadratic in price: it peaks at 50c and shrinks toward the extremes."""
    at_50 = trading_fee(contracts=100, price_cents=50)
    at_10 = trading_fee(contracts=100, price_cents=10)
    at_90 = trading_fee(contracts=100, price_cents=90)

    assert at_50 > at_10
    assert at_50 > at_90
    assert at_10 == at_90  # symmetric about 50


def test_fee_rounds_up_to_the_next_cent():
    # 0.07 * 1 * 0.50 * 0.50 = 0.0175 dollars = 1.75c -> 2c
    assert trading_fee(contracts=1, price_cents=50) == 2


def test_fee_scales_with_contract_count():
    assert trading_fee(contracts=200, price_cents=50) == 2 * trading_fee(
        contracts=100, price_cents=50
    )


def test_fee_is_never_zero_for_an_ordinary_trade():
    """Rounding up means even a deep-out-of-the-money contract pays something."""
    assert trading_fee(contracts=1, price_cents=1) >= 1
    assert trading_fee(contracts=1, price_cents=99) >= 1


def test_zero_fee_multiplier_series_pays_nothing():
    """Some series carry fee_multiplier 0. That is the one legitimate zero fee."""
    assert trading_fee(contracts=100, price_cents=50, multiplier=0) == 0


def test_fee_multiplier_scales_the_charge():
    base = trading_fee(contracts=100, price_cents=50, multiplier=1)
    assert trading_fee(contracts=100, price_cents=50, multiplier=2) == 2 * base


def test_fee_rejects_nonsense_input():
    with pytest.raises(ValueError):
        trading_fee(contracts=0, price_cents=50)
    with pytest.raises(ValueError):
        trading_fee(contracts=10, price_cents=0)
    with pytest.raises(ValueError):
        trading_fee(contracts=10, price_cents=100)
