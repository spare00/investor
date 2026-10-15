"""Benchmark series loading and aligned return computation.

Uses adjusted close when available in fixture data. When only unadjusted
close is supplied, corporate actions (splits, dividends) are NOT modeled —
aligned returns may diverge from index total-return benchmarks. Callers should
prefer total-return or adjusted series for relative performance metrics.
Currency conversion is likewise NOT applied: a USD-quoted benchmark compared
against an AUD portfolio curve remains an unreconciled mismatch.

Alignment contract: benchmark LEVELS are matched to the portfolio equity
endpoint dates (including the opening anchor) by exact calendar date, with no
forward fill or interpolation. Returns are then computed over those identical
endpoint intervals, so a portfolio Friday->Tuesday interval is compared against
the benchmark's Friday->Tuesday move, not Monday->Tuesday. Any missing endpoint
makes the alignment unavailable rather than approximate.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from math import isfinite
from typing import Any

from app.performance.returns import simple_return
from app.performance.types import MetricResult, MetricStatus, metric_result

EquityPoint = tuple[datetime, float]

# Built-in fixture benchmarks (date string -> close)
FIXTURE_BENCHMARKS: dict[str, dict[str, float]] = {
    "SPY": {
        "2024-01-02": 100.0,
        "2024-01-03": 100.5,
        "2024-01-04": 99.8,
        "2024-01-05": 101.2,
    },
    "QQQ": {
        "2024-01-02": 200.0,
        "2024-01-03": 201.0,
        "2024-01-04": 199.5,
        "2024-01-05": 202.0,
    },
}


def load_benchmark_series(
    name: str,
    *,
    source: dict[str, float] | None = None,
) -> list[EquityPoint]:
    """Load benchmark from explicit dict or built-in fixture."""
    raw = source if source is not None else FIXTURE_BENCHMARKS.get(name.upper(), {})
    points: list[EquityPoint] = []
    for date_str, close in sorted(raw.items()):
        dt = datetime.fromisoformat(date_str)
        points.append((dt, close))
    return points


def benchmark_period_return(series: Sequence[EquityPoint]) -> MetricResult:
    if len(series) < 2:
        return metric_result(
            "benchmark_return",
            None,
            status=MetricStatus.INSUFFICIENT_DATA,
            observation_count=len(series),
            method="simple",
        )
    start_dt, start = series[0]
    end_dt, end = series[-1]
    return metric_result(
        "benchmark_return",
        simple_return(start, end),
        period_start=start_dt,
        period_end=end_dt,
        observation_count=len(series),
        method="simple_unadjusted",
    )


def _endpoint_interval_returns(levels: Sequence[EquityPoint]) -> list[tuple[datetime, float]]:
    """Returns over consecutive matched endpoints, dated at the closing endpoint."""
    return [
        (dt, simple_return(prev_level, level))
        for (_, prev_level), (dt, level) in zip(levels[:-1], levels[1:], strict=True)
    ]


def aligned_benchmark_levels(
    endpoint_dates: Sequence[datetime],
    benchmark_series: Sequence[EquityPoint],
) -> tuple[list[EquityPoint], list[str]]:
    """Match benchmark levels to endpoint dates by exact calendar date.

    Returns ``(levels, unmatched)``. ``levels`` is only complete when
    ``unmatched`` is empty; non-positive levels count as unmatched because no
    return can be computed from them.
    """
    bench_map = {dt.date(): level for dt, level in benchmark_series}
    levels: list[EquityPoint] = []
    unmatched: list[str] = []
    for dt in endpoint_dates:
        level = bench_map.get(dt.date())
        if level is None or not isfinite(level) or level <= 0:
            unmatched.append(dt.date().isoformat())
            continue
        levels.append((dt, level))
    return levels, unmatched


def aligned_benchmark_returns(
    portfolio_dates: Sequence[datetime],
    benchmark_series: Sequence[EquityPoint],
    *,
    opening_date: datetime | None = None,
) -> list[tuple[datetime, float]] | None:
    """Benchmark returns over the portfolio's own endpoint intervals.

    ``portfolio_dates`` are the closing endpoints of each portfolio return
    interval; ``opening_date`` is the anchor preceding the first of them. The
    opening anchor is required — without it the first interval has no start
    endpoint, so the alignment is unavailable (None) rather than approximated
    from whichever benchmark observation happens to precede it.
    """
    if opening_date is None or not portfolio_dates:
        return None
    endpoint_dates = [opening_date, *portfolio_dates]
    levels, unmatched = aligned_benchmark_levels(endpoint_dates, benchmark_series)
    if unmatched:
        return None
    return _endpoint_interval_returns(levels)


def load_and_align(
    benchmark_name: str,
    portfolio_equity: Sequence[EquityPoint],
    *,
    source: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Align a benchmark to a portfolio equity curve on identical intervals.

    Every portfolio equity date, opening anchor included, must have an exact
    benchmark observation. Returns and ``period_return`` are then derived from
    those matched endpoints only — benchmark history outside the portfolio
    window never pads the period return.
    """
    series = load_benchmark_series(benchmark_name, source=source)
    endpoint_dates = [dt for dt, _ in portfolio_equity]
    levels, unmatched = aligned_benchmark_levels(endpoint_dates, series)
    result: dict[str, Any] = {
        "benchmark_name": benchmark_name,
        "series": series,
        "aligned_endpoints": None,
        "aligned_returns": None,
        "matched_endpoint_count": len(levels),
        "unmatched_dates": unmatched,
        "adjusted_close_limitation": (
            "Returns computed from supplied close prices; splits/dividends not "
            "applied unless caller provides adjusted series."
        ),
    }
    if unmatched:
        result["alignment_status"] = MetricStatus.UNAVAILABLE
        result["period_return"] = metric_result(
            "benchmark_return",
            None,
            status=MetricStatus.UNAVAILABLE,
            observation_count=len(levels),
            benchmark=benchmark_name,
            method="aligned_endpoints",
            data_quality=f"unmatched_benchmark_endpoints:{','.join(unmatched[:5])}",
        )
        return result
    if len(levels) < 2:
        result["alignment_status"] = MetricStatus.INSUFFICIENT_DATA
        result["period_return"] = metric_result(
            "benchmark_return",
            None,
            status=MetricStatus.INSUFFICIENT_DATA,
            observation_count=len(levels),
            benchmark=benchmark_name,
            method="aligned_endpoints",
            data_quality="fewer_than_two_portfolio_endpoints",
        )
        return result
    result["alignment_status"] = MetricStatus.AVAILABLE
    result["aligned_endpoints"] = levels
    result["aligned_returns"] = _endpoint_interval_returns(levels)
    start_dt, start_level = levels[0]
    end_dt, end_level = levels[-1]
    result["period_return"] = metric_result(
        "benchmark_return",
        simple_return(start_level, end_level),
        period_start=start_dt,
        period_end=end_dt,
        observation_count=len(levels),
        benchmark=benchmark_name,
        method="aligned_endpoints_simple_unadjusted",
    )
    return result
