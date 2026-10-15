"""Operational performance must not fall back to development benchmark fixtures."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.config import AppEnv, Settings
from app.core.database import Base
from app.models import BenchmarkSnapshotRecord
from app.performance.service import PerformanceService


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
                source="ibkr",
            ),
            BenchmarkSnapshotRecord(
                symbol="SPY",
                as_of=start + timedelta(days=1),
                price=505.0,
                adjusted_close=505.0,
                source="ibkr",
            ),
        ]
    )
    await session.flush()
    aligned = await svc._benchmark_alignment("SPY", curve)
    assert aligned is not None
    assert aligned["source"] == "benchmark_snapshots"
    assert aligned["provider_sources"] == ["ibkr"]
