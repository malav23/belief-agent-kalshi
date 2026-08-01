# Belief Agent — Kalshi

An agent that reads news, forms calibrated probability beliefs about live Kalshi
prediction markets, paper-trades against those beliefs, and scores itself over time.
A web dashboard surfaces the whole loop.

This is a **learning / portfolio project**. Success is an architecture that is real,
tested, and legible end-to-end — not beating the market. When a tradeoff appears
between clean boundaries and squeezing out edge, take the clean boundary.

## Commands

```bash
uv sync                          # install (or: pip install -e ".[dev]")

belief-agent sync                # 1. pull markets + price snapshots from Kalshi
belief-agent ingest              # 2. pull news, dedupe, persist
belief-agent match               # 3. link articles to markets
belief-agent forecast            # 4. run the ensemble, write beliefs
belief-agent trade               # 5. apply gate + sizing, open positions
belief-agent settle              # 6. resolve settled markets, mark to market
belief-agent score               # metrics: Brier, log loss, calibration
belief-agent run                 # all of 1–6 in order (one cycle)
belief-agent run --limit 5       # same, capped at 5 markets — use this while developing
belief-agent serve               # dashboard at http://localhost:8000

pytest                           # full suite; must pass with networking disabled
pytest -k pricing                # single area
ruff check . && ruff format .
```

## Architecture

One `run` cycle is a linear pipeline. Every stage reads and writes SQLite and is
independently runnable, so any stage can be debugged in isolation.

```
1. market sync   Kalshi public API → markets + market_snapshots
2. news ingest   RSS / GDELT      → articles (deduped)
3. matching      BM25 → LLM gate  → article_market_links
4. forecast      3 framings       → forecast_runs → forecasts (belief + spread)
5. policy        gate + Kelly     → trades → positions
6. settle+score  resolve, mark    → settlements, metrics
7. dashboard     read-only FastAPI over the same DB
```

```
src/belief_agent/
  config.py           settings, series list, thresholds, bankroll, model choice
  db.py               schema + connection
  models.py           Pydantic domain models shared across modules
  kalshi/
    client.py         public API client — cursor pagination, retry
    pricing.py        ask derivation, fee calc, mid price      ← see gotcha #1
  news/
    sources.py        feed registry
    fetch.py          fetchers, per-source error isolation
    store.py          canonical-URL dedupe + persist
  matching/
    retrieve.py       BM25 index over recent articles
    gate.py           LLM relevance filter over top-K
  forecast/
    schemas.py        Pydantic structured-output schemas
    framings.py       loads versioned prompt files from prompts/
    engine.py         runs the ensemble concurrently, aggregates  ← see gotcha #2
  portfolio/
    policy.py         edge + agreement gate, fractional Kelly, caps
    ledger.py         trades, positions, cash
    settlement.py     settle resolved markets, mark open ones
  scoring/
    metrics.py        Brier, log loss, calibration, vs-market baseline
  web/
    app.py            FastAPI routes (read-only)
    templates/        Jinja2 + HTMX
    static/           Chart.js + CSS, vendored — no CDN
  cli.py              typer entrypoint
prompts/              versioned framing + gate prompts        ← see gotcha #3
tests/fixtures/       cached Kalshi JSON + RSS XML
```

**Boundaries to hold.** `kalshi/` knows nothing about forecasting. `forecast/` never
imports from `portfolio/`. `web/` is read-only and never triggers a cycle.

## Gotchas — read before editing

### 1. Kalshi's orderbook returns only bids, on both sides

There is no ask side in the response. The yes-ask must be derived:

```
yes_ask = 100 - best_no_bid
no_ask  = 100 - best_yes_bid
```

Every price derivation lives in `kalshi/pricing.py` and nowhere else. If you find
yourself computing a price inline in another module, move it. Full API contract:
`.claude/skills/kalshi-api/SKILL.md`.

Kalshi's **public market data needs no authentication** — no account, no API key, no
RSA request signing. If you are writing auth code for `kalshi/client.py`, stop; it is
not needed and not wanted.

### 2. The framings must never see the market price

Showing the model the current price anchors it, and "belief" collapses into "market
price plus noise" — which makes the entire calibration story worthless. Each framing
sees the market question, resolution criteria, close date, and matched articles.
Nothing else.

Edge is computed *afterward*, in `portfolio/policy.py`, by comparing the stored belief
against the stored price. This is the single most important invariant in the codebase.
There is a test that asserts it; do not delete it.

### 3. Prompts are versioned files, not string literals

Framing prompts live in `prompts/framings/*.md` with frontmatter (`version`, `model`,
`effort`). Every `forecast_runs` row records the `prompt_version` that produced it.

When you change a prompt, **bump its `version`**. Without that, a belief recorded three
weeks ago cannot be explained, and comparing calibration across a prompt change is
meaningless. See `prompts/README.md`.

### 4. Tests never touch the network

Everything external is a cached fixture in `tests/fixtures/`. The LLM sits behind a
`Forecaster` protocol so tests inject a `FakeForecaster` with scripted probabilities.
If a test needs the network to pass, it is the wrong test.

### 5. BM25 filters on term overlap, not on score

`BM25Okapi` assigns **negative IDF** to any term appearing in more than half the
corpus. On a small corpus — every early cycle — genuinely matching articles therefore
score below zero, and a `score > 0` filter silently returns nothing exactly when the
index is young. `matching/retrieve.py` filters on term overlap and only *ranks* by
BM25 score. Don't "simplify" that back to a score threshold.

Retrieval is deliberately high-recall and produces real false positives (a Netanyahu
market matching UK social-care articles on "rule out"). The LLM gate is the precision
stage, and it fails **closed** — an LLM error rejects candidates rather than admitting
unvetted noise.

### 6. Scoring must report the vs-market baseline

Brier alone flatters the agent. The number that matters is agent Brier *minus* the
Brier of just using the market price as the forecast. Report both, always, including on
the dashboard. If the agent loses to the market, say so plainly — an honest negative
result is a better portfolio piece than a hidden one.

## Conventions

- Python 3.12+. `httpx` for HTTP, `typer` for CLI, `pydantic` for models, `pytest` for tests.
- TDD: write the failing test first. The `superpowers:test-driven-development` skill applies.
- Money in **cents as integers** through the ledger; convert to dollars only for display.
  Probabilities are floats in `[0, 1]`. Never mix the two representations in one variable.
- All timestamps stored UTC ISO-8601. Kalshi returns UTC; do not localize on the way in.
- Config values (thresholds, bankroll, model, limits) belong in `config.py`, never inline.

## Cost

The ensemble is 3 model calls per market per cycle. `MAX_MARKETS_PER_CYCLE`,
`FRAMING_MODEL`, and `EFFORT` in `config.py` are the levers. Use `--limit` while
developing; a full uncapped cycle on `claude-opus-5` is a few dollars.

## Related skills

- `.claude/skills/kalshi-api/` — API contract, pagination, pricing, fees
- `.claude/skills/belief-engine/` — adding or changing a framing
- `.claude/skills/run-cycle/` — running and debugging the pipeline locally
