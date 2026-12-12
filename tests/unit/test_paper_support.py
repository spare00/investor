from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.brokers.ibkr import IbkrBroker
from app.execution.paper_support import TAG, gap_exit_available, prepare, verify_route
from app.intraday.monitor import PositionMonitor
from app.models import Execution
from tests.unit.test_execution_validator import NOW, _buy_decision
from tests.unit.test_protection_stop import _order, _settings
from tests.unit.test_protection_stop import session as session


def route():
    cfg = _settings(
        paper_short_support=True,
        trading_mode="paper",
        enable_broker_connection=True,
        broker_provider="ibkr",
        ibkr_account="",
        ibkr_port=4002,
    )
    ib = Mock()
    ib.isConnected.return_value = True
    ib.managedAccounts.return_value = ["DU1234"]
    return cfg, ib


@pytest.mark.asyncio
async def test_new_short_signal_and_exclusions(monkeypatch, session):
    cfg, ib = route()
    broker = IbkrBroker(cfg)
    broker._ensure_connected = AsyncMock(return_value=ib)
    broker._qualify_stock = AsyncMock()
    broker.get_positions = AsyncMock(return_value=[])
    bars = [
        SimpleNamespace(date=date(2026, 7, 27) + timedelta(days=i), low=90 + i) for i in range(5)
    ]
    bars.append(SimpleNamespace(date=NOW.date(), low=1))
    ib.reqHistoricalDataAsync = AsyncMock(return_value=bars)
    monkeypatch.setattr("app.brokers.factory.get_broker", lambda _: broker)
    decision = _buy_decision()
    portfolio = SimpleNamespace(positions=[])

    async def run(horizon="short"):
        return await prepare(decision, portfolio, {"QQQ": horizon}, {"QQQ": 100}, cfg, [])

    updated, symbols = await run()
    assert symbols == {"QQQ"} and updated.symbol_actions[0].stop_loss == 90
    from sqlalchemy import select

    from app.execution.firm_execution import materialize_cio_decision
    from app.models import OrderIntent
    from app.risk import PortfolioRiskView

    monkeypatch.setattr(
        "app.execution.firm_execution.resolve_execution_prices",
        AsyncMock(return_value=({"QQQ": 100.0}, [])),
    )
    view = PortfolioRiskView(equity=25000, cash=25000, cash_pct=100, gross_exposure_pct=0)
    result = await materialize_cio_decision(
        session,
        decision,
        settings=cfg,
        portfolio=view,
        latest_prices={"QQQ": 100},
        horizon_by_symbol={"QQQ": "short"},
        allow_submit=False,
    )
    assert result["intent_count"] == 1 and not result["orders_submitted"]
    intent = await session.scalar(select(OrderIntent))
    assert intent.stop_price == 90 and intent.metadata_json["initial_stop_strategy"] == TAG
    assert intent.quantity == 12
    assert (await run("day"))[0].symbol_actions[0].stop_loss == 95
    portfolio.positions = [SimpleNamespace(symbol="QQQ", quantity=1)]
    assert (await run())[1] == set()
    portfolio.positions = []
    ib.managedAccounts.return_value = ["U1234"]
    assert (await run())[0].symbol_actions == []
    cfg.trading_mode = "live"
    assert (await run()) == (decision, set())
    with pytest.raises(Exception, match="unverified"):
        verify_route(cfg, ib)


@pytest.mark.asyncio
async def test_only_new_lifecycle_inherits_filled_stop(session):
    cfg, ib = route()
    order = _order(
        symbol="QQQ",
        side="buy",
        status="filled",
        qty=2,
        stop_price=90,
        raw_payload={"venue": "US", "initial_stop_strategy": TAG},
    )
    session.add(order)
    await session.flush()
    session.add(
        Execution(
            order_id=order.id,
            broker_execution_id="e1",
            symbol="QQQ",
            qty=2,
            price=100,
            executed_at=NOW,
        )
    )
    await session.flush()
    monitor = PositionMonitor(session, settings=cfg)
    args = dict(symbol="QQQ", venue="US", quantity=2, avg_entry=100)
    lc = await monitor.ensure_lifecycle_from_broker(**args)
    assert lc.stop_price == 90 and lc.exit_policy["initial_stop_strategy"] == TAG
    lc.stop_price = 93
    assert (await monitor.ensure_lifecycle_from_broker(**args)).stop_price == 93
    session.add(_order(symbol="QQQ", status="filled", created_at=lc.opened_at))
    await session.flush()
    broker = IbkrBroker(cfg)
    broker._ensure_connected = AsyncMock(return_value=ib)
    assert not await gap_exit_available(session, lc, broker)
