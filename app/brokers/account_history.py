"""Persist raw currency cash balances without collapsing them into a total."""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite

from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers.models import redact_account_id
from app.models import AccountCurrencyBalanceSnapshot, PortfolioSnapshot


def _as_of(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _number(value: object) -> float | None:
    try:
        parsed = float(str(value).replace(",", ""))
        return parsed if isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def cash_balance_rows(account: dict[str, object]) -> list[dict[str, object]]:
    """Return actual currency rows, or one explicitly marked aggregate fallback."""
    supplied = account.get("cash_balance_rows")
    rows: list[dict[str, object]] = []
    if isinstance(supplied, list):
        for raw in supplied:
            if not isinstance(raw, dict):
                continue
            ccy = str(raw.get("currency") or "").upper()
            value = raw.get("value")
            if ccy and _number(value) is not None:
                rows.append(
                    {
                        "currency": ccy,
                        "value": value,
                        "source_tag": str(raw.get("source_tag") or raw.get("tag") or "CashBalance"),
                        "broker_as_of": raw.get("broker_as_of") or account.get("broker_as_of"),
                        "is_aggregate_fallback": False,
                    }
                )
    if rows:
        return rows

    balances = account.get("cash_by_currency")
    if isinstance(balances, dict):
        for currency, value in balances.items():
            ccy = str(currency or "").upper()
            if ccy and _number(value) is not None:
                rows.append(
                    {
                        "currency": ccy,
                        "value": value,
                        "source_tag": "CashBalance",
                        "broker_as_of": account.get("broker_as_of"),
                        "is_aggregate_fallback": False,
                    }
                )
    if rows:
        return rows

    currency = str(account.get("currency") or account.get("base_currency") or "USD").upper()
    value = account.get("cash")
    if not currency or _number(value) is None:
        return []
    return [
        {
            "currency": currency,
            "value": value,
            "source_tag": "TotalCashValue",
            "broker_as_of": account.get("broker_as_of"),
            "is_aggregate_fallback": True,
        }
    ]


async def persist_account_currency_balances(
    session: AsyncSession,
    *,
    account: dict[str, object],
    snapshot: PortfolioSnapshot,
    collected_at: datetime,
) -> list[AccountCurrencyBalanceSnapshot]:
    """Append raw broker cash evidence for a newly accepted portfolio snapshot."""
    reference = redact_account_id(
        str(account.get("id") or account.get("account_number") or "unknown")
    )
    broker_source = str(account.get("source") or "unknown")
    rows: list[AccountCurrencyBalanceSnapshot] = []
    for raw in cash_balance_rows(account):
        value = raw["value"]
        balance = _number(value)
        if balance is None:
            continue
        row = AccountCurrencyBalanceSnapshot(
            account_id_reference=reference,
            currency=str(raw["currency"]),
            source_tag=str(raw["source_tag"]),
            raw_value=str(value),
            balance=balance,
            is_aggregate_fallback=bool(raw["is_aggregate_fallback"]),
            broker_as_of=_as_of(raw.get("broker_as_of")),
            collected_at=collected_at,
            source_snapshot_id=snapshot.id,
            broker_source=broker_source,
        )
        session.add(row)
        rows.append(row)
    await session.flush()
    return rows
