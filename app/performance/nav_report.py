"""Read-only NAV reconciliation from persisted broker evidence.

FX decomposition uses opening exposures. It is an accounting convention, not a
claim that intraperiod trading, cash flows or their FX effects are explained.
Missing statements and conversion rates remain missing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PortfolioSnapshot
from app.performance.accounting_evidence import AccountingDocument
from app.performance.evidence_store import interval_statement
from app.performance.nav_reconciliation import COMPONENTS, ObservedComponent, reconcile_nav_change
from app.performance.reaggregation import validate_bounds
from app.performance.types import CALCULATION_VERSION


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _account(snapshot: PortfolioSnapshot) -> dict[str, Any]:
    payload = snapshot.payload if isinstance(snapshot.payload, dict) else {}
    value = payload.get("account")
    return value if isinstance(value, dict) else {}


def _tag_values(account: dict[str, Any], tag: str) -> dict[str, float] | None:
    # Older cash_by_currency values may be fabricated aggregate fallbacks. Only
    # versioned raw broker tags can establish a currency exposure here.
    if account.get("account_evidence_version") != 1:
        return None
    values: dict[str, float] = {}
    for row in account.get("raw_account_values") or []:
        if not isinstance(row, dict) or row.get("tag") != tag:
            continue
        currency = str(row.get("currency") or "").strip().upper()
        try:
            number = float(row.get("value"))
        except (TypeError, ValueError):
            return None
        if not currency or currency == "BASE" or currency in values or not isfinite(number):
            return None
        values[currency] = number
    return values or None


def snapshot_pair_report(
    opening: PortfolioSnapshot,
    closing: PortfolioSnapshot,
    *,
    reporting_currency: str = "AUD",
    document: AccountingDocument | None = None,
) -> dict[str, Any]:
    start, end = _utc(opening.as_of), _utc(closing.as_of)
    if start >= end:
        raise ValueError("nav_interval_must_increase")
    currency = reporting_currency.upper()
    accounts = [_account(opening), _account(closing)]
    identity = [a.get("account_id_reference") or a.get("account_number") for a in accounts]
    base = [str(a.get("base_currency") or a.get("currency") or "").upper() for a in accounts]
    evidence: dict[str, Any] = {
        "opening_snapshot_id": str(opening.id),
        "closing_snapshot_id": str(closing.id),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "reporting_currency": currency,
        "no_positions_at_endpoints": opening.open_positions == closing.open_positions == 0,
        "cash_fx_method": "opening_currency_cash_times_change_in_broker_exchange_rate",
        "notes": [
            "Endpoint inventory does not establish absence of intraperiod trades.",
            "Categories without complete statement coverage remain unknown.",
            "FX attribution of intraperiod cash movements remains in the residual.",
            "This report never changes broker NAV or subtracts costs again.",
        ],
    }
    if not all(base_currency == currency for base_currency in base):
        return {**evidence, "status": "UNAVAILABLE", "reason": "nav_currency_unverified"}
    if not identity[0] or identity[0] != identity[1]:
        return {**evidence, "status": "UNAVAILABLE", "reason": "account_identity_unverified"}

    balances = _tag_values(accounts[0], "CashBalance")
    rates = [_tag_values(account, "ExchangeRate") or {} for account in accounts]
    fx_rows: list[dict[str, Any]] = []
    fx_total = 0.0
    missing_rates: list[str] = []
    for ccy, balance in (balances or {}).items():
        opening_rate = 1.0 if ccy == currency else rates[0].get(ccy)
        closing_rate = 1.0 if ccy == currency else rates[1].get(ccy)
        valid = (
            opening_rate is not None
            and closing_rate is not None
            and opening_rate > 0
            and closing_rate > 0
        )
        amount = balance * (closing_rate - opening_rate) if valid else None
        if amount is None:
            missing_rates.append(ccy)
        else:
            fx_total += amount
        fx_rows.append(
            {
                "currency": ccy,
                "opening_balance": balance,
                "opening_rate_to_reporting_currency": opening_rate,
                "closing_rate_to_reporting_currency": closing_rate,
                "cash_fx": amount,
            }
        )
    components = [
        ObservedComponent(
            "cash_fx",
            fx_total if balances is not None and not missing_rates else None,
            currency,
            evidence=f"raw_broker_tags:{opening.id}:{closing.id}:opening_exposure",
        )
    ]
    if document is not None:
        verified = (
            document.account_reference == identity[0]
            and document.reporting_currency == currency
            and all(
                account.get("environment") == document.broker_environment for account in accounts
            )
            and document.period_start <= start
            and document.period_end >= end
        )
        if verified:
            for name in COMPONENTS:
                if name == "cash_fx" and name not in document.complete_categories:
                    continue
                events = []
                partial_interval = False
                for event in document.events:
                    if event.kind != name:
                        continue
                    if event.measurement_start is not None:
                        if event.measurement_start < end and event.measurement_end > start:
                            if event.measurement_start == start and event.measurement_end == end:
                                events.append(event)
                            else:
                                partial_interval = True
                    elif start < event.occurred_at <= end:
                        events.append(event)
                complete = (
                    name in document.complete_categories
                    and not partial_interval
                    and all(event.conversion_quality == "ACTUAL" for event in events)
                )
                if name == "cash_fx":
                    components = [component for component in components if component.name != name]
                    evidence["cash_fx_method"] = "broker_statement_component"
                components.append(
                    ObservedComponent(
                        name,
                        sum(event.amount_aud for event in events) if complete else None,
                        currency,
                        evidence=f"statement:{document.checksum()}",
                    )
                )
    reconciliation = reconcile_nav_change(
        opening_nav=opening.equity,
        closing_nav=closing.equity,
        reporting_currency=currency,
        components=components,
    )
    return {
        **evidence,
        **reconciliation,
        "cash_fx_evidence": fx_rows,
        "missing_cash_fx_rates": missing_rates,
        "cash_evidence_available": balances is not None,
    }


async def nav_reconciliation_report(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    limit: int = 500,
    reporting_currency: str = "AUD",
    evidence_checksum: str | None = None,
) -> dict[str, Any]:
    start, end = validate_bounds(start, end)
    if not 2 <= limit <= 5000:
        raise ValueError("nav_report_limit_must_be_between_2_and_5000")
    rows = list(
        (
            await session.execute(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.as_of >= start, PortfolioSnapshot.as_of <= end)
                .order_by(PortfolioSnapshot.as_of, PortfolioSnapshot.id)
                .limit(limit + 1)
            )
        ).scalars()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    document, statement_quality = (None, {"status": "UNAVAILABLE", "reason": "no_intervals"})
    if len(rows) >= 2:
        document, statement_quality = await interval_statement(
            session,
            start=_utc(rows[0].as_of),
            end=_utc(rows[-1].as_of),
            as_of=datetime.now(UTC),
            checksum=evidence_checksum,
        )
    pairs = [
        snapshot_pair_report(a, b, reporting_currency=reporting_currency, document=document)
        for a, b in zip(rows[:-1], rows[1:], strict=True)
        if _utc(a.as_of) < _utc(b.as_of)
    ]
    return {
        "calculation_version": CALCULATION_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "reporting_currency": reporting_currency.upper(),
        "source": "portfolio_snapshots",
        "snapshot_count": len(rows),
        "truncated": truncated,
        "pairs": pairs,
        "statement_evidence": statement_quality,
        "status": "INSUFFICIENT_DATA" if len(rows) < 2 else "EVIDENCE_REPORT",
        "duplicate_timestamp_count": sum(
            _utc(a.as_of) == _utc(b.as_of) for a, b in zip(rows[:-1], rows[1:], strict=True)
        ),
    }
