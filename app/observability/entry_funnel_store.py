"""Idempotent persistence and bounded summaries of observed entry-funnel events."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SystemEvent
from app.observability.entry_funnel import (
    STAGE_BROKER_ACK,
    STAGE_BROKER_EXECUTION,
    STATUS_UNOBSERVED,
    FunnelEvent,
    emit,
)


async def persist_funnel_events(session: AsyncSession, events: list[dict]) -> int:
    if not events:
        return 0
    by_id = {UUID(event["event_id"]): event for event in events}
    existing = set(
        (await session.execute(select(SystemEvent.id).where(SystemEvent.id.in_(by_id)))).scalars()
    )
    for event_id, event in by_id.items():
        if event_id in existing:
            continue
        raw_workflow = event.get("workflow_id")
        try:
            workflow = UUID(str(raw_workflow)) if raw_workflow else None
        except ValueError:
            workflow = None
        session.add(
            SystemEvent(
                id=event_id,
                level="info",
                event_type="entry_funnel",
                message=f"{event['stage']}:{event['status']}:{event['reason']}",
                context=dict(event),
                workflow_id=workflow,
            )
        )
    await session.flush()
    return len(by_id) - len(existing)


async def record_funnel_events(
    session: AsyncSession, logger: Any, build: Callable[[], Iterable[FunnelEvent]]
) -> int:
    """Log and persist observations from inside a live trading path.

    Trading paths call this while holding the only session that matters, so
    it never raises: an observation that cannot be written is a lost record,
    not a reason to lose the order. The events are *built* here rather than
    passed in so that a builder which refuses to make a dishonest record
    (missing order linkage, a broker instant that was never sent) also
    cannot take the order down with it. The write is idempotent, so a
    retried path re-records nothing.
    """
    try:
        records = emit(logger, build())
        if not records:
            return 0
        return await persist_funnel_events(session, [event.as_dict() for event in records])
    except Exception as exc:  # noqa: BLE001 - observability must not fail a trade path
        try:
            logger.warning("entry_funnel_record_failed", error=str(exc)[:200])
        except Exception:  # noqa: BLE001
            pass
        return 0


async def funnel_report(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    limit: int = 2000,
    symbol: str | None = None,
) -> dict[str, Any]:
    from app.performance.reaggregation import validate_bounds

    start, end = validate_bounds(start, end)
    if not 1 <= limit <= 10000:
        raise ValueError("funnel_limit_must_be_between_1_and_10000")
    query = (
        select(SystemEvent)
        .where(
            SystemEvent.event_type == "entry_funnel",
            SystemEvent.created_at >= start,
            SystemEvent.created_at <= end,
        )
        .order_by(SystemEvent.created_at, SystemEvent.id)
    )
    if symbol:
        query = query.where(SystemEvent.context["symbol"].as_string() == symbol.upper())
    rows = list((await session.execute(query.limit(limit + 1))).scalars())
    truncated = len(rows) > limit
    rows = rows[:limit]
    counts = Counter()
    declared_counts = Counter()
    versions = set()
    execution_ids: set[str] = set()
    acknowledged_orders: set[str] = set()
    aggregate_fallbacks = 0
    upstream_screener_events = [
        row.context for row in rows if row.context.get("stage") == "upstream_screener"
    ]
    upstream_inputs = [
        event
        for event in upstream_screener_events
        if event.get("status") == "INPUT" and event.get("count") is not None
    ]
    upstream_runs = {
        str(event.get("run_ref")) for event in upstream_screener_events if event.get("run_ref")
    }
    upstream_invocations = {
        str(event.get("invocation_id"))
        for event in upstream_screener_events
        if event.get("invocation_id")
    }
    downstream_invocations = {
        str(row.context.get("invocation_id"))
        for row in rows
        if row.context.get("stage") != "upstream_screener" and row.context.get("invocation_id")
    }
    upstream_workflows = {
        str(event.get("workflow_id"))
        for event in upstream_screener_events
        if event.get("workflow_id")
    }
    downstream_workflows = {
        str(row.context.get("workflow_id"))
        for row in rows
        if row.context.get("stage") != "upstream_screener" and row.context.get("workflow_id")
    }
    linked_by_invocation = bool(upstream_invocations & downstream_invocations)
    linked_by_workflow = bool(upstream_workflows & downstream_workflows)
    upstream_linked = linked_by_invocation or linked_by_workflow
    linkage_gaps = []
    linkage_complete = not symbol and not truncated
    if symbol:
        linkage_gaps.append("symbol_filter_may_hide_linked_events")
    elif truncated:
        linkage_gaps.append("bounded_report_may_hide_linked_events")
    else:
        if not linked_by_workflow:
            linkage_gaps.append("upstream_screener_to_entry_pipeline_workflow")
        if not linked_by_invocation:
            linkage_gaps.append("upstream_screener_to_entry_pipeline_invocation")
    for row in rows:
        event = row.context
        key = (
            event.get("stage"),
            event.get("status"),
            event.get("horizon"),
            event.get("symbol") is not None,
            event.get("code_sha"),
            event.get("config_hash"),
            event.get("session_date"),
            event.get("venue"),
            event.get("observed_at_source"),
        )
        counts[key] += 1
        if event.get("count") is not None:
            declared_counts[key] += int(event["count"])
        versions.add((event.get("code_sha"), event.get("config_hash")))
        stage = event.get("stage")
        if (
            stage == STAGE_BROKER_ACK
            and event.get("order_id")
            and event.get("status") != STATUS_UNOBSERVED
        ):
            acknowledged_orders.add(str(event["order_id"]))
        elif stage == STAGE_BROKER_EXECUTION:
            if event.get("execution_id"):
                execution_ids.add(f"{event.get('order_id')}:{event['execution_id']}")
            else:
                # No execution id means no execution-level detail was observed;
                # an order-level aggregate is never counted as a broker execution.
                aggregate_fallbacks += 1
    return {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "event_count": len(rows),
        "truncated": truncated,
        "versions": [{"code_sha": sha, "config_hash": cfg} for sha, cfg in sorted(versions)],
        "groups": [
            {
                "stage": key[0],
                "status": key[1],
                "horizon": key[2],
                "scope": "symbol_events" if key[3] else "stage_events",
                "event_count": count,
                "code_sha": key[4],
                "config_hash": key[5],
                "session_date": key[6],
                "venue": key[7],
                "observed_at_source": key[8],
                "declared_population_sum": declared_counts.get(key),
            }
            for key, count in counts.items()
        ],
        "events": [row.context for row in rows],
        "coverage": "entry_funnel_v1",
        "upstream_screener": {
            "status": (
                "TRUNCATED"
                if truncated
                else "SYMBOL_FILTERED"
                if symbol
                else "OBSERVED"
                if upstream_inputs
                else "UNOBSERVED"
            ),
            "invocation_count": len(upstream_runs),
            "population_count": None
            if symbol or truncated or not upstream_inputs
            else sum(int(event["count"]) for event in upstream_inputs),
            "passed_symbol_events": sum(
                event.get("status") == "PASS" for event in upstream_screener_events
            ),
            "rejected_symbol_events": sum(
                event.get("status") == "DROP" for event in upstream_screener_events
            ),
            "unobserved_symbol_events": sum(
                1
                for event in upstream_screener_events
                if event.get("status") == STATUS_UNOBSERVED and event.get("symbol")
            ),
            "linked_to_entry_pipeline": True
            if upstream_linked
            else False
            if linkage_complete
            else None,
            "linked_by_workflow_id": True
            if linked_by_workflow
            else False
            if linkage_complete
            else None,
            "linked_by_invocation_id": True
            if linked_by_invocation
            else False
            if linkage_complete
            else None,
        },
        "linkage_gaps": linkage_gaps,
        # Derived from the same bounded row set as `groups`; under truncation
        # these are partial counts, not a complete execution census.
        "broker_observations": {
            "acknowledged_orders": len(acknowledged_orders),
            "explicit_broker_executions": len(execution_ids),
            "execution_detail_unobserved_events": aggregate_fallbacks,
        },
        "not_yet_instrumented": [
            *(
                ["upstream_screener_population"]
                if not symbol and not upstream_inputs and not truncated
                else []
            ),
            *([] if acknowledged_orders else ["broker_acknowledgements"]),
            *([] if execution_ids else ["fills"]),
        ],
    }
