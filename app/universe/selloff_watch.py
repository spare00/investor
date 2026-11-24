"""Price-only preparation for the session after a large selloff."""

from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timeutils import to_utc
from app.storage.repositories import MarketSnapshotRepository

MIN_DECLINE_PCT = 5.0
MAX_CANDIDATES = 8
OPENING_MINUTES = 30


async def capture_selloff_watch(
    session: AsyncSession,
    *,
    symbols: set[str],
    session_date: str,
    cutoff: datetime,
) -> dict[str, Any]:
    """Record observed late-session losses from same-venue IBKR prints."""
    rows_by_symbol = await MarketSnapshotRepository(session).recent_by_symbol(
        sorted(symbols), since=cutoff - timedelta(minutes=20)
    )
    observed: list[dict[str, Any]] = []
    for symbol, rows in rows_by_symbol.items():
        for row in rows:
            observed_at = to_utc(row.as_of)
            payload = row.raw_payload or {}
            if (
                observed_at > cutoff
                or row.provider != "ibkr"
                or payload.get("venue") != "US"
                or payload.get("market_data_type") != 1
                or not row.open
                or row.gap_pct is None
                or not row.last
                or not all(isfinite(value) for value in (row.last, row.open, row.gap_pct))
                or not (row.last > 0 and row.open > 0 and row.gap_pct > -100)
            ):
                continue
            change_pct = round(100 * (row.last / row.open * (1 + row.gap_pct / 100) - 1), 2)
            if change_pct <= -MIN_DECLINE_PCT:
                observed.append(
                    {
                        "symbol": symbol,
                        "change_pct": change_pct,
                        "observed_at": observed_at.isoformat(),
                    }
                )
            break
    return {
        "source_session": session_date,
        "observed_until": cutoff.isoformat(),
        "candidates": sorted(observed, key=lambda row: (row["change_pct"], row["symbol"]))[
            :MAX_CANDIDATES
        ],
    }


def selloff_watch_symbols(metadata: dict[str, Any], eligible: set[str]) -> list[str]:
    watch = metadata.get("selloff_watch") or {}
    return [
        candidate["symbol"]
        for candidate in watch.get("candidates") or []
        if candidate["symbol"] in eligible
    ]
