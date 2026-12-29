# Belief Agent

An AI agent that reads news, forms calibrated probability beliefs about live
[Kalshi](https://kalshi.com) prediction markets, paper-trades against those beliefs, and
scores itself over time. A web dashboard shows the whole loop — beliefs versus market
prices, the reasoning behind each forecast, the simulated P&L, and a calibration curve.

No real money and no Kalshi account are involved. Market data comes from Kalshi's public,
unauthenticated API; all trading is simulated.

## Why it's built this way

Three choices define the project:

**The forecaster never sees the market price.** Each framing gets the question, the
resolution criteria, and the matched news — nothing else. Showing it the price would
anchor it, and "belief" would collapse into "price plus noise." Edge is computed
afterward by comparing the stored belief against the separately-stored price. This is
what makes the calibration numbers mean anything.

**Three framings, not one.** Every market is forecast three ways — from the base rate,
from the news, and from the strongest opposing case — and the results are aggregated. The
*disagreement* between them is the interesting output: it becomes the confidence signal
that decides whether to trade at all.

**Scoring reports the market baseline.** Brier score alone flatters any forecaster. The
number that matters is agent Brier minus the Brier of just using the market price. If the
agent loses to the market, the dashboard says so.

## How it works

```
1. sync      Kalshi public API → markets + price snapshots
2. ingest    RSS / GDELT feeds → deduped articles
3. match     BM25 retrieval → LLM relevance gate → article↔market links
4. forecast  3 framings per market → median belief + disagreement spread
5. trade     edge ≥ threshold AND spread ≤ cap → fractional Kelly → simulated fill
6. settle    resolve settled markets, mark to market, score
```

Scope is narrow on purpose: Politics, Economics, and World events, where news genuinely
moves prices. Weather and sports markets are excluded — the agent would produce confident
noise on them.

## Setup

Requires Python 3.12+ and an Anthropic API key.

```bash
git clone <this repo> && cd Belief-agent-kalshi
uv sync                          # or: pip install -e ".[dev]"

cp .env.example .env             # add your ANTHROPIC_API_KEY
```

There is no Kalshi credential to configure. The endpoints used need none.

## Usage

```bash
belief-agent run --limit 5       # one cycle over five markets — start here
belief-agent serve               # dashboard at http://localhost:8000
belief-agent score               # Brier, log loss, calibration, vs-market baseline
```

Individual stages run standalone (`sync`, `ingest`, `match`, `forecast`, `trade`,
`settle`), which is how you debug one part without paying for the rest.

**Cost:** the ensemble is three model calls per market per cycle. Use `--limit` while
developing. `MAX_MARKETS_PER_CYCLE`, `FRAMING_MODEL`, and `EFFORT` in `config.py` are the
levers; `--dry-run` spends nothing.

## Development

```bash
pytest                           # full suite — runs with networking disabled
ruff check . && ruff format .
```

Everything external is a cached fixture in `tests/fixtures/`, and the LLM sits behind a
`Forecaster` protocol so tests inject scripted probabilities. A test that needs the
network to pass is the wrong test.

Working on this with Claude Code: `CLAUDE.md` has the architecture and the gotchas, and
`.claude/skills/` covers the Kalshi API contract, the belief engine, and running the
pipeline.

## Project layout

```
src/belief_agent/
  kalshi/      public API client + price/fee derivation
  news/        feed registry, fetchers, dedupe
  matching/    BM25 retrieval + LLM relevance gate
  forecast/    the ensemble and its output schemas
  portfolio/   trade policy, ledger, settlement
  scoring/     Brier, log loss, calibration
  web/         FastAPI + HTMX dashboard
prompts/       versioned framing prompts — see prompts/README.md
```

## Status

All six pipeline stages and the dashboard are built, with 161 tests passing and no
network access in the suite.

**Verified live:** market sync against Kalshi (derivation cross-checked — a book with
best no bid 0.63 yields the yes ask of 0.37 that Kalshi itself reports), news ingest
across 20 healthy feeds, and every dashboard route.

**Not yet verified live:** the two LLM stages (relevance gate, forecast ensemble) —
no `ANTHROPIC_API_KEY` was available during development. They are covered by tests
through a scripted client, so the aggregation, gating, sizing, and persistence logic
is exercised; the live prompt round-trip is not.

**Known weakness:** BM25 retrieval produces confident false positives. On real data a
market about Netanyahu retrieved UK social-care articles, matching on "rule out". The
LLM gate exists precisely to catch this, and it is tuned for precision over recall —
but expect it to reject most candidates, which means fewer markets get forecast than
get synced. Semantic embeddings are the documented upgrade path.

**Unverified assumption:** the trading fee coefficient. Kalshi's API confirms the fee
is quadratic in price (`fee_type`, `fee_multiplier` on the series), but the `0.07`
coefficient is a guess, marked `NOT YET VERIFIED` in `kalshi/pricing.py`. P&L figures
are not trustworthy until it is checked against Kalshi's published schedule.

See `docs/superpowers/specs/` for the design spec.

## Disclaimer

A learning project, not investment advice. Simulated results are simulated — they exclude
slippage, partial fills, and the fact that a real order would move the book.
