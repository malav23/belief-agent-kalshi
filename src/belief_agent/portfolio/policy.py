"""Trade policy: when to trade, which side, and how much.

Two gates must both pass:

* **Edge** — the belief must differ from the market's implied probability by at least
  `EDGE_THRESHOLD`. Below that, the apparent advantage is inside the noise.
* **Agreement** — the ensemble's spread must be at most `SPREAD_MAX`. Wide
  disagreement means the framings found the question genuinely contested, which is
  exactly when a confident position is a bad idea.

Sizing is fractional Kelly with hard caps. Full Kelly is famously optimal and famously
ruinous when the probability estimate is wrong, and here the estimate comes from an
LLM reading news.
"""

from __future__ import annotations

from dataclasses import dataclass

from belief_agent.config import settings
from belief_agent.kalshi.pricing import Quote, trading_fee


@dataclass(frozen=True)
class TradeDecision:
    trade: bool
    reason: str
    side: str | None = None
    contracts: int = 0
    entry_price_cents: int = 0
    fee_cents: int = 0
    cost_cents: int = 0
    edge: float | None = None

    @property
    def total_outlay_cents(self) -> int:
        return self.cost_cents + self.fee_cents


def kelly_fraction(belief: float, price: float) -> float:
    """Kelly stake as a fraction of bankroll for a binary contract.

    Buying YES at price p pays 1 on a win and 0 on a loss, so the net odds are
    (1 − p) / p. Kelly is then::

        f = (b·q_win − q_lose) / b     with b = (1−p)/p

    which simplifies to `(belief − p) / (1 − p)`. Returns 0 when there is no edge.
    """
    if not 0 < price < 1:
        return 0.0
    f = (belief - price) / (1 - price)
    return max(0.0, f)


def decide(
    *,
    belief: float,
    spread: float | None,
    quote: Quote,
    bankroll_cents: int,
    fee_multiplier: int = 1,
    already_holding: bool = False,
) -> TradeDecision:
    """Decide whether and how to trade one market.

    Every rejection carries a reason, which is persisted. A cycle that opens no trades
    should be explainable, not mysterious.
    """
    if already_holding:
        return TradeDecision(False, "already holding a position in this market")

    if not quote.is_tradeable:
        return TradeDecision(False, "no tradeable two-sided quote")

    market_p = quote.implied_probability
    assert market_p is not None
    edge = belief - market_p

    if spread is None:
        # Fewer than two framings succeeded, so disagreement is unmeasurable. Without
        # the confidence signal the gate is meaningless; don't trade.
        return TradeDecision(False, "ensemble spread unavailable", edge=edge)

    if spread > settings.spread_max:
        return TradeDecision(
            False, f"framings disagree (spread {spread:.2f} > {settings.spread_max:.2f})", edge=edge
        )

    if abs(edge) < settings.edge_threshold:
        return TradeDecision(
            False, f"edge {edge:+.3f} below threshold {settings.edge_threshold:.3f}", edge=edge
        )

    # Positive edge means we think YES is underpriced; negative means NO is.
    if edge > 0:
        side, price_cents = "yes", quote.yes_ask
        p_side = belief
    else:
        side, price_cents = "no", quote.no_ask
        p_side = 1 - belief

    if price_cents is None or not 1 <= price_cents <= 99:
        return TradeDecision(False, f"no usable {side} ask", edge=edge)

    # Buys cross the spread at the ask. Filling at mid is one of the two classic ways
    # to fake a profitable backtest.
    price = price_cents / 100
    f = settings.kelly_fraction * kelly_fraction(p_side, price)
    stake_cents = int(bankroll_cents * min(f, settings.max_position_fraction))

    contracts = stake_cents // price_cents
    if contracts < 1:
        return TradeDecision(
            False, f"position size rounds to zero contracts (stake {stake_cents}c)", edge=edge
        )

    cost = contracts * price_cents
    fee = trading_fee(contracts=contracts, price_cents=price_cents, multiplier=fee_multiplier)

    if cost + fee > bankroll_cents:
        return TradeDecision(False, "insufficient bankroll", edge=edge)

    return TradeDecision(
        True,
        f"edge {edge:+.3f}, spread {spread:.2f}, {contracts} {side} @ {price_cents}c",
        side=side,
        contracts=contracts,
        entry_price_cents=price_cents,
        fee_cents=fee,
        cost_cents=cost,
        edge=edge,
    )
