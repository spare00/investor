"""Historical analysis uses one availability clock and bounded account marks."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models import PortfolioSnapshot, PortfolioValuationRecord
from app.performance.service import PerformanceService
from app.performance.valuation_store import CANONICAL_PORTFOLIO_ID, CANONICAL_VALUATION_KIND


@pytest_asyncio.fixture
async def session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as value:
        yield value
    await engine.dispose()


def snapshot(at: datetime, equity: float) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        as_of=at, equity=equity, cash=equity, cash_pct=1.0, gross_exposure_pct=0.0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("canonical", [False, True])
async def test_cutoff_excludes_later_valuation_and_latest_account_state(
    session: AsyncSession,
    canonical: bool,
) -> None:
    start = datetime(2026, 10, 1, tzinfo=UTC)
    cutoff = start + timedelta(days=1)
    session.add_all(
        [snapshot(start, 100), snapshot(cutoff, 110), snapshot(cutoff + timedelta(days=1), 999)]
    )
    if canonical:
        for at, value in ((start, 100), (cutoff, 110), (cutoff + timedelta(days=1), 999)):
            session.add(
                PortfolioValuationRecord(
                    portfolio_id=CANONICAL_PORTFOLIO_ID,
                    valuation_kind=CANONICAL_VALUATION_KIND,
                    as_of=at,
                    equity=value,
                    cash=value,
                )
            )
    await session.flush()
    svc = PerformanceService(session, settings=Settings(app_env="test"), analysis_as_of=cutoff)
    svc._benchmark_alignment = AsyncMock(return_value=None)
    curve = await svc._equity_curve(start, cutoff + timedelta(days=10))
    assert [value for _, value in curve] == [100, 110]
    result = await svc.portfolio_summary(start, cutoff + timedelta(days=10))
    assert result["valuation"]["equity"] == 110
    # A historical requested end is a second bound, even if the cutoff is newer.
    earlier = await svc.portfolio_summary(start, start)
    assert earlier["valuation"]["equity"] == 100


@pytest.mark.asyncio
async def test_recalculation_freezes_section_cutoff_and_reports_runtime_separately() -> None:
    start = datetime(2026, 10, 1, tzinfo=UTC)
    cutoff = start + timedelta(days=1)
    svc = PerformanceService(
        AsyncMock(spec=AsyncSession), settings=Settings(app_env="test"), analysis_as_of=cutoff
    )
    for name in (
        "portfolio_summary",
        "returns_summary",
        "risk_summary",
        "drawdowns",
        "trade_metrics",
    ):
        setattr(svc, name, AsyncMock(return_value={}))
    result = await svc.recalculate(start, cutoff + timedelta(days=1))
    assert result["analysis_as_of"] == cutoff.isoformat()
    assert result["effective_period_end"] == cutoff.isoformat()
    for name in (
        "portfolio_summary",
        "returns_summary",
        "risk_summary",
        "drawdowns",
        "trade_metrics",
    ):
        assert getattr(svc, name).call_args.args == (start, cutoff)
    assert result["reproducibility"]["historical_broker_environment"] == "UNVERIFIED"
    assert result["reproducibility"]["fixed_input_replay"] == "NOT_CAPTURED"


def test_naive_cutoff_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone"):
        PerformanceService(AsyncMock(spec=AsyncSession), analysis_as_of=datetime(2026, 10, 1))


@pytest.mark.asyncio
async def test_statement_and_session_selection_share_the_frozen_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 10, 1, 20, 5, tzinfo=UTC)
    cutoff = start + timedelta(days=1)
    spy = AsyncMock(return_value=(None, {"status": "UNAVAILABLE"}))
    monkeypatch.setattr("app.performance.service.interval_statement", spy)
    svc = PerformanceService(AsyncMock(spec=AsyncSession), analysis_as_of=cutoff)
    curve = [(start, 100.0), (cutoff, 101.0)]
    await svc._statement_evidence(curve)
    assert spy.call_args.kwargs["as_of"] == cutoff
    assert svc._completed_daily_series(curve)["metadata"]["now"] == cutoff.isoformat()
