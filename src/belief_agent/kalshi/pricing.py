"""Price and fee derivation.

All field shapes here were verified against the live API on 2026-08-01.

Two things drive this module's design:

1. **The orderbook returns only bids, on both sides.** There is no ask array. To buy
   YES you cross against the best NO bid::

       yes_ask = 100 - best_no_bid
       no_ask  = 100 - best_yes_bid

   Verified live: a book with best yes bid $0.36 and best no bid $0.63 has the market
   reporting ``yes_ask_dollars = "0.3700"`` — exactly ``1 - 0.63``.

2. **Everything on the wire is dollar-denominated decimal strings**, not cents.
   Prices look like ``"0.3600"`` and sizes like ``"25147.49"`` (sizes are fractional).
   This project stores integer cents, so conversion happens here and only here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any

# Contracts settle at 100c (YES) or 0c (NO). Live quotes sit strictly between.
PRICE_MIN_CENTS = 1
PRICE_MAX_CENTS = 99

# Kalshi's trading fee is quadratic in price: it peaks at 50c and shrinks toward the
# extremes. The series object confirms the shape via `fee_type`, which is one of
# "quadratic" or "quadratic_with_maker_fees", plus an integer `fee_multiplier`.
#
# VERIFY the coefficient and rounding against Kalshi's published fee schedule before
# trusting P&L figures. The quadratic *shape* is confirmed from the API; the 0.07
# coefficient is not.
#   Shape verified from /series fee_type: 2026-08-01
#   Coefficient verified: NOT YET VERIFIED
FEE_COEFFICIENT = Decimal("0.07")

# Kalshi prices some markets in sub-cent increments. Integer cents cannot represent
# those without silently rounding real money, so such markets are excluded upstream.
LINEAR_CENT = "linear_cent"


@dataclass(frozen=True)
class Quote:
    """A point-in-time two-sided quote, in integer cents.

    ``yes_ask`` and ``no_ask`` are *derived*, never read from the orderbook.
    """

    yes_bid: int | None
    yes_ask: int | None
    no_bid: int | None
    no_ask: int | None

    @property
    def is_tradeable(self) -> bool:
        """True when YES can actually be bought at a sane price.

        False for an empty book, a one-sided book (nobody offering the other side),
        or a crossed book (bid at or above ask, which is nonsense — refuse to quote
        rather than emit a fake edge).
        """
        if self.yes_bid is None or self.yes_ask is None:
            return False
        return self.yes_bid < self.yes_ask

    @property
    def mid(self) -> float | None:
        """Midpoint of the yes bid and the derived yes ask.

        Used as the market's implied probability for edge computation — never as a
        fill price. Simulated buys cross the spread at the ask.
        """
        if not self.is_tradeable:
            return None
        assert self.yes_bid is not None and self.yes_ask is not None
        return (self.yes_bid + self.yes_ask) / 2

    @property
    def implied_probability(self) -> float | None:
        """The market's own belief, as a probability in [0, 1]."""
        m = self.mid
        return None if m is None else m / 100.0


# --- unit conversion --------------------------------------------------------


def dollars_to_cents(value: Any) -> int | None:
    """Convert a Kalshi dollar string (``"0.3600"``) to integer cents.

    Returns None for absent values. Raises on a sub-cent price, because silently
    rounding money is worse than failing — see ``is_linear_cent``.
    """
    if value is None or value == "":
        return None
    try:
        dollars = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"not a decimal price: {value!r}") from exc

    cents = dollars * 100
    if cents != cents.to_integral_value():
        raise ValueError(
            f"sub-cent price {value!r} cannot be stored as integer cents; "
            "this market should have been filtered out as non-linear_cent"
        )
    return int(cents)


def decimal_to_int(value: Any) -> int | None:
    """Convert a Kalshi fractional-quantity string (``"85566.49"``) to a whole number.

    Volume and open interest arrive as decimals. They are counts for our purposes,
    so truncate rather than carry meaningless precision.
    """
    if value is None or value == "":
        return None
    try:
        return int(Decimal(str(value)))
    except InvalidOperation:
        return None


