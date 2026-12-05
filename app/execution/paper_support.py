"""Five completed regular sessions for new short-book paper longs."""

import re
from datetime import UTC, date, datetime, timedelta
from math import isfinite

from app.brokers.errors import BrokerError
from app.core.config import TradingMode
from app.core.security import require_execution_allowed
from app.market.calendar import get_market_calendar

TAG = "prior_5_session_low_v1"


def paper_scope(cfg):
    return (
        cfg.paper_short_support
        and cfg.trading_mode == TradingMode.PAPER
        and require_execution_allowed(cfg) == TradingMode.PAPER
        and not cfg.live_trading_enabled
        and not cfg.enable_live_trading
        and cfg.broker_environment == "paper"
        and cfg.broker_provider == "ibkr"
        and cfg.enable_broker_connection
    )


def verify_route(cfg, ib):
    accounts = ib.managedAccounts()
    if (
        not paper_scope(cfg)
        or cfg.ibkr_port not in (4002, 7497)
        or not ib.isConnected()
        or len(accounts) != 1
        or not re.fullmatch(r"DUR?[0-9]+", accounts[0])
        or (cfg.ibkr_account and cfg.ibkr_account != accounts[0])
    ):
        raise BrokerError("short_support_paper_route_unverified")
    return accounts[0]


def support_price(bars, calendar, timestamp, reference):
    if timestamp.tzinfo is None:
        raise ValueError("missing_decision_timezone")
    day = min(timestamp, datetime.now(UTC)).astimezone(calendar.market_tz).date()
    expected = []
    for offset in range(1, 25):
        prior = day - timedelta(days=offset)
        if calendar.is_trading_day(prior):
            expected.append(prior)
            if len(expected) == 5:
                break
    lows = [float(b.low) for b in bars if type(b.date) is date and b.date in expected]
    dates = {b.date for b in bars if type(b.date) is date and b.date in expected}
    if len(dates) != 5 or len(lows) != 5 or not all(isfinite(x) and x > 0 for x in lows):
        raise ValueError("missing_confirmed_sessions")
    stop = min(lows)
    if not 0 < stop < reference:
        raise ValueError("support_outside_entry")
    return stop


async def prepare(decision, portfolio, horizons, prices, cfg, notes):
    from app.brokers.factory import get_broker
    from app.brokers.ibkr import IbkrBroker
    from app.market.venues import venue_for_symbol
    from app.schemas.common import SymbolAction

    if not paper_scope(cfg):
        return decision, set()
    held = {p.symbol.upper() for p in portfolio.positions if p.quantity}
    actions, tagged = [], set()
    for plan in decision.symbol_actions:
        symbol = plan.symbol.upper()
        if (
            plan.action not in (SymbolAction.BUY, SymbolAction.STRONG_BUY)
            or (horizons or {}).get(symbol) != "short"
            or symbol in held
        ):
            actions.append(plan)
            continue
        try:
            broker = get_broker(cfg)
            if not isinstance(broker, IbkrBroker):
                raise BrokerError("short_support_adapter_unverified")
            ib = await broker._ensure_connected()
            verify_route(broker.settings, ib)
            if any(
                str(p.get("symbol")).upper() == symbol and float(p["qty"])
                for p in await broker.get_positions()
            ):
                actions.append(plan)
                continue
            book = getattr(decision.trace, "book", None) or {}
            venue = venue_for_symbol(symbol, cfg, venue=book.get("venue")).value
            contract = await broker._qualify_stock(ib, symbol, venue=venue)
            bars = await ib.reqHistoricalDataAsync(
                contract, "", "1 M", "1 day", "TRADES", True, timeout=broker._request_timeout()
            )
            stop = support_price(
                bars, get_market_calendar(cfg, venue=venue), decision.timestamp, prices[symbol]
            )
            actions.append(plan.model_copy(update={"stop_loss": stop}))
            tagged.add(symbol)
        except Exception as exc:
            notes.append(f"short_support_entry_skipped:{symbol}:{type(exc).__name__}:{exc}")
    return decision.model_copy(update={"symbol_actions": actions}), tagged


async def filled_entry(session, symbol, venue, quantity):
    """Link the new position to a single buy order using recorded execution evidence."""
    from sqlalchemy import func, select

    from app.models import Execution, Order, PositionLifecycle

    last_close = await session.scalar(
        select(func.max(PositionLifecycle.closed_at)).where(
            PositionLifecycle.symbol == symbol, PositionLifecycle.venue == venue
        )
    )
    query = (
        select(Order, Execution)
        .join(Execution, Execution.order_id == Order.id)
        .where(Order.symbol == symbol, Order.raw_payload["venue"].as_string() == venue)
    )
    if last_close:
        query = query.where(Execution.executed_at > last_close)
    rows = (await session.execute(query.order_by(Execution.executed_at.desc()))).all()
    if not rows:
        return None
    order = rows[0][0]
    if (
        order.side != "buy"
        or (order.raw_payload or {}).get("initial_stop_strategy") != TAG
        or not order.stop_price
    ):
        return None
    total = sum(float(fill.qty) for candidate, fill in rows if candidate.id == order.id)
    return order if abs(total - quantity) < 1e-6 else None


async def gap_exit_available(session, lifecycle, broker):
    """Give any existing protective sell or unrecognised broker exit priority."""
    from sqlalchemy import select

    from app.brokers.ibkr import IbkrBroker
    from app.models import Order

    if not isinstance(broker, IbkrBroker):
        return False
    ib = await broker._ensure_connected()
    verify_route(broker.settings, ib)
    rows = (
        await session.scalars(
            select(Order).where(
                Order.symbol == lifecycle.symbol,
                Order.side == "sell",
                Order.created_at >= lifecycle.opened_at,
            )
        )
    ).all()
    for order in rows:
        if str(order.status).lower() not in {"cancelled", "canceled", "rejected", "expired"}:
            return False
        evidence = (order.raw_payload or {}).get("broker_cancel") or {}
        if evidence.get("fills") or float(evidence.get("filled_qty") or 0):
            return False
    # A snapshot with a working order (including an externally placed one)
    # cannot establish unreserved shares for this fallback market exit.
    working = await broker._ib_wait(ib.reqAllOpenOrdersAsync(), label="short_support_open_orders")
    if any(t.contract.symbol.upper() == lifecycle.symbol for t in working):
        return False
    positions = await broker._ib_wait(ib.reqPositionsAsync(), label="short_support_gap_position")
    matches = [p for p in positions if p.contract.symbol.upper() == lifecycle.symbol and p.position]
    return len(matches) == 1 and float(matches[0].position) == float(lifecycle.quantity)
