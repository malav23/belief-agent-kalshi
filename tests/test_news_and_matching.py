"""News ingest, dedupe, BM25 retrieval, and the relevance gate."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from belief_agent.llm import LLMError, ScriptedClient
from belief_agent.matching.gate import (
    ArticleVerdict,
    RelevanceVerdict,
    gate_candidates,
    matched_articles,
    persist_links,
)
from belief_agent.matching.retrieve import ArticleIndex, tokenize
from belief_agent.models import Article, Market
from belief_agent.news.fetch import Feed, canonicalize, clean_text, fetch_feed, parse_feed
from belief_agent.news.store import recent_articles, store_articles

FEED = Feed("test", "https://example.com/rss", ("Politics",))

RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item>
    <title>Fed signals a September rate cut</title>
    <link>https://example.com/fed-september?utm_source=twitter&amp;utm_medium=social</link>
    <description>&lt;p&gt;Officials indicated inflation cooled.&lt;/p&gt;</description>
    <pubDate>Mon, 28 Jul 2026 10:00:00 GMT</pubDate>
  </item>
  <item>
    <title>Israeli coalition talks collapse</title>
    <link>https://example.com/israel-coalition</link>
    <description>Netanyahu faces a confidence vote next week.</description>
    <pubDate>Tue, 29 Jul 2026 08:30:00 GMT</pubDate>
  </item>
  <item>
    <title></title>
    <link>https://example.com/no-title</link>
  </item>
</channel></rss>"""


def an_article(id_, title, summary="", days_ago=1, source="test"):
    now = datetime.now(UTC)
    return Article(
        id=id_,
        source=source,
        title=title,
        url=f"https://example.com/{id_}",
        canonical_url=f"https://example.com/{id_}",
        summary=summary,
        published_at=now - timedelta(days=days_ago),
        fetched_at=now,
    )


def a_market(**kw):
    defaults = {
        "ticker": "KXFED-26SEP",
        "title": "Fed cuts rates by 25bp in September 2026?",
        "resolution_criteria": "Resolves YES if the FOMC announces a 25 basis point reduction.",
        "status": "active",
        "close_time": datetime(2026, 9, 16, tzinfo=UTC),
    }
    return Market(**(defaults | kw))


# --- parsing and canonicalization -------------------------------------------


def test_parse_extracts_articles_and_strips_html():
    articles = parse_feed(FEED, RSS)

    assert len(articles) == 2  # the title-less entry is skipped
    assert "Officials indicated" in articles[0].summary
    assert "<p>" not in articles[0].summary
    assert articles[0].published_at.year == 2026


def test_tracking_params_are_stripped_from_canonical_url():
    """Otherwise the same story syndicated with UTM tags is stored many times and
    then dominates BM25 retrieval for its own topic."""
    articles = parse_feed(FEED, RSS)
    assert articles[0].canonical_url == "https://example.com/fed-september"


def test_canonicalize_keeps_meaningful_query_params():
    assert canonicalize("https://x.com/a?id=42&utm_source=z") == "https://x.com/a?id=42"


def test_canonicalize_normalizes_host_and_trailing_slash():
    assert canonicalize("HTTPS://Example.COM/story/") == "https://example.com/story"


def test_clean_text_collapses_whitespace():
    assert clean_text("<b>a</b>\n\n  b ") == "a b"


# --- fetch isolation --------------------------------------------------------


@respx.mock
def test_dead_feed_returns_an_error_instead_of_raising():
    """One dead feed must reduce the count, never abort the run."""
    respx.get(FEED.url).mock(return_value=httpx.Response(404))
    with httpx.Client() as c:
        result = fetch_feed(FEED, client=c)

    assert result.ok is False
    assert "404" in result.error
    assert result.articles == []


@respx.mock
def test_two_hundred_with_zero_entries_is_reported_as_drift():
    """A parseable but empty feed is schema drift, not success."""
    respx.get(FEED.url).mock(return_value=httpx.Response(200, content=b"<rss></rss>"))
    with httpx.Client() as c:
        result = fetch_feed(FEED, client=c)

    assert result.ok is False
    assert "0 entries" in result.error


@respx.mock
def test_connection_error_is_captured_not_raised():
    respx.get(FEED.url).mock(side_effect=httpx.ConnectError("boom"))
    with httpx.Client() as c:
        assert fetch_feed(FEED, client=c).ok is False


# --- storage ----------------------------------------------------------------


def test_store_dedupes_on_canonical_url(conn):
    articles = parse_feed(FEED, RSS)
    assert store_articles(conn, articles) == 2
    assert store_articles(conn, articles) == 0  # same articles, second pass

    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 2


def test_recent_articles_respects_the_lookback_window(conn):
    store_articles(conn, [an_article("a", "Recent"), an_article("b", "Old", days_ago=40)])
    titles = {a.title for a in recent_articles(conn, days=7)}
    assert titles == {"Recent"}


