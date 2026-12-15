"""Decision-first agent briefs stay small and omit nested dumps."""

from __future__ import annotations

from datetime import UTC, datetime

from app.agents.briefs import (
    _CLOUD_BUDGET,
    _LOCAL_BUDGET,
    cio_brief,
    devil_brief,
    macro_brief,
    market_intelligence_brief,
    quant_brief,
    risk_brief,
    universe_brief,
)
from app.agents.cio import CIOAgent
from app.agents.market_intelligence import MarketIntelligenceAgent
from app.schemas.cio import CIOInput
from app.schemas.common import (
    BreadthState,
    LiquidityState,
    MarketRegime,
    MomentumState,
    RiskVerdict,
    Sentiment,
    TrendState,
    VolatilityState,
)
from app.schemas.devils_advocate import DevilsAdvocateInput, DevilsAdvocateOutput, ProposedThesis
from app.schemas.macro_strategist import (
    MacroSnapshotInput,
    MacroStrategistInput,
    MacroStrategistOutput,
)
from app.schemas.market_intelligence import (
    MarketEvent,
    MarketIntelligenceInput,
    MarketIntelligenceOutput,
    NewsItemInput,
)
from app.schemas.quant_strategist import BarSnapshot, QuantStrategistInput, QuantStrategistOutput
from app.schemas.risk_manager import (
    PortfolioStateInput,
    PositionSnapshot,
    RiskManagerInput,
    RiskManagerOutput,
)


def _now() -> datetime:
    return datetime.now(UTC)


def test_market_intel_brief_is_question_plus_compact_news() -> None:
    payload = MarketIntelligenceInput(
        as_of=_now(),
        news_items=[
            NewsItemInput(
                headline="Fed holds rates",
                source="wsj",
                published_at=_now(),
                symbols=["SPY"],
                raw_text="long unused body " * 80,
                url="https://example.invalid/x",
            )
        ],
        allowlist=["SPY", "QQQ"],
        portfolio_symbols=["BHP"],
    )
    text = market_intelligence_brief(payload)
    assert text.startswith("QUESTION:")
    assert "DATA:" in text
    assert "ANSWER:" in text
    assert "raw_text" not in text
    assert "Fed holds" in text
    assert "trace" not in text
    assert len(text) < 2500


def test_market_intel_brief_clips_local_wire_pile(monkeypatch) -> None:
    """Local MI must not see an uncapped news list.

    The 14B overran its output token cap on the first live wire pile and
    truncated the events JSON; the local brief now clips like cloud and
    asks for fewer events.
    """
    monkeypatch.setattr("app.agents.briefs.brief_budget", lambda: _LOCAL_BUDGET)
    payload = MarketIntelligenceInput(
        as_of=_now(),
        news_items=[
            NewsItemInput(
                headline=f"Wire {i}",
                source="ibkr",
                published_at=_now(),
                symbols=["SPY"],
            )
            for i in range(63)
        ],
        allowlist=["SPY"],
        portfolio_symbols=[],
    )
    text = market_intelligence_brief(payload)
    assert text.count("Wire ") == _LOCAL_BUDGET.news
    assert '"n_news":63' in text
    assert "<=6 market_events" in text


def test_quant_brief_uses_bar_table_not_full_dump() -> None:
    payload = QuantStrategistInput(
        as_of=_now(),
        vix=16.2,
        index_bars=[
            BarSnapshot(symbol="SPY", last=500.0, rsi_14=55.0, sma_50=490.0, sma_200=480.0)
        ],
        symbol_bars=[BarSnapshot(symbol="NVDA", last=120.0, rsi_14=62.0, atr_14=3.1)],
        watchlist=[{"symbol": "NVDA", "horizon": "day", "priority": 70, "thesis": "seed " * 40}],
    )
    text = quant_brief(payload)
    assert "QUESTION:" in text
    assert "NVDA" in text
    assert "seed " not in text
    assert "trace" not in text


def test_brief_budget_switches_with_runtime(monkeypatch) -> None:
    bars = [BarSnapshot(symbol=f"S{i}", last=10.0 + i) for i in range(50)]
    payload = QuantStrategistInput(as_of=_now(), symbol_bars=bars)

    monkeypatch.setattr("app.agents.briefs.brief_budget", lambda: _LOCAL_BUDGET)
    local = quant_brief(payload)
    assert "S49" in local
    assert "Decide now." in local

    monkeypatch.setattr("app.agents.briefs.brief_budget", lambda: _CLOUD_BUDGET)
    cloud = quant_brief(payload)
    assert "S39" in cloud
    assert "S40" not in cloud
    assert "Decide now." not in cloud
    assert "schema fields" in cloud


