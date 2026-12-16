"""Daily trade log: fills bucket by venue-local session date, P&L from settle."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models import Execution, Order, TradePnL
from app.performance.service import PerformanceService

# 2026-12-15 14:30 UTC = 09:30 ET Dec 15 (US session date 2026-12-15)
US_FILL_AT = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
# 2026-12-11 00:30 UTC = 11:30 Sydney Dec 11 (AU session date 2026-12-11)
AU_FILL_AT = datetime(2026, 12, 11, 0, 30, tzinfo=UTC)


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


def _order(symbol: str, side: str) -> Order:
    return Order(
        id=uuid4(),
        idempotency_key=f"{uuid4()}:test",
        symbol=symbol,
        side=side,
        qty=100.0,
        order_type="market",
        status="FILLED",
    )


async def _fill(
    sess: AsyncSession,
    *,
    symbol: str,
    side: str,
    qty: float,
    price: float,
    executed_at: datetime,
    venue: str,
) -> None:
    order = _order(symbol, side)
    sess.add(order)
    await sess.flush()
    sess.add(
        Execution(
            order_id=order.id,
            broker_execution_id=f"e-{uuid4().hex[:8]}",
            symbol=symbol,
            qty=qty,
            price=price,
            executed_at=executed_at,
            raw_payload={
                "venue": venue,
                "currency": "AUD" if venue == "AU" else "USD",
                "commission": 1.5,
                "fill_source": "broker_execution",
            },
        )
    )
    await sess.flush()


def _pnl(
    symbol: str, *, venue: str, currency: str, day: str, net: float, gross: float = -10.0
) -> TradePnL:
    return TradePnL(
        symbol=symbol,
        gross_realized_pl=gross,
        net_realized_pl=net,
        fees=1.5,
        method="FIFO",
        payload={
            "session_date": day,
            "venue": venue,
            "currency": currency,
            "unknown_basis_count": 0,
        },
    )


@pytest.mark.asyncio
async def test_trade_log_buckets_fills_by_venue_session_date(session: AsyncSession) -> None:
    # US fill lands on its New York date; AU fill on its Sydney date even
    # though its UTC day is the previous one.
    await _fill(
        session,
        symbol="RSG",
        side="sell",
        qty=219.0,
        price=234.32,
        executed_at=US_FILL_AT,
        venue="US",
    )
    await _fill(
        session, symbol="ANZ", side="buy", qty=100.0, price=28.5, executed_at=AU_FILL_AT, venue="AU"
    )
    session.add(_pnl("RSG", venue="US", currency="USD", day="2026-12-15", net=-100.0))
    await session.flush()

    svc = PerformanceService(session)

    us = await svc.trade_log("2026-12-15")
    assert [f["symbol"] for f in us["fills"]] == ["RSG"]
    assert us["fills"][0]["side"] == "sell"
    assert us["fills"][0]["time"] == "09:30:00"
    assert us["fills"][0]["currency"] == "USD"
    assert [t["symbol"] for t in us["closed_trades"]] == ["RSG"]
    assert us["totals"]["USD"]["net_realized_pl"] == -100.0
    assert us["totals"]["USD"]["fills"] == 1
    assert us["sessions"] == ["2026-12-15"]

    au = await svc.trade_log("2026-12-11")
    assert [f["symbol"] for f in au["fills"]] == ["ANZ"]
    assert au["fills"][0]["time"] == "11:30:00"
    assert au["fills"][0]["currency"] == "AUD"
    assert au["closed_trades"] == []


@pytest.mark.asyncio
async def test_trade_log_defaults_to_latest_settled_session(session: AsyncSession) -> None:
    await _fill(
        session,
        symbol="RSG",
        side="sell",
        qty=219.0,
        price=234.32,
        executed_at=US_FILL_AT,
        venue="US",
    )
    session.add(_pnl("RSG", venue="US", currency="USD", day="2026-12-15", net=-100.0))
    session.add(_pnl("RSG", venue="AU", currency="AUD", day="2026-12-11", net=-60.0))
    await session.flush()

    svc = PerformanceService(session)
    log = await svc.trade_log()
    assert log["date"] == "2026-12-15"
    assert log["sessions"] == ["2026-12-15", "2026-12-11"]


@pytest.mark.asyncio
async def test_trade_log_empty_day_is_honest(session: AsyncSession) -> None:
    svc = PerformanceService(session)
    log = await svc.trade_log("2026-12-16")
    assert log["fills"] == []
    assert log["closed_trades"] == []
    assert log["totals"] == {}
    assert log["sessions"] == []