def test_articles_without_publish_date_still_surface(conn):
    """Falling back to fetched_at keeps them from being invisible forever."""
    now = datetime.now(UTC)
    store_articles(
        conn,
        [
            Article(
                id="x",
                source="s",
                title="No date",
                url="https://e.com/x",
                canonical_url="https://e.com/x",
                fetched_at=now,
            )
        ],
    )
    assert len(recent_articles(conn, days=7)) == 1


# --- BM25 retrieval ---------------------------------------------------------


def test_tokenize_drops_stopwords_and_domain_noise():
    tokens = tokenize("Will the market resolve YES if the Fed cuts rates?")
    assert "fed" in tokens and "cuts" in tokens
    assert "the" not in tokens and "market" not in tokens


def test_index_ranks_the_relevant_article_first():
    index = ArticleIndex(
        [
            an_article("1", "Israeli coalition collapses", "Netanyahu confidence vote"),
            an_article("2", "Fed signals September rate cut", "FOMC basis point reduction"),
            an_article("3", "Local sports roundup", "Baseball results"),
        ]
    )
    top = index.search(a_market(), top_k=3)

    assert top[0].article.id == "2"
    assert top[0].score > 0


def test_zero_scoring_articles_are_excluded_not_padded():
    """Unrelated context actively pulls a forecast around; padding is not harmless."""
    index = ArticleIndex([an_article("3", "Local sports roundup", "Baseball results")])
    assert index.search(a_market(), top_k=5) == []


def test_resolution_criteria_widen_retrieval_vocabulary():
    """Market titles are terse; the criteria read like prose and match news better."""
    article = an_article("1", "FOMC announces basis point reduction", "")
    index = ArticleIndex([article])

    terse = Market(ticker="T", title="KXFED-26SEP", resolution_criteria="", status="active")
    assert index.search(terse, top_k=3) == []
    assert index.search(a_market(), top_k=3)  # criteria mention "basis point reduction"


def test_empty_index_returns_nothing_rather_than_crashing():
    assert ArticleIndex([]).search(a_market(), top_k=5) == []


# --- relevance gate ---------------------------------------------------------


def test_gate_keeps_only_articles_the_model_approved():
    index = ArticleIndex(
        [
            an_article("1", "Fed signals September rate cut", "FOMC reduction"),
            an_article("2", "Fed chair attends a dinner", "Social event"),
        ]
    )
    candidates = index.search(a_market(), top_k=5)
    llm = ScriptedClient(
        [
            RelevanceVerdict(
                verdicts=[
                    ArticleVerdict(article_id="1", relevant=True, reason="direct"),
                    ArticleVerdict(article_id="2", relevant=False, reason="social, not policy"),
                ]
            )
        ]
    )

    result = gate_candidates(a_market(), candidates, llm)
    assert [c.article.id for c in result.kept] == ["1"]
    assert [c.article.id for c in result.rejected] == ["2"]


def test_article_the_model_did_not_rule_on_is_rejected():
    """Absence of approval is not approval."""
    index = ArticleIndex([an_article("1", "Fed signals September rate cut", "FOMC")])
    candidates = index.search(a_market(), top_k=5)
    llm = ScriptedClient([RelevanceVerdict(verdicts=[])])

    result = gate_candidates(a_market(), candidates, llm)
    assert result.kept == []
    assert len(result.rejected) == 1


def test_gate_fails_closed_on_llm_error():
    """An LLM failure must not admit unvetted noise into the forecast."""
    index = ArticleIndex([an_article("1", "Fed signals September rate cut", "FOMC")])
    candidates = index.search(a_market(), top_k=5)
    llm = ScriptedClient([LLMError("timeout")])

    result = gate_candidates(a_market(), candidates, llm)
    assert result.kept == []
    assert result.error is not None


def test_gate_with_no_candidates_makes_no_llm_call():
    llm = ScriptedClient([])
    result = gate_candidates(a_market(), [], llm)
    assert result.kept == [] and llm.prompts == []


def test_rejections_are_persisted_so_no_match_is_diagnosable(conn):
    """Storing rejections distinguishes 'retrieval found nothing' from 'gate said no'."""
    conn.execute(
        """INSERT INTO markets (ticker,title,status,first_seen_at,last_seen_at)
           VALUES ('KXFED-26SEP','t','active','now','now')"""
    )
    articles = [an_article("1", "Fed cut", "FOMC"), an_article("2", "Sports", "Baseball")]
    store_articles(conn, articles)

    index = ArticleIndex(articles)
    candidates = index.search(a_market(), top_k=5)
    llm = ScriptedClient(
        [RelevanceVerdict(verdicts=[ArticleVerdict(article_id="1", relevant=True, reason="ok")])]
    )
    result = gate_candidates(a_market(), candidates, llm)
    persist_links(conn, result)

    rows = conn.execute("SELECT gate_verdict, COUNT(*) n FROM article_market_links GROUP BY 1")
    counts = {r["gate_verdict"]: r["n"] for r in rows}
    assert counts[1] == 1
    assert len(matched_articles(conn, "KXFED-26SEP")) == 1


@pytest.mark.parametrize("bad", ["", "   "])
def test_clean_text_handles_empty_input(bad):
    assert clean_text(bad) == ""
