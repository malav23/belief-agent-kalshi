# Belief Agent

An AI agent that reads the news, forecasts live [Kalshi](https://kalshi.com) prediction markets, paper-trades its forecasts and scores how well calibrated it is.

No real money and no Kalshi account are involved. Market data comes from Kalshi's public API and all trades are simulated.

## How it works

1. Pull markets and prices from Kalshi
2. Read news from RSS and GDELT feeds
3. Match articles to markets
4. Forecast each market three ways (base rate, news, opposing case) without showing the agent the market price
5. Trade only when the forecast differs enough from the price and the three forecasts agree
6. Settle trades and score the agent against simply trusting the market

A web dashboard shows the forecasts, the reasoning, the simulated P&L and a calibration curve.

## Run it

Needs Python 3.12+ and an Anthropic API key.

```bash
uv sync
cp .env.example .env        # add ANTHROPIC_API_KEY
belief-agent run --limit 5  # one cycle over five markets
belief-agent serve          # dashboard at http://localhost:8000
```

## Status

The whole pipeline and dashboard are built, with 161 tests. The two LLM stages haven't been run live yet, and the trading fee coefficient is unverified, so treat the P&L numbers as rough. More detail is in [docs/DETAILS.md](docs/DETAILS.md).

A learning project, not investment advice.

**Stack:** Python, FastAPI, HTMX, SQLite, Claude
