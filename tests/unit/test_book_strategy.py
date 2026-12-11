"""Per-book playbooks: scalp / day / short are not the same trade."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.agents.cio import CIOAgent
from app.agents.quant_strategist import QuantStrategistAgent
from app.schemas.cio import CIOInput
from app.schemas.common import (
    LiquidityState,
    MarketRegime,
    MomentumState,
    PortfolioAction,
    RiskVerdict,
    SymbolAction,
    TimeHorizon,
    TrendState,
    VolatilityState,
)
from app.schemas.devils_advocate import DevilsAdvocateOutput
from app.schemas.macro_strategist import MacroStrategistOutput
from app.schemas.market_intelligence import MarketIntelligenceOutput
from app.schemas.quant_strategist import BarSnapshot, QuantStrategistInput
from app.schemas.risk_manager import PositionSnapshot, RiskManagerOutput
from app.universe.book_strategy import (
    align_cio_playbook_exits,
    ensure_playbook_exits,
    exit_action,
    filter_strategy_horizons,
    horizon_for_symbol,
    lock_level,
    notional_pct_for_risk,
    playbook_for,
    playbook_take_profit,
    portfolio_action_from_symbol_actions,
    risk_mult_for_horizon,
    should_propose_entry,
    structure_allows_entry,
)

NOW = datetime(2026, 8, 18, 16, 0, tzinfo=UTC)


def _scalp_bar(**kwargs) -> BarSnapshot:
    row = dict(
        symbol="QQQ",
        last=450.0,
        open=448.0,
        high=451.0,
        low=447.0,
        rsi_14=58.0,
        sma_20=448.0,
        sma_50=440.0,
        sma_200=400.0,
        atr_14=4.0,
        volume=25_000_000,
        avg_volume_20d=20_000_000,
    )
    row.update(kwargs)
    return BarSnapshot(**row)


def _cio_payload(quant, *, positions=None, allowlist=None, watchlist=None) -> CIOInput:
    return CIOInput(
        as_of=NOW,
        market_intelligence=MarketIntelligenceOutput(timestamp=NOW, data_quality_score=0.8),
        macro=MacroStrategistOutput(
            timestamp=NOW,
            market_regime=MarketRegime.RISK_ON,
            confidence=0.7,
            data_quality_score=0.8,
        ),
        quant=quant,
        risk=RiskManagerOutput(
            timestamp=NOW,
            overall_verdict=RiskVerdict.APPROVED,
            halt_new_trades=False,
            cash_pct=80.0,
            gross_exposure_pct=20.0,
        ),
        devil=DevilsAdvocateOutput(
            timestamp=NOW,
            strongest_reason_thesis_is_wrong="none",
            information_already_in_price=False,
            information_already_in_price_rationale="n/a",
            opposing_market_scenario="fade",
            prefer_no_trade=False,
            prefer_no_trade_rationale="",
            challenge_score=0.2,
        ),
        portfolio_cash_pct=80.0,
        positions=positions or [],
        allowlist=allowlist or ["QQQ", "SPY"],
        watchlist=watchlist or [{"symbol": "QQQ", "horizon": "scalp"}],
    )


def test_filter_keeps_hold_books() -> None:
    assert filter_strategy_horizons(["scalp", "medium", "day", "medium"]) == [
        "scalp",
        "medium",
        "day",
    ]


@pytest.mark.parametrize(
    ("last", "open_price", "high", "low", "gap", "minutes", "expected"),
    [
        (96.5, 95.0, 97.0, 92.0, -5.0, 45, True),
        (125.53, 143.52, 143.73, 124.50, -1.7, 45, False),
        (96.5, 95.0, 97.0, 92.0, None, 45, False),
        (96.5, 95.0, 97.0, 92.0, -5.0, 30, False),
        (96.5, 95.0, 97.0, 92.0, -5.0, 120, False),
    ],
)
def test_short_recovery_requires_a_late_reclaim(
    last, open_price, high, low, gap, minutes, expected
):
    allowed, reason = structure_allows_entry(
        horizon="short",
        trend=TrendState.DOWN,
        momentum=MomentumState.DECELERATING,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=36,
        last=last,
        open_=open_price,
        high=high,
        low=low,
        gap_pct=gap,
        minutes_to_close=minutes,
    )
    assert allowed is expected
    assert (reason == "selloff_recovery") is expected


@pytest.mark.parametrize(
    ("last", "low", "has_entry"),
    [(167.04, 167.04, False), (157.0, 156.93, False), (167.5, 156.93, True)],
)
def test_quant_requires_pullback_and_open_reclaim_on_large_gap(last, low, has_entry):
    view = (
        QuantStrategistAgent()
        .fallback_output(
            QuantStrategistInput(
                as_of=NOW,
                minutes_to_close=350,
                symbol_bars=[
                    BarSnapshot(
                        symbol="NVDA",
                        last=last,
                        open=167.04,
                        high=171.50,
                        low=low,
                        gap_pct=100 * (167.04 / 125.53 - 1),
                    )
                ],
                watchlist=[{"symbol": "NVDA", "horizon": "scalp"}],
            ),
            reason="local_python_owns",
        )
        .symbol_views[0]
    )
    assert (view.entry_zone is not None) is has_entry


def test_confirmed_recovery_reaches_cio_and_keeps_exposure_small():
    from app.agents.cio import ensure_cio_takes_setups
    from app.universe.book_strategy import drop_blocked_entries

    watch = [{"symbol": "NVDA", "horizon": "short"}]
    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            minutes_to_close=45,
            watchlist=watch,
            symbol_bars=[
                BarSnapshot(symbol="NVDA", last=96.5, open=95, high=97, low=92, gap_pct=-5)
            ],
        ),
        reason="local_python_owns",
    )
    assert quant.symbol_views[0].entry_timing == "selloff_recovery"
    agent = CIOAgent()
    decision = agent.fallback_output(
        _cio_payload(quant, allowlist=["NVDA"], watchlist=watch), reason="test"
    )
    planned = ensure_cio_takes_setups(
        decision,
        quant=quant,
        watchlist=watch,
        positions=[],
        allowlist=["NVDA"],
        risk_ok=True,
        regime=MarketRegime.NEUTRAL,
        max_position_pct=10,
        enabled=True,
        minutes_to_close=45,
    )
    checked = drop_blocked_entries(
        planned, quant, watch, regime=MarketRegime.NEUTRAL, minutes_to_close=45
    )
    assert len(checked.symbol_actions) == 1
    assert checked.symbol_actions[0].target_position_pct == 2.0
    assert checked.symbol_actions[0].entry_timing == "selloff_recovery"
    assert checked.symbol_actions[0].time_horizon == TimeHorizon.SWING


def test_tape_regime_does_not_treat_friday_selloff_as_risk_on():
    from app.agents.macro_strategist import benchmark_session_regime

    benchmarks = ("SPY", "QQQ")
    assert (
        benchmark_session_regime({"SPY": -3.64, "QQQ": -5.67}, benchmarks=benchmarks)
        == MarketRegime.RISK_OFF
    )
    assert (
        benchmark_session_regime({"SPY": 4.81, "QQQ": 7.02}, benchmarks=benchmarks)
        == MarketRegime.RISK_ON
    )
    assert benchmark_session_regime({"QQQ": 7.02}, benchmarks=benchmarks) == MarketRegime.NEUTRAL


def _idx_bar(
    symbol: str,
    *,
    last: float = 100.0,
    sma_20: float | None = None,
    rsi_14: float | None = None,
    atr_14: float | None = None,
) -> BarSnapshot:
    return BarSnapshot(
        symbol=symbol,
        last=last,
        sma_20=sma_20,
        rsi_14=rsi_14,
        atr_14=atr_14,
    )


def test_measured_tape_regime_preserves_session_only_verdict():
    from app.agents.macro_strategist import measured_tape_regime

    benchmarks = ("SPY", "QQQ")
    # No session moves, no bars: unchanged session-only behaviour.
    regime, facts = measured_tape_regime(moves_pct={}, benchmarks=benchmarks)
    assert regime == MarketRegime.NEUTRAL and facts == []
    # Session spike alone still flips the label.
    regime, facts = measured_tape_regime(
        moves_pct={"SPY": 2.0, "QQQ": 2.4}, benchmarks=benchmarks
    )
    assert regime == MarketRegime.RISK_ON
    assert facts == ["session: benchmarks all >= +1.5%"]
    regime, _ = measured_tape_regime(moves_pct={"SPY": -2.0, "QQQ": -2.4}, benchmarks=benchmarks)
    assert regime == MarketRegime.RISK_OFF


def test_measured_tape_regime_responds_to_multiday_drift():
    from app.agents.macro_strategist import measured_tape_regime

    benchmarks = ("SPY", "QQQ")
    bars = [
        _idx_bar("SPY", last=105.0, sma_20=100.0, rsi_14=61.0),
        _idx_bar("QQQ", last=110.0, sma_20=104.0, rsi_14=58.0),
        _idx_bar("IWM", last=52.0, sma_20=50.0),
        _idx_bar("DIA", last=41.0, sma_20=40.0),
    ]
    # A quiet session used to pin this tape at NEUTRAL; breadth + momentum
    # now carry the multi-day drift to RISK_ON on measured inputs alone.
    regime, facts = measured_tape_regime(
        moves_pct={"SPY": 0.2, "QQQ": -0.1}, benchmarks=benchmarks, index_bars=bars
    )
    assert regime == MarketRegime.RISK_ON
    assert "trend: 4/4 index bars above sma20" in facts
    assert any(fact.startswith("momentum: median benchmark rsi14") for fact in facts)

    # The mirror-image tape is RISK_OFF, not another pinned NEUTRAL.
    down = [
        _idx_bar("SPY", last=95.0, sma_20=100.0, rsi_14=41.0),
        _idx_bar("QQQ", last=99.0, sma_20=104.0, rsi_14=43.0),
        _idx_bar("IWM", last=48.0, sma_20=50.0),
        _idx_bar("DIA", last=39.0, sma_20=40.0),
    ]
    regime, facts = measured_tape_regime(
        moves_pct={"SPY": -0.2, "QQQ": 0.1}, benchmarks=benchmarks, index_bars=down
    )
    assert regime == MarketRegime.RISK_OFF


def test_measured_tape_regime_stays_neutral_on_mixed_or_volatile_tape():
    from app.agents.macro_strategist import measured_tape_regime

    benchmarks = ("SPY", "QQQ")
    mixed = [
        _idx_bar("SPY", last=105.0, sma_20=100.0, rsi_14=53.0),
        _idx_bar("QQQ", last=99.0, sma_20=100.0, rsi_14=49.0),
        _idx_bar("IWM", last=48.0, sma_20=50.0),
        _idx_bar("DIA", last=41.0, sma_20=40.0),
    ]
    regime, facts = measured_tape_regime(
        moves_pct={"SPY": 0.3, "QQQ": -0.3}, benchmarks=benchmarks, index_bars=mixed
    )
    assert regime == MarketRegime.NEUTRAL
    assert any(fact.startswith("trend:") for fact in facts)

    # A strong uptrend with benchmark ATR >= 3% keeps one point in reserve:
    # high realised volatility trims the risk-on score to NEUTRAL.
    volatile = [
        _idx_bar("SPY", last=105.0, sma_20=100.0, rsi_14=62.0, atr_14=3.5),
        _idx_bar("QQQ", last=110.0, sma_20=104.0, rsi_14=60.0, atr_14=4.0),
    ]
    regime, facts = measured_tape_regime(
        moves_pct={}, benchmarks=benchmarks, index_bars=volatile
    )
    assert regime == MarketRegime.NEUTRAL
    assert any(fact.startswith("volatility: median benchmark atr14") for fact in facts)


def test_index_defaults_to_the_medium_sleeve() -> None:
    assert horizon_for_symbol("QQQ") == "medium"
    assert horizon_for_symbol("SPY") == "medium"
    assert horizon_for_symbol("NDQ") == "medium"
    assert horizon_for_symbol("NVDA") == "scalp"
    assert horizon_for_symbol("IWM") == "day"
    assert horizon_for_symbol("BHP") == "short"
    assert playbook_for("scalp") is not None
    assert playbook_for("medium") is not None
    assert playbook_for("medium").label_ko == "중기"


def test_scalp_allows_rsi_69_when_tape_accelerates() -> None:
    ok, why = structure_allows_entry(
        horizon="scalp",
        trend=TrendState.UP,
        momentum=MomentumState.ACCELERATING,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=69.0,
        volume=25_000_000,
        avg_volume=20_000_000,
        last=450.0,
        sma_20=448.0,
    )
    assert ok is True
    assert why == "ok"


def test_scalp_volume_flat_is_not_a_hard_gate() -> None:
    ok, why = structure_allows_entry(
        horizon="scalp",
        trend=TrendState.UP,
        momentum=MomentumState.ACCELERATING,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=58.0,
        volume=20_000_000,
        avg_volume=20_000_000,
        last=450.0,
        sma_20=448.0,
    )
    assert ok is True
    assert why == "ok"


def test_day_below_session_structure_is_not_a_hard_gate() -> None:
    ok, why = structure_allows_entry(
        horizon="day",
        trend=TrendState.UP,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=55.0,
        last=99.0,
        open_=100.0,
        high=102.0,
        low=98.0,
    )
    assert ok is True
    assert why == "ok"


def test_downtrend_without_oversold_is_falling_knife() -> None:
    ok, why = structure_allows_entry(
        horizon="scalp",
        trend=TrendState.DOWN,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=50.0,
    )
    assert ok is False
    assert why == "falling_knife"


def test_downtrend_oversold_bounce_allows_entry() -> None:
    ok, why = structure_allows_entry(
        horizon="scalp",
        trend=TrendState.DOWN,
        momentum=MomentumState.DECELERATING,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=32.0,
        last=447.0,
        open_=449.0,
        high=451.0,
        low=446.0,
        sma_20=450.0,
    )
    assert ok is True
    assert why == "ok"


def test_short_oversold_bounce_is_blocked() -> None:
    ok, why = structure_allows_entry(
        horizon="short",
        trend=TrendState.DOWN,
        momentum=MomentumState.DECELERATING,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=32.0,
        last=447.0,
        open_=449.0,
        high=451.0,
        low=446.0,
        sma_20=450.0,
    )
    assert ok is False
    assert why == "short_oversold_bounce"


def test_scalp_blocked_near_session_flatten() -> None:
    kwargs = dict(
        horizon="scalp",
        trend=TrendState.UP,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=55.0,
        last=450.0,
        open_=448.0,
        high=451.0,
        low=447.0,
        sma_20=448.0,
    )
    ok, why = structure_allows_entry(**kwargs, minutes_to_close=20)
    assert ok is False
    assert why == "too_close_to_flatten"
    ok, why = structure_allows_entry(**kwargs, minutes_to_close=90)
    assert ok is True
    assert why == "ok"


def test_uptrend_dip_scores_higher_than_chase() -> None:
    from app.universe.book_strategy import apply_timing_probability

    dip, _, dip_label = apply_timing_probability(
        0.55,
        [],
        trend=TrendState.UP,
        momentum=MomentumState.DECELERATING,
        rsi=45.0,
        last=448.5,
        high=452.0,
        low=447.0,
        sma_20=448.0,
    )
    chase, _, chase_label = apply_timing_probability(
        0.55,
        [],
        trend=TrendState.UP,
        momentum=MomentumState.ACCELERATING,
        rsi=74.0,
        last=451.5,
        high=452.0,
        low=447.0,
        sma_20=448.0,
    )
    assert dip_label == "dip_buy"
    assert chase_label == "chase"
    assert dip > chase


def test_day_allows_steady_session_uptrend_without_volume_accel() -> None:
    ok, why = structure_allows_entry(
        horizon="day",
        trend=TrendState.UP,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=55.0,
        volume=10_000_000,
        avg_volume=20_000_000,
        last=100.0,
        open_=99.0,
        high=101.0,
        low=98.5,
    )
    assert ok is True
    assert why == "ok"


def test_short_allows_steady_uptrend() -> None:
    assert should_propose_entry(
        horizon="short",
        probability=0.6,
        trend=TrendState.UP,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=50.0,
        regime=MarketRegime.RISK_ON,
    )


def test_entry_gate_demands_the_win_rate_the_payoff_actually_needs() -> None:
    """Regression: every book admitted trades that lose money at their own edge.

    No book targets more than it risks — scalp risks 1.0% to make 0.8% — so the
    gross breakeven is never under 50%, and costs push it higher. The configured
    floors were 0.48–0.50, i.e. below breakeven on all three.
    """
    from app.universe.book_strategy import entry_probability_floor, required_probability

    assert required_probability("scalp") == pytest.approx(0.60, abs=0.005)
    assert required_probability("day") == pytest.approx(0.527, abs=0.005)
    assert required_probability("short") == pytest.approx(0.513, abs=0.005)
    for hz in ("scalp", "day", "short"):
        assert entry_probability_floor(hz) >= 0.5
        assert entry_probability_floor(hz) > playbook_for(hz).min_probability


def test_a_coin_flip_no_longer_clears_the_scalp_book() -> None:
    common = {
        "horizon": "scalp",
        "trend": TrendState.UP,
        "momentum": MomentumState.ACCELERATING,
        "liquidity": LiquidityState.NORMAL,
        "volatility": VolatilityState.NORMAL,
        "rsi": 55.0,
        "regime": MarketRegime.RISK_ON,
    }
    assert should_propose_entry(**common, probability=0.52) is False
    assert should_propose_entry(**common, probability=0.65) is True


def test_a_wider_target_lowers_the_bar_it_has_to_clear() -> None:
    """The floor is derived, so retuning the playbook retunes the gate."""
    from app.universe.book_strategy import required_probability

    # Same 1% stop, but aiming for 2% instead of 0.8%.
    with_wide_target = 0.01 / (0.02 + 0.01)
    assert required_probability("scalp") > with_wide_target
    assert risk_mult_for_horizon("scalp", firm_risk_pct=0.5) == 1.0
    assert risk_mult_for_horizon("day", firm_risk_pct=0.5) == 1.0
    assert risk_mult_for_horizon("short", firm_risk_pct=0.5) == 1.0
    assert risk_mult_for_horizon("medium", firm_risk_pct=0.5) == 1.0
    tight = notional_pct_for_risk(horizon="scalp", entry=100.0, stop=99.0, max_position_pct=15.0)
    wide = notional_pct_for_risk(horizon="short", entry=100.0, stop=92.0, max_position_pct=15.0)
    # 0.5% / 1% = 50 raw, capped at the 10% slot. 0.5% / 8% stop = 6.25.
    assert tight == 10.0
    assert wide == 6.25
    assert tight > wide


def test_quant_omits_entry_zone_when_scalp_is_exhausted() -> None:
    out = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar(rsi_14=82.0)],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    view = out.symbol_views[0]
    assert view.entry_zone is None
    assert any("exhausted" in n for n in view.notes)


def test_quant_keeps_scalp_entry_when_rsi_is_hot_but_not_extreme() -> None:
    out = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar(rsi_14=69.0)],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    view = out.symbol_views[0]
    assert view.entry_zone is not None
    assert any("rsi_hot" in n for n in view.notes)


def test_quant_emits_zone_on_oversold_bounce() -> None:
    out = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[
                _scalp_bar(
                    last=447.0,
                    open=449.0,
                    high=451.0,
                    low=446.0,
                    sma_20=450.0,
                    rsi_14=32.0,
                )
            ],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    view = out.symbol_views[0]
    assert view.entry_zone is not None
    assert any("timing=bounce" in n for n in view.notes)


def test_quant_omits_falling_knife() -> None:
    out = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[
                _scalp_bar(
                    last=447.0,
                    open=450.0,
                    high=452.0,
                    low=430.0,
                    sma_20=450.0,
                    rsi_14=55.0,
                )
            ],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    view = out.symbol_views[0]
    assert view.entry_zone is None
    assert any("falling_knife" in n for n in view.notes)


def test_cio_fallback_scales_into_scalp_not_only_hold() -> None:
    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar()],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    assert quant.symbol_views[0].entry_zone is not None
    payload = _cio_payload(quant)
    out = CIOAgent().fallback_output(payload, reason="test")
    assert out.portfolio_action == PortfolioAction.NO_TRADE
    assert all(a.action != SymbolAction.SCALE_IN for a in out.symbol_actions)
    assert out.cash_target_pct == payload.portfolio_cash_pct


def test_cio_fallback_ignores_other_venue_positions() -> None:
    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar()],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    payload = _cio_payload(
        quant,
        positions=[
            PositionSnapshot(
                symbol="BHP",
                quantity=100,
                market_value=6000,
                cost_basis=5800,
                unrealized_pnl=200,
                sector="materials",
                weight_pct=10.0,
                venue="AU",
            )
        ],
    )
    out = CIOAgent().fallback_output(payload, reason="test")
    assert all(a.symbol != "BHP" for a in out.symbol_actions)
    assert all(a.action != SymbolAction.SCALE_IN for a in out.symbol_actions)


def test_cio_fallback_enters_while_holding_when_devil_prefers_no() -> None:
    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar()],
            watchlist=[
                {"symbol": "QQQ", "horizon": "scalp"},
                {"symbol": "SPY", "horizon": "scalp"},
            ],
        ),
        reason="local_python_owns",
    )
    payload = _cio_payload(
        quant,
        positions=[
            PositionSnapshot(
                symbol="SPY",
                quantity=10,
                market_value=4500,
                cost_basis=4400,
                unrealized_pnl=100,
                sector="index",
                weight_pct=5.0,
                venue="US",
            )
        ],
        allowlist=["QQQ", "SPY"],
        watchlist=[
            {"symbol": "QQQ", "horizon": "scalp"},
            {"symbol": "SPY", "horizon": "scalp"},
        ],
    )
    payload = payload.model_copy(
        update={
            "devil": payload.devil.model_copy(
                update={
                    "prefer_no_trade": True,
                    "prefer_no_trade_rationale": "soft wait",
                }
            )
        }
    )
    out = CIOAgent().fallback_output(payload, reason="test")
    assert all(a.action != SymbolAction.SCALE_IN for a in out.symbol_actions)


def test_ensure_cio_fills_an_empty_scalp_sleeve() -> None:
    from app.agents.cio import ensure_cio_takes_setups
    from app.schemas.cio import CIODecision

    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar()],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    idle = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.NO_TRADE,
        cash_target_pct=100,
        risk_approval=True,
        reason_not_to_trade="wait for confirmation",
    )
    out = ensure_cio_takes_setups(
        idle,
        quant=quant,
        watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        positions=[],
        allowlist=["QQQ"],
        risk_ok=True,
        regime=MarketRegime.RISK_ON,
        max_position_pct=10.0,
        enabled=True,
        cash_pct=100.0,
        min_cash_pct=20.0,
    )
    assert out.portfolio_action == PortfolioAction.SCALE_IN
    assert {a.symbol for a in out.symbol_actions} == {"QQQ"}
    assert out.reason_not_to_trade is None
    assert out.cash_target_pct == 90.0
    blocked = ensure_cio_takes_setups(
        idle,
        quant=quant,
        watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        positions=[],
        allowlist=["QQQ"],
        risk_ok=False,
        regime=MarketRegime.RISK_ON,
        max_position_pct=10.0,
        enabled=True,
    )
    assert blocked.portfolio_action == PortfolioAction.NO_TRADE


def test_cash_buffer_funds_a_sleeve_down_to_the_hard_floor() -> None:
    from app.agents.cio import ensure_cio_takes_setups
    from app.schemas.cio import CIODecision

    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar()],
            watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        ),
        reason="local_python_owns",
    )
    idle = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.NO_TRADE,
        cash_target_pct=16,
        risk_approval=True,
        reason_not_to_trade="cash is the buffer",
    )
    out = ensure_cio_takes_setups(
        idle,
        quant=quant,
        watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        positions=[],
        allowlist=["QQQ"],
        risk_ok=True,
        regime=MarketRegime.RISK_ON,
        max_position_pct=10.0,
        enabled=True,
        cash_pct=16.0,
        min_cash_pct=10.0,
    )
    assert {a.symbol for a in out.symbol_actions} == {"QQQ"}
    assert out.symbol_actions[0].target_position_pct == 6.0
    assert out.cash_target_pct == 10.0
    held_at_floor = ensure_cio_takes_setups(
        idle,
        quant=quant,
        watchlist=[{"symbol": "QQQ", "horizon": "scalp"}],
        positions=[],
        allowlist=["QQQ"],
        risk_ok=True,
        regime=MarketRegime.RISK_ON,
        max_position_pct=10.0,
        enabled=True,
        cash_pct=10.0,
        min_cash_pct=10.0,
    )
    assert held_at_floor.symbol_actions == []
    assert held_at_floor.cash_target_pct == 16


def test_ensure_cio_fills_remaining_slots_when_cash_is_heavy() -> None:
    from app.agents.cio import ensure_cio_takes_setups
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import OrderType, PriceZone

    watch = [
        {"symbol": "QQQ", "horizon": "scalp"},
        {"symbol": "SPY", "horizon": "scalp"},
    ]
    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[_scalp_bar(), _scalp_bar(symbol="SPY", last=500.0, sma_20=498.0)],
            watchlist=watch,
        ),
        reason="local_python_owns",
    )
    token = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.SCALE_IN,
        cash_target_pct=90,
        risk_approval=True,
        symbol_actions=[
            SymbolActionPlan(
                symbol="QQQ",
                action=SymbolAction.SCALE_IN,
                confidence=60,
                target_position_pct=8.0,
                order_type=OrderType.LIMIT,
                entry_zone=PriceZone(min=449.0, max=451.0),
                stop_loss=445.0,
                thesis="token buy",
                invalidation="stop",
            )
        ],
    )
    out = ensure_cio_takes_setups(
        token,
        quant=quant,
        watchlist=watch,
        positions=[],
        allowlist=["QQQ", "SPY"],
        risk_ok=True,
        regime=MarketRegime.RISK_ON,
        max_position_pct=10.0,
        enabled=True,
        cash_pct=90.0,
        min_cash_pct=30.0,
    )
    symbols = {a.symbol for a in out.symbol_actions if a.action == SymbolAction.SCALE_IN}
    assert symbols == {"QQQ", "SPY"}
    qqq = next(a for a in out.symbol_actions if a.symbol == "QQQ")
    spy = next(a for a in out.symbol_actions if a.symbol == "SPY")
    assert qqq.target_position_pct == 8.0
    assert spy.target_position_pct == 10.0
    assert out.cash_target_pct == 72.0


def test_cio_deploys_a_rising_short_when_cash_is_the_whole_book() -> None:
    from datetime import date, timedelta

    from app.agents.cio import ensure_cio_takes_setups
    from app.agents.quant_strategist import swing_trend
    from app.schemas.cio import CIODecision
    from app.schemas.common import TrendState
    from app.schemas.quant_strategist import SessionBar

    start = date(2026, 8, 3)
    rising = [100.0 + i * 0.6 for i in range(18)] + [109.5, 108.8, 108.2, 107.6, 107.2, 107.0]
    flat = [100.0 for _ in range(24)]
    assert swing_trend(rising) == TrendState.UP
    assert swing_trend(flat) == TrendState.SIDEWAYS

    def bar(symbol: str, closes: list[float]):
        history = [
            SessionBar(session_date=(start + timedelta(days=i)).isoformat(), close=px)
            for i, px in enumerate(closes)
        ]
        return BarSnapshot(symbol=symbol, last=closes[-1], session_history=history)

    watch = [
        {"symbol": "MSFT", "horizon": "short"},
        {"symbol": "BOX", "horizon": "short"},
    ]
    quant = QuantStrategistAgent().fallback_output(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[bar("MSFT", rising), bar("BOX", flat)],
            watchlist=watch,
        ),
        reason="local_python_owns",
    )
    idle = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.NEUTRAL,
        portfolio_action=PortfolioAction.STAY_CASH,
        cash_target_pct=100,
        risk_approval=True,
        reason_not_to_trade="cash is fine",
    )
    out = ensure_cio_takes_setups(
        idle,
        quant=quant,
        watchlist=watch,
        positions=[],
        allowlist=["MSFT", "BOX"],
        risk_ok=True,
        regime=MarketRegime.NEUTRAL,
        max_position_pct=10.0,
        enabled=True,
        cash_pct=100.0,
        min_cash_pct=30.0,
    )
    bought = {a.symbol for a in out.symbol_actions if a.action == SymbolAction.SCALE_IN}
    assert "MSFT" in bought
    assert "BOX" not in bought
    assert out.cash_target_pct < 100
    assert out.reason_not_to_trade is None


def test_reconcile_nameless_entry_drops_empty_scale_in() -> None:
    from app.agents.cio import reconcile_nameless_entry
    from app.schemas.cio import CIODecision

    idle = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.SCALE_IN,
        cash_target_pct=80,
        risk_approval=True,
    )
    held = reconcile_nameless_entry(idle, has_positions=True)
    assert held.portfolio_action == PortfolioAction.HOLD
    assert "no named entry" in (held.reason_not_to_trade or "")
    flat = reconcile_nameless_entry(idle, has_positions=False)
    assert flat.portfolio_action == PortfolioAction.NO_TRADE


def test_portfolio_action_promotes_hold_when_partial_sell() -> None:
    assert (
        portfolio_action_from_symbol_actions([{"action": "HOLD"}, {"action": "PARTIAL_SELL"}])
        == PortfolioAction.REDUCE
    )


def test_ndq_defaults_to_the_medium_sleeve() -> None:
    assert horizon_for_symbol("NDQ") == "medium"


def test_align_blocks_short_reduce_when_swing_holds() -> None:
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import BreadthState, OrderType
    from app.schemas.quant_strategist import QuantStrategistOutput, SymbolQuantView

    decision = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.REDUCE,
        symbol_actions=[
            SymbolActionPlan(
                symbol="BHP",
                action=SymbolAction.REDUCE,
                confidence=70,
                target_position_pct=5,
                order_type=OrderType.MARKET,
                thesis="llm noise reduce",
                invalidation="n/a",
            )
        ],
        cash_target_pct=80,
        risk_approval=True,
    )
    quant = QuantStrategistOutput(
        timestamp=NOW,
        market_trend_state=TrendState.UP,
        market_momentum_state=MomentumState.STEADY,
        market_volatility_state=VolatilityState.NORMAL,
        market_breadth_state=BreadthState.MIXED,
        market_liquidity_state=LiquidityState.NORMAL,
        symbol_views=[
            SymbolQuantView(
                symbol="BHP",
                trend_state=TrendState.UP,
                momentum_state=MomentumState.STEADY,
                volatility_state=VolatilityState.NORMAL,
                liquidity_state=LiquidityState.NORMAL,
                probability_estimate=0.6,
                probability_basis="test",
            )
        ],
        data_quality_score=0.8,
    )
    out = align_cio_playbook_exits(
        decision,
        quant,
        [{"symbol": "BHP", "horizon": "short"}],
        held_symbols=["BHP"],
    )
    assert out.symbol_actions[0].action == SymbolAction.HOLD
    assert out.portfolio_action == PortfolioAction.HOLD


def test_align_flattens_day_partial_without_tape() -> None:
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import BreadthState, OrderType
    from app.schemas.quant_strategist import QuantStrategistOutput

    decision = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.REDUCE,
        symbol_actions=[
            SymbolActionPlan(
                symbol="VAS",
                action=SymbolAction.PARTIAL_SELL,
                confidence=70,
                target_position_pct=5,
                order_type=OrderType.MARKET,
                thesis="llm leftover reduce",
                invalidation="n/a",
            )
        ],
        cash_target_pct=80,
        risk_approval=True,
    )
    quant = QuantStrategistOutput(
        timestamp=NOW,
        market_trend_state=TrendState.UP,
        market_momentum_state=MomentumState.STEADY,
        market_volatility_state=VolatilityState.NORMAL,
        market_breadth_state=BreadthState.MIXED,
        market_liquidity_state=LiquidityState.NORMAL,
        symbol_views=[],
        data_quality_score=0.8,
    )
    out = align_cio_playbook_exits(
        decision,
        quant,
        [{"symbol": "VAS", "horizon": "day"}],
        held_symbols=["VAS"],
    )
    assert out.symbol_actions[0].action == SymbolAction.SELL


def test_day_and_scalp_stand_down_in_sideways() -> None:
    ok, why = structure_allows_entry(
        horizon="day",
        trend=TrendState.SIDEWAYS,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=55.0,
        last=100.0,
        open_=100.0,
        high=101.0,
        low=99.0,
    )
    assert ok is False
    assert why == "sideways_stand_down"
    ok, why = structure_allows_entry(
        horizon="scalp",
        trend=TrendState.SIDEWAYS,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=55.0,
        last=450.0,
        sma_20=450.0,
    )
    assert ok is False
    assert why == "sideways_stand_down"


def test_short_book_still_allows_sideways_dip() -> None:
    ok, why = structure_allows_entry(
        horizon="short",
        trend=TrendState.SIDEWAYS,
        momentum=MomentumState.STEADY,
        liquidity=LiquidityState.NORMAL,
        volatility=VolatilityState.NORMAL,
        rsi=48.0,
        last=64.0,
        sma_20=64.5,
    )
    assert ok is True
    assert why == "ok"


def test_drop_blocked_entries_strips_sideways_day_buys() -> None:
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import BreadthState, OrderType
    from app.schemas.quant_strategist import QuantStrategistOutput, SymbolQuantView
    from app.universe.book_strategy import drop_blocked_entries

    decision = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.NEUTRAL,
        portfolio_action=PortfolioAction.SCALE_IN,
        cash_target_pct=70,
        risk_approval=True,
        symbol_actions=[
            SymbolActionPlan(
                symbol="JPEQ",
                action=SymbolAction.SCALE_IN,
                confidence=60,
                target_position_pct=10,
                order_type=OrderType.LIMIT,
                stop_loss=57.0,
                thesis="fill the day book",
                invalidation="stop",
            )
        ],
    )
    quant = QuantStrategistOutput(
        timestamp=NOW,
        market_trend_state=TrendState.SIDEWAYS,
        market_momentum_state=MomentumState.STEADY,
        market_volatility_state=VolatilityState.NORMAL,
        market_breadth_state=BreadthState.MIXED,
        market_liquidity_state=LiquidityState.NORMAL,
        data_quality_score=0.8,
        symbol_views=[
            SymbolQuantView(
                symbol="JPEQ",
                trend_state=TrendState.SIDEWAYS,
                momentum_state=MomentumState.STEADY,
                volatility_state=VolatilityState.NORMAL,
                liquidity_state=LiquidityState.NORMAL,
                probability_estimate=0.62,
                probability_basis="unit",
            )
        ],
    )
    out = drop_blocked_entries(
        decision,
        quant,
        [{"symbol": "JPEQ", "horizon": "day"}],
        regime=MarketRegime.NEUTRAL,
    )
    assert out.symbol_actions == []
    assert out.portfolio_action == PortfolioAction.NO_TRADE
    assert out.reason_not_to_trade == "sideways_stand_down"


def test_drop_blocked_entries_rejects_a_name_with_no_wins() -> None:
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import OrderType
    from app.universe.book_strategy import drop_blocked_entries

    decision = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.SCALE_IN,
        cash_target_pct=80,
        risk_approval=True,
        symbol_actions=[
            SymbolActionPlan(
                symbol="CBA",
                action=SymbolAction.SCALE_IN,
                confidence=70,
                target_position_pct=8,
                order_type=OrderType.LIMIT,
                stop_loss=90.0,
                thesis="cio wants another dip",
                invalidation="stop",
            )
        ],
    )
    out = drop_blocked_entries(
        decision,
        None,
        [{"symbol": "CBA", "horizon": "short"}],
        outcome_pnls={"CBA": [-100.0] * 5},
    )
    assert out.symbol_actions == []
    assert out.reason_not_to_trade == "closed_trade_block"


def test_downtrend_deceleration_is_sell_not_hope() -> None:
    from app.universe.book_strategy import BookExit

    assert (
        exit_action(
            horizon="short",
            trend=TrendState.DOWN,
            momentum=MomentumState.DECELERATING,
            liquidity=LiquidityState.NORMAL,
        )
        == BookExit.SELL
    )
    # Past the book's 1.5% noise floor: a sideways loser is a hope trade.
    assert (
        exit_action(
            horizon="short",
            trend=TrendState.SIDEWAYS,
            momentum=MomentumState.STEADY,
            liquidity=LiquidityState.NORMAL,
            last=150.0,
            entry=155.0,
        )
        == BookExit.SELL
    )
    assert (
        exit_action(
            horizon="short",
            trend=TrendState.UP,
            momentum=MomentumState.DECELERATING,
            liquidity=LiquidityState.NORMAL,
            last=150.0,
            entry=155.0,
        )
        == BookExit.HOLD
    )


def test_a_loss_inside_the_noise_floor_is_not_a_thesis_break() -> None:
    """Regression: bare ``last < entry`` was an effective ~0.2% stop.

    It fired on the spread — tighter than every designed stop in the book — so
    setups were closed before they could resolve.
    """
    from app.universe.book_strategy import BookExit, hope_trade_floor

    assert hope_trade_floor("short") == pytest.approx(0.015)
    # 155 → 153 is 1.3%, inside the book's own 1.5% floor.
    assert (
        exit_action(
            horizon="short",
            trend=TrendState.SIDEWAYS,
            momentum=MomentumState.STEADY,
            liquidity=LiquidityState.NORMAL,
            last=153.0,
            entry=155.0,
        )
        == BookExit.HOLD
    )


def test_a_fresh_position_gets_one_reeval_cycle_before_it_is_cut() -> None:
    from app.universe.book_strategy import BookExit, min_hold_seconds

    assert min_hold_seconds("short") == pytest.approx(900.0)
    kwargs = {
        "horizon": "short",
        "trend": TrendState.SIDEWAYS,
        "momentum": MomentumState.STEADY,
        "liquidity": LiquidityState.NORMAL,
        "last": 150.0,
        "entry": 155.0,
    }
    assert exit_action(**kwargs, held_seconds=60.0) == BookExit.HOLD
    assert exit_action(**kwargs, held_seconds=1200.0) == BookExit.SELL
    # Unknown age must not exempt a position forever.
    assert exit_action(**kwargs, held_seconds=None) == BookExit.SELL


def test_playbook_take_profit_and_lock() -> None:
    assert playbook_take_profit(entry=100.0, horizon="short") == 103.0
    assert lock_level(entry=100.0, take_profit=103.0) == 101.5


def test_ensure_playbook_exits_sells_sideways_loser() -> None:
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import BreadthState, OrderType
    from app.schemas.quant_strategist import QuantStrategistOutput, SymbolQuantView
    from app.universe.book_strategy import BookExit

    decision = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.NEUTRAL,
        portfolio_action=PortfolioAction.HOLD,
        symbol_actions=[
            SymbolActionPlan(
                symbol="CBA",
                action=SymbolAction.HOLD,
                confidence=90,
                target_position_pct=10,
                order_type=OrderType.LIMIT,
                thesis="wait for bounce",
                invalidation="n/a",
            )
        ],
        cash_target_pct=50,
        risk_approval=True,
    )
    quant = QuantStrategistOutput(
        timestamp=NOW,
        market_trend_state=TrendState.SIDEWAYS,
        market_momentum_state=MomentumState.STEADY,
        market_volatility_state=VolatilityState.NORMAL,
        market_breadth_state=BreadthState.MIXED,
        market_liquidity_state=LiquidityState.NORMAL,
        symbol_views=[
            SymbolQuantView(
                symbol="CBA",
                trend_state=TrendState.SIDEWAYS,
                momentum_state=MomentumState.STEADY,
                volatility_state=VolatilityState.NORMAL,
                liquidity_state=LiquidityState.NORMAL,
                probability_estimate=0.5,
                probability_basis="test",
            )
        ],
        data_quality_score=0.8,
    )
    pos = PositionSnapshot(
        symbol="CBA",
        quantity=10,
        market_value=1500,
        cost_basis=1550,
        unrealized_pnl=-50,
        sector="Unknown",
        weight_pct=10,
        venue="AU",
        currency="AUD",
        opened_at=NOW - timedelta(days=1),
    )
    out = ensure_playbook_exits(
        decision,
        quant,
        [{"symbol": "CBA", "horizon": "short"}],
        positions=[pos],
    )
    assert out.symbol_actions[0].action == SymbolAction.SELL
    assert BookExit.SELL.value in {
        exit_action(
            horizon="short",
            trend=TrendState.SIDEWAYS,
            momentum=MomentumState.STEADY,
            liquidity=LiquidityState.NORMAL,
            last=150,
            entry=155,
        ).value
    }


def test_align_honors_short_sell() -> None:
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import BreadthState, OrderType
    from app.schemas.quant_strategist import QuantStrategistOutput, SymbolQuantView

    decision = CIODecision(
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.REDUCE,
        symbol_actions=[
            SymbolActionPlan(
                symbol="AAPL",
                action=SymbolAction.SELL,
                confidence=70,
                target_position_pct=0,
                order_type=OrderType.MARKET,
                thesis="take the 3%",
                invalidation="n/a",
            )
        ],
        cash_target_pct=80,
        risk_approval=True,
    )
    quant = QuantStrategistOutput(
        timestamp=NOW,
        market_trend_state=TrendState.UP,
        market_momentum_state=MomentumState.STEADY,
        market_volatility_state=VolatilityState.NORMAL,
        market_breadth_state=BreadthState.MIXED,
        market_liquidity_state=LiquidityState.NORMAL,
        symbol_views=[
            SymbolQuantView(
                symbol="AAPL",
                trend_state=TrendState.UP,
                momentum_state=MomentumState.STEADY,
                volatility_state=VolatilityState.NORMAL,
                liquidity_state=LiquidityState.NORMAL,
                probability_estimate=0.6,
                probability_basis="test",
            )
        ],
        data_quality_score=0.8,
    )
    out = align_cio_playbook_exits(
        decision,
        quant,
        [{"symbol": "AAPL", "horizon": "short"}],
        held_symbols=["AAPL"],
    )
    assert out.symbol_actions[0].action == SymbolAction.SELL
