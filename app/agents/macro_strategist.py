"""Macro & Policy Strategist agent."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from math import isfinite

from app.agents.base import BaseAgent
from app.agents.briefs import macro_brief
from app.schemas.common import AgentName, MarketRegime, TraceMetadata
from app.schemas.macro_strategist import MacroStrategistInput, MacroStrategistOutput
from app.schemas.quant_strategist import BarSnapshot


def benchmark_session_regime(
    moves_pct: dict[str, float], *, benchmarks: tuple[str, ...]
) -> MarketRegime:
    moves = [moves_pct.get(symbol) for symbol in benchmarks]
    if not moves or any(move is None or not isfinite(move) for move in moves):
        return MarketRegime.NEUTRAL
    if all(move is not None and move >= 1.5 for move in moves):
        return MarketRegime.RISK_ON
    if all(move is not None and move <= -1.5 for move in moves):
        return MarketRegime.RISK_OFF
    return MarketRegime.NEUTRAL


def measured_tape_regime(
    *,
    moves_pct: dict[str, float],
    benchmarks: tuple[str, ...],
    index_bars: Sequence[BarSnapshot] = (),
) -> tuple[MarketRegime, list[str]]:
    """Deterministic regime from same-session benchmark moves plus multi-day tape.

    Session moves alone need every benchmark at ±1.5% in one session to leave
    NEUTRAL — a rare print — so a sustained multi-day drift kept the regime
    pinned (602/602 NEUTRAL verdicts in the 2026-12 review window). The
    multi-day component reads the daily-bar indicators the enriched index bars
    now carry (sma_20 position, rsi_14, atr_14/last). Every input is measured,
    missing inputs keep the session-only verdict, and no LLM is involved:
    facts describe what moved the score and travel with the output.
    """
    facts: list[str] = []
    score = 0

    session_regime = benchmark_session_regime(moves_pct, benchmarks=benchmarks)
    if session_regime == MarketRegime.RISK_ON:
        score += 2
        facts.append("session: benchmarks all >= +1.5%")
    elif session_regime == MarketRegime.RISK_OFF:
        score -= 2
        facts.append("session: benchmarks all <= -1.5%")

    with_sma = [bar for bar in index_bars if bar.sma_20 is not None]
    if with_sma:
        above = sum(
            1 for bar in with_sma if (sma := bar.sma_20) is not None and bar.last >= sma
        )
        share = above / len(with_sma)
        facts.append(f"trend: {above}/{len(with_sma)} index bars above sma20")
        if share >= 0.75:
            score += 1
        elif share <= 0.25:
            score -= 1

    benchmark_bars = [bar for bar in index_bars if bar.symbol in benchmarks]
    rsi_values = sorted(
        bar.rsi_14 for bar in benchmark_bars if bar.rsi_14 is not None
    )
    if rsi_values:
        median_rsi = rsi_values[len(rsi_values) // 2]
        facts.append(f"momentum: median benchmark rsi14 {median_rsi:.0f}")
        if median_rsi >= 55:
            score += 1
        elif median_rsi <= 45:
            score -= 1

    atr_pct = sorted(
        100 * bar.atr_14 / bar.last
        for bar in benchmark_bars
        if bar.atr_14 is not None and bar.last > 0
    )
    if atr_pct:
        median_atr = atr_pct[len(atr_pct) // 2]
        facts.append(f"volatility: median benchmark atr14 {median_atr:.1f}%")
        if median_atr >= 3.0:
            score -= 1

    if score >= 2:
        return MarketRegime.RISK_ON, facts
    if score <= -2:
        return MarketRegime.RISK_OFF, facts
    return MarketRegime.NEUTRAL, facts


class MacroStrategistAgent(BaseAgent[MacroStrategistInput, MacroStrategistOutput]):
    name = AgentName.MACRO_STRATEGIST
    prompt_file = "system_v1.md"
    prompt_version = "2.1.0"

    def output_model(self) -> type[MacroStrategistOutput]:
        return MacroStrategistOutput

    def build_user_prompt(self, payload: MacroStrategistInput) -> str:
        return macro_brief(payload)

    def fallback_output(
        self, payload: MacroStrategistInput, *, reason: str
    ) -> MacroStrategistOutput:
        m = payload.macro
        bullish: list[str] = []
        bearish: list[str] = []
        score = 0

        if m.cpi_yoy is not None:
            if m.cpi_yoy <= 3.0:
                bullish.append(f"CPI YoY {m.cpi_yoy}% contained")
                score += 1
            else:
                bearish.append(f"CPI YoY {m.cpi_yoy}% elevated")
                score -= 1
        if m.us_10y_yield is not None and m.us_2y_yield is not None:
            curve = m.us_10y_yield - m.us_2y_yield
            if curve > 0:
                bullish.append(f"Curve steepness {curve:.2f}")
                score += 1
            else:
                bearish.append(f"Curve inverted/flat {curve:.2f}")
                score -= 1
        if m.hy_credit_spread_bps is not None:
            if m.hy_credit_spread_bps < 400:
                bullish.append(f"HY spread {m.hy_credit_spread_bps} bps manageable")
                score += 1
            else:
                bearish.append(f"HY spread {m.hy_credit_spread_bps} bps wide")
                score -= 1
        if m.unemployment_rate is not None and m.unemployment_rate > 4.5:
            bearish.append(f"Unemployment {m.unemployment_rate}% rising risk")
            score -= 1

        if score >= 2:
            regime = MarketRegime.RISK_ON
        elif score <= -2:
            regime = MarketRegime.RISK_OFF
        else:
            regime = MarketRegime.NEUTRAL

        present = sum(
            1
            for v in [m.fed_funds_rate, m.cpi_yoy, m.us_10y_yield, m.dxy, m.unemployment_rate]
            if v is not None
        )
        quality = round(0.4 + 0.12 * present, 2)

        return MacroStrategistOutput(
            timestamp=datetime.now(UTC),
            market_regime=regime,
            confidence=min(0.75, 0.4 + 0.1 * abs(score)),
            bullish_factors=bullish or ["Insufficient bullish signals"],
            bearish_factors=bearish or ["Insufficient bearish signals"],
            expected_sector_impact=[],
            invalidation_conditions=[
                "Unexpected hawkish Fed surprise",
                "Credit spreads gap wider by >50bps",
            ],
            data_quality_score=quality,
            conflicts=[],
            trace=TraceMetadata(
                agent_version=self.agent_version,
                prompt_version=self.prompt_version,
                model_name="fallback-rules",
                source_data_timestamp=payload.as_of,
                source_names=["macro_snapshot"],
            ),
        )
