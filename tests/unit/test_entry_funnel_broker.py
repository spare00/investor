"""The two broker funnel stages record what the broker said, exactly once.

``broker_ack`` and ``broker_execution`` are written from three different code
paths — order submission, the order-manager status sync and the intraday
poller — and all three can see the same broker fact. These tests pin the
contract that makes those records evidence rather than a tally:

* one ``broker_ack`` row per (order, broker outcome), whoever observed it;
* one ``broker_execution`` row per broker execution id, never a second from a
  later poll;
* an order-level aggregate fill is ``UNOBSERVED`` at the execution stage and
  carries no execution id, because an averaged number the broker derived is
  not an execution it reported;
* a window with no broker observations keeps both broker stages listed as not
  yet instrumented instead of inferring them from the orders that exist.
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
from app.brokers.errors import BrokerError
from app.core.config import Settings
from app.core.database import Base
from app.execution.order_manager import OrderManager
from app.execution.safety_controls import TradingControls
from app.execution.validation import ExecutionValidationResult, ValidatedOrderIntent
from app.intraday.broker_updates import BrokerUpdateProcessor
from app.models import Order, SystemEvent
from app.observability import entry_funnel as funnel
from app.observability.entry_funnel_store import funnel_report, persist_funnel_events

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


def _fill(execution_id: str, qty: float, price: float, executed_at: Any) -> dict[str, Any]:
    return {
        "execution_id": execution_id,
        "qty": qty,
        "price": price,
        "executed_at": executed_at,
        "currency": "AUD",
        "exchange": "ASX",
        "venue": "AU",
        "account": "DU123",
    }


def _two_fills() -> list[dict[str, Any]]:
    return [
        _fill("X1", 40, 170.10, T0.isoformat()),
        _fill("X2", 35, 170.20, (T0 + timedelta(minutes=2)).isoformat()),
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


class _FailingBroker:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def submit_order(self, request: OrderRequest) -> OrderResult:
        raise self.error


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


async def _funnel_rows(session: AsyncSession, stage: str | None = None) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            select(SystemEvent)
            .where(SystemEvent.event_type == "entry_funnel")
            .order_by(SystemEvent.id)
        )
    ).scalars()
    events = [dict(row.context) for row in rows]
    return [event for event in events if stage is None or event["stage"] == stage]


async def _report(session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
    return await funnel_report(
        session,
        start=datetime.now(UTC) - timedelta(hours=1),
        end=datetime.now(UTC) + timedelta(hours=1),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_submission_records_the_ack_and_every_reported_execution(
    session: AsyncSession,
) -> None:
    broker = _CannedBroker(_result())
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"ack-{uuid4()}")))[0]

    acks = await _funnel_rows(session, funnel.STAGE_BROKER_ACK)
    assert len(acks) == 1
    ack = acks[0]
    assert ack["status"] == funnel.STATUS_PASS
    assert ack["order_id"] == str(row.id)
    assert ack["broker_order_id"] == "b-77"
    assert ack["symbol"] == "CBA"
    assert ack["execution_id"] is None
    # The broker told us when it took the order, so that instant is the one kept.
    assert ack["observed_at_source"] == funnel.OBSERVED_FROM_BROKER_SUBMIT
    assert datetime.fromisoformat(ack["observed_at"]) == SUBMITTED_AT

    fills = await _funnel_rows(session, funnel.STAGE_BROKER_EXECUTION)
    assert {event["execution_id"] for event in fills} == {"X1", "X2"}
    assert all(event["status"] == funnel.STATUS_PASS for event in fills)
    assert all(event["reason"] == funnel.REASON_BROKER_EXECUTION for event in fills)
    assert all(event["order_id"] == str(row.id) for event in fills)
    assert all(
        event["observed_at_source"] == funnel.OBSERVED_FROM_BROKER_EXECUTION for event in fills
    )
    assert {datetime.fromisoformat(event["observed_at"]) for event in fills} == {
        T0,
        T0 + timedelta(minutes=2),
    }
    # Quantity and price stay in `executions`; the funnel never restates them.
    assert all("qty" not in event and "price" not in event for event in fills)


@pytest.mark.asyncio
async def test_submission_sync_and_repeated_polls_record_the_same_facts_once(
    session: AsyncSession,
) -> None:
    broker = _CannedBroker(_result())
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"idem-{uuid4()}")))[0]
    after_submit = {event["event_id"] for event in await _funnel_rows(session)}
    assert len(after_submit) == 3  # one ack + two executions

    # Force the order back open so the sync path re-observes the same result.
    row.status = "ACCEPTED"
    await session.flush()
    await om.sync_statuses_from_broker()

    proc = BrokerUpdateProcessor(session, settings=_exec_settings())
    assert await proc.apply_remote_status(row, "filled", broker.result) == "unchanged"
    assert await proc.apply_remote_status(row, "filled", broker.result) == "unchanged"

    assert {event["event_id"] for event in await _funnel_rows(session)} == after_submit

    report = await _report(session)
    assert report["broker_observations"] == {
        "acknowledged_orders": 1,
        "explicit_broker_executions": 2,
        "execution_detail_unobserved_events": 0,
    }
    assert "broker_acknowledgements" not in report["not_yet_instrumented"]
    assert "fills" not in report["not_yet_instrumented"]


@pytest.mark.asyncio
async def test_polling_alone_records_the_ack_and_executions_once(session: AsyncSession) -> None:
    """An order the poller sees first gets the same records, not duplicates."""
    row = _accepted_order()
    session.add(row)
    await session.flush()
    result = _result()
    proc = BrokerUpdateProcessor(session, settings=_exec_settings())

    assert await proc.apply_remote_status(row, "filled", result) == "updated"
    first = {event["event_id"] for event in await _funnel_rows(session)}
    assert await proc.apply_remote_status(row, "filled", result) == "unchanged"

    assert {event["event_id"] for event in await _funnel_rows(session)} == first
    assert len(await _funnel_rows(session, funnel.STAGE_BROKER_ACK)) == 1
    assert {
        event["execution_id"]
        for event in await _funnel_rows(session, funnel.STAGE_BROKER_EXECUTION)
    } == {"X1", "X2"}


@pytest.mark.asyncio
async def test_each_execution_event_is_keyed_by_order_and_broker_execution_id(
    session: AsyncSession,
) -> None:
    """Two orders reusing a broker execution id stay two separate records."""
    broker = _CannedBroker(_result())
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    first = (await om.submit_validated_intents(_validation(key=f"uniq-a-{uuid4()}")))[0]
    second = (await om.submit_validated_intents(_validation(key=f"uniq-b-{uuid4()}")))[0]
    assert first.id != second.id

    fills = await _funnel_rows(session, funnel.STAGE_BROKER_EXECUTION)
    assert len(fills) == 4
    assert len({event["event_id"] for event in fills}) == 4
    for event in fills:
        assert event["event_id"] == funnel.observation_id(
            funnel.STAGE_BROKER_EXECUTION, event["order_id"], event["execution_id"]
        )
    report = await _report(session)
    assert report["broker_observations"]["explicit_broker_executions"] == 4
    assert report["broker_observations"]["acknowledged_orders"] == 2


@pytest.mark.asyncio
async def test_order_aggregate_fill_is_an_unobserved_execution_stage(
    session: AsyncSession,
) -> None:
    broker = _CannedBroker(_result(raw={"execution_id": "AGG-1", "symbol": "CBA"}))
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"agg-{uuid4()}")))[0]

    events = await _funnel_rows(session, funnel.STAGE_BROKER_EXECUTION)
    assert len(events) == 1
    event = events[0]
    assert event["status"] == funnel.STATUS_UNOBSERVED
    assert event["reason"] == funnel.REASON_EXECUTION_AGGREGATE_ONLY
    # An averaged order-level number is not an execution: no id, no population.
    assert event["execution_id"] is None
    assert event["count"] is None
    assert event["order_id"] == str(row.id)
    assert event["event_id"] == funnel.observation_id(
        funnel.STAGE_BROKER_EXECUTION, str(row.id), "aggregate"
    )

    report = await _report(session)
    assert report["broker_observations"] == {
        "acknowledged_orders": 1,
        "explicit_broker_executions": 0,
        "execution_detail_unobserved_events": 1,
    }
    # The aggregate acknowledges the order but leaves fills uninstrumented.
    assert "broker_acknowledgements" not in report["not_yet_instrumented"]
    assert "fills" in report["not_yet_instrumented"]


@pytest.mark.asyncio
async def test_poll_observed_aggregate_fill_records_unobserved_execution_detail(
    session: AsyncSession,
) -> None:
    """The poller records missing fill detail without treating an aggregate as an execution."""
    row = _accepted_order()
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_exec_settings())
    aggregate = _result(raw={"execution_id": "AGG-9", "symbol": "CBA"})

    assert await proc.apply_remote_status(row, "filled", aggregate) == "updated"
    assert await proc.apply_remote_status(row, "filled", aggregate) == "unchanged"

    assert len(await _funnel_rows(session, funnel.STAGE_BROKER_ACK)) == 1
    details = await _funnel_rows(session, funnel.STAGE_BROKER_EXECUTION)
    assert len(details) == 1
    assert details[0]["status"] == funnel.STATUS_UNOBSERVED
    assert details[0]["reason"] == funnel.REASON_EXECUTION_AGGREGATE_ONLY
    assert details[0]["execution_id"] is None
    assert details[0]["event_id"] == funnel.observation_id(
        funnel.STAGE_BROKER_EXECUTION, str(row.id), "aggregate"
    )
    report = await _report(session)
    assert report["broker_observations"] == {
        "acknowledged_orders": 1,
        "explicit_broker_executions": 0,
        "execution_detail_unobserved_events": 1,
    }
    assert "fills" in report["not_yet_instrumented"]


@pytest.mark.asyncio
async def test_filled_order_without_any_broker_detail_is_unobserved_not_aggregated(
    session: AsyncSession,
) -> None:
    broker = _CannedBroker(_result(filled_qty=0.0, avg_fill_price=None, raw={}))
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"none-{uuid4()}")))[0]

    events = await _funnel_rows(session, funnel.STAGE_BROKER_EXECUTION)
    assert len(events) == 1
    assert events[0]["status"] == funnel.STATUS_UNOBSERVED
    assert events[0]["reason"] == funnel.REASON_EXECUTION_UNAVAILABLE
    assert events[0]["execution_id"] is None
    assert events[0]["event_id"] == funnel.observation_id(
        funnel.STAGE_BROKER_EXECUTION, str(row.id), "missing"
    )
    assert (await _report(session))["broker_observations"]["explicit_broker_executions"] == 0


@pytest.mark.asyncio
async def test_a_rejected_order_is_an_observed_drop_at_the_ack_stage(
    session: AsyncSession,
) -> None:
    broker = _CannedBroker(_result(status=OrderStatus.REJECTED, filled_qty=0.0, raw={}))
    om = OrderManager(session, broker=broker, controls=TradingControls(), settings=_exec_settings())
    row = (await om.submit_validated_intents(_validation(key=f"rej-{uuid4()}")))[0]

    acks = await _funnel_rows(session, funnel.STAGE_BROKER_ACK)
    assert len(acks) == 1
    assert acks[0]["status"] == funnel.STATUS_DROP
    assert acks[0]["order_id"] == str(row.id)
    # A rejected order never reached the execution stage; nothing is written there.
    assert await _funnel_rows(session, funnel.STAGE_BROKER_EXECUTION) == []


@pytest.mark.parametrize(
    ("error", "outcome", "reason"),
    [
        (
            TimeoutError("broker response timed out"),
            funnel.OUTCOME_SUBMIT_TIMEOUT,
            "broker_submit_timeout_without_acknowledgement",
        ),
        (
            BrokerError("ibkr_submit_failed:order rejected"),
            funnel.OUTCOME_SUBMIT_FAILED,
            "broker_submit_failed_without_acknowledgement",
        ),
    ],
)
@pytest.mark.asyncio
async def test_submit_failure_is_unobserved_and_not_counted_as_broker_ack(
    session: AsyncSession, error: Exception, outcome: str, reason: str
) -> None:
    om = OrderManager(
        session,
        broker=_FailingBroker(error),  # type: ignore[arg-type]
        controls=TradingControls(),
        settings=_exec_settings(),
    )
    row = (await om.submit_validated_intents(_validation(key=f"failure-{uuid4()}")))[0]

    acknowledgements = await _funnel_rows(session, funnel.STAGE_BROKER_ACK)
    assert len(acknowledgements) == 1
    event = acknowledgements[0]
    assert event["status"] == funnel.STATUS_UNOBSERVED
    assert event["reason"] == reason
    assert event["order_id"] == str(row.id)
    assert event["event_id"] == funnel.observation_id(funnel.STAGE_BROKER_ACK, row.id, outcome)

    report = await _report(session)
    assert report["broker_observations"]["acknowledged_orders"] == 0
    assert "broker_acknowledgements" in report["not_yet_instrumented"]


@pytest.mark.asyncio
async def test_a_window_without_broker_events_keeps_both_stages_uninstrumented(
    session: AsyncSession,
) -> None:
    """Upstream rows never imply a broker acknowledgement or a fill."""
    ctx = funnel.funnel_context(workflow_id=uuid4(), run_ref="run-1")
    events = funnel.stage_counts(
        ctx,
        {funnel.STAGE_COLLECTION: 12, funnel.STAGE_UNIVERSE: 3},
        stages=(funnel.STAGE_COLLECTION, funnel.STAGE_UNIVERSE, funnel.STAGE_VALIDATOR_RESULT),
    )
    assert await persist_funnel_events(session, [event.as_dict() for event in events]) == 3

    report = await _report(session)
    assert report["broker_observations"] == {
        "acknowledged_orders": 0,
        "explicit_broker_executions": 0,
        "execution_detail_unobserved_events": 0,
    }
    assert report["not_yet_instrumented"] == [
        "upstream_screener_population",
        "broker_acknowledgements",
        "fills",
    ]
    assert report["upstream_screener"]["status"] == "UNOBSERVED"
    assert report["upstream_screener"]["population_count"] is None
    assert all(
        event["stage"] not in {funnel.STAGE_BROKER_ACK, funnel.STAGE_BROKER_EXECUTION}
        for event in report["events"]
    )
