"""Per-horizon trading playbooks.

Stops, caps, and overnight policy already live on HorizonPolicy.
This module is the missing piece: Quant entry/exit *rules* and CIO action
choice so scalp / day / short are not one generic 2% continuation model.

Medium is a hold book: own a rising name that is not extended, for weeks.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from math import isfinite
from typing import Any

from app.core.costs import DEFAULT_ROUND_TRIP_COST_BPS
from app.schemas.common import (
    LiquidityState,
    MarketRegime,
    MomentumState,
    OrderType,
    PortfolioAction,
    SymbolAction,
    TimeHorizon,
    TrendState,
    VolatilityState,
)
from app.universe.horizons import UniverseHorizon, policy_for

ACTIVE_STRATEGY_HORIZONS: frozenset[str] = frozenset(
    {
        UniverseHorizon.SCALP.value,
        UniverseHorizon.DAY.value,
        UniverseHorizon.SHORT.value,
        UniverseHorizon.MEDIUM.value,
    }
)

# Used when agents get bars before watchlist context is attached.
# Index and tape rosters also live in allocation.assigned_horizon.
_DEFAULT_HORIZON: dict[str, str] = {
    "SPY": "medium",
    "QQQ": "medium",
    "DIA": "medium",
    "VAS": "medium",
    "NDQ": "medium",
    "IOZ": "medium",
    "NVDA": "scalp",
    "TSLA": "scalp",
    "IWM": "day",
    "META": "day",
    "AMZN": "day",
    "GOOGL": "day",
    "BHP": "short",
    "CBA": "short",
}


class BookExit(StrEnum):
    HOLD = "hold"
    REDUCE = "reduce"
    SELL = "sell"


@dataclass(frozen=True, slots=True)
class BookPlaybook:
    horizon: str
    label_ko: str
    summary: str
    min_probability: float
    entry_zone_pct: float
    target_pct: float
    # One slot of the 20% sleeve. Two names fill the book. Also the order cap.
    target_size_pct: float
    # Capital-at-risk target, % of equity. 0.5 lets one slot reach the 10% position cap
    # when the stop is about 5% or tighter.
    risk_budget_pct: float
    require_uptrend: bool
    allow_sideways_momentum: bool
    require_accelerating: bool
    require_volume_accel: bool
    volume_accel_mult: float
    require_short_ma: bool
    require_session_structure: bool
    prefer_rsi_min: float
    prefer_rsi_max: float
    rsi_hard_min: float | None
    rsi_hard_max: float | None
    reject_liquidity: frozenset[LiquidityState]
    sell_if_exhausted: bool
    sell_if_liquidity_stressed: bool
    sell_if_downtrend: bool
    reduce_if_exhausted: bool
    new_only_regimes: frozenset[MarketRegime]
    max_new_per_cycle: int
    cio_time_horizon: TimeHorizon


PLAYBOOKS: dict[str, BookPlaybook] = {
    "scalp": BookPlaybook(
        horizon="scalp",
        label_ko="초단타",
        summary=(
            "Same-day liquid single names, not the index sleeve. "
            "Buy dips in strength; skip a box, a chase, and a blow-off. "
            "Tight stop. Flatten the same day."
        ),
        min_probability=0.50,
        entry_zone_pct=0.0015,
        target_pct=0.008,
        target_size_pct=10.0,
        risk_budget_pct=0.50,
        require_uptrend=False,
        allow_sideways_momentum=True,
        require_accelerating=False,
        require_volume_accel=False,
        volume_accel_mult=1.15,
        require_short_ma=False,
        require_session_structure=False,
        prefer_rsi_min=52.0,
        prefer_rsi_max=68.0,
        rsi_hard_min=None,
        rsi_hard_max=85.0,
        reject_liquidity=frozenset({LiquidityState.STRESSED}),
        sell_if_exhausted=True,
        sell_if_liquidity_stressed=True,
        sell_if_downtrend=True,
        reduce_if_exhausted=False,
        new_only_regimes=frozenset(
            {MarketRegime.RISK_ON, MarketRegime.STRONG_RISK_ON, MarketRegime.NEUTRAL}
        ),
        max_new_per_cycle=3,
        cio_time_horizon=TimeHorizon.INTRADAY,
    ),
    "day": BookPlaybook(
        horizon="day",
        label_ko="단타",
        summary=(
            "Same session, not the index sleeve. Buy a pullback in an up day. "
            "Skip a sideways box. Flatten before the close. "
            "A hold of several days belongs on the short book."
        ),
        min_probability=0.50,
        entry_zone_pct=0.003,
        target_pct=0.015,
        target_size_pct=10.0,
        risk_budget_pct=0.50,
        require_uptrend=False,
        allow_sideways_momentum=True,
        require_accelerating=False,
        require_volume_accel=False,
        volume_accel_mult=1.0,
        require_short_ma=False,
        require_session_structure=False,
        prefer_rsi_min=45.0,
        prefer_rsi_max=70.0,
        rsi_hard_min=None,
        rsi_hard_max=85.0,
        reject_liquidity=frozenset({LiquidityState.STRESSED}),
        sell_if_exhausted=True,
        sell_if_liquidity_stressed=True,
        sell_if_downtrend=True,
        reduce_if_exhausted=False,
        new_only_regimes=frozenset(
            {MarketRegime.RISK_ON, MarketRegime.STRONG_RISK_ON, MarketRegime.NEUTRAL}
        ),
        max_new_per_cycle=3,
        cio_time_horizon=TimeHorizon.INTRADAY,
    ),
    "short": BookPlaybook(
        horizon="short",
        label_ko="단기",
        summary=(
            "Single names that can pay within days to about two weeks. "
            "Not the index sleeve. Buy a dip in an uptrend. "
            "Do not buy an oversold bounce in a downtrend. Hold overnight."
        ),
        min_probability=0.48,
        entry_zone_pct=0.008,
        target_pct=0.03,
        target_size_pct=10.0,
        risk_budget_pct=0.50,
        require_uptrend=False,
        allow_sideways_momentum=True,
        require_accelerating=False,
        require_volume_accel=False,
        volume_accel_mult=1.0,
        require_short_ma=False,
        require_session_structure=False,
        prefer_rsi_min=45.0,
        prefer_rsi_max=75.0,
        rsi_hard_min=None,
        rsi_hard_max=None,
        reject_liquidity=frozenset({LiquidityState.STRESSED}),
        sell_if_exhausted=False,
        sell_if_liquidity_stressed=False,
        sell_if_downtrend=True,
        reduce_if_exhausted=True,
        new_only_regimes=frozenset(
            {MarketRegime.RISK_ON, MarketRegime.STRONG_RISK_ON, MarketRegime.NEUTRAL}
        ),
        max_new_per_cycle=3,
        cio_time_horizon=TimeHorizon.SWING,
    ),
    "medium": BookPlaybook(
        horizon="medium",
        label_ko="중기",
        summary=(
            "Stable long-uptrend indexes (S&P 500, Nasdaq 100, ASX twins). "
            "Hold for weeks. Buy a rise that is not extended. "
            "Sell a trend break, not a quiet day."
        ),
        min_probability=0.52,
        entry_zone_pct=0.015,
        target_pct=0.06,
        target_size_pct=10.0,
        risk_budget_pct=0.50,
        require_uptrend=False,
        allow_sideways_momentum=False,
        require_accelerating=False,
        require_volume_accel=False,
        volume_accel_mult=1.0,
        require_short_ma=False,
        require_session_structure=False,
        prefer_rsi_min=40.0,
        prefer_rsi_max=70.0,
        rsi_hard_min=None,
        rsi_hard_max=None,
        reject_liquidity=frozenset({LiquidityState.STRESSED}),
        sell_if_exhausted=False,
        sell_if_liquidity_stressed=False,
        sell_if_downtrend=True,
        reduce_if_exhausted=True,
        new_only_regimes=frozenset(
            {MarketRegime.RISK_ON, MarketRegime.STRONG_RISK_ON, MarketRegime.NEUTRAL}
        ),
        max_new_per_cycle=2,
        cio_time_horizon=TimeHorizon.POSITION,
    ),
}


def is_active_strategy_horizon(horizon: str | None) -> bool:
    return str(horizon or "").strip().lower() in ACTIVE_STRATEGY_HORIZONS


def playbook_for(horizon: str | None) -> BookPlaybook | None:
    key = str(horizon or "").strip().lower()
    return PLAYBOOKS.get(key)


def filter_strategy_horizons(horizons: Iterable[str | None]) -> list[str]:
    """Drop unknown horizons so cadence follows a real book."""
    out: list[str] = []
    for raw in horizons:
        key = str(raw or "").strip().lower()
        if key in ACTIVE_STRATEGY_HORIZONS and key not in out:
            out.append(key)
    return out


def horizon_for_symbol(symbol: str, watchlist: list[dict] | None = None) -> str:
    sym = str(symbol or "").upper()
    for row in watchlist or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("symbol") or "").upper() != sym:
            continue
        hz = str(row.get("horizon") or "").strip().lower()
        if hz:
            return hz
    from app.universe.allocation import assigned_horizon

    forced = assigned_horizon(sym)
    if forced:
        return forced
    return _DEFAULT_HORIZON.get(sym, UniverseHorizon.SHORT.value)


def playbook_cards() -> list[dict[str, str]]:
    """Compact cards for LLM briefs — one strategy per book."""
    return [{"h": p.horizon, "ko": p.label_ko, "rule": p.summary} for p in PLAYBOOKS.values()]


def risk_mult_for_horizon(horizon: str | None, *, firm_risk_pct: float) -> float:
    """Map playbook capital-at-risk onto Settings.risk_per_trade_pct."""
    book = playbook_for(horizon)
    if firm_risk_pct <= 0:
        return 1.0
    if book is not None:
        return float(book.risk_budget_pct) / float(firm_risk_pct)
    try:
        return float(policy_for(horizon or "short").risk_per_trade_mult)
    except ValueError:
        return 1.0


def notional_pct_for_risk(
    *,
    horizon: str | None,
    entry: float,
    stop: float,
    max_position_pct: float,
) -> float:
    """Invert stop distance into a notional weight, then apply book/firm caps."""
    book = playbook_for(horizon)
    budget = float(book.risk_budget_pct) if book else 0.15
    cap = float(max_position_pct)
    if book is not None:
        cap = min(cap, float(book.target_size_pct))
    if entry <= 0:
        return cap
    stop_frac = abs(float(entry) - float(stop)) / float(entry)
    if stop_frac <= 1e-9:
        return cap
    raw = (budget / 100.0) / stop_frac * 100.0
    return round(min(cap, max(0.0, raw)), 2)


def adjust_probability(
    *,
    base: float,
    horizon: str,
    liquidity: LiquidityState,
    volatility: VolatilityState,
    rsi: float | None = None,
    volume: float | None = None,
    avg_volume: float | None = None,
) -> tuple[float, list[str]]:
    score = float(base)
    notes = [f"book={horizon}"]
    book = playbook_for(horizon)
    if book is None:
        score = min(score, 0.35)
        notes.append("medium_ignored=-cap")
        return max(0.05, min(0.95, round(score, 2))), notes
    if liquidity in book.reject_liquidity:
        score -= 0.15
        notes.append("liq_reject=-0.15")
    if volatility == VolatilityState.EXTREME:
        score -= 0.15
        notes.append("vol_extreme=-0.15")
    elif volatility == VolatilityState.ELEVATED and horizon == "scalp":
        score -= 0.08
        notes.append("vol_elev_scalp=-0.08")
    if rsi is not None:
        if rsi > book.prefer_rsi_max:
            score -= 0.05
            notes.append("rsi_hot=-0.05")
        # rsi_cool is a dip, not a fail — timing_adjust handles the bonus.
    if (
        book.require_volume_accel
        and volume is not None
        and avg_volume is not None
        and avg_volume > 0
        and volume >= book.volume_accel_mult * avg_volume
    ):
        score += 0.05
        notes.append("vol_accel=+0.05")
    return max(0.05, min(0.95, round(score, 2))), notes


def _range_loc(last: float | None, high: float | None, low: float | None) -> float | None:
    try:
        last_f, high_f, low_f = float(last), float(high), float(low)
    except (TypeError, ValueError):
        return None
    if high_f <= low_f:
        return None
    return (last_f - low_f) / (high_f - low_f)


def confirmed_selloff_recovery(
    *,
    last: float | None,
    open_: float | None,
    high: float | None,
    low: float | None,
    gap_pct: float | None,
    minutes_to_close: float | None,
) -> bool:
    """Look for a late reclaim after a material drawdown from the prior close."""
    if minutes_to_close is None or not 30 < minutes_to_close <= 90:
        return False
    if last is None or open_ is None or high is None or low is None or gap_pct is None:
        return False
    if not all(isfinite(value) for value in (last, open_, high, low, gap_pct)):
        return False
    if not 0 < low < open_ <= last <= high or gap_pct <= -100:
        return False
    previous_close = open_ / (1 + gap_pct / 100)
    return (
        low <= 0.96 * previous_close
        and last <= 0.985 * previous_close
        and last >= 1.015 * low
        and last >= low + 0.60 * (high - low)
    )


def classify_timing(
    *,
    trend: TrendState,
    momentum: MomentumState,
    rsi: float | None,
    last: float | None = None,
    open_: float | None = None,
    high: float | None = None,
    low: float | None = None,
    sma_20: float | None = None,
    accumulation: bool = False,
) -> str:
    """dip_buy | continuation | chase | bounce | falling_knife | blowoff | accumulation."""
    if accumulation:
        return "accumulation"
    up = trend in {TrendState.UP, TrendState.STRONG_UP}
    down = trend in {TrendState.DOWN, TrendState.STRONG_DOWN}
    loc = _range_loc(last, high, low)
    oversold = rsi is not None and rsi <= 40.0
    extended = rsi is not None and rsi >= 72.0
    near_low = loc is not None and loc <= 0.35
    near_high = loc is not None and loc >= 0.85
    at_ma = False
    if sma_20 is not None and last is not None:
        try:
            ma = float(sma_20)
            px = float(last)
            at_ma = abs(px - ma) / max(abs(ma), 1e-9) <= 0.008
        except (TypeError, ValueError):
            at_ma = False
    reclaim = False
    if last is not None:
        try:
            px = float(last)
            if sma_20 is not None and px >= float(sma_20):
                reclaim = True
            if open_ is not None and px >= float(open_) and near_low:
                reclaim = True
        except (TypeError, ValueError):
            reclaim = False

    if momentum == MomentumState.EXHAUSTED and (rsi is None or rsi >= 70.0):
        return "blowoff"
    if down:
        if oversold or near_low or reclaim:
            return "bounce"
        return "falling_knife"
    if near_low or oversold or (at_ma and rsi is not None and rsi <= 52.0):
        return "dip_buy"
    if extended or (near_high and rsi is not None and rsi >= 68.0):
        return "chase"
    if up:
        return "continuation"
    return "continuation"


def apply_timing_probability(
    score: float,
    notes: list[str],
    *,
    trend: TrendState,
    momentum: MomentumState,
    rsi: float | None,
    last: float | None = None,
    open_: float | None = None,
    high: float | None = None,
    low: float | None = None,
    sma_20: float | None = None,
    accumulation: bool = False,
) -> tuple[float, list[str], str]:
    label = classify_timing(
        trend=trend,
        momentum=momentum,
        rsi=rsi,
        last=last,
        open_=open_,
        high=high,
        low=low,
        sma_20=sma_20,
        accumulation=accumulation,
    )
    notes = list(notes) + [f"timing={label}"]
    delta = {
        "dip_buy": 0.10,
        "bounce": 0.18,
        "continuation": 0.04,
        "chase": -0.04,
        "falling_knife": -0.20,
        "blowoff": -0.20,
        "accumulation": 0.10,
    }.get(label, 0.0)
    if delta:
        notes.append(f"{label}={delta:+.2f}")
    score = max(0.05, min(0.95, round(float(score) + delta, 2)))
    return score, notes, label


def tape_from_view(view: Any) -> dict[str, float | None]:
    """Best-effort last/high/low from a Quant view so CIO can time entries."""
    last = None
    zone = view.get("entry_zone") if isinstance(view, dict) else getattr(view, "entry_zone", None)
    if isinstance(zone, dict):
        try:
            last = (float(zone["min"]) + float(zone["max"])) / 2.0
        except (KeyError, TypeError, ValueError):
            last = None
    elif zone is not None:
        try:
            last = (float(zone.min) + float(zone.max)) / 2.0
        except (TypeError, ValueError, AttributeError):
            last = None

    def value(key: str) -> float | None:
        raw = view.get(key) if isinstance(view, dict) else getattr(view, key, None)
        try:
            return float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    return {
        "last": value("session_last") or last,
        "high": value("resistance"),
        "low": value("support"),
        "open_": value("session_open"),
        "gap_pct": value("session_gap_pct"),
    }


def structure_allows_entry(
    *,
    horizon: str,
    trend: TrendState,
    momentum: MomentumState,
    liquidity: LiquidityState,
    volatility: VolatilityState,
    rsi: float | None,
    volume: float | None = None,
    avg_volume: float | None = None,
    last: float | None = None,
    open_: float | None = None,
    high: float | None = None,
    low: float | None = None,
    sma_20: float | None = None,
    gap_pct: float | None = None,
    minutes_to_close: float | None = None,
    accumulation: bool = False,
) -> tuple[bool, str]:
    book = playbook_for(horizon)
    if book is None:
        return False, "medium_book_ignored"
    if liquidity in book.reject_liquidity:
        return False, f"liquidity_{liquidity.value}"
    if volatility == VolatilityState.EXTREME:
        return False, "vol_extreme"
    if horizon == "scalp" and minutes_to_close is not None:
        try:
            mtc = float(minutes_to_close)
        except (TypeError, ValueError):
            mtc = None
        if mtc is not None and 0 <= mtc < 45:
            return False, "too_close_to_flatten"
    if rsi is not None:
        if book.rsi_hard_max is not None and rsi > book.rsi_hard_max:
            return False, f"rsi_extreme_{rsi:.0f}"
        if book.rsi_hard_min is not None and rsi < book.rsi_hard_min:
            return False, f"rsi_extreme_{rsi:.0f}"
    if horizon == "short" and confirmed_selloff_recovery(
        last=last,
        open_=open_,
        high=high,
        low=low,
        gap_pct=gap_pct,
        minutes_to_close=minutes_to_close,
    ):
        return True, "selloff_recovery"
    if horizon in {"scalp", "day"} and gap_pct is not None and abs(gap_pct) >= 4.0:
        if (
            last is None
            or open_ is None
            or high is None
            or low is None
            or not 0 < low <= open_ * 0.99 <= open_ <= last <= min(high, open_ * 1.025)
            or last < low + 0.60 * (high - low)
        ):
            return False, "opening_gap_without_reclaim"
    if accumulation and horizon == "short":
        # Multi-day same-price follow. Single-bar bounce/knife/chase labels do not veto.
        return True, "ok"
    if horizon in {"scalp", "day"} and trend == TrendState.SIDEWAYS:
        return False, "sideways_stand_down"
    up = trend in {TrendState.UP, TrendState.STRONG_UP}
    timing = classify_timing(
        trend=trend,
        momentum=momentum,
        rsi=rsi,
        last=last,
        open_=open_,
        high=high,
        low=low,
        sma_20=sma_20,
        accumulation=accumulation,
    )
    if timing == "falling_knife":
        return False, "falling_knife"
    if timing == "blowoff":
        return False, "exhausted"
    if horizon == "short" and timing == "bounce":
        return False, "short_oversold_bounce"
    if book.require_uptrend and not up and timing != "bounce":
        if not (
            book.allow_sideways_momentum
            and trend == TrendState.SIDEWAYS
            and momentum == MomentumState.ACCELERATING
        ):
            return False, f"trend_{trend.value}"
    if book.require_accelerating and momentum != MomentumState.ACCELERATING:
        return False, f"mom_{momentum.value}"
    if (
        momentum == MomentumState.EXHAUSTED
        and book.sell_if_exhausted
        and timing not in {"bounce", "dip_buy"}
    ):
        return False, "exhausted"
    if (
        book.require_volume_accel
        and volume is not None
        and avg_volume is not None
        and avg_volume > 0
        and volume < book.volume_accel_mult * avg_volume
    ):
        return False, "volume_flat"
    if book.require_short_ma and sma_20 is not None and last is not None and last <= sma_20:
        return False, "below_sma20"
    if book.require_session_structure and last is not None:
        if open_ is not None and last < open_:
            return False, "below_open"
        if high is not None and low is not None and high > low:
            typical = (float(high) + float(low) + float(last)) / 3.0
            if last < typical:
                return False, "below_session_vwap"
    return True, "ok"


def required_probability(horizon: str, *, cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS) -> float:
    """Lowest win rate at which the book's own target and stop are worth taking.

    Every book pairs a target no wider than its stop — scalp risks 1.0% to make
    0.8%, day and short risk exactly what they aim for — so the payoff ratio is
    at best 1:1 and the gross breakeven is 50%. Costs push it higher still, yet
    ``min_probability`` admitted trades at 0.48–0.50. Each book was therefore
    losing money at its own stated edge, before any execution slippage.

    Derived rather than hardcoded so the gate follows the playbook: retune
    ``target_pct`` or the horizon's stop and the required win rate moves with it.
    """
    book = playbook_for(horizon)
    if book is None:
        return 1.0
    policy = _policy_or_none(horizon)
    stop_pct = float(policy.stop_pct_fallback) if policy is not None else float(book.target_pct)
    cost = max(0.0, float(cost_bps)) / 10_000.0
    win = float(book.target_pct) - cost
    loss = stop_pct + cost
    if win <= 0 or loss <= 0:
        return 1.0
    # p·win = (1-p)·loss  →  p = loss / (win + loss)
    return round(loss / (win + loss), 4)


def entry_probability_floor(horizon: str) -> float:
    """The book's configured floor, never below what the payoff ratio demands."""
    book = playbook_for(horizon)
    if book is None:
        return 1.0
    return max(float(book.min_probability), required_probability(horizon))


