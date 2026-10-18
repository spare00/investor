"""Per-execution broker fill persistence: partials, late fees, cancellations.

Covers the polling path end to end on SQLite: one row per broker execution,
idempotent repeat polls, a commission that lands after the fill, fills carried
by a cancellation, and the legacy order-level aggregate compatibility path.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.brokers.ibkr import UNSET_DOUBLE, IbkrBroker
from app.brokers.models import InternalOrderState
from app.core.config import Settings
from app.core.database import Base
from app.intraday.broker_updates import BrokerUpdateProcessor
from app.intraday.fills import load_fill_records
from app.intraday.pnl import as_utc
from app.models import Execution, Order

T0 = datetime(2026, 10, 15, 3, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


def _settings() -> Settings:
    return Settings(app_env="test", broker_provider="mock")


def _order(
    *,
    broker_order_id: str,
    status: str = "ACCEPTED",
    qty: float = 100,
    side: str = "buy",
    symbol: str = "CBA",
) -> Order:
    return Order(
        id=uuid4(),
        symbol=symbol,
        side=side,
        qty=qty,
        order_type="limit",
        status=status,
        broker_order_id=broker_order_id,
        idempotency_key=f"test-{uuid4()}",
    )


def _fill(
    execution_id: str,
    qty: float,
    price: float,
    executed_at: Any,
    **extra: Any,
) -> dict[str, Any]:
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


class _Remote:
    def __init__(
        self,
        status: str,
        *,
        broker_order_id: str = "b-1",
        raw: dict[str, Any] | None = None,
        filled_qty: float | None = None,
        avg_fill_price: float | None = None,
        submitted_at: datetime | None = None,
    ) -> None:
        self.broker_order_id = broker_order_id
        self.status = SimpleNamespace(value=status)
        self.filled_qty = filled_qty
        self.avg_fill_price = avg_fill_price
        self.submitted_at = submitted_at
        self.raw = raw if raw is not None else {}


class _ReplayBroker:
    """Returns a canned ``OrderResult``-ish per broker order id."""

    def __init__(self, by_id: dict[str, Any]) -> None:
        self._by_id = by_id
        self.asked: list[str] = []

    async def get_order(self, broker_order_id: str) -> Any:
        self.asked.append(broker_order_id)
        return self._by_id.get(broker_order_id)

    async def get_open_orders(self) -> list[Any]:
        return []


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
async def test_repeated_partial_polls_add_each_execution_once(session: AsyncSession) -> None:
    row = _order(broker_order_id="part-1")
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())

    first = _Remote(
        "partially_filled",
        raw={"fills": [_fill("E1", 40, 170.10, T0, commission=1.0, commission_currency="AUD")]},
    )
    assert await proc.apply_remote_status(row, "partially_filled", first) == "updated"
    assert row.status == "PARTIALLY_FILLED"

    # Same poll again: status unchanged, same execution — nothing new.
    assert await proc.apply_remote_status(row, "partially_filled", first) == "unchanged"
    assert len(await _executions(session, row)) == 1

    # Status still unchanged, but a second execution appeared.
    second = _Remote(
        "partially_filled",
        raw={
            "fills": [
                _fill("E1", 40, 170.10, T0, commission=1.0, commission_currency="AUD"),
                _fill(
                    "E2",
                    35,
                    170.20,
                    T0 + timedelta(minutes=2),
                    commission=0.9,
                    commission_currency="AUD",
                ),
            ]
        },
    )
    assert await proc.apply_remote_status(row, "partially_filled", second) == "fills_updated"
    assert await proc.apply_remote_status(row, "partially_filled", second) == "unchanged"

    rows = await _executions(session, row)
    assert [(r.broker_execution_id, r.qty, r.price) for r in rows] == [
        ("E1", 40.0, 170.10),
        ("E2", 35.0, 170.20),
    ]
    # Actual execution instants survive — not the poll time.
    # SQLite does not round-trip timezone offsets despite the timezone-aware
    # model column; the application normalizes database timestamps as UTC.
    assert as_utc(rows[0].executed_at) == T0
    assert as_utc(rows[1].executed_at) == T0 + timedelta(minutes=2)
    assert all(r.raw_payload["timestamp_quality"] == "broker_execution" for r in rows)

    # Terminal fill carries the same two executions plus the closing one.
    final = _Remote(
        "filled",
        filled_qty=100,
        avg_fill_price=170.15,
        raw={
            "fills": [
                _fill("E1", 40, 170.10, T0, commission=1.0, commission_currency="AUD"),
                _fill(
                    "E2",
                    35,
                    170.20,
                    T0 + timedelta(minutes=2),
                    commission=0.9,
                    commission_currency="AUD",
                ),
                _fill(
                    "E3",
                    25,
                    170.15,
                    T0 + timedelta(minutes=5),
                    commission=0.7,
                    commission_currency="AUD",
                ),
            ]
        },
    )
    assert await proc.apply_remote_status(row, "filled", final) == "updated"
    rows = await _executions(session, row)
    # Three executions, no order-level aggregate row piled on top.
    assert [r.broker_execution_id for r in rows] == ["E1", "E2", "E3"]
    assert sum(r.qty for r in rows) == pytest.approx(100.0)
    assert sum(r.raw_payload["commission"] for r in rows) == pytest.approx(2.6)


@pytest.mark.asyncio
async def test_late_commission_lands_on_existing_fill_without_double_counting(
    session: AsyncSession,
) -> None:
    row = _order(broker_order_id="late-fee-1")
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())

    no_fee = _Remote("partially_filled", raw={"fills": [_fill("E1", 40, 170.10, T0)]})
    assert await proc.apply_remote_status(row, "partially_filled", no_fee) == "updated"
    only = (await _executions(session, row))[0]
    assert "commission" not in only.raw_payload

    with_fee = _Remote(
        "partially_filled",
        raw={"fills": [_fill("E1", 40, 170.10, T0, commission=1.25, commission_currency="AUD")]},
    )
    assert await proc.apply_remote_status(row, "partially_filled", with_fee) == "fills_updated"
    rows = await _executions(session, row)
    assert len(rows) == 1
    assert rows[0].raw_payload["commission"] == pytest.approx(1.25)
    assert rows[0].raw_payload["commission_source"] == "late_broker_report"

    # A re-report of the same fee neither adds nor restates it.
    assert await proc.apply_remote_status(row, "partially_filled", with_fee) == "unchanged"
    # A contradictory later value never silently overwrites a known fee.
    conflicting = _Remote(
        "partially_filled",
        raw={"fills": [_fill("E1", 40, 170.10, T0, commission=99.0, commission_currency="AUD")]},
    )
    assert await proc.apply_remote_status(row, "partially_filled", conflicting) == "unchanged"
    rows = await _executions(session, row)
    assert len(rows) == 1
    assert rows[0].raw_payload["commission"] == pytest.approx(1.25)


@pytest.mark.asyncio
async def test_known_zero_fee_is_kept_and_not_treated_as_missing(session: AsyncSession) -> None:
    row = _order(broker_order_id="zero-fee")
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())
    remote = _Remote(
        "filled",
        filled_qty=10,
        avg_fill_price=170.0,
        raw={"fills": [_fill("Z1", 10, 170.0, T0, commission=0.0, commission_currency="AUD")]},
    )
    assert await proc.apply_remote_status(row, "filled", remote) == "updated"
    stored = (await _executions(session, row))[0]
    assert stored.raw_payload["commission"] == 0.0

    fills, skipped = await load_fill_records(session)
    assert skipped == 0
    assert fills[0].fee == 0.0


@pytest.mark.asyncio
async def test_terminal_poll_picks_up_late_fee_within_bounds(session: AsyncSession) -> None:
    fresh = _order(broker_order_id="term-fresh", status="FILLED")
    stale = _order(broker_order_id="term-stale", status="FILLED")
    session.add_all([fresh, stale])
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())

    # Both orders already have their execution recorded, fee still unknown.
    for row in (fresh, stale):
        seeded = _Remote("filled", raw={"fills": [_fill("X-" + row.broker_order_id, 5, 10.0, T0)]})
        await proc.persist_broker_fills(row, seeded, mapped=InternalOrderState.FILLED)
    await session.flush()

    # Push one order outside the lookback window; it must not be re-read.
    old = datetime.now(UTC) - timedelta(days=30)
    stale.created_at = old
    stale.updated_at = old
    await session.flush()

    broker = _ReplayBroker(
        {
            "term-fresh": _Remote(
                "filled",
                raw={
                    "fills": [
                        _fill(
                            "X-term-fresh", 5, 10.0, T0, commission=0.55, commission_currency="AUD"
                        )
                    ]
                },
            ),
            "term-stale": _Remote(
                "filled",
                raw={
                    "fills": [
                        _fill(
                            "X-term-stale", 5, 10.0, T0, commission=0.77, commission_currency="AUD"
                        )
                    ]
                },
            ),
        }
    )
    proc.broker = broker
    out = await proc.poll_terminal_fee_updates(limit=10, lookback_hours=24)
    assert broker.asked == ["term-fresh"]
    assert out["checked"] == 1
    assert out["fees_updated"] == 1
    assert out["inserted"] == 0

    assert (await _executions(session, fresh))[0].raw_payload["commission"] == pytest.approx(0.55)
    assert "commission" not in (await _executions(session, stale))[0].raw_payload

    # A second terminal poll is a no-op: the fee is already known.
    again = await proc.poll_terminal_fee_updates(limit=10, lookback_hours=24)
    assert again["fees_updated"] == 0
    assert again["inserted"] == 0


@pytest.mark.asyncio
async def test_terminal_poll_bounds_are_respected(session: AsyncSession) -> None:
    rows = [_order(broker_order_id=f"bound-{i}", status="FILLED") for i in range(5)]
    session.add_all(rows)
    await session.flush()
    broker = _ReplayBroker({})
    proc = BrokerUpdateProcessor(session, settings=_settings())
    proc.broker = broker
    out = await proc.poll_terminal_fee_updates(limit=2, lookback_hours=24)
    assert out["checked"] == 2
    assert len(broker.asked) == 2
    assert await proc.poll_terminal_fee_updates(limit=0) == {
        "checked": 0,
        "inserted": 0,
        "fees_updated": 0,
        "unknown": 0,
        "reconciliation": 0,
        "errors": 0,
    }


@pytest.mark.asyncio
async def test_cancelled_order_keeps_the_part_that_traded(session: AsyncSession) -> None:
    row = _order(broker_order_id="cancel-part", qty=100)
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())

    partial = _Remote("partially_filled", raw={"fills": [_fill("C1", 30, 170.0, T0)]})
    assert await proc.apply_remote_status(row, "partially_filled", partial) == "updated"

    cancelled = _Remote(
        "cancelled",
        raw={
            "fills": [
                _fill("C1", 30, 170.0, T0),
                _fill(
                    "C2",
                    12,
                    170.05,
                    T0 + timedelta(seconds=30),
                    commission=0.3,
                    commission_currency="AUD",
                ),
            ]
        },
    )
    assert await proc.apply_remote_status(row, "cancelled", cancelled) == "updated"
    assert row.status == "CANCELLED"
    stored = await _executions(session, row)
    assert [r.broker_execution_id for r in stored] == ["C1", "C2"]
    assert sum(r.qty for r in stored) == pytest.approx(42.0)


@pytest.mark.asyncio
async def test_invalid_fill_details_are_marked_unknown_not_invented(session: AsyncSession) -> None:
    row = _order(broker_order_id="bad-fills")
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())

    remote = _Remote(
        "partially_filled",
        submitted_at=T0,
        raw={
            "fills": [
                _fill("", 10, 170.0, T0),  # no broker execution id
                _fill("B2", 10, float("inf"), T0),  # non-finite price
                _fill("B3", UNSET_DOUBLE, 170.0, T0),  # IBKR UNSET_DOUBLE quantity
                _fill("B4", 10, 170.0, None),  # no actual execution timestamp
                _fill("B5", 0, 170.0, T0),  # zero quantity
                _fill("B6", 10, 170.0, "not-a-timestamp"),
                "not-a-dict",
            ]
        },
    )
    assert await proc.apply_remote_status(row, "partially_filled", remote) == "updated"
    assert await _executions(session, row) == []
    assert row.raw_payload["execution_details_missing"] is True
    assert row.raw_payload["unusable_broker_fills"] == 7


@pytest.mark.asyncio
async def test_fee_in_other_currency_is_unavailable_not_netted(session: AsyncSession) -> None:
    matched = _order(broker_order_id="ccy-match", symbol="CBA")
    crossed = _order(broker_order_id="ccy-cross", symbol="BHP")
    session.add_all([matched, crossed])
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())

    await proc.apply_remote_status(
        matched,
        "filled",
        _Remote(
            "filled",
            raw={"fills": [_fill("M1", 10, 170.0, T0, commission=1.1, commission_currency="AUD")]},
        ),
    )
    await proc.apply_remote_status(
        crossed,
        "filled",
        _Remote(
            "filled",
            raw={"fills": [_fill("X1", 10, 40.0, T0, commission=1.1, commission_currency="USD")]},
        ),
    )

    records, _ = await load_fill_records(session)
    by_symbol = {record.symbol: record for record in records}
    assert by_symbol["CBA"].currency == "AUD"
    assert by_symbol["CBA"].fee == pytest.approx(1.1)
    # AUD asset, USD commission, no FX here — the fee is unavailable, not netted.
    assert by_symbol["BHP"].currency == "AUD"
    assert by_symbol["BHP"].fee is None
    # The raw commission is still on record for later FX-aware accounting.
    stored = (await _executions(session, crossed))[0]
    assert stored.raw_payload["commission"] == pytest.approx(1.1)
    assert stored.raw_payload["commission_currency"] == "USD"


@pytest.mark.asyncio
async def test_legacy_aggregate_path_requires_explicit_qty_and_price(
    session: AsyncSession,
) -> None:
    good = _order(broker_order_id="agg-good", qty=7)
    no_qty = _order(broker_order_id="agg-no-qty", qty=7)
    session.add_all([good, no_qty])
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())

    assert (
        await proc.apply_remote_status(
            good,
            "filled",
            _Remote("filled", filled_qty=7, avg_fill_price=12.5, submitted_at=T0, raw={}),
        )
        == "updated"
    )
    stored = (await _executions(session, good))[0]
    assert stored.qty == 7.0
    assert stored.raw_payload["fill_source"] == "order_aggregate"
    assert stored.raw_payload["timestamp_quality"] == "submission_or_observation"
    assert as_utc(stored.executed_at) == T0

    # No filled_qty from the broker: the order's requested size is not evidence.
    assert (
        await proc.apply_remote_status(
            no_qty,
            "filled",
            _Remote("filled", filled_qty=None, avg_fill_price=12.5, submitted_at=T0, raw={}),
        )
        == "updated"
    )
    assert await _executions(session, no_qty) == []
    assert no_qty.raw_payload["execution_details_missing"] is True


@pytest.mark.asyncio
async def test_aggregate_row_is_adopted_by_its_own_execution(session: AsyncSession) -> None:
    row = _order(broker_order_id="adopt-1", qty=7)
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())
    await proc.apply_remote_status(
        row,
        "filled",
        _Remote(
            "filled",
            filled_qty=7,
            avg_fill_price=12.5,
            submitted_at=T0,
            raw={"execution_id": "A1"},
        ),
    )
    assert len(await _executions(session, row)) == 1

    later = _Remote(
        "filled",
        raw={
            "fills": [
                _fill(
                    "A1",
                    7,
                    12.5,
                    T0 + timedelta(minutes=9),
                    commission=0.4,
                    commission_currency="AUD",
                )
            ]
        },
    )
    assert await proc.apply_remote_status(row, "filled", later) == "fills_updated"
    stored = await _executions(session, row)
    assert len(stored) == 1  # upgraded in place, not duplicated
    assert stored[0].raw_payload["fill_source"] == "broker_execution"
    assert stored[0].raw_payload["adopted_from_aggregate"] is True
    assert as_utc(stored[0].executed_at) == T0 + timedelta(minutes=9)
    assert stored[0].raw_payload["commission"] == pytest.approx(0.4)
    assert await proc.apply_remote_status(row, "filled", later) == "unchanged"
    assert len(await _executions(session, row)) == 1


@pytest.mark.asyncio
async def test_aggregate_row_conflicting_with_per_fill_detail_fails_closed(
    session: AsyncSession,
) -> None:
    row = _order(broker_order_id="conflict-1", qty=100)
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())
    await proc.apply_remote_status(
        row,
        "filled",
        _Remote("filled", filled_qty=100, avg_fill_price=170.14, submitted_at=T0, raw={}),
    )
    assert len(await _executions(session, row)) == 1

    detailed = _Remote(
        "filled",
        raw={
            "fills": [
                _fill("D1", 60, 170.10, T0),
                _fill("D2", 40, 170.20, T0 + timedelta(minutes=1)),
            ]
        },
    )
    assert await proc.apply_remote_status(row, "filled", detailed) == "reconciliation"
    assert row.status == "RECONCILIATION_REQUIRED"
    # Fail closed: the aggregate 100 is not joined by another 100 of detail.
    stored = await _executions(session, row)
    assert len(stored) == 1
    assert sum(r.qty for r in stored) == pytest.approx(100.0)
    meta = row.raw_payload["fill_reconciliation"]
    assert meta["reason"] == "aggregate_execution_conflicts_with_broker_fills"
    assert meta["aggregate_qty"] == pytest.approx(100.0)
    assert meta["broker_fill_qty"] == pytest.approx(100.0)
    assert meta["broker_execution_ids"] == ["D1", "D2"]


def _ibkr_broker() -> IbkrBroker:
    return IbkrBroker(
        Settings(
            broker_provider="ibkr",
            broker_environment="paper",
            enable_broker_connection=True,
            enable_live_trading=False,
            ibkr_port=4002,
            app_env="development",
        )
    )


def _trade(fills: list[Any], *, status: str = "Filled") -> Any:
    contract = SimpleNamespace(
        symbol="CBA", currency="AUD", exchange="SMART", primaryExchange="ASX", conId=11
    )
    order = SimpleNamespace(
        action="BUY", totalQuantity=75, orderType="LMT", lmtPrice=170.5, orderRef="ref", permId=99
    )
    order_status = SimpleNamespace(
        status=status,
        filled=75,
        remaining=0,
        avgFillPrice=170.15,
        orderId=42,
        permId=99,
        whyHeld="",
    )
    return SimpleNamespace(order=order, contract=contract, orderStatus=order_status, fills=fills)


def _ib_fill(
    exec_id: str, shares: float, price: float, when: Any, commission: Any, ccy: str
) -> Any:
    return SimpleNamespace(
        execution=SimpleNamespace(
            execId=exec_id,
            shares=shares,
            price=price,
            time=when,
            side="BOT",
            exchange="ASX",
            acctNumber="DU123",
        ),
        commissionReport=SimpleNamespace(commission=commission, currency=ccy),
    )


def test_ibkr_fills_separate_asset_and_commission_currency() -> None:
    broker = _ibkr_broker()
    result = broker._trade_to_result(
        _trade(
            [_ib_fill("E1", 40, 170.10, T0, 1.0, "USD"), _ib_fill("E2", 35, 170.20, T0, 0.9, "USD")]
        )
    )
    raw = result.raw or {}
    assert raw["currency"] == "AUD"
    assert raw["exchange"] == "ASX"
    assert raw["venue"] == "AU"
    assert [f["currency"] for f in raw["fills"]] == ["AUD", "AUD"]
    assert [f["commission_currency"] for f in raw["fills"]] == ["USD", "USD"]
    assert [f["executed_at"] for f in raw["fills"]] == [T0.isoformat(), T0.isoformat()]
    assert [f["account"] for f in raw["fills"]] == ["DU123", "DU123"]
    assert [f["side"] for f in raw["fills"]] == ["buy", "buy"]


def test_ibkr_never_emits_an_aggregate_commission_alongside_per_fill_fees() -> None:
    broker = _ibkr_broker()
    raw = broker._trade_to_result(
        _trade(
            [_ib_fill("E1", 40, 170.10, T0, 1.0, "AUD"), _ib_fill("E2", 35, 170.20, T0, 0.9, "AUD")]
        )
    ).raw
    assert raw is not None
    # An order-level fee key here would be added to the per-fill fees downstream.
    assert "commission" not in raw
    assert raw["commission_source"] == "per_fill"
    assert raw["fills_commission_total"] == pytest.approx(1.9)


def test_ibkr_unset_double_commission_is_not_a_known_fee() -> None:
    broker = _ibkr_broker()
    raw = broker._trade_to_result(_trade([_ib_fill("E1", 40, 170.10, T0, UNSET_DOUBLE, "AUD")])).raw
    assert raw is not None
    assert raw["fills"][0]["commission"] is None
    assert raw["fills_commission_total"] is None
    assert "commission" not in raw


@pytest.mark.asyncio
async def test_unset_double_fee_never_becomes_a_fill_fee(session: AsyncSession) -> None:
    row = _order(broker_order_id="unset-fee")
    session.add(row)
    await session.flush()
    proc = BrokerUpdateProcessor(session, settings=_settings())
    await proc.apply_remote_status(
        row,
        "filled",
        _Remote(
            "filled",
            raw={
                "fills": [
                    _fill("U1", 10, 170.0, T0, commission=UNSET_DOUBLE, commission_currency="AUD")
                ]
            },
        ),
    )
    stored = (await _executions(session, row))[0]
    assert "commission" not in stored.raw_payload
    fills, _ = await load_fill_records(session)
    assert fills[0].fee is None
