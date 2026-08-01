"""The ensemble: prompt construction, aggregation, degradation, persistence.

The first test in this file is the most important one in the project.
"""

from datetime import UTC, datetime

import pytest

from belief_agent.forecast import engine
from belief_agent.forecast.schemas import ForecastOutput
from belief_agent.llm import LLMError, ScriptedClient
from belief_agent.models import Market
from belief_agent.prompts import FORBIDDEN_SLOTS, PromptError, load_prompt, render_prompt

FRAMINGS = ["base_rate", "news_first", "devils_advocate"]


def a_market(**kw):
    defaults = {
        "ticker": "KXFED-26SEP",
        "title": "Fed cuts rates by 25bp in September 2026?",
        "resolution_criteria": "Resolves YES if the FOMC announces a 25bp reduction.",
        "status": "active",
        "close_time": datetime(2026, 9, 16, tzinfo=UTC),
    }
    return Market(**(defaults | kw))


def an_output(p: float) -> ForecastOutput:
    return ForecastOutput(
        probability=p, reasoning="because", key_evidence=["e"], biggest_uncertainty="u"
    )


class FakeRow(dict):
    """sqlite3.Row-alike for prompt formatting."""

    def __getitem__(self, k):
        return self.get(k)


ARTICLES = [
    FakeRow(
        source="reuters",
        title="FOMC signals a cut",
        summary="Officials point to easing inflation.",
        published_at="2026-07-28",
        fetched_at="2026-07-29",
    )
]


# --- THE invariant ----------------------------------------------------------


@pytest.mark.parametrize("framing", FRAMINGS)
def test_no_market_price_reaches_the_prompt(framing):
    """Framings must never see the price.

    Anchoring on it collapses "belief" into "price plus noise", which makes every
    calibration number in the project meaningless. Edge is computed afterward in
    portfolio/policy.py from the separately-stored price.
    """
    market = a_market(yes_bid=42, yes_ask=45, no_bid=55, last_price=44, volume=128400)
    text = engine.build_prompt(framing, market, ARTICLES).text.lower()

    for forbidden in ("42", "45", "55", "44", "128400", "yes_bid", "yes_ask", "last_price"):
        assert forbidden not in text, f"{framing} prompt leaked {forbidden!r}"


def test_prompt_files_cannot_declare_a_price_slot():
    """Guard the invariant at load time, not just at call sites."""
    for framing in FRAMINGS:
        assert not (load_prompt(framing).slots & FORBIDDEN_SLOTS)


# --- prompt loading ---------------------------------------------------------


@pytest.mark.parametrize("framing", FRAMINGS)
def test_every_framing_declares_a_version(framing):
    """Without a version, an old belief cannot be explained after a prompt change."""
    assert load_prompt(framing).version >= 1


def test_missing_slot_raises_rather_than_half_rendering():
    """A prompt containing a literal {articles} would still get a confident answer."""
    with pytest.raises(PromptError, match="needs slots"):
        render_prompt("base_rate", question="q")


@pytest.mark.parametrize("framing", FRAMINGS)
def test_prompt_renders_market_details(framing):
    text = engine.build_prompt(framing, a_market(), ARTICLES).text
    assert "Fed cuts rates by 25bp" in text
    assert "FOMC announces a 25bp reduction" in text
    assert "FOMC signals a cut" in text


def test_absent_articles_are_stated_explicitly():
    """A framing must know it has no evidence, not silently receive an empty list."""
    text = engine.build_prompt("news_first", a_market(), []).text
    assert "no relevant articles" in text


# --- aggregation ------------------------------------------------------------


def test_belief_is_the_median_not_the_mean():
    """Median so one wild framing cannot drag the aggregate."""
    runs = [
        engine.FramingRun("a", 1, "m", "medium", an_output(0.30)),
        engine.FramingRun("b", 1, "m", "medium", an_output(0.40)),
        engine.FramingRun("c", 1, "m", "medium", an_output(0.95)),
    ]
    belief, spread = engine.aggregate(runs)

    assert belief == pytest.approx(0.40)  # mean would be 0.55
    assert spread == pytest.approx(0.65)


def test_spread_measures_full_disagreement():
    runs = [
        engine.FramingRun("a", 1, "m", "medium", an_output(0.20)),
        engine.FramingRun("b", 1, "m", "medium", an_output(0.25)),
        engine.FramingRun("c", 1, "m", "medium", an_output(0.22)),
    ]
    _, spread = engine.aggregate(runs)
    assert spread == pytest.approx(0.05)


