"""Quant & Technical Strategist agent."""

from __future__ import annotations

from datetime import UTC, datetime

from app.agents.base import BaseAgent
from app.agents.briefs import quant_brief
from app.schemas.common import (
    AgentName,
    BreadthState,
    LiquidityState,
    MomentumState,
    PriceZone,
    Scenario,
    TraceMetadata,
    TrendState,
    VolatilityState,
)
from app.schemas.quant_strategist import (
    BarSnapshot,
    QuantStrategistInput,
    QuantStrategistOutput,
    SymbolQuantView,
)


def _session_closes(bar: BarSnapshot) -> list[float]:
    """Session closes, oldest first. Quotes never carry SMA, so this is the tape."""
    closes: list[float] = []
    for row in bar.session_history or []:
        raw = getattr(row, "close", None)
        if raw is None and isinstance(row, dict):
            raw = row.get("close")
        try:
            px = float(raw)
        except (TypeError, ValueError):
            continue
        if px > 0:
            closes.append(px)
    last = float(bar.last) if bar.last else 0.0
    if last > 0 and (not closes or abs(closes[-1] - last) / last > 1e-4):
        closes.append(last)
    return closes


def _sma(values: list[float], n: int) -> float | None:
    if n <= 0 or len(values) < n:
        return None
    window = values[-n:]
    return sum(window) / len(window)


def _rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) < n + 1:
        return None
    gains = 0.0
    losses = 0.0
    for prev, cur in zip(closes[-(n + 1) : -1], closes[-n:], strict=False):
        delta = cur - prev
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    if losses <= 0:
        return 100.0 if gains > 0 else 50.0
    rs = (gains / n) / (losses / n)
    return 100.0 - (100.0 / (1.0 + rs))


