"""Fixture fundamentals must not feed MI analysis on a live tape.

Stub earnings/SEC providers exist for offline fixture mode. On a live IBKR
session the same canned prints ("Q2 EPS 1.25", fake 8-Ks) would flow into the
Market Intelligence analyst as if they were facts — the macro fixture is
already excluded from regime on the same principle. These tests pin the MI
guard: fixture summaries are dropped when the tape is live, and kept in
fixture mode.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from app.agents.pipeline import AgentPipeline
from app.core.config import Settings
from app.schemas.market_intelligence import MarketIntelligenceInput, MarketIntelligenceOutput
from app.schemas.risk_manager import PortfolioStateInput
from app.services.collection import CollectionBundle
from app.services.normalize import NormalizedMacroSnapshot, NormalizedMarketSnapshot

NOW = datetime(2026, 12, 12, 4, 0, tzinfo=UTC)


def _market(provider: str) -> NormalizedMarketSnapshot:
    return NormalizedMarketSnapshot(
        symbol="SPY",
        as_of=NOW,
        provider=provider,
        last=560.0,
        open=558.0,
        high=562.0,
        low=557.0,
        volume=1e7,
        avg_volume_20d=5e7,
        atr_14=8.0,
        rsi_14=55.0,
        sma_20=555.0,
        sma_50=550.0,
        sma_200=520.0,
        bid=559.9,
        ask=560.1,
        spread_bps=3.5,
        premarket_change_pct=0.2,
        gap_pct=0.1,
        vix=16.0,
        raw_payload={},
        freshness_score=0.95,
        quality_score=0.9,
    )


def _bundle(provider: str) -> CollectionBundle:
    return CollectionBundle(
        workflow_id=uuid4(),
        collected_at=NOW,
        news=[],
        markets=[_market(provider)],
        macro=NormalizedMacroSnapshot(
            as_of=NOW,
            provider="stub",
            fed_funds_rate=5.25,
            cpi_yoy=2.8,
            pce_yoy=2.5,
            unemployment_rate=4.1,
            gdp_growth_q_o_q=2.0,
            us_10y_yield=4.2,
            us_2y_yield=4.0,
            dxy=104.0,
            wti_oil=78.0,
            gold=2300.0,
            hy_credit_spread_bps=310.0,
            notes=[],
            raw_payload={},
            freshness_score=0.9,
            quality_score=0.85,
        ),
        earnings=[
            {
                "symbol": "NVDA",
                "report_date": NOW.isoformat(),
                "period": "Q2",
                "eps_actual": 1.25,
                "eps_estimate": 1.10,
                "provider": "stub",
            }
        ],
        filings=[
            {
                "symbol": "AAPL",
                "form_type": "8-K",
                "filed_at": NOW.isoformat(),
                "title": "Stub filing",
                "provider": "stub",
            }
        ],
        aggregate_quality=0.9,
    )


class _StubLLM:
    """Schema-valid JSON producer so chat agents attempt then fall back offline."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete_json(self, *args: object, **kwargs: object) -> Any:
        import json as _json

        from app.services.llm import LLMResponse

        self.calls += 1
        return LLMResponse(content=_json.dumps({}), model="stub", raw={})


@pytest.mark.asyncio
async def test_fixture_fundamentals_excluded_on_live_tape(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(app_env="test", llm_runtime="local")
    pipeline = AgentPipeline(settings=settings, llm=_StubLLM())

    captured: list[MarketIntelligenceInput] = []
    real_run = pipeline.mi.run

    async def spy_run(payload: MarketIntelligenceInput) -> MarketIntelligenceOutput:
        captured.append(payload)
        return await real_run(payload)

    pipeline.mi.run = spy_run  # type: ignore[method-assign]

    result = await pipeline.run_from_collection(
        _bundle("ibkr"),
        portfolio=PortfolioStateInput(
            as_of=NOW,
            equity=25_000,
            cash=20_000,
            cash_pct=80,
            gross_exposure_pct=20,
        ),
        proposed_trades=[],
    )
    assert result is not None
    assert captured, "MI agent never ran"
    assert captured[0].earnings_summaries == []
    assert captured[0].sec_filings == []


@pytest.mark.asyncio
async def test_fixture_fundamentals_kept_in_fixture_mode() -> None:
    settings = Settings(app_env="test", llm_runtime="local")
    pipeline = AgentPipeline(settings=settings, llm=_StubLLM())
    captured: list[MarketIntelligenceInput] = []

    real_run = pipeline.mi.run

    async def spy_run(payload: MarketIntelligenceInput) -> MarketIntelligenceOutput:
        captured.append(payload)
        return await real_run(payload)

    pipeline.mi.run = spy_run  # type: ignore[method-assign]

    await pipeline.run_from_collection(
        _bundle("stub"),
        portfolio=PortfolioStateInput(
            as_of=NOW,
            equity=25_000,
            cash=20_000,
            cash_pct=80,
            gross_exposure_pct=20,
        ),
        proposed_trades=[],
    )
    assert captured
    assert len(captured[0].earnings_summaries) == 1
    assert captured[0].earnings_summaries[0]["symbol"] == "NVDA"
    assert len(captured[0].sec_filings) == 1
    assert captured[0].sec_filings[0]["provider"] == "stub"


def test_is_fixture_summary_covers_dicts_and_objects() -> None:
    from app.agents.pipeline import _is_fixture_summary
    from app.collectors.base import RawEarningsEvent

    assert _is_fixture_summary({"provider": "stub"})
    assert _is_fixture_summary({"provider": "FIXTURE"})
    assert not _is_fixture_summary({"provider": "newsapi"})
    assert not _is_fixture_summary({})
    event = RawEarningsEvent(
        symbol="NVDA",
        report_date=datetime.now(UTC),
        provider="stub",
        eps_actual=1.25,
        eps_estimate=1.10,
    )
    assert _is_fixture_summary(event)
    assert _is_fixture_summary(event, "provider")
    assert not _is_fixture_summary(object(), "missing_provider")
