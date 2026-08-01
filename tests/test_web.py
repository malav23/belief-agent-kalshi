"""The dashboard: every route renders, with and without data."""

import pytest
from fastapi.testclient import TestClient

from belief_agent import db
from belief_agent.config import settings
from belief_agent.kalshi.pricing import Quote
from belief_agent.portfolio import policy
from belief_agent.portfolio.ledger import open_trade
from belief_agent.web import charts
from belief_agent.web.app import app

ROUTES = ["/", "/markets", "/trades", "/calibration", "/news"]
QUOTE = Quote(yes_bid=36, yes_ask=37, no_bid=63, no_ask=64)


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A dashboard backed by a temporary database."""
    monkeypatch.setattr(settings, "belief_agent_db", tmp_path / "web.db")
    return TestClient(app)


def seed(tmp_path):
    conn = db.connect(tmp_path / "web.db")
    db.ensure_opening_balance(conn)
    conn.execute(
        """INSERT INTO markets (ticker,title,resolution_criteria,category,status,
                                first_seen_at,last_seen_at)
           VALUES ('M1','Will X happen?','Resolves YES if X.','Politics','active','t','t')"""
    )
    conn.execute(
        """INSERT INTO market_snapshots (ticker, ts, yes_bid, yes_ask, no_bid)
           VALUES ('M1','2026-08-01T00:00:00+00:00',36,37,63)"""
    )
    conn.execute(
        """INSERT INTO forecasts (ticker, belief, spread, market_probability, edge,
                                  gate_reason, traded, created_at)
           VALUES ('M1',0.60,0.05,0.365,0.235,'edge +0.235',1,'2026-08-01T00:00:00+00:00')"""
    )
    conn.execute(
        """INSERT INTO forecast_runs (ticker, framing, prompt_version, model, effort,
                                      probability, reasoning, key_evidence,
                                      biggest_uncertainty, created_at)
           VALUES ('M1','base_rate',1,'claude-opus-5','medium',0.6,'because','["e1"]',
                   'timing','2026-08-01T00:00:00+00:00')"""
    )
    conn.execute(
        """INSERT INTO articles (id,source,title,url,canonical_url,summary,fetched_at)
           VALUES ('a1','bbc','X looks likely','https://e.com/a','https://e.com/a','s','t')"""
    )
    conn.execute(
        """INSERT INTO article_market_links (ticker,article_id,score,gate_verdict,
                                             gate_reason,created_at)
           VALUES ('M1','a1',4.2,1,'direct','t')"""
    )
    decision = policy.decide(belief=0.60, spread=0.05, quote=QUOTE, bankroll_cents=100_000)
    open_trade(conn, ticker="M1", decision=decision, belief=0.60, market_probability=0.365)
    conn.close()


# --- empty database ---------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
def test_route_renders_on_an_empty_database(client, route):
    """A fresh install must not 500 before the first cycle."""
    response = client.get(route)
    assert response.status_code == 200
    assert "Belief" in response.text


def test_overview_says_there_is_nothing_to_score_yet(client):
    assert "No settled forecasts yet" in client.get("/").text


def test_unknown_market_returns_404(client):
    assert client.get("/markets/NOPE").status_code == 404


# --- populated --------------------------------------------------------------


@pytest.mark.parametrize("route", [*ROUTES, "/markets/M1"])
def test_route_renders_with_data(client, tmp_path, route):
    seed(tmp_path)
    response = client.get(route)
    assert response.status_code == 200
    assert "Traceback" not in response.text


def test_market_detail_shows_the_framings_and_their_version(client, tmp_path):
    """A belief must be explainable — the prompt version is part of that."""
    seed(tmp_path)
    body = client.get("/markets/M1").text

    assert "base_rate" in body
    assert "v1" in body
    assert "because" in body  # the reasoning
    assert "timing" in body  # biggest uncertainty


def test_market_detail_shows_matched_articles_with_the_gate_verdict(client, tmp_path):
    seed(tmp_path)
    body = client.get("/markets/M1").text
    assert "X looks likely" in body
    assert "kept" in body


def test_trades_page_shows_the_fee(client, tmp_path):
    """Fee drag must be visible, not folded silently into cost."""
    seed(tmp_path)
    body = client.get("/trades").text
    assert "Fees paid" in body


def test_calibration_page_names_the_market_baseline(client, tmp_path):
    seed(tmp_path)
    body = client.get("/calibration").text
    assert "Brier (market)" in body
    assert "the baseline to beat" in body


# --- chart geometry ---------------------------------------------------------


def test_empty_chart_is_flagged_rather_than_drawn():
    assert charts.timeseries([([], 1, "x")]).empty is True
    assert charts.calibration([]).empty is True


def test_timeseries_builds_a_path_per_series():
    chart = charts.timeseries(
        [
            ([{"ts": "2026-08-01", "v": 1.0}, {"ts": "2026-08-02", "v": 2.0}], 1, "a"),
            ([{"ts": "2026-08-01", "v": 3.0}, {"ts": "2026-08-02", "v": 4.0}], 2, "b"),
        ]
    )
    assert chart.empty is False
    assert len(chart.series) == 2
    assert chart.series[0].path.startswith("M")
    assert chart.series[1].slot == 2


def test_single_point_series_does_not_divide_by_zero():
    chart = charts.timeseries([([{"ts": "2026-08-01", "v": 5.0}], 1, "a")])
    assert chart.empty is False
    assert len(chart.series[0].points) == 1


def test_flat_series_gets_a_nonzero_y_range():
    """A constant balance must not collapse the plot to a zero-height band."""
    chart = charts.timeseries([([{"ts": "a", "v": 1000.0}, {"ts": "b", "v": 1000.0}], 1, "a")])
    ys = [p.y for p in chart.series[0].points]
    assert all(chart.plot_top <= y <= chart.plot_bottom for y in ys)


def test_calibration_draws_the_perfect_calibration_diagonal():
    chart = charts.calibration([{"predicted": 0.8, "observed": 0.7, "n": 3}])
    assert chart.reference  # the diagonal is the whole point of the chart
    assert chart.series[0].points[0].label.startswith("predicted")


def test_calibration_points_carry_the_sample_size():
    """A bin with n=1 must not look as authoritative as one with n=50."""
    chart = charts.calibration([{"predicted": 0.8, "observed": 0.7, "n": 42}])
    assert "n=42" in chart.series[0].points[0].label
