"""Broker order update normalizer — polling fallback (streaming optional)."""

from __future__ import annotations

import math
import sys
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.factory import get_broker
from app.brokers.models import InternalOrderState, assert_order_transition
from app.brokers.venue_orders import is_sane_equity_price
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.execution.order_manager import WORKING_ORDER_STATUSES
from app.intraday.events import IntradayEventBus
from app.models import BrokerOrderEvent, Execution, Order

logger = get_logger(__name__)

_STATUS_MAP = {
    "new": InternalOrderState.ACCEPTED,
    "accepted": InternalOrderState.ACCEPTED,
    "pending_new": InternalOrderState.SUBMITTED,
    "partially_filled": InternalOrderState.PARTIALLY_FILLED,
    "filled": InternalOrderState.FILLED,
    "canceled": InternalOrderState.CANCELLED,
    "cancelled": InternalOrderState.CANCELLED,
    "pending_cancel": InternalOrderState.CANCEL_PENDING,
    "pending_replace": InternalOrderState.REPLACE_PENDING,
    "replaced": InternalOrderState.REPLACED,
    "rejected": InternalOrderState.REJECTED,
    "expired": InternalOrderState.EXPIRED,
    "unknown": InternalOrderState.UNKNOWN,
}

# Folded; compare with func.lower so a row's casing cannot hide it.
_OPENISH = WORKING_ORDER_STATUSES

# States in which a broker may report explicit executions. A cancel can carry
# fills for the part that traded before the cancel landed.
_FILL_BEARING = {
    InternalOrderState.PARTIALLY_FILLED,
    InternalOrderState.FILLED,
    InternalOrderState.CANCELLED,
}

_TERMINAL_STATES = {
    InternalOrderState.FILLED.value,
    InternalOrderState.CANCELLED.value,
    InternalOrderState.REJECTED.value,
    InternalOrderState.EXPIRED.value,
    InternalOrderState.REPLACED.value,
}

# Late commission reports arrive minutes-to-hours after the fill. Re-check a
# small, explicitly bounded set of recently closed orders — never full history.
TERMINAL_FEE_POLL_MAX_ORDERS = 25
TERMINAL_FEE_POLL_LOOKBACK_HOURS = 48

# Marks a row written from an explicit broker execution rather than an
# order-level aggregate; the two must never be summed for the same order.
_EXPLICIT_SOURCE = "broker_execution"
_UNSET_DOUBLE = sys.float_info.max


def _finite(value: Any) -> float | None:
    """Finite number, or None for missing / inf / NaN / IBKR UNSET_DOUBLE."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or abs(number) >= _UNSET_DOUBLE:
        return None
    return number


def _parse_executed_at(value: Any) -> datetime | None:
    """Parse the broker's execution instant. Never invents one."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _is_explicit_row(execution: Execution) -> bool:
    payload = execution.raw_payload if isinstance(execution.raw_payload, dict) else {}
    return payload.get("fill_source") == _EXPLICIT_SOURCE


def empty_fill_result() -> dict[str, Any]:
    """The "nothing to persist" shape returned by the fill-persistence helpers."""
    return {"inserted": 0, "fees_updated": 0, "unknown": 0, "conflict": False, "explicit": False}


def _same_execution(execution: Execution, parsed: dict[str, Any]) -> bool:
    """True when a legacy aggregate row describes exactly this one execution."""
    stored_id = str(execution.broker_execution_id or "").strip()
    if not stored_id or stored_id != parsed["execution_id"]:
        return False
    qty = _finite(execution.qty)
    price = _finite(execution.price)
    if qty is None or price is None:
        return False
    return abs(qty - parsed["qty"]) <= 1e-9 * max(1.0, abs(qty)) and abs(
        price - parsed["price"]
    ) <= 1e-9 * max(1.0, abs(price))


