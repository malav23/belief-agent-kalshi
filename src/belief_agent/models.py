"""Domain models shared across the pipeline.

These are the project's own types. Raw Kalshi and feed payloads are normalized into
them at each client boundary, so an upstream rename breaks exactly one file.

Conventions: money and prices are **integer cents**; probabilities are floats in
[0, 1]; timestamps are timezone-aware UTC.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

# --- markets ----------------------------------------------------------------


class Series(BaseModel):
    """A Kalshi series — the grouping above events.

    This is where `category` lives; individual markets carry no category field. It
    also carries the fee metadata that `kalshi.pricing.trading_fee` needs.
    """

    ticker: str
    title: str = ""
    category: str | None = None
    fee_type: str | None = None
    fee_multiplier: int = 1


class Market(BaseModel):
    ticker: str
    event_ticker: str | None = None
    series_ticker: str | None = None
    title: str
    subtitle: str | None = None
    resolution_criteria: str = ""
    # Populated by joining to the market's series — never present on the market itself.
    category: str | None = None

    status: str
    result: str | None = None

    # False for `deci_cent` markets, whose sub-cent prices integer cents cannot
    # represent. Those are excluded from the pipeline rather than silently rounded.
    prices_in_whole_cents: bool = True

    open_time: datetime | None = None
    close_time: datetime | None = None
    settlement_time: datetime | None = None

    # Snapshot fields as reported by the markets endpoint, in cents. Convenience
    # values only — the authoritative tradeable prices come from the orderbook via
    # kalshi.pricing, since these can lag.
    yes_bid: int | None = None
    yes_ask: int | None = None
    no_bid: int | None = None
    last_price: int | None = None
    volume: int | None = None
    open_interest: int | None = None

    @property
    def is_open(self) -> bool:
        """Tradeable right now. Kalshi spells this `active`, not `open`."""
        return self.status in {"active", "open", "initialized"}

    @property
    def is_settled(self) -> bool:
        """True only when the outcome is actually known.

        A market can be `closed` — no longer tradeable — for some time before it
        settles. Treat that as "outcome unknown" and keep re-checking; never infer
        the result from the last traded price.
        """
        return self.status == "settled" and self.result is not None

    @property
    def settled_yes(self) -> bool | None:
        if not self.is_settled:
            return None
        return (self.result or "").lower() == "yes"


class MarketSnapshot(BaseModel):
    """A point-in-time price observation, persisted for later scoring."""

    ticker: str
    ts: datetime
    yes_bid: int | None = None
    yes_ask: int | None = None
    no_bid: int | None = None
    last_price: int | None = None
    volume: int | None = None

    @property
    def implied_probability(self) -> float | None:
        if self.yes_bid is None or self.yes_ask is None:
            return None
        return (self.yes_bid + self.yes_ask) / 200.0


# --- news -------------------------------------------------------------------


class Article(BaseModel):
    id: str
    source: str
    title: str
    url: str
    canonical_url: str
    summary: str = ""
    published_at: datetime | None = None
    fetched_at: datetime


# --- forecasting ------------------------------------------------------------


class ForecastRun(BaseModel):
    """One framing's output for one market."""

    ticker: str
    framing: str
    prompt_version: int
    model: str
    probability: float = Field(ge=0.0, le=1.0)
    reasoning: str
    key_evidence: list[str] = []
    biggest_uncertainty: str = ""
    created_at: datetime


class Forecast(BaseModel):
    """The aggregate belief, and the market context needed to score it later."""

    ticker: str
    cycle_id: int
    belief: float = Field(ge=0.0, le=1.0)
    spread: float = Field(ge=0.0, le=1.0)
    # Captured at forecast time so the vs-market baseline is computable afterward.
    market_probability: float | None = None
    edge: float | None = None
    gate_reason: str = ""
    traded: bool = False
    created_at: datetime


# --- portfolio --------------------------------------------------------------


class Trade(BaseModel):
    id: int | None = None
    ticker: str
    side: str  # "yes" | "no"
    contracts: int
    entry_price_cents: int
    fee_cents: int
    cost_cents: int
    belief: float
    market_probability: float
    opened_at: datetime

    @property
    def total_outlay_cents(self) -> int:
        return self.cost_cents + self.fee_cents


class Position(BaseModel):
    ticker: str
    side: str
    contracts: int
    avg_entry_cents: int
    fees_cents: int
    opened_at: datetime
    closed_at: datetime | None = None
    realized_pnl_cents: int | None = None
