"""Phase 7 performance metrics API — read-only portfolio analytics."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db_session
from app.models import MetricCalculationRun, Order
from app.observability.sleeve_supply_store import (
    MAX_FUNNEL_EVENTS,
    MAX_OBSERVATION_ROWS,
    MAX_ROSTER_ROWS,
    sleeve_supply_report,
)
from app.performance.service import (
    PerformanceService,
    result_from_run_payload,
    run_payload,
)
from app.providers.registry import list_providers

router = APIRouter(tags=["performance"])


class RecalculateBody(BaseModel):
    period_start: datetime | None = None
    period_end: datetime | None = None
    benchmark: str | None = None
    risk_free_rate: float | None = Field(default=None, allow_inf_nan=False)


class EvaluateDecisionsBody(BaseModel):
    period_start: datetime | None = None
    period_end: datetime | None = None
    limit: int = Field(default=50, ge=1, le=500)


class EvaluateAgentsBody(BaseModel):
    period_start: datetime | None = None
    period_end: datetime | None = None


def _period(
    period_start: datetime | None,
    period_end: datetime | None,
    *,
    days: int = 90,
) -> tuple[datetime, datetime]:
    end = period_end or datetime.now(UTC)
    start = period_start or (end - timedelta(days=days))
    return start, end


def _svc(session: AsyncSession) -> PerformanceService:
    return PerformanceService(session, settings=get_settings())


@router.get("/performance/equity-curve")
async def performance_equity_curve(
    period: str = "3m",
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    try:
        return await _svc(session).equity_chart(period)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/performance/portfolio")
async def performance_portfolio(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    benchmark: str | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    settings = get_settings()
    return await _svc(session).portfolio_summary(
        start, end, benchmark_name=benchmark or settings.primary_benchmark
    )


@router.get("/performance/returns")
async def performance_returns(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    benchmark: str | None = None,
    evidence_checksum: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    settings = get_settings()
    return await _svc(session).returns_summary(
        start,
        end,
        benchmark_name=benchmark or settings.primary_benchmark,
        evidence_checksum=evidence_checksum,
    )


@router.get("/performance/nav-reconciliation")
async def performance_nav_reconciliation(
    period_start: datetime,
    period_end: datetime,
    limit: int = Query(default=500, ge=2, le=5000),
    evidence_checksum: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    from app.performance.nav_report import nav_reconciliation_report

    try:
        return await nav_reconciliation_report(
            session,
            start=period_start,
            end=period_end,
            limit=limit,
            evidence_checksum=evidence_checksum,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/performance/risk")
async def performance_risk(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    benchmark: str | None = None,
    risk_free_rate: float | None = None,
    evidence_checksum: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    settings = get_settings()
    return await _svc(session).risk_summary(
        start,
        end,
        benchmark_name=benchmark or settings.primary_benchmark,
        risk_free_rate=risk_free_rate
        if risk_free_rate is not None
        else settings.risk_free_rate_annual,
        evidence_checksum=evidence_checksum,
    )


@router.get("/performance/drawdowns")
async def performance_drawdowns(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    evidence_checksum: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    return await _svc(session).drawdowns(start, end, evidence_checksum=evidence_checksum)


@router.get("/performance/trades")
async def performance_trades(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    return await _svc(session).trade_metrics(start, end)


@router.get("/performance/entry-funnel")
async def performance_entry_funnel(
    period_start: datetime,
    period_end: datetime,
    symbol: str | None = None,
    limit: int = Query(default=2000, ge=1, le=10000),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    from app.observability.entry_funnel_store import funnel_report

    try:
        return await funnel_report(
            session, start=period_start, end=period_end, symbol=symbol, limit=limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/performance/sleeve-supply")
async def performance_sleeve_supply(
    period_start: datetime,
    period_end: datetime,
    staleness_multiple: float = Query(default=1.0, gt=0, le=100),
    roster_limit: int = Query(default=MAX_ROSTER_ROWS, ge=1, le=MAX_ROSTER_ROWS),
    observation_limit: int = Query(default=MAX_OBSERVATION_ROWS, ge=1, le=MAX_OBSERVATION_ROWS),
    event_limit: int = Query(default=MAX_FUNNEL_EVENTS, ge=1, le=MAX_FUNNEL_EVENTS),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Why each of the four sleeves did or did not have an entry candidate.

    Read-only and replayable: given the same persisted rows and the same
    bounds, the same report comes back. It changes no policy, places no
    order and writes nothing.
    """
    try:
        return await sleeve_supply_report(
            session,
            start=period_start,
            end=period_end,
            staleness_multiple=staleness_multiple,
            settings=get_settings(),
            roster_limit=roster_limit,
            observation_limit=observation_limit,
            event_limit=event_limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/performance/exposure-usage")
async def performance_exposure_usage(
    period_start: datetime,
    period_end: datetime,
    max_observation_age_seconds: int = Query(default=300, ge=1, le=1800),
    limit: int = Query(default=10000, ge=1, le=50000),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    from app.performance.exposure_usage import exposure_usage_report
    from app.performance.reaggregation import validate_bounds

    try:
        start, requested_end = validate_bounds(period_start, period_end)
        result = await exposure_usage_report(
            session,
            start=start,
            end=min(requested_end, datetime.now(UTC)),
            max_age=timedelta(seconds=max_observation_age_seconds),
            limit=limit,
        )
        result["requested_period_end"] = requested_end.isoformat()
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/performance/cash-sleeve-targets")
async def performance_cash_sleeve_targets(
    period_start: datetime,
    period_end: datetime,
    max_observation_age_seconds: int = Query(default=300, ge=1, le=1800),
    persistent_deviation_seconds: int = Query(default=86400, ge=60, le=2592000),
    limit: int = Query(default=10000, ge=1, le=50000),
    funnel_limit: int = Query(default=2000, ge=1, le=10000),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Read-only cash/sleeve deviation against the standing targets.

    Measurement only: no order, size, target or allocation is changed, and no
    alert is emitted — alert candidates are returned for the caller to read.
    """
    from app.performance.reaggregation import validate_bounds
    from app.performance.sleeve_targets import cash_sleeve_targets_report

    try:
        start, requested_end = validate_bounds(period_start, period_end)
        result = await cash_sleeve_targets_report(
            session,
            start=start,
            end=min(requested_end, datetime.now(UTC)),
            max_age=timedelta(seconds=max_observation_age_seconds),
            persistent_deviation=timedelta(seconds=persistent_deviation_seconds),
            limit=limit,
            funnel_limit=funnel_limit,
        )
        result["requested_period_end"] = requested_end.isoformat()
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/performance/comparison-portfolios")
async def performance_comparison_portfolios(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    try:
        return await _svc(session).comparison_portfolios(start, end)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/performance/feedback")
async def performance_feedback(session: AsyncSession = Depends(get_db_session)) -> dict[str, Any]:
    """Strategy scoreboard and execution breaks. Does not change the playbook."""
    return await _svc(session).feedback()


@router.get("/performance/execution")
async def performance_execution(session: AsyncSession = Depends(get_db_session)) -> dict[str, Any]:
    rows = list((await session.execute(select(Order))).scalars().all())

    def _st(order: Order) -> str:
        return str(order.status or "").strip().lower()

    filled = [o for o in rows if _st(o) in {"filled", "partially_filled"}]
    partial = [o for o in rows if _st(o) == "partially_filled"]
    cancelled = [o for o in rows if _st(o) in {"canceled", "cancelled"}]
    rejected = [o for o in rows if _st(o) == "rejected"]
    stats = {
        "total_orders": len(rows),
        "filled": len(filled),
        "partial": len(partial),
        "cancelled": len(cancelled),
        "rejected": len(rejected),
    }
    return _svc(session).execution(stats)


@router.get("/performance/decisions")
async def performance_decisions(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    return await _svc(session).evaluate_decisions_batch(start, end, limit=limit)


@router.get("/performance/agents")
async def performance_agents(
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    start, end = _period(period_start, period_end)
    return await _svc(session).agents(start, end)


@router.get("/performance/calibration")
async def performance_calibration(
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    svc = _svc(session)
    grouped = await svc.calibration_samples_by_horizon()
    samples = list(grouped.pop("_all", []))
    return svc.calibration(
        samples,
        min_sample_size=get_settings().min_calibration_sample_size,
        by_horizon=grouped,
    )


@router.get("/performance/providers")
async def performance_providers(session: AsyncSession = Depends(get_db_session)) -> dict[str, Any]:
    settings = get_settings()
    stats = {
        "providers": list_providers(settings),
        "note": "Reliability counters from Prometheus are not scraped in-process; use fixture health.",
    }
    return _svc(session).providers(stats)


@router.post("/performance/recalculate")
async def performance_recalculate(
    body: RecalculateBody | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    body = body or RecalculateBody()
    start, end = _period(body.period_start, body.period_end)
    settings = get_settings()
    svc = _svc(session)
    # No in-process reuse here: every request builds a fresh PerformanceService,
    # so its cache is always empty. Durable reads go through GET /performance/runs.
    try:
        result = await svc.recalculate(
            start,
            end,
            benchmark_name=body.benchmark or settings.primary_benchmark,
            risk_free_rate=body.risk_free_rate
            if body.risk_free_rate is not None
            else settings.risk_free_rate_annual,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    run_row = MetricCalculationRun(
        id=UUID(result["run_id"]),
        metric_scope="portfolio",
        period_start=start,
        period_end=end,
        started_at=datetime.fromisoformat(result["started_at"]),
        completed_at=datetime.fromisoformat(result["completed_at"]),
        status=result["status"],
        calculation_version=result["calculation_version"],
        records_processed=result.get("records_processed", 0),
        payload=run_payload(result),
    )
    session.add(run_row)
    await session.commit()
    return {"run_id": result["run_id"], "status": "completed", "result": run_row.payload["result"]}


@router.get("/performance/runs/{run_id}")
async def performance_run(
    run_id: UUID,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Durable read of one persisted recalculate result — never recomputes."""
    row = await session.get(MetricCalculationRun, run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="performance_run_not_found")
    payload = row.payload if isinstance(row.payload, dict) else {}
    result = result_from_run_payload(payload)
    response: dict[str, Any] = {
        "run_id": str(row.id),
        "metric_scope": row.metric_scope,
        "period_start": row.period_start.isoformat() if row.period_start else None,
        "period_end": row.period_end.isoformat() if row.period_end else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "status": row.status,
        "calculation_version": row.calculation_version,
        "records_processed": row.records_processed,
        "payload_schema_version": payload.get("schema_version"),
    }
    if result is None:
        # Pre-schema rows only recorded section names; do not dress that up as a result.
        response["result"] = None
        response["result_availability"] = "UNAVAILABLE"
        response["result_unavailable_reason"] = "legacy_metadata_only_payload"
        response["legacy_payload"] = payload
        return response
    response["result"] = result
    response["result_availability"] = "AVAILABLE"
    response["source"] = "metric_calculation_runs"
    return response


@router.post("/performance/evaluate-decisions")
async def performance_evaluate_decisions(
    body: EvaluateDecisionsBody | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    body = body or EvaluateDecisionsBody()
    start, end = _period(body.period_start, body.period_end)
    return await _svc(session).evaluate_decisions_batch(start, end, limit=body.limit, persist=True)


@router.post("/performance/evaluate-agents")
async def performance_evaluate_agents(
    body: EvaluateAgentsBody | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    body = body or EvaluateAgentsBody()
    start, end = _period(body.period_start, body.period_end)
    return await _svc(session).evaluate_agents_batch(start, end, persist=True)