def should_propose_entry(
    *,
    horizon: str,
    probability: float,
    trend: TrendState,
    momentum: MomentumState,
    liquidity: LiquidityState,
    volatility: VolatilityState,
    rsi: float | None,
    regime: str | MarketRegime | None = None,
    volume: float | None = None,
    avg_volume: float | None = None,
    last: float | None = None,
    open_: float | None = None,
    high: float | None = None,
    low: float | None = None,
    sma_20: float | None = None,
    gap_pct: float | None = None,
    minutes_to_close: float | None = None,
    accumulation: bool = False,
) -> bool:
    book = playbook_for(horizon)
    if book is None:
        return False
    if probability < entry_probability_floor(horizon):
        return False
    ok, _ = structure_allows_entry(
        horizon=horizon,
        trend=trend,
        momentum=momentum,
        liquidity=liquidity,
        volatility=volatility,
        rsi=rsi,
        volume=volume,
        avg_volume=avg_volume,
        last=last,
        open_=open_,
        high=high,
        low=low,
        sma_20=sma_20,
        gap_pct=gap_pct,
        minutes_to_close=minutes_to_close,
        accumulation=accumulation,
    )
    if not ok:
        return False
    if regime is not None:
        try:
            reg = regime if isinstance(regime, MarketRegime) else MarketRegime(str(regime))
        except ValueError:
            reg = None
        if reg is not None and reg not in book.new_only_regimes:
            return False
    return True