def test_cio_brief_summarizes_upstream_instead_of_nested_reports() -> None:
    mi = MarketIntelligenceOutput(
        timestamp=_now(),
        market_events=[
            MarketEvent(
                headline="CPI in line",
                source="bbg",
                published_at=_now(),
                importance=3,
                sentiment=Sentiment.NEUTRAL,
            )
        ],
        top_market_themes=["rates"],
        data_quality_score=0.7,
        conflicts=[],
        missing_information=[],
    )
    macro = MacroStrategistOutput(
        timestamp=_now(),
        market_regime=MarketRegime.NEUTRAL,
        confidence=0.5,
        bullish_factors=["curve"],
        bearish_factors=["cpi"],
        expected_sector_impact=[],
        invalidation_conditions=["hawkish surprise"],
        data_quality_score=0.6,
        conflicts=[],
    )
    quant = QuantStrategistOutput(
        timestamp=_now(),
        market_trend_state=TrendState.SIDEWAYS,
        market_momentum_state=MomentumState.STEADY,
        market_volatility_state=VolatilityState.NORMAL,
        market_breadth_state=BreadthState.MIXED,
        market_liquidity_state=LiquidityState.NORMAL,
        symbol_views=[],
        data_quality_score=0.8,
        conflicts=[],
    )
    risk = RiskManagerOutput(
        timestamp=_now(),
        overall_verdict=RiskVerdict.APPROVED,
        hard_vetoes=[],
        soft_warnings=[],
        trade_adjustments=[],
        halt_new_trades=False,
        cash_pct=70.0,
        gross_exposure_pct=30.0,
    )
    devil = DevilsAdvocateOutput(
        timestamp=_now(),
        strongest_reason_thesis_is_wrong="priced in",
        information_already_in_price=True,
        information_already_in_price_rationale="headline gap",
        opposing_market_scenario="fade",
        prefer_no_trade=False,
        prefer_no_trade_rationale="risk ok",
        challenge_score=0.4,
    )
    payload = CIOInput(
        as_of=_now(),
        market_intelligence=mi,
        macro=macro,
        quant=quant,
        risk=risk,
        devil=devil,
        portfolio_cash_pct=70.0,
        positions=[
            PositionSnapshot(
                symbol="BHP",
                quantity=10,
                market_value=1000,
                cost_basis=900,
                unrealized_pnl=100,
                sector="Unknown",
                weight_pct=10.0,
                venue="AU",
            )
        ],
        allowlist=["SPY"],
        recent_lessons=[
            {"s": "QQQ", "h": "scalp", "n": 3, "wr": 0.33, "pnl": -3.0, "sig": "negative"}
        ],
    )
    text = cio_brief(payload)
    assert "QUESTION:" in text
    assert "BHP" in text
    assert "lessons" in text
    assert "QQQ" in text
    assert "market_events" not in text
    assert "prompt_sha256" not in text
    assert CIOAgent().build_user_prompt(payload) == text


def test_macro_devil_risk_briefs_start_with_question() -> None:
    macro_in = MacroStrategistInput(
        as_of=_now(),
        macro=MacroSnapshotInput(as_of=_now(), cpi_yoy=2.5, us_10y_yield=4.1, us_2y_yield=3.8),
    )
    assert macro_brief(macro_in).startswith("QUESTION:")
    devil_in = DevilsAdvocateInput(
        as_of=_now(),
        proposed_theses=[ProposedThesis(symbol="SPY", direction="long", summary="trend")],
    )
    assert "prefer_no_trade" in devil_brief(devil_in)
    risk_in = RiskManagerInput(
        as_of=_now(),
        portfolio=PortfolioStateInput(
            as_of=_now(),
            equity=1000,
            cash=700,
            cash_pct=70,
            gross_exposure_pct=30,
        ),
    )
    text = risk_brief(risk_in, {"trades": []})
    assert text.startswith("QUESTION:")
    assert "engine" in text


def test_mi_agent_uses_brief() -> None:
    payload = MarketIntelligenceInput(as_of=_now(), news_items=[], allowlist=["SPY"])
    text = MarketIntelligenceAgent().build_user_prompt(payload)
    assert text.startswith("QUESTION:")


def test_universe_brief_is_industry_then_working_set() -> None:
    from app.schemas.universe_manager import UniverseManagerInput

    text = universe_brief(
        UniverseManagerInput(
            as_of=_now(),
            current_watchlist=[
                {"symbol": "BHP", "horizon": "short", "priority": 80, "status": "active"},
                {"symbol": "PLTR", "horizon": "short", "priority": 70, "status": "active"},
            ],
            holdings=["BHP"],
            seed_pool=["SPY", "BHP"],
            candidate_pool=["PLTR", "CSL"],
            enabled_venues=["US", "AU"],
            watchlist_limit=40,
            focus_limit=10,
            market_regime="risk_on",
            themes=["resources"],
        )
    )
    assert text.startswith("QUESTION:")
    assert "Python already reconstituted" in text
    assert "membership_counts" in text
    assert "watch_by_sector" in text
    assert "working" in text
    assert "PLTR" in text
    assert "BHP" in text


def test_universe_brief_stays_small_with_full_membership() -> None:
    from app.schemas.universe_manager import UniverseManagerInput

    pool = [f"S{i:03d}" for i in range(500)]
    watch = [
        {"symbol": sym, "horizon": "short", "priority": 50, "status": "active"} for sym in pool[:40]
    ]
    text = universe_brief(
        UniverseManagerInput(
            as_of=_now(),
            current_watchlist=watch,
            holdings=["S000"],
            seed_pool=["SPY"],
            candidate_pool=pool,
            enabled_venues=["US"],
            watchlist_limit=40,
            focus_limit=10,
            recent_outcomes={
                "lookback_days": 90,
                "by_symbol": [
                    {
                        "symbol": f"S{i:03d}",
                        "horizon": "day",
                        "trade_count": 4,
                        "win_rate": 0.5,
                        "expectancy": 0.1,
                        "total_pnl": 1.0,
                        "signal": "positive",
                    }
                    for i in range(80)
                ],
                "by_horizon": {"day": {"trade_count": 80, "win_rate": 0.5}},
            },
        )
    )
    assert "membership_counts" in text
    assert "S499" not in text
    assert len(text) < 8000
