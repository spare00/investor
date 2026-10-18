"""Submission- and sync-time fills are the broker's executions, not an average.

Both order-manager paths used to write one aggregate ``Execution`` stamped
``datetime.now()`` whenever the broker said FILLED, even when the broker had
already reported its per-execution list. The polling path
(``BrokerUpdateProcessor``) then saw an aggregate row it could not match and
sent the order to reconciliation — or, worse, the same quantity was counted
twice. These tests pin one row per broker execution id, whichever path sees it
first, and keep the labelled aggregate fallback for brokers that report only
``filled_qty`` + average price.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.brokers.base import OrderRequest, OrderResult, OrderStatus
from app.core.config import Settings
from app.core.database import Base
from app.execution.order_manager import OrderManager
from app.execution.safety_controls import TradingControls
from app.execution.validation import ExecutionValidationResult, ValidatedOrderIntent
from app.intraday.broker_updates import BrokerUpdateProcessor
from app.intraday.pnl import as_utc
from app.models import Execution, Order

T0 = datetime(2026, 10, 15, 3, 0, tzinfo=UTC)
SUBMITTED_AT = datetime(2026, 10, 15, 2, 59, tzinfo=UTC)


def _exec_settings() -> Settings:
    return Settings(
        app_env="test",
        enable_broker_orders=True,
        enable_automated_execution=True,
        require_manual_order_approval=False,
        enable_live_trading=False,
        broker_provider="mock",
        broker_environment="paper",
    )


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


def _fill(execution_id: str, qty: float, price: float, executed_at: Any, **extra: Any) -> dict:
    row: dict[str, Any] = {
        "execution_id": execution_id,
        "qty": qty,
        "price": price,
        "executed_at": executed_at,
        "currency": "AUD",
        "exchange": "ASX",
        "venue": "AU",
        "account": "DU123",
    }
    row.update(extra)
    return row


def _two_fills() -> list[dict]:
    return [
        _fill("X1", 40, 170.10, T0.isoformat(), commission=1.0, commission_currency="AUD"),
        _fill(
            "X2",
            35,
            170.20,
            (T0 + timedelta(minutes=2)).isoformat(),
            commission=0.9,
            commission_currency="AUD",
        ),
    ]


def _result(
    *,
    status: OrderStatus = OrderStatus.FILLED,
    filled_qty: float = 75.0,
    avg_fill_price: float | None = 170.15,
    raw: dict[str, Any] | None = None,
) -> OrderResult:
    return OrderResult(
        broker_order_id="b-77",
        status=status,
        submitted_at=SUBMITTED_AT,
        filled_qty=filled_qty,
        avg_fill_price=avg_fill_price,
        raw=raw if raw is not None else {"fills": _two_fills()},
    )


class _CannedBroker:
    """Replays one ``OrderResult`` for both submission and status sync."""

    def __init__(self, result: OrderResult) -> None:
        self.result = result
        self.requests: list[OrderRequest] = []

    async def submit_order(self, request: OrderRequest) -> OrderResult:
        self.requests.append(request)
        return self.result

    async def get_order(self, broker_order_id: str) -> OrderResult:
        return self.result

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        return self.result


def _validation(*, key: str, qty: float = 75.0) -> ExecutionValidationResult:
    return ExecutionValidationResult(
        approved=True,
        intents=[
            ValidatedOrderIntent(
                symbol="CBA",
                side="buy",
                quantity=qty,
                order_type="limit",
                limit_price=170.5,
                stop_price=None,
                idempotency_key=key,
                decision_id=str(uuid4()),
                thesis="unit",
                venue="US",  # keep the marketable-limit/live-price path out of it
            )
        ],
    )


async def _executions(session: AsyncSession, order: Order) -> list[Execution]:
    rows = (
        await session.execute(
            select(Execution)
            .where(Execution.order_id == order.id)
            .order_by(Execution.broker_execution_id)
        )
    ).scalars()
    return list(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [OrderStatus.CANCELED, OrderStatus.PARTIAL, OrderStatus.FILLED])
async def test_cancel_response_preserves_fills_once(
    session: AsyncSession, status: OrderStatus
) -> None:
    row = _accepted_order()
    row.side = "sell"
    session.add(row)
    await session.flush()
    broker = _CannedBroker(_result(status=status))
    manager = OrderManager(session, broker=broker, settings=_exec_settings())
    await manager.cancel_order(row.id)
    stored = await _executions(session, row)
    assert [(r.broker_execution_id, r.qty) for r in stored] == [("X1", 40.0), ("X2", 35.0)]
    assert [as_utc(r.executed_at) for r in stored] == [T0, T0 + timedelta(minutes=2)]
    await manager.cancel_order(row.id)
    assert len(await _executions(session, row)) == 2


@pytest.mark.asyncio
async def test_cancel_without_fills_does_not_invent_an_execution(session: AsyncSession) -> None:
    row = _accepted_order()
    session.add(row)
    await session.flush()
    broker = _CannedBroker(_result(status=OrderStatus.CANCELED, filled_qty=0, raw={}))
    await OrderManager(session, broker=broker, settings=_exec_settings()).cancel_order(row.id)
    assert await _executions(session, row) == []
    assert "execution_details_missing" not in row.raw_payload


def _accepted_order(broker_order_id: str = "b-77") -> Order:
    return Order(
        id=uuid4(),
        symbol="CBA",
        side="buy",
        qty=75,
        order_type="limit",
        status="ACCEPTED",
        broker_order_id=broker_order_id,
        idempotency_key=f"sync-{uuid4()}",
    )


@pytest.mark.asyncio
async def test_immediate_fill_writes_one_row_per_broker_execution(session: AsyncSession) -> None:
    broker = _CannedBroker(_result())
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())

    orders = await om.submit_validated_intents(_validation(key=f"submit-{uuid4()}"))
    assert len(orders) == 1
    row = orders[0]
    assert row.status == "FILLED"

    stored = await _executions(session, row)
    # Two broker executions, and no third order-level aggregate on top.
    assert [r.broker_execution_id for r in stored] == ["X1", "X2"]
    assert [r.qty for r in stored] == [40.0, 35.0]
    assert [r.price for r in stored] == [170.10, 170.20]
    assert [as_utc(r.executed_at) for r in stored] == [T0, T0 + timedelta(minutes=2)]
    assert [r.raw_payload["commission"] for r in stored] == [1.0, 0.9]
    assert all(r.raw_payload["commission_currency"] == "AUD" for r in stored)
    assert all(r.raw_payload["fill_source"] == "broker_execution" for r in stored)
    assert all(r.raw_payload["timestamp_quality"] == "broker_execution" for r in stored)
    assert sum(r.qty for r in stored) == pytest.approx(75.0)


@pytest.mark.asyncio
async def test_poll_after_immediate_fill_is_idempotent(session: AsyncSession) -> None:
    broker = _CannedBroker(_result())
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"poll-{uuid4()}")))[0]
    assert len(await _executions(session, row)) == 2

    # The polling path now sees the same executions the submit path stored.
    proc = BrokerUpdateProcessor(session, settings=_exec_settings())
    assert await proc.apply_remote_status(row, "filled", broker.result) == "unchanged"
    assert await proc.apply_remote_status(row, "filled", broker.result) == "unchanged"
    assert row.status == "FILLED"
    assert "fill_reconciliation" not in (row.raw_payload or {})
    stored = await _executions(session, row)
    assert [r.broker_execution_id for r in stored] == ["X1", "X2"]
    assert sum(r.qty for r in stored) == pytest.approx(75.0)


@pytest.mark.asyncio
async def test_status_sync_writes_one_row_per_broker_execution(session: AsyncSession) -> None:
    row = _accepted_order()
    session.add(row)
    await session.flush()
    broker = _CannedBroker(_result())
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())

    out = await om.sync_statuses_from_broker()
    assert out["updated"] == 1
    assert row.status == "FILLED"
    stored = await _executions(session, row)
    assert [(r.broker_execution_id, r.qty) for r in stored] == [("X1", 40.0), ("X2", 35.0)]
    assert [as_utc(r.executed_at) for r in stored] == [T0, T0 + timedelta(minutes=2)]

    # And the later poll of the same order stays idempotent, not reconciliation.
    proc = BrokerUpdateProcessor(session, settings=_exec_settings())
    assert await proc.apply_remote_status(row, "filled", broker.result) == "unchanged"
    assert row.status == "FILLED"
    assert len(await _executions(session, row)) == 2


@pytest.mark.asyncio
async def test_broker_without_a_fill_list_still_gets_the_labelled_aggregate(
    session: AsyncSession,
) -> None:
    broker = _CannedBroker(_result(raw={"execution_id": "AGG-1", "symbol": "CBA"}))
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"agg-{uuid4()}")))[0]

    stored = await _executions(session, row)
    assert len(stored) == 1
    assert stored[0].broker_execution_id == "AGG-1"
    assert stored[0].qty == pytest.approx(75.0)
    assert stored[0].price == pytest.approx(170.15)
    assert stored[0].raw_payload["fill_source"] == "order_aggregate"
    # Honest about what the timestamp is: submission, not an execution instant.
    assert stored[0].raw_payload["timestamp_quality"] == "submission_or_observation"
    assert as_utc(stored[0].executed_at) == SUBMITTED_AT


@pytest.mark.asyncio
async def test_a_fill_without_broker_quantity_is_not_taken_from_the_intent(
    session: AsyncSession,
) -> None:
    """The requested size is not evidence that the requested size traded."""
    broker = _CannedBroker(_result(filled_qty=0.0, raw={}))
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"no-qty-{uuid4()}")))[0]

    assert await _executions(session, row) == []
    assert row.raw_payload["execution_details_missing"] is True


@pytest.mark.asyncio
async def test_a_fill_without_a_price_is_not_invented(session: AsyncSession) -> None:
    broker = _CannedBroker(_result(avg_fill_price=None, raw={}))
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"no-px-{uuid4()}")))[0]

    assert await _executions(session, row) == []
    assert row.raw_payload["execution_details_missing"] is True


@pytest.mark.asyncio
async def test_unusable_explicit_fills_fall_back_only_on_broker_qty_and_price(
    session: AsyncSession,
) -> None:
    unusable = [
        _fill("", 40, 170.10, T0.isoformat()),  # no broker execution id
        _fill("Y2", 35, 170.20, None),  # no actual execution timestamp
    ]
    broker = _CannedBroker(_result(raw={"fills": unusable}))
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"bad-{uuid4()}")))[0]

    # Nothing invented from the unusable detail, and the gap is on the record.
    assert row.raw_payload["execution_details_missing"] is True
    assert row.raw_payload["unusable_broker_fills"] == 2
    stored = await _executions(session, row)
    # The broker's own filled_qty + average price is still explicit evidence.
    assert len(stored) == 1
    assert stored[0].raw_payload["fill_source"] == "order_aggregate"
    assert stored[0].qty == pytest.approx(75.0)


@pytest.mark.asyncio
async def test_sync_does_not_duplicate_fills_already_stored_by_the_poller(
    session: AsyncSession,
) -> None:
    row = _accepted_order(broker_order_id="b-77")
    session.add(row)
    await session.flush()
    result = _result()
    proc = BrokerUpdateProcessor(session, settings=_exec_settings())
    assert await proc.apply_remote_status(row, "filled", result) == "updated"
    assert len(await _executions(session, row)) == 2

    # The order is terminal now, so the sync query must not pick it up at all;
    # forcing it back open proves the executions are still matched by id.
    row.status = "ACCEPTED"
    await session.flush()
    om = OrderManager(
        session, broker=_CannedBroker(result), controls=TradingControls(), settings=_exec_settings()
    )
    await om.sync_statuses_from_broker()
    assert row.status == "FILLED"
    stored = await _executions(session, row)
    assert [r.broker_execution_id for r in stored] == ["X1", "X2"]
    assert sum(r.qty for r in stored) == pytest.approx(75.0)