def is_linear_cent(payload: dict[str, Any]) -> bool:
    """True if this market is priced in whole cents.

    Kalshi's ``price_level_structure`` is ``linear_cent`` or ``deci_cent``. The latter
    allows sub-cent increments that integer-cent storage would silently round, so
    those markets are excluded from the pipeline rather than mispriced.
    """
    return payload.get("price_level_structure", LINEAR_CENT) == LINEAR_CENT


# --- orderbook --------------------------------------------------------------


def best_bid(levels: list[list[str]] | None) -> int | None:
    """Highest bid price among orderbook levels, in cents.

    Levels are ``[price_dollars, size]`` pairs of decimal strings. They arrive
    ascending in practice, but that is not relied on. Zero-size levels are ignored —
    they are not real liquidity.
    """
    if not levels:
        return None

    best: int | None = None
    for level in levels:
        if len(level) < 2:
            continue
        price, size = level[0], level[1]
        try:
            if Decimal(str(size)) <= 0:
                continue
            cents = dollars_to_cents(price)
        except (ValueError, InvalidOperation):
            continue
        if cents is not None and (best is None or cents > best):
            best = cents
    return best


def quote_from_orderbook(payload: dict[str, Any]) -> Quote:
    """Derive a two-sided quote from Kalshi's bids-only orderbook response.

    Accepts the full response body. The live shape is::

        {"orderbook_fp": {"yes_dollars": [[price, size], ...], "no_dollars": [...]}}

    Older/alternate shapes (``orderbook`` with bare ``yes``/``no`` keys) are also
    accepted, so a field rename upstream degrades rather than crashes.
    """
    book = payload.get("orderbook_fp") or payload.get("orderbook") or payload or {}

    yes_levels = book.get("yes_dollars") if "yes_dollars" in book else book.get("yes")
    no_levels = book.get("no_dollars") if "no_dollars" in book else book.get("no")

    yes_bid = best_bid(yes_levels)
    no_bid = best_bid(no_levels)

    # The derivation this whole module exists for.
    yes_ask = None if no_bid is None else 100 - no_bid
    no_ask = None if yes_bid is None else 100 - yes_bid

    return Quote(yes_bid=yes_bid, yes_ask=yes_ask, no_bid=no_bid, no_ask=no_ask)


# --- fees -------------------------------------------------------------------


def trading_fee(*, contracts: int, price_cents: int, multiplier: int = 1) -> int:
    """Kalshi trading fee for a fill, in integer cents.

    ``ceil(FEE_COEFFICIENT * multiplier * contracts * P * (1 - P))`` with P in dollars.

    ``multiplier`` comes from the series' ``fee_multiplier`` field; a value of 0 means
    the series is fee-free, which is the one case that legitimately returns zero.

    Rounding up means an ordinary trade always pays at least one cent. Fees are
    charged on entry and must be modelled on every simulated fill — omitting them is
    one of the two classic ways to fake a profitable backtest (the other is filling
    at mid instead of the ask).
    """
    if contracts <= 0:
        raise ValueError(f"contracts must be positive, got {contracts}")
    if not PRICE_MIN_CENTS <= price_cents <= PRICE_MAX_CENTS:
        raise ValueError(
            f"price_cents must be within [{PRICE_MIN_CENTS}, {PRICE_MAX_CENTS}], got {price_cents}"
        )
    if multiplier < 0:
        raise ValueError(f"multiplier must be non-negative, got {multiplier}")
    if multiplier == 0:
        return 0

    p = Decimal(price_cents) / Decimal(100)
    fee_dollars = FEE_COEFFICIENT * Decimal(multiplier) * Decimal(contracts) * p * (Decimal(1) - p)
    return int((fee_dollars * 100).to_integral_value(rounding=ROUND_CEILING))
