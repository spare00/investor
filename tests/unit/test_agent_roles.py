"""Python vs LLM ownership and per-agent local context/model."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.agents.quant_strategist import QuantStrategistAgent
from app.agents.risk_manager import RiskManagerAgent
from app.agents.roles import ROLES, role_for, roles_snapshot
from app.core.config import Settings
from app.schemas.common import AgentName, Sentiment
from app.schemas.quant_strategist import BarSnapshot, QuantStrategistInput
from app.schemas.risk_manager import PortfolioStateInput, RiskManagerInput
from app.services.llm import StubLLMClient

NOW = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)


def test_every_agent_has_a_role() -> None:
    assert set(ROLES) == set(AgentName)


def test_local_skips_quant_and_risk_only() -> None:
    local = Settings(llm_runtime="local", llm_api_key=None)
    cloud = Settings(
        llm_runtime="cloud",
        llm_base_url="https://api.openai.com/v1",
        llm_api_key=None,
    )
    skipped = {name for name, role in ROLES.items() if role.skip_llm(local)}
    assert skipped == {AgentName.QUANT_STRATEGIST, AgentName.RISK_MANAGER}
    assert not any(role.skip_llm(cloud) for role in ROLES.values())


def test_local_cio_uses_8k_decision_slot_capped_by_settings() -> None:
    settings = Settings(
        llm_runtime="local",
        llm_api_key=None,
        llm_local_model="qwen2.5:14b-ctx",
        llm_local_fast_model="qwen2.5:7b",
        llm_local_num_ctx=8192,
        llm_local_max_tokens=800,
    )
    cio = role_for(AgentName.CIO)
    mi = role_for(AgentName.MARKET_INTELLIGENCE)
    assert cio.model_name(settings) == "qwen2.5:14b-ctx"
    assert mi.model_name(settings) == "qwen2.5:7b"
    assert cio.num_ctx_for(settings) == 8192
    assert mi.num_ctx_for(settings) == 8192
    assert cio.max_tokens_for(settings) == 700
    assert mi.max_tokens_for(settings) == 700


def test_roles_snapshot_marks_python_vs_ai() -> None:
    settings = Settings(llm_runtime="local", llm_api_key=None)
    snap = roles_snapshot(settings)
    assert snap["quant_strategist"]["skip_llm"] is True
    assert "OHLCV" in snap["quant_strategist"]["python_owns"]
    assert snap["cio"]["skip_llm"] is False
    assert snap["cio"]["model_slot"] == "decision"
    assert snap["universe_manager"]["timeout_seconds"] == 600
    assert snap["cio"]["timeout_seconds"] == 180
    assert snap["universe_manager"]["repair_attempts"] == 2
    assert snap["cio"]["repair_attempts"] == 1


def test_weekend_universe_gets_longer_local_timeout_and_repair() -> None:
    local = Settings(llm_runtime="local", llm_api_key=None)
    univ = role_for(AgentName.UNIVERSE_MANAGER)
    cio = role_for(AgentName.CIO)
    assert univ.timeout_seconds_for(local) == 600
    assert cio.timeout_seconds_for(local) == 180
    assert univ.repair_attempts_for(local) == 2
    assert cio.repair_attempts_for(local) == 1
    assert local.universe_refresh_job_timeout_seconds == 1_800


@pytest.mark.asyncio
async def test_local_quant_never_calls_llm() -> None:
    settings = Settings(llm_runtime="local", llm_api_key=None)
    stub = StubLLMClient(payload={})
    out = await QuantStrategistAgent(llm=stub, settings=settings).run(
        QuantStrategistInput(
            as_of=NOW,
            symbol_bars=[
                BarSnapshot(symbol="BHP", last=42.0, sma_50=40.0, sma_200=38.0, rsi_14=58.0)
            ],
        )
    )
    assert stub.calls == []
    assert out.trace.model_name == "python-rules"
    assert out.symbol_views


@pytest.mark.asyncio
async def test_local_risk_never_calls_llm() -> None:
    settings = Settings(llm_runtime="local", llm_api_key=None)
    stub = StubLLMClient(payload={})
    out = await RiskManagerAgent(llm=stub, settings=settings).run(
        RiskManagerInput(
            as_of=NOW,
            portfolio=PortfolioStateInput(
                as_of=NOW,
                equity=25_000,
                cash=20_000,
                cash_pct=80,
                gross_exposure_pct=20,
            ),
            proposed_trades=[],
        )
    )
    assert stub.calls == []
    assert out.trace.model_name == "risk-engine"
    assert "Python risk engine" in (out.soft_warnings or [""])[0]


@pytest.mark.asyncio
async def test_local_pipeline_quant_and_risk_are_python() -> None:
    from uuid import uuid4

    from app.agents import AgentPipeline
    from app.services.collection import CollectionBundle
    from app.services.normalize import (
        NormalizedMacroSnapshot,
        NormalizedMarketSnapshot,
        NormalizedNews,
    )

    settings = Settings(llm_runtime="local", llm_api_key=None)
    stub = StubLLMClient(payload={})
    collection = CollectionBundle(
        workflow_id=uuid4(),
        collected_at=NOW,
        news=[
            NormalizedNews(
                provider="stub",
                external_id="1",
                headline="Fed patience",
                headline_hash="abc",
                source="Reuters",
                url=None,
                published_at=NOW,
                collected_at=NOW,
                symbols=["SPY"],
                category="fed",
                raw_payload={},
                freshness_score=0.9,
                quality_score=0.9,
            )
        ],
        markets=[
            NormalizedMarketSnapshot(
                symbol="SPY",
                as_of=NOW,
                provider="stub",
                last=560,
                open=558,
                high=562,
                low=557,
                volume=1e7,
                avg_volume_20d=5e7,
                atr_14=8,
                rsi_14=55,
                sma_20=555,
                sma_50=550,
                sma_200=520,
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
        ],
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
        aggregate_quality=0.9,
    )
    result = await AgentPipeline(settings=settings, llm=stub).run_from_collection(
        collection,
        portfolio=PortfolioStateInput(
            as_of=NOW,
            equity=25_000,
            cash=20_000,
            cash_pct=80,
            gross_exposure_pct=20,
        ),
        proposed_trades=[],
    )
    assert result.quant.trace.model_name == "python-rules"
    assert result.risk.trace.model_name == "risk-engine"
    # MI + Macro + Devil + CIO only (Quant/Risk skipped). Local: one attempt each.
    assert len(stub.calls) == 4
    window = str(settings.llm_local_num_ctx)
    assert stub.calls[0]["num_ctx"] == window
    assert stub.calls[-1]["num_ctx"] == window
    assert stub.calls[-1]["max_tokens"] == "700"
    assert stub.calls[-1]["timeout_seconds"] == "180"


def test_cloud_decision_roles_keep_a_quality_budget() -> None:
    cloud = Settings(
        llm_runtime="cloud",
        llm_base_url="https://api.openai.com/v1",
        llm_model="gpt-5.4-nano",
        llm_api_key=None,
        llm_max_tokens=4096,
        llm_timeout_seconds=60,
        llm_cloud_decision_timeout_seconds=180,
    )
    quant = role_for(AgentName.QUANT_STRATEGIST)
    cio = role_for(AgentName.CIO)
    mi = role_for(AgentName.MARKET_INTELLIGENCE)
    assert quant.skip_llm(cloud) is False
    assert quant.max_tokens_for(cloud) == 4096
    assert cio.max_tokens_for(cloud) == 4096
    # gpt-5 reasoning shares the completion cap, so fast roles cannot stay at 1024.
    assert mi.max_tokens_for(cloud) == 4096
    mini = Settings(
        llm_runtime="cloud",
        llm_base_url="https://api.openai.com/v1",
        llm_model="gpt-4o-mini",
        llm_api_key=None,
        llm_max_tokens=4096,
    )
    assert role_for(AgentName.MARKET_INTELLIGENCE).max_tokens_for(mini) == 1024
    assert quant.timeout_seconds_for(cloud) == 180
    assert mi.timeout_seconds_for(cloud) == 60
    assert quant.repair_attempts_for(cloud) == 2
    assert cloud.effective_job_action_timeout_seconds() == 900


@pytest.mark.asyncio
async def test_cloud_llm_failure_does_not_use_local_rules() -> None:
    from app.agents.base import AgentExecutionError
    from app.agents.market_intelligence import MarketIntelligenceAgent
    from app.schemas.market_intelligence import MarketIntelligenceInput
    from app.services.llm import LLMError

    class Boom(StubLLMClient):
        async def complete_json(self, **kwargs):  # type: ignore[no-untyped-def]
            raise LLMError("down")

    payload = MarketIntelligenceInput(as_of=NOW)
    local = Settings(llm_runtime="local", llm_api_key=None)
    local_out = await MarketIntelligenceAgent(llm=Boom(), settings=local).run(payload)
    assert local_out.trace.model_name == "fallback-rules"

    cloud = Settings(
        llm_runtime="cloud",
        llm_base_url="https://api.openai.com/v1",
        llm_model="gpt-5.4-nano",
        llm_api_key=None,
    )
    with pytest.raises(AgentExecutionError):
        await MarketIntelligenceAgent(llm=Boom(), settings=cloud).run(payload)


@pytest.mark.asyncio
async def test_truncated_llm_output_is_salvaged_not_dropped() -> None:
    """A local model cut mid-string by its token cap keeps its complete events.

    Before the salvager this JSON failed to parse, the agent fell back to
    fallback-rules, and every wire-level analysis was lost. The complete
    prefix must survive as a real MI output.
    """
    from app.agents.market_intelligence import MarketIntelligenceAgent
    from app.schemas.market_intelligence import MarketIntelligenceInput
    from app.services.llm import LLMResponse

    class Truncated(StubLLMClient):
        async def complete_json(self, **kwargs):  # type: ignore[no-untyped-def]
            await super().complete_json(**kwargs)
            return LLMResponse(
                content=(
                    '{"events": [{"headline": "Fed holds", "source": "wsj",'
                    ' "published_at": "2026-08-03T12:00:00+00:00", "symbols": ["SPY"],'
                    ' "importance": 4, "sentiment": "neutral"},'
                    ' {"headline": "CPI cools", "source": "wsj",'
                    ' "published_at": "2026-08-03T12:05:00+00:00", "symbols": ["QQQ"],'
                    ' "importance": 3, "sentiment": "pos'
                ),
                model="qwen2.5:14b-ctx",
                raw={},
            )

    payload = MarketIntelligenceInput(as_of=NOW)
    settings = Settings(llm_runtime="local", llm_api_key=None)
    out = await MarketIntelligenceAgent(llm=Truncated(), settings=settings).run(payload)
    assert out.trace.model_name != "fallback-rules"
    assert len(out.market_events) == 2
    assert out.market_events[0].headline == "Fed holds"
    assert out.market_events[1].sentiment is Sentiment.NEUTRAL  # sanitized default
