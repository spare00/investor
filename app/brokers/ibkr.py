"""Interactive Brokers paper adapter via TWS API (IB Gateway).

Requires a running IB Gateway / TWS paper session (default host 127.0.0.1:4002).
Passwords stay in Gateway — this process only uses host/port/clientId/account.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import sys
from datetime import UTC, datetime
from typing import Any

from app.brokers.base import OrderRequest, OrderResult, OrderStatus
from app.brokers.errors import BrokerError
from app.brokers.models import canonical_order_type
from app.brokers.pricing import round_equity_price
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.security import require_execution_allowed
from app.market.venues import venue_for_symbol

logger = get_logger(__name__)

_TERMINAL = frozenset(
    {
        "Filled",
        "Cancelled",
        "ApiCancelled",
        "Inactive",
        "Rejected",
    }
)


# TWS sends ``DBL_MAX`` for "field not set"; it is finite, so isfinite is not enough.
UNSET_DOUBLE = sys.float_info.max


def _order_ref(key: str) -> str:
    # Sized protective stops share the lifecycle prefix but are different
    # intents. Truncation discards both price and size. Legacy keys retain
    # their existing reference so outstanding orders remain discoverable.
    if key.startswith("protect-stop:") and len(key.split(":")) == 4:
        return "ps2-" + hashlib.sha256(key.encode()).hexdigest()[:28]
    return key[:32]


def finite_or_none(value: Any) -> float | None:
    """Finite broker number, or None for missing / inf / NaN / IBKR UNSET_DOUBLE."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or abs(number) >= UNSET_DOUBLE:
        return None
    return number


def _execution_time(value: Any) -> str | None:
    """Keep the broker's own execution instant; never fall back to 'now'."""
    if isinstance(value, datetime):
        stamped = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return stamped.astimezone(UTC).isoformat()
    text = str(value or "").strip()
    return text or None


def _map_status(raw: str | None) -> OrderStatus:
    value = (raw or "").strip()
    mapping = {
        "PendingSubmit": OrderStatus.NEW,
        "PendingCancel": OrderStatus.ACCEPTED,
        "PreSubmitted": OrderStatus.ACCEPTED,
        "Submitted": OrderStatus.ACCEPTED,
        "ApiPending": OrderStatus.NEW,
        # Native MKT on ASX comes back ValidationError; treat as dead so we resubmit LMT.
        "ValidationError": OrderStatus.REJECTED,
        "Filled": OrderStatus.FILLED,
        "PartiallyFilled": OrderStatus.PARTIAL,
        "Cancelled": OrderStatus.CANCELED,
        "ApiCancelled": OrderStatus.CANCELED,
        "Inactive": OrderStatus.CANCELED,
        "Rejected": OrderStatus.REJECTED,
    }
    return mapping.get(value, OrderStatus.NEW)


