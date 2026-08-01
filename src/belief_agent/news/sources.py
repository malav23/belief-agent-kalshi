"""The feed registry.

Free RSS only — no keys, no quotas, and fully reproducible from cached fixtures.

Signal density matters more than volume. A high-traffic feed of unrelated content
makes BM25 retrieval *worse*, because it crowds the index with noise that outranks
genuinely relevant articles. Prefer feeds with real summaries; headline-only feeds
give BM25 almost nothing to match against.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Feed:
    name: str
    url: str
    # Which market categories this feed plausibly informs. Advisory only — matching
    # is done by BM25 over content, not by category equality.
    topics: tuple[str, ...]


FEEDS: tuple[Feed, ...] = (
    # --- world / general ---
    Feed("bbc-world", "https://feeds.bbci.co.uk/news/world/rss.xml", ("World", "Politics")),
    Feed(
        "bbc-politics", "https://feeds.bbci.co.uk/news/politics/rss.xml", ("Politics", "Elections")
    ),
    Feed("bbc-business", "https://feeds.bbci.co.uk/news/business/rss.xml", ("Economics",)),
    Feed("guardian-world", "https://www.theguardian.com/world/rss", ("World",)),
    Feed(
        "guardian-politics", "https://www.theguardian.com/politics/rss", ("Politics", "Elections")
    ),
    Feed("guardian-business", "https://www.theguardian.com/business/rss", ("Economics",)),
    Feed(
        "guardian-us-politics",
        "https://www.theguardian.com/us-news/us-politics/rss",
        ("Politics", "Elections"),
    ),
    Feed("aljazeera", "https://www.aljazeera.com/xml/rss/all.xml", ("World", "Politics")),
    Feed("npr-politics", "https://feeds.npr.org/1014/rss.xml", ("Politics", "Elections")),
    Feed("npr-world", "https://feeds.npr.org/1004/rss.xml", ("World",)),
    Feed("npr-economy", "https://feeds.npr.org/1017/rss.xml", ("Economics",)),
    # --- economics ---
    Feed(
        "cnbc-economy",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
        ("Economics",),
    ),
    Feed(
        "cnbc-finance",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
        ("Economics",),
    ),
    Feed(
        "marketwatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories", ("Economics",)
    ),
    Feed("federalreserve", "https://www.federalreserve.gov/feeds/press_all.xml", ("Economics",)),
    # --- politics / elections ---
    Feed("politico", "https://rss.politico.com/politics-news.xml", ("Politics", "Elections")),
    Feed("thehill", "https://thehill.com/news/feed/", ("Politics", "Elections")),
    Feed(
        "bbc-us-canada",
        "https://feeds.bbci.co.uk/news/world/us_and_canada/rss.xml",
        ("Politics", "Elections", "World"),
    ),
    Feed("guardian-us", "https://www.theguardian.com/us-news/rss", ("Politics", "Elections")),
    Feed("npr-national", "https://feeds.npr.org/1006/rss.xml", ("Politics", "World")),
)

# Removed after live verification on 2026-08-01 (see the `feed-doctor` agent):
#   bls-news    https://www.bls.gov/feed/bls_latest.rss  -> HTTP 403 (blocks non-browser UA)
#   whitehouse  https://www.whitehouse.gov/feed/         -> HTTP 404 (feed moved/retired)
#   apnews      https://apnews.com/index.rss             -> HTTP 401
#   dj-economy  https://feeds.a.dj.com/rss/RSSEconomy.xml -> HTTP 403
# Left documented rather than silently dropped, so nobody re-adds them.


def feeds_for(topics: list[str] | None = None) -> tuple[Feed, ...]:
    """Feeds plausibly relevant to the given market categories.

    Passing None returns everything, which is the normal case — narrowing by topic is
    a cost lever, not a correctness one.
    """
    if not topics:
        return FEEDS
    wanted = set(topics)
    return tuple(f for f in FEEDS if wanted & set(f.topics))
