"""The ensemble: run each framing, aggregate, persist.

Three framings answer the same question from different angles. The aggregate is the
**median** (robust to one outlier) and the **spread** is max − min, which becomes the
confidence signal the trade gate uses. Wide disagreement means the question is
genuinely contested — exactly when a confident position is a bad idea.

⚠️ The framings never see the market price. See `build_prompt`.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from statistics import median

from belief_agent.config import settings
from belief_agent.db import utcnow
from belief_agent.forecast.schemas import ForecastOutput
from belief_agent.llm import LLMClient, LLMError
from belief_agent.models import Market
from belief_agent.prompts import render_prompt


@dataclass
class FramingRun:
    framing: str
    prompt_version: int
    model: str
    effort: str
    output: ForecastOutput | None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.output is not None


@dataclass
class EnsembleResult:
    ticker: str
    runs: list[FramingRun]
    belief: float | None
    spread: float | None

    @property
    def succeeded(self) -> list[FramingRun]:
        return [r for r in self.runs if r.ok]


def format_articles(rows) -> str:
    """Render matched articles for a prompt. Says so explicitly when there are none."""
    if not rows:
        return "(no relevant articles were found for this market)"
    parts = []
    for row in rows:
        published = row["published_at"] or row["fetched_at"] or "unknown date"
        parts.append(
            f"- ({row['source']}, {str(published)[:10]}) {row['title']}\n"
            f"  {(row['summary'] or '')[:600]}"
        )
    return "\n".join(parts)


def build_prompt(framing: str, market: Market, article_rows):
    """Render one framing's prompt for a market.

    ⚠️ The payload is deliberately limited to the question, the resolution criteria,
    the close date, and the matched news. **No price, mid, last trade, or volume.**
    Anchoring on the price collapses "belief" into "price plus noise" and invalidates
    every calibration number in the project. `prompts.load_prompt` also rejects any
    prompt file that declares a price slot, and a test asserts no price value reaches
    the rendered text.
    """
    return render_prompt(
        framing,
        question=market.title,
        resolution_criteria=market.resolution_criteria or "(not published)",
        close_date=market.close_time.date().isoformat() if market.close_time else "unknown",
        today=datetime.now(UTC).date().isoformat(),
        articles=format_articles(article_rows),
    )


def run_framing(framing: str, market: Market, article_rows, llm: LLMClient) -> FramingRun:
    """Run one framing. A failure is recorded, never raised — the other two still count."""
    prompt = build_prompt(framing, market, article_rows)
    model = prompt.model or settings.framing_model

    try:
        output = llm.parse(
            model=model, prompt=prompt.text, schema=ForecastOutput, effort=prompt.effort
        )
    except LLMError as exc:
        return FramingRun(framing, prompt.version, model, prompt.effort, None, str(exc))

    return FramingRun(framing, prompt.version, model, prompt.effort, output)


def aggregate(runs: list[FramingRun]) -> tuple[float | None, float | None]:
    """Median belief and max−min spread over the framings that succeeded.

    Median rather than mean so a single wild framing cannot drag the aggregate. With
    fewer than two successes there is no meaningful spread, so confidence is unknown
    and the caller must not trade on it.
    """
    probs = [r.output.probability for r in runs if r.output is not None]
    if not probs:
        return None, None
    if len(probs) == 1:
        return probs[0], None
    return float(median(probs)), float(max(probs) - min(probs))


def forecast_market(
    market: Market,
    article_rows,
    llm: LLMClient,
    *,
    framings: list[str] | None = None,
    max_workers: int = 3,
) -> EnsembleResult:
    """Run every active framing for one market, concurrently."""
    active = framings if framings is not None else settings.active_framings

    # Concurrency here is latency-only; each framing is an independent call.
    with ThreadPoolExecutor(max_workers=min(max_workers, len(active) or 1)) as pool:
        runs = list(pool.map(lambda f: run_framing(f, market, article_rows, llm), active))

    belief, spread = aggregate(runs)
    return EnsembleResult(market.ticker, runs, belief, spread)


def persist(
    conn: sqlite3.Connection,
    result: EnsembleResult,
    *,
    cycle_id: int | None,
    market_probability: float | None,
) -> int | None:
    """Write the per-framing runs and the aggregate.

    `market_probability` is captured here, at forecast time. Storing it is what makes
    the vs-market baseline computable later — the price will have moved by settlement.
    """
    now = utcnow()

    for run in result.runs:
        conn.execute(
            """
            INSERT INTO forecast_runs
                (cycle_id, ticker, framing, prompt_version, model, effort, probability,
                 reasoning, key_evidence, biggest_uncertainty, error, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                cycle_id,
                result.ticker,
                run.framing,
                run.prompt_version,
                run.model,
                run.effort,
                run.output.probability if run.output else 0.0,
                run.output.reasoning if run.output else "",
                json.dumps(run.output.key_evidence) if run.output else "[]",
                run.output.biggest_uncertainty if run.output else "",
                run.error,
                now,
            ),
        )

    if result.belief is None:
        return None  # every framing failed; nothing to aggregate

    edge = None if market_probability is None else result.belief - market_probability
    cur = conn.execute(
        """
        INSERT INTO forecasts
            (cycle_id, ticker, belief, spread, market_probability, edge, created_at)
        VALUES (?,?,?,?,?,?,?)
        """,
        (
            cycle_id,
            result.ticker,
            result.belief,
            result.spread or 0.0,
            market_probability,
            edge,
            now,
        ),
    )
    return int(cur.lastrowid)
