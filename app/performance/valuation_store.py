"""Persistence helpers for the canonical portfolio valuation series.

Broker snapshots are still retained as raw evidence, but performance reporting
must not silently switch between that raw table and the old daily rollup.  This
module mirrors each accepted broker snapshot into ``portfolio_valuations`` in
the same database transaction.  It deliberately does not invent an allocation
for daily P&L components which the broker did not provide.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PortfolioSnapshot, PortfolioValuationRecord
from app.performance.types import CALCULATION_VERSION
from app.performance.valuation import build_portfolio_valuation, positions_from_snapshot_payload

CANONICAL_VALUATION_KIND = "BROKER_MARK_TO_MARKET"
CANONICAL_PORTFOLIO_ID = "default"


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


async def persist_broker_snapshot_valuation(
    session: AsyncSession,
    snapshot: PortfolioSnapshot,
) -> PortfolioValuationRecord:
    """Upsert the canonical valuation corresponding to one raw broker snapshot.

    ``PortfolioSnapshot`` remains the raw broker payload/audit source.  The
    canonical row carries the broker equity exactly, because positions can be
    in multiple currencies and a local sum is not a safe replacement for the
    broker's base-currency net liquidation value.
    """
    payload: dict[str, Any] = snapshot.payload if isinstance(snapshot.payload, dict) else {}
    valuation = build_portfolio_valuation(
        portfolio_id=CANONICAL_PORTFOLIO_ID,
        as_of=snapshot.as_of,
        valuation_kind=CANONICAL_VALUATION_KIND,
        cash=_number(snapshot.cash),
        positions=positions_from_snapshot_payload(payload),
        source_snapshot_ids=[str(snapshot.id)],
    )
    account: dict[str, Any] = {}
    raw_account = payload.get("account")
    if isinstance(raw_account, dict):
        account = raw_account
    equity = _number(snapshot.equity)
    buying_power = _number(account.get("buying_power"), equity)
    values = {
        "cash": _number(snapshot.cash),
        "long_market_value": _number(valuation["long_market_value"]),
        "short_market_value": _number(valuation["short_market_value"]),
        "gross_exposure": _number(valuation["gross_exposure"]),
        "net_exposure": _number(valuation["net_exposure"]),
        "portfolio_value": equity,
        "equity": equity,
        "buying_power": buying_power,
        # The broker snapshot's daily P&L is not necessarily realized P&L.
        # Keep components at zero until the P0 reconciliation writes them.
        "realized_pl_day": 0.0,
        "unrealized_pl": 0.0,
        "fees_day": 0.0,
        "estimated_slippage_day": 0.0,
        "net_liquidation_value": equity,
        "benchmark_values": {},
        "source_snapshot_ids": [str(snapshot.id)],
        "data_quality": "BROKER_EQUITY_UNATTRIBUTED",
        "calculation_version": CALCULATION_VERSION,
    }
    existing = (
        await session.execute(
            select(PortfolioValuationRecord).where(
                PortfolioValuationRecord.portfolio_id == CANONICAL_PORTFOLIO_ID,
                PortfolioValuationRecord.as_of == snapshot.as_of,
                PortfolioValuationRecord.valuation_kind == CANONICAL_VALUATION_KIND,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        existing = PortfolioValuationRecord(
            portfolio_id=CANONICAL_PORTFOLIO_ID,
            as_of=snapshot.as_of,
            valuation_kind=CANONICAL_VALUATION_KIND,
            **values,
        )
        session.add(existing)
    else:
        for key, value in values.items():
            setattr(existing, key, value)
    await session.flush()
    return existing


def snapshot_id_from_valuation(row: PortfolioValuationRecord) -> UUID | None:
    """Return the single source snapshot id, if this row has one."""
    ids = row.source_snapshot_ids if isinstance(row.source_snapshot_ids, list) else []
    if len(ids) != 1:
        return None
    try:
        return UUID(str(ids[0]))
    except (TypeError, ValueError):
        return None
