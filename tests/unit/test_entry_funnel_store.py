"""Real pipeline failures retain observations made before the failure."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.agents.pipeline import AgentPipeline
from app.collectors.base import RawMarketQuote
from app.core.config import Settings
from app.core.database import Base
from app.models import SystemEvent
from app.observability import entry_funnel as funnel
from app.observability.entry_funnel_store import funnel_report, persist_funnel_events
from app.schemas.risk_manager import PortfolioStateInput
from app.services.collection import CollectionBundle
from app.services.normalize import normalize_market_quote


@pytest.mark.asyncio
async def test_tradable_index_is_quant_candidate_and_counted_once_on_tape():
    now = datetime.now(UTC)
    pipeline = AgentPipeline(settings=Settings(app_env="test"))
    pipeline.mi.run = AsyncMock(return_value=None)
    pipeline.macro.run = AsyncMock(return_value=None)
    pipeline.quant.run = AsyncMock(side_effect=RuntimeError("stop_after_quant_input"))
    workflow = uuid4()
    collection = CollectionBundle(
        workflow_id=workflow,
        collected_at=now,
        markets=[
            normalize_market_quote(
                RawMarketQuote(symbol=symbol, as_of=now, provider="fixture", last=100)
            )
            for symbol in ("SPY", "QQQ", "NVDA")
        ],
    )
    portfolio = PortfolioStateInput(
        as_of=now, equity=10000, cash=10000, cash_pct=100, gross_exposure_pct=0
    )
    events = AsyncMock()
    with pytest.raises(RuntimeError, match="stop_after_quant_input"):
        await pipeline.run_from_collection(
            collection,
            portfolio=portfolio,
            entry_universe=["NVDA", "QQQ"],
            venue="US",
            event_sink=events,
        )
    payload = pipeline.quant.run.await_args.args[0]
    assert [bar.symbol for bar in payload.index_bars] == ["SPY", "QQQ"]
    assert [bar.symbol for bar in payload.symbol_bars] == ["QQQ", "NVDA"]
    tape = [
        row for call in events.await_args_list for row in call.args[0] if row["stage"] == "tape"
    ]
    assert [row["count"] for row in tape if row["symbol"] is None] == [3]
    assert sorted(row["symbol"] for row in tape if row["symbol"]) == ["NVDA", "QQQ", "SPY"]


@pytest.mark.asyncio
async def test_failed_pipeline_observations_are_persisted_without_inventing_later_stages():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        now = datetime.now(UTC)
        pipeline = AgentPipeline(settings=Settings(app_env="test"))
        pipeline.mi.run = AsyncMock(side_effect=RuntimeError("analysis_failed"))
        workflow = uuid4()
        invocation = str(uuid4())
        collection = CollectionBundle(workflow_id=workflow, collected_at=now)
        portfolio = PortfolioStateInput(
            as_of=now, equity=10000, cash=10000, cash_pct=100, gross_exposure_pct=0
        )
        with pytest.raises(RuntimeError, match="analysis_failed"):
            await pipeline.run_from_collection(
                collection,
                portfolio=portfolio,
                workflow_id=workflow,
                funnel_invocation_id=invocation,
                event_sink=lambda events: persist_funnel_events(session, events),
            )
        rows = list((await session.execute(select(SystemEvent))).scalars())
        assert {row.context["stage"] for row in rows} == {"collection", "universe", "horizon"}
        assert all(row.context["workflow_id"] == str(workflow) for row in rows)
        assert all(row.context["invocation_id"] == invocation for row in rows)
        assert (
            next(row for row in rows if row.context["stage"] == "horizon").context["status"]
            == "UNOBSERVED"
        )
        records = [row.context for row in rows]
        assert await persist_funnel_events(session, records) == 0
        report = await funnel_report(
            session,
            start=now - timedelta(seconds=1),
            end=datetime.now(UTC) + timedelta(seconds=1),
            limit=2,
        )
        assert report["truncated"]
        assert report["event_count"] == 2
        assert "fills" in report["not_yet_instrumented"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_upstream_screener_linkage_reports_workflow_and_exact_invocation():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        now = datetime.now(UTC)
        workflow = uuid4()
        screener_context = funnel.funnel_context(
            workflow_id=workflow, run_ref="universe_refresh:one", observed_at=now
        )
        pipeline_context = funnel.funnel_context(
            workflow_id=workflow, run_ref="pipeline:one", observed_at=now
        )
        events = [
            funnel.stage_event(
                screener_context,
                funnel.STAGE_UPSTREAM_SCREENER,
                funnel.STATUS_INPUT,
                reason="observed_bounded_candidate_population",
                count=2,
            ),
            funnel.stage_event(
                pipeline_context,
                funnel.STAGE_COLLECTION,
                funnel.STATUS_INPUT,
                reason="observed_population",
                count=1,
            ),
        ]
        await persist_funnel_events(session, [event.as_dict() for event in events])

        report = await funnel_report(
            session,
            start=now - timedelta(days=1),
            end=now + timedelta(days=1),
            limit=100,
        )

        assert report["upstream_screener"]["linked_to_entry_pipeline"] is True
        assert report["upstream_screener"]["linked_by_workflow_id"] is True
        assert report["upstream_screener"]["linked_by_invocation_id"] is False
        assert report["linkage_gaps"] == ["upstream_screener_to_entry_pipeline_invocation"]

        shared_invocation = str(uuid4())
        shared_workflow = uuid4()
        shared_screener = funnel.funnel_context(
            workflow_id=shared_workflow,
            invocation_id=shared_invocation,
            run_ref="universe_refresh:two",
            observed_at=now,
        )
        shared_pipeline = funnel.funnel_context(
            workflow_id=shared_workflow,
            invocation_id=shared_invocation,
            run_ref="pipeline:two",
            observed_at=now,
        )
        await persist_funnel_events(
            session,
            [
                funnel.stage_event(
                    shared_screener,
                    funnel.STAGE_UPSTREAM_SCREENER,
                    funnel.STATUS_INPUT,
                    reason="observed_bounded_candidate_population",
                    count=1,
                ).as_dict(),
                funnel.stage_event(
                    shared_pipeline,
                    funnel.STAGE_COLLECTION,
                    funnel.STATUS_INPUT,
                    reason="observed_population",
                    count=1,
                ).as_dict(),
            ],
        )
        exact_report = await funnel_report(
            session,
            start=now - timedelta(days=1),
            end=now + timedelta(days=1),
            limit=100,
        )
        assert exact_report["upstream_screener"]["linked_by_invocation_id"] is True
        assert exact_report["linkage_gaps"] == []
    await engine.dispose()


def test_validator_batch_result_reflects_returned_intents_even_if_candidates_passed(monkeypatch):
    from app.execution import validation
    from app.execution.safety_controls import TradingControls
    from app.risk import PortfolioRiskView
    from app.schemas.cio import CIODecision, SymbolActionPlan
    from app.schemas.common import MarketRegime, PortfolioAction, SymbolAction

    decision = CIODecision(
        timestamp=datetime.now(UTC),
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.BUY,
        cash_target_pct=50,
        risk_approval=True,
        symbol_actions=[
            SymbolActionPlan(
                symbol=symbol,
                action=SymbolAction.BUY,
                confidence=70,
                target_position_pct=5,
                stop_loss=95,
                thesis="entry",
                invalidation="below stop",
            )
            for symbol in ("QQQ", "SPY")
        ],
    )
    validator = validation.ExecutionValidator(controls=TradingControls())
    real_validate = validator._validate_plan

    def mixed(decision, plan, **kwargs):
        if plan.symbol == "SPY":
            return "SPY:test_entry_rejected"
        return real_validate(decision, plan, **kwargs)

    monkeypatch.setattr(validator, "_validate_plan", mixed)
    result = validator.validate(
        decision,
        portfolio=PortfolioRiskView(equity=100000, cash=100000, cash_pct=100, gross_exposure_pct=0),
        latest_prices={"QQQ": 100.0, "SPY": 100.0},
        data_quality_score=0.95,
        entry_universe={"QQQ", "SPY"},
    )
    assert not result.approved and not result.intents
    assert any(
        event["stage"] == funnel.STAGE_VALIDATOR_CANDIDATE
        and event["symbol"] == "QQQ"
        and event["status"] == "PASS"
        for event in result.funnel_events
    )
    final = [
        event for event in result.funnel_events if event["stage"] == funnel.STAGE_VALIDATOR_RESULT
    ]
    assert final[-1]["status"] == "DROP" and final[-1]["count"] == 0
