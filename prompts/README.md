# Prompts

The running agent's prompts live here as **versioned files**, not string literals in
Python. `forecast/framings.py` loads them at startup; `matching/gate.py` loads the
relevance gate.

```
prompts/
  framings/
    base_rate.md
    news_first.md
    devils_advocate.md
  relevance_gate.md
```

## The versioning contract

Every file carries frontmatter:

```markdown
---
id: base_rate
version: 1
model: claude-opus-5
effort: medium
schema: ForecastOutput
---
```

| Field | Meaning |
|---|---|
| `id` | Stable identifier. Written to `forecast_runs.framing`. Never change it. |
| `version` | Integer. **Bump on every substantive edit.** Written to `forecast_runs.prompt_version`. |
| `model` | Model ID for this prompt. Overrides the `config.py` default when set. |
| `effort` | `low` / `medium` / `high` / `xhigh` / `max`. |
| `schema` | Name of the Pydantic model in `forecast/schemas.py` used for structured output. |

**Bump `version` whenever you change the body.** Every forecast records the version that
produced it. Without that:

- a belief recorded three weeks ago can't be explained — you no longer know what the
  model was asked;
- comparing calibration before and after a prompt change is meaningless, because both
  sets of beliefs look identical in the data.

Fixing a typo that cannot change model behavior is the one reasonable exception. When in
doubt, bump.

## Template slots

Bodies use `{}`-style slots filled by `framings.py`:

| Slot | Contents |
|---|---|
| `{question}` | The market's question text |
| `{resolution_criteria}` | Exact settlement rules — the model must answer *this* question |
| `{close_date}` | When trading closes |
| `{today}` | Current date, so the model can reason about time remaining |
| `{articles}` | Matched articles: title, source, published date, summary |

A missing slot is a hard error at load time, not a silently half-rendered prompt.

## ⚠️ No price fields — ever

There is deliberately no `{price}`, `{mid}`, `{last_trade}`, or `{volume}` slot, and none
may be added. Showing a framing the market price anchors it, and the belief collapses into
"price plus noise" — which invalidates every calibration number the project produces.

Edge is computed afterward in `portfolio/policy.py`, comparing the stored belief against
the separately-stored price. A test asserts no price-derived field reaches the prompt
payload.

## Adding a framing

1. Create `prompts/framings/<id>.md` with frontmatter at `version: 1`.
2. Register the `id` in `config.py::ACTIVE_FRAMINGS`.
3. Reconsider aggregation. The median is chosen for three inputs; with four, mean vs
   median becomes a real decision that must be made explicitly rather than inherited.
4. A new framing should bring a genuinely different *angle*, not a reworded version of an
   existing one. Three prompts that reason the same way produce a fake-confident narrow
   spread — worse than having two framings, because the gate will trust it.

## Testing a prompt change

```bash
belief-agent forecast --ticker <TICKER> --framing base_rate --dry-run
```

Prints the fully-rendered prompt and parsed output without writing to the DB. Look at
what the model actually receives — most "bad prompt" problems turn out to be bad matched
articles or missing resolution criteria.