def _normalize_fill(entry: Any, *, order_raw: dict[str, Any]) -> dict[str, Any] | None:
    """One validated broker execution, or None when the details are unusable.

    A fill is only usable with a broker execution id, a finite positive
    quantity and price, and the broker's own execution instant. Submission
    or observation time is never substituted here — a fill without a real
    timestamp is reported unknown instead of being dated wrongly.
    """
    if not isinstance(entry, dict):
        return None
    execution_id = str(entry.get("execution_id") or entry.get("execId") or "").strip()
    qty = _finite(entry.get("qty"))
    price = _finite(entry.get("price"))
    executed_at = _parse_executed_at(entry.get("executed_at"))
    if not execution_id or qty is None or qty <= 0:
        return None
    if price is None or not is_sane_equity_price(price):
        return None
    if executed_at is None:
        return None
    currency = str(entry.get("currency") or order_raw.get("currency") or "").strip().upper()
    commission_currency = str(entry.get("commission_currency") or "").strip().upper()
    payload: dict[str, Any] = {
        "fill_source": _EXPLICIT_SOURCE,
        "execution_id": execution_id,
        "qty": qty,
        "price": price,
        "currency": currency or None,
        "venue": str(entry.get("venue") or order_raw.get("venue") or "").strip().upper() or None,
        "exchange": str(entry.get("exchange") or order_raw.get("exchange") or "").strip().upper()
        or None,
        "account": str(entry.get("account") or order_raw.get("account") or "").strip() or None,
        "timestamp_quality": "broker_execution",
    }
    commission = _finite(entry.get("commission"))
    if commission is not None:
        payload["commission"] = commission
        payload["commission_currency"] = commission_currency or None
    return {
        "execution_id": execution_id,
        "qty": qty,
        "price": price,
        "executed_at": executed_at,
        "payload": payload,
    }


def _merge_known_fee(execution: Execution, parsed: dict[str, Any]) -> bool:
    """Fold a later commission report into an existing fill.

    A known fee is never replaced (no double counting, no silent restating)
    and a known fee is never overwritten by a missing one.
    """
    incoming = parsed["payload"]
    if "commission" not in incoming:
        return False
    stored = dict(execution.raw_payload or {})
    if stored.get("commission") is not None:
        return False
    stored["commission"] = incoming["commission"]
    stored["commission_currency"] = incoming.get("commission_currency")
    stored["commission_source"] = "late_broker_report"
    execution.raw_payload = stored
    return True


def _adopt_legacy_row(execution: Execution, parsed: dict[str, Any]) -> bool:
    """Upgrade the one aggregate row that provably *is* this execution."""
    stored = dict(execution.raw_payload or {})
    changed = stored.get("fill_source") != _EXPLICIT_SOURCE
    if changed:
        superseded = execution.executed_at
        merged = {**stored, **parsed["payload"]}
        if stored.get("commission") is not None and "commission" not in parsed["payload"]:
            merged["commission"] = stored.get("commission")
            merged["commission_currency"] = stored.get("commission_currency")
        merged["adopted_from_aggregate"] = True
        if superseded is not None and superseded != parsed["executed_at"]:
            merged["superseded_timestamp"] = superseded.isoformat()
        execution.raw_payload = merged
        execution.executed_at = parsed["executed_at"]
        execution.broker_execution_id = parsed["execution_id"]
        return True
    return _merge_known_fee(execution, parsed)


