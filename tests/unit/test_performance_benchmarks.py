"""Operational performance must not fall back to development benchmark fixtures."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.config import AppEnv, Settings
from app.core.database import Base
from app.models import BenchmarkSnapshotRecord
from app.performance.benchmark_evidence import BenchmarkEvidencePoint
from app.performance.service import PerformanceService


def benchmark_provenance(at: datetime, value: float) -> dict:
    return BenchmarkEvidencePoint(
        schema_version=1,
        symbol="SPY",
        series_id="SPY_AUD_TOTAL_RETURN_V1",
        provider="ibkr",
        source_document_sha256="a" * 64,
        as_of=at,
        available_at=at,
        native_currency="AUD",
        native_close=value,
        native_total_return_index=value,
        return_basis="TOTAL_RETURN_REINVESTED",
        reporting_currency="AUD",
        aud_per_native_unit=1.0,
        fx_as_of=at,
        fx_available_at=at,
        fx_source="same_currency",
        conversion_quality="ACTUAL",
    ).model_dump(mode="json")


@pytest_asyncio.fixture
async def session() -> AsyncGenerator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


@pytest.mark.asyncio
async def test_benchmark_alignment_requires_persisted_marks(session: AsyncSession) -> None:
    svc = PerformanceService(session, settings=Settings(app_env=AppEnv.TEST))
    start = datetime(2026, 10, 1, tzinfo=UTC)
    curve = [(start, 100.0), (start + timedelta(days=1), 101.0)]
    assert await svc._benchmark_alignment("SPY", curve) is None

    session.add_all(
        [
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=start,
                price=500.0,
                adjusted_close=500.0,
                total_return_index=500.0,
                provenance=benchmark_provenance(start, 500.0),
                source="ibkr",
            ),
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=start + timedelta(days=1),
                price=505.0,
                adjusted_close=505.0,
                total_return_index=505.0,
                provenance=benchmark_provenance(start + timedelta(days=1), 505.0),
                source="ibkr",
            ),
        ]
    )
    await session.flush()
    aligned = await svc._benchmark_alignment("SPY", curve)
    assert aligned is not None
    assert aligned["source"] == "benchmark_snapshots"
    assert aligned["provider_sources"] == ["ibkr"]


@pytest.mark.asyncio
async def test_persisted_fixture_is_not_runtime_evidence(session: AsyncSession) -> None:
    start = datetime(2026, 10, 1, tzinfo=UTC)
    for offset in (0, 1):
        session.add(
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=start + timedelta(days=offset),
                price=100.0 + offset,
                source="fixture",
            )
        )
    await session.flush()
    svc = PerformanceService(session, settings=Settings(app_env=AppEnv.TEST))
    assert (
        await svc._benchmark_alignment("SPY", [(start, 100.0), (start + timedelta(days=1), 101.0)])
        is None
    )


@pytest.mark.asyncio
async def test_relative_returns_do_not_mix_index_and_price_scales(session: AsyncSession) -> None:
    start = datetime(2026, 10, 1, tzinfo=UTC)
    session.add_all(
        [
            BenchmarkSnapshotRecord(
                symbol="SPY", as_of=start, price=500.0, total_return_index=100.0, source="ibkr"
            ),
            BenchmarkSnapshotRecord(
                symbol="SPY", as_of=start + timedelta(days=1), price=505.0, source="ibkr"
            ),
        ]
    )
    await session.flush()
    svc = PerformanceService(session, settings=Settings(app_env=AppEnv.TEST))
    assert (
        await svc._benchmark_alignment("SPY", [(start, 100.0), (start + timedelta(days=1), 101.0)])
        is None
    )


@pytest.mark.asyncio
async def test_runtime_compares_identical_intervals_and_periods(session: AsyncSession) -> None:
    friday = datetime(2024, 1, 5, 21, 5, tzinfo=UTC)
    tuesday = friday + timedelta(days=4)
    for at, value in [
        (friday - timedelta(days=1), 50.0),
        (friday, 100.0),
        (friday + timedelta(days=3), 110.0),
        (tuesday, 121.0),
    ]:
        session.add(
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=at,
                price=value,
                total_return_index=value,
                source="ibkr",
                provenance=benchmark_provenance(at, value),
            )
        )
    await session.flush()
    svc = PerformanceService(session, settings=Settings(app_env=AppEnv.TEST))
    curve = [(friday, 100.0), (tuesday, 121.0)]
    svc._equity_curve = AsyncMock(return_value=curve)
    svc._statement_evidence = AsyncMock(return_value=(None, {"reporting_currency": "AUD"}))
    result = await svc.returns_summary(friday - timedelta(days=1), tuesday)
    assert result["active_return"].value == pytest.approx(0.0)
    alignment = await svc._benchmark_alignment("SPY", curve)
    assert alignment is not None
    assert alignment["aligned_returns"][0][1] == pytest.approx(0.21)
    assert alignment["period_return"].value == pytest.approx(0.21)
    assert alignment["period_return"].period_start == friday


@pytest.mark.asyncio
async def test_utc_saturday_observation_uses_friday_session_benchmark(
    session: AsyncSession,
) -> None:
    thursday = datetime(2025, 1, 2, 21, 5, tzinfo=UTC)
    friday_close = datetime(2025, 1, 3, 21, 0, tzinfo=UTC)
    saturday_mark = datetime(2025, 1, 4, 0, 5, tzinfo=UTC)
    for at, value in [(thursday, 100.0), (friday_close, 121.0)]:
        session.add(
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=at,
                price=value,
                total_return_index=value,
                source="ibkr",
                provenance=benchmark_provenance(at, value),
            )
        )
    await session.flush()
    svc = PerformanceService(
        session,
        settings=Settings(
            app_env=AppEnv.TEST,
            performance_close_window_minutes=360,
        ),
    )
    svc._equity_curve = AsyncMock(return_value=[(thursday, 100.0), (saturday_mark, 121.0)])
    svc._statement_evidence = AsyncMock(return_value=(None, {"reporting_currency": "AUD"}))
    result = await svc.returns_summary(thursday, saturday_mark)
    assert result["active_return"].value == pytest.approx(0.0)
    assert result["benchmark_alignment"]["portfolio_session_dates"] == ["2025-01-02", "2025-01-03"]
    assert result["benchmark_alignment"]["aligned_returns"][0][0] == saturday_mark


@pytest.mark.asyncio
async def test_price_only_legacy_rows_are_not_aud_total_return_evidence(
    session: AsyncSession,
) -> None:
    start = datetime(2024, 1, 2, 21, 5, tzinfo=UTC)
    for offset, value in [(0, 500.0), (1, 505.0)]:
        session.add(
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=start + timedelta(days=offset),
                price=value,
                adjusted_close=value,
                source="ibkr",
            )
        )
    await session.flush()
    svc = PerformanceService(session, settings=Settings(app_env=AppEnv.TEST))
    assert (
        await svc._benchmark_alignment("SPY", [(start, 100.0), (start + timedelta(days=1), 101.0)])
        is None
    )


@pytest.mark.asyncio
async def test_unknown_portfolio_currency_disables_relative_performance(
    session: AsyncSession,
) -> None:
    start = datetime(2024, 1, 2, 21, 5, tzinfo=UTC)
    for offset, value in [(0, 100.0), (1, 101.0)]:
        at = start + timedelta(days=offset)
        session.add(
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=at,
                price=value,
                total_return_index=value,
                source="ibkr",
                provenance=benchmark_provenance(at, value),
            )
        )
    await session.flush()
    svc = PerformanceService(session, settings=Settings(app_env=AppEnv.TEST))
    svc._equity_curve = AsyncMock(return_value=[(start, 100.0), (start + timedelta(days=1), 101.0)])
    result = await svc.returns_summary(start, start + timedelta(days=1))
    assert result["active_return"] is None
    assert result["excess_return"] is None
    assert (
        result["benchmark_alignment"]["currency_alignment"] == "BENCHMARK_AUD_PORTFOLIO_UNVERIFIED"
    )
