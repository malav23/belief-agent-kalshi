"""LLM relevance gate over BM25 candidates.

BM25 matches on keyword overlap, which produces confident false positives — the same
surname in an unrelated context, the same topic but a different question. This filter
is tuned for **precision over recall**: a forecast from three genuinely relevant
articles beats one from twelve where nine are noise, because irrelevant context is not
politely ignored downstream, it pulls the estimate around.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from belief_agent.config import settings
from belief_agent.db import utcnow
from belief_agent.llm import LLMClient, LLMError
from belief_agent.matching.retrieve import ArticleIndex, Candidate
from belief_agent.models import Market
from belief_agent.prompts import render_prompt


class ArticleVerdict(BaseModel):
    article_id: str
    relevant: bool
    reason: str = Field(default="", description="One sentence. Specific, not 'not relevant'.")


class RelevanceVerdict(BaseModel):
    """Structured output for the gate prompt."""

    verdicts: list[ArticleVerdict]


@dataclass
class MatchResult:
    ticker: str
    kept: list[Candidate]
    rejected: list[Candidate]
    error: str | None = None


def _format_candidates(candidates: list[Candidate]) -> str:
    lines = []
    for c in candidates:
        published = (
            c.article.published_at.date().isoformat() if c.article.published_at else "unknown"
        )
        lines.append(
            f"[{c.article.id}] ({c.article.source}, {published}) {c.article.title}\n"
            f"    {c.article.summary[:400]}"
        )
    return "\n".join(lines)


def gate_candidates(
    market: Market,
    candidates: list[Candidate],
    llm: LLMClient,
) -> MatchResult:
    """Ask the model which candidates genuinely bear on this market.

    On an LLM failure the candidates are **rejected**, not admitted. Failing closed
    keeps unvetted noise out of the forecast; the error is recorded so the cause is
    visible rather than silently degrading forecast quality.
    """
    if not candidates:
        return MatchResult(market.ticker, kept=[], rejected=[])

    prompt = render_prompt(
        "relevance_gate",
        today=datetime.now(UTC).date().isoformat(),
        question=market.title,
        resolution_criteria=market.resolution_criteria,
        close_date=market.close_time.date().isoformat() if market.close_time else "unknown",
        articles=_format_candidates(candidates),
    )

    try:
        result = llm.parse(
            model=settings.gate_model,
            prompt=prompt.text,
            schema=RelevanceVerdict,
            effort=prompt.effort,
        )
    except LLMError as exc:
        return MatchResult(market.ticker, kept=[], rejected=list(candidates), error=str(exc))

    verdicts = {v.article_id: v for v in result.verdicts}
    kept, rejected = [], []
    for c in candidates:
        verdict = verdicts.get(c.article.id)
        # An article the model didn't rule on is rejected — absence of approval is
        # not approval.
        if verdict and verdict.relevant:
            kept.append(c)
        else:
            rejected.append(c)

    return MatchResult(market.ticker, kept=kept, rejected=rejected)


def persist_links(
    conn: sqlite3.Connection,
    result: MatchResult,
    reasons: dict[str, str] | None = None,
) -> None:
    """Record every candidate with its score and verdict.

    Rejections are stored too. That is what makes "nothing matched" diagnosable as
    either a retrieval miss (no candidates) or a gate rejection (candidates, all
    refused) rather than an unexplained blank.
    """
    reasons = reasons or {}
    now = utcnow()
    for kept, group in ((1, result.kept), (0, result.rejected)):
        for c in group:
            conn.execute(
                """
                INSERT INTO article_market_links
                    (ticker, article_id, score, gate_verdict, gate_reason, created_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(ticker, article_id) DO UPDATE SET
                    score = excluded.score,
                    gate_verdict = excluded.gate_verdict,
                    gate_reason = excluded.gate_reason
                """,
                (
                    result.ticker,
                    c.article.id,
                    c.score,
                    kept,
                    reasons.get(c.article.id, result.error or ""),
                    now,
                ),
            )


def match_markets(
    conn: sqlite3.Connection,
    markets: list[Market],
    index: ArticleIndex,
    llm: LLMClient,
) -> dict[str, int]:
    """Retrieve then gate candidates for each market. Returns stage counts."""
    counts = {"considered": 0, "kept": 0, "rejected": 0, "errors": 0}

    for market in markets:
        candidates = index.search(market, top_k=settings.bm25_candidates)
        counts["considered"] += len(candidates)
        if not candidates:
            continue

        result = gate_candidates(market, candidates, llm)
        # Cap what reaches a framing: more context is not better once it stops being
        # relevant, and the prompt has to stay affordable.
        result.kept = result.kept[: settings.max_articles_per_market]

        persist_links(conn, result)
        counts["kept"] += len(result.kept)
        counts["rejected"] += len(result.rejected)
        if result.error:
            counts["errors"] += 1

    return counts


def matched_articles(conn: sqlite3.Connection, ticker: str) -> list[sqlite3.Row]:
    """Articles the gate approved for a market, best-scoring first."""
    return conn.execute(
        """
        SELECT a.*, l.score FROM article_market_links l
        JOIN articles a ON a.id = l.article_id
        WHERE l.ticker = ? AND l.gate_verdict = 1
        ORDER BY l.score DESC
        """,
        (ticker,),
    ).fetchall()
