"""Read-only evidence gathering for the AU order-path diagnostic.

Every query here is a ``SELECT``. Nothing is written, flushed or committed,
and no broker or provider is contacted: the diagnostic explains what the
system already recorded about its AU orders, and it must not change the
thing it is measuring — least of all an order.

Orders are *not* filtered to AU in SQL. The venue markers live inside a JSON
payload whose shape differs by writer, so the scan takes every order row in
the period and classifies each one from its own recorded evidence. That also
keeps the orders whose venue was never recorded visible as
``venue_unobserved`` instead of silently dropping them.

Bounds are explicit and every read is capped. When a cap is hit the report
says so per source, because an aggregate over a truncated row set is a
partial count and must not be read as the period's full order population.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.models import BrokerOrderEvent, Execution, Order, PositionLifecycle, SystemEvent
from app.observability.au_order_path import (
    BrokerEventEvidence,
    ExecutionEvidence,
    LifecycleEvidence,
    OrderEvidence,
    au_order_path_diagnosis,
)
from app.observability.entry_funnel import version_stamp
from app.performance.reaggregation import validate_bounds

MAX_ORDER_ROWS = 5000
MAX_EXECUTION_ROWS = 20000
MAX_BROKER_EVENT_ROWS = 20000
MAX_LIFECYCLE_ROWS = 2000

#: System events written by the submission path when the broker refused or
#: never answered. They carry the idempotency key, which is how they are
#: matched back to an order row.
SUBMIT_FAILURE_EVENT_TYPES: tuple[str, ...] = ("broker_submit_failed", "broker_submit_timeout")

#: SQLite historically caps bound parameters per statement; chunking the id
#: filters keeps the same query working on both backends.
_ID_CHUNK = 400


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _chunks(values: Sequence[Any], size: int = _ID_CHUNK) -> list[Sequence[Any]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def _payload(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _execution_evidence(row: Execution) -> ExecutionEvidence:
    payload = _payload(row.raw_payload)
    return ExecutionEvidence(
        execution_id=row.broker_execution_id or payload.get("execution_id"),
        qty=row.qty,
        price=row.price,
        executed_at=_utc(row.executed_at),
        fill_source=payload.get("fill_source"),
        currency=payload.get("currency"),
        exchange=payload.get("exchange"),
        venue=payload.get("venue"),
    )


def _lifecycle_evidence(row: PositionLifecycle) -> LifecycleEvidence:
    return LifecycleEvidence(
        lifecycle_id=str(row.id),
        symbol=str(row.symbol),
        venue=row.venue,
        currency=row.currency,
        status=row.status,
        stop_price=row.stop_price,
        stop_status=row.stop_status,
        protection_submitted=bool(row.protection_submitted),
        opened_at=_utc(row.opened_at),
        closed_at=_utc(row.closed_at),
    )


async def _orders(
    session: AsyncSession, *, start: datetime, end: datetime, limit: int
) -> tuple[list[Order], bool]:
    rows = list(
        (
            await session.execute(
                select(Order)
                .where(Order.created_at >= start, Order.created_at <= end)
                .order_by(Order.created_at, Order.id)
                .limit(limit + 1)
            )
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


async def _executions(
    session: AsyncSession, *, order_ids: Sequence[UUID], limit: int
) -> tuple[dict[UUID, list[Execution]], bool, int]:
    by_order: dict[UUID, list[Execution]] = {}
    read = 0
    truncated = False
    for chunk in _chunks(order_ids):
        remaining = limit - read
        if remaining <= 0:
            truncated = truncated or bool(chunk)
            break
        rows = list(
            (
                await session.execute(
                    select(Execution)
                    .where(Execution.order_id.in_(chunk))
                    .order_by(Execution.executed_at, Execution.id)
                    .limit(remaining + 1)
                )
            ).scalars()
        )
        if len(rows) > remaining:
            truncated = True
            rows = rows[:remaining]
        read += len(rows)
        for row in rows:
            by_order.setdefault(row.order_id, []).append(row)
    return by_order, truncated, read


async def _broker_events(
    session: AsyncSession, *, order_ids: Sequence[UUID], limit: int
) -> tuple[dict[UUID, list[BrokerOrderEvent]], bool, int]:
    by_order: dict[UUID, list[BrokerOrderEvent]] = {}
    read = 0
    truncated = False
    for chunk in _chunks(order_ids):
        remaining = limit - read
        if remaining <= 0:
            truncated = truncated or bool(chunk)
            break
        rows = list(
            (
                await session.execute(
                    select(BrokerOrderEvent)
                    .where(BrokerOrderEvent.order_id.in_(chunk))
                    .order_by(BrokerOrderEvent.event_at, BrokerOrderEvent.id)
                    .limit(remaining + 1)
                )
            ).scalars()
        )
        if len(rows) > remaining:
            truncated = True
            rows = rows[:remaining]
        read += len(rows)
        for row in rows:
            if row.order_id is not None:
                by_order.setdefault(row.order_id, []).append(row)
    return by_order, truncated, read


async def _failure_events(
    session: AsyncSession, *, start: datetime, end: datetime, limit: int
) -> tuple[dict[str, list[dict[str, Any]]], bool, int]:
    """Submit failures of the period, indexed by the idempotency key they name."""
    rows = list(
        (
            await session.execute(
                select(SystemEvent)
                .where(
                    SystemEvent.event_type.in_(SUBMIT_FAILURE_EVENT_TYPES),
                    SystemEvent.created_at >= start,
                    SystemEvent.created_at <= end,
                )
                .order_by(SystemEvent.created_at, SystemEvent.id)
                .limit(limit + 1)
            )
        ).scalars()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    by_key: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        context = _payload(row.context)
        key = str(context.get("idempotency_key") or "").strip()
        if not key:
            continue
        by_key.setdefault(key, []).append(
            {
                "event_type": row.event_type,
                "message": row.message,
                "symbol": context.get("symbol"),
                "created_at": _utc(row.created_at),
            }
        )
    return by_key, truncated, len(rows)


async def _lifecycles(
    session: AsyncSession, *, start: datetime, end: datetime, limit: int
) -> tuple[list[PositionLifecycle], bool]:
    """AU lifecycles that were open at some point inside the period."""
    rows = list(
        (
            await session.execute(
                select(PositionLifecycle)
                .where(
                    PositionLifecycle.venue == "AU",
                    or_(
                        PositionLifecycle.opened_at.is_(None),
                        PositionLifecycle.opened_at <= end,
                    ),
                    or_(
                        PositionLifecycle.closed_at.is_(None),
                        PositionLifecycle.closed_at >= start,
                    ),
                )
                .order_by(PositionLifecycle.symbol, PositionLifecycle.id)
                .limit(limit + 1)
            )
        ).scalars()
    )
    return rows[:limit], len(rows) > limit


async def au_order_path_report(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    now: datetime | None = None,
    settings: Settings | None = None,
    order_limit: int = MAX_ORDER_ROWS,
    execution_limit: int = MAX_EXECUTION_ROWS,
    broker_event_limit: int = MAX_BROKER_EVENT_ROWS,
    lifecycle_limit: int = MAX_LIFECYCLE_ROWS,
) -> dict[str, Any]:
    """Diagnose the persisted AU order path over the inclusive ``[start, end]``."""
    start, end = validate_bounds(start, end)
    for label, limit, ceiling in (
        ("order_limit", order_limit, MAX_ORDER_ROWS),
        ("execution_limit", execution_limit, MAX_EXECUTION_ROWS),
        ("broker_event_limit", broker_event_limit, MAX_BROKER_EVENT_ROWS),
        ("lifecycle_limit", lifecycle_limit, MAX_LIFECYCLE_ROWS),
    ):
        if not 1 <= limit <= ceiling:
            raise ValueError(f"{label}_must_be_between_1_and_{ceiling}")
    cfg = settings or get_settings()
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)

    order_rows, orders_truncated = await _orders(session, start=start, end=end, limit=order_limit)
    order_ids = [row.id for row in order_rows]
    executions, executions_truncated, executions_read = await _executions(
        session, order_ids=order_ids, limit=execution_limit
    )
    broker_events, events_truncated, events_read = await _broker_events(
        session, order_ids=order_ids, limit=broker_event_limit
    )
    failures, failures_truncated, failures_read = await _failure_events(
        session, start=start, end=end, limit=order_limit
    )
    lifecycle_rows, lifecycles_truncated = await _lifecycles(
        session, start=start, end=end, limit=lifecycle_limit
    )

    orders: list[OrderEvidence] = []
    for row in order_rows:
        key = str(row.idempotency_key or "")
        orders.append(
            OrderEvidence(
                order_id=str(row.id),
                symbol=str(row.symbol),
                side=row.side,
                qty=row.qty,
                status=row.status,
                order_type=row.order_type,
                limit_price=row.limit_price,
                stop_price=row.stop_price,
                created_at=_utc(row.created_at),
                submitted_at=_utc(row.submitted_at),
                broker_order_id=row.broker_order_id,
                idempotency_key=key or None,
                raw_payload=_payload(row.raw_payload),
                executions=tuple(_execution_evidence(item) for item in executions.get(row.id, [])),
                broker_events=tuple(
                    BrokerEventEvidence(
                        event_type=item.event_type,
                        broker_status=item.broker_status,
                        event_at=_utc(item.event_at),
                    )
                    for item in broker_events.get(row.id, [])
                ),
                failure_events=tuple(failures.get(key, [])),
            )
        )

    report = au_order_path_diagnosis(
        orders=orders,
        lifecycles=[_lifecycle_evidence(row) for row in lifecycle_rows],
        period_start=start,
        period_end=end,
        now=observed_at,
        truncated={
            "orders": orders_truncated,
            "executions": executions_truncated,
            "broker_events": events_truncated,
            "submit_failure_events": failures_truncated,
            "lifecycles": lifecycles_truncated,
        },
        sources={
            "orders": "orders_created_within_period",
            "executions": "executions_of_the_scanned_orders_any_instant",
            "broker_events": "broker_order_events_of_the_scanned_orders_any_instant",
            "submit_failures": "system_events_broker_submit_failed_or_timeout_within_period",
            "lifecycles": "position_lifecycles_venue_au_open_during_period",
            "venue_basis": "recorded_order_and_broker_evidence_not_current_symbol_mapping",
            "order_rows_read": len(order_rows),
            "execution_rows_read": executions_read,
            "broker_event_rows_read": events_read,
            "submit_failure_rows_read": failures_read,
            "lifecycle_rows_read": len(lifecycle_rows),
        },
    )
    stamp = version_stamp(cfg)
    report["code_sha"] = stamp.code_sha
    report["config_hash"] = stamp.config_hash
    return report

