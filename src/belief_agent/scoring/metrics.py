"""Forecast scoring.

The headline number is **not** the Brier score. It is the Brier score *minus* the
Brier score of simply using the market price as the forecast. Brier alone flatters any
forecaster on a set of easy questions; the market baseline is what says whether the
agent added anything.

If the agent loses to the market, that is reported plainly. An honest negative result
is a better portfolio piece than a hidden one.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass

# Clamp for log loss: log(0) is infinite, and one overconfident forecast would
# otherwise swamp every other observation.
EPSILON = 1e-6


def brier_score(forecast: float, outcome: bool) -> float:
    """Squared error. Lower is better; 0.25 is what you get by always saying 0.5."""
    return (forecast - (1.0 if outcome else 0.0)) ** 2


def log_loss(forecast: float, outcome: bool) -> float:
    p = min(max(forecast, EPSILON), 1 - EPSILON)
    return -math.log(p if outcome else 1 - p)


@dataclass
class Scorecard:
    n: int
    brier: float | None
    log_loss: float | None
    market_brier: float | None
    market_log_loss: float | None
    accuracy: float | None

    @property
    def brier_skill(self) -> float | None:
        """Agent Brier minus market Brier. **Negative is good** — it means we beat it."""
        if self.brier is None or self.market_brier is None:
            return None
        return self.brier - self.market_brier

    @property
    def beats_market(self) -> bool | None:
        skill = self.brier_skill
        return None if skill is None else skill < 0

    def verdict(self) -> str:
        """A plain-language summary. Says so when the agent is losing."""
        if self.n == 0:
            return "No settled forecasts yet — nothing to score."
        skill = self.brier_skill
        if skill is None:
            return f"{self.n} settled forecasts, but no market baseline recorded."
        if skill < 0:
            return (
                f"Beating the market on {self.n} settled forecasts "
                f"(Brier {self.brier:.4f} vs market {self.market_brier:.4f}, "
                f"{abs(skill):.4f} better)."
            )
        return (
            f"Losing to the market on {self.n} settled forecasts "
            f"(Brier {self.brier:.4f} vs market {self.market_brier:.4f}, "
            f"{skill:.4f} worse). The market price was the better forecast."
        )


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def scored_forecasts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Forecasts on markets that have since settled, with the outcome attached.

    Uses the *first* forecast per market, so the score reflects a genuine prediction
    rather than one revised as the answer became obvious.
    """
    return conn.execute(
        """
        SELECT f.ticker, f.belief, f.market_probability, f.created_at, s.settled_yes
        FROM forecasts f
        JOIN settlements s ON s.ticker = f.ticker
        WHERE f.id = (
            SELECT id FROM forecasts WHERE ticker = f.ticker ORDER BY created_at ASC LIMIT 1
        )
        """
    ).fetchall()


def score(conn: sqlite3.Connection) -> Scorecard:
    rows = scored_forecasts(conn)
    if not rows:
        return Scorecard(0, None, None, None, None, None)

    agent_brier, agent_ll, market_brier, market_ll, correct = [], [], [], [], []

    for row in rows:
        outcome = bool(row["settled_yes"])
        belief = row["belief"]
        agent_brier.append(brier_score(belief, outcome))
        agent_ll.append(log_loss(belief, outcome))
        correct.append(1.0 if (belief >= 0.5) == outcome else 0.0)

        market_p = row["market_probability"]
        if market_p is not None:
            market_brier.append(brier_score(market_p, outcome))
            market_ll.append(log_loss(market_p, outcome))

    return Scorecard(
        n=len(rows),
        brier=_mean(agent_brier),
        log_loss=_mean(agent_ll),
        market_brier=_mean(market_brier),
        market_log_loss=_mean(market_ll),
        accuracy=_mean(correct),
    )


def calibration_bins(conn: sqlite3.Connection, *, bins: int = 10) -> list[dict]:
    """Observed frequency per forecast decile.

    Perfect calibration is `observed ≈ predicted` in every populated bin. Empty bins
    are dropped rather than shown as zero, which would look like severe miscalibration
    where there is simply no data.
    """
    rows = scored_forecasts(conn)
    buckets: dict[int, list[tuple[float, bool]]] = {}

    for row in rows:
        belief = row["belief"]
        idx = min(int(belief * bins), bins - 1)
        buckets.setdefault(idx, []).append((belief, bool(row["settled_yes"])))

    out = []
    for idx in sorted(buckets):
        entries = buckets[idx]
        out.append(
            {
                "bin_low": idx / bins,
                "bin_high": (idx + 1) / bins,
                "n": len(entries),
                "predicted": sum(b for b, _ in entries) / len(entries),
                "observed": sum(1 for _, o in entries if o) / len(entries),
            }
        )
    return out


def equity_curve(conn: sqlite3.Connection) -> list[dict]:
    """Running bankroll over time, from the append-only ledger."""
    rows = conn.execute("SELECT ts, kind, amount_cents FROM ledger ORDER BY ts ASC").fetchall()
    running = 0
    curve = []
    for row in rows:
        running += row["amount_cents"]
        curve.append({"ts": row["ts"], "kind": row["kind"], "balance_cents": running})
    return curve
