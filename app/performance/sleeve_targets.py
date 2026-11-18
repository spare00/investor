"""Cash and sleeve target deviation. Read-only measurement, no allocation policy.

The standing policy in ``app/universe/allocation`` is the only source of the
targets reported here: cash aims at 20% and may be spent down to a 10% floor,
and each of the four horizon books aims at 20% with a 5pp band. This module
measures what the broker actually held against those numbers. It never sizes,
selects, rebalances, or emits an order, and it never writes a row.

Three rules keep the output evidence rather than a story:

1. A holding is counted in a sleeve only when the horizon was frozen while the
   position was live (``frozen_horizon``). Today's watchlist is re-ranked
   continuously, so reading it would relabel last month's book. Anything that
   cannot be attributed that way is reported as unattributed capital, which
   makes every other sleeve weight an explicit lower bound.
2. Time with no fresh reconciled inventory is unknown, never "on target". A
   deviation duration is therefore the covered, contiguous time the deviation
   was actually observed, and a streak interrupted by an unknown interval
   stops there rather than being bridged.
3. Causes are not inferred. A shortfall carries structural facts read off the
   same mark (no attributed inventory, cash already at the floor, incomplete
   attribution) plus the entry-funnel drop reasons observed for that book in
   the window, labelled as association and not proven cause.

Allowed exceptions and alert candidates are described in
``docs/cash_sleeve_targets.md``. Alert candidates are returned, never emitted:
this endpoint has no side effects of any kind.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from math import isclose, isfinite
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CIODecisionRecord, PortfolioSnapshot, PositionLifecycle, SystemEvent
from app.performance.entry_provenance import frozen_horizon
from app.performance.reaggregation import validate_bounds
from app.performance.snapshot_allocation import snapshot_inventory
from app.universe.allocation import (
    CASH_HARD_PCT,
    CASH_TARGET_PCT,
    SLEEVE_BAND_PCT,
    SLEEVE_TARGET_PCT,
    sleeve_ceiling,
    sleeve_target,
)

POLICY_VERSION = "cash_sleeve_targets_v1"
SLEEVES: tuple[str, ...] = ("scalp", "day", "short", "medium")
DEFAULT_PERSISTENT_DEVIATION = timedelta(days=1)

#: Documented in docs/cash_sleeve_targets.md. Returned, never emitted.
ALERT_CASH_BELOW_FLOOR = "cash_below_floor"
ALERT_SLEEVE_ABOVE_CEILING = "sleeve_above_band_ceiling"
ALERT_SLEEVE_PERSISTENT_SHORTFALL = "sleeve_below_target_persistently"
ALERT_CASH_PERSISTENT_SURPLUS = "cash_above_target_persistently"

EXCEPTION_WITHIN_BAND = "sleeve_over_target_within_band"
EXCEPTION_FLOOR_LIMITS_FUNDING = "shortfall_not_fundable_without_breaching_cash_floor"
EXCEPTION_NO_OBSERVED_CANDIDATE = "cash_above_target_with_no_observed_entry_candidate"


def _utc(at: datetime) -> datetime:
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def _book(value: Any) -> str | None:
    key = str(value or "").strip().lower()
    return key if key in SLEEVES else None


def targets() -> dict[str, Any]:
    """The standing policy numbers this report measures against."""
    return {
        "source": "app.universe.allocation; standing policy read, not modified",
        "cash_target_pct": CASH_TARGET_PCT,
        "cash_floor_pct": CASH_HARD_PCT,
        "sleeve_target_pct": dict(SLEEVE_TARGET_PCT),
        "sleeve_band_pct": SLEEVE_BAND_PCT,
        "sleeve_ceiling_pct": {name: sleeve_ceiling(name) for name in SLEEVES},
    }


def attribute_positions(
    positions: Sequence[Any], lifecycles: Sequence[Any], at: datetime
) -> tuple[dict[str, float], list[dict[str, Any]]]:
    """Split AUD holdings into frozen-horizon sleeves and unattributed capital.

    Only a lifecycle that was open at ``at`` can label a holding, and only
    with the horizon frozen at entry. A symbol with two open lifecycles is
    ambiguous rather than arbitrarily assigned to the first.
    """
    by_sleeve = dict.fromkeys(SLEEVES, 0.0)
    unattributed: list[dict[str, Any]] = []
    for item in positions:
        symbol, venue = item.symbol, item.venue
        reason = None
        book = None
        if not symbol:
            reason = "position_symbol_missing"
        else:
            matches = [
                lc
                for lc in lifecycles
                if str(getattr(lc, "symbol", "") or "").upper() == symbol
                and _open_at(lc, at)
                and _venue_matches(lc, venue)
            ]
            if not matches:
                reason = "no_open_position_lifecycle_at_mark"
            elif len(matches) > 1:
                reason = "ambiguous_open_lifecycles_for_symbol"
            else:
                book = _book(frozen_horizon(matches[0]))
                if book is None:
                    reason = "horizon_not_frozen_at_entry"
        if book is None:
            unattributed.append(
                {
                    "symbol": symbol or None,
                    "venue": venue,
                    "market_value_aud": item.market_value_aud,
                    "reason": reason,
                }
            )
            continue
        by_sleeve[book] += item.market_value_aud
    return by_sleeve, unattributed


def _open_at(lifecycle: Any, at: datetime) -> bool:
    opened = getattr(lifecycle, "opened_at", None)
    if opened is None:
        return False
    if _utc(opened) > at:
        return False
    closed = getattr(lifecycle, "closed_at", None)
    return closed is None or _utc(closed) >= at


def _venue_matches(lifecycle: Any, venue: str) -> bool:
    known = str(getattr(lifecycle, "venue", "") or "").upper()
    return not known or not venue or known == venue.upper()


def _observation(row: PortfolioSnapshot, lifecycles: Sequence[Any]) -> dict[str, Any]:
    """Cash and sleeve state at one reconciled mark, or the reason there is none."""
    inventory, quality = snapshot_inventory(row)
    if inventory is None:
        return {"status": "UNAVAILABLE", "reason": quality["reason"]}
    nav = inventory["equity_aud"]
    cash = inventory["cash_aud"]
    by_sleeve, unattributed = attribute_positions(
        inventory["positions"], lifecycles, _utc(row.as_of)
    )
    cash_pct = cash / nav * 100
    unattributed_aud = sum(item["market_value_aud"] for item in unattributed)
    if not all(isfinite(value) for value in (nav, cash, cash_pct, unattributed_aud)):
        return {"status": "UNAVAILABLE", "reason": "nonfinite_reconciled_inventory"}
    sleeves = {}
    for name in SLEEVES:
        amount = by_sleeve[name]
        target_pct = sleeve_target(name)
        target_amount = target_pct / 100 * nav
        sleeves[name] = {
            "current_amount_aud": amount,
            "current_weight_pct": amount / nav * 100,
            "target_pct": target_pct,
            "ceiling_pct": sleeve_ceiling(name),
            "target_amount_aud": target_amount,
            "deviation_pct_points": amount / nav * 100 - target_pct,
            "deviation_amount_aud": amount - target_amount,
            "uninvested_amount_aud": max(0.0, target_amount - amount),
        }
    shortfall = sum(item["uninvested_amount_aud"] for item in sleeves.values())
    deployable = max(0.0, (cash_pct - CASH_HARD_PCT) / 100 * nav)
    return {
        "status": "AVAILABLE",
        "reason": None,
        "nav_aud": nav,
        "cash": {
            "amount_aud": cash,
            "weight_pct": cash_pct,
            "target_pct": CASH_TARGET_PCT,
            "floor_pct": CASH_HARD_PCT,
            "target_amount_aud": CASH_TARGET_PCT / 100 * nav,
            "deviation_pct_points": cash_pct - CASH_TARGET_PCT,
            "deviation_amount_aud": cash - CASH_TARGET_PCT / 100 * nav,
            "above_target_amount_aud": max(0.0, (cash_pct - CASH_TARGET_PCT) / 100 * nav),
            "below_floor_amount_aud": max(0.0, (CASH_HARD_PCT - cash_pct) / 100 * nav),
            "deployable_above_floor_aud": deployable,
        },
        "sleeves": sleeves,
        "attribution": {
            "attributed_amount_aud": sum(by_sleeve.values()),
            "unattributed_amount_aud": unattributed_aud,
            "unattributed_pct": unattributed_aud / nav * 100,
            "complete": not unattributed,
            "holdings": unattributed,
            "basis": "frozen entry horizon of the lifecycle open at the mark",
        },
        "uninvested": {
            "sleeve_shortfall_total_aud": shortfall,
            "deployable_cash_above_floor_aud": deployable,
            "fundable_within_floor_aud": min(shortfall, deployable),
            "not_fundable_without_breaching_floor_aud": max(0.0, shortfall - deployable),
        },
        "rounding_residual_aud": inventory["rounding_residual_aud"],
    }


class _Streak:
    """Contiguous observed seconds a condition has held, ending at the last mark."""

    def __init__(self) -> None:
        self.seconds = 0.0
        self.start: datetime | None = None
        self.truncated_at_window_start = False

    def observe(
        self, *, active: bool, left: datetime, right: datetime, at_window_start: bool
    ) -> None:
        if not active:
            self.seconds = 0.0
            self.start = None
            self.truncated_at_window_start = False
            return
        if self.start is None:
            self.start = left
            self.truncated_at_window_start = at_window_start
        self.seconds += (right - left).total_seconds()

    def report(self, as_of: datetime | None) -> dict[str, Any]:
        return {
            "seconds": self.seconds,
            "since": self.start.isoformat() if self.start else None,
            "as_of": as_of.isoformat() if as_of and self.seconds else None,
            "truncated_at_window_start": self.truncated_at_window_start,
        }

    def broken_by_unknown(self) -> None:
        self.seconds = 0.0
        self.start = None
        self.truncated_at_window_start = False


def cash_sleeve_targets(
    snapshots: Sequence[PortfolioSnapshot],
    lifecycles: Sequence[Any] = (),
    *,
    start: datetime,
    end: datetime,
    max_age: timedelta,
    persistent_deviation: timedelta = DEFAULT_PERSISTENT_DEVIATION,
    funnel_reasons: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure cash and sleeve deviation over ``[start, end)``.

    Each reconciled mark is held until the next mark or ``max_age``, whichever
    comes first; the remainder is unknown time and is excluded from both the
    time-weighted weights and every deviation duration.
    """
    start, end = validate_bounds(start, end)
    if end <= start or not 0 < max_age.total_seconds() <= 1800:
        raise ValueError("positive_window_and_max_age_up_to_1800_seconds_required")
    if persistent_deviation.total_seconds() <= 0:
        raise ValueError("persistent_deviation_must_be_positive")

    groups: dict[datetime, list[PortfolioSnapshot]] = {}
    for snapshot in snapshots:
        at = _utc(snapshot.as_of)
        if start - max_age <= at <= end:
            groups.setdefault(at, []).append(snapshot)
    marks = sorted(groups)

    covered = 0.0
    cash_weight_seconds = cash_above_target_seconds = cash_below_floor_seconds = 0.0
    sleeve_weight_seconds = dict.fromkeys(SLEEVES, 0.0)
    sleeve_below_target_seconds = dict.fromkeys(SLEEVES, 0.0)
    sleeve_above_ceiling_seconds = dict.fromkeys(SLEEVES, 0.0)
    incomplete_attribution_seconds = 0.0
    cash_floor_streak, cash_surplus_streak = _Streak(), _Streak()
    sleeve_streaks = {name: _Streak() for name in SLEEVES}
    alert_spans: dict[tuple[str, str], dict[str, Any]] = {}
    identities: set[tuple[Any, Any]] = set()
    details: list[dict[str, Any]] = []
    latest: dict[str, Any] | None = None
    previous_right: datetime | None = None
    covered_end: datetime | None = None

    for index, at in enumerate(marks):
        rows = groups[at]
        row = rows[0]
        payload = row.payload if isinstance(row.payload, dict) else {}
        account = payload.get("account")
        account = account if isinstance(account, dict) else {}
        identity = (account.get("account_id_reference"), account.get("environment"))
        observed = _observation(row, lifecycles)
        reason = None
        if len(rows) != 1:
            reason = "ambiguous_same_time_inventory"
        elif not identity[0] or identity[1] not in {"paper", "live"}:
            reason = "account_environment_unverified"
        elif observed["status"] != "AVAILABLE":
            reason = observed["reason"]
        if reason is None:
            identities.add(identity)
        next_at = marks[index + 1] if index + 1 < len(marks) else end
        left, right = max(start, at), min(end, next_at, at + max_age)
        duration = max(0.0, (right - left).total_seconds())
        detail: dict[str, Any] = {
            "snapshot_ids": [str(item.id) for item in rows],
            "as_of": at.isoformat(),
            "covered_start": left.isoformat() if duration else None,
            "covered_end": right.isoformat() if duration else None,
            "covered_seconds": duration if reason is None else 0.0,
            "status": "AVAILABLE" if reason is None else "UNAVAILABLE",
            "reason": reason,
        }
        if reason is not None:
            if duration:
                # The mark occupies window time that stays unknown, so no
                # deviation streak may be carried across it.
                previous_right = None
                for streak in (cash_floor_streak, cash_surplus_streak, *sleeve_streaks.values()):
                    streak.broken_by_unknown()
            details.append(detail)
            continue

        contiguous = previous_right is not None and left <= previous_right
        if not contiguous:
            for streak in (cash_floor_streak, cash_surplus_streak, *sleeve_streaks.values()):
                streak.broken_by_unknown()
        at_window_start = left <= start

        cash_pct = observed["cash"]["weight_pct"]
        covered += duration
        cash_weight_seconds += cash_pct * duration
        below_floor = cash_pct < CASH_HARD_PCT
        above_target = cash_pct > CASH_TARGET_PCT
        cash_below_floor_seconds += duration if below_floor else 0.0
        cash_above_target_seconds += duration if above_target else 0.0
        cash_floor_streak.observe(
            active=below_floor, left=left, right=right, at_window_start=at_window_start
        )
        cash_surplus_streak.observe(
            active=above_target, left=left, right=right, at_window_start=at_window_start
        )
        _span(alert_spans, ALERT_CASH_BELOW_FLOOR, "cash", below_floor, left, right, cash_pct)
        if not observed["attribution"]["complete"]:
            incomplete_attribution_seconds += duration
        for name in SLEEVES:
            weight = observed["sleeves"][name]["current_weight_pct"]
            sleeve_weight_seconds[name] += weight * duration
            under = weight < sleeve_target(name)
            over = weight > sleeve_ceiling(name)
            sleeve_below_target_seconds[name] += duration if under else 0.0
            sleeve_above_ceiling_seconds[name] += duration if over else 0.0
            sleeve_streaks[name].observe(
                active=under, left=left, right=right, at_window_start=at_window_start
            )
            _span(alert_spans, ALERT_SLEEVE_ABOVE_CEILING, name, over, left, right, weight)
        previous_right = right
        covered_end = right if duration else covered_end
        latest = {**observed, "as_of": at.isoformat(), "snapshot_id": str(row.id)}
        detail.update(
            cash_pct=cash_pct,
            nav_aud=observed["nav_aud"],
            sleeve_weights_pct={
                name: observed["sleeves"][name]["current_weight_pct"] for name in SLEEVES
            },
            unattributed_pct=observed["attribution"]["unattributed_pct"],
        )
        details.append(detail)

    total = (end - start).total_seconds()
    if isclose(covered, total, rel_tol=0, abs_tol=1e-6):
        covered = total
    # A blend across accounts or across paper and live is not a portfolio.
    mixed = len(identities) > 1
    if mixed:
        covered = 0.0
    if not covered:
        # Without covered time there is no measurement to report a state from.
        latest = None

    report: dict[str, Any] = {
        "policy_version": POLICY_VERSION,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "status": "UNAVAILABLE"
        if not covered
        else ("AVAILABLE" if covered == total else "PARTIAL"),
        "reason": "mixed_account_or_environment"
        if mixed
        else (None if covered else "no_verified_fresh_inventory"),
        "basis": "left_observation_held_until_next_mark_or_max_age; AUD_reconciled_inventory; "
        "sleeve membership from the horizon frozen at entry",
        "targets": targets(),
        "max_observation_age_seconds": max_age.total_seconds(),
        "persistent_deviation_seconds": persistent_deviation.total_seconds(),
        "window_seconds": total,
        "covered_seconds": covered,
        "unknown_seconds": total - covered,
        "coverage_ratio": covered / total,
        "attribution_incomplete_seconds_observed": incomplete_attribution_seconds
        if covered
        else None,
        "historical_broker_environment": next(iter(identities))[1]
        if len(identities) == 1
        else "UNVERIFIED",
        "latest_observation": latest,
        "cash": {
            "time_weighted_weight_pct_observed": cash_weight_seconds / covered if covered else None,
            "target_pct": CASH_TARGET_PCT,
            "floor_pct": CASH_HARD_PCT,
            "above_target_seconds_observed": cash_above_target_seconds if covered else None,
            "below_floor_seconds_observed": cash_below_floor_seconds if covered else None,
            "current_above_target": cash_surplus_streak.report(covered_end) if covered else None,
            "current_below_floor": cash_floor_streak.report(covered_end) if covered else None,
            "latest": latest["cash"] if latest else None,
        },
        "sleeves": {
            name: {
                "time_weighted_weight_pct_observed": sleeve_weight_seconds[name] / covered
                if covered
                else None,
                "target_pct": sleeve_target(name),
                "ceiling_pct": sleeve_ceiling(name),
                "below_target_seconds_observed": sleeve_below_target_seconds[name]
                if covered
                else None,
                "above_ceiling_seconds_observed": sleeve_above_ceiling_seconds[name]
                if covered
                else None,
                "current_below_target": sleeve_streaks[name].report(covered_end)
                if covered
                else None,
                "latest": latest["sleeves"][name] if latest else None,
                "reasons": _shortfall_reasons(name, latest, sleeve_streaks[name], funnel_reasons),
            }
            for name in SLEEVES
        },
        "observations": details,
        "note": "Unknown intervals are excluded, never counted as on-target time. Sleeve "
        "weights are lower bounds while any holding is unattributed. Reasons are observed "
        "associations, not proven causes. Nothing here changes an order, a size or a target.",
    }
    report["entry_funnel_reasons"] = funnel_reasons or {
        "status": "NOT_SUPPLIED",
        "note": "call the report helper to attach observed funnel drop reasons",
    }
    report["exceptions"] = _exceptions(latest, funnel_reasons)
    report["alerts"] = _alerts(
        report, alert_spans, persistent_deviation=persistent_deviation, covered_end=covered_end
    )
    return report


