"""Persist articles, deduplicated by canonical URL."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from belief_agent.models import Article


def _iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def store_articles(conn: sqlite3.Connection, articles: list[Article]) -> int:
    """Insert new articles, ignoring ones already seen. Returns the number added.

    Dedupe is on `canonical_url`, which is UNIQUE. Syndicated copies of the same story
    otherwise pile up and dominate BM25 retrieval for their own topic.
    """
    added = 0
    for article in articles:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO articles
                (id, source, title, url, canonical_url, summary, published_at, fetched_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                article.id,
                article.source,
                article.title,
                article.url,
                article.canonical_url,
                article.summary,
                _iso(article.published_at),
                _iso(article.fetched_at),
            ),
        )
        added += cur.rowcount or 0
    return added


def recent_articles(conn: sqlite3.Connection, *, days: int) -> list[Article]:
    """Articles from the lookback window, newest first.

    Falls back to `fetched_at` when a feed omits a publish date — otherwise those
    articles would be invisible to matching forever.
    """
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    rows = conn.execute(
        """
        SELECT * FROM articles
        WHERE COALESCE(published_at, fetched_at) >= ?
        ORDER BY COALESCE(published_at, fetched_at) DESC
        """,
        (cutoff,),
    ).fetchall()
    return [Article(**dict(row)) for row in rows]


def source_counts(conn: sqlite3.Connection, *, days: int = 3) -> list[sqlite3.Row]:
    """Per-source article counts — the first thing to check when ingest looks thin."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    return conn.execute(
        """
        SELECT source, COUNT(*) AS n, MAX(fetched_at) AS last_seen
        FROM articles WHERE fetched_at >= ?
        GROUP BY source ORDER BY n ASC
        """,
        (cutoff,),
    ).fetchall()
