"""Unit: daily-bar indicator derivation from stored session prints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.market.indicators import (
    atr_wilder,
    average_volume,
    compute_daily_indicators,
    enrich_market_snapshots,
    rsi_wilder,
    sma,
)
from app.universe.accumulation import SessionPrint


def _prints(
    closes: list[float],
    *,
    volumes: list[float | None] | None = None,
    high_low_pct: float = 0.01,
) -> list[SessionPrint]:
    """Synthetic daily sessions in chronological order."""
    vols = volumes if volumes is not None else [1_000_000.0 + i * 1000 for i in range(len(closes))]
    out: list[SessionPrint] = []
    for i, close in enumerate(closes):
        out.append(
            SessionPrint(
                session_date=f"2026-01-{i + 1:02d}",
                close=close,
                open=close * (1 - high_low_pct / 2),
                high=close * (1 + high_low_pct),
                low=close * (1 - high_low_pct),
                volume=vols[i],
            )
        )
    return out


def test_sma_exact_window_only() -> None:
    values = [float(i) for i in range(1, 21)]  # 1..20
    assert sma(values, 5) == (16 + 17 + 18 + 19 + 20) / 5
    assert sma(values, 20) == sum(values) / 20
    assert sma(values, 21) is None  # not enough data
    assert sma(values, 0) is None


def test_rsi_all_up_is_100_and_flat_is_50() -> None:
    rising = [100.0 + i for i in range(30)]
    assert rsi_wilder(rising) == 100.0
    flat = [100.0] * 30
    assert rsi_wilder(flat) == 50.0
    assert rsi_wilder([100.0, 101.0]) is None  # window + 1 required


def test_rsi_known_value() -> None:
    # Declining series: RSI floors at zero.
    falling = [200.0 - i for i in range(20)]
    value = rsi_wilder(falling)
    assert value is not None and 0.0 <= value < 5.0
    mixed = [
        100.0,
        101.0,
        100.5,
        102.0,
        101.5,
        103.0,
        102.5,
        104.0,
        103.5,
        105.0,
        104.5,
        106.0,
        105.5,
        107.0,
        106.5,
    ]
    value = rsi_wilder(mixed)
    assert value is not None and 40.0 < value < 100.0


def test_atr_constant_range_bar() -> None:
    closes = [100.0] * 16
    prints = _prints(closes, high_low_pct=0.02)
    value = atr_wilder(prints)
    # True range for a flat close with +/-2% high/low is exactly 4.0.
    assert value is not None and abs(value - 4.0) < 1e-9
    assert atr_wilder(prints[:15], window=14) is not None
    assert atr_wilder(prints[:14], window=14) is None


def test_atr_requires_high_low() -> None:
    prints = _prints([100.0] * 16)
    prints[5] = SessionPrint(session_date="broken", close=100.0, high=None, low=None)
    assert atr_wilder(prints) is None


def test_average_volume_window_and_minimum() -> None:
    prints = _prints([100.0] * 25)
    value = average_volume(prints, 20, min_sessions=10)
    assert value is not None
    # Mean of the newest 20 synthetic volumes (1,005,000 .. 1,024,000).
    assert abs(value - 1_014_500.0) < 1e-6
    assert average_volume(prints[:9], 20, min_sessions=10) is None
    # Partial window above the minimum is still a measured mean.
    partial = average_volume(prints[:12], 20, min_sessions=10)
    assert partial is not None and partial < value


def test_compute_daily_indicators_gate_friendly() -> None:
    closes = [100.0 + (i % 3) for i in range(25)]
    result = compute_daily_indicators(_prints(closes))
    assert result["avg_volume_20d"] is not None
    assert result["rsi_14"] is not None and 0.0 <= result["rsi_14"] <= 100.0
    assert result["atr_14"] is not None
    assert result["sma_20"] is not None
    assert result["sma_50"] is None  # only 25 sessions
    assert result["sma_200"] is None


def test_enrich_fills_missing_and_never_clobbers() -> None:
    from app.services.normalize import NormalizedMarketSnapshot

    now = datetime.now(UTC)
    prints = _prints([100.0 + (i % 3) for i in range(25)])

    class Snap:
        pass

    market = NormalizedMarketSnapshot(
        symbol="NVDA",
        as_of=now,
        provider="ibkr",
        last=101.0,
        open=None,
        high=None,
        low=None,
        volume=None,
        avg_volume_20d=None,
        atr_14=None,
        rsi_14=None,
        sma_20=None,
        sma_50=None,
        sma_200=None,
        bid=100.9,
        ask=101.1,
        spread_bps=19.8,
        premarket_change_pct=None,
        gap_pct=None,
        vix=None,
        raw_payload={},
        freshness_score=1.0,
        quality_score=0.8,
    )
    assert enrich_market_snapshots([market], {"NVDA": prints}, now=now) == 1
    assert market.avg_volume_20d is not None
    assert market.rsi_14 is not None
    assert market.atr_14 is not None
    assert market.sma_20 is not None
    # Enrichment recomputes quality now that the penalised fields exist.
    assert market.quality_score == 1.0

    # Provider-supplied values win over derived ones.
    market.avg_volume_20d = 42.0
    enrich_market_snapshots([market], {"NVDA": prints}, now=now)
    assert market.avg_volume_20d == 42.0

    # No history for the symbol: nothing changes, quality untouched.
    lonely = NormalizedMarketSnapshot(
        symbol="QQQ",
        as_of=now,
        provider="ibkr",
        last=500.0,
        open=None,
        high=None,
        low=None,
        volume=None,
        avg_volume_20d=None,
        atr_14=None,
        rsi_14=None,
        sma_20=None,
        sma_50=None,
        sma_200=None,
        bid=None,
        ask=None,
        spread_bps=None,
        premarket_change_pct=None,
        gap_pct=None,
        vix=None,
        raw_payload={},
        freshness_score=1.0,
        quality_score=0.8,
    )
    assert enrich_market_snapshots([lonely], {"NVDA": prints}, now=now) == 0
    assert lonely.rsi_14 is None and lonely.quality_score == 0.8


def test_enrich_stale_quote_quality_penalised() -> None:
    from app.services.normalize import NormalizedMarketSnapshot

    now = datetime.now(UTC)
    stale = now - timedelta(hours=2)
    prints = _prints([100.0] * 25)
    market = NormalizedMarketSnapshot(
        symbol="TSLA",
        as_of=stale,
        provider="ibkr",
        last=250.0,
        open=None,
        high=None,
        low=None,
        volume=None,
        avg_volume_20d=None,
        atr_14=None,
        rsi_14=None,
        sma_20=None,
        sma_50=None,
        sma_200=None,
        bid=249.9,
        ask=250.1,
        spread_bps=8.0,
        premarket_change_pct=None,
        gap_pct=None,
        vix=None,
        raw_payload={},
        freshness_score=0.4,
        quality_score=0.5,
    )
    assert enrich_market_snapshots([market], {"TSLA": prints}, now=now) == 1
    # Freshness still dominates: enriched quality improves but stays capped.
    assert 0.3 <= market.quality_score < 1.0
