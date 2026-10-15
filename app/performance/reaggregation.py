"""Bounded gap inspection and reaggregation of the canonical valuation series.

`docs/portfolio_metrics.md` records that historical legacy rows are never
silently backfilled.  This module is the explicit, auditable alternative: it
compares raw ``PortfolioSnapshot`` evidence against the canonical
``portfolio_valuations`` series inside an operator-supplied time range and can
fill only the rows that are missing.

Deliberate limits:

* Inspection is read-only; writing requires an explicit ``apply`` argument.
* Bounds must be timezone-aware and ordered; there is no implicit "all history".
* Loads are capped by ``max_source_rows`` and report truncation rather than
  streaming an unbounded table.
* An existing canonical row is never rewritten.  This repairs coverage, it does
  not restate values.
* No P&L component is invented.  Repaired rows carry the same
  ``BROKER_EQUITY_UNATTRIBUTED`` quality marker as live writes, so this does not
  complete the P0 NAV attribution work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PortfolioSnapshot, PortfolioValuationRecord
from app.performance.types import CALCULATION_VERSION
from app.performance.valuation_store import (
    CANONICAL_PORTFOLIO_ID,
    CANONICAL_VALUATION_KIND,
    persist_broker_snapshot_valuation,
)

DEFAULT_MAX_SOURCE_ROWS = 5000
DEFAULT_EVIDENCE_LIMIT = 200

STATUS_EXISTING = "EXISTING"
STATUS_MISSING = "MISSING"
STATUS_REPAIRED = "REPAIRED"
STATUS_DUPLICATE_SOURCE_SKIPPED = "DUPLICATE_SOURCE_SKIPPED"

MODE_INSPECT = "inspect"
MODE_DRY_RUN = "dry_run"
MODE_APPLY = "apply"

#: Statements about what this job does *not* do, carried in every report so a
#: reader cannot mistake coverage repair for P&L reconciliation.
SCOPE_NOTES: tuple[str, ...] = (
    "scope:canonical_valuation_coverage_only",
    "source:raw_portfolio_snapshot_broker_equity_mirrored_exactly",
    "pnl_components_not_reconstructed:realized_unrealized_fees_slippage_remain_zero",
    "existing_canonical_rows_never_rewritten",
    "not_p0_complete:nav_attribution_remains_outstanding",
)


def _as_utc(value: datetime) -> datetime:
    """Normalise a database-returned timestamp to an aware UTC value.

    SQLite returns naive datetimes for ``DateTime(timezone=True)`` columns while
    Postgres returns aware ones; stored values are UTC in both cases.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def parse_bound(value: str, *, label: str) -> datetime:
    """Parse an ISO-8601 CLI bound, rejecting anything without an offset."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unparsable_bound:{label}:{value}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"naive_bound:{label}:{value}")
    return parsed


def validate_bounds(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """Return the inclusive ``[start, end]`` window normalised to UTC.

    A naive bound is ambiguous across the operator's local timezone and a
    reversed range silently selects nothing, so both are errors rather than
    empty results.
    """
    for label, value in (("start", start), ("end", end)):
        if not isinstance(value, datetime):
            raise ValueError(f"invalid_bound:{label}")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"naive_bound:{label}:{value.isoformat()}")
    if start > end:
        raise ValueError(f"reversed_bounds:{start.isoformat()}>{end.isoformat()}")
    return start.astimezone(UTC), end.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class SourceRow:
    """One raw snapshot considered for canonical coverage."""

    snapshot: PortfolioSnapshot
    as_of: datetime
    status: str

    @property
    def snapshot_id(self) -> str:
        return str(self.snapshot.id)


@dataclass(slots=True)
class GapScan:
    """Read-only comparison of raw evidence against the canonical series."""

    start: datetime
    end: datetime
    max_source_rows: int
    rows: list[SourceRow] = field(default_factory=list)
    missing: list[SourceRow] = field(default_factory=list)
    existing_canonical_count: int = 0
    canonical_without_source_count: int = 0
    truncated: bool = False


async def _scan_gaps(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    max_source_rows: int,
) -> GapScan:
    if max_source_rows < 1:
        raise ValueError(f"invalid_max_source_rows:{max_source_rows}")

    source_stmt = (
        select(PortfolioSnapshot)
        .where(PortfolioSnapshot.as_of >= start, PortfolioSnapshot.as_of <= end)
        .order_by(PortfolioSnapshot.as_of, PortfolioSnapshot.id)
        .limit(max_source_rows + 1)
    )
    snapshots = list((await session.execute(source_stmt)).scalars().all())
    truncated = len(snapshots) > max_source_rows
    snapshots = snapshots[:max_source_rows]

    canonical_stmt = (
        select(PortfolioValuationRecord.as_of)
        .where(
            PortfolioValuationRecord.portfolio_id == CANONICAL_PORTFOLIO_ID,
            PortfolioValuationRecord.valuation_kind == CANONICAL_VALUATION_KIND,
            PortfolioValuationRecord.as_of >= start,
            PortfolioValuationRecord.as_of <= end,
        )
        .order_by(PortfolioValuationRecord.as_of)
        .limit(max_source_rows + 1)
    )
    canonical_as_of = [
        _as_utc(value) for value in (await session.execute(canonical_stmt)).scalars().all()
    ]
    truncated = truncated or len(canonical_as_of) > max_source_rows
    canonical_keys = set(canonical_as_of[:max_source_rows])

    scan = GapScan(start=start, end=end, max_source_rows=max_source_rows, truncated=truncated)
    seen: set[datetime] = set()
    for snapshot in snapshots:
        as_of = _as_utc(snapshot.as_of)
        if as_of in seen:
            # The canonical key is (portfolio, as_of, kind); a second raw
            # snapshot at the same instant cannot get its own row.
            scan.rows.append(SourceRow(snapshot, as_of, STATUS_DUPLICATE_SOURCE_SKIPPED))
            continue
        seen.add(as_of)
        if as_of in canonical_keys:
            scan.existing_canonical_count += 1
            scan.rows.append(SourceRow(snapshot, as_of, STATUS_EXISTING))
            continue
        row = SourceRow(snapshot, as_of, STATUS_MISSING)
        scan.rows.append(row)
        scan.missing.append(row)
    scan.canonical_without_source_count = len(canonical_keys - seen)
    return scan


async def _canonical_exists(session: AsyncSession, as_of: datetime) -> bool:
    stmt = select(PortfolioValuationRecord.id).where(
        PortfolioValuationRecord.portfolio_id == CANONICAL_PORTFOLIO_ID,
        PortfolioValuationRecord.valuation_kind == CANONICAL_VALUATION_KIND,
        PortfolioValuationRecord.as_of == as_of,
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


def _build_report(
    *,
    scan: GapScan,
    mode: str,
    repaired: list[SourceRow],
    started_at: datetime,
    completed_at: datetime,
    evidence_limit: int,
) -> dict[str, Any]:
    repaired_ids = {row.snapshot_id for row in repaired}
    evidence = [
        {
            "snapshot_id": row.snapshot_id,
            "as_of": row.as_of.isoformat(),
            "status": STATUS_REPAIRED if row.snapshot_id in repaired_ids else row.status,
        }
        for row in scan.rows[:evidence_limit]
    ]
    duplicates = sum(1 for row in scan.rows if row.status == STATUS_DUPLICATE_SOURCE_SKIPPED)
    return {
        "calculation_version": CALCULATION_VERSION,
        "portfolio_id": CANONICAL_PORTFOLIO_ID,
        "valuation_kind": CANONICAL_VALUATION_KIND,
        "mode": mode,
        "bounds": {
            "start": scan.start.isoformat(),
            "end": scan.end.isoformat(),
            "inclusive": True,
            "max_source_rows": scan.max_source_rows,
        },
        "source_snapshot_count": len(scan.rows),
        "existing_canonical_count": scan.existing_canonical_count,
        "missing_canonical_count": len(scan.missing),
        "repaired_count": len(repaired),
        "duplicate_source_as_of_count": duplicates,
        "canonical_without_source_count": scan.canonical_without_source_count,
        "truncated": scan.truncated,
        "source_evidence": evidence,
        "source_evidence_truncated": len(scan.rows) > evidence_limit,
        "repaired_snapshot_ids": [row.snapshot_id for row in repaired],
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "notes": list(SCOPE_NOTES),
    }


async def inspect_valuation_gaps(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    max_source_rows: int = DEFAULT_MAX_SOURCE_ROWS,
    evidence_limit: int = DEFAULT_EVIDENCE_LIMIT,
) -> dict[str, Any]:
    """Report canonical coverage for ``[start, end]`` without writing anything."""
    started_at = datetime.now(UTC)
    bounded_start, bounded_end = validate_bounds(start, end)
    scan = await _scan_gaps(
        session,
        start=bounded_start,
        end=bounded_end,
        max_source_rows=max_source_rows,
    )
    return _build_report(
        scan=scan,
        mode=MODE_INSPECT,
        repaired=[],
        started_at=started_at,
        completed_at=datetime.now(UTC),
        evidence_limit=evidence_limit,
    )


async def reaggregate_valuations(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    apply: bool = False,
    max_source_rows: int = DEFAULT_MAX_SOURCE_ROWS,
    evidence_limit: int = DEFAULT_EVIDENCE_LIMIT,
) -> dict[str, Any]:
    """Fill canonical valuations missing for bounded raw snapshots.

    With ``apply=False`` (the default) this performs the same comparison as
    :func:`inspect_valuation_gaps` and reports what *would* be written.  With
    ``apply=True`` each missing row is written through
    :func:`app.performance.valuation_store.persist_broker_snapshot_valuation`,
    so repaired rows are byte-for-byte what the live path would have produced.

    The session is flushed but not committed; the caller owns the transaction
    boundary.  Any failure mid-repair rolls the session back before re-raising,
    so a partial range is never left half-written.
    """
    started_at = datetime.now(UTC)
    bounded_start, bounded_end = validate_bounds(start, end)
    scan = await _scan_gaps(
        session,
        start=bounded_start,
        end=bounded_end,
        max_source_rows=max_source_rows,
    )

    repaired: list[SourceRow] = []
    if apply:
        if scan.truncated:
            raise ValueError("truncated_scan:reduce_time_range_or_increase_max_source_rows")
        try:
            for row in scan.missing:
                # Defensive re-check: coverage repair must never restate a row
                # that already exists.
                if await _canonical_exists(session, row.as_of):
                    continue
                await persist_broker_snapshot_valuation(session, row.snapshot)
                repaired.append(row)
        except Exception:
            await session.rollback()
            raise

    return _build_report(
        scan=scan,
        mode=MODE_APPLY if apply else MODE_DRY_RUN,
        repaired=repaired,
        started_at=started_at,
        completed_at=datetime.now(UTC),
        evidence_limit=evidence_limit,
    )
