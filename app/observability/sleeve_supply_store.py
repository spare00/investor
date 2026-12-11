"""Read-only evidence gathering for the four-sleeve supply diagnostic.

Every query here is a ``SELECT``. Nothing is written, flushed or committed:
the diagnostic exists to explain what the system already recorded, and a
diagnosis that mutates its own subject is not a diagnosis. There are no
provider calls either — the market observations are the ones already
persisted by collection, never a fresh quote fetched for the report.

Bounds are explicit and every read is capped. When a cap is hit the report
says so per source, because an aggregate over a truncated row set is a
partial count and must not be read as a sleeve's full population.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.models import MarketSnapshot, SystemEvent, WatchlistSymbol
from app.observability.entry_funnel import version_stamp
from app.observability.sleeve_supply import (
    BarObservation,
    RosterEntry,
    sleeve_supply_diagnosis,
)
from app.performance.reaggregation import validate_bounds

MAX_ROSTER_ROWS = 2000
MAX_OBSERVATION_ROWS = 50000
MAX_FUNNEL_EVENTS = 10000


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _venue_for(symbol: str, settings: Settings) -> str:
    from app.market.venues import venue_for_symbol

    return venue_for_symbol(symbol, settings).value


def _entry_allowlists_by_venue(
    rows: list[WatchlistSymbol], settings: Settings
) -> dict[str, set[str]]:
    """Per-venue entry allowlist mirroring ``UniverseService.entry_universe``.

    Dynamic mode promotes active watchlist names inside the curated membership
    pools beyond the static env allowlist — the funnel and the execution
    validator gate on that runtime universe. A diagnostic that reports only
    the static list files live candidates as unusable (false
    ``not_in_entry_allowlist_for_venue``). Static mode, or an empty active
    roster, falls back to the static allowlist exactly like the service.
    """
    from app.market.venues import enabled_venues
    from app.universe.book_strategy import is_active_strategy_horizon
    from app.universe.candidates import membership_symbols

    dynamic = (settings.universe_mode or "dynamic").lower() == "dynamic"
    active = (
        {
            str(row.symbol).upper()
            for row in rows
            if str(row.status).lower() == "active" and is_active_strategy_horizon(row.horizon)
        }
        if dynamic
        else set()
    )
    allowed: dict[str, set[str]] = {}
    for venue in enabled_venues(settings):
        base = set(settings.allowlist_for_venue(venue))
        if active:
            base = {
                sym
                for sym in membership_symbols(settings, venue=venue.value)
                if sym in active
            }
        allowed[venue.value] = base
    return allowed


def _roster_entries(rows: list[WatchlistSymbol], settings: Settings) -> list[RosterEntry]:
    from app.services.universe import is_leveraged_etf
    from app.universe.allocation import assigned_horizon

    blocks_leveraged = not settings.allow_leveraged_etfs
    allowlists = _entry_allowlists_by_venue(rows, settings)
    entries: list[RosterEntry] = []
    for row in rows:
        symbol = str(row.symbol).upper()
        venue = _venue_for(symbol, settings)
        entries.append(
            RosterEntry(
                symbol=symbol,
                horizon=row.horizon,
                status=row.status,
                source=row.source,
                standing_horizon=assigned_horizon(symbol),
                in_entry_allowlist=symbol in allowlists.get(venue, set()),
                venue=venue,
                leveraged_etf_blocked=blocks_leveraged and is_leveraged_etf(symbol),
                created_at=_utc(row.created_at),
                updated_at=_utc(row.updated_at),
            )
        )
    return entries


def _observations(rows: list[MarketSnapshot]) -> dict[str, BarObservation]:
    """Newest in-period mark per symbol, plus how much was seen around it."""
    newest: dict[str, tuple[datetime, MarketSnapshot]] = {}
    counts: dict[str, int] = {}
    sessions: dict[str, set[str]] = {}
    for row in rows:
        symbol = str(row.symbol).upper()
        at = _utc(row.as_of)
        if at is None:
            continue
        counts[symbol] = counts.get(symbol, 0) + 1
        sessions.setdefault(symbol, set()).add(at.date().isoformat())
        current = newest.get(symbol)
        if current is None or at > current[0]:
            newest[symbol] = (at, row)
    out: dict[str, BarObservation] = {}
    for symbol, (at, row) in newest.items():
        out[symbol] = BarObservation(
            symbol=symbol,
            as_of=at,
            provider=row.provider,
            observation_count=counts.get(symbol, 1),
            distinct_session_dates=len(sessions.get(symbol, set())),
            last=row.last,
            open=row.open,
            high=row.high,
            low=row.low,
            volume=row.volume,
            avg_volume_20d=row.avg_volume_20d,
            atr_14=row.atr_14,
            rsi_14=row.rsi_14,
            sma_20=row.sma_20,
            sma_50=row.sma_50,
            sma_200=row.sma_200,
            spread_bps=row.spread_bps,
            quality_score=row.quality_score,
            freshness_score=row.freshness_score,
        )
    return out


async def sleeve_supply_report(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    now: datetime | None = None,
    staleness_multiple: float = 1.0,
    settings: Settings | None = None,
    roster_limit: int = MAX_ROSTER_ROWS,
    observation_limit: int = MAX_OBSERVATION_ROWS,
    event_limit: int = MAX_FUNNEL_EVENTS,
) -> dict[str, Any]:
    """Diagnose four-sleeve candidate and signal-input supply over ``[start, end]``."""
    start, end = validate_bounds(start, end)
    if not 0 < staleness_multiple <= 100:
        raise ValueError("staleness_multiple_must_be_between_0_and_100")
    for label, limit, ceiling in (
        ("roster_limit", roster_limit, MAX_ROSTER_ROWS),
        ("observation_limit", observation_limit, MAX_OBSERVATION_ROWS),
        ("event_limit", event_limit, MAX_FUNNEL_EVENTS),
    ):
        if not 1 <= limit <= ceiling:
            raise ValueError(f"{label}_must_be_between_1_and_{ceiling}")
    cfg = settings or get_settings()
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)

    roster_rows = list(
        (
            await session.execute(
                select(WatchlistSymbol)
                .order_by(WatchlistSymbol.horizon, WatchlistSymbol.symbol)
                .limit(roster_limit + 1)
            )
        ).scalars()
    )
    roster_truncated = len(roster_rows) > roster_limit
    roster_rows = roster_rows[:roster_limit]
    roster = _roster_entries(roster_rows, cfg)

    symbols = [entry.symbol for entry in roster]
    snapshot_rows: list[MarketSnapshot] = []
    observations_truncated = False
    if symbols:
        snapshot_rows = list(
            (
                await session.execute(
                    select(MarketSnapshot)
                    .where(
                        MarketSnapshot.symbol.in_(symbols),
                        MarketSnapshot.as_of >= start,
                        MarketSnapshot.as_of <= end,
                    )
                    .order_by(MarketSnapshot.as_of.desc(), MarketSnapshot.symbol)
                    .limit(observation_limit + 1)
                )
            ).scalars()
        )
        observations_truncated = len(snapshot_rows) > observation_limit
        snapshot_rows = snapshot_rows[:observation_limit]
    observations = _observations(snapshot_rows)

    event_rows = list(
        (
            await session.execute(
                select(SystemEvent)
                .where(
                    SystemEvent.event_type == "entry_funnel",
                    SystemEvent.created_at >= start,
                    SystemEvent.created_at <= end,
                )
                .order_by(SystemEvent.created_at, SystemEvent.id)
                .limit(event_limit + 1)
            )
        ).scalars()
    )
    events_truncated = len(event_rows) > event_limit
    events = [row.context for row in event_rows[:event_limit] if isinstance(row.context, dict)]

    stamp = version_stamp(cfg)
    report = sleeve_supply_diagnosis(
        roster=roster,
        observations=observations,
        pipeline_events=events,
        period_start=start,
        period_end=end,
        now=observed_at,
        staleness_multiple=staleness_multiple,
        quality_floor=float(cfg.min_data_quality_score),
        penny_stock_max_price=float(cfg.penny_stock_max_price),
        truncated={
            "roster": roster_truncated,
            "observations": observations_truncated,
            "pipeline_events": events_truncated,
        },
        sources={
            "roster": "watchlist_symbols_current_rows",
            "observations": "market_snapshots_within_period",
            "pipeline": "system_events_entry_funnel_within_period",
            "venue_basis": "symbol_to_venue_mapping_from_settings_not_snapshot_authoritative",
            "roster_rows_read": len(roster_rows),
            "observation_rows_read": len(snapshot_rows),
            "pipeline_events_read": len(events),
        },
    )
    report["code_sha"] = stamp.code_sha
    report["config_hash"] = stamp.config_hash
    report["read_only"] = True
    return report
