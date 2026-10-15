"""Exact subperiod TWR requires statement coverage and pre-flow valuations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from math import isfinite

from app.performance.accounting_evidence import AccountingDocument
from app.performance.returns import EquityPoint


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def flow_adjusted_returns(
    curve: Sequence[EquityPoint],
    document: AccountingDocument | None,
) -> tuple[list[tuple[datetime, float]] | None, str]:
    if len(curve) < 2:
        return None, "fewer_than_two_valuations"
    if any(not isfinite(value) or value <= 0 for _, value in curve):
        return None, "nonpositive_or_nonfinite_NAV"
    if any(_utc(a[0]) >= _utc(b[0]) for a, b in zip(curve[:-1], curve[1:], strict=True)):
        return None, "unordered_valuation_intervals"
    if document is None or "external_flow" not in document.complete_categories:
        return None, "external_flow_coverage_missing"
    if document.period_start > _utc(curve[0][0]) or document.period_end < _utc(curve[-1][0]):
        return None, "external_flow_coverage_incomplete"
    flows = sorted(
        (
            event
            for event in document.events
            if event.kind == "external_flow"
            and _utc(curve[0][0]) < event.occurred_at <= _utc(curve[-1][0])
        ),
        key=lambda event: (event.occurred_at, event.event_id),
    )
    if any(event.conversion_quality != "ACTUAL" for event in flows):
        return None, "external_flow_conversion_estimated"
    if any(event.nav_before_flow_aud is None for event in flows):
        return None, "pre_flow_NAV_missing"
    if len({event.occurred_at for event in flows}) != len(flows):
        return None, "simultaneous_flows_need_explicit_aggregation"
    results: list[tuple[datetime, float]] = []
    index = 0
    for (_start, opening), (end, closing) in zip(curve[:-1], curve[1:], strict=True):
        value = opening
        compound = 1.0
        while index < len(flows) and flows[index].occurred_at <= _utc(end):
            flow = flows[index]
            before = flow.nav_before_flow_aud
            assert before is not None
            compound *= before / value
            value = before + flow.amount_aud
            if value <= 0 or not isfinite(value):
                return None, "nonpositive_post_flow_NAV"
            index += 1
        compound *= closing / value
        if not isfinite(compound):
            return None, "nonfinite_adjusted_return"
        results.append((end, compound - 1.0))
    return results, "exact_subperiod_TWR"
