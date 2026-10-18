from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.core.scheduler as scheduler
from app.core.config import Settings
from app.core.database import Base
from app.execution.position_manager import PositionManager
from app.intraday.agents import IntradayAgentService
from app.models import IntradayAnalysisRun, OrderIntent
from app.schemas.risk_manager import PortfolioStateInput
from app.services.collection import CollectionBundle, DataCollectionService
from app.universe.service import UniverseService


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


@pytest.mark.asyncio
async def test_scheduler_dispatches_fake_choice_from_runtime_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        app_env="test",
        llm_runtime="cloud",
        llm_api_key=None,
        intraday_operation_mode="PAPER_AUTOMATED",
    )
    monkeypatch.setattr(scheduler, "get_settings", lambda: settings)
    calls: list[dict] = []

    class ServiceStub:
        async def evaluate_intraday(self, **kwargs: object) -> None:
            calls.append(kwargs)

    await scheduler._run_job_action(ServiceStub(), "intraday_eval", "2026-08-03")

    assert settings.scheduler_uses_fake_llm() is True
    assert calls == [{"session_date": "2026-08-03", "trigger": "interval", "fake_llm": True}]


@pytest.mark.asyncio
async def test_cloud_fake_fails_closed_in_paper_automated_intraday(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        app_env="test",
        llm_runtime="cloud",
        llm_base_url="https://api.openai.com/v1",
        llm_api_key=None,
        trading_mode="paper",
        broker_provider="mock",
        broker_environment="paper",
        intraday_operation_mode="PAPER_AUTOMATED",
        enable_intraday_agent_reanalysis=True,
        enable_broker_orders=True,
        enable_automated_execution=True,
        require_manual_order_approval=False,
    )

    async def _portfolio_state(_manager: PositionManager) -> PortfolioStateInput:
        return PortfolioStateInput(
            as_of=datetime.now(UTC),
            equity=100_000.0,
            cash=100_000.0,
            cash_pct=100.0,
            gross_exposure_pct=0.0,
        )

    async def _focus(_service: UniverseService, **_kwargs: object) -> dict:
        return {}

    async def _collect(
        _service: DataCollectionService,
        *,
        workflow_id=None,
        **_kwargs: object,
    ) -> CollectionBundle:
        return CollectionBundle(
            workflow_id=workflow_id or uuid4(),
            collected_at=datetime.now(UTC),
        )

    async def _entry_universe(_service: UniverseService, *, venue: str) -> list[str]:
        return ["SPY"]

    async def _horizons(_service: UniverseService) -> dict[str, str]:
        return {"SPY": "short"}

    async def _collection_universe(
        _service: UniverseService, *, holdings: list[str], venue: str
    ) -> list[str]:
        return ["SPY"]

    monkeypatch.setattr(PositionManager, "portfolio_state_input", _portfolio_state)
    monkeypatch.setattr(UniverseService, "build_session_focus", _focus)
    monkeypatch.setattr(UniverseService, "entry_universe", _entry_universe)
    monkeypatch.setattr(UniverseService, "horizon_by_symbol", _horizons)
    monkeypatch.setattr(UniverseService, "collection_universe", _collection_universe)
    monkeypatch.setattr(DataCollectionService, "collect_premarket", _collect)

    result = await IntradayAgentService(session, settings=settings).evaluate(fake_llm=True)

    assert settings.scheduler_uses_fake_llm() is True
    assert result["failed"] is True
    assert "empty JSON object" in result["error"]
    assert result["broker_orders_submitted"] is False
    run = (await session.execute(select(IntradayAnalysisRun))).scalar_one()
    assert run.status == "FAILED"
    assert (await session.execute(select(OrderIntent))).scalars().all() == []
