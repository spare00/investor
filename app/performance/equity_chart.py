"""Equity-curve window and display downsample. No I/O."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

EQUITY_CHART_PERIODS: dict[str, int | None] = {
    "1w": 7,
    "1m": 31,
    "3m": 92,
    "6m": 183,
    "ytd": None,
    "1y": 366,
    "all": None,
}


def chart_window(
    period: str,
    now: datetime,
    *,
    timezone_name: str = "Australia/Brisbane",
) -> tuple[datetime, datetime]:
    """Inclusive UTC window for a chart period key. Unknown keys raise ValueError."""
    key = str(period or "").strip().lower()
    if key not in EQUITY_CHART_PERIODS:
        raise ValueError(f"unknown_equity_period:{key}")
    end = now if now.tzinfo else now.replace(tzinfo=UTC)
    end = end.astimezone(UTC)
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:  # noqa: BLE001 — bad operator TZ falls back to UTC year bounds
        tz = UTC
    local_end = end.astimezone(tz)
    if key == "all":
        start_local = datetime(2000, 1, 1, tzinfo=tz)
    elif key == "ytd":
        start_local = datetime(local_end.year, 1, 1, tzinfo=tz)
    else:
        days = int(EQUITY_CHART_PERIODS[key] or 0)
        start_local = local_end - timedelta(days=days)
    return start_local.astimezone(UTC), end


CHART_BENCHMARKS: tuple[str, ...] = ("QQQ", "SPY", "IWM")


def _as_utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def prices_at_marks(
    equity: list[tuple[datetime, float]],
    prices: list[tuple[datetime, float]],
) -> list[float | None]:
    """Latest quote at or before each equity timestamp. Empty before the first quote."""
    if not equity:
        return []
    quotes = sorted(((_as_utc(t), float(px)) for t, px in prices), key=lambda row: row[0])
    quotes = [(t, px) for t, px in quotes if px]
    if not quotes:
        return [None] * len(equity)
    out: list[float | None] = []
    cursor = 0
    last: float | None = None
    for ts, _value in equity:
        moment = _as_utc(ts)
        while cursor < len(quotes) and quotes[cursor][0] <= moment:
            last = quotes[cursor][1]
            cursor += 1
        out.append(last)
    return out


def rebase_prices_to_equity(
    equity: list[tuple[datetime, float]],
    prices: list[tuple[datetime, float]],
) -> list[float | None]:
    """Grow the window's starting equity with a price series.

    The line shares the account's dollar axis. It is not the ETF quote.
    The base price is the quote in force at the first equity mark.
    """
    aligned = prices_at_marks(equity, prices)
    base = next((px for px in aligned if px), None)
    if base is None:
        return aligned
    start_equity = float(equity[0][1])
    return [None if px is None else start_equity * (px / base) for px in aligned]


def downsample_indices(count: int, *, max_points: int = 240) -> list[int]:
    """Stride indices into ``count`` rows, first and last always included.

    Mirrors ``downsample_equity``'s selection so sibling columns (FX rate,
    USD assets) stay row-aligned with the equity sample.
    """
    cap = max(2, int(max_points))
    if count <= cap:
        return list(range(count))
    step = (count - 1) / (cap - 1)
    out: list[int] = []
    last_idx = -1
    for i in range(cap):
        idx = int(round(i * step))
        if idx <= last_idx:
            continue
        if idx >= count:
            idx = count - 1
        out.append(idx)
        last_idx = idx
    if out[-1] != count - 1:
        out[-1] = count - 1
    return out


def restated_rates(rates: list[float | None]) -> list[float | None]:
    """AUD-restatement rates for USD series, smooth across missing evidence.

    Where dated broker FX exists the rate is used as-is; marks before the
    first dated evidence freeze at that first rate — the same convention the
    ex-FX NAV series uses, applied backward — so a restated ETF line runs the
    whole window instead of starting mid-chart. The frozen stretch has the
    same shape as the native trend (a constant factor), and the note on the
    chart says so. A window with no dated FX at all returns all ``None``
    (no restatement is possible without inventing a rate).
    """
    base = next((r for r in rates if r is not None and float(r) > 0), None)
    if base is None:
        return list(rates)
    return [float(r) if (r is not None and float(r) > 0) else base for r in rates]


def exfx_series(
    sampled: list[tuple[datetime, float]],
    usd_assets: list[float | None],
    rates: list[float | None],
) -> list[float | None]:
    """NAV with the USD leg restated at the window's first observed FX rate.

    ``exfx(t) = equity(t) − usd_assets(t) × (rate(t) − base_rate)``: the change
    in this series over the window is the account's move in constant currency,
    an endpoint diagnostic in the convention of the 2026-11/12 reviews. Marks
    missing either input stay ``None`` — pre-2026-10 snapshots carry no dated
    FX or currency-split evidence and are never guessed.
    """
    if not sampled:
        return []
    base_rate = next((r for r in rates if r is not None and r > 0), None)
    if base_rate is None:
        return [None] * len(sampled)
    out: list[float | None] = []
    for (_ts, equity), usd, rate in zip(sampled, usd_assets, rates, strict=False):
        if usd is None or rate is None or not (rate > 0):
            out.append(None)
            continue
        out.append(float(equity) - float(usd) * (float(rate) - float(base_rate)))
    return out


def downsample_equity(
    points: list[tuple[datetime, float]],
    *,
    max_points: int = 240,
) -> list[tuple[datetime, float]]:
    """Keep chronological samples, including the first and last marks."""
    clean = [(t, float(v)) for t, v in points]
    cap = max(2, int(max_points))
    if len(clean) <= cap:
        return clean
    step = (len(clean) - 1) / (cap - 1)
    out: list[tuple[datetime, float]] = []
    last_idx = -1
    for i in range(cap):
        idx = int(round(i * step))
        if idx <= last_idx:
            continue
        if idx >= len(clean):
            idx = len(clean) - 1
        out.append(clean[idx])
        last_idx = idx
    if out[-1][0] != clean[-1][0]:
        out[-1] = clean[-1]
    return out
