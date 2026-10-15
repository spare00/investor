"""Broker recon / sync performance helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.brokers.mock import MockBroker
from app.core.config import Settings
from app.core.database import Base
from app.execution.position_manager import PositionManager
from app.execution.reconciliation import BrokerBook, ReconciliationService
from app.intraday.broker_updates import BrokerUpdateProcessor
from app.models import (
    AccountCurrencyBalanceSnapshot,
    Execution,
    Order,
    PortfolioSnapshot,
    PortfolioValuationRecord,
)
from app.performance.service import PerformanceService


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
async def test_sync_skips_unchanged_snapshot(session: AsyncSession) -> None:
    settings = Settings(app_env="test", broker_provider="mock", starting_cash=50_000)
    broker = MockBroker(starting_cash=50_000)
    pm = PositionManager(session, settings=settings, broker=broker)
    first = await pm.sync_from_broker()
    assert first["snapshot_written"] is True
    second = await pm.sync_from_broker(
        account=broker.account, positions=list(broker.positions.values())
    )
    assert second["snapshot_written"] is False
    snaps = list((await session.execute(select(PortfolioSnapshot))).scalars().all())
    assert len(snaps) == 1
    valuations = list((await session.execute(select(PortfolioValuationRecord))).scalars().all())
    assert len(valuations) == 1
    assert valuations[0].equity == pytest.approx(50_000.0)
    assert valuations[0].source_snapshot_ids == [str(snaps[0].id)]

    curve = await PerformanceService(session, settings=settings)._equity_curve(
        snaps[0].as_of,
        snaps[0].as_of,
    )
    assert curve == [(valuations[0].as_of, valuations[0].equity)]
    summary = await PerformanceService(session, settings=settings).portfolio_summary(
        snaps[0].as_of,
        snaps[0].as_of,
    )
    assert summary["valuation"]["valuation_kind"] == "BROKER_MARK_TO_MARKET"
    balances = list((await session.execute(select(AccountCurrencyBalanceSnapshot))).scalars().all())
    assert len(balances) == 1
    assert balances[0].source_tag == "TotalCashValue"
    assert balances[0].is_aggregate_fallback is True


@pytest.mark.asyncio
async def test_sync_preserves_actual_currency_balances_including_negative(
    session: AsyncSession,
) -> None:
    settings = Settings(app_env="test", broker_provider="mock", starting_cash=50_000)
    broker = MockBroker(starting_cash=50_000)
    broker.account.update(
        {
            "currency": "USD",
            "cash_by_currency": {"USD": "1,000.25", "AUD": "-200.50"},
            "source": "mock",
        }
    )
    await PositionManager(session, settings=settings, broker=broker).sync_from_broker()

    balances = list(
        (
            await session.execute(
                select(AccountCurrencyBalanceSnapshot).order_by(
                    AccountCurrencyBalanceSnapshot.currency
                )
            )
        )
        .scalars()
        .all()
    )
    assert [(row.currency, row.balance) for row in balances] == [
        ("AUD", pytest.approx(-200.50)),
        ("USD", pytest.approx(1000.25)),
    ]
    assert all(not row.is_aggregate_fallback for row in balances)


@pytest.mark.asyncio
async def test_poll_skips_unchanged_order_status(session: AsyncSession) -> None:
    settings = Settings(app_env="test", broker_provider="mock")
    broker = MockBroker(starting_cash=25_000)
    row = Order(
        id=uuid4(),
        symbol="QQQ",
        side="buy",
        qty=1,
        order_type="market",
        status="ACCEPTED",
        broker_order_id="mock-1",
        idempotency_key=f"test-{uuid4()}",
    )
    session.add(row)
    await session.flush()

    class Remote:
        broker_order_id = "mock-1"
        status = type("S", (), {"value": "accepted"})()
        filled_qty = 0
        avg_fill_price = None
        submitted_at = None

    proc = BrokerUpdateProcessor(session, settings=settings)
    proc.broker = broker
    out = await proc.poll_and_apply(remote_orders=[Remote()])
    assert out["updated"] == 0
    assert out["skipped_unchanged"] == 1


@pytest.mark.asyncio
async def test_broker_fill_poll_records_execution_and_commission(session: AsyncSession) -> None:
    settings = Settings(app_env="test", broker_provider="mock")
    row = Order(
        id=uuid4(),
        symbol="QQQ",
        side="buy",
        qty=2,
        order_type="market",
        status="ACCEPTED",
        broker_order_id="filled-1",
        idempotency_key=f"test-{uuid4()}",
    )
    session.add(row)
    await session.flush()

    class Remote:
        broker_order_id = "filled-1"
        status = type("S", (), {"value": "filled"})()
        filled_qty = 2
        avg_fill_price = 500.0
        submitted_at = datetime(2026, 10, 15, 1, tzinfo=UTC)
        raw = {"execution_id": "ibkr-exec-1", "commission": 1.25, "currency": "USD"}

    proc = BrokerUpdateProcessor(session, settings=settings)
    assert await proc.apply_remote_status(row, "filled", Remote()) == "updated"
    executions = list((await session.execute(select(Execution))).scalars().all())
    assert len(executions) == 1
    assert executions[0].broker_execution_id == "ibkr-exec-1"
    assert executions[0].raw_payload["commission"] == 1.25
    assert await proc.apply_remote_status(row, "filled", Remote()) == "unchanged"
    assert len(list((await session.execute(select(Execution))).scalars().all())) == 1


@pytest.mark.asyncio
async def test_broker_fill_without_price_is_marked_unknown_not_recorded(
    session: AsyncSession,
) -> None:
    settings = Settings(app_env="test", broker_provider="mock")
    row = Order(
        id=uuid4(),
        symbol="QQQ",
        side="buy",
        qty=2,
        order_type="market",
        status="ACCEPTED",
        broker_order_id="filled-no-price",
        idempotency_key=f"test-{uuid4()}",
    )
    session.add(row)
    await session.flush()

    class Remote:
        status = type("S", (), {"value": "filled"})()
        filled_qty = 2
        avg_fill_price = None
        submitted_at = datetime(2026, 10, 15, 1, tzinfo=UTC)
        raw: dict[str, object] = {}

    proc = BrokerUpdateProcessor(session, settings=settings)
    assert await proc.apply_remote_status(row, "filled", Remote()) == "updated"
    assert list((await session.execute(select(Execution))).scalars().all()) == []
    assert row.raw_payload["execution_details_missing"] is True


@pytest.mark.asyncio
async def test_recon_shared_book_avoids_refetch(session: AsyncSession) -> None:
    settings = Settings(app_env="test", broker_provider="mock", enable_broker_connection=True)
    broker = MockBroker(starting_cash=25_000)
    svc = ReconciliationService(session, settings=settings)
    svc.broker = broker
    book = await svc.fetch_book()
    assert isinstance(book, BrokerBook)
    result = await svc.run("SCHEDULED", book=book)
    assert result["book"] is book
    assert result["result"] in {"IN_SYNC", "MATERIAL_DRIFT", "MINOR_DRIFT"}


@pytest.mark.asyncio
async def test_recon_adopts_remote_only_order(session: AsyncSession) -> None:
    from datetime import UTC, datetime

    from app.brokers.base import OrderResult, OrderStatus

    settings = Settings(app_env="test", broker_provider="mock", enable_broker_connection=True)
    broker = MockBroker(starting_cash=25_000)
    broker.orders["46"] = OrderResult(
        broker_order_id="46",
        status=OrderStatus.ACCEPTED,
        submitted_at=datetime.now(UTC),
        raw={"symbol": "VAS", "side": "sell", "qty": 400, "order_type": "market"},
    )
    svc = ReconciliationService(session, settings=settings)
    svc.broker = broker
    result = await svc.run("ON_DEMAND")
    assert result["adopted_orders"] == 1
    assert result["result"] == "IN_SYNC"
    assert result["blocks_new_orders"] is False
    row = (await session.execute(select(Order).where(Order.broker_order_id == "46"))).scalar_one()
    assert row.symbol == "VAS"
    assert row.side == "sell"
    assert row.raw_payload.get("adopted") is True
    again = await svc.run("ON_DEMAND")
    assert again["adopted_orders"] == 0
    assert again["result"] == "IN_SYNC"


@pytest.mark.asyncio
async def test_recon_empty_remote_book_is_not_material(session: AsyncSession) -> None:
    settings = Settings(app_env="test", broker_provider="mock", enable_broker_connection=True)
    session.add(
        Order(
            id=uuid4(),
            symbol="VAS",
            side="sell",
            qty=400,
            order_type="market",
            status="ACCEPTED",
            broker_order_id="42",
            idempotency_key=f"local-{uuid4()}",
        )
    )
    await session.flush()
    svc = ReconciliationService(session, settings=settings)
    svc.broker = MockBroker(starting_cash=25_000)
    book = BrokerBook(orders=[], positions=[], account={"cash": 1})
    result = await svc.run("ON_DEMAND", book=book)
    assert result["result"] == "MINOR_DRIFT"
    assert result["blocks_new_orders"] is False
    assert result["issues"][0]["type"] == "empty_remote_open_orders"


@pytest.mark.asyncio
async def test_recon_clears_local_opens_after_empty_remote_streak(
    session: AsyncSession,
) -> None:
    settings = Settings(app_env="test", broker_provider="mock", enable_broker_connection=True)
    session.add(
        Order(
            id=uuid4(),
            symbol="VAS",
            side="sell",
            qty=400,
            order_type="market",
            status="ACCEPTED",
            broker_order_id="42",
            idempotency_key=f"local-{uuid4()}",
        )
    )
    await session.flush()
    svc = ReconciliationService(session, settings=settings)
    empty = BrokerBook(orders=[], positions=[], account={"cash": 1})
    first = await svc.run("ON_DEMAND", book=empty)
    second = await svc.run("ON_DEMAND", book=empty)
    assert first["result"] == "MINOR_DRIFT"
    assert second["result"] == "MINOR_DRIFT"
    third = await svc.run("ON_DEMAND", book=empty)
    assert third["issues"][0]["type"] == "stale_local_open_cleared"
    assert third["issues"][0]["closed"] == 1
    assert third["result"] == "MINOR_DRIFT"
    row = (await session.execute(select(Order).where(Order.broker_order_id == "42"))).scalar_one()
    assert row.status == "CANCELLED"


@pytest.mark.asyncio
async def test_reap_stale_running_jobs(session: AsyncSession) -> None:
    from datetime import UTC, datetime, timedelta

    from app.core.scheduler import _reap_stale_running_jobs
    from app.models import ScheduledJobRecord

    settings = Settings(app_env="test", job_action_timeout_seconds_local=60, llm_runtime="local")
    now = datetime.now(UTC)
    session.add(
        ScheduledJobRecord(
            job_key="AU:intraday_eval_5",
            session_date="2026-08-19",
            planned_at=now - timedelta(hours=2),
            started_at=now - timedelta(hours=1),
            status="running",
        )
    )
    await session.flush()
    n = await _reap_stale_running_jobs(session, settings, now)
    assert n == 1
    row = (
        await session.execute(
            select(ScheduledJobRecord).where(ScheduledJobRecord.job_key == "AU:intraday_eval_5")
        )
    ).scalar_one()
    assert row.status == "failed"
    assert row.error and row.error.startswith("stale_running_reaped")


@pytest.mark.asyncio
async def test_set_job_row_status_after_rollback(session: AsyncSession) -> None:
    from datetime import UTC, datetime

    from app.core.scheduler import _set_job_row_status
    from app.models import ScheduledJobRecord

    now = datetime.now(UTC)
    row = ScheduledJobRecord(
        job_key="AU:intraday_eval_70",
        session_date="2026-09-02",
        planned_at=now,
        started_at=now,
        status="running",
    )
    session.add(row)
    await session.flush()
    job_id = row.id
    await session.commit()
    await session.rollback()
    await _set_job_row_status(
        session,
        job_id,
        status="skipped",
        error="intraday_not_allowed_from:CLOSING_WINDOW",
        completed_at=now,
    )
    await session.commit()
    saved = (
        await session.execute(select(ScheduledJobRecord).where(ScheduledJobRecord.id == job_id))
    ).scalar_one()
    assert saved.status == "skipped"
    assert saved.error and "CLOSING_WINDOW" in saved.error


@pytest.mark.asyncio
async def test_currency_evidence_change_writes_snapshot_even_if_nav_unchanged(
    session: AsyncSession,
) -> None:
    settings = Settings(app_env="test", broker_provider="mock", starting_cash=50_000)
    broker = MockBroker(starting_cash=50_000)
    pm = PositionManager(session, settings=settings, broker=broker)
    broker.account["cash_by_currency"] = {"USD": 1000.0, "AUD": -1500.0}
    first = await pm.sync_from_broker()
    broker.account["cash_by_currency"] = {"USD": 1100.0, "AUD": -1650.0}
    second = await pm.sync_from_broker()
    assert first["snapshot_written"] and second["snapshot_written"]
    balances = list((await session.execute(select(AccountCurrencyBalanceSnapshot))).scalars())
    assert len(balances) == 4
    assert sorted(row.balance for row in balances) == [-1650.0, -1500.0, 1000.0, 1100.0]


@pytest.mark.asyncio
async def test_unchanged_account_still_records_valuation_heartbeat(session: AsyncSession) -> None:
    from datetime import timedelta

    settings = Settings(app_env="test", broker_provider="mock", starting_cash=50_000)
    broker = MockBroker(starting_cash=50_000)
    pm = PositionManager(session, settings=settings, broker=broker)
    await pm.sync_from_broker()
    last = (await session.execute(select(PortfolioSnapshot))).scalar_one()
    last.as_of = datetime.now(UTC) - timedelta(minutes=6)
    await session.flush()
    result = await pm.sync_from_broker()
    assert result["snapshot_written"] is True
    assert len(list((await session.execute(select(PortfolioSnapshot))).scalars())) == 2
