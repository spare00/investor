"""Evidence gathering and the HTTP contract for the AU order-path diagnostic.

The classification itself is covered in ``test_au_order_path.py``. This file
covers what only appears at the edges: the real rows the report is built
from, the submit-failure event matched back by idempotency key, truncation
declared instead of under-reporting, and a scan that leaves the order table
exactly as it found it.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import Base, get_db_session
from app.main import app as fastapi_app
from app.models import BrokerOrderEvent, Execution, Order, PositionLifecycle, SystemEvent
from app.observability.au_order_path import Ack, Protection, Shaping, VenueBasis
from app.observability.au_order_path_store import au_order_path_report

START = datetime(2026, 10, 1, tzinfo=UTC)
END = START + timedelta(days=1)
AT = START + timedelta(hours=2)
ENDPOINT = "/execution/au-order-path"


def au_order(
    *,
    key: str,
    symbol: str = "BHP",
    status: str = "FILLED",
    order_type: str = "limit",
    limit_price: float | None = 41.2,
    stop_price: float | None = None,
    broker_order_id: str | None = "perm-1",
    raw_payload: dict[str, Any] | None = None,
    created_at: datetime = AT,
) -> Order:
    payload: dict[str, Any] = {"venue": "AU", "con_id": 1234, "thesis": "test"}
    payload.update(raw_payload or {})
    return Order(
        id=uuid4(),
        idempotency_key=key,
        symbol=symbol,
        side="buy",
        qty=100.0,
        order_type=order_type,
        limit_price=limit_price,
        stop_price=stop_price,
        status=status,
        broker_order_id=broker_order_id,
        submitted_at=created_at,
        created_at=created_at,
        updated_at=created_at,
        raw_payload=payload,
    )


def broker_block(**fields: Any) -> dict[str, Any]:
    base = {
        "status": "Filled",
        "order_type": "limit",
        "limit_price": 41.2,
        "currency": "AUD",
        "exchange": "ASX",
        "venue": "AU",
        "con_id": 1234,
    }
    base.update(fields)
    return {"broker": base}


def execution_row(order: Order, *, execution_id: str = "exec-1") -> Execution:
    return Execution(
        id=uuid4(),
        order_id=order.id,
        broker_execution_id=execution_id,
        symbol=order.symbol,
        qty=100.0,
        price=41.1,
        executed_at=AT + timedelta(minutes=1),
        created_at=AT,
        updated_at=AT,
        raw_payload={
            "fill_source": "broker_execution",
            "execution_id": execution_id,
            "currency": "AUD",
            "exchange": "ASX",
            "venue": "AU",
        },
    )


def submit_failure(key: str, message: str) -> SystemEvent:
    return SystemEvent(
        id=uuid4(),
        level="error",
        event_type="broker_submit_failed",
        message=message,
        context={"symbol": "WES", "idempotency_key": key},
        created_at=AT,
        updated_at=AT,
    )


def au_lifecycle(symbol: str = "BHP", *, venue: str = "AU") -> PositionLifecycle:
    return PositionLifecycle(
        id=uuid4(),
        symbol=symbol,
        status="OPEN",
        venue=venue,
        currency="AUD",
        stop_price=38.0,
        stop_status="WORKING",
        protection_submitted=True,
        opened_at=START + timedelta(hours=1),
        created_at=AT,
        updated_at=AT,
    )


async def seed(session: AsyncSession) -> dict[str, Order]:
    filled = au_order(key="key-filled")
    filled.raw_payload = {**filled.raw_payload, **broker_block()}
    rejected = au_order(
        key="key-rejected",
        symbol="WES",
        status="REJECTED",
        broker_order_id=None,
        raw_payload={"error": "ibkr_submit_failed:Error 10311 precautionary setting"},
    )
    stop = au_order(
        key="key-stop",
        order_type="stop",
        limit_price=None,
        stop_price=38.0,
        broker_order_id="perm-3",
        raw_payload=broker_block(order_type="STP", limit_price=None, status="Submitted"),
    )
    us = au_order(
        key="key-us",
        symbol="NVDA",
        raw_payload={
            "venue": "US",
            **broker_block(currency="USD", exchange="NASDAQ", venue="US"),
        },
    )
    outside = au_order(key="key-outside", created_at=START - timedelta(days=2))
    for row in (filled, rejected, stop, us, outside):
        session.add(row)
    session.add(execution_row(filled))
    session.add(
        BrokerOrderEvent(
            id=uuid4(),
            order_id=filled.id,
            broker_order_id="perm-1",
            event_type="filled",
            broker_status="Filled",
            event_at=AT + timedelta(minutes=1),
            created_at=AT,
            updated_at=AT,
        )
    )
    session.add(submit_failure("key-rejected", "ibkr_submit_failed:Error 10311 precautionary"))
    session.add(au_lifecycle())
    session.add(au_lifecycle("NVDA", venue="US"))
    await session.commit()
    return {"filled": filled, "rejected": rejected, "stop": stop, "us": us, "outside": outside}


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
async def test_report_is_built_from_the_persisted_rows(session: AsyncSession) -> None:
    rows = await seed(session)

    result = await au_order_path_report(session, start=START, end=END)

    # The pre-period order and the US order are scanned but not diagnosed as AU.
    assert result["scope"]["orders_scanned"] == 4
    assert result["scope"]["au_orders"] == 3
    assert result["scope"]["not_au_orders"] == 1
    by_id = {row["order_id"]: row for row in result["orders"]}
    assert str(rows["outside"].id) not in by_id
    assert str(rows["us"].id) not in by_id

    filled = by_id[str(rows["filled"].id)]
    assert filled["venue_evidence"]["basis"] == VenueBasis.BROKER_CONFIRMED_AU.value
    assert filled["shaping"]["classification"] == Shaping.MARKETABLE_LIMIT.value
    assert filled["execution"]["explicit_executions"] == 1
    assert filled["broker_ack"]["broker_event_statuses"] == ["Filled"]

    stop = by_id[str(rows["stop"].id)]
    assert stop["shaping"]["classification"] == Shaping.RESTING_STOP_PRESERVED.value
    assert stop["execution"]["status"] == "UNOBSERVED"

    assert result["sources"]["venue_basis"].startswith("recorded_order_and_broker_evidence")
    assert result["truncated"] == {
        "orders": False,
        "executions": False,
        "broker_events": False,
        "submit_failure_events": False,
        "lifecycles": False,
    }


@pytest.mark.asyncio
async def test_submit_failure_event_is_matched_by_idempotency_key(session: AsyncSession) -> None:
    rows = await seed(session)

    result = await au_order_path_report(session, start=START, end=END)

    by_id = {row["order_id"]: row for row in result["orders"]}
    ack = by_id[str(rows["rejected"].id)]["broker_ack"]
    assert ack["outcome"] == Ack.REJECTED.value
    assert ack["reason_code"] == "ROUTING_PRECAUTION"
    assert ack["submit_failure_event_types"] == ["broker_submit_failed"]
    assert result["stages"]["broker_ack"]["rejection_reasons"] == {"ROUTING_PRECAUTION": 1}


@pytest.mark.asyncio
async def test_only_au_lifecycles_are_scanned_and_matched(session: AsyncSession) -> None:
    await seed(session)

    result = await au_order_path_report(session, start=START, end=END)

    assert result["protection"]["lifecycles_scanned"] == 1
    row = result["protection"]["lifecycles"][0]
    assert (row["symbol"], row["status"]) == ("BHP", Protection.STOP_ORDER_OBSERVED.value)


@pytest.mark.asyncio
async def test_truncated_scan_says_so_instead_of_under_reporting(session: AsyncSession) -> None:
    await seed(session)

    result = await au_order_path_report(session, start=START, end=END, order_limit=2)

    assert result["truncated"]["orders"] is True
    assert result["sources"]["order_rows_read"] == 2

    with pytest.raises(ValueError, match="order_limit_must_be_between"):
        await au_order_path_report(session, start=START, end=END, order_limit=0)
    with pytest.raises(ValueError, match="naive_bound"):
        await au_order_path_report(session, start=datetime(2026, 10, 1), end=END)


async def row_counts(session: AsyncSession) -> dict[str, int]:
    out: dict[str, int] = {}
    for label, model in (("orders", Order), ("fills", Execution), ("events", SystemEvent)):
        result = await session.execute(select(func.count()).select_from(model))
        out[label] = int(result.scalar_one())
    return out


@pytest.mark.asyncio
async def test_the_scan_changes_nothing_it_reads(session: AsyncSession) -> None:
    rows = await seed(session)
    before = await row_counts(session)

    await au_order_path_report(session, start=START, end=END)

    assert await row_counts(session) == before
    reloaded = (
        await session.execute(select(Order).where(Order.id == rows["rejected"].id))
    ).scalar_one()
    assert reloaded.status == "REJECTED"
    assert reloaded.raw_payload["error"].startswith("ibkr_submit_failed")


@pytest.fixture
def http_client(tmp_path):
    """TestClient on a file-backed SQLite DB shared across event loops."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'au_order_path.db'}"
    engine = create_async_engine(url, poolclass=NullPool)

    async def _prepare() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as sess:
            await seed(sess)
        await engine.dispose()

    asyncio.run(_prepare())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with factory() as sess:
            yield sess

    fastapi_app.dependency_overrides[get_db_session] = _override_db
    try:
        yield TestClient(fastapi_app)
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        asyncio.run(engine.dispose())


