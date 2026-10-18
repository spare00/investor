"""A position is only protected when its own stop is actually resting.

Regression: `_submit_protection_stop` treated *any* working same-side order as
protection, so a take-profit limit or another lifecycle's order on the same
dual-listed ticker was enough to mark the row protected with nothing standing
between it and a gap. 86 of 259 lifecycles never got a stop, and no stop order
ever filled.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.config import Settings
from app.core.database import Base
from app.intraday.monitor import PositionMonitor
from app.intraday.service import IntradayService
from app.models import Order, PositionLifecycle

NOW = datetime(2026, 9, 26, 15, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset_controls():
    from app.execution.safety_controls import trading_controls

    trading_controls.clear_emergency()
    trading_controls.resume()
    yield
    trading_controls.clear_emergency()
    trading_controls.resume()


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


def _settings(**kwargs: object) -> Settings:
    base: dict[str, object] = {
        "app_env": "test",
        "broker_provider": "mock",
        "broker_environment": "paper",
        "enable_broker_orders": False,
        "enable_live_trading": False,
        "starting_cash": 100_000.0,
    }
    base.update(kwargs)
    return Settings(**base)  # type: ignore[arg-type]


def _lifecycle(**overrides: object) -> PositionLifecycle:
    defaults: dict[str, object] = {
        "id": uuid4(),
        "symbol": "GOOGL",
        "status": "OPEN",
        "quantity": 100.0,
        "average_entry_price": 338.56,
        "current_price": 340.00,
        "stop_price": 333.00,
        "protection_submitted": False,
        "opened_at": NOW,
    }
    defaults.update(overrides)
    return PositionLifecycle(**defaults)


def _order(**overrides: object) -> Order:
    defaults: dict[str, object] = {
        "id": uuid4(),
        "idempotency_key": f"k-{uuid4()}",
        "symbol": "GOOGL",
        "side": "sell",
        "qty": 100.0,
        "order_type": "stop",
        "stop_price": 333.00,
        "status": "submitted",
    }
    defaults.update(overrides)
    return Order(**defaults)


@pytest.mark.asyncio
async def test_a_short_position_is_reported_as_unprotected(session: AsyncSession) -> None:
    """`qty > 0` meant the entire short book never asked for a stop."""
    lc = _lifecycle(symbol="BHP", quantity=-798.0, average_entry_price=60.56, stop_price=62.50)
    session.add(lc)
    await session.flush()

    monitor = PositionMonitor(session, settings=_settings())
    result = await monitor.evaluate(lc, current_price=60.70, equity=976_000.0)

    assert "protection_order_missing" in result.reasons


@pytest.mark.asyncio
async def test_a_long_position_is_still_reported(session: AsyncSession) -> None:
    lc = _lifecycle()
    session.add(lc)
    await session.flush()

    monitor = PositionMonitor(session, settings=_settings())
    result = await monitor.evaluate(lc, current_price=340.0, equity=100_000.0)

    assert "protection_order_missing" in result.reasons


@pytest.mark.asyncio
async def test_a_take_profit_limit_does_not_count_as_protection(session: AsyncSession) -> None:
    lc = _lifecycle()
    session.add(lc)
    # Same symbol, same side, working — but a target, not a stop.
    session.add(_order(order_type="limit", stop_price=None, limit_price=350.0))
    await session.flush()

    svc = IntradayService(session, settings=_settings())
    await svc._submit_protection_stop(lc)

    assert lc.protection_submitted is False


@pytest.mark.asyncio
async def test_another_lifecycles_stop_does_not_count(session: AsyncSession) -> None:
    lc = _lifecycle()
    other = _lifecycle()
    session.add_all([lc, other])
    session.add(_order(idempotency_key=f"protect-stop:{other.id}:333.0000"))
    await session.flush()

    svc = IntradayService(session, settings=_settings())
    await svc._submit_protection_stop(lc)

    assert lc.protection_submitted is False


@pytest.mark.asyncio
async def test_its_own_resting_stop_does_count(session: AsyncSession) -> None:
    lc = _lifecycle()
    session.add(lc)
    session.add(_order(idempotency_key=f"protect-stop:{lc.id}:333.0000"))
    await session.flush()

    svc = IntradayService(session, settings=_settings())
    submitted = await svc._submit_protection_stop(lc)

    assert submitted == 0
    assert lc.protection_submitted is True


@pytest.mark.asyncio
async def test_mixed_case_rows_still_match(session: AsyncSession) -> None:
    """The orders table holds both `stop`/`stp` and `FILLED`/`filled`."""
    lc = _lifecycle()
    session.add(lc)
    session.add(
        _order(
            idempotency_key=f"protect-stop:{lc.id}:333.0000",
            order_type="STP",
            status="SUBMITTED",
        )
    )
    await session.flush()

    svc = IntradayService(session, settings=_settings())
    await svc._submit_protection_stop(lc)

    assert lc.protection_submitted is True


@pytest.mark.asyncio
async def test_a_stop_left_behind_by_the_trail_is_not_treated_as_current(
    session: AsyncSession,
) -> None:
    """Breakeven trail moved the stop to entry; the resting order is stale."""
    lc = _lifecycle(stop_price=338.56)
    session.add(lc)
    session.add(_order(idempotency_key=f"protect-stop:{lc.id}:333.0000", stop_price=333.00))
    await session.flush()

    svc = IntradayService(session, settings=_settings())
    await svc._submit_protection_stop(lc)

    # Not silently accepted as protection at the outgrown level.
    assert lc.protection_submitted is False


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity", [564.0, 188.0, -188.0])
async def test_broker_size_change_invalidates_protection(
    session: AsyncSession, quantity: float
) -> None:
    lc = _lifecycle(quantity=376.0, protection_submitted=True)
    session.add(lc)
    await session.flush()
    monitor = PositionMonitor(session, settings=_settings())
    synced = await monitor.ensure_lifecycle_from_broker(
        symbol=lc.symbol, quantity=quantity, avg_entry=338.56, venue="US"
    )
    assert synced.id == lc.id
    assert synced.protection_submitted is False


@pytest.mark.asyncio
async def test_unchanged_broker_size_preserves_protection(session: AsyncSession) -> None:
    lc = _lifecycle(protection_submitted=True)
    session.add(lc)
    await session.flush()
    synced = await PositionMonitor(session, settings=_settings()).ensure_lifecycle_from_broker(
        symbol=lc.symbol, quantity=100.0, avg_entry=338.56, venue="US"
    )
    assert synced.protection_submitted is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_status", ["canceled", "cancel_pending", "filled"])
@pytest.mark.parametrize("quantity", [564.0, 188.0])
async def test_same_price_stop_is_resized_only_after_confirmed_cancellation(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, cancel_status: str, quantity: float
) -> None:
    from app.execution.order_manager import OrderManager

    lc = _lifecycle(quantity=quantity, protection_submitted=True)
    old = _order(qty=376.0, idempotency_key=f"protect-stop:{lc.id}:333.0000")
    session.add_all([lc, old])
    await session.flush()
    submitted = []

    async def cancel(_self, order_id):
        assert order_id == old.id
        old.status = cancel_status
        return old

    async def submit(_self, validation):
        submitted.extend(validation.intents)
        return [_order(qty=quantity, status="accepted")]

    monkeypatch.setattr(OrderManager, "cancel_order", cancel)
    monkeypatch.setattr(OrderManager, "submit_validated_intents", submit)
    monkeypatch.setattr(
        "app.brokers.mock.MockBroker.get_positions",
        AsyncMock(return_value=[{"symbol": lc.symbol, "qty": quantity, "venue": "US"}]),
    )
    svc = IntradayService(session, settings=_settings())
    count = await svc._submit_protection_stop(lc)
    if cancel_status == "canceled":
        assert count == 1
        assert lc.protection_submitted is True
        assert len(submitted) == 1
        assert submitted[0].quantity == quantity
        assert submitted[0].idempotency_key != old.idempotency_key
    else:
        assert count == 0
        assert lc.protection_submitted is False
        assert submitted == []


@pytest.mark.asyncio
async def test_partial_stop_is_not_claimed_as_protected_when_paused(
    session: AsyncSession,
) -> None:
    from app.execution.safety_controls import TradingControls

    lc = _lifecycle(quantity=564.0, protection_submitted=True)
    session.add_all([lc, _order(qty=376.0, idempotency_key=f"protect-stop:{lc.id}:333.0000")])
    await session.flush()
    controls = TradingControls()
    controls.pause("test")
    svc = IntradayService(session, settings=_settings(), controls=controls)
    assert await svc._submit_protection_stop(lc) == 0
    assert lc.protection_submitted is False


@pytest.mark.asyncio
async def test_monitor_rechecks_preexisting_protection_flag(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    lc = _lifecycle(protection_submitted=True, opened_at=datetime.now(UTC))
    session.add(lc)
    await session.flush()
    svc = IntradayService(session, settings=_settings(enable_intraday_monitoring=True))
    monkeypatch.setattr(svc, "_should_auto_submit_hard_stops", lambda _caps: True)
    submit = AsyncMock(return_value=0)
    monkeypatch.setattr(svc, "_submit_protection_stop", submit)
    await svc.monitor_all(prices={lc.symbol: 340.0})
    submit.assert_awaited_once_with(lc)


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_qty", [464.0, 0.0, -10.0, float("nan")])
async def test_cancel_time_fill_blocks_stale_replacement_and_retry(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, broker_qty: float
) -> None:
    from app.execution.order_manager import OrderManager

    lc = _lifecycle(quantity=564.0, protection_submitted=True)
    old = _order(qty=376.0, idempotency_key=f"protect-stop:{lc.id}:333.0000")
    session.add_all([lc, old])
    await session.flush()
    calls = []

    async def cancel(_self, _order_id):
        calls.append("cancel")
        old.status = "canceled"
        return old

    async def positions(_self):
        calls.append("positions")
        return [{"symbol": lc.symbol, "qty": broker_qty, "venue": "US"}]

    submit = AsyncMock(return_value=[])
    monkeypatch.setattr(OrderManager, "cancel_order", cancel)
    monkeypatch.setattr(OrderManager, "submit_validated_intents", submit)
    monkeypatch.setattr("app.brokers.mock.MockBroker.get_positions", positions)
    svc = IntradayService(session, settings=_settings())
    assert await svc._submit_protection_stop(lc) == 0
    assert calls == ["cancel", "positions"]
    assert lc.protection_submitted is False
    # A terminal old order disappears from the working set. That must not
    # permit a retry using the same stale lifecycle quantity.
    assert await svc._submit_protection_stop(lc) == 0
    submit.assert_not_awaited()
    if broker_qty == 464.0:
        await svc.monitor.ensure_lifecycle_from_broker(
            symbol=lc.symbol, quantity=464.0, avg_entry=338.56, venue="US"
        )
        await svc._submit_protection_stop(lc)
        submit.assert_awaited_once()
        assert submit.await_args.args[0].intents[0].quantity == 464.0


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["missing", "duplicate", "wrong_contract", "error"])
async def test_replacement_requires_unambiguous_broker_position(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    from app.execution.order_manager import OrderManager

    lc = _lifecycle(con_id=123, quantity=564.0)
    session.add(lc)
    await session.flush()
    row = {"symbol": lc.symbol, "qty": 564.0, "con_id": 123, "venue": "US"}
    rows = {
        "missing": [],
        "duplicate": [row, row],
        "wrong_contract": [{**row, "con_id": 456}],
        "error": [],
    }[evidence]
    getter = AsyncMock(return_value=rows)
    if evidence == "error":
        getter.side_effect = RuntimeError("broker timeout")
    monkeypatch.setattr("app.brokers.mock.MockBroker.get_positions", getter)
    submit = AsyncMock(return_value=[])
    monkeypatch.setattr(OrderManager, "submit_validated_intents", submit)
    assert await IntradayService(session, settings=_settings())._submit_protection_stop(lc) == 0
    submit.assert_not_awaited()
    assert lc.protection_submitted is False


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_evidence", [{"filled_qty": 100.0}, {"fills": [{"qty": 100.0}]}])
async def test_fill_bearing_cancel_requires_reconciliation_despite_stale_broker_cache(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, cancel_evidence: dict
) -> None:
    from app.execution.order_manager import OrderManager

    lc = _lifecycle(quantity=564.0, protection_submitted=True)
    old = _order(qty=376.0, idempotency_key=f"protect-stop:{lc.id}:333.0000")
    session.add_all([lc, old])
    await session.flush()

    async def cancel(_self, _order_id):
        old.status = "canceled"
        old.raw_payload = {"broker_cancel": cancel_evidence}
        return old

    monkeypatch.setattr(OrderManager, "cancel_order", cancel)
    submit = AsyncMock(return_value=[])
    monkeypatch.setattr(OrderManager, "submit_validated_intents", submit)
    # IBKR portfolio updates may lag the execution response. Even an
    # apparently agreeing position must not override the observed fill.
    monkeypatch.setattr(
        "app.brokers.mock.MockBroker.get_positions",
        AsyncMock(return_value=[{"symbol": lc.symbol, "qty": 564.0, "venue": "US"}]),
    )
    svc = IntradayService(session, settings=_settings())
    assert await svc._submit_protection_stop(lc) == 0
    await session.refresh(lc)
    assert lc.reconciliation_required is True
    assert lc.protection_submitted is False
    assert await svc._submit_protection_stop(lc) == 0
    submit.assert_not_awaited()
