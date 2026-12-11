"""Integration: premarket collection against in-memory SQLite."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models import NewsItem  # noqa: F401 — register metadata
from app.services.collection import DataCollectionService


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
async def test_premarket_collection_persists_and_scores(session: AsyncSession) -> None:
    service = DataCollectionService(session, persist=True)
    bundle = await service.collect_premarket(symbols=["SPY", "QQQ", "NVDA"])
    await session.commit()

    assert bundle.macro is not None
    assert len(bundle.markets) == 3
    assert len(bundle.news) >= 2
    assert bundle.aggregate_quality > 0.5
    # Duplicate headline in stub news should be flagged
    assert any(n.is_duplicate for n in bundle.news)
    assert bundle.fail_closed is False

    from sqlalchemy import func, select

    count = await session.scalar(select(func.count()).select_from(NewsItem))
    assert count is not None and count >= 2


@pytest.mark.asyncio
async def test_collection_fail_closed_on_empty_markets(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.collectors import market_data as md

    class EmptyProvider:
        name = "empty"

        async def fetch_quotes(self, symbols: list[str], **_: object) -> list:
            return []

    monkeypatch.setattr(md, "get_market_data_provider", lambda name=None: EmptyProvider())
    # Patch where collection imports it
    import app.services.collection as collection_mod

    monkeypatch.setattr(
        collection_mod, "get_market_data_provider", lambda name=None: EmptyProvider()
    )

    service = DataCollectionService(session, persist=True)
    bundle = await service.collect_premarket(symbols=["SPY"])
    assert bundle.markets == []
    assert bundle.fail_closed is True


class _HistoryQuoteProvider:
    """IBKR-like provider: OHLCV only, no derived indicator fields."""

    name = "history-ibkr"

    def __init__(self, as_of: datetime) -> None:
        self._as_of = as_of

    async def fetch_quotes(self, symbols: list[str], **_: object) -> list:
        from app.collectors.base import RawMarketQuote

        return [
            RawMarketQuote(
                symbol=sym,
                as_of=self._as_of,
                provider=self.name,
                last=101.0,
                open=100.5,
                high=101.5,
                low=100.0,
                volume=1_500_000.0,
                bid=100.9,
                ask=101.1,
            )
            for sym in symbols
        ]


@pytest.mark.asyncio
async def test_collection_derives_indicators_from_stored_history(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quote feed without indicators still persists enriched snapshots."""
    from datetime import timedelta

    from app.models import MarketSnapshot
    from app.services.normalize import NormalizedMarketSnapshot
    from app.storage.repositories import MarketSnapshotRepository

    now = datetime.now(UTC).replace(microsecond=0)
    repo = MarketSnapshotRepository(session)
    # 22 prior sessions, one print per day at 16:00 UTC (inside the US session).
    for i in range(22):
        seed_day = (now - timedelta(days=22 - i)).replace(hour=16, minute=0, second=0)
        await repo.add(
            NormalizedMarketSnapshot(
                symbol="SPY",
                as_of=seed_day,
                provider="history-seed",
                last=100.0 + (i % 3),
                open=99.9,
                high=101.0,
                low=99.0,
                volume=2_000_000.0,
                avg_volume_20d=None,
                atr_14=None,
                rsi_14=None,
                sma_20=None,
                sma_50=None,
                sma_200=None,
                bid=99.9,
                ask=100.1,
                spread_bps=20.0,
                premarket_change_pct=None,
                gap_pct=None,
                vix=None,
                raw_payload={"seed": True},
                freshness_score=1.0,
                quality_score=0.8,
            )
        )
    await session.commit()

    import app.services.collection as collection_mod

    provider = _HistoryQuoteProvider(now)
    monkeypatch.setattr(collection_mod, "get_market_data_provider", lambda name=None: provider)

    service = DataCollectionService(session, persist=True)
    bundle = await service.collect_premarket(symbols=["SPY"], news_symbols=[])
    await session.commit()

    market = bundle.markets[0]
    assert market.symbol == "SPY"
    assert market.avg_volume_20d is not None
    assert market.rsi_14 is not None
    assert market.atr_14 is not None
    assert market.sma_20 is not None
    assert market.sma_50 is None  # only 23 sessions exist
    assert market.quality_score > 0.99  # penalised fields now present + fresh
    # Stored row carries the enrichment too.
    from sqlalchemy import select

    stored = (
        await session.execute(
            select(MarketSnapshot)
            .where(MarketSnapshot.provider == "history-ibkr")
            .order_by(MarketSnapshot.created_at.desc())
        )
    )
    row = stored.scalars().first()
    assert row is not None
    assert row.rsi_14 is not None and row.avg_volume_20d is not None
    # Eligibility saw the enriched inputs (no assertion on verdict: history is thin
    # by design; the point is the gate read a measured average, not a None).
    assert bundle.eligibility[0].symbol == "SPY"
    assert bundle.session_history["SPY"] is not None
