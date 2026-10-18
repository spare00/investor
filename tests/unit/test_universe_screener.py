"""Liquidity screener unit tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.config import Settings, clear_settings_cache
from app.core.database import Base
from app.models import MarketSnapshot, SystemEvent
from app.observability import entry_funnel as funnel
from app.observability.entry_funnel_store import funnel_report
from app.universe.screener import evaluate_liquidity, screen_candidates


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
def _settings_cache() -> None:
    clear_settings_cache()
    yield
    clear_settings_cache()


def test_evaluate_liquidity_rejects_thin_name() -> None:
    settings = Settings(
        universe_screener_min_avg_volume=5_000_000,
        universe_screener_max_spread_bps=20,
        universe_screener_min_price=5,
    )
    hit = evaluate_liquidity(
        symbol="THIN",
        last=12.0,
        avg_volume_20d=100_000,
        spread_bps=55,
        settings=settings,
    )
    assert hit.passed is False
    assert "insufficient_volume" in hit.reasons
    assert "excessive_spread" in hit.reasons


def test_evaluate_liquidity_passes_liquid() -> None:
    settings = Settings(
        universe_screener_min_avg_volume=1_000_000,
        universe_screener_max_spread_bps=40,
    )
    hit = evaluate_liquidity(
        symbol="JPM",
        last=200.0,
        avg_volume_20d=10_000_000,
        spread_bps=5,
        settings=settings,
    )
    assert hit.passed is True


@pytest.mark.asyncio
async def test_screen_candidates_uses_db_snapshots(session: AsyncSession) -> None:
    settings = Settings(
        universe_screener_enabled=True,
        universe_screener_min_avg_volume=1_000_000,
        universe_screener_max_spread_bps=30,
        universe_screener_fetch_live=False,
    )
    now = datetime.now(UTC)
    session.add(
        MarketSnapshot(
            id=uuid4(),
            symbol="GOOD",
            as_of=now,
            provider="test",
            last=100.0,
            avg_volume_20d=5_000_000,
            spread_bps=10,
        )
    )
    session.add(
        MarketSnapshot(
            id=uuid4(),
            symbol="BAD",
            as_of=now,
            provider="test",
            last=100.0,
            avg_volume_20d=10_000,
            spread_bps=80,
        )
    )
    await session.flush()
    result = await screen_candidates(session, settings, ["GOOD", "BAD", "MISS"])
    assert "GOOD" in result.passed
    assert any(h.symbol == "BAD" for h in result.rejected)
    # Missing quote kept (offline-friendly) and listed in skipped
    assert "MISS" in result.passed
    assert "MISS" in result.skipped_no_data


@pytest.mark.asyncio
async def test_screen_candidates_records_population_and_outcomes(session: AsyncSession) -> None:
    settings = Settings(
        universe_screener_enabled=True,
        universe_screener_min_avg_volume=1_000_000,
        universe_screener_max_spread_bps=30,
        universe_screener_fetch_live=False,
    )
    now = datetime.now(UTC)
    session.add_all(
        [
            MarketSnapshot(
                id=uuid4(),
                symbol="GOOD",
                as_of=now,
                provider="test",
                last=100.0,
                avg_volume_20d=5_000_000,
                spread_bps=10,
            ),
            MarketSnapshot(
                id=uuid4(),
                symbol="BAD",
                as_of=now,
                provider="test",
                last=100.0,
                avg_volume_20d=10_000,
                spread_bps=80,
            ),
        ]
    )
    ctx = funnel.funnel_context(run_ref="universe_refresh:test", observed_at=now, settings=settings)

    result = await screen_candidates(session, settings, ["GOOD", "BAD", "MISS"], funnel_ctx=ctx)

    assert result.passed == ["GOOD", "MISS"]
    rows = list(
        (
            await session.execute(
                select(SystemEvent).where(SystemEvent.event_type == "entry_funnel")
            )
        ).scalars()
    )
    events = [row.context for row in rows]
    assert all(event["stage"] == funnel.STAGE_UPSTREAM_SCREENER for event in events)
    assert all(event["invocation_id"] == ctx.invocation_id for event in events)
    assert all(event["workflow_id"] is None for event in events)
    assert next(event for event in events if event["status"] == "INPUT")["count"] == 3
    assert any(event["symbol"] == "GOOD" and event["status"] == "PASS" for event in events)
    bad = next(event for event in events if event["symbol"] == "BAD")
    assert bad["status"] == "DROP"
    assert "insufficient_volume" in bad["reason"]
    missing = next(event for event in events if event["symbol"] == "MISS")
    assert missing["status"] == "UNOBSERVED"
    assert missing["reason"] == "quote_data_unavailable_fail_soft"

    report = await funnel_report(
        session,
        start=now - timedelta(days=1),
        end=datetime.now(UTC) + timedelta(days=1),
        limit=100,
    )
    assert report["upstream_screener"] == {
        "status": "OBSERVED",
        "invocation_count": 1,
        "population_count": 3,
        "passed_symbol_events": 1,
        "rejected_symbol_events": 1,
        "unobserved_symbol_events": 1,
        "linked_to_entry_pipeline": False,
        "linked_by_workflow_id": False,
        "linked_by_invocation_id": False,
    }
    assert "upstream_screener_population" not in report["not_yet_instrumented"]
    assert report["linkage_gaps"] == [
        "upstream_screener_to_entry_pipeline_workflow",
        "upstream_screener_to_entry_pipeline_invocation",
    ]

    symbol_report = await funnel_report(
        session,
        start=now - timedelta(days=1),
        end=datetime.now(UTC) + timedelta(days=1),
        limit=100,
        symbol="GOOD",
    )
    assert symbol_report["upstream_screener"]["status"] == "SYMBOL_FILTERED"
    assert symbol_report["upstream_screener"]["population_count"] is None
    assert symbol_report["upstream_screener"]["linked_to_entry_pipeline"] is None
    assert symbol_report["linkage_gaps"] == ["symbol_filter_may_hide_linked_events"]

    truncated_report = await funnel_report(
        session,
        start=now - timedelta(days=1),
        end=datetime.now(UTC) + timedelta(days=1),
        limit=1,
    )
    assert truncated_report["truncated"] is True
    assert truncated_report["upstream_screener"]["status"] == "TRUNCATED"
    assert truncated_report["upstream_screener"]["population_count"] is None
    assert truncated_report["upstream_screener"]["linked_to_entry_pipeline"] is None
    assert truncated_report["linkage_gaps"] == ["bounded_report_may_hide_linked_events"]


@pytest.mark.asyncio
async def test_screener_disabled_passes_all(session: AsyncSession) -> None:
    settings = Settings(universe_screener_enabled=False)
    result = await screen_candidates(session, settings, ["A", "B"])
    assert result.passed == ["A", "B"]
    assert result.source == "disabled"
