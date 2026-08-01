"""Server-rendered SVG chart geometry.

Charts are plain SVG built here and emitted by the templates — no charting library,
no CDN, no build step. This module does the arithmetic (scales, paths, ticks); the
templates do the markup, and the palette lives in CSS custom properties so light and
dark mode swap in one place.
"""

from __future__ import annotations

from dataclasses import dataclass, field

PAD_LEFT = 44
PAD_RIGHT = 12
PAD_TOP = 12
PAD_BOTTOM = 26


@dataclass
class Point:
    x: float
    y: float
    label: str = ""


@dataclass
class Series:
    points: list[Point]
    slot: int = 1  # categorical slot -> .line-1 / .line-2
    name: str = ""
    path: str = ""


@dataclass
class Chart:
    width: int
    height: int
    series: list[Series] = field(default_factory=list)
    y_ticks: list[tuple[float, str]] = field(default_factory=list)
    x_ticks: list[tuple[float, str]] = field(default_factory=list)
    plot_left: float = PAD_LEFT
    plot_right: float = 0.0
    plot_top: float = PAD_TOP
    plot_bottom: float = 0.0
    empty: bool = True
    reference: str = ""  # optional diagonal/zero reference path


def _nice_bounds(values: list[float]) -> tuple[float, float]:
    """A y-range with a little headroom, never zero-height."""
    if not values:
        return 0.0, 1.0
    lo, hi = min(values), max(values)
    if lo == hi:
        pad = abs(lo) * 0.1 or 1.0
        return lo - pad, hi + pad
    pad = (hi - lo) * 0.08
    return lo - pad, hi + pad


def _fmt(value: float) -> str:
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    if abs(value) >= 10:
        return f"{value:.0f}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def timeseries(
    series_data: list[tuple[list[dict], int, str]],
    *,
    width: int = 720,
    height: int = 240,
    y_label_suffix: str = "",
    y_min: float | None = None,
    y_max: float | None = None,
) -> Chart:
    """Line chart over an ordered index of points shaped ``{"ts": ..., "v": ...}``.

    Points are laid out by ordinal position rather than true time. The cycles are
    irregular and sparse, and a true time axis would render most runs as a cluster
    against one edge. The x tick labels still show real timestamps, so the axis does
    not claim to be linear in time.
    """
    chart = Chart(width=width, height=height)
    chart.plot_right = width - PAD_RIGHT
    chart.plot_bottom = height - PAD_BOTTOM

    all_values = [p["v"] for data, _, _ in series_data for p in data]
    if not all_values:
        return chart

    longest = max(len(data) for data, _, _ in series_data)
    if longest == 0:
        return chart

    lo, hi = _nice_bounds(all_values)
    if y_min is not None:
        lo = y_min
    if y_max is not None:
        hi = y_max
    span = hi - lo or 1.0

    plot_w = chart.plot_right - chart.plot_left
    plot_h = chart.plot_bottom - chart.plot_top

    def sx(i: int, n: int) -> float:
        if n <= 1:
            return chart.plot_left + plot_w / 2
        return chart.plot_left + plot_w * i / (n - 1)

    def sy(v: float) -> float:
        return chart.plot_bottom - plot_h * (v - lo) / span

    for data, slot, name in series_data:
        pts = [
            Point(
                sx(i, len(data)),
                sy(p["v"]),
                f"{str(p['ts'])[:16]} · {_fmt(p['v'])}{y_label_suffix}",
            )
            for i, p in enumerate(data)
        ]
        path = " ".join(
            f"{'M' if i == 0 else 'L'}{pt.x:.1f},{pt.y:.1f}" for i, pt in enumerate(pts)
        )
        chart.series.append(Series(points=pts, slot=slot, name=name, path=path))

    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        value = lo + span * frac
        chart.y_ticks.append((sy(value), f"{_fmt(value)}{y_label_suffix}"))

    first_data = series_data[0][0]
    if first_data:
        for i in (0, len(first_data) - 1) if len(first_data) > 1 else (0,):
            chart.x_ticks.append((sx(i, len(first_data)), str(first_data[i]["ts"])[:10]))

    chart.empty = False
    return chart


def calibration(bins: list[dict], *, width: int = 460, height: int = 320) -> Chart:
    """Predicted vs observed frequency, against the perfect-calibration diagonal.

    Both axes are 0–100%, so the diagonal is the reference: points above it mean the
    agent under-forecast, below means it was overconfident.
    """
    chart = Chart(width=width, height=height)
    chart.plot_right = width - PAD_RIGHT
    chart.plot_bottom = height - PAD_BOTTOM
    plot_w = chart.plot_right - chart.plot_left
    plot_h = chart.plot_bottom - chart.plot_top

    def sx(v: float) -> float:
        return chart.plot_left + plot_w * v / 100.0

    def sy(v: float) -> float:
        return chart.plot_bottom - plot_h * v / 100.0

    for value in (0, 25, 50, 75, 100):
        chart.y_ticks.append((sy(value), f"{value}%"))
        chart.x_ticks.append((sx(value), f"{value}%"))

    chart.reference = f"M{sx(0):.1f},{sy(0):.1f} L{sx(100):.1f},{sy(100):.1f}"

    if bins:
        pts = [
            Point(
                sx(b["predicted"] * 100),
                sy(b["observed"] * 100),
                f"predicted {b['predicted'] * 100:.0f}% · observed "
                f"{b['observed'] * 100:.0f}% · n={b['n']}",
            )
            for b in bins
        ]
        chart.series.append(Series(points=pts, slot=1, name="Observed"))
        chart.empty = False

    return chart
