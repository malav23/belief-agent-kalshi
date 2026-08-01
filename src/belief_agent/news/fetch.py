"""Fetch and normalize RSS feeds.

Feeds rot constantly — URLs move, publishers change format, rate limits appear. Every
source is therefore fetched in isolation: one dead feed reduces the article count and
records an error, it never aborts the run. That is also why per-source counts are
reported rather than a single total.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

import feedparser
import httpx

from belief_agent.models import Article
from belief_agent.news.sources import Feed

USER_AGENT = "belief-agent/0.1 (portfolio project; +https://github.com/)"
DEFAULT_TIMEOUT = 20.0

# Tracking parameters that make identical articles look distinct to the deduper.
TRACKING_PARAMS = re.compile(
    r"^(utm_|fbclid|gclid|mc_cid|mc_eid|ito$|CMP$|cmpid$|smid$|ref$|source$)", re.I
)

_WS = re.compile(r"\s+")
_TAGS = re.compile(r"<[^>]+>")


@dataclass
class FeedResult:
    """Outcome for one feed. Errors are data, not exceptions."""

    feed: Feed
    articles: list[Article] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def canonicalize(url: str) -> str:
    """A stable identity for an article URL.

    Strips tracking parameters and fragments, lowercases the host, and drops a
    trailing slash. Without this, the same article syndicated with different UTM tags
    is stored several times and then dominates BM25 retrieval for its own topic.
    """
    parts = urlsplit(url.strip())
    query = "&".join(
        piece
        for piece in parts.query.split("&")
        if piece and not TRACKING_PARAMS.match(piece.split("=", 1)[0])
    )
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def clean_text(value: str | None) -> str:
    """Strip HTML and collapse whitespace. Feed summaries are full of markup."""
    if not value:
        return ""
    return _WS.sub(" ", _TAGS.sub(" ", value)).strip()


def article_id(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode()).hexdigest()[:20]


def _published(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        parsed = entry.get(key)
        if parsed:
            try:
                return datetime(*parsed[:6], tzinfo=UTC)
            except (TypeError, ValueError):
                continue
    return None


def parse_feed(
    feed: Feed, body: bytes | str, *, fetched_at: datetime | None = None
) -> list[Article]:
    """Normalize a raw feed body into Articles. Malformed entries are skipped."""
    now = fetched_at or datetime.now(UTC)
    parsed = feedparser.parse(body)

    articles: list[Article] = []
    for entry in parsed.entries:
        link = (entry.get("link") or "").strip()
        title = clean_text(entry.get("title"))
        if not link or not title:
            continue  # unusable without both

        canonical = canonicalize(link)
        articles.append(
            Article(
                id=article_id(canonical),
                source=feed.name,
                title=title,
                url=link,
                canonical_url=canonical,
                summary=clean_text(entry.get("summary") or entry.get("description")),
                published_at=_published(entry),
                fetched_at=now,
            )
        )
    return articles


def fetch_feed(feed: Feed, *, client: httpx.Client) -> FeedResult:
    """Fetch one feed. Never raises — failures are returned as data."""
    try:
        response = client.get(feed.url, follow_redirects=True)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        return FeedResult(feed, error=f"HTTP {exc.response.status_code}")
    except httpx.HTTPError as exc:
        return FeedResult(feed, error=f"{type(exc).__name__}: {exc}")

    try:
        articles = parse_feed(feed, response.content)
    except Exception as exc:  # feedparser is lenient, but never trust it absolutely
        return FeedResult(feed, error=f"parse failed: {type(exc).__name__}: {exc}")

    if not articles:
        # A 200 with zero entries is schema drift, not success. Say so.
        return FeedResult(feed, error="parsed 0 entries (schema drift?)")
    return FeedResult(feed, articles=articles)


def fetch_all(feeds, *, client: httpx.Client | None = None) -> list[FeedResult]:
    """Fetch every feed, isolating failures."""
    owns = client is None
    http = client or httpx.Client(timeout=DEFAULT_TIMEOUT, headers={"User-Agent": USER_AGENT})
    try:
        return [fetch_feed(f, client=http) for f in feeds]
    finally:
        if owns:
            http.close()
