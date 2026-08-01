---
name: kalshi-api
description: Use when touching anything under src/belief_agent/kalshi/ or reasoning about Kalshi market data, prices, orderbooks, categories, fees, or settlement — covers the public unauthenticated API contract, the bids-only orderbook and ask derivation, dollar-string units, series-based categories, and the field shapes verified against the live API.
---

# Kalshi Public API

Everything the project needs comes from **public, unauthenticated endpoints**. We only
paper-trade, so no account, API key, or request signing is ever required. If you are
writing auth code, stop — a test asserts we send no credential headers.

> **All field shapes below were verified against the live API on 2026-08-01.** Where
> the docs and reality disagreed, reality is recorded here. Re-verify before trusting
> anything for real money.

## Base URL

```
https://external-api.kalshi.com/trade-api/v2
```

## Endpoints we use

| Endpoint | Purpose |
|---|---|
| `GET /series` | The series catalogue. **Where `category` lives.** |
| `GET /markets` | List markets. Params: `series_ticker`, `event_ticker`, `status`, `limit`, `cursor` |
| `GET /markets/{ticker}` | A single market |
| `GET /markets/{ticker}/orderbook` | Depth. **Bids only — see below** |

## ⚠️ Six things that will bite you

### 1. The orderbook returns only bids, on both sides

There is no ask array. To buy YES you cross against the best NO bid:

```
yes_ask = 100 - best_no_bid
no_ask  = 100 - best_yes_bid
```

**Verified live:** a book with best yes bid `0.3600` and best no bid `0.6300` has the
market itself reporting `yes_ask_dollars: "0.3700"` — exactly `1 − 0.63`.

The response shape is **not** what you would guess:

```json
{"orderbook_fp": {
   "yes_dollars": [["0.0100","10051.62"], ["0.3600","242.46"]],
   "no_dollars":  [["0.0100","25147.49"], ["0.6300","773.54"]]
}}
```

- Wrapper key is `orderbook_fp`, **not** `orderbook`.
- Side keys are `yes_dollars` / `no_dollars`, **not** `yes` / `no`.
- Levels are `[price_dollars, size]` **decimal strings**; sizes are fractional.
- Levels arrive ascending, so the best bid is the last entry — but don't rely on
  order; take the max.

A side can be `null` or empty. That means YES is **untradeable**, not that the ask is
100. Return `None` and let the policy layer skip it.

All of this lives in `kalshi/pricing.py`. Nothing outside that module computes a price.

### 2. Everything is dollar-denominated decimal strings

There are **no bare cent fields**. Prices are `yes_bid_dollars: "0.3600"` (4dp);
quantities are `volume_fp: "85566.49"`. The project stores integer cents, so
conversion happens in `pricing.dollars_to_cents` / `decimal_to_int` and nowhere else.

The markets endpoint also carries `no_bid_dollars` and `no_ask_dollars` — the
bids-only quirk is specific to the **orderbook** endpoint.

### 3. `price_level_structure` can be sub-cent

Values are `linear_cent` and `deci_cent`. Deci-cent markets price in increments
integer cents cannot represent. `dollars_to_cents` **raises** on such a price rather
than rounding, and `sync.is_eligible` filters those markets out. Silently rounding
real money is worse than skipping the market.

### 4. Status is `active`, not `open`

A tradeable market reports `status: "active"`. The `status` *query parameter*
separately accepts `open`. Both spellings are treated as tradeable by
`Market.is_open`; don't compare to `"open"` directly.

### 5. Category lives on the series, not the market

Market payloads have **no category field at all**. Scope filtering therefore starts
from `GET /series`, then fetches markets per `series_ticker`.

**The `/series` endpoint ignores both `category` and `limit`** — it returns the entire
catalogue (~12,000 series, ~15 MB) regardless of what you pass. Fetch once per cycle,
filter client-side, cache. Never call it per market.

Real category values (verified): `Climate and Weather`, `Commodities`, `Companies`,
`Crypto`, `Economics`, `Education`, `Elections`, `Entertainment`, `Exotics`,
`Financials`, `Health`, `Mentions`, `Politics`, `Science and Technology`, `Social`,
`Sports`, `Transportation`, `World`.

> **`Elections` is a separate category from `Politics`** and is the most news-driven of
> all — it is ~1,500 of the ~4,400 series in our scope. Omitting it silently excludes
> the project's best markets.

### 6. The host intermittently resets connections

Roughly 1 request in 8 during development failed with `[Errno 54] Connection reset by
peer`, independent of User-Agent. `KalshiClient._get` therefore retries
`httpx.TransportError` as well as 429/5xx. Without that, a routine sync fails outright
every few minutes. Client errors (4xx other than 429) are never retried.

## Pagination

`/markets` and `/series` are cursor-paginated: the response carries a `cursor`, which
you pass back as the `cursor` param. An empty or absent cursor means the end.

`KalshiClient._paginate` handles this, with two guards a naive loop lacks:

- **A repeated cursor stops iteration.** A server echoing the same cursor would
  otherwise hang the agent forever.
- **`max_pages` bounds it absolutely**, raising rather than spinning.

Both are covered by tests. Don't hand-roll pagination at a call site.

## Fees

The series object carries `fee_type` — one of `quadratic` or
`quadratic_with_maker_fees` — and an integer `fee_multiplier` (observed: 0 or 1). This
confirms the fee is quadratic in price: largest near 50c, smallest at the extremes.

```
fee = ceil(c * multiplier * contracts * P * (1 - P))     # P in dollars
```

> **The quadratic shape is verified from the API; the coefficient `c ≈ 0.07` is NOT.**
> Verify it against Kalshi's published fee schedule before trusting P&L, and update the
> comment in `pricing.trading_fee` with the date. A `fee_multiplier` of 0 is the one
> case that legitimately yields a zero fee.

Fees are charged on entry and modelled on every simulated fill. Omitting them — or
filling at mid rather than the ask — are the two classic ways to fake a profitable
backtest.

## Settlement

`status: "settled"` plus a non-empty `result` (`"yes"` / `"no"`) means the outcome is
known. `Market.is_settled` requires **both**.

Markets can be `closed` — untradeable — for some time before settling. Treat that as
"outcome not yet known" and keep re-checking. **Never infer the result from the last
traded price.**

## Testing

Never hit the live API from tests; `tests/conftest.py` blocks socket connections
outright. Fixtures in `tests/fixtures/kalshi/` are **real captured responses**:

| Fixture | Covers |
|---|---|
| `orderbook_real.json` | A real two-sided book (yes bid 0.36, no bid 0.63) |
| `markets_real.json` | Real market payload with dollar-string fields |
| `series_real.json` | Trimmed series sample spanning many categories |

Scenarios that can't be captured live — a settled market, a second page, a deci-cent
market — are produced by minimally mutating a real payload in the test, not by
inventing a payload from scratch. Invented fixtures are how the first version of this
module ended up wrong about every field name.
