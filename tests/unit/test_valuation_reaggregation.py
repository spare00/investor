"""Bounded canonical valuation reaggregation (inspection + idempotent repair)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models import PortfolioSnapshot, PortfolioValuationRecord
from app.performance import reaggregation
from app.performance.reaggregation import (
    inspect_valuation_gaps,
    parse_bound,
    reaggregate_valuations,
    validate_bounds,
)
from app.performance.types import CALCULATION_VERSION
from app.performance.valuation_store import CANONICAL_PORTFOLIO_ID, CANONICAL_VALUATION_KIND
from scripts import reaggregate_valuations as cli

WINDOW_START = datetime(2026, 8, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 8, 31, tzinfo=UTC)


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


def make_snapshot(as_of: datetime, equity: float, *, cash: float = 1_000.0) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        id=uuid4(),
        as_of=as_of,
        equity=equity,
        cash=cash,
        cash_pct=100.0 * cash / equity,
        gross_exposure_pct=100.0 * (equity - cash) / equity,
        open_positions=1,
        payload={
            "account": {"buying_power": equity * 2},
            "positions": [
                {
                    "symbol": "VAS",
                    "quantity": 100,
                    "side": "long",
                    "market_value": equity - cash,
                }
            ],
        },
    )


async def seed_snapshots(session: AsyncSession, moments: list[datetime]) -> list[PortfolioSnapshot]:
    rows = [make_snapshot(moment, 50_000.0 + index) for index, moment in enumerate(moments)]
    session.add_all(rows)
    await session.flush()
    return rows


async def canonical_rows(session: AsyncSession) -> list[PortfolioValuationRecord]:
    stmt = select(PortfolioValuationRecord).order_by(PortfolioValuationRecord.as_of)
    return list((await session.execute(stmt)).scalars().all())


# --- bounds validation -------------------------------------------------------


def test_naive_bounds_rejected() -> None:
    with pytest.raises(ValueError, match="naive_bound:start"):
        validate_bounds(datetime(2026, 8, 1), WINDOW_END)
    with pytest.raises(ValueError, match="naive_bound:end"):
        validate_bounds(WINDOW_START, datetime(2026, 8, 31))


def test_reversed_bounds_rejected() -> None:
    with pytest.raises(ValueError, match="reversed_bounds"):
        validate_bounds(WINDOW_END, WINDOW_START)


def test_equal_bounds_allowed_and_normalised_to_utc() -> None:
    start, end = validate_bounds(WINDOW_START, WINDOW_START)
    assert start == end == WINDOW_START
    assert start.tzinfo is not None


def test_parse_bound_requires_offset() -> None:
    assert parse_bound("2026-08-01T00:00:00+00:00", label="start") == WINDOW_START
    with pytest.raises(ValueError, match="naive_bound:start"):
        parse_bound("2026-08-01T00:00:00", label="start")
    with pytest.raises(ValueError, match="unparsable_bound:end"):
        parse_bound("not-a-date", label="end")


@pytest.mark.asyncio
async def test_invalid_bounds_rejected_before_any_query(session: AsyncSession) -> None:
    await seed_snapshots(session, [WINDOW_START + timedelta(days=1)])
    with pytest.raises(ValueError, match="reversed_bounds"):
        await reaggregate_valuations(session, start=WINDOW_END, end=WINDOW_START, apply=True)
    with pytest.raises(ValueError, match="naive_bound"):
        await reaggregate_valuations(
            session, start=datetime(2026, 8, 1), end=datetime(2026, 8, 31), apply=True
        )
    assert await canonical_rows(session) == []


# --- inspection / dry run ----------------------------------------------------


@pytest.mark.asyncio
async def test_inspection_reports_gaps_without_writing(session: AsyncSession) -> None:
    await seed_snapshots(
        session,
        [WINDOW_START + timedelta(days=1), WINDOW_START + timedelta(days=2)],
    )
    report = await inspect_valuation_gaps(session, start=WINDOW_START, end=WINDOW_END)

    assert report["mode"] == "inspect"
    assert report["source_snapshot_count"] == 2
    assert report["existing_canonical_count"] == 0
    assert report["missing_canonical_count"] == 2
    assert report["repaired_count"] == 0
    assert await canonical_rows(session) == []


@pytest.mark.asyncio
async def test_dry_run_writes_nothing(session: AsyncSession) -> None:
    snapshots = await seed_snapshots(
        session,
        [WINDOW_START + timedelta(days=1), WINDOW_START + timedelta(days=2)],
    )
    report = await reaggregate_valuations(session, start=WINDOW_START, end=WINDOW_END)

    assert report["mode"] == "dry_run"
    assert report["missing_canonical_count"] == 2
    assert report["repaired_count"] == 0
    assert report["repaired_snapshot_ids"] == []
    assert [row["snapshot_id"] for row in report["source_evidence"]] == [
        str(snap.id) for snap in snapshots
    ]
    assert {row["status"] for row in report["source_evidence"]} == {"MISSING"}
    assert await canonical_rows(session) == []


@pytest.mark.asyncio
async def test_report_carries_version_bounds_and_evidence(session: AsyncSession) -> None:
    moment = WINDOW_START + timedelta(days=3)
    snapshots = await seed_snapshots(session, [moment])
    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, apply=True
    )

    assert report["calculation_version"] == CALCULATION_VERSION
    assert report["portfolio_id"] == CANONICAL_PORTFOLIO_ID
    assert report["valuation_kind"] == CANONICAL_VALUATION_KIND
    assert report["bounds"] == {
        "start": WINDOW_START.isoformat(),
        "end": WINDOW_END.isoformat(),
        "inclusive": True,
        "max_source_rows": reaggregation.DEFAULT_MAX_SOURCE_ROWS,
    }
    assert report["repaired_snapshot_ids"] == [str(snapshots[0].id)]
    assert report["source_evidence"] == [
        {"snapshot_id": str(snapshots[0].id), "as_of": moment.isoformat(), "status": "REPAIRED"}
    ]
    assert report["truncated"] is False
    started = datetime.fromisoformat(report["started_at"])
    completed = datetime.fromisoformat(report["completed_at"])
    assert started.tzinfo is not None and completed >= started
    assert json.loads(json.dumps(report)) == report


@pytest.mark.asyncio
async def test_report_claims_no_pnl_attribution(session: AsyncSession) -> None:
    await seed_snapshots(session, [WINDOW_START + timedelta(days=1)])
    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, apply=True
    )

    assert "pnl_components_not_reconstructed:realized_unrealized_fees_slippage_remain_zero" in (
        report["notes"]
    )
    assert "not_p0_complete:nav_attribution_remains_outstanding" in report["notes"]
    serialised = json.dumps(report).lower()
    assert "p0_complete" not in serialised.replace("not_p0_complete", "")

    row = (await canonical_rows(session))[0]
    assert row.realized_pl_day == 0.0
    assert row.unrealized_pl == 0.0
    assert row.fees_day == 0.0
    assert row.estimated_slippage_day == 0.0
    assert row.data_quality == "BROKER_EQUITY_UNATTRIBUTED"


# --- apply -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_fills_missing_rows_from_snapshot_evidence(session: AsyncSession) -> None:
    moments = [WINDOW_START + timedelta(days=offset) for offset in (1, 2, 3)]
    snapshots = await seed_snapshots(session, moments)
    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, apply=True
    )

    assert report["mode"] == "apply"
    assert report["repaired_count"] == 3
    rows = await canonical_rows(session)
    assert len(rows) == 3
    assert [row.equity for row in rows] == [snap.equity for snap in snapshots]
    assert [row.source_snapshot_ids for row in rows] == [[str(snap.id)] for snap in snapshots]
    assert all(row.calculation_version == CALCULATION_VERSION for row in rows)
    assert all(row.valuation_kind == CANONICAL_VALUATION_KIND for row in rows)


@pytest.mark.asyncio
async def test_repeat_apply_is_idempotent(session: AsyncSession) -> None:
    await seed_snapshots(
        session,
        [WINDOW_START + timedelta(days=offset) for offset in (1, 2)],
    )
    first = await reaggregate_valuations(session, start=WINDOW_START, end=WINDOW_END, apply=True)
    before = [(row.id, row.as_of, row.equity) for row in await canonical_rows(session)]

    second = await reaggregate_valuations(session, start=WINDOW_START, end=WINDOW_END, apply=True)
    after = [(row.id, row.as_of, row.equity) for row in await canonical_rows(session)]

    assert first["repaired_count"] == 2
    assert second["repaired_count"] == 0
    assert second["missing_canonical_count"] == 0
    assert second["existing_canonical_count"] == 2
    assert before == after


@pytest.mark.asyncio
async def test_existing_canonical_values_are_not_rewritten(session: AsyncSession) -> None:
    moments = [WINDOW_START + timedelta(days=offset) for offset in (1, 2)]
    snapshots = await seed_snapshots(session, moments)
    session.add(
        PortfolioValuationRecord(
            id=uuid4(),
            portfolio_id=CANONICAL_PORTFOLIO_ID,
            as_of=moments[0],
            valuation_kind=CANONICAL_VALUATION_KIND,
            equity=123.45,
            portfolio_value=123.45,
            net_liquidation_value=123.45,
            cash=1.0,
            data_quality="OPERATOR_VERIFIED",
            source_snapshot_ids=["manual"],
            calculation_version="manual_v0",
        )
    )
    await session.flush()

    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, apply=True
    )

    assert report["existing_canonical_count"] == 1
    assert report["repaired_count"] == 1
    assert report["repaired_snapshot_ids"] == [str(snapshots[1].id)]
    rows = await canonical_rows(session)
    assert len(rows) == 2
    untouched = rows[0]
    assert untouched.equity == pytest.approx(123.45)
    assert untouched.data_quality == "OPERATOR_VERIFIED"
    assert untouched.source_snapshot_ids == ["manual"]
    assert untouched.calculation_version == "manual_v0"


@pytest.mark.asyncio
async def test_snapshots_outside_bounds_are_untouched(session: AsyncSession) -> None:
    inside = WINDOW_START + timedelta(days=1)
    before = WINDOW_START - timedelta(days=1)
    after = WINDOW_END + timedelta(days=1)
    await seed_snapshots(session, [before, inside, after])

    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, apply=True
    )

    assert report["source_snapshot_count"] == 1
    assert report["repaired_count"] == 1
    rows = await canonical_rows(session)
    assert len(rows) == 1
    assert reaggregation._as_utc(rows[0].as_of) == inside


@pytest.mark.asyncio
async def test_bounds_are_inclusive_at_both_edges(session: AsyncSession) -> None:
    await seed_snapshots(session, [WINDOW_START, WINDOW_END])
    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, apply=True
    )
    assert report["repaired_count"] == 2
    assert len(await canonical_rows(session)) == 2


@pytest.mark.asyncio
async def test_duplicate_source_as_of_is_reported_not_double_written(
    session: AsyncSession,
) -> None:
    moment = WINDOW_START + timedelta(days=1)
    await seed_snapshots(session, [moment, moment])

    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, apply=True
    )

    assert report["duplicate_source_as_of_count"] == 1
    assert report["repaired_count"] == 1
    assert len(await canonical_rows(session)) == 1


@pytest.mark.asyncio
async def test_load_is_bounded_and_truncation_is_reported(session: AsyncSession) -> None:
    await seed_snapshots(
        session,
        [WINDOW_START + timedelta(days=offset) for offset in (1, 2, 3)],
    )
    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, max_source_rows=2
    )

    assert report["truncated"] is True
    assert report["source_snapshot_count"] == 2
    assert report["bounds"]["max_source_rows"] == 2


@pytest.mark.asyncio
async def test_truncated_apply_rejects_partial_range(session: AsyncSession) -> None:
    await seed_snapshots(
        session, [WINDOW_START + timedelta(days=offset) for offset in (1, 2, 3)]
    )
    with pytest.raises(ValueError, match="truncated_scan"):
        await reaggregate_valuations(
            session, start=WINDOW_START, end=WINDOW_END, max_source_rows=2, apply=True
        )
    assert await canonical_rows(session) == []


@pytest.mark.asyncio
async def test_evidence_list_is_capped(session: AsyncSession) -> None:
    await seed_snapshots(
        session,
        [WINDOW_START + timedelta(days=offset) for offset in (1, 2, 3)],
    )
    report = await reaggregate_valuations(
        session, start=WINDOW_START, end=WINDOW_END, evidence_limit=1
    )

    assert report["source_snapshot_count"] == 3
    assert len(report["source_evidence"]) == 1
    assert report["source_evidence_truncated"] is True


@pytest.mark.asyncio
async def test_canonical_rows_without_a_source_snapshot_are_counted(
    session: AsyncSession,
) -> None:
    session.add(
        PortfolioValuationRecord(
            id=uuid4(),
            portfolio_id=CANONICAL_PORTFOLIO_ID,
            as_of=WINDOW_START + timedelta(days=5),
            valuation_kind=CANONICAL_VALUATION_KIND,
            equity=10.0,
        )
    )
    await session.flush()
    report = await inspect_valuation_gaps(session, start=WINDOW_START, end=WINDOW_END)
    assert report["canonical_without_source_count"] == 1
    assert report["source_snapshot_count"] == 0


@pytest.mark.asyncio
async def test_failure_mid_repair_rolls_back_the_whole_range(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_snapshots(
        session,
        [WINDOW_START + timedelta(days=offset) for offset in (1, 2)],
    )
    await session.commit()
    calls = {"n": 0}
    real = reaggregation.persist_broker_snapshot_valuation

    async def flaky(sess: AsyncSession, snapshot: PortfolioSnapshot) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("broker_payload_unreadable")
        return await real(sess, snapshot)

    monkeypatch.setattr(reaggregation, "persist_broker_snapshot_valuation", flaky)

    with pytest.raises(RuntimeError, match="broker_payload_unreadable"):
        await reaggregate_valuations(session, start=WINDOW_START, end=WINDOW_END, apply=True)

    assert calls["n"] == 2
    assert await canonical_rows(session) == []
    assert len(list((await session.execute(select(PortfolioSnapshot))).scalars().all())) == 2


# --- CLI ---------------------------------------------------------------------


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'reaggregation.db'}"


async def _prepare(url: str, moments: list[datetime]) -> None:
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        await seed_snapshots(sess, moments)
        await sess.commit()
    await engine.dispose()


async def _count_canonical(url: str) -> int:
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        rows = await canonical_rows(sess)
    await engine.dispose()
    return len(rows)


def test_cli_requires_explicit_database_url(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(
            ["--start", "2026-08-01T00:00:00+00:00", "--end", "2026-08-31T00:00:00+00:00"]
        )
    assert exc.value.code == 2


def test_cli_rejects_naive_bounds(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(
            [
                "--start",
                "2026-08-01T00:00:00",
                "--end",
                "2026-08-31T00:00:00+00:00",
                "--database-url",
                _sqlite_url(tmp_path),
            ]
        )
    assert exc.value.code == 2


def test_cli_rejects_reversed_bounds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    url = _sqlite_url(tmp_path)
    asyncio.run(_prepare(url, [WINDOW_START + timedelta(days=1)]))
    code = cli.main(
        [
            "--start",
            "2026-08-31T00:00:00+00:00",
            "--end",
            "2026-08-01T00:00:00+00:00",
            "--database-url",
            url,
            "--apply",
        ]
    )
    assert code == cli.EXIT_INVALID_ARGS
    assert "reversed_bounds" in capsys.readouterr().err
    assert asyncio.run(_count_canonical(url)) == 0


def test_cli_dry_run_then_apply_then_repeat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = _sqlite_url(tmp_path)
    asyncio.run(_prepare(url, [WINDOW_START + timedelta(days=offset) for offset in (1, 2)]))
    args = [
        "--start",
        "2026-08-01T00:00:00+00:00",
        "--end",
        "2026-08-31T00:00:00+00:00",
        "--database-url",
        url,
    ]

    assert cli.main(args) == cli.EXIT_OK
    dry = json.loads(capsys.readouterr().out)
    assert dry["mode"] == "dry_run"
    assert dry["missing_canonical_count"] == 2
    assert dry["repaired_count"] == 0
    assert asyncio.run(_count_canonical(url)) == 0

    assert cli.main([*args, "--apply"]) == cli.EXIT_OK
    applied = json.loads(capsys.readouterr().out)
    assert applied["mode"] == "apply"
    assert applied["repaired_count"] == 2
    assert asyncio.run(_count_canonical(url)) == 2

    assert cli.main([*args, "--apply"]) == cli.EXIT_OK
    repeat = json.loads(capsys.readouterr().out)
    assert repeat["repaired_count"] == 0
    assert repeat["existing_canonical_count"] == 2
    assert asyncio.run(_count_canonical(url)) == 2