def playbook_take_profit(
    *, entry: float, horizon: str | None, long_side: bool = True
) -> float | None:
    """Absolute take-profit from the book's target_pct, on the profitable side."""
    book = playbook_for(horizon)
    if book is None or entry <= 0:
        return None
    target = float(book.target_pct) if long_side else -float(book.target_pct)
    return round(float(entry) * (1.0 + target), 4)


def lock_level(
    *,
    entry: float,
    take_profit: float | None,
    horizon: str | None = None,
    long_side: bool = True,
) -> float | None:
    """Price that must print before the trade is not allowed to close as a loss.

    Halfway from entry to target, in whichever direction the position profits.
    A short's target sits below entry, so requiring ``tp > entry`` used to
    return None for the whole short book and the giveback rule never armed.
    """
    if entry <= 0:
        return None
    tp = take_profit
    if tp is None:
        tp = playbook_take_profit(entry=entry, horizon=horizon, long_side=long_side)
    if tp is None:
        return None
    if (float(tp) - float(entry) > 0) is not long_side:
        return None
    return round(float(entry) + 0.5 * (float(tp) - float(entry)), 4)


def _is_hope_trade(
    horizon: str,
    *,
    last: float | None,
    entry: float | None,
    held_seconds: float | None,
) -> bool:
    """Underwater far enough, and long enough, to call it a failed thesis.

    Bare ``last < entry`` made this an effective ~0.2% stop that fired on the
    spread — tighter than every designed stop in the book, and it closed trades
    before the setup had a chance to resolve. Two conditions now gate it:
    the loss must clear the book's own noise floor, and the position must have
    survived one full re-evaluation cycle. Before that, "waiting for a reversal"
    is not a fair description of a trade that has not happened yet.
    """
    if last is None or entry is None or float(entry) <= 0:
        return False
    drawdown = (float(entry) - float(last)) / float(entry)
    if drawdown <= hope_trade_floor(horizon):
        return False
    if held_seconds is not None and held_seconds < min_hold_seconds(horizon):
        return False
    return True