def test_single_surviving_framing_has_no_measurable_spread():
    """With one datapoint, confidence is unknown — the gate must not trade on it."""
    runs = [
        engine.FramingRun("a", 1, "m", "medium", an_output(0.30)),
        engine.FramingRun("b", 1, "m", "medium", None, "boom"),
    ]
    belief, spread = engine.aggregate(runs)
    assert belief == pytest.approx(0.30)
    assert spread is None


def test_all_framings_failing_yields_no_belief():
    runs = [engine.FramingRun("a", 1, "m", "medium", None, "boom")]
    assert engine.aggregate(runs) == (None, None)


# --- degradation ------------------------------------------------------------


def test_one_failing_framing_does_not_lose_the_others():
    llm = ScriptedClient([an_output(0.30), LLMError("timeout"), an_output(0.50)])
    result = engine.forecast_market(a_market(), ARTICLES, llm, framings=FRAMINGS, max_workers=1)

    assert len(result.succeeded) == 2
    assert result.belief == pytest.approx(0.40)
    assert any(r.error for r in result.runs)


def test_each_framing_is_called_once():
    llm = ScriptedClient([an_output(0.3), an_output(0.4), an_output(0.5)])
    engine.forecast_market(a_market(), ARTICLES, llm, framings=FRAMINGS, max_workers=1)
    assert len(llm.prompts) == 3


# --- persistence ------------------------------------------------------------


def test_persist_writes_a_row_per_framing_with_its_version(conn):
    conn.execute(
        """INSERT INTO markets (ticker,title,status,first_seen_at,last_seen_at)
           VALUES ('KXFED-26SEP','t','active','now','now')"""
    )
    llm = ScriptedClient([an_output(0.3), an_output(0.4), an_output(0.5)])
    result = engine.forecast_market(a_market(), ARTICLES, llm, framings=FRAMINGS, max_workers=1)

    engine.persist(conn, result, cycle_id=None, market_probability=0.45)

    rows = conn.execute("SELECT framing, prompt_version FROM forecast_runs").fetchall()
    assert len(rows) == 3
    assert all(r["prompt_version"] >= 1 for r in rows)


def test_persist_captures_the_market_price_at_forecast_time(conn):
    """Storing it here is what makes the vs-market baseline computable later."""
    conn.execute(
        """INSERT INTO markets (ticker,title,status,first_seen_at,last_seen_at)
           VALUES ('KXFED-26SEP','t','active','now','now')"""
    )
    llm = ScriptedClient([an_output(0.60), an_output(0.60), an_output(0.60)])
    result = engine.forecast_market(a_market(), ARTICLES, llm, framings=FRAMINGS, max_workers=1)

    engine.persist(conn, result, cycle_id=None, market_probability=0.45)

    row = conn.execute("SELECT * FROM forecasts").fetchone()
    assert row["market_probability"] == pytest.approx(0.45)
    assert row["edge"] == pytest.approx(0.15)
    assert row["belief"] == pytest.approx(0.60)


def test_failed_framings_are_recorded_with_their_error(conn):
    """A silent failure would look identical to a framing that simply agreed."""
    conn.execute(
        """INSERT INTO markets (ticker,title,status,first_seen_at,last_seen_at)
           VALUES ('KXFED-26SEP','t','active','now','now')"""
    )
    llm = ScriptedClient([an_output(0.3), LLMError("rate limited"), an_output(0.5)])
    result = engine.forecast_market(a_market(), ARTICLES, llm, framings=FRAMINGS, max_workers=1)
    engine.persist(conn, result, cycle_id=None, market_probability=0.4)

    errors = conn.execute("SELECT error FROM forecast_runs WHERE error IS NOT NULL").fetchall()
    assert len(errors) == 1
    assert "rate limited" in errors[0]["error"]


def test_no_forecast_row_when_every_framing_failed(conn):
    conn.execute(
        """INSERT INTO markets (ticker,title,status,first_seen_at,last_seen_at)
           VALUES ('KXFED-26SEP','t','active','now','now')"""
    )
    llm = ScriptedClient([LLMError("a"), LLMError("b"), LLMError("c")])
    result = engine.forecast_market(a_market(), ARTICLES, llm, framings=FRAMINGS, max_workers=1)

    assert engine.persist(conn, result, cycle_id=None, market_probability=0.4) is None
    assert conn.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM forecast_runs").fetchone()[0] == 3
