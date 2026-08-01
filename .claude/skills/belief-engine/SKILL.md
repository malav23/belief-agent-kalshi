---
name: belief-engine
description: Use when adding, editing, or debugging a forecasting framing, changing the ensemble aggregation, or touching src/belief_agent/forecast/ or prompts/ — covers the never-show-the-price rule, prompt versioning, structured output schemas, and how to re-run one framing in isolation.
---

# Belief Engine

Turns a market plus its matched news into a probability, a confidence signal, and a
readable rationale.

## How it works

For each market, three **framings** run concurrently. Each is a separate model call with
a different way of approaching the same question:

| Framing | Angle |
|---|---|
| `base_rate` | Establish the structural / historical base rate for this class of event first, *then* adjust for the specific evidence. Guards against over-reacting to a single headline. |
| `news_first` | Reason forward from the matched articles. What do they actually imply, and how strongly? Guards against ignoring genuinely new information. |
| `devils_advocate` | Argue as forcefully as possible for the side the evidence seems to disfavor, *then* state a probability. Surfaces the strongest case against the emerging consensus. |

Aggregation:

```
belief = median(p1, p2, p3)     # robust to one outlier
spread = max(p) - min(p)        # disagreement = low confidence
```

`spread` is not decoration — `portfolio/policy.py` refuses to trade when the framings
disagree. A wide spread means the ensemble found the question genuinely contested, and
that is exactly when a confident position is a bad idea.

All three probabilities and rationales are persisted to `forecast_runs`, so the
dashboard can show *why* the ensemble disagreed rather than just the aggregate.

## ⚠️ The framings must never see the market price

A framing prompt gets: the market question, the resolution criteria, the close date, and
the matched articles. **Never the current price, the mid, the last trade, the volume, or
any other market-derived signal.**

Anchoring on the price collapses "belief" into "price plus noise," which makes every
calibration number in the project meaningless. Edge is computed afterward in
`portfolio/policy.py` by comparing the stored belief against the separately-stored price.

There is a test asserting no price field reaches the prompt payload. If it fails, the bug
is your change, not the test.

## Prompts are versioned files

```
prompts/
  framings/
    base_rate.md
    news_first.md
    devils_advocate.md
  relevance_gate.md
```

Each file has frontmatter:

```markdown
---
id: base_rate
version: 3
model: claude-opus-5
effort: medium
schema: ForecastOutput
---

<the prompt body, with {question} {resolution_criteria} {close_date} {articles} slots>
```

`forecast/framings.py` loads these at startup, and every `forecast_runs` row records
`prompt_version`.

**When you change a prompt, bump `version`.** A belief from three weeks ago must remain
explainable, and comparing calibration before and after a prompt change requires knowing
which prompt produced which belief. Editing a prompt without bumping the version silently
corrupts that history.

Adding a new framing: drop a new file in `prompts/framings/`, register it in
`config.py::ACTIVE_FRAMINGS`, and confirm the aggregation still makes sense — the median
is chosen for three inputs; four requires deciding between mean and median explicitly.

## Structured outputs

Framings return validated objects, never text to be regex'd. Schemas live in
`forecast/schemas.py`:

```python
class ForecastOutput(BaseModel):
    probability: float = Field(ge=0.0, le=1.0)
    reasoning: str
    key_evidence: list[str]
    biggest_uncertainty: str
```

Call with `client.messages.parse()` and the Pydantic model — the SDK validates and
retries on mismatch, so downstream code can trust `probability` is a real float in range.

Do not add a `confidence` field to the schema. Confidence is derived from ensemble
spread, which is a measurement; a self-reported confidence number is not, and having both
invites using the wrong one.

## Model and effort

Defaults in `config.py`:

- `FRAMING_MODEL = "claude-opus-5"`, `EFFORT = "medium"` — judgment-heavy but not
  long-horizon work.
- `GATE_MODEL = "claude-haiku-4-5"` — the relevance filter is a cheap yes/no.

Adaptive thinking is on by default on Opus 5; do not pass `budget_tokens` (removed — it
returns a 400) and do not pass `temperature`/`top_p`/`top_k` (also removed on this model).
Control depth with `output_config={"effort": ...}`.

Cost scales as `markets × framings`. Use `--limit` while developing.

## Debugging one framing

```bash
belief-agent forecast --ticker <TICKER> --framing base_rate --dry-run
```

Prints the fully-rendered prompt, the matched articles it would send, and the parsed
output — without writing to the DB. Use this before changing a prompt, so you can see
what the model is actually reading.

Common causes when a belief looks wrong:

1. **Bad matches.** The articles are irrelevant, so the framing reasoned from noise.
   Check `article_market_links` and the gate verdicts before blaming the prompt.
2. **No articles at all.** The framing fell back to prior knowledge. This should be
   visible, not silent — a market with zero matched articles is a legitimate skip.
3. **Resolution criteria not passed through.** The model answered a subtly different
   question than the one the market settles on. Check the rendered prompt.

Reach for the prompt only after ruling out 1–3.

## Testing

The LLM sits behind a `Forecaster` protocol. Tests inject a `FakeForecaster` returning
scripted probabilities, which makes aggregation, spread, and every downstream gate fully
deterministic. Cases worth having:

- median picks the middle value, not the mean
- spread computed across all framings
- one framing erroring does not lose the other two — degrade, record, continue
- a market with zero matched articles is skipped rather than forecast blind
- no price-derived field appears anywhere in the prompt payload