def _policy_or_none(horizon: str) -> Any:
    try:
        return policy_for(horizon)
    except (KeyError, ValueError):
        return None


def min_hold_seconds(horizon: str) -> float:
    """One re-evaluation cycle — the book has to look twice before it gives up."""
    policy = _policy_or_none(horizon)
    return float(policy.reeval_seconds) if policy is not None else 300.0


def hope_trade_floor(horizon: str) -> float:
    """Adverse move, as a fraction of entry, below which a loss is just noise.

    The book's own ``min_stop_pct`` is the width it has already declared it will
    not react inside of, so anything tighter cannot be a thesis break.
    """
    policy = _policy_or_none(horizon)
    return float(policy.min_stop_pct) if policy is not None else 0.005


def exit_action(
    *,
    horizon: str,
    trend: TrendState,
    momentum: MomentumState,
    liquidity: LiquidityState,
    last: float | None = None,
    entry: float | None = None,
    held_seconds: float | None = None,
    reversal_confirmed: bool = False,
) -> BookExit:
    book = playbook_for(horizon)
    if book is None:
        return BookExit.HOLD
    up = trend in {TrendState.UP, TrendState.STRONG_UP}
    down = trend in {TrendState.DOWN, TrendState.STRONG_DOWN}
    if book.sell_if_downtrend and down and not (horizon == "short" and reversal_confirmed):
        # A downtrend "deceleration" is hope of a bounce, not a dip. Dump it.
        return BookExit.SELL
    if _is_hope_trade(horizon, last=last, entry=entry, held_seconds=held_seconds) and not up:
        # Sideways loser waiting for a reversal is the same hope trade.
        return BookExit.SELL
    if book.sell_if_liquidity_stressed and liquidity == LiquidityState.STRESSED:
        return BookExit.SELL
    if book.sell_if_exhausted and momentum == MomentumState.EXHAUSTED:
        return BookExit.SELL
    if book.reduce_if_exhausted and momentum == MomentumState.EXHAUSTED:
        return BookExit.REDUCE
    return BookExit.HOLD


