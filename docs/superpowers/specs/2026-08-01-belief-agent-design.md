# Belief Agent — Design Spec

**Date:** 2026-08-01
**Status:** Approved, in implementation

## Problem

Build an agent that fetches news from many sources, forms probability beliefs about
Kalshi prediction markets, and paper-trades against those beliefs.

## Goal

A **learning / portfolio project**. Success is an architecture that is real, tested, and
legible end-to-end — not beating the market. Where clean boundaries and squeezing out edge
conflict, take the clean boundary.

This framing is load-bearing. It is why the design favors deterministic testability and an
honest scoring baseline over strategies that would look better in a screenshot.

## Settled decisions

| Area | Decision | Rationale |
|---|---|---|
| News ingest | Free RSS + free APIs only | Zero cost, deterministic, fixture-testable |
| Market scope | Politics, Economics, World (2–3 categories) | Where news actually moves prices; weather/sports would produce confident noise |
| Belief engine | Ensemble of three framings, median-aggregated | Disagreement becomes a measured confidence signal |
| Trade policy | Edge threshold **and** agreement gate; fractional Kelly | Uses the spread already being computed; produces few, defensible trades |
| Interface | FastAPI + HTMX + Chart.js | Best effort-to-impressiveness ratio; one language, no build step |
| Stack | Python | Best fit for the ingest, numeric, and LLM work |

## Key technical finding

Kalshi's public market data at `https://external-api.kalshi.com/trade-api/v2` requires
**no authentication** for `/series`, `/events`, `/markets`, and
`/markets/{ticker}/orderbook`. Since the project only paper-trades, no account, API key,
or RSA request signing is ever needed.

One quirk shapes the design: **the orderbook returns only bids on both sides.** The
yes-ask must be derived as `100 − best_no_bid`. All price derivation is confined to
`kalshi/pricing.py` so this is expressed once.

## Architecture

A linear six-stage pipeline over SQLite, plus a read-only dashboard:

```
sync → ingest → match → forecast → trade → settle    +    serve
```

Each stage is independently runnable, which is what makes a failed cycle debuggable —
an empty result at stage N is nearly always caused by stage N−1.

Module boundaries: `kalshi/` knows nothing about forecasting; `forecast/` never imports
from `portfolio/`; `web/` is read-only and never triggers a cycle.

## The three invariants

**1. Framings never see the market price.** Each sees the question, resolution criteria,
close date, and matched articles. Nothing price-derived. Anchoring on the price would
collapse "belief" into "price plus noise," making every calibration number meaningless.
Edge is computed afterward in `portfolio/policy.py`. A test asserts no price field reaches
the prompt payload.

**2. Prompts are versioned files.** Framings live in `prompts/framings/*.md` with
frontmatter; every `forecast_runs` row records the `prompt_version` that produced it.
Without this, an old belief cannot be explained and calibration cannot be compared across
a prompt change.

**3. Scoring reports the vs-market baseline.** Agent Brier *minus* market-price Brier,
always shown. If the agent loses to the market, the dashboard says so — an honest negative
result is a better portfolio piece than a hidden one.

## The three framings

| Framing | Angle |
|---|---|
| `base_rate` | Reference class and base rate first, then adjust for evidence |
| `news_first` | Reason forward from the matched articles |
| `devils_advocate` | Build the strongest opposing case, then price it honestly |

`belief = median(p₁, p₂, p₃)`; `spread = max − min`. The spread gates trading: wide
disagreement means the question is genuinely contested, which is exactly when a confident
position is a bad idea.

The devil's-advocate framing is instructed to converge when the counter-case is weak.
Manufactured disagreement produces false caution just as suppressed disagreement produces
false confidence.

## Matching

BM25 (`rank_bm25`) retrieval over recent articles, then a cheap LLM relevance gate on the
top-K. Chosen over embeddings because it is deterministic, fixture-testable, and needs no
torch or embedding API. Semantic embeddings are a documented future upgrade, not a
phase-1 dependency.

The gate is tuned for **precision over recall**: a forecast from three relevant articles
beats one from twelve where nine are noise, because irrelevant context is not politely
ignored downstream — it pulls the forecast around.

## Trade policy

- Trade only when `|belief − mid| ≥ 0.07` **and** `spread ≤ 0.15`
- Fractional Kelly at 0.25, capped at 2% of bankroll per position, one position per market
- Fills cross the spread at the derived ask, with the Kalshi trading fee applied
- Virtual bankroll starts at $1,000

Filling at mid or dropping the fee are the two classic ways to fake a profitable backtest;
both are explicitly avoided.

## Alternatives rejected

- **LLM web search for ingest** — non-deterministic, untestable, per-market token cost.
- **All Kalshi markets** — most have no news signal; the agent would emit noise.
- **Single LLM call** — no uncertainty estimate, and thin for a portfolio piece.
- **Streamlit** — fastest, but looks like every other Streamlit app.
- **Embeddings for matching** — better semantics, but a heavy phase-1 dependency.
- **Forecast-only, no trading** — cleanest skill measurement, but loses the P&L curve,
  which is the more legible demo.

## Open items to verify during implementation

- **Kalshi fee formula.** Shape is `ceil(c · C · P · (1−P))` with `c ≈ 0.07`. Verify the
  constant, rounding, and any maker/taker split against the published schedule; keep it in
  `kalshi/pricing.py::trading_fee()` with the verification date in a comment.
- **Category filtering.** Confirm how to enumerate Politics / Economics / World markets —
  by series ticker, event category field, or an explicit configured list.
- **Kalshi field naming.** Both bare and suffixed forms exist (`yes_bid` vs
  `yes_bid_dollars`). Normalize at the client boundary into project models.

## Build phases

0. Scaffolding and agent operating layer
1. Foundation — config, DB, Kalshi client + pricing
2. News ingest + BM25 matching
3. Belief engine
4. Trading, settlement, scoring
5. Dashboard

Each phase ends with its tests green and a working CLI command.