def _span(
    spans: dict[tuple[str, str], dict[str, Any]],
    code: str,
    subject: str,
    active: bool,
    left: datetime,
    right: datetime,
    observed: float,
) -> None:
    if not active:
        return
    key = (code, subject)
    span = spans.setdefault(
        key,
        {
            "first_observed_at": left.isoformat(),
            "last_observed_at": right.isoformat(),
            "observed_seconds": 0.0,
            "worst_observed_pct": observed,
        },
    )
    span["last_observed_at"] = right.isoformat()
    span["observed_seconds"] += (right - left).total_seconds()
    if code == ALERT_CASH_BELOW_FLOOR:
        span["worst_observed_pct"] = min(span["worst_observed_pct"], observed)
    else:
        span["worst_observed_pct"] = max(span["worst_observed_pct"], observed)


def _shortfall_reasons(
    name: str,
    latest: dict[str, Any] | None,
    streak: _Streak,
    funnel_reasons: dict[str, Any] | None,
) -> dict[str, Any]:
    """Facts read off the latest mark plus observed funnel drops for this book."""
    structural: list[str] = []
    if latest is None:
        structural.append("no_verified_fresh_inventory")
    else:
        sleeve = latest["sleeves"][name]
        if sleeve["uninvested_amount_aud"] <= 0:
            structural.append("no_shortfall_at_latest_mark")
        if sleeve["current_amount_aud"] <= 0:
            structural.append("no_attributed_inventory_in_this_book")
        if not latest["attribution"]["complete"]:
            structural.append("attribution_incomplete_weight_is_a_lower_bound")
        if latest["cash"]["weight_pct"] <= CASH_HARD_PCT:
            structural.append("cash_at_or_below_floor_cannot_fund_more")
        elif sleeve["uninvested_amount_aud"] > latest["cash"]["deployable_above_floor_aud"]:
            structural.append("shortfall_exceeds_cash_deployable_above_floor")
    observed = (funnel_reasons or {}).get("by_horizon", {}).get(name)
    return {
        "structural": structural,
        "observed_below_target_seconds": None if latest is None else streak.seconds,
        "observed_entry_funnel": observed
        or {
            "status": "NO_OBSERVED_FUNNEL_EVENTS",
            "note": "no entry-funnel event recorded for this book in the window",
        },
        "basis": "structural facts from the latest reconciled mark; funnel reasons are "
        "observed associations for this book in the window, not a proven cause",
    }