def symbol_action_for_exit(decision: BookExit) -> SymbolAction:
    if decision == BookExit.SELL:
        return SymbolAction.SELL
    if decision == BookExit.REDUCE:
        return SymbolAction.REDUCE
    return SymbolAction.HOLD


def portfolio_action_from_symbol_actions(
    actions: Iterable[Any],
) -> PortfolioAction:
    def _kind(item: Any) -> Any:
        if isinstance(item, dict):
            return item.get("action", item)
        return getattr(item, "action", item)

    kinds = {_kind(a) for a in actions}
    values = {(k.value if hasattr(k, "value") else str(k)) for k in kinds}
    if values & {"BUY", "STRONG_BUY", "SCALE_IN", "ADD"}:
        return PortfolioAction.SCALE_IN
    if values & {"SELL", "PARTIAL_SELL"}:
        return PortfolioAction.REDUCE
    if "REDUCE" in values:
        return PortfolioAction.REDUCE
    if values:
        return PortfolioAction.HOLD
    return PortfolioAction.NO_TRADE


def align_cio_playbook_exits(
    decision: Any,
    quant: Any,
    watchlist: list[dict] | None,
    *,
    held_symbols: Iterable[str] | None = None,
) -> Any:
    """Rewrite LLM exits that violate the book (e.g. REDUCE a quiet short)."""
    if decision is None:
        return decision
    held = {str(s).upper() for s in (held_symbols or []) if s}
    views = {
        str(v.symbol).upper(): v
        for v in (getattr(quant, "symbol_views", None) or [])
        if getattr(v, "symbol", None)
    }
    updated = []
    changed = False
    for plan in decision.symbol_actions:
        action = plan.action
        if action not in {SymbolAction.SELL, SymbolAction.PARTIAL_SELL, SymbolAction.REDUCE}:
            updated.append(plan)
            continue
        sym = str(plan.symbol or "").upper()
        if held and sym not in held:
            updated.append(plan)
            continue
        hz = horizon_for_symbol(sym, watchlist)
        view = views.get(sym)
        if view is None:
            if hz == "short" and action in {SymbolAction.REDUCE, SymbolAction.PARTIAL_SELL}:
                changed = True
                updated.append(
                    plan.model_copy(
                        update={
                            "action": SymbolAction.HOLD,
                            "thesis": f"{hz}: hold — no tape to break swing",
                        }
                    )
                )
                continue
            if hz in {"scalp", "day"} and action in {
                SymbolAction.REDUCE,
                SymbolAction.PARTIAL_SELL,
            }:
                changed = True
                updated.append(
                    plan.model_copy(
                        update={
                            "action": SymbolAction.SELL,
                            "thesis": f"{hz}: flatten leftover",
                        }
                    )
                )
                continue
            updated.append(plan)
            continue
        allowed = exit_action(
            horizon=hz,
            trend=view.trend_state,
            momentum=view.momentum_state,
            liquidity=view.liquidity_state,
        )
        want = symbol_action_for_exit(allowed)
        if (
            want == SymbolAction.HOLD
            and action in {SymbolAction.REDUCE, SymbolAction.PARTIAL_SELL}
            and hz == "short"
        ):
            # Noise trim on a quiet swing. Honor SELL — taking profit / cutting hope.
            changed = True
            updated.append(
                plan.model_copy(
                    update={
                        "action": SymbolAction.HOLD,
                        "thesis": f"{hz}: {allowed.value} — keep swing",
                    }
                )
            )
            continue
        if want == SymbolAction.REDUCE and action == SymbolAction.SELL:
            changed = True
            updated.append(plan.model_copy(update={"action": SymbolAction.REDUCE}))
            continue
        if (
            want == SymbolAction.SELL
            and action in {SymbolAction.REDUCE, SymbolAction.PARTIAL_SELL}
            and hz in {"scalp", "day"}
        ):
            changed = True
            updated.append(plan.model_copy(update={"action": SymbolAction.SELL}))
            continue
        updated.append(plan)
    if not changed:
        return decision
    portfolio = portfolio_action_from_symbol_actions(updated)
    return decision.model_copy(update={"symbol_actions": updated, "portfolio_action": portfolio})


