"""Bounded time-weighted exposure observations; missing time is never idle time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import isclose, isfinite
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PortfolioSnapshot
from app.performance.policy_comparisons import CASH
from app.performance.reaggregation import validate_bounds
from app.performance.snapshot_allocation import snapshot_index_weights


def _utc(at: datetime) -> datetime:
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def exposure_usage(
    snapshots: list[PortfolioSnapshot], *, start: datetime, end: datetime, max_age: timedelta
) -> dict[str, Any]:
    """Integrate last verified inventory only while it is fresh, over [start,end).

    This is sampled inventory exposure, not tick-level reconstructed exposure.
    No extrapolation through a stale gap, future mark, or unverified valuation.
    """
    start, end = validate_bounds(start, end)
    if end <= start or not 0 < max_age.total_seconds() <= 1800:
        raise ValueError("positive_window_and_max_age_up_to_1800_seconds_required")
    groups: dict[datetime, list[PortfolioSnapshot]] = {}
    for snapshot in snapshots:
        at = _utc(snapshot.as_of)
        if start - max_age <= at <= end:
            groups.setdefault(at, []).append(snapshot)
    marks = sorted(groups)
    covered = exposure_seconds = cash_seconds = above_cash_target_seconds = 0.0
    peak = None
    details = []
    identities = set()
    for index, at in enumerate(marks):
        rows = groups[at]
        row = rows[0]
        payload = row.payload if isinstance(row.payload, dict) else {}
        account = payload.get("account")
        account = account if isinstance(account, dict) else {}
        identity = (account.get("account_id_reference"), account.get("environment"))
        reason = None
        try:
            weights, quality = snapshot_index_weights(row)
        except (TypeError, ValueError, KeyError, AttributeError):
            weights, quality = None, {"reason": "invalid_inventory_evidence"}
        if len(rows) != 1:
            reason = "ambiguous_same_time_inventory"
        elif not identity[0] or identity[1] not in {"paper", "live"}:
            reason = "account_environment_unverified"
        elif weights is None:
            reason = quality["reason"]
        if reason is None:
            identities.add(identity)
        next_at = marks[index + 1] if index + 1 < len(marks) else end
        left, right = max(start, at), min(end, next_at, at + max_age)
        duration = max(0.0, (right - left).total_seconds())
        detail = {
            "snapshot_ids": [str(item.id) for item in rows],
            "as_of": at.isoformat(),
            "covered_start": left.isoformat() if duration else None,
            "covered_end": right.isoformat() if duration else None,
            "covered_seconds": duration if reason is None else 0.0,
            "status": "AVAILABLE" if reason is None else "UNAVAILABLE",
            "reason": reason,
        }
        if reason is None:
            cash_pct = weights[CASH] * 100
            gross_pct = sum(value for key, value in weights.items() if key != CASH) * 100
            if not all(isfinite(value) for value in (cash_pct, gross_pct)):
                raise ValueError("nonfinite_verified_inventory")
            detail.update(cash_pct=cash_pct, gross_exposure_pct=gross_pct)
            if start <= at <= end:
                peak = max(peak if peak is not None else gross_pct, gross_pct)
            covered += duration
            exposure_seconds += gross_pct * duration
            cash_seconds += cash_pct * duration
            if cash_pct > 20:
                above_cash_target_seconds += duration
        details.append(detail)
    total = (end - start).total_seconds()
    if isclose(covered, total, rel_tol=0, abs_tol=1e-6):
        covered = total
    # A blended result across accounts or paper/live environments is not a portfolio.
    mixed = len(identities) > 1
    if mixed:
        covered = 0.0
    return {
        "policy_version": "sampled_exposure_v1",
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "status": "UNAVAILABLE"
        if not covered
        else ("AVAILABLE" if covered == total else "PARTIAL"),
        "reason": "mixed_account_or_environment"
        if mixed
        else (None if covered else "no_verified_fresh_inventory"),
        "basis": "left_observation_held_until_next_mark_or_max_age; AUD_reconciled_inventory",
        "max_observation_age_seconds": max_age.total_seconds(),
        "window_seconds": total,
        "covered_seconds": covered,
        "unknown_seconds": total - covered,
        "coverage_ratio": covered / total,
        "time_weighted_gross_exposure_pct_observed": exposure_seconds / covered
        if covered
        else None,
        "time_weighted_cash_pct_observed": cash_seconds / covered if covered else None,
        "above_cash_target_seconds_observed": above_cash_target_seconds if covered else None,
        "cash_target_pct": 20.0,
        "target_policy_source": "analysis_reference_20pct; not_historical_execution_settings",
        "peak_sampled_gross_exposure_pct": peak if not mixed else None,
        "historical_broker_environment": next(iter(identities))[1]
        if len(identities) == 1
        else "UNVERIFIED",
        "new_risk_and_fill_notional": {"status": "NOT_MEASURED"},
        "note": "An end-of-window flat inventory does not imply no intraday deployment. Unknown intervals are excluded, never counted as zero exposure. Peaks are sampled, not continuous maxima.",
        "observations": details,
    }


async def exposure_usage_report(
    session: AsyncSession, *, start: datetime, end: datetime, max_age: timedelta, limit: int = 10000
) -> dict[str, Any]:
    start, end = validate_bounds(start, end)
    if end <= start or not 0 < max_age.total_seconds() <= 1800 or not 1 <= limit <= 50000:
        raise ValueError("invalid_exposure_window_age_or_limit")
    rows = list(
        (
            await session.execute(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.as_of >= start - max_age, PortfolioSnapshot.as_of <= end)
                .order_by(PortfolioSnapshot.as_of)
                .limit(limit + 1)
            )
        ).scalars()
    )
    if len(rows) > limit:
        raise ValueError("exposure_input_limit_exceeded; narrow_the_window")
    return exposure_usage(rows, start=start, end=end, max_age=max_age)