def test_endpoint_serves_the_read_only_diagnosis(http_client) -> None:
    response = http_client.get(
        ENDPOINT,
        params={"period_start": START.isoformat(), "period_end": END.isoformat()},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == "au_order_path_v1"
    assert body["read_only"] is True
    assert body["scope"]["au_orders"] == 3
    assert "code_sha" in body and "config_hash" in body
    codes = {item["code"] for item in body["findings"]}
    assert "BROKER_REJECTED_AU_ORDER" in codes
    assert "AU_ORDER_EVIDENCE_ABSENT" not in codes


def test_endpoint_rejects_unusable_bounds_and_limits(http_client) -> None:
    naive = http_client.get(
        ENDPOINT,
        params={"period_start": "2026-10-01T00:00:00", "period_end": "2026-10-02T00:00:00"},
    )
    assert naive.status_code == 400
    assert "naive_bound" in naive.json()["detail"]

    reversed_range = http_client.get(
        ENDPOINT,
        params={"period_start": END.isoformat(), "period_end": START.isoformat()},
    )
    assert reversed_range.status_code == 400
    assert "reversed_bounds" in reversed_range.json()["detail"]

    out_of_range = http_client.get(
        ENDPOINT,
        params={
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "order_limit": 0,
        },
    )
    assert out_of_range.status_code == 422


def test_endpoint_reports_absence_when_no_au_order_is_recorded(http_client) -> None:
    quiet_start = START - timedelta(days=10)
    response = http_client.get(
        ENDPOINT,
        params={
            "period_start": quiet_start.isoformat(),
            "period_end": (quiet_start + timedelta(hours=1)).isoformat(),
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scope"]["au_orders"] == 0
    assert [item["code"] for item in body["findings"]] == ["AU_ORDER_EVIDENCE_ABSENT"]