def _position_entry_last(pos: Any) -> tuple[float | None, float | None]:
    qty = abs(float(getattr(pos, "quantity", 0) or 0))
    if qty < 1e-9:
        return None, None
    cost = getattr(pos, "cost_basis", None)
    mv = getattr(pos, "market_value", None)
    entry = (float(cost) / qty) if cost else None
    last = (float(mv) / qty) if mv else None
    return entry, last


def position_age_seconds(pos: Any, *, now: datetime | None = None) -> float | None:
    """Age of the position, or None when it is unknown.

    Unknown must not read as brand new: a position with no ``opened_at`` would
    otherwise become permanently exempt from the thesis-break exit.
    """
    opened = getattr(pos, "opened_at", None)
    if not isinstance(opened, datetime):
        return None
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=UTC)
    return max(0.0, ((now or datetime.now(UTC)) - opened).total_seconds())


def ensure_playbook_exits(
    decision: Any,
    quant: Any,
    watchlist: list[dict] | None,
    *,
    positions: Iterable[Any] | None = None,
    minutes_to_close: float | None = None,
) -> Any:
    """Insert SELL when the book says dump — CIO HOLD cannot wait for a bounce."""
    if decision is None:
        return decision
    from app.schemas.cio import SymbolActionPlan
    from app.schemas.common import OrderType

    views = {
        str(v.symbol).upper(): v
        for v in (getattr(quant, "symbol_views", None) or [])
        if getattr(v, "symbol", None)
    }
    existing = {
        str(p.symbol).upper(): p
        for p in (getattr(decision, "symbol_actions", None) or [])
        if getattr(p, "symbol", None)
    }
    updated = list(getattr(decision, "symbol_actions", None) or [])
    changed = False
    for pos in positions or []:
        if abs(float(getattr(pos, "quantity", 0) or 0)) < 1e-9:
            continue
        sym = str(pos.symbol or "").upper()
        view = views.get(sym)
        if view is None:
            continue
        hz = horizon_for_symbol(sym, watchlist)
        entry, last = _position_entry_last(pos)
        allowed = exit_action(
            horizon=hz,
            trend=view.trend_state,
            momentum=view.momentum_state,
            liquidity=view.liquidity_state,
            last=last,
            entry=entry,
            held_seconds=position_age_seconds(pos),
            reversal_confirmed=hz == "short"
            and confirmed_selloff_recovery(
                **tape_from_view(view), minutes_to_close=minutes_to_close
            ),
        )
        want = symbol_action_for_exit(allowed)
        if want not in {SymbolAction.SELL, SymbolAction.REDUCE}:
            continue
        cur = existing.get(sym)
        if cur is not None and cur.action in {
            SymbolAction.SELL,
            SymbolAction.PARTIAL_SELL,
            SymbolAction.REDUCE,
        }:
            continue
        plan = SymbolActionPlan(
            symbol=sym,
            action=want,
            confidence=70,
            target_position_pct=0.0
            if want == SymbolAction.SELL
            else abs(float(pos.weight_pct or 0)) * 0.5,
            order_type=OrderType.MARKET,
            thesis=f"{hz}: {allowed.value} — do not wait for a reversal",
            invalidation="n/a",
            time_horizon=policy_time_horizon(hz),
        )
        if cur is None:
            updated.append(plan)
        else:
            updated = [plan if str(p.symbol).upper() == sym else p for p in updated]
        existing[sym] = plan
        changed = True
    if not changed:
        return decision
    return decision.model_copy(
        update={
            "symbol_actions": updated,
            "portfolio_action": portfolio_action_from_symbol_actions(updated),
        }
    )


