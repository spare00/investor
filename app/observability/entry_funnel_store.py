"""Idempotent persistence and bounded summaries of observed entry-funnel events."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SystemEvent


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
        )
        counts[key] += 1
        if event.get("count") is not None:
            declared_counts[key] += int(event["count"])
        versions.add((event.get("code_sha"), event.get("config_hash")))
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
                "declared_population_sum": declared_counts.get(key),
            }
            for key, count in counts.items()
        ],
        "events": [row.context for row in rows],
        "coverage": "observed_pipeline_and_validator_stages",
        "not_yet_instrumented": [
            "upstream_screener_population",
            "broker_acknowledgements",
            "fills",
        ],
    }
