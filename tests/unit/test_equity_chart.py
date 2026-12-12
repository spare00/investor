"""Equity chart window and downsample."""

from datetime import UTC, datetime, timedelta

import pytest

from app.performance.equity_chart import (
    chart_window,
    downsample_equity,
    prices_at_marks,
    rebase_prices_to_equity,
)


def test_chart_window_known_periods() -> None:
    now = datetime(2026, 9, 28, 22, 0, tzinfo=UTC)  # 29 Sep 08:00 Brisbane
    start, end = chart_window("1w", now, timezone_name="Australia/Brisbane")
    assert end == now
    assert start == now - timedelta(days=7)
    ytd, _ = chart_window("ytd", now, timezone_name="Australia/Brisbane")
    assert ytd.year == 2025 and ytd.month == 12 and ytd.day == 31
    all_start, _ = chart_window("all", now, timezone_name="UTC")
    assert all_start.year == 2000


def test_chart_window_rejects_unknown() -> None:
    with pytest.raises(ValueError):
        chart_window("2w", datetime(2026, 1, 1, tzinfo=UTC))


def test_prices_at_marks_keep_the_real_quote() -> None:
    t0 = datetime(2026, 9, 16, tzinfo=UTC)
    t1 = t0 + timedelta(days=1)
    equity = [(t0, 978_000.0), (t1, 980_000.0)]
    prices = [(t0, 280.0), (t1, 274.0)]
    assert prices_at_marks(equity, prices) == pytest.approx([280.0, 274.0])


def test_rebase_grows_starting_equity_with_the_index() -> None:
    t0 = datetime(2026, 9, 16, tzinfo=UTC)
    t1 = t0 + timedelta(days=1)
    equity = [(t0, 1000.0), (t1, 1100.0)]
    prices = [(t0 - timedelta(hours=2), 200.0), (t0, 200.0), (t1, 220.0)]
    out = rebase_prices_to_equity(equity, prices)
    assert out[0] == pytest.approx(1000.0)
    assert out[1] == pytest.approx(1100.0)


def test_rebase_waits_until_the_first_price() -> None:
    t0 = datetime(2026, 9, 1, tzinfo=UTC)
    t1 = t0 + timedelta(days=2)
    equity = [(t0, 500.0), (t1, 500.0)]
    prices = [(t1, 50.0), (t1 + timedelta(days=1), 60.0)]
    out = rebase_prices_to_equity(equity, prices)
    assert out[0] is None
    assert out[1] == pytest.approx(500.0)


def test_downsample_keeps_ends_and_cap() -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    points = [(t0 + timedelta(minutes=i), 100.0 + i) for i in range(1000)]
    out = downsample_equity(points, max_points=240)
    assert len(out) <= 240
    assert out[0] == points[0]
    assert out[-1] == points[-1]
    assert out == sorted(out, key=lambda row: row[0])


def test_downsample_indices_stay_row_aligned_with_equity() -> None:
    from app.performance.equity_chart import downsample_indices

    idx = downsample_indices(1000, max_points=240)
    assert len(idx) <= 240 and idx[0] == 0 and idx[-1] == 999
    assert idx == sorted(set(idx))
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    points = [(t0 + timedelta(minutes=i), 100.0 + i) for i in range(1000)]
    assert [points[i] for i in idx] == downsample_equity(points, max_points=240)
    assert downsample_indices(5, max_points=240) == [0, 1, 2, 3, 4]


def test_exfx_restates_usd_leg_at_the_first_dated_rate() -> None:
    from app.performance.equity_chart import exfx_series

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    sampled = [
        (t0, 1_000_000.0),
        (t0 + timedelta(days=1), 1_010_000.0),
        (t0 + timedelta(days=2), 1_005_000.0),
    ]
    # USD leg of 600k repriced at the window's first rate when FX moves.
    usd = [600_000.0, 600_000.0, 600_000.0]
    rates = [1.40, 1.45, 1.43]
    out = exfx_series(sampled, usd, rates)
    assert out[0] == pytest.approx(1_000_000.0)  # base rate → unchanged
    assert out[1] == pytest.approx(1_010_000.0 - 600_000.0 * 0.05)
    assert out[2] == pytest.approx(1_005_000.0 - 600_000.0 * 0.03)


def test_exfx_skips_undated_marks_instead_of_guessing() -> None:
    from app.performance.equity_chart import exfx_series

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    sampled = [
        (t0, 900_000.0),  # pre-evidence snapshot: no rate, no currency split
        (t0 + timedelta(days=1), 1_000_000.0),
        (t0 + timedelta(days=2), 1_020_000.0),
    ]
    usd = [None, 600_000.0, 600_000.0]
    rates = [None, 1.40, 1.44]
    out = exfx_series(sampled, usd, rates)
    assert out[0] is None
    assert out[1] == pytest.approx(1_000_000.0)
    assert out[2] == pytest.approx(1_020_000.0 - 600_000.0 * 0.04)
    # No dated rate anywhere → nothing to restate.
    assert exfx_series(sampled, usd, [None, None, None]) == [None] * 3


def test_restated_rates_freeze_backward_at_first_dated_rate() -> None:
    from app.performance.equity_chart import restated_rates

    # Leading pre-evidence marks adopt the first dated rate so a restated
    # USD series runs the whole window; dated marks keep their rate.
    out = restated_rates([None, None, 1.40, 1.45, 1.43])
    assert out == [1.40, 1.40, 1.40, 1.45, 1.43]
    # No dated FX anywhere → nothing to restate against (native fallback).
    assert restated_rates([None, None]) == [None, None]
    assert restated_rates([]) == []
