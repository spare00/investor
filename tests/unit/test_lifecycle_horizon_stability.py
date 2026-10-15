"""A live position keeps the book it was recorded under.

`ensure_lifecycle_from_broker` used to re-read the current watchlist on every
broker sync and rewrite `overnight_allowed`, `max_holding_minutes` and the
exit policy's horizon/closing policy from it. An open day trade on a symbol
the universe had since rotated into the medium book was relabelled medium,
and `flatten_on_max_holding` then answered "review" instead of "flatten" —
the armed time-stop quietly stopped closing anything.

What may still be initialised is a row that never carried an assignment, and
that is taken from the frozen entry record before today's watchlist.
"""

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
from app.intraday.monitor import PositionMonitor, flatten_on_max_holding
from app.models import PositionLifecycle, WatchlistSymbol
from app.performance.entry_provenance import PROVENANCE_KEY, PROVENANCE_VERSION
from app.universe.horizons import closing_policy_for_horizon, policy_for

OPENED = datetime(2026, 9, 28, 14, 30, tzinfo=UTC)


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
def _reset() -> None:
    clear_settings_cache()
    yield
    clear_settings_cache()


def _settings() -> Settings:
    return Settings(app_env="test", universe_mode="dynamic", trade_allowlist=["QQQ"])


def _watchlist(session: AsyncSession, horizon: str) -> None:
    session.add(
        WatchlistSymbol(
            symbol="QQQ", horizon=horizon, status="active", priority=70, thesis="rotated"
        )
    )


def _lifecycle(**overrides: object) -> PositionLifecycle:
    defaults: dict[str, object] = {
        "id": uuid4(),
        "symbol": "QQQ",
        "status": "OPEN",
        "quantity": 10,
        "average_entry_price": 400.0,
        "current_price": 400.0,
        "stop_price": 394.0,
        "venue": "US",
        "currency": "USD",
        "opened_at": OPENED,
    }
    defaults.update(overrides)
    return PositionLifecycle(**defaults)


async def _sync(session: AsyncSession) -> PositionLifecycle:
    monitor = PositionMonitor(session, settings=_settings())
    return await monitor.ensure_lifecycle_from_broker(
        symbol="QQQ", quantity=10, avg_entry=400.0, venue="US", currency="USD"
    )


@pytest.mark.asyncio
async def test_a_recorded_day_position_is_not_relabelled_medium(session: AsyncSession) -> None:
    """The bug: today's watchlist turned an armed day trade into a medium hold."""
    _watchlist(session, "medium")
    session.add(
        _lifecycle(
            max_holding_minutes=60,
            overnight_allowed=False,
            closing_policy="CLOSE_INTRADAY_ONLY",
            exit_policy={"horizon": "day", "stop_loss": 394.0},
        )
    )
    await session.flush()

    synced = await _sync(session)

    assert (synced.exit_policy or {})["horizon"] == "day"
    assert synced.max_holding_minutes == 60
    assert synced.overnight_allowed is False
    assert synced.closing_policy == "CLOSE_INTRADAY_ONLY"
    # The point of keeping the book: the time-stop stays a flatten.
    assert flatten_on_max_holding(synced) is True


@pytest.mark.asyncio
async def test_a_recorded_medium_position_keeps_its_longer_hold(session: AsyncSession) -> None:
    _watchlist(session, "day")
    session.add(
        _lifecycle(
            max_holding_minutes=30 * 24 * 60,
            overnight_allowed=True,
            closing_policy="ALLOW_OVERNIGHT",
            exit_policy={"horizon": "medium", "overnight_allowed": True},
        )
    )
    await session.flush()

    synced = await _sync(session)

    assert (synced.exit_policy or {})["horizon"] == "medium"
    assert synced.max_holding_minutes == 30 * 24 * 60
    assert synced.overnight_allowed is True
    assert synced.closing_policy == "ALLOW_OVERNIGHT"
    assert flatten_on_max_holding(synced) is False


@pytest.mark.asyncio
async def test_a_row_with_no_assignment_is_initialised_from_the_watchlist(
    session: AsyncSession,
) -> None:
    _watchlist(session, "medium")
    session.add(_lifecycle(max_holding_minutes=None, exit_policy={}))
    await session.flush()

    synced = await _sync(session)

    assert (synced.exit_policy or {})["horizon"] == "medium"
    assert synced.max_holding_minutes == policy_for("medium").max_holding_minutes
    assert synced.overnight_allowed is True
    assert synced.closing_policy == closing_policy_for_horizon("medium")