def swing_trend(closes: list[float]) -> TrendState:
    """Short/medium backdrop from session closes when SMA50/200 were never stored.

    A flat box stays sideways. A rising average with price still on it — not
    extended — is an uptrend the hold books can own. A break under that average
    is a downtrend.
    """
    if len(closes) < 8:
        return TrendState.SIDEWAYS
    last = closes[-1]
    fast_n = 8
    slow_n = 20 if len(closes) >= 20 else max(fast_n, len(closes) // 2)
    fast = _sma(closes, fast_n)
    slow = _sma(closes, slow_n)
    if fast is None or slow is None or slow <= 0 or fast <= 0:
        return TrendState.SIDEWAYS
    prior = closes[-slow_n:-fast_n] if len(closes) >= slow_n else closes[: len(closes) // 2]
    recent = closes[-fast_n:]
    if not prior or not recent:
        return TrendState.SIDEWAYS
    prior_avg = sum(prior) / len(prior)
    recent_avg = sum(recent) / len(recent)
    if prior_avg <= 0:
        return TrendState.SIDEWAYS
    drift = recent_avg / prior_avg - 1.0
    rising = drift >= 0.01 and fast >= slow * 0.995
    holding = last >= fast * 0.97
    not_extended = last <= fast * 1.06
    if rising and holding and not_extended:
        return TrendState.UP
    if last < fast * 0.98 and fast < slow:
        return TrendState.DOWN
    return TrendState.SIDEWAYS


def enrich_bar_indicators(bar: BarSnapshot) -> BarSnapshot:
    """Fill SMA/RSI from session closes when the quote left them empty."""
    closes = _session_closes(bar)
    updates: dict[str, float] = {}
    if bar.sma_20 is None:
        sma20 = _sma(closes, 20) or (_sma(closes, 8) if len(closes) >= 8 else None)
        if sma20 is not None:
            updates["sma_20"] = round(sma20, 4)
    if bar.sma_50 is None:
        sma50 = _sma(closes, 50)
        if sma50 is not None:
            updates["sma_50"] = round(sma50, 4)
    if bar.sma_200 is None:
        sma200 = _sma(closes, 200)
        if sma200 is not None:
            updates["sma_200"] = round(sma200, 4)
    if bar.rsi_14 is None:
        rsi = _rsi(closes)
        if rsi is not None:
            updates["rsi_14"] = round(rsi, 2)
    if not updates:
        return bar
    return bar.model_copy(update=updates)


def _trend(bar: BarSnapshot, horizon: str = "short") -> TrendState:
    hz = str(horizon or "short").lower()
    if hz == "scalp":
        if bar.gap_pct is not None and abs(bar.gap_pct) >= 4.0 and bar.open and bar.last:
            return TrendState.UP if bar.last >= bar.open else TrendState.DOWN
        if bar.sma_20 and bar.last:
            if bar.last > bar.sma_20:
                return TrendState.UP
            if bar.last < bar.sma_20:
                return TrendState.DOWN
        if bar.open and bar.last:
            if bar.last > bar.open:
                return TrendState.UP
            if bar.last < bar.open:
                return TrendState.DOWN
        return TrendState.SIDEWAYS
    if hz == "day":
        if bar.high and bar.low and bar.last:
            typical = (bar.high + bar.low + bar.last) / 3.0
            above = bar.last >= typical
            from_open = bar.open is None or bar.last >= bar.open
            if above and from_open:
                return TrendState.UP
            if (not above) and bar.open is not None and bar.last < bar.open:
                return TrendState.DOWN
        if bar.sma_20 and bar.last:
            if bar.last > bar.sma_20:
                return TrendState.UP
            if bar.last < bar.sma_20:
                return TrendState.DOWN
        return TrendState.SIDEWAYS
    if bar.sma_50 and bar.sma_200 and bar.last:
        if bar.last > bar.sma_50 > bar.sma_200:
            return TrendState.UP
        if bar.last < bar.sma_50 < bar.sma_200:
            return TrendState.DOWN
        return TrendState.SIDEWAYS
    return swing_trend(_session_closes(bar))


def _volume_accelerating(bar: BarSnapshot, *, mult: float = 1.15) -> bool:
    if bar.volume is None or bar.avg_volume_20d is None or bar.avg_volume_20d <= 0:
        return False
    return bar.volume >= mult * bar.avg_volume_20d


def _momentum(bar: BarSnapshot, horizon: str = "short") -> MomentumState:
    hz = str(horizon or "short").lower()
    if hz == "scalp":
        if bar.rsi_14 is not None and bar.rsi_14 >= 80:
            return MomentumState.EXHAUSTED
        if _volume_accelerating(bar) and (
            (bar.open is not None and bar.last > bar.open)
            or (bar.sma_20 is not None and bar.last > bar.sma_20)
        ):
            return MomentumState.ACCELERATING
        if bar.rsi_14 is not None and bar.rsi_14 <= 35:
            return MomentumState.DECELERATING
        return MomentumState.STEADY
    if hz == "day":
        if bar.rsi_14 is not None and bar.rsi_14 >= 80:
            return MomentumState.EXHAUSTED
        if bar.high and bar.low and bar.high > bar.low:
            loc = (bar.last - bar.low) / (bar.high - bar.low)
            if loc >= 0.55 and (bar.open is None or bar.last >= bar.open):
                return MomentumState.ACCELERATING
            if loc <= 0.35:
                return MomentumState.DECELERATING
        return MomentumState.STEADY
    if bar.rsi_14 is None:
        return MomentumState.STEADY
    if bar.rsi_14 >= 70:
        return MomentumState.EXHAUSTED
    if bar.rsi_14 >= 55:
        return MomentumState.ACCELERATING
    if bar.rsi_14 <= 30:
        return MomentumState.DECELERATING
    if bar.rsi_14 <= 45:
        return MomentumState.DECELERATING
    return MomentumState.STEADY


def _volatility(bar: BarSnapshot, vix: float | None) -> VolatilityState:
    if vix is not None:
        if vix >= 30:
            return VolatilityState.EXTREME
        if vix >= 20:
            return VolatilityState.ELEVATED
        if vix <= 14:
            return VolatilityState.LOW
    if bar.atr_14 and bar.last:
        atr_pct = bar.atr_14 / bar.last
        if atr_pct >= 0.03:
            return VolatilityState.ELEVATED
        if atr_pct <= 0.01:
            return VolatilityState.LOW
    return VolatilityState.NORMAL


def _liquidity(bar: BarSnapshot) -> LiquidityState:
    if bar.bid and bar.ask and bar.last:
        spread = (bar.ask - bar.bid) / bar.last * 10_000
        if spread > 25:
            return LiquidityState.STRESSED
        if spread > 15:
            return LiquidityState.TIGHT
    if bar.avg_volume_20d and bar.avg_volume_20d < 1_000_000:
        return LiquidityState.TIGHT
    return LiquidityState.NORMAL


def _probability(trend: TrendState, momentum: MomentumState) -> tuple[float, str]:
    score = 0.5
    basis = ["base=0.50"]
    if trend in {TrendState.UP, TrendState.STRONG_UP}:
        score += 0.12
        basis.append("trend_up=+0.12")
    elif trend in {TrendState.DOWN, TrendState.STRONG_DOWN}:
        score -= 0.05
        basis.append("trend_down=-0.05")
    if momentum == MomentumState.ACCELERATING:
        score += 0.1
        basis.append("mom_acc=+0.10")
    elif momentum in {MomentumState.DECELERATING, MomentumState.EXHAUSTED}:
        score -= 0.1
        basis.append("mom_weak=-0.10")
    score = max(0.05, min(0.95, round(score, 2)))
    return score, "rule: " + ", ".join(basis)


class QuantStrategistAgent(BaseAgent[QuantStrategistInput, QuantStrategistOutput]):
    name = AgentName.QUANT_STRATEGIST
    prompt_file = "system_v1.md"
    prompt_version = "2.7.0"

    def output_model(self) -> type[QuantStrategistOutput]:
        return QuantStrategistOutput

    def build_user_prompt(self, payload: QuantStrategistInput) -> str:
        return quant_brief(payload)

    def fallback_output(
        self, payload: QuantStrategistInput, *, reason: str
    ) -> QuantStrategistOutput:
        from app.services.market_hours import minutes_to_close as minutes_to_close_fn
        from app.universe.accumulation import detect_stealth_accumulation
        from app.universe.book_strategy import (
            adjust_probability,
            apply_timing_probability,
            horizon_for_symbol,
            playbook_for,
            structure_allows_entry,
        )
        from app.universe.horizons import policy_by_symbol, suggested_long_stop

        by_pol = policy_by_symbol(payload.watchlist)
        bars = payload.symbol_bars or payload.index_bars
        views: list[SymbolQuantView] = []
        minutes_to_close = payload.minutes_to_close
        if "minutes_to_close" not in payload.model_fields_set:
            minutes_to_close = minutes_to_close_fn(payload.as_of)
        for raw in bars:
            bar = enrich_bar_indicators(raw)
            horizon = horizon_for_symbol(bar.symbol, payload.watchlist)
            trend = _trend(bar, horizon)
            mom = _momentum(bar, horizon)
            vol = _volatility(bar, payload.vix)
            liq = _liquidity(bar)
            base_prob, basis = _probability(trend, mom)
            hit = detect_stealth_accumulation(bar.session_history, avg_volume=bar.avg_volume_20d)
            acc = horizon == "short" and hit.detected
            prob, book_notes = adjust_probability(
                base=base_prob,
                horizon=horizon,
                liquidity=liq,
                volatility=vol,
                rsi=bar.rsi_14,
                volume=bar.volume,
                avg_volume=bar.avg_volume_20d,
            )
            prob, book_notes, _timing = apply_timing_probability(
                prob,
                book_notes,
                trend=trend,
                momentum=mom,
                rsi=bar.rsi_14,
                last=bar.last,
                open_=bar.open,
                high=bar.high,
                low=bar.low,
                sma_20=bar.sma_20,
                accumulation=acc,
            )
            book = playbook_for(horizon)
            pol = by_pol.get(bar.symbol.upper())
            stop = suggested_long_stop(
                reference=float(bar.last),
                atr=float(bar.atr_14) if bar.atr_14 else None,
                policy=pol,
            )
            zone_pct = book.entry_zone_pct if book else 0.01
            target_pct = book.target_pct if book else 0.02
            _, why = structure_allows_entry(
                horizon=horizon,
                trend=trend,
                momentum=mom,
                liquidity=liq,
                volatility=vol,
                rsi=bar.rsi_14,
                volume=bar.volume,
                avg_volume=bar.avg_volume_20d,
                last=bar.last,
                open_=bar.open,
                high=bar.high,
                low=bar.low,
                sma_20=bar.sma_20,
                gap_pct=bar.gap_pct,
                minutes_to_close=minutes_to_close,
                accumulation=acc,
            )
            hard_no_zone = (
                why
                in {
                    "medium_book_ignored",
                    "vol_extreme",
                    "falling_knife",
                    "exhausted",
                    "short_oversold_bounce",
                    "too_close_to_flatten",
                    "sideways_stand_down",
                    "opening_gap_without_reclaim",
                }
                or why.startswith("liquidity_")
                or why.startswith("rsi_extreme")
            )
            entry_zone = None
            if book is not None and not hard_no_zone:
                entry_zone = PriceZone(
                    min=round(bar.last * (1 - zone_pct), 4),
                    max=round(bar.last * (1 + zone_pct), 4),
                )
            notes = ["python-indicators" if reason == "local_python_owns" else "fallback-rules"]
            if why == "selloff_recovery":
                _timing = why
                book_notes = [note for note in book_notes if not note.startswith("timing=")]
                book_notes.append(f"timing={why}")
            notes.extend(book_notes)
            notes.append(f"structure={why}")
            if acc:
                notes.append(f"stealth={hit.reason}")
            elif hit.reason not in {"insufficient_history"}:
                notes.append(f"stealth_no={hit.reason}")
            views.append(
                SymbolQuantView(
                    symbol=bar.symbol.upper(),
                    trend_state=trend,
                    momentum_state=mom,
                    volatility_state=vol,
                    liquidity_state=liq,
                    support=bar.low,
                    resistance=bar.high,
                    session_open=bar.open,
                    session_gap_pct=bar.gap_pct,
                    session_last=bar.last if bar.gap_pct is not None else None,
                    entry_zone=entry_zone,
                    stop_or_invalidation=stop,
                    upside_scenario=Scenario(
                        name="continuation",
                        description=(book.summary[:80] if book else "Trend holds above short MA"),
                        probability=prob,
                        target_price=round(bar.last * (1 + target_pct), 4),
                    ),
                    downside_scenario=Scenario(
                        name="invalidation",
                        description="Book stop / thesis break",
                        probability=round(1 - prob, 2),
                        target_price=round(bar.last * (1 - target_pct), 4),
                    ),
                    probability_estimate=prob,
                    probability_basis=basis + " | " + ",".join(book_notes),
                    notes=notes,
                    entry_timing=_timing,
                )
            )

        spy = next((b for b in payload.index_bars if b.symbol.upper() == "SPY"), None)
        market_trend = _trend(spy, "short") if spy else TrendState.SIDEWAYS
        market_mom = _momentum(spy, "short") if spy else MomentumState.STEADY
        market_vol = _volatility(spy, payload.vix) if spy else VolatilityState.NORMAL
        breadth = BreadthState.MIXED
        if payload.advance_decline is not None:
            if payload.advance_decline >= 1.5:
                breadth = BreadthState.STRONG
            elif payload.advance_decline >= 1.0:
                breadth = BreadthState.HEALTHY
            elif payload.advance_decline >= 0.7:
                breadth = BreadthState.MIXED
            else:
                breadth = BreadthState.WEAK

        quality = 0.8 if bars else 0.3
        python_only = reason == "local_python_owns"
        return QuantStrategistOutput(
            timestamp=datetime.now(UTC),
            market_trend_state=market_trend,
            market_momentum_state=market_mom,
            market_volatility_state=market_vol,
            market_breadth_state=breadth,
            market_liquidity_state=LiquidityState.NORMAL,
            symbol_views=views,
            data_quality_score=quality,
            conflicts=[],
            trace=TraceMetadata(
                agent_version=self.agent_version,
                prompt_version=self.prompt_version,
                model_name="python-rules" if python_only else "fallback-rules",
                source_data_timestamp=payload.as_of,
            ),
        )