async def persist_explicit_broker_fills(
    session: AsyncSession, row: Order, order_raw: dict[str, Any] | None
) -> dict[str, Any]:
    """Persist each explicit broker execution once, keyed by order + exec id.

    Shared by the polling path and the immediate submission / status-sync
    paths so one broker execution can only ever become one row, whichever
    path observes it first. Idempotent: a repeated observation of the same
    executions writes nothing. New executions are still recorded, and a
    commission that arrives later lands on the fill it belongs to.
    """
    out = empty_fill_result()
    raw = dict(order_raw or {})
    entries = raw.get("fills")
    if not isinstance(entries, list) or not entries:
        return out
    existing = list(
        (await session.execute(select(Execution).where(Execution.order_id == row.id)))
        .scalars()
        .all()
    )
    out["explicit"] = any(_is_explicit_row(item) for item in existing)

    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    unknown = 0
    for entry in entries:
        item = _normalize_fill(entry, order_raw=raw)
        if item is None:
            unknown += 1
            continue
        if item["execution_id"] in seen:
            continue  # same execution repeated inside one payload
        seen.add(item["execution_id"])
        parsed.append(item)
    out["unknown"] = unknown
    if unknown:
        row.raw_payload = {
            **(row.raw_payload or {}),
            "execution_details_missing": True,
            "unusable_broker_fills": unknown,
        }
    if not parsed:
        return out

    legacy = [item for item in existing if not _is_explicit_row(item)]
    if legacy:
        # A single aggregate row that is demonstrably this one execution can
        # be upgraded in place. Anything else would either duplicate the
        # quantity or silently drop it, so stop and ask for reconciliation.
        if len(existing) == 1 and len(parsed) == 1 and _same_execution(legacy[0], parsed[0]):
            if _adopt_legacy_row(legacy[0], parsed[0]):
                out["fees_updated"] += 1
            out["explicit"] = True
            return out
        row.status = InternalOrderState.RECONCILIATION_REQUIRED.value
        row.raw_payload = {
            **(row.raw_payload or {}),
            "fill_reconciliation_required": True,
            "fill_reconciliation": {
                "reason": "aggregate_execution_conflicts_with_broker_fills",
                "aggregate_rows": len(legacy),
                "aggregate_qty": sum(float(item.qty or 0) for item in legacy),
                "broker_fill_count": len(parsed),
                "broker_fill_qty": sum(item["qty"] for item in parsed),
                "broker_execution_ids": sorted(seen),
                "observed_at": datetime.now(UTC).isoformat(),
            },
        }
        out["conflict"] = True
        return out

    by_exec_id = {
        str(item.broker_execution_id or "").strip(): item
        for item in existing
        if str(item.broker_execution_id or "").strip()
    }
    for item in parsed:
        found = by_exec_id.get(item["execution_id"])
        if found is not None:
            if _merge_known_fee(found, item):
                out["fees_updated"] += 1
            continue
        execution = Execution(
            id=uuid4(),
            order_id=row.id,
            broker_execution_id=item["execution_id"],
            symbol=row.symbol,
            qty=item["qty"],
            price=item["price"],
            executed_at=item["executed_at"],
            raw_payload=item["payload"],
        )
        session.add(execution)
        by_exec_id[item["execution_id"]] = execution
        out["inserted"] += 1
    out["explicit"] = True
    return out


async def record_aggregate_fill(
    session: AsyncSession, row: Order, remote: Any, *, event_ts: Any
) -> bool:
    """Legacy path: brokers that report only ``filled_qty`` + average price.

    Both must be explicitly present — the order's requested quantity is not
    evidence that it traded. The timestamp is tagged because it is the
    submission/observation instant, not a real execution time. Returns True
    when a row was written.
    """
    already_recorded = (
        await session.execute(select(Execution.id).where(Execution.order_id == row.id).limit(1))
    ).first()
    if already_recorded is not None:
        return False
    raw = dict(getattr(remote, "raw", None) or {})
    execution_id = raw.get("execution_id") or raw.get("execId")
    quantity = _finite(getattr(remote, "filled_qty", None))
    price = _finite(getattr(remote, "avg_fill_price", None))
    if quantity is None or quantity <= 0 or price is None or not is_sane_equity_price(price):
        row.raw_payload = {**(row.raw_payload or {}), "execution_details_missing": True}
        return False
    stamped = event_ts if getattr(event_ts, "tzinfo", None) else datetime.now(UTC)
    session.add(
        Execution(
            id=uuid4(),
            order_id=row.id,
            broker_execution_id=str(execution_id) if execution_id else None,
            symbol=row.symbol,
            qty=quantity,
            price=price,
            executed_at=stamped,
            raw_payload={
                **raw,
                "fill_source": "order_aggregate",
                "timestamp_quality": "submission_or_observation",
            },
        )
    )
    return True