class IbkrBroker:
    """TWS API broker (paper). Uses ``ib_async`` against local Gateway."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._ib: Any | None = None
        self._lock = asyncio.Lock()
        self._ensure_paper_mode()

    def _ensure_paper_mode(self) -> None:
        if self.settings.enable_live_trading:
            raise BrokerError("enable_live_trading_must_be_false")
        if self.settings.broker_environment.lower() != "paper":
            raise BrokerError("broker_environment_must_be_paper")
        mode = require_execution_allowed(self.settings)
        if mode.value == "live":
            raise BrokerError("live_execution_mode_blocked")
        port = int(self.settings.ibkr_port)
        # Soft guard: common live ports — still allow override for custom setups.
        if port in {7496, 4001} and not self.settings.ibkr_allow_live_ports:
            raise BrokerError(f"ibkr_port_looks_live:{port}")

    def _request_timeout(self) -> float:
        return float(max(5, int(self.settings.broker_request_timeout_seconds)))

    async def _ib_wait(self, awaitable: Any, *, label: str) -> Any:
        """Bound Gateway RPCs so a wedged session cannot hang recon/orders forever."""
        timeout = self._request_timeout()
        try:
            return await asyncio.wait_for(awaitable, timeout=timeout)
        except TimeoutError as exc:
            logger.error("ibkr_request_timeout", label=label, timeout_s=timeout)
            raise BrokerError(f"ibkr_timeout:{label}") from exc

    async def _ensure_connected(self) -> Any:
        self._ensure_paper_mode()
        async with self._lock:
            if self._ib is not None and self._ib.isConnected():
                return self._ib
            try:
                from ib_async import IB
            except ImportError as exc:  # pragma: no cover
                raise BrokerError("ib_async_not_installed") from exc

            from app.brokers.ibkr_time import install_execution_time_parser

            install_execution_time_parser()
            ib = IB()
            host = self.settings.ibkr_host
            port = int(self.settings.ibkr_port)
            client_id = int(self.settings.ibkr_client_id)
            timeout = max(5, int(self.settings.broker_request_timeout_seconds))
            try:
                await ib.connectAsync(
                    host,
                    port,
                    clientId=client_id,
                    readonly=False,
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("ibkr_connect_failed", host=host, port=port)
                raise BrokerError(f"ibkr_connect_failed:{exc}") from exc
            if not ib.isConnected():
                raise BrokerError("ibkr_not_connected")
            # Prefer configured account when multiple are present.
            accounts = list(ib.managedAccounts() or [])
            wanted = (self.settings.ibkr_account or "").strip()
            if wanted and accounts and wanted not in accounts:
                logger.warning(
                    "ibkr_account_not_in_managed",
                    wanted=wanted,
                    managed=accounts,
                )
            self._ib = ib
            logger.info(
                "ibkr_connected",
                host=host,
                port=port,
                client_id=client_id,
                accounts=accounts,
            )
            return ib

    async def disconnect(self) -> None:
        async with self._lock:
            if self._ib is not None and self._ib.isConnected():
                self._ib.disconnect()
            self._ib = None
        from app.brokers.ibkr_contracts import clear_contract_cache
        from app.collectors.market_data import IbkrMarketDataProvider

        clear_contract_cache()
        await IbkrMarketDataProvider.disconnect()

    def _account_id(self, ib: Any) -> str:
        wanted = (self.settings.ibkr_account or "").strip()
        accounts = list(ib.managedAccounts() or [])
        if wanted:
            return wanted
        if accounts:
            return str(accounts[0])
        raise BrokerError("ibkr_no_managed_accounts")

    async def _qualify_stock(
        self,
        ib: Any,
        symbol: str,
        *,
        currency: str | None = None,
        venue: str | None = None,
        con_id: int | None = None,
    ) -> Any:
        from app.brokers.errors import BrokerError
        from app.brokers.ibkr_contracts import resolve_stock_contract

        try:
            return await resolve_stock_contract(
                ib,
                symbol=symbol,
                con_id=con_id,
                venue=venue,
                currency=currency,
                settings=self.settings,
            )
        except LookupError as exc:
            raise BrokerError(str(exc)) from exc

    def _build_order(self, request: OrderRequest) -> Any:
        from ib_async import LimitOrder, MarketOrder, StopLimitOrder, StopOrder

        side = "BUY" if request.side.value.lower() == "buy" else "SELL"
        tif = (request.time_in_force or "day").upper()
        if tif == "DAY":
            tif = "DAY"
        elif tif in {"GTC", "IOC", "FOK"}:
            pass
        else:
            tif = "DAY"

        qty = float(request.qty)
        otype = canonical_order_type(request.order_type)
        if otype == "market":
            order = MarketOrder(side, qty)
        elif otype == "limit":
            if request.limit_price is None:
                raise BrokerError("ibkr_limit_requires_price")
            order = LimitOrder(side, qty, round_equity_price(float(request.limit_price)))
        elif otype == "stop":
            if request.stop_price is None:
                raise BrokerError("ibkr_stop_requires_price")
            order = StopOrder(side, qty, round_equity_price(float(request.stop_price)))
        elif otype == "stop_limit":
            if request.stop_price is None or request.limit_price is None:
                raise BrokerError("ibkr_stop_limit_requires_prices")
            order = StopLimitOrder(
                side,
                qty,
                round_equity_price(float(request.limit_price)),
                round_equity_price(float(request.stop_price)),
            )
        else:
            raise BrokerError(f"ibkr_unsupported_order_type:{otype}")

        order.tif = tif
        order.outsideRth = bool(self.settings.enable_extended_hours_orders)
        if request.idempotency_key:
            # IB orderRef is free-form; keep short for gateway UIs.
            order.orderRef = _order_ref(request.idempotency_key)
        account = (self.settings.ibkr_account or "").strip()
        if account:
            order.account = account
        return order

    def _stamp_contract_exchange(self, contract: Any, request: OrderRequest) -> None:
        """IBKR error 321 'Missing order exchange' if only primaryExchange is set."""
        from app.brokers.venue_orders import uses_marketable_limit

        current = str(getattr(contract, "exchange", None) or "").strip()
        if current:
            return
        primary = str(getattr(contract, "primaryExchange", None) or "").strip()
        currency = str(getattr(contract, "currency", None) or "").strip().upper()
        au = uses_marketable_limit(request.venue, primary) or currency == "AUD"
        contract.exchange = primary or ("ASX" if au else "SMART")

    def _contract_identity(self, contract: Any) -> dict[str, Any]:
        """Asset currency / exchange / venue — kept apart from commission currency."""
        currency = str(getattr(contract, "currency", "") or "").strip().upper() or None
        exchange = (
            str(
                getattr(contract, "primaryExchange", None)
                or getattr(contract, "exchange", None)
                or ""
            )
            .strip()
            .upper()
            or None
        )
        symbol = getattr(contract, "symbol", None)
        venue: str | None = None
        if symbol:
            try:
                venue = venue_for_symbol(
                    str(symbol),
                    self.settings,
                    exchange=exchange,
                    currency=currency,
                ).value
            except Exception:  # noqa: BLE001 - venue mapping must never block a poll
                venue = None
        return {"currency": currency, "exchange": exchange, "venue": venue}

    def _fill_rows(self, trade: Any, identity: dict[str, Any]) -> list[dict[str, Any]]:
        """One row per broker execution, with its own id, instant and commission.

        ``commissionReport.currency`` is the *commission* currency and frequently
        differs from the contract currency; they are reported separately so a fee
        is never netted against an amount in another currency.
        """
        rows: list[dict[str, Any]] = []
        for fill in list(getattr(trade, "fills", None) or []):
            execution = getattr(fill, "execution", None)
            report = getattr(fill, "commissionReport", None)
            side_code = str(getattr(execution, "side", "") or "").strip().upper()
            rows.append(
                {
                    "execution_id": getattr(execution, "execId", None),
                    "qty": finite_or_none(getattr(execution, "shares", None)),
                    "price": finite_or_none(getattr(execution, "price", None)),
                    "executed_at": _execution_time(getattr(execution, "time", None)),
                    "currency": identity["currency"],
                    "exchange": str(getattr(execution, "exchange", "") or "").strip().upper()
                    or identity["exchange"],
                    "venue": identity["venue"],
                    "account": str(getattr(execution, "acctNumber", "") or "").strip() or None,
                    "side": {"BOT": "buy", "SLD": "sell"}.get(side_code),
                    "commission": finite_or_none(getattr(report, "commission", None)),
                    "commission_currency": str(getattr(report, "currency", "") or "")
                    .strip()
                    .upper()
                    or None,
                }
            )
        return rows

    def _trade_to_result(self, trade: Any) -> OrderResult:
        status = trade.orderStatus
        filled = finite_or_none(status.filled) or 0.0
        avg = finite_or_none(status.avgFillPrice) or None
        order_id = status.orderId or getattr(trade.order, "orderId", 0) or 0
        perm_id = getattr(status, "permId", None) or getattr(trade.order, "permId", None)
        broker_id = str(perm_id or order_id)
        order = getattr(trade, "order", None)
        contract = getattr(trade, "contract", None)
        action = str(getattr(order, "action", "") or "BUY")
        qty = finite_or_none(getattr(order, "totalQuantity", None)) or 0.0
        otype = str(getattr(order, "orderType", "") or "MKT")
        from app.brokers.venue_orders import is_sane_equity_price

        raw_lmt = finite_or_none(getattr(order, "lmtPrice", None)) or 0.0
        identity = self._contract_identity(contract)
        fills = self._fill_rows(trade, identity)
        raw: dict[str, Any] = {
            "order_id": order_id,
            "perm_id": perm_id,
            "status": status.status,
            "filled": filled,
            "remaining": finite_or_none(status.remaining) or 0.0,
            "avg_fill_price": avg,
            "why_held": getattr(status, "whyHeld", "") or "",
            "order_ref": getattr(order, "orderRef", "") or "",
            "symbol": getattr(contract, "symbol", None),
            "side": "buy" if action.upper() == "BUY" else "sell",
            "qty": qty,
            "order_type": canonical_order_type(otype),
            "limit_price": raw_lmt if is_sane_equity_price(raw_lmt) else None,
            "currency": identity["currency"],
            "exchange": identity["exchange"],
            "venue": identity["venue"],
            "con_id": int(getattr(contract, "conId", 0) or 0) or None,
            "fills": fills,
        }
        if fills:
            # Per-fill commissions are persisted per execution. Publishing an
            # aggregate as well would be counted twice downstream, so it stays
            # out of the fee keys and is exposed only as a diagnostic total.
            known = [row["commission"] for row in fills if row["commission"] is not None]
            raw["commission_source"] = "per_fill"
            raw["fills_commission_total"] = (
                sum(float(value) for value in known) if len(known) == len(fills) else None
            )
        return OrderResult(
            broker_order_id=broker_id,
            status=_map_status(str(status.status)),
            submitted_at=datetime.now(UTC),
            filled_qty=filled,
            avg_fill_price=avg,
            raw=raw,
        )

    async def _wait_trade(self, ib: Any, trade: Any, *, seconds: float = 3.0) -> OrderResult:
        deadline = asyncio.get_event_loop().time() + seconds
        while asyncio.get_event_loop().time() < deadline:
            st = str(trade.orderStatus.status or "")
            if st in _TERMINAL or float(trade.orderStatus.filled or 0) > 0:
                break
            await asyncio.sleep(0.15)
        return self._trade_to_result(trade)

    async def submit_order(self, request: OrderRequest) -> OrderResult:
        ib = await self._ensure_connected()
        if request.paper_support_entry:
            from app.execution.paper_support import verify_route

            verify_route(self.settings, ib)
        contract = await self._qualify_stock(
            ib,
            request.symbol,
            venue=request.venue,
            con_id=request.con_id,
        )
        self._stamp_contract_exchange(contract, request)
        from app.brokers.venue_orders import (
            apply_marketable_limit,
            is_resting_stop,
            is_sane_equity_price,
            uses_marketable_limit,
        )

        exchange = getattr(contract, "primaryExchange", None) or getattr(contract, "exchange", None)
        currency = str(getattr(contract, "currency", "") or "")
        au_book = (
            uses_marketable_limit(request.venue, str(exchange) if exchange else None)
            or currency.upper() == "AUD"
        )
        if au_book and is_resting_stop(request.order_type):
            # ASX marketable-limit conversion is for market/flatten exits only.
            # A protective stop rewritten here fills at the current quote.
            logger.info(
                "asx_stop_preserved",
                symbol=request.symbol,
                order_type=canonical_order_type(request.order_type),
                stop_price=request.stop_price,
                limit_price=request.limit_price,
                side=request.side.value,
                exchange=getattr(contract, "exchange", None),
            )
        elif au_book:
            try:
                ib.reqMarketDataType(3)
            except Exception:  # noqa: BLE001
                pass
            tape = await self._snapshot_tape(ib, contract)
            if not any(is_sane_equity_price(v) for v in tape.values()):
                fb = await self._last_from_positions(request.symbol)
                if fb is not None:
                    tape["last"] = fb
                    logger.warning(
                        "asx_tape_from_position",
                        symbol=request.symbol,
                        last=round(fb, 4),
                    )
            try:
                otype, limit = apply_marketable_limit(
                    venue=request.venue or "AU",
                    exchange=str(exchange) if exchange else None,
                    side=request.side.value,
                    order_type=request.order_type,
                    limit_price=request.limit_price,
                    last=tape.get("last"),
                    bid=tape.get("bid"),
                    ask=tape.get("ask"),
                )
            except ValueError as exc:
                raise BrokerError(f"asx_marketable_limit_no_price:{request.symbol}:{exc}") from exc
            request.order_type = otype
            request.limit_price = limit
            logger.info(
                "asx_marketable_limit",
                symbol=request.symbol,
                last=tape.get("last"),
                bid=tape.get("bid"),
                limit=limit,
                side=request.side.value,
                exchange=getattr(contract, "exchange", None),
            )
        order = self._build_order(request)
        if request.paper_support_entry:
            positions = await self._ib_wait(ib.reqPositionsAsync(), label="short_support_flat")
            if any(p.contract.conId == contract.conId and p.position for p in positions):
                raise BrokerError("short_support_existing_position")
            order.account = verify_route(self.settings, ib)
        try:
            trade = ib.placeOrder(contract, order)
            result = await self._wait_trade(ib, trade)
        except BrokerError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("ibkr_submit_failed", symbol=request.symbol)
            raise BrokerError(f"ibkr_submit_failed:{exc}") from exc
        # Attach resolved conId so callers can persist broker identity.
        raw = dict(result.raw or {})
        raw["con_id"] = int(getattr(contract, "conId", 0) or 0) or None
        raw.update(self._contract_identity(contract))
        result.raw = raw
        logger.info(
            "ibkr_order_submitted",
            symbol=request.symbol,
            con_id=raw.get("con_id"),
            side=request.side.value,
            qty=request.qty,
            broker_order_id=result.broker_order_id,
            status=result.status.value,
        )
        return result

    async def _snapshot_last(self, ib: Any, contract: Any) -> float | None:
        tape = await self._snapshot_tape(ib, contract)
        return tape.get("last") or tape.get("bid") or tape.get("ask")

    async def _snapshot_tape(self, ib: Any, contract: Any) -> dict[str, float | None]:
        """Best last/bid/ask from tickers, then a short streaming snapshot."""
        from app.brokers.venue_orders import is_sane_equity_price

        out: dict[str, float | None] = {"last": None, "bid": None, "ask": None}

        def _take(ticker: Any) -> None:
            try:
                mkt = float(ticker.marketPrice())
            except (TypeError, ValueError):
                mkt = None
            if is_sane_equity_price(mkt) and out["last"] is None:
                out["last"] = float(mkt)
            for dest, attr in (("last", "last"), ("last", "close"), ("bid", "bid"), ("ask", "ask")):
                raw = getattr(ticker, attr, None)
                try:
                    val = float(raw)
                except (TypeError, ValueError):
                    continue
                if is_sane_equity_price(val) and out[dest] is None:
                    out[dest] = val

        try:
            tickers = await ib.reqTickersAsync(contract)
            await asyncio.sleep(0.4)
            tickers = await ib.reqTickersAsync(contract)
            for ticker in tickers or []:
                _take(ticker)
        except Exception:  # noqa: BLE001
            pass
        if any(out.values()):
            return out

        ticker = None
        try:
            ticker = ib.reqMktData(contract, "", True, False)
            await asyncio.sleep(0.8)
            _take(ticker)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if ticker is not None:
                try:
                    ib.cancelMktData(contract)
                except Exception:  # noqa: BLE001
                    pass
        return out

    async def _last_from_positions(self, symbol: str) -> float | None:
        """Paper ASX often has no MD entitlement; portfolio marks still have a price."""
        from app.brokers.venue_orders import is_sane_equity_price

        want = str(symbol or "").upper()
        try:
            rows = await self.get_positions()
        except Exception:  # noqa: BLE001
            return None
        for p in rows:
            if str(p.get("symbol") or "").upper() != want:
                continue
            qty = abs(float(p.get("qty") or 0))
            mv = float(p.get("market_value") or 0)
            if qty > 0 and is_sane_equity_price(abs(mv) / qty):
                return abs(mv) / qty
            avg = float(p.get("avg_entry_price") or 0)
            if is_sane_equity_price(avg):
                return avg
        return None

    def _find_trade(self, ib: Any, broker_order_id: str) -> Any | None:
        needle = str(broker_order_id)
        for trade in list(ib.trades()) + list(ib.openTrades()):
            status = trade.orderStatus
            oid = str(status.orderId or getattr(trade.order, "orderId", "") or "")
            pid = str(getattr(status, "permId", None) or getattr(trade.order, "permId", "") or "")
            if needle in {oid, pid}:
                return trade
        return None

    async def cancel_order(self, broker_order_id: str) -> OrderResult:
        ib = await self._ensure_connected()
        trade = self._find_trade(ib, broker_order_id)
        if trade is None:
            raise BrokerError(f"ibkr_order_not_found:{broker_order_id}")
        try:
            ib.cancelOrder(trade.order)
            return await self._wait_trade(ib, trade, seconds=2.0)
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"ibkr_cancel_failed:{exc}") from exc

    async def cancel_all_orders(self) -> int:
        ib = await self._ensure_connected()
        open_trades = list(ib.openTrades())
        for trade in open_trades:
            try:
                ib.cancelOrder(trade.order)
            except Exception:  # noqa: BLE001
                logger.exception("ibkr_cancel_all_item_failed")
        await asyncio.sleep(0.5)
        return len(open_trades)

    async def get_order(self, broker_order_id: str) -> OrderResult:
        ib = await self._ensure_connected()
        trade = self._find_trade(ib, broker_order_id)
        if trade is None:
            raise BrokerError(f"ibkr_order_not_found:{broker_order_id}")
        return self._trade_to_result(trade)

    async def get_order_by_client_id(self, client_order_id: str) -> OrderResult | None:
        ib = await self._ensure_connected()
        key = _order_ref(client_order_id or "")
        for trade in list(ib.trades()) + list(ib.openTrades()):
            ref = getattr(trade.order, "orderRef", "") or ""
            if ref == key:
                return self._trade_to_result(trade)
        return None

    async def get_open_orders(self) -> list[OrderResult]:
        ib = await self._ensure_connected()
        try:
            # All clients (TWS + this API) so leftover working orders are visible.
            await self._ib_wait(ib.reqAllOpenOrdersAsync(), label="reqAllOpenOrders")
        except BrokerError:
            raise
        except Exception:  # noqa: BLE001
            try:
                await self._ib_wait(ib.reqOpenOrdersAsync(), label="reqOpenOrders")
            except BrokerError:
                raise
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep(0.2)
        return [self._trade_to_result(t) for t in ib.openTrades()]

    async def get_positions(self) -> list[dict[str, object]]:
        ib = await self._ensure_connected()
        account = self._account_id(ib)
        out: list[dict[str, object]] = []
        # Request fresh positions, then read cache (avoid sync _run helpers).
        try:
            await self._ib_wait(ib.reqPositionsAsync(), label="reqPositions")
        except BrokerError:
            raise
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.2)

        portfolio = [p for p in ib.portfolio() if str(p.account) == account]
        if portfolio:
            from app.brokers.ibkr_contracts import cache_contract

            for item in portfolio:
                qty = float(item.position or 0)
                if abs(qty) < 1e-12:
                    continue
                avg = float(item.averageCost or 0)
                cache_contract(item.contract)
                out.append(
                    {
                        "symbol": str(item.contract.symbol).upper(),
                        "qty": qty,
                        "avg_entry_price": avg,
                        "market_value": float(item.marketValue or 0),
                        "cost_basis": abs(avg * qty),
                        "unrealized_pl": float(item.unrealizedPNL or 0),
                        "side": "long" if qty > 0 else "short",
                        "exchange": getattr(item.contract, "primaryExchange", None)
                        or getattr(item.contract, "exchange", None),
                        "currency": getattr(item.contract, "currency", None),
                        "con_id": int(getattr(item.contract, "conId", 0) or 0) or None,
                        "account": account,
                    }
                )
            return out

        for pos in ib.positions(account):
            qty = float(pos.position or 0)
            if abs(qty) < 1e-12:
                continue
            avg = float(pos.avgCost or 0)
            from app.brokers.ibkr_contracts import cache_contract

            cache_contract(pos.contract)
            out.append(
                {
                    "symbol": str(pos.contract.symbol).upper(),
                    "qty": qty,
                    "avg_entry_price": avg,
                    "market_value": 0.0,
                    "cost_basis": abs(avg * qty),
                    "unrealized_pl": 0.0,
                    "side": "long" if qty > 0 else "short",
                    "exchange": getattr(pos.contract, "exchange", None),
                    "currency": getattr(pos.contract, "currency", None),
                    "con_id": int(getattr(pos.contract, "conId", 0) or 0) or None,
                    "account": account,
                }
            )
        return out

    async def _account_summary_rows(self, ib: Any, account: str) -> list[Any]:
        return list(
            await self._ib_wait(ib.accountSummaryAsync(account), label="accountSummary") or []
        )

    async def _account_value_rows(self, ib: Any, account: str) -> list[Any]:
        """Return the account-update cache, including IBKR's per-currency ledger rows."""
        return list(ib.accountValues(account) or [])

    @staticmethod
    def _summary_map_from_rows(rows: list[Any]) -> dict[str, tuple[str, str]]:
        return {str(r.tag): (str(r.value), str(r.currency or "")) for r in rows}

    @staticmethod
    def _cash_by_currency_from_rows(rows: list[Any]) -> dict[str, float]:
        out: dict[str, float] = {}
        for r in rows:
            tag = str(r.get("tag") if isinstance(r, dict) else getattr(r, "tag", ""))
            if tag != "CashBalance":
                continue
            ccy = str(
                (r.get("currency") if isinstance(r, dict) else getattr(r, "currency", "")) or ""
            ).upper()
            if not ccy or ccy == "BASE":
                continue
            try:
                value = r.get("value") if isinstance(r, dict) else r.value
                out[ccy] = float(value)
            except (TypeError, ValueError):
                continue
        return out

    @staticmethod
    def _ledger_currency_rows(
        rows: list[Any], *, observed_at: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Normalize native-currency ledger values while preserving the API tag.

        The account-values API reports current values synchronously and
        supplies no per-row timestamp, so the honest ``broker_as_of`` is the
        delivery instant of the fetch: evidence gates can then verify the FX
        read happened within seconds of the account mark instead of rejecting
        every post-2026-10 snapshot as ``historical_position_FX_time_unverified``.
        """
        stamp = (observed_at or datetime.now(UTC)).isoformat()
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            source_tag = str(row.tag)
            prefix = "$LEDGER-"
            if not source_tag.startswith(prefix):
                continue
            tag = source_tag.removeprefix(prefix)
            currency = str(row.currency or "").upper()
            # BASE is the converted account total, not an actual currency leg.
            if tag not in {"CashBalance", "ExchangeRate"} or not currency or currency == "BASE":
                continue
            by_key[(tag, currency)] = {
                "tag": tag,
                "currency": currency,
                "value": str(row.value),
                "source_tag": source_tag,
                "broker_as_of": stamp,
            }
        return list(by_key.values())

    async def get_account(self) -> dict[str, object]:
        ib = await self._ensure_connected()
        account = self._account_id(ib)
        rows = await self._account_summary_rows(ib, account)
        account_values = await self._account_value_rows(ib, account)
        summary = self._summary_map_from_rows(rows)
        ledger_rows = self._ledger_currency_rows(account_values, observed_at=datetime.now(UTC))
        raw_account_values = [
            {
                "tag": str(row.tag),
                "currency": str(row.currency or "").upper(),
                "value": str(row.value),
                "broker_as_of": None,
            }
            for row in rows
        ]
        # The summary is primarily base-currency data. Native-currency ledger
        # rows supersede a same-tag/currency summary row and retain their API tag.
        for ledger_row in ledger_rows:
            raw_account_values = [
                existing
                for existing in raw_account_values
                if (existing["tag"], existing["currency"])
                != (ledger_row["tag"], ledger_row["currency"])
            ]
            raw_account_values.append(ledger_row)
        cash_by_currency = self._cash_by_currency_from_rows(raw_account_values)
        cash_balance_rows = [
            {
                "tag": row["tag"],
                "source_tag": row.get("source_tag") or row["tag"],
                "currency": row["currency"],
                "value": row["value"],
                "broker_as_of": row.get("broker_as_of"),
            }
            for row in raw_account_values
            if row["tag"] == "CashBalance" and str(row["currency"] or "").strip().upper() != "BASE"
        ]

        def _val(tag: str, default: float = 0.0) -> float:
            raw = summary.get(tag)
            if not raw:
                return default
            try:
                return float(raw[0])
            except (TypeError, ValueError):
                return default

        equity = _val("NetLiquidation") or _val("EquityWithLoanValue")
        cash = _val("TotalCashValue") if "TotalCashValue" in summary else _val("CashBalance")
        buying_power = _val("BuyingPower") or _val("AvailableFunds")
        currency = self.settings.ibkr_default_currency or "USD"
        for tag in ("NetLiquidation", "TotalCashValue"):
            if tag in summary and summary[tag][1]:
                currency = summary[tag][1]
                break
        return {
            "id": account,
            "account_number": account,
            "equity": equity,
            "cash": cash,
            "buying_power": buying_power,
            "portfolio_value": equity,
            "currency": currency,
            "base_currency": currency,
            "cash_by_currency": cash_by_currency,
            "cash_balance_rows": cash_balance_rows,
            "raw_account_values": raw_account_values,
            "account_evidence_version": 1,
            "environment": "paper",
            "long_market_value": _val("GrossPositionValue"),
            "trading_blocked": False,
            "account_blocked": False,
            "pattern_day_trader": False,
            "daytrade_count": 0,
            "source": "ibkr",
        }

    async def get_account_canonical(self) -> Any:
        from app.brokers.models import BrokerAccount, BrokerEnvironment, redact_account_id

        raw = await self.get_account()
        return BrokerAccount(
            account_id_reference=redact_account_id(str(raw.get("id"))),
            environment=BrokerEnvironment.PAPER,
            currency=str(raw.get("currency") or "USD"),
            equity=float(raw.get("equity") or 0),
            cash=float(raw.get("cash") or 0),
            buying_power=float(raw.get("buying_power") or 0),
            portfolio_value=float(raw.get("portfolio_value") or raw.get("equity") or 0),
            long_market_value=float(raw.get("long_market_value") or 0),
            short_market_value=0.0,
            daytrade_count=0,
            pattern_day_trader=False,
            trading_blocked=False,
            transfers_blocked=False,
            account_blocked=False,
            as_of=datetime.now(UTC),
            source="ibkr",
        )

    async def get_positions_canonical(self) -> list[Any]:
        from app.brokers.models import BrokerPosition

        now = datetime.now(UTC)
        out: list[Any] = []
        for p in await self.get_positions():
            qty = float(p.get("qty") or 0)
            out.append(
                BrokerPosition(
                    symbol=str(p.get("symbol", "")).upper(),
                    quantity=qty,
                    available_quantity=qty,
                    side=str(p.get("side") or ("long" if qty >= 0 else "short")),
                    average_entry_price=float(p.get("avg_entry_price") or 0),
                    market_value=float(p.get("market_value") or 0),
                    cost_basis=float(p.get("cost_basis") or 0),
                    unrealized_pl=float(p.get("unrealized_pl") or 0),
                    current_price=None,
                    exchange=str(p.get("exchange") or "") or None,
                    currency=str(p.get("currency") or "") or None,
                    con_id=int(p.get("con_id") or 0) or None,
                    as_of=now,
                    source="ibkr",
                )
            )
        return out

    async def replace_order(self, broker_order_id: str, replacement: OrderRequest) -> OrderResult:
        # IB modify = cancel + new, or orderModify — keep simple: cancel then submit.
        await self.cancel_order(broker_order_id)
        return await self.submit_order(replacement)

    async def close_position(self, symbol: str, *, qty: float | None = None) -> OrderResult | None:
        positions = await self.get_positions()
        row = next((p for p in positions if str(p.get("symbol")).upper() == symbol.upper()), None)
        if row is None:
            return None
        held = float(row.get("qty") or 0)
        if abs(held) < 1e-12:
            return None
        close_qty = abs(float(qty)) if qty is not None else abs(held)
        close_qty = min(close_qty, abs(held))
        from app.brokers.base import OrderSide

        side = OrderSide.SELL if held > 0 else OrderSide.BUY
        con_id = int(row.get("con_id") or 0) or None
        return await self.submit_order(
            OrderRequest(
                symbol=symbol.upper(),
                side=side,
                qty=close_qty,
                order_type="market",
                idempotency_key=f"close-{symbol.upper()}-{int(datetime.now(UTC).timestamp())}",
                venue=venue_for_symbol(
                    symbol,
                    self.settings,
                    exchange=str(row.get("exchange") or "") or None,
                    currency=str(row.get("currency") or "") or None,
                ).value,
                con_id=con_id,
            )
        )

    async def close_all_positions(self) -> int:
        n = 0
        for p in await self.get_positions():
            sym = str(p.get("symbol") or "")
            if not sym:
                continue
            result = await self.close_position(sym)
            if result is not None:
                n += 1
        return n

    async def health_check(self) -> Any:
        from app.brokers.models import BrokerEnvironment, BrokerHealth

        try:
            ib = await self._ensure_connected()
            ok = bool(ib.isConnected())
            return BrokerHealth(
                healthy=ok,
                provider="ibkr",
                environment=BrokerEnvironment.PAPER.value,
                connected=ok,
                message="ok" if ok else "disconnected",
                as_of=datetime.now(UTC),
            )
        except Exception as exc:  # noqa: BLE001
            return BrokerHealth(
                healthy=False,
                provider="ibkr",
                environment=BrokerEnvironment.PAPER.value,
                connected=False,
                message=str(exc)[:200],
                as_of=datetime.now(UTC),
            )

    def capabilities(self) -> Any:
        from app.brokers.models import BrokerCapabilities

        return BrokerCapabilities(
            provider="ibkr",
            supports_replace=True,
            supports_bracket=False,
            supports_fractional=False,
            supports_short=False,
            supports_extended_hours=True,
            supports_streaming=True,
            is_mock=False,
        )

    async def ping(self) -> dict[str, Any]:
        """Connectivity probe for CLI / ops."""
        ib = await self._ensure_connected()
        account = await self.get_account()
        positions = await self.get_positions()
        aapl = None
        try:
            c = await self._qualify_stock(ib, "AAPL", currency="USD")
            aapl = {
                "con_id": getattr(c, "conId", None),
                "symbol": c.symbol,
                "primary_exchange": getattr(c, "primaryExchange", None),
                "currency": c.currency,
            }
        except BrokerError as exc:
            aapl = {"error": str(exc)}
        return {
            "connected": ib.isConnected(),
            "managed_accounts": list(ib.managedAccounts() or []),
            "account": {
                "id": account.get("id"),
                "equity": account.get("equity"),
                "cash": account.get("cash"),
                "currency": account.get("currency"),
            },
            "positions": len(positions),
            "sample_position": positions[0] if positions else None,
            "aapl": aapl,
            "host": self.settings.ibkr_host,
            "port": self.settings.ibkr_port,
            "client_id": self.settings.ibkr_client_id,
        }
