"""Daily-bar indicators derived from stored session prints.

The IBKR quote feed supplies OHLCV but none of the derived fields the
sleeve playbooks read (``avg_volume_20d``, ``rsi_14``, ``atr_14``,
``sma_20/50/200``). With no collector filling them, every risk gate that
needs them fails closed and the books starve (see
``docs/sleeve_supply.md``). This module computes them deterministically
from persisted session prints so the gates get measured inputs again.

Conventions:

- Windows are exact: a 20-session average uses the last 20 sessions.
  ``average_volume`` accepts a partial window (≥ ``min_sessions``) because a
  20-session average over the 10 most recent sessions is still a measured
  number, while a 2-session one is mostly noise.
- ``rsi_14``/``atr_14`` use Wilder smoothing over all available sessions,
  not just the first window.
- All functions are pure: same prints in, same numbers out.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol

from app.services.normalize import score_market_quality_fields

# sma_200 needs 200 sessions plus today's partial print; +20 buffer.
INDICATOR_SESSIONS = 220


class _PricedSession(Protocol):
    session_date: str
    close: float
    open: float | None
    high: float | None
    low: float | None
    volume: float | None


def sma(values: Sequence[float], window: int) -> float | None:
    """Simple moving average over the last ``window`` values, or None."""
    if window <= 0 or len(values) < window:
        return None
    return sum(values[-window:]) / window


def rsi_wilder(closes: Sequence[float], window: int = 14) -> float | None:
    """Wilder RSI. Needs ``window`` + 1 closes; smooths over everything newer."""
    if window <= 0 or len(closes) < window + 1:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for prev, cur in zip(closes, closes[1:], strict=False):
        change = cur - prev
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains[:window]) / window
    avg_loss = sum(losses[:window]) / window
    for gain, loss in zip(gains[window:], losses[window:], strict=False):
        avg_gain = (avg_gain * (window - 1) + gain) / window
        avg_loss = (avg_loss * (window - 1) + loss) / window
    if avg_gain <= 0.0 and avg_loss <= 0.0:
        return 50.0
    if avg_loss <= 0.0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _true_range(prev_close: float, session: _PricedSession) -> float | None:
    high, low = session.high, session.low
    if high is None or low is None or high < low:
        return None
    return max(high - low, abs(high - prev_close), abs(low - prev_close))


def atr_wilder(sessions: Sequence[_PricedSession], window: int = 14) -> float | None:
    """Wilder ATR over daily true ranges. Needs ``window`` + 1 sessions."""
    if window <= 0 or len(sessions) < window + 1:
        return None
    ranges: list[float] = []
    for prev, cur in zip(sessions, sessions[1:], strict=False):
        tr = _true_range(prev.close, cur)
        if tr is None:
            return None
        ranges.append(tr)
    atr = sum(ranges[:window]) / window
    for tr in ranges[window:]:
        atr = (atr * (window - 1) + tr) / window
    return atr


def average_volume(
    sessions: Sequence[_PricedSession], window: int = 20, *, min_sessions: int = 10
) -> float | None:
    """Mean session volume over the last ``window`` sessions."""
    if window <= 0 or min_sessions <= 0:
        return None
    volumes = [
        float(p.volume)
        for p in sessions[-window:]
        if p.volume is not None and p.volume >= 0
    ]
    if len(volumes) < min_sessions:
        return None
    return sum(volumes) / len(volumes)


class _EnrichableSnapshot(Protocol):
    symbol: str
    as_of: datetime
    last: float
    bid: float | None
    ask: float | None
    avg_volume_20d: float | None
    atr_14: float | None
    rsi_14: float | None
    sma_20: float | None
    sma_50: float | None
    sma_200: float | None
    quality_score: float


_INDICATOR_FIELDS = (
    "avg_volume_20d",
    "atr_14",
    "rsi_14",
    "sma_20",
    "sma_50",
    "sma_200",
)


def compute_daily_indicators(
    sessions: Sequence[_PricedSession],
) -> dict[str, float | None]:
    """Indicator map for one symbol from its chronological session prints."""
    closes = [float(p.close) for p in sessions]
    return {
        "avg_volume_20d": average_volume(sessions, 20),
        "atr_14": atr_wilder(sessions),
        "rsi_14": rsi_wilder(closes),
        "sma_20": sma(closes, 20),
        "sma_50": sma(closes, 50),
        "sma_200": sma(closes, 200),
    }


def enrich_market_snapshots(
    markets: Sequence[_EnrichableSnapshot],
    session_prints: Mapping[str, Sequence[_PricedSession]],
    *,
    now: datetime | None = None,
) -> int:
    """Fill collector-missing indicator fields from stored daily prints.

    Provider-supplied values win: only ``None`` fields are filled. Quality
    scores are recomputed so eligibility gates see the enriched inputs. The
    last session print may be intraday (today); volume from a partial
    session compares against full-day averages conservatively.
    """
    computed: dict[str, dict[str, float | None]] = {}
    enriched = 0
    for market in markets:
        symbol = str(market.symbol).upper()
        if symbol not in computed:
            computed[symbol] = compute_daily_indicators(session_prints.get(symbol) or ())
        changed = False
        for field in _INDICATOR_FIELDS:
            value = computed[symbol].get(field)
            if value is not None and getattr(market, field) is None:
                setattr(market, field, float(value))
                changed = True
        if changed:
            market.quality_score = score_market_quality_fields(
                last=float(market.last),
                as_of=market.as_of,
                bid=market.bid,
                ask=market.ask,
                avg_volume_20d=market.avg_volume_20d,
                atr_14=market.atr_14,
                now=now,
            )
            enriched += 1
    return enriched
