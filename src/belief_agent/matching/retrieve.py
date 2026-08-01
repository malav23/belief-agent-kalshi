"""BM25 retrieval of candidate articles for a market.

BM25 over embeddings on purpose: it is deterministic, fixture-testable, and needs no
torch or embedding API. It retrieves candidates; the LLM gate in `gate.py` then decides
which are genuinely relevant. Semantic embeddings are a documented future upgrade.

The known weakness is vocabulary mismatch — market titles are terse and jargon-heavy
("KXCPI above 3.0%") while news prose is not. `market_query` compensates by querying
against the title *and* the resolution criteria, which read much more like prose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rank_bm25 import BM25Okapi

from belief_agent.models import Article, Market

_TOKEN = re.compile(r"[a-z0-9]+")

# High-frequency words that carry no discriminating signal between markets. BM25
# already down-weights common terms, but market titles are short enough that these
# would otherwise dominate a query.
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "by",
        "from",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "will",
        "would",
        "shall",
        "should",
        "can",
        "could",
        "may",
        "might",
        "must",
        "do",
        "does",
        "did",
        "this",
        "that",
        "these",
        "those",
        "it",
        "its",
        "their",
        "there",
        "then",
        "than",
        "what",
        "which",
        "who",
        "whom",
        "when",
        "where",
        "how",
        "why",
        "not",
        "no",
        "yes",
        "before",
        "after",
        "above",
        "below",
        "between",
        "during",
        "over",
        "under",
        "again",
        "further",
        "once",
        "more",
        "most",
        "other",
        "some",
        "such",
        "only",
        "own",
        "same",
        "so",
        "too",
        "very",
        "just",
        "market",
        "markets",
        "resolve",
        "resolves",
        "resolved",
        "resolution",
        "yes",
        "no",
        "contract",
    ]
)


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS and len(t) > 1]


def market_query(market: Market) -> list[str]:
    """Query tokens for a market.

    Includes the resolution criteria, not just the title: the criteria are written in
    prose and share far more vocabulary with news copy than a terse ticker title does.
    """
    return tokenize(f"{market.title} {market.subtitle or ''} {market.resolution_criteria}")


def article_document(article: Article) -> list[str]:
    return tokenize(f"{article.title} {article.summary}")


@dataclass(frozen=True)
class Candidate:
    article: Article
    score: float


class ArticleIndex:
    """A BM25 index over a corpus of articles.

    Build once per cycle and query per market — building per market would rescore the
    entire corpus for every question.
    """

    def __init__(self, articles: list[Article]) -> None:
        self.articles = [a for a in articles if article_document(a)]
        self._docs = [article_document(a) for a in self.articles]
        self._vocab = [set(doc) for doc in self._docs]
        self._bm25 = BM25Okapi(self._docs) if self._docs else None

    def __len__(self) -> int:
        return len(self.articles)

    def search(self, market: Market, *, top_k: int, min_overlap: int = 1) -> list[Candidate]:
        """Top-k candidates for a market, best first.

        Relevance is filtered by **term overlap**, and only ranked by BM25 score.
        That distinction matters: BM25Okapi assigns *negative* IDF to any term
        appearing in more than half the corpus, so on a small corpus — every early
        cycle — genuinely matching articles score below zero. Filtering on
        ``score > 0`` therefore silently returns nothing exactly when the index is
        young. Overlap is what we actually mean by "this article mentions the thing".

        Articles sharing no query term at all are dropped rather than padded into the
        results: unrelated context is not politely ignored downstream, it pulls the
        forecast around.
        """
        if self._bm25 is None:
            return []

        query = market_query(market)
        if not query:
            return []

        query_terms = set(query)
        scores = self._bm25.get_scores(query)

        scored = [
            Candidate(article, float(score))
            for article, score, vocab in zip(self.articles, scores, self._vocab, strict=True)
            if len(query_terms & vocab) >= min_overlap
        ]
        scored.sort(key=lambda c: c.score, reverse=True)
        return scored[:top_k]
