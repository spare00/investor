"""Benchmark alignment must use the portfolio's own return intervals.

A portfolio that only marks Friday and Tuesday must be compared against the
benchmark's Friday->Tuesday move. Comparing it against the benchmark's
Monday->Tuesday daily return silently understates (or overstates) relative
performance, so these tests pin the endpoint-interval contract and the
unavailable-rather-than-filled behaviour on gaps.
"""

from datetime import UTC, datetime

import pytest

from app.performance.benchmarks import (
    aligned_benchmark_levels,
    aligned_benchmark_returns,
    load_and_align,
)
from app.performance.types import MetricStatus

FRI = datetime(2024, 1, 5, tzinfo=UTC)
MON = datetime(2024, 1, 8, tzinfo=UTC)
TUE = datetime(2024, 1, 9, tzinfo=UTC)

# Benchmark observes the weekend-skipped Monday; the portfolio does not.
BENCH_FRI_MON_TUE = {"2024-01-05": 100.0, "2024-01-08": 110.0, "2024-01-09": 121.0}


def test_skipped_intermediate_day_uses_endpoint_interval() -> None:
    out = load_and_align("SPY", [(FRI, 100.0), (TUE, 121.0)], source=BENCH_FRI_MON_TUE)

    assert out["alignment_status"] == MetricStatus.AVAILABLE
    aligned = out["aligned_returns"]
    assert aligned is not None
    # Fri->Tue, not Mon->Tue (which would be 0.10).
    assert [dt for dt, _ in aligned] == [TUE]
    assert aligned[0][1] == pytest.approx(0.21)
    assert out["period_return"].value == pytest.approx(0.21)


def test_period_return_excludes_pre_window_padding() -> None:
    source = {"2024-01-02": 50.0, "2024-01-03": 60.0, **BENCH_FRI_MON_TUE}
    out = load_and_align("SPY", [(FRI, 100.0), (TUE, 121.0)], source=source)

    pr = out["period_return"]
    assert pr.status == MetricStatus.AVAILABLE
    # Padding would yield 121/50 - 1 = 1.42 against the full loaded series.
    assert pr.value == pytest.approx(0.21)
    assert pr.period_start == FRI
    assert pr.period_end == TUE
    assert pr.observation_count == 2
    # Full series is still reported for provenance, it just does not set the window.
    assert len(out["series"]) == 5


def test_standard_consecutive_dates() -> None:
    source = {"2024-01-05": 100.0, "2024-01-08": 110.0, "2024-01-09": 121.0}
    curve = [(FRI, 100.0), (MON, 105.0), (TUE, 103.0)]
    out = load_and_align("SPY", curve, source=source)

    aligned = out["aligned_returns"]
    assert aligned is not None
    assert [dt for dt, _ in aligned] == [MON, TUE]
    assert [r for _, r in aligned] == pytest.approx([0.10, 0.10])
    assert out["period_return"].value == pytest.approx(0.21)
    assert out["matched_endpoint_count"] == 3


def test_missing_opening_date_is_unavailable_not_filled() -> None:
    source = {"2024-01-08": 110.0, "2024-01-09": 121.0}
    out = load_and_align("SPY", [(FRI, 100.0), (MON, 105.0), (TUE, 103.0)], source=source)

    assert out["alignment_status"] == MetricStatus.UNAVAILABLE
    assert out["aligned_returns"] is None
    assert out["aligned_endpoints"] is None
    assert out["unmatched_dates"] == ["2024-01-05"]
    pr = out["period_return"]
    assert pr.value is None
    assert pr.status == MetricStatus.UNAVAILABLE
    assert "2024-01-05" in (pr.data_quality or "")


def test_missing_interior_date_is_unavailable_not_filled() -> None:
    source = {"2024-01-05": 100.0, "2024-01-09": 121.0}
    out = load_and_align("SPY", [(FRI, 100.0), (MON, 105.0), (TUE, 103.0)], source=source)

    assert out["alignment_status"] == MetricStatus.UNAVAILABLE
    assert out["aligned_returns"] is None
    assert out["unmatched_dates"] == ["2024-01-08"]
    assert out["period_return"].value is None


@pytest.mark.parametrize("invalid_level", [0.0, -1.0, float("nan"), float("inf")])
def test_invalid_level_counts_as_unmatched(invalid_level: float) -> None:
    source = {"2024-01-05": invalid_level, "2024-01-09": 121.0}
    out = load_and_align("SPY", [(FRI, 100.0), (TUE, 121.0)], source=source)

    assert out["alignment_status"] == MetricStatus.UNAVAILABLE
    assert out["unmatched_dates"] == ["2024-01-05"]


def test_empty_curve_is_insufficient() -> None:
    out = load_and_align("SPY", [], source=BENCH_FRI_MON_TUE)

    assert out["alignment_status"] == MetricStatus.INSUFFICIENT_DATA
    assert out["aligned_returns"] is None
    assert out["period_return"].status == MetricStatus.INSUFFICIENT_DATA
    assert out["period_return"].value is None


def test_single_point_curve_is_insufficient() -> None:
    out = load_and_align("SPY", [(FRI, 100.0)], source=BENCH_FRI_MON_TUE)

    assert out["alignment_status"] == MetricStatus.INSUFFICIENT_DATA
    assert out["aligned_returns"] is None
    assert out["period_return"].value is None
    assert out["matched_endpoint_count"] == 1


def test_standalone_returns_require_opening_anchor() -> None:
    series = [(datetime.fromisoformat(d), v) for d, v in sorted(BENCH_FRI_MON_TUE.items())]

    # Without the opening endpoint the first interval has no start: unavailable.
    assert aligned_benchmark_returns([TUE], series) is None

    aligned = aligned_benchmark_returns([TUE], series, opening_date=FRI)
    assert aligned is not None
    assert aligned[0][0] == TUE
    assert aligned[0][1] == pytest.approx(0.21)


def test_standalone_returns_none_on_any_gap() -> None:
    series = [(datetime.fromisoformat(d), v) for d, v in sorted(BENCH_FRI_MON_TUE.items())]
    missing = datetime(2024, 1, 10, tzinfo=UTC)

    assert aligned_benchmark_returns([MON, missing], series, opening_date=FRI) is None
    assert aligned_benchmark_returns([], series, opening_date=FRI) is None


def test_aligned_levels_matches_by_exact_date_only() -> None:
    series = [(datetime.fromisoformat(d), v) for d, v in sorted(BENCH_FRI_MON_TUE.items())]
    # Naive portfolio timestamps mid-session still match on calendar date.
    levels, unmatched = aligned_benchmark_levels(
        [datetime(2024, 1, 5, 16, 0), datetime(2024, 1, 9, 16, 0)], series
    )

    assert unmatched == []
    assert [v for _, v in levels] == [100.0, 121.0]
