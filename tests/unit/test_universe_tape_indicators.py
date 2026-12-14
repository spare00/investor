"""Universe tape hygiene must persist the same derived indicators as collection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models import MarketSnapshot, WatchlistSymbol  # noqa: F401 — register metadata
from app.services.normalize import NormalizedMarketSnapshot
from app.storage.repositories import MarketSnapshotRepository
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


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Dynamic universe with market collection on: ensure_watch_tape must run.
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("UNIVERSE_MODE", "dynamic")
    monkeypatch.setenv("ENABLE_EXTERNAL_DATA", "true")
    monkeypatch.setenv("ENABLE_MARKET_DATA_COLLECTION", "true")
    from app.core.config import clear_settings_cache

    clear_settings_cache()
    yield
    clear_settings_cache()


def _seed_row(symbol: str, at: datetime, last: float) -> NormalizedMarketSnapshot:
    return NormalizedMarketSnapshot(
        symbol=symbol,
        as_of=at,
        provider="tape-seed",
        last=last,
        open=last * 0.999,
        high=last * 1.01,
        low=last * 0.99,
        volume=2_000_000.0,
        avg_volume_20d=None,
        atr_14=None,
        rsi_14=None,
        sma_20=None,
        sma_50=None,
        sma_200=None,
        bid=last * 0.999,
        ask=last * 1.001,
        spread_bps=20.0,
        premarket_change_pct=None,
        gap_pct=None,
        vix=None,
        raw_payload={"seed": True},
        freshness_score=1.0,
        quality_score=0.8,
    )


@pytest.mark.asyncio
async def test_ensure_watch_tape_persists_enriched_rows(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    settings = Settings(app_env="test")
    session.add(
        WatchlistSymbol(
            id=uuid4(),
            symbol="SPY",
            horizon="medium",
            status="active",
            source="seed",
            last_reviewed_at=now - timedelta(days=30),
            created_at=now - timedelta(days=30),
            updated_at=now - timedelta(days=30),
        )
    )
    repo = MarketSnapshotRepository(session)
    for i in range(22):
        seed_day = (now - timedelta(days=22 - i)).replace(hour=16, minute=0, second=0)
        await repo.add(_seed_row("SPY", seed_day, 100.0 + (i % 3)))
    await session.commit()

    import app.universe.service as service_mod  # noqa: F401 — patched module under test
    from app.collectors.base import RawMarketQuote

    class TapeProvider:
        name = "tape-ibkr"

        async def fetch_quotes(self, symbols: list[str], **_: object) -> list:
            return [
                RawMarketQuote(
                    symbol=sym,
                    as_of=now,
                    provider=self.name,
                    last=101.0,
                    bid=100.9,
                    ask=101.1,
                    volume=3_000_000.0,
                )
                for sym in symbols
            ]

    from app.collectors import market_data as md

    monkeypatch.setattr(md, "get_market_data_provider", lambda *a, **k: TapeProvider())

    svc = UniverseService(session, settings=settings)
    result = await svc.ensure_watch_tape(holdings=[], venue="US", max_age_minutes=120)
    await session.commit()

    assert result.get("enriched") == 1
    from sqlalchemy import select

    row = (
        (
            await session.execute(
                select(MarketSnapshot)
                .where(MarketSnapshot.provider == "tape-ibkr")
                .where(MarketSnapshot.symbol == "SPY")
                .order_by(MarketSnapshot.created_at.desc())
            )
        )
        .scalars()
        .first()
    )
    assert row is not None
    assert row.rsi_14 is not None
    assert row.sma_20 is not None
    assert row.avg_volume_20d is not None
