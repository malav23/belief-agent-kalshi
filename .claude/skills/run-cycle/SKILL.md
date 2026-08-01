---
name: run-cycle
description: Use when running the belief-agent pipeline locally, debugging a failed or empty cycle, inspecting SQLite state, or working out which stage dropped data — covers per-stage invocation, fixture vs live mode, the useful queries, and the usual failure modes.
---

# Running and Debugging a Cycle

## The pipeline

```
sync → ingest → match → forecast → trade → settle
```

`belief-agent run` executes all six in order and writes a row to `cycles` recording
counts at each stage. Every stage is also a standalone command, so you can re-run one
without repeating the expensive ones.

```bash
belief-agent run --limit 5          # always start here while developing
belief-agent run                    # full cycle — costs real money
belief-agent forecast --ticker X    # re-run one stage for one market
```

**`--limit` caps markets per cycle.** The ensemble is three model calls per market, so an
uncapped cycle on Opus 5 is a few dollars. Develop with `--limit 5`.

**`--dry-run`** goes through the motions and prints what it would do without writing to
the DB or spending tokens. Use it to inspect rendered prompts and candidate trades.

## Fixture vs live mode

```bash
BELIEF_AGENT_MODE=fixtures belief-agent run   # replay tests/fixtures/, no network
BELIEF_AGENT_MODE=live belief-agent run       # default
```

Fixture mode replays cached Kalshi and RSS responses. It is how the test suite runs and
the fastest way to exercise the whole pipeline while changing downstream logic. It does
**not** stub the LLM — pair it with `--dry-run`, or point `FRAMING_MODEL` at a cheap
model, if you want zero spend.

## Reading the state

The DB is a single SQLite file (`data/belief.db` by default — see `config.py`).

```bash
sqlite3 data/belief.db

-- did the last cycle actually do anything?
SELECT * FROM cycles ORDER BY started_at DESC LIMIT 5;

-- markets we're tracking, with the latest price
SELECT m.ticker, m.title, s.yes_bid, s.yes_ask, s.ts
FROM markets m
JOIN market_snapshots s ON s.ticker = m.ticker
WHERE s.ts = (SELECT MAX(ts) FROM market_snapshots WHERE ticker = m.ticker);

-- the three framings behind one belief
SELECT framing, probability, prompt_version, substr(reasoning, 1, 120)
FROM forecast_runs WHERE ticker = 'SOME-TICKER' ORDER BY created_at DESC;

-- why didn't we trade? gate decisions are recorded, not discarded
SELECT ticker, belief, market_price, edge, spread, gate_reason
FROM forecasts ORDER BY created_at DESC LIMIT 20;

-- open positions and marks
SELECT * FROM positions WHERE closed_at IS NULL;

-- articles matched to a market, with the gate verdict
SELECT a.title, l.score, l.gate_verdict
FROM article_market_links l JOIN articles a ON a.id = l.article_id
WHERE l.ticker = 'SOME-TICKER' ORDER BY l.score DESC;
```

## Failure modes, in the order to check them

Work forward through the pipeline. An empty result at stage N is almost always caused by
stage N−1, not by stage N.

**No markets synced.** Check the series/category list in `config.py` — Kalshi ticker
schemes change, and a stale series ticker returns an empty list rather than an error.
Hit `GET /markets?status=open` unfiltered and confirm data comes back at all before
suspecting the client.

**No articles ingested.** A feed changed its URL or schema. Feeds fail in isolation by
design, so one dead feed shows up as a smaller count rather than a crash — check the
per-source counts in the cycle log. Use the `feed-doctor` agent for this.

**Articles ingested but nothing matched.** Two possibilities: BM25 retrieved nothing
(vocabulary mismatch between market titles and news phrasing), or the LLM gate rejected
everything. `article_market_links` stores retrieval scores *and* gate verdicts, so query
it to tell which. If retrieval is the problem, market titles are usually the culprit —
they are terse and jargon-heavy compared to news prose.

**Matches but no forecasts.** Markets with zero matched articles are skipped
deliberately, rather than forecast from prior knowledge alone. Confirm that is what
happened before treating it as a bug.

**Forecasts but no trades.** This is usually correct behavior. The gate needs edge above
threshold **and** ensemble spread below the cap. Read `gate_reason` in `forecasts` — a
cycle producing zero trades because the framings disagreed is the system working.

**Trades but P&L looks impossible.** Check `kalshi/pricing.py` first. Filling at mid
instead of the ask, or dropping the fee, both produce fake profits. The ask must be
derived as `100 - best_no_bid` (see the `kalshi-api` skill).

## Cost control

- `--limit N` — markets per cycle
- `--dry-run` — no tokens spent
- `FRAMING_MODEL` in `config.py` — `claude-sonnet-5` roughly halves cost
- `EFFORT` in `config.py` — `low` for smoke tests
- `ACTIVE_FRAMINGS` — run one framing instead of three while iterating on plumbing

## Before claiming a cycle worked

Do not infer success from the absence of a traceback. Confirm:

1. `cycles` has a new row with non-zero counts at each stage you expected to do work.
2. `forecast_runs` has three rows per forecast market, with the current `prompt_version`.
3. `forecasts` has a belief, a market price, an edge, and a `gate_reason` for every market.
4. Any trades reconcile: `entry_price` equals the derived ask at that time, and the fee is non-zero.

Report what the counts actually were. "Cycle completed" without numbers is not verification.
