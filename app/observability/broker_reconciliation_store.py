"""Read-only evidence gathering for the broker reconciliation monitor.

Every query here is a ``SELECT``. No broker call is made and no order,
position or account row is written, updated or deleted: this monitor exists
to say whether the records already on disk agree with each other, and a
monitor that repairs its own subject destroys the evidence of the drift.

The one write available is ``persist_monitor_diagnostic``, which appends a
``SystemEvent`` holding the report itself. That is a diagnostic record, not
a correction: it is keyed by the finding, so re-reading an unchanged book
records it once, and it touches nothing the trading path reads.

Bounds are explicit and every read is capped. A truncated read is declared
per source, because a holding comparison over a truncated row set would
report the rows it never saw as missing from the other side.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.execution.order_manager import WORKING_ORDER_STATUSES
from app.models import (
    AccountCurrencyBalanceSnapshot,
    Order,
    PortfolioSnapshot,
    Position,
    SystemEvent,
)
from app.observability.broker_reconciliation import (
    BROKER_RECONCILIATION_VERSION,
    DEFAULT_MARKET_VALUE_TOLERANCE_PCT,
    DEFAULT_QUANTITY_TOLERANCE,
    PROTECTIVE_ORDER_TYPES,
    BrokerHolding,
    CurrencyBalance,
    LocalPosition,
    ProtectiveOrder,
    reconciliation_diagnosis,
)
from app.observability.entry_funnel import version_stamp

MAX_POSITION_ROWS = 2000
MAX_ORDER_ROWS = 5000
MAX_BALANCE_ROWS = 5000

#: Default window searched backwards from the observation time for the newest
#: persisted broker book. Beyond it the holdings are evidence of another day.
DEFAULT_LOOKBACK_SECONDS = 86_400

EVENT_TYPE = "broker_reconciliation_monitor"

#: Fixed forever: changing it re-records every diagnostic already on disk.
_DIAGNOSTIC_NAMESPACE = UUID("5f1b2c90-6a3d-4e71-8c24-9d0a7b6e3f15")


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _holdings_from_snapshot(snapshot: PortfolioSnapshot) -> tuple[list[BrokerHolding], bool]:
    """Read the broker's own position lines out of a persisted snapshot payload.

    Nothing here is derived from local state: these are the rows the broker
    reported when the snapshot was accepted, which is exactly what the local
    ``positions`` table has to be checked against.

    Returns the holdings and whether the payload actually carried a position
    list. An empty list is a broker book with no positions; a payload without
    the key never recorded one, and the two cannot report the same thing.
    """
    payload = snapshot.payload if isinstance(snapshot.payload, dict) else {}
    rows = payload.get("positions")
    as_of = _utc(snapshot.as_of)
    holdings: list[BrokerHolding] = []
    if not isinstance(rows, list):
        return holdings, False
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        symbol = _text(raw.get("symbol"))
        quantity = _float(raw.get("quantity"))
        if symbol is None or quantity is None:
            continue
        holdings.append(
            BrokerHolding(
                symbol=symbol.upper(),
                quantity=quantity,
                venue=_text(raw.get("venue")),
                currency=_text(raw.get("currency")),
                market_value=_float(raw.get("market_value")),
                as_of=as_of,
                snapshot_id=str(snapshot.id),
            )
        )
    return holdings, True


async def _latest_broker_snapshot(
    session: AsyncSession, *, start: datetime, end: datetime
) -> PortfolioSnapshot | None:
    return (
        await session.execute(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.as_of >= start, PortfolioSnapshot.as_of <= end)
            .order_by(PortfolioSnapshot.as_of.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _local_positions(
    session: AsyncSession, *, limit: int
) -> tuple[list[LocalPosition], bool, int]:
    rows = list(
        (
            await session.execute(
                select(Position).order_by(Position.symbol, Position.venue).limit(limit + 1)
            )
        ).scalars()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    return (
        [
            LocalPosition(
                symbol=str(row.symbol).upper(),
                quantity=float(row.quantity or 0.0),
                venue=_text(row.venue),
                currency=_text(row.currency),
                market_value=_float(row.market_value),
                as_of=_utc(row.as_of),
                position_id=str(row.id),
            )
            for row in rows
        ],
        truncated,
        len(rows),
    )


async def _working_orders(
    session: AsyncSession, *, limit: int
) -> tuple[list[ProtectiveOrder], bool, int]:
    """Working rows for every symbol, protective or not.

    The non-protective ones are read deliberately: the report has to be able
    to say that the only working order on a symbol was a take-profit limit,
    which is why a reader looking at the raw order list thought it was safe.
    """
    rows = list(
        (
            await session.execute(
                select(Order)
                .where(func.lower(Order.status).in_(list(WORKING_ORDER_STATUSES)))
                .order_by(Order.symbol, Order.created_at)
                .limit(limit + 1)
            )
        ).scalars()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    orders: list[ProtectiveOrder] = []
    for row in rows:
        payload = row.raw_payload if isinstance(row.raw_payload, dict) else {}
        broker_payload = payload.get("broker") if isinstance(payload.get("broker"), dict) else {}
        venue = _text(payload.get("venue")) or _text(broker_payload.get("venue"))
        orders.append(
            ProtectiveOrder(
                symbol=str(row.symbol).upper(),
                side=str(row.side or "").lower(),
                quantity=float(row.qty or 0.0),
                order_type=str(row.order_type or ""),
                status=str(row.status or ""),
                venue=venue,
                stop_price=_float(row.stop_price),
                order_id=str(row.id),
                broker_order_id=_text(row.broker_order_id),
                idempotency_key=_text(row.idempotency_key),
            )
        )
    return orders, truncated, len(rows)


async def _currency_balances(
    session: AsyncSession, *, start: datetime, end: datetime, limit: int
) -> tuple[list[CurrencyBalance], bool, int]:
    rows = list(
        (
            await session.execute(
                select(AccountCurrencyBalanceSnapshot)
                .where(
                    AccountCurrencyBalanceSnapshot.collected_at >= start,
                    AccountCurrencyBalanceSnapshot.collected_at <= end,
                )
                .order_by(AccountCurrencyBalanceSnapshot.collected_at)
                .limit(limit + 1)
            )
        ).scalars()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    return (
        [
            CurrencyBalance(
                currency=str(row.currency).upper(),
                balance=float(row.balance or 0.0),
                source_tag=str(row.source_tag or ""),
                is_aggregate_fallback=bool(row.is_aggregate_fallback),
                collected_at=_utc(row.collected_at),
                broker_as_of=_utc(row.broker_as_of),
                account_id_reference=_text(row.account_id_reference),
                snapshot_id=str(row.source_snapshot_id) if row.source_snapshot_id else None,
            )
            for row in rows
        ],
        truncated,
        len(rows),
    )


def _base_currency(snapshot: PortfolioSnapshot | None) -> str:
    """Prefer the currency the broker reported with the book it reported.

    There is no configured base currency to fall back on, so an account that
    never recorded one is reported against the AUD the book is kept in.
    """
    payload = (
        snapshot.payload if snapshot is not None and isinstance(snapshot.payload, dict) else {}
    )
    account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    for candidate in (
        payload.get("base_currency"),
        account.get("base_currency"),
        account.get("currency"),
    ):
        text = _text(candidate)
        if text:
            return text.upper()
    return "AUD"


async def broker_reconciliation_monitor_report(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    lookback_seconds: int = DEFAULT_LOOKBACK_SECONDS,
    max_evidence_age_seconds: float | None = None,
    quantity_tolerance: float = DEFAULT_QUANTITY_TOLERANCE,
    market_value_tolerance_pct: float = DEFAULT_MARKET_VALUE_TOLERANCE_PCT,
    settings: Settings | None = None,
    position_limit: int = MAX_POSITION_ROWS,
    order_limit: int = MAX_ORDER_ROWS,
    balance_limit: int = MAX_BALANCE_ROWS,
) -> dict[str, Any]:
    """Compare persisted broker holdings, positions, protection and borrow evidence."""
    if not 1 <= lookback_seconds <= 31 * 86_400:
        raise ValueError("lookback_seconds_must_be_between_1_and_2678400")
    for label, limit, ceiling in (
        ("position_limit", position_limit, MAX_POSITION_ROWS),
        ("order_limit", order_limit, MAX_ORDER_ROWS),
        ("balance_limit", balance_limit, MAX_BALANCE_ROWS),
    ):
        if not 1 <= limit <= ceiling:
            raise ValueError(f"{label}_must_be_between_1_and_{ceiling}")
    cfg = settings or get_settings()
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
    start = observed_at - timedelta(seconds=lookback_seconds)

    snapshot = await _latest_broker_snapshot(session, start=start, end=observed_at)
    if snapshot is None:
        holdings, holdings_observed = [], False
    else:
        holdings, holdings_observed = _holdings_from_snapshot(snapshot)
    positions, positions_truncated, positions_read = await _local_positions(
        session, limit=position_limit
    )
    orders, orders_truncated, orders_read = await _working_orders(session, limit=order_limit)
    balances, balances_truncated, balances_read = await _currency_balances(
        session, start=start, end=observed_at, limit=balance_limit
    )

    report = reconciliation_diagnosis(
        broker_holdings=holdings,
        local_positions=positions,
        protective_orders=orders,
        currency_balances=balances,
        now=observed_at,
        base_currency=_base_currency(snapshot),
        broker_observed_at=_utc(snapshot.as_of) if snapshot is not None else None,
        broker_holdings_observed=holdings_observed,
        max_evidence_age_seconds=max_evidence_age_seconds,
        quantity_tolerance=quantity_tolerance,
        market_value_tolerance_pct=market_value_tolerance_pct,
        truncated={
            "positions": positions_truncated,
            "working_orders": orders_truncated,
            "currency_balances": balances_truncated,
        },
        sources={
            "broker_holdings": "latest_portfolio_snapshot_payload_positions_within_lookback",
            "application_positions": "positions_table_current_rows",
            "protective_orders": "orders_table_working_rows_all_types",
            "currency_balances": "account_currency_balance_snapshots_within_lookback",
            "protective_order_types": sorted(PROTECTIVE_ORDER_TYPES),
            "working_order_statuses": sorted(WORKING_ORDER_STATUSES),
            "lookback_seconds": lookback_seconds,
            "window_start": start.isoformat(),
            "broker_snapshot_id": str(snapshot.id) if snapshot is not None else None,
            "position_rows_read": positions_read,
            "working_order_rows_read": orders_read,
            "currency_balance_rows_read": balances_read,
        },
    )
    stamp = version_stamp(cfg)
    report["code_sha"] = stamp.code_sha
    report["config_hash"] = stamp.config_hash
    return report


def diagnostic_finding_key(report: dict[str, Any]) -> str:
    """Canonical key for *what was found*, excluding when it was read.

    A monitor polled every minute over an unchanged book would otherwise
    append an identical row every minute and bury the moment the finding
    actually changed. The read clock and the derived ages are therefore left
    out of the key; the evidence time (``broker_observed_at``) is kept, so a
    newer broker snapshot showing the same drift is still a new finding.
    """
    parts: list[str] = [
        str(report.get("version")),
        str(report.get("status")),
        str(report.get("broker_observed_at")),
        str(report.get("base_currency")),
    ]
    for row in report.get("holdings") or []:
        parts.append(
            f"h:{row.get('symbol')}:{row.get('venue')}:{row.get('status')}:"
            f"{row.get('quantity_delta')}"
        )
    for row in report.get("protection") or []:
        parts.append(
            f"p:{row.get('symbol')}:{row.get('venue')}:{row.get('status')}:"
            f"{row.get('uncovered_quantity')}"
        )
    for row in report.get("currencies") or []:
        parts.append(f"c:{row.get('currency')}:{row.get('status')}:{row.get('balance')}")
    for row in report.get("missing_evidence") or []:
        parts.append(f"m:{row.get('evidence')}:{row.get('currency')}:{row.get('reason')}")
    return "|".join(parts)


def diagnostic_event_id(report: dict[str, Any]) -> str:
    """Stable id for one finding, so re-reading unchanged rows records once."""
    key = diagnostic_finding_key(report)
    return str(uuid5(_DIAGNOSTIC_NAMESPACE, f"{BROKER_RECONCILIATION_VERSION}|{key}"))


async def persist_monitor_diagnostic(session: AsyncSession, report: dict[str, Any]) -> str:
    """Append the report as a diagnostic ``SystemEvent``; nothing else is written.

    Idempotent by finding: re-reading an unchanged book records one row, and
    the stored context is that finding's first observation. The caller owns
    the transaction, as elsewhere in the API layer.
    """
    event_id = UUID(diagnostic_event_id(report))
    existing = (
        await session.execute(select(SystemEvent.id).where(SystemEvent.id == event_id))
    ).scalar_one_or_none()
    if existing is not None:
        return str(event_id)
    summary = report.get("summary") or {}
    level = "info" if report.get("status") == "RECONCILED" else "warning"
    session.add(
        SystemEvent(
            id=event_id,
            level=level,
            event_type=EVENT_TYPE,
            message=(
                f"{report.get('status')}:"
                f"mismatched={summary.get('mismatched')}:"
                f"unprotected={summary.get('positions_unprotected')}:"
                f"missing_evidence={summary.get('missing_evidence')}"
            ),
            context=dict(report),
        )
    )
    await session.flush()
    return str(event_id)