def _exceptions(
    latest: dict[str, Any] | None, funnel_reasons: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Deviations the standing policy explicitly permits. Not alerts."""
    out: list[dict[str, Any]] = []
    if latest is None:
        return out
    for name in SLEEVES:
        sleeve = latest["sleeves"][name]
        if sleeve["target_pct"] < sleeve["current_weight_pct"] <= sleeve["ceiling_pct"]:
            out.append(
                {
                    "code": EXCEPTION_WITHIN_BAND,
                    "subject": name,
                    "allowed": True,
                    "observed_pct": sleeve["current_weight_pct"],
                    "limit_pct": sleeve["ceiling_pct"],
                    "basis": "a book may sit up to SLEEVE_BAND_PCT over its aim",
                }
            )
    uninvested = latest["uninvested"]
    if uninvested["not_fundable_without_breaching_floor_aud"] > 0:
        out.append(
            {
                "code": EXCEPTION_FLOOR_LIMITS_FUNDING,
                "subject": "cash",
                "allowed": True,
                "amount_aud": uninvested["not_fundable_without_breaching_floor_aud"],
                "basis": "the 10% floor is hard; the rest of the shortfall cannot be funded",
            }
        )
    surplus = latest["cash"]["above_target_amount_aud"]
    passes = ((funnel_reasons or {}).get("totals") or {}).get("pass_events")
    if surplus > 0 and passes == 0:
        out.append(
            {
                "code": EXCEPTION_NO_OBSERVED_CANDIDATE,
                "subject": "cash",
                "allowed": None,
                "assessment": "UNVERIFIED",
                "amount_aud": surplus,
                "basis": "No observed pass is not proof of valid waiting: missing data, "
                "execution failures and incomplete instrumentation can also prevent entry.",
            }
        )
    return out


def _alerts(
    report: dict[str, Any],
    spans: dict[tuple[str, str], dict[str, Any]],
    *,
    persistent_deviation: timedelta,
    covered_end: datetime | None,
) -> dict[str, Any]:
    """Alert candidates with their observed duration. Nothing is emitted here."""
    threshold = persistent_deviation.total_seconds()
    candidates: list[dict[str, Any]] = []
    for (code, subject), span in sorted(spans.items()):
        candidates.append(
            {
                "code": code,
                "subject": subject,
                "severity": "critical" if code == ALERT_CASH_BELOW_FLOOR else "warning",
                **span,
            }
        )
    if report["status"] != "UNAVAILABLE":
        cash_streak = report["cash"]["current_above_target"]
        if cash_streak and cash_streak["seconds"] >= threshold:
            candidates.append(
                {
                    "code": ALERT_CASH_PERSISTENT_SURPLUS,
                    "subject": "cash",
                    "severity": "warning",
                    "observed_seconds": cash_streak["seconds"],
                    "first_observed_at": cash_streak["since"],
                    "last_observed_at": cash_streak["as_of"],
                    "threshold_seconds": threshold,
                }
            )
        for name in SLEEVES:
            streak = report["sleeves"][name]["current_below_target"]
            if streak and streak["seconds"] >= threshold:
                candidates.append(
                    {
                        "code": ALERT_SLEEVE_PERSISTENT_SHORTFALL,
                        "subject": name,
                        "severity": "warning",
                        "observed_seconds": streak["seconds"],
                        "first_observed_at": streak["since"],
                        "last_observed_at": streak["as_of"],
                        "threshold_seconds": threshold,
                    }
                )
    return {
        "delivery": "NOT_EMITTED_READ_ONLY",
        "evaluated_through": covered_end.isoformat() if covered_end else None,
        "coverage_ratio": report["coverage_ratio"],
        "candidates": candidates,
        "note": "Candidates describe observed covered time only; an unobserved breach "
        "cannot appear here, so an empty list is not proof that none occurred.",
    }


async def entry_funnel_reasons(
    session: AsyncSession, *, start: datetime, end: datetime, limit: int = 2000
) -> dict[str, Any]:
    """Observed entry-funnel drop reasons per book inside the window."""
    start, end = validate_bounds(start, end)
    if not 1 <= limit <= 10000:
        raise ValueError("funnel_limit_must_be_between_1_and_10000")
    rows = list(
        (
            await session.execute(
                select(SystemEvent)
                .where(
                    SystemEvent.event_type == "entry_funnel",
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
    drops: dict[str, Counter] = {}
    passes: Counter = Counter()
    unlabelled = 0
    all_drops: Counter = Counter()
    for row in rows:
        event = row.context if isinstance(row.context, dict) else {}
        if event.get("status") in {"DROP", "UNOBSERVED"}:
            all_drops[
                (
                    event.get("venue") or "unknown",
                    event.get("horizon") or "unassigned",
                    event.get("stage") or "unknown",
                    event.get("status"),
                    event.get("reason") or "unknown",
                )
            ] += 1
        book = _book(event.get("horizon"))
        if book is None:
            unlabelled += 1
            continue
        status = event.get("status")
        if status == "DROP":
            drops.setdefault(book, Counter())[f"{event.get('stage')}:{event.get('reason')}"] += 1
        elif status == "PASS":
            passes[book] += 1
    by_horizon = {
        name: {
            "status": "OBSERVED",
            "pass_events": passes.get(name, 0),
            "drop_reasons": [
                {"stage_and_reason": key, "event_count": count}
                for key, count in sorted(
                    drops.get(name, Counter()).items(), key=lambda kv: (-kv[1], kv[0])
                )
            ],
        }
        for name in SLEEVES
        if name in drops or name in passes
    }
    return {
        "status": "OBSERVED",
        "event_count": len(rows),
        "truncated": truncated,
        "events_without_book_label": unlabelled,
        "observed_blocks": [
            {
                "venue": key[0],
                "horizon": key[1],
                "stage": key[2],
                "status": key[3],
                "reason": key[4],
                "event_count": count,
            }
            for key, count in sorted(all_drops.items(), key=lambda item: (-item[1], item[0]))
        ],
        "totals": {
            "pass_events": sum(passes.values()),
            "drop_events": sum(sum(counter.values()) for counter in drops.values()),
        },
        "by_horizon": by_horizon,
        "basis": "SystemEvent.event_type=entry_funnel inside the window; a truncated scan "
        "is a partial count and an absent reason is not evidence of absence",
    }


async def cash_sleeve_targets_report(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    max_age: timedelta,
    persistent_deviation: timedelta = DEFAULT_PERSISTENT_DEVIATION,
    limit: int = 10000,
    funnel_limit: int = 2000,
) -> dict[str, Any]:
    start, end = validate_bounds(start, end)
    if end <= start or not 0 < max_age.total_seconds() <= 1800 or not 1 <= limit <= 50000:
        raise ValueError("invalid_sleeve_window_age_or_limit")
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
        raise ValueError("sleeve_input_limit_exceeded; narrow_the_window")
    lifecycles = list(
        (
            await session.execute(
                select(PositionLifecycle)
                .where(
                    PositionLifecycle.opened_at.is_not(None),
                    PositionLifecycle.opened_at <= end,
                )
                .order_by(PositionLifecycle.opened_at)
                .limit(limit + 1)
            )
        ).scalars()
    )
    if len(lifecycles) > limit:
        raise ValueError("sleeve_lifecycle_limit_exceeded; narrow_the_window")
    lifecycles = [
        lc for lc in lifecycles if lc.closed_at is None or _utc(lc.closed_at) >= start - max_age
    ]
    report = cash_sleeve_targets(
        rows,
        lifecycles,
        start=start,
        end=end,
        max_age=max_age,
        persistent_deviation=persistent_deviation,
        funnel_reasons=await entry_funnel_reasons(
            session, start=start, end=end, limit=funnel_limit
        ),
    )

    decisions = list(
        (
            await session.execute(
                select(CIODecisionRecord)
                .where(
                    CIODecisionRecord.decision_timestamp >= start,
                    CIODecisionRecord.decision_timestamp <= end,
                )
                .order_by(CIODecisionRecord.decision_timestamp.desc())
                .limit(100)
            )
        ).scalars()
    )
    latest_by_venue = {}
    for decision in decisions:
        payload = decision.payload or {}
        venue = (
            payload.get("venue")
            or ((payload.get("trace") or {}).get("book") or {}).get("venue")
            or "unknown"
        )
        if venue not in latest_by_venue:
            latest_by_venue[venue] = {
                "venue": venue,
                "as_of": decision.decision_timestamp.isoformat(),
                "action": decision.portfolio_action,
                "reason": decision.reason_not_to_trade,
                "basis": "CIO explanation, not independently verified",
                "decision_id": str(decision.id),
            }
    report["latest_decisions"] = list(latest_by_venue.values())
    report["reported_cash"] = (
        {
            "as_of": rows[-1].as_of.isoformat(),
            "cash_pct": rows[-1].cash_pct,
            "target_pct": CASH_TARGET_PCT,
            "floor_pct": CASH_HARD_PCT,
            "basis": "broker reported; allocation reconciliation is separate",
        }
        if rows
        else None
    )
    return report