_ENTRY_ACTIONS = {
    SymbolAction.STRONG_BUY,
    SymbolAction.BUY,
    SymbolAction.SCALE_IN,
}


def drop_blocked_entries(
    decision: Any,
    quant: Any,
    watchlist: list[dict] | None,
    *,
    regime: str | MarketRegime | None = None,
    minutes_to_close: float | None = None,
    outcome_pnls: dict[str, list[float]] | None = None,
) -> Any:
    """Drop entries the playbook or the symbol's own closes would not take."""
    if decision is None:
        return decision
    views = {
        str(v.symbol).upper(): v
        for v in (getattr(quant, "symbol_views", None) or [])
        if getattr(v, "symbol", None)
    }
    updated = []
    dropped_sideways = False
    dropped_record = False
    changed = False
    from app.universe.accumulation import view_has_accumulation
    from app.universe.outcome_gate import entry_block_reason

    ledger = outcome_pnls or {}
    for plan in decision.symbol_actions:
        action = plan.action
        if action not in _ENTRY_ACTIONS:
            updated.append(plan)
            continue
        sym = str(plan.symbol or "").upper()
        if entry_block_reason(ledger.get(sym)):
            changed = True
            dropped_record = True
            continue
        hz = horizon_for_symbol(sym, watchlist)
        view = views.get(sym)
        if view is None:
            if hz in {"scalp", "day"}:
                changed = True
                continue
            if getattr(plan, "stop_loss", None) is None:
                changed = True
                continue
            updated.append(plan)
            continue
        tape = tape_from_view(view)
        if not should_propose_entry(
            horizon=hz,
            probability=float(getattr(view, "probability_estimate", 0) or 0),
            trend=view.trend_state,
            momentum=view.momentum_state,
            liquidity=view.liquidity_state,
            volatility=view.volatility_state,
            rsi=None,
            regime=regime,
            minutes_to_close=minutes_to_close,
            accumulation=view_has_accumulation(view),
            **tape,
        ):
            changed = True
            if hz in {"scalp", "day"} and view.trend_state == TrendState.SIDEWAYS:
                dropped_sideways = True
            continue
        stop = getattr(plan, "stop_loss", None)
        if stop is None:
            stop = getattr(view, "stop_or_invalidation", None)
        if stop is None:
            changed = True
            continue
        gap = tape["gap_pct"]
        tactical = (
            hz == "short" and confirmed_selloff_recovery(**tape, minutes_to_close=minutes_to_close)
        ) or (hz in {"scalp", "day"} and gap is not None and abs(gap) >= 4.0)
        if tactical:
            if view.entry_zone is None or tape["last"] is None or stop >= tape["last"]:
                changed = True
                continue
            plan = plan.model_copy(
                update={
                    "target_position_pct": min(plan.target_position_pct, 2.0),
                    "order_type": OrderType.LIMIT,
                    "entry_zone": view.entry_zone,
                    "stop_loss": stop,
                    "entry_timing": "selloff_recovery" if hz == "short" else "opening_gap_reclaim",
                }
            )
            changed = True
        updated.append(plan)
    if not changed:
        return decision
    portfolio = portfolio_action_from_symbol_actions(updated)
    reason = getattr(decision, "reason_not_to_trade", None)
    if dropped_record and portfolio in {
        PortfolioAction.NO_TRADE,
        PortfolioAction.HOLD,
        PortfolioAction.STAY_CASH,
    }:
        reason = "closed_trade_block"
    elif dropped_sideways and portfolio in {
        PortfolioAction.NO_TRADE,
        PortfolioAction.HOLD,
        PortfolioAction.STAY_CASH,
    }:
        reason = "sideways_stand_down"
    return decision.model_copy(
        update={
            "symbol_actions": updated,
            "portfolio_action": portfolio,
            "reason_not_to_trade": reason,
        }
    )


def policy_time_horizon(horizon: str | None) -> TimeHorizon:
    book = playbook_for(horizon)
    if book is not None:
        return book.cio_time_horizon
    try:
        return policy_for(horizon or "short").cio_time_horizon
    except ValueError:
        return TimeHorizon.INTRADAY