class BrokerUpdateProcessor:
    def __init__(self, session: AsyncSession, *, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.broker = get_broker(self.settings)
        self.bus = IntradayEventBus(session, settings=self.settings)

    async def poll_and_apply(self, *, remote_orders: list[Any] | None = None) -> dict[str, Any]:
        """Polling fallback when streaming disabled.

        Pass ``remote_orders`` from a shared broker book to avoid a second
        ``get_open_orders`` call during scheduled reconciliation.
        """
        updated = 0
        skipped_stale = 0
        skipped_unchanged = 0
        fills_updated = 0
        try:
            if remote_orders is None:
                remote_orders = await self.broker.get_open_orders()
            # Only open-ish local rows — not the full order history.
            local = list(
                (
                    await self.session.execute(
                        select(Order).where(func.lower(Order.status).in_(list(_OPENISH)))
                    )
                )
                .scalars()
                .all()
            )
        except Exception as exc:  # noqa: BLE001
            await self.bus.publish(
                event_type="DATA_STALE",
                source="broker_poll",
                deduplication_key=f"broker_poll_fail:{datetime.now(UTC).strftime('%Y%m%d%H%M')}",
                requires_risk_review=True,
                importance="high",
                payload={"error": str(exc)[:200]},
                bypass_cooldown=True,
            )
            return {"updated": 0, "error": str(exc)[:200], "fallback": "reconciliation_required"}

        remote_by_id = {
            getattr(o, "broker_order_id", None): o
            for o in (remote_orders or [])
            if getattr(o, "broker_order_id", None)
        }
        for row in local:
            if not row.broker_order_id:
                continue
            remote = remote_by_id.get(row.broker_order_id)
            # Local still open but missing from open-orders → likely filled/cancelled;
            # fetch once by id. Skip when remote list was empty due to broker outage
            # (handled above).
            if remote is None and hasattr(self.broker, "get_order"):
                try:
                    remote = await self.broker.get_order(row.broker_order_id)
                except Exception:  # noqa: BLE001
                    continue
            if remote is None:
                continue
            applied = await self.apply_remote_status(row, remote.status.value, remote)
            if applied == "updated":
                updated += 1
            elif applied == "stale":
                skipped_stale += 1
            elif applied == "unchanged":
                skipped_unchanged += 1
            elif applied == "fills_updated":
                fills_updated += 1
        late = await self.poll_terminal_fee_updates()
        return {
            "updated": updated,
            "skipped_stale": skipped_stale,
            "skipped_unchanged": skipped_unchanged,
            "fills_updated": fills_updated,
            "late_fee_poll": late,
            "mode": "polling",
        }

    async def poll_terminal_fee_updates(
        self,
        *,
        limit: int = TERMINAL_FEE_POLL_MAX_ORDERS,
        lookback_hours: int = TERMINAL_FEE_POLL_LOOKBACK_HOURS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Re-read a bounded set of recently closed orders for late fills/fees.

        IBKR commission reports can land well after the terminal status, so an
        order that will never change status again still needs one more look.
        The window and the row count are both capped so this can never walk the
        full order history.
        """
        out: dict[str, Any] = {
            "checked": 0,
            "inserted": 0,
            "fees_updated": 0,
            "unknown": 0,
            "reconciliation": 0,
            "errors": 0,
        }
        if limit <= 0 or lookback_hours <= 0 or not hasattr(self.broker, "get_order"):
            return out
        cutoff = (now or datetime.now(UTC)) - timedelta(hours=lookback_hours)
        rows = list(
            (
                await self.session.execute(
                    select(Order)
                    .where(
                        func.lower(Order.status).in_(
                            [
                                InternalOrderState.FILLED.value.lower(),
                                InternalOrderState.CANCELLED.value.lower(),
                            ]
                        )
                    )
                    .where(Order.broker_order_id.is_not(None))
                    .where(or_(Order.updated_at >= cutoff, Order.created_at >= cutoff))
                    .order_by(Order.updated_at.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            out["checked"] += 1
            try:
                remote = await self.broker.get_order(row.broker_order_id)
            except Exception:  # noqa: BLE001 - a closed order may be off the book
                out["errors"] += 1
                continue
            if remote is None:
                continue
            mapped = _STATUS_MAP.get(
                str(getattr(getattr(remote, "status", None), "value", "") or "").lower(),
                InternalOrderState.UNKNOWN,
            )
            if mapped not in _FILL_BEARING:
                # Status drift on a terminal row is for reconciliation, not here.
                continue
            result = await self.persist_broker_fills(row, remote, mapped=mapped)
            out["inserted"] += result["inserted"]
            out["fees_updated"] += result["fees_updated"]
            out["unknown"] += result["unknown"]
            out["reconciliation"] += 1 if result["conflict"] else 0
        if out["inserted"] or out["fees_updated"] or out["reconciliation"]:
            await self.session.flush()
        return out

    async def persist_broker_fills(
        self, row: Order, remote: Any, *, mapped: InternalOrderState
    ) -> dict[str, Any]:
        """Explicit broker executions for a fill-bearing remote status."""
        if mapped not in _FILL_BEARING:
            return empty_fill_result()
        return await persist_explicit_broker_fills(self.session, row, getattr(remote, "raw", None))

    async def _record_aggregate_fill(self, row: Order, remote: Any, *, event_ts: Any) -> None:
        await record_aggregate_fill(self.session, row, remote, event_ts=event_ts)

    async def _publish_fill_progress(
        self, row: Order, mapped: InternalOrderState, carried: dict[str, Any]
    ) -> None:
        count = (
            await self.session.execute(
                select(func.count(Execution.id)).where(Execution.order_id == row.id)
            )
        ).scalar_one()
        await self.bus.publish(
            event_type="ORDER_FILL_OBSERVED",
            source="broker_update",
            symbols=[row.symbol],
            deduplication_key=f"order:{row.broker_order_id}:fills:{count}:{carried['fees_updated']}",
            order_id=row.id,
            payload={
                "status": mapped.value,
                "executions": int(count),
                "inserted": carried["inserted"],
                "fees_updated": carried["fees_updated"],
            },
        )

    async def _record_broker_funnel(self, row: Order, remote: Any) -> None:
        """Record only the broker facts this polling path actually observed."""
        from app.observability import entry_funnel as funnel
        from app.observability.entry_funnel_store import record_funnel_events

        stamped = getattr(remote, "submitted_at", None)
        source = (
            funnel.OBSERVED_FROM_BROKER_SUBMIT
            if getattr(stamped, "tzinfo", None) is not None
            else funnel.OBSERVED_LOCALLY
        )
        ctx = funnel.funnel_context(
            run_ref=row.decision_id,
            settings=self.settings,
            venue=(row.raw_payload or {}).get("venue"),
        )
        status = str(getattr(getattr(remote, "status", None), "value", "unknown") or "unknown")
        executions = list(
            (
                await self.session.execute(select(Execution).where(Execution.order_id == row.id))
            ).scalars()
        )
        explicit = [
            item
            for item in executions
            if isinstance(item.raw_payload, dict)
            and item.raw_payload.get("fill_source") == _EXPLICIT_SOURCE
            and item.broker_execution_id
        ]

        def build() -> list[Any]:
            events = [
                funnel.broker_ack_event(
                    ctx,
                    order_id=row.id,
                    broker_order_id=row.broker_order_id,
                    outcome=status,
                    status=(
                        funnel.STATUS_DROP
                        if status in {"rejected", "unknown"}
                        else funnel.STATUS_PASS
                    ),
                    reason="broker_polled_order_status",
                    symbol=row.symbol,
                    observed_at=stamped if source != funnel.OBSERVED_LOCALLY else None,
                    observed_at_source=source,
                )
            ]
            events.extend(
                funnel.broker_execution_event(
                    ctx,
                    order_id=row.id,
                    broker_order_id=row.broker_order_id,
                    execution_id=item.broker_execution_id,
                    symbol=row.symbol,
                    executed_at=item.executed_at,
                )
                for item in explicit
            )
            if status == "filled" and not explicit:
                events.append(
                    funnel.unobserved_execution_detail(
                        ctx,
                        order_id=row.id,
                        broker_order_id=row.broker_order_id,
                        outcome="aggregate" if executions else "missing",
                        reason=(
                            funnel.REASON_EXECUTION_AGGREGATE_ONLY
                            if executions
                            else funnel.REASON_EXECUTION_UNAVAILABLE
                        ),
                        symbol=row.symbol,
                        observed_at=stamped if source != funnel.OBSERVED_LOCALLY else None,
                        observed_at_source=source,
                    )
                )
            return events

        await record_funnel_events(self.session, logger, build)

    async def apply_remote_status(self, row: Order, raw_status: str, remote: Any) -> str:
        mapped = _STATUS_MAP.get(raw_status.lower(), InternalOrderState.UNKNOWN)
        # Already in sync — no BrokerOrderEvent / bus write amp. The broker can
        # still have added executions or a late commission under the same
        # status (another partial, or a fee report after the fill), so those are
        # processed before returning.
        if row.status == mapped.value:
            carried = await self.persist_broker_fills(row, remote, mapped=mapped)
            if carried["conflict"]:
                await self.session.flush()
                return "reconciliation"
            if carried["inserted"] or carried["fees_updated"]:
                await self.session.flush()
                await self._record_broker_funnel(row, remote)
                await self._publish_fill_progress(row, mapped, carried)
                return "fills_updated"
            if carried["unknown"]:
                await self.session.flush()
            await self._record_broker_funnel(row, remote)
            return "unchanged"

        event_ts = getattr(remote, "submitted_at", None) or datetime.now(UTC)
        self.session.add(
            BrokerOrderEvent(
                id=uuid4(),
                order_id=row.id,
                broker_order_id=row.broker_order_id,
                event_type=raw_status.lower(),
                broker_status=raw_status,
                event_at=event_ts if getattr(event_ts, "tzinfo", None) else datetime.now(UTC),
                payload={
                    "filled_qty": getattr(remote, "filled_qty", None),
                    "avg_fill_price": getattr(remote, "avg_fill_price", None),
                },
            )
        )
        terminal = _TERMINAL_STATES
        if row.status in terminal and mapped.value not in terminal:
            await self.session.flush()
            return "stale"
        try:
            if row.status in {s.value for s in InternalOrderState}:
                assert_order_transition(InternalOrderState(row.status), mapped)
        except ValueError:
            row.raw_payload = {**(row.raw_payload or {}), "illegal_transition_observed": True}
            row.status = InternalOrderState.RECONCILIATION_REQUIRED.value
            await self.session.flush()
            return "reconciliation"
        row.status = mapped.value
        # Explicit broker executions are authoritative; the order-level
        # aggregate is only a fallback for brokers that report no fill list.
        carried = await self.persist_broker_fills(row, remote, mapped=mapped)
        if carried["conflict"]:
            await self.session.flush()
            return "reconciliation"
        if mapped == InternalOrderState.FILLED and not carried["explicit"]:
            await self._record_aggregate_fill(row, remote, event_ts=event_ts)
        await self.session.flush()
        await self._record_broker_funnel(row, remote)
        etype = "ORDER_FILLED" if mapped == InternalOrderState.FILLED else "BROKER_ORDER_UPDATE"
        if mapped == InternalOrderState.PARTIALLY_FILLED:
            etype = "ORDER_PARTIALLY_FILLED"
        elif mapped == InternalOrderState.CANCELLED:
            etype = "ORDER_CANCELLED"
        elif mapped == InternalOrderState.REJECTED:
            etype = "ORDER_REJECTED"
        await self.bus.publish(
            event_type=etype,
            source="broker_update",
            symbols=[row.symbol],
            deduplication_key=f"order:{row.broker_order_id}:{mapped.value}",
            order_id=row.id,
            requires_execution_review=mapped
            in {InternalOrderState.REJECTED, InternalOrderState.UNKNOWN},
            payload={"status": mapped.value},
        )
        return "updated"