@pytest.mark.asyncio
async def test_an_unassigned_row_prefers_the_frozen_entry_record(session: AsyncSession) -> None:
    """Entry provenance describes the trade; the watchlist describes today."""
    _watchlist(session, "medium")
    session.add(
        _lifecycle(
            max_holding_minutes=None,
            exit_policy={},
            metadata_json={
                PROVENANCE_KEY: {"version": PROVENANCE_VERSION, "horizon": "day"},
            },
        )
    )
    await session.flush()

    synced = await _sync(session)

    assert (synced.exit_policy or {})["horizon"] == "day"
    assert synced.max_holding_minutes == policy_for("day").max_holding_minutes
    assert synced.overnight_allowed is False
    assert synced.closing_policy == closing_policy_for_horizon("day")


@pytest.mark.asyncio
async def test_the_live_assignment_outranks_old_entry_provenance(session: AsyncSession) -> None:
    """A deliberate later change to the row is not reverted by the entry freeze."""
    _watchlist(session, "medium")
    session.add(
        _lifecycle(
            max_holding_minutes=4 * 60,
            overnight_allowed=False,
            closing_policy="CLOSE_INTRADAY_ONLY",
            exit_policy={"horizon": "scalp"},
            metadata_json={
                PROVENANCE_KEY: {"version": PROVENANCE_VERSION, "horizon": "day"},
            },
        )
    )
    await session.flush()

    synced = await _sync(session)

    assert (synced.exit_policy or {})["horizon"] == "scalp"
    assert synced.max_holding_minutes == 4 * 60
    assert synced.overnight_allowed is False


@pytest.mark.asyncio
async def test_sync_does_not_loosen_a_recorded_stop(session: AsyncSession) -> None:
    """Preserving the book must not move the protective stop either way."""
    _watchlist(session, "medium")
    session.add(
        _lifecycle(
            stop_price=396.0,
            take_profit_price=406.0,
            max_holding_minutes=60,
            overnight_allowed=False,
            exit_policy={"horizon": "day", "stop_loss": 396.0},
        )
    )
    await session.flush()

    synced = await _sync(session)

    assert synced.stop_price == 396.0
    assert synced.take_profit_price == 406.0
    assert (synced.exit_policy or {})["stop_loss"] == 396.0


@pytest.mark.asyncio
async def test_rotation_across_repeated_syncs_still_keeps_the_book(session: AsyncSession) -> None:
    session.add(
        WatchlistSymbol(
            symbol="QQQ", horizon="day", status="active", priority=70, thesis="opened here"
        )
    )
    session.add(
        _lifecycle(
            opened_at=datetime.now(UTC) - timedelta(hours=3),
            max_holding_minutes=60,
            overnight_allowed=False,
            exit_policy={"horizon": "day"},
        )
    )
    await session.flush()
    await _sync(session)

    listed = (
        await session.execute(select(WatchlistSymbol).where(WatchlistSymbol.symbol == "QQQ"))
    ).scalar_one()
    listed.horizon = "medium"
    await session.flush()

    synced = await _sync(session)
    synced = await _sync(session)

    assert (synced.exit_policy or {})["horizon"] == "day"
    assert synced.max_holding_minutes == 60
    assert synced.overnight_allowed is False
    assert flatten_on_max_holding(synced) is True


@pytest.mark.asyncio
async def test_unassigned_horizon_preserves_explicit_exit_restrictions(
    session: AsyncSession,
) -> None:
    _watchlist(session, "medium")
    session.add(
        _lifecycle(
            overnight_allowed=False,
            max_holding_minutes=60,
            closing_policy="CLOSE_ALL_BEFORE_CLOSE",
            exit_policy={"overnight_allowed": False, "closing_policy": "CLOSE_ALL_BEFORE_CLOSE"},
        )
    )
    await session.flush()
    synced = await _sync(session)
    assert synced.exit_policy["horizon"] == "medium"
    assert synced.overnight_allowed is False
    assert synced.max_holding_minutes == 60
    assert synced.closing_policy == "CLOSE_ALL_BEFORE_CLOSE"


@pytest.mark.asyncio
async def test_sync_policy_does_not_claim_an_unapplied_stop_change(session: AsyncSession) -> None:
    session.add(_lifecycle(stop_price=394.0, exit_policy={"horizon": "day", "stop_loss": 394.0}))
    await session.flush()
    monitor = PositionMonitor(session, settings=_settings())
    synced = await monitor.ensure_lifecycle_from_broker(
        symbol="QQQ",
        quantity=10,
        avg_entry=400,
        venue="US",
        currency="USD",
        stop_price=350,
    )
    assert synced.stop_price == 394.0
    assert synced.exit_policy["stop_loss"] == 394.0
