"""Durable persistence of performance recalculate results.

Covers the JSON-safety of the stored payload, the run cache identity, and the
read-back endpoint (including rows written before the payload schema existed).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.cli as cli
from app.core.config import Settings
from app.core.database import Base, get_db_session
from app.main import app as fastapi_app
from app.models import MetricCalculationRun, PortfolioSnapshot
from app.performance.service import (
    RUN_PAYLOAD_SCHEMA,
    RUN_PAYLOAD_SCHEMA_VERSION,
    PerformanceService,
    _jsonable,
    result_from_run_payload,
    run_payload,
)

START = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)


class Flavour(Enum):
    SALT = "salt"


@dataclass
class Leaf:
    at: datetime
    on: date
    ident: UUID
    flavour: Flavour
    ratio: float


@dataclass
class Branch:
    label: str
    leaf: Leaf
    pairs: list[tuple[datetime, float]]
    by_day: dict[date, Leaf]
    tags: set[str] = field(default_factory=set)


def _leaf(ident: UUID, ratio: float = 0.5) -> Leaf:
    return Leaf(
        at=START,
        on=START.date(),
        ident=ident,
        flavour=Flavour.SALT,
        ratio=ratio,
    )


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def _seed_snapshots(session: AsyncSession) -> None:
    for day, equity in ((0, 100_000.0), (1, 101_500.0), (2, 100_750.0)):
        session.add(
            PortfolioSnapshot(
                as_of=START + timedelta(days=day, hours=21),
                equity=equity,
                cash=equity * 0.25,
                cash_pct=0.25,
                gross_exposure_pct=0.75,
                payload={"positions": []},
            )
        )
    await session.flush()


def _run_row(result: dict, *, period_start: datetime, period_end: datetime) -> MetricCalculationRun:
    return MetricCalculationRun(
        id=UUID(result["run_id"]),
        metric_scope="portfolio",
        period_start=period_start,
        period_end=period_end,
        started_at=datetime.fromisoformat(result["started_at"]),
        completed_at=datetime.fromisoformat(result["completed_at"]),
        status=result["status"],
        calculation_version=result["calculation_version"],
        payload=run_payload(result),
    )


def test_jsonable_converts_nested_structures_to_strict_json() -> None:
    ident = uuid4()
    branch = Branch(
        label="root",
        leaf=_leaf(ident),
        pairs=[(START, 1.5), (START + timedelta(days=1), float("nan"))],
        by_day={START.date(): _leaf(ident, ratio=float("inf"))},
        tags={"b", "a"},
    )

    out = _jsonable({"branch": branch, "window": (START, START.date())})

    # Strict mode rejects NaN/Infinity and any non-JSON scalar left behind.
    encoded = json.dumps(out, allow_nan=False)
    assert json.loads(encoded) == out

    leaf = out["branch"]["leaf"]
    assert leaf["at"] == START.isoformat()
    assert leaf["on"] == "2026-09-01"
    assert leaf["ident"] == str(ident)
    assert leaf["flavour"] == "salt"
    assert out["branch"]["pairs"] == [
        [START.isoformat(), 1.5],
        [(START + timedelta(days=1)).isoformat(), None],
    ]
    assert out["branch"]["by_day"]["2026-09-01"]["ratio"] is None
    assert out["branch"]["tags"] == ["a", "b"]
    assert out["window"] == [START.isoformat(), "2026-09-01"]


@pytest.mark.asyncio
async def test_recalculate_result_round_trips_through_sqlite(session: AsyncSession) -> None:
    await _seed_snapshots(session)
    svc = PerformanceService(session)
    result = await svc.recalculate(START, START + timedelta(days=3), benchmark_name="SPY")

    session.add(_run_row(result, period_start=START, period_end=START + timedelta(days=3)))
    await session.commit()
    session.expunge_all()

    row = await session.get(MetricCalculationRun, UUID(result["run_id"]))
    assert row is not None
    stored = row.payload
    assert stored["schema"] == RUN_PAYLOAD_SCHEMA
    assert stored["schema_version"] == RUN_PAYLOAD_SCHEMA_VERSION

    loaded = result_from_run_payload(stored)
    assert loaded is not None
    # The full result, not a list of section names.
    assert set(loaded) == set(result)
    assert loaded == _jsonable(result)
    assert loaded["benchmark"] == "SPY"
    for section in ("portfolio_summary", "returns", "risk", "drawdowns", "trades"):
        assert isinstance(loaded[section], dict), section
    sharpe = loaded["risk"]["sharpe"]
    assert sharpe["metric_name"]
    assert isinstance(sharpe["status"], str)
    # Dataclass metrics survived as plain JSON objects.
    assert json.loads(json.dumps(loaded, allow_nan=False)) == loaded


@pytest.mark.asyncio
async def test_nested_metadata_survives_sqlite_round_trip(session: AsyncSession) -> None:
    ident = uuid4()
    result = {
        "run_id": str(uuid4()),
        "status": "completed",
        "metadata": Branch(
            label="nested",
            leaf=_leaf(ident),
            pairs=[(START, 0.25)],
            by_day={START.date(): _leaf(ident)},
            tags={"x"},
        ),
    }
    session.add(
        MetricCalculationRun(
            id=UUID(result["run_id"]),
            metric_scope="portfolio",
            period_start=START,
            period_end=START + timedelta(days=1),
            started_at=START,
            completed_at=START + timedelta(minutes=1),
            status="completed",
            calculation_version="test",
            payload=run_payload(result),
        )
    )
    await session.commit()
    session.expunge_all()

    row = await session.get(MetricCalculationRun, UUID(result["run_id"]))
    loaded = result_from_run_payload(row.payload)
    assert loaded is not None
    meta = loaded["metadata"]
    assert meta["leaf"]["ident"] == str(ident)
    assert meta["leaf"]["flavour"] == "salt"
    assert meta["pairs"] == [[START.isoformat(), 0.25]]
    assert meta["by_day"]["2026-09-01"]["at"] == START.isoformat()
    assert meta["tags"] == ["x"]


@pytest.mark.asyncio
async def test_same_day_windows_with_different_bounds_are_distinct(session: AsyncSession) -> None:
    await _seed_snapshots(session)
    svc = PerformanceService(session)
    morning_end = START + timedelta(hours=9)
    evening_end = START + timedelta(hours=21)

    morning = await svc.recalculate(START, morning_end)
    evening = await svc.recalculate(START, evening_end)

    assert morning["run_id"] != evening["run_id"]
    assert svc.last_run_for_period(START, morning_end)["run_id"] == morning["run_id"]
    assert svc.last_run_for_period(START, evening_end)["run_id"] == evening["run_id"]
    assert svc.last_run_for_period(START, START + timedelta(hours=12)) is None


@pytest.mark.asyncio
async def test_benchmark_and_risk_free_rate_select_their_own_run(session: AsyncSession) -> None:
    await _seed_snapshots(session)
    svc = PerformanceService(session)
    end = START + timedelta(days=3)

    spy = await svc.recalculate(START, end, benchmark_name="SPY", risk_free_rate=0.0)
    vas = await svc.recalculate(START, end, benchmark_name="VAS", risk_free_rate=0.0)
    spy_funded = await svc.recalculate(START, end, benchmark_name="SPY", risk_free_rate=0.0425)

    ids = {spy["run_id"], vas["run_id"], spy_funded["run_id"]}
    assert len(ids) == 3
    assert svc.last_run_for_period(START, end, benchmark_name="SPY")["run_id"] == spy["run_id"]
    assert svc.last_run_for_period(START, end, benchmark_name="VAS")["run_id"] == vas["run_id"]
    assert (
        svc.last_run_for_period(START, end, benchmark_name="SPY", risk_free_rate=0.0425)["run_id"]
        == spy_funded["run_id"]
    )
    # Default kwargs keep pre-existing callers working.
    assert svc.last_run_for_period(START, end)["run_id"] == spy["run_id"]

    for run in (spy, vas, spy_funded):
        session.add(_run_row(run, period_start=START, period_end=end))
    await session.commit()
    session.expunge_all()

    for run in (spy, vas, spy_funded):
        row = await session.get(MetricCalculationRun, UUID(run["run_id"]))
        stored = result_from_run_payload(row.payload)
        assert stored["benchmark"] == run["benchmark"]
        assert stored["risk_free_rate"] == run["risk_free_rate"]


@pytest.fixture
def http_client(tmp_path):
    """TestClient backed by a file-backed SQLite DB (shared across event loops)."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}"
    engine = create_async_engine(url, poolclass=NullPool)

    async def _prepare() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(_prepare())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with factory() as sess:
            try:
                yield sess
                await sess.commit()
            except Exception:
                await sess.rollback()
                raise

    fastapi_app.dependency_overrides[get_db_session] = _override_db
    try:
        yield TestClient(fastapi_app), factory
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        asyncio.run(engine.dispose())


def test_persisted_run_is_served_without_recalculation(http_client, monkeypatch) -> None:
    client, _factory = http_client
    posted = client.post(
        "/performance/recalculate",
        json={
            "period_start": START.isoformat(),
            "period_end": (START + timedelta(days=3)).isoformat(),
            "benchmark": "SPY",
            "risk_free_rate": 0.0,
        },
    )
    assert posted.status_code == 200, posted.text
    created = posted.json()
    run_id = created["run_id"]

    async def _forbidden(*args, **kwargs):
        raise AssertionError("durable read must not recalculate")

    monkeypatch.setattr(PerformanceService, "recalculate", _forbidden)

    fetched = client.get(f"/performance/runs/{run_id}")
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()
    assert body["run_id"] == run_id
    assert body["result_availability"] == "AVAILABLE"
    assert body["payload_schema_version"] == RUN_PAYLOAD_SCHEMA_VERSION
    assert body["calculation_version"] == created["result"]["calculation_version"]
    assert set(body["result"]) == set(created["result"])
    assert body["result"]["run_id"] == run_id
    assert body["result"]["benchmark"] == "SPY"
    assert body["result"]["period_start"] == created["result"]["period_start"]
    assert body["result"]["risk"]["sharpe"] == _jsonable(created["result"]["risk"]["sharpe"])
    assert body["result"]["trades"] == _jsonable(created["result"]["trades"])
    # Served straight from storage as strict JSON.
    assert json.dumps(body["result"], allow_nan=False)


def test_cli_recalculate_persists_full_result_with_configured_inputs(tmp_path, monkeypatch) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'cli-runs.db'}"
    engine = create_async_engine(url, poolclass=NullPool)

    async def _prepare() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_prepare())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(app_env="test", primary_benchmark="QQQ", risk_free_rate_annual=0.035)
    monkeypatch.setattr(cli, "get_session_factory", lambda: factory)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    result_id = uuid4()
    started_at = START
    completed_at = START + timedelta(minutes=1)

    async def _recalculate(
        _service,
        period_start: datetime,
        period_end: datetime,
        *,
        benchmark_name: str,
        risk_free_rate: float,
    ) -> dict:
        assert period_end - period_start == timedelta(days=90)
        assert benchmark_name == "QQQ"
        assert risk_free_rate == 0.035
        return {
            "run_id": str(result_id),
            "status": "completed",
            "started_at": started_at.isoformat(),
            "completed_at": completed_at.isoformat(),
            "calculation_version": "test-version",
            "records_processed": 3,
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "benchmark": benchmark_name,
            "risk_free_rate": risk_free_rate,
            "risk": {"observations": 3},
        }

    monkeypatch.setattr(PerformanceService, "recalculate", _recalculate)
    try:
        returned = asyncio.run(cli._performance_cmd("recalculate"))

        async def _load() -> MetricCalculationRun | None:
            async with factory() as session:
                return await session.get(MetricCalculationRun, result_id)

        row = asyncio.run(_load())
    finally:
        asyncio.run(engine.dispose())

    assert returned["run_id"] == str(result_id)
    assert row is not None
    assert row.status == "completed"
    assert row.calculation_version == "test-version"
    assert row.records_processed == 3
    assert row.period_start.replace(tzinfo=UTC) == datetime.fromisoformat(returned["period_start"])
    assert row.period_end.replace(tzinfo=UTC) == datetime.fromisoformat(returned["period_end"])
    stored = result_from_run_payload(row.payload)
    assert stored == _jsonable(returned)
    assert stored["benchmark"] == "QQQ"
    assert stored["risk_free_rate"] == 0.035


def test_missing_run_is_404(http_client) -> None:
    client, _factory = http_client
    missing = client.get(f"/performance/runs/{uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "performance_run_not_found"


def test_legacy_metadata_only_row_is_labelled_unavailable(http_client) -> None:
    client, factory = http_client
    run_id = uuid4()

    async def _insert() -> None:
        async with factory() as sess:
            sess.add(
                MetricCalculationRun(
                    id=run_id,
                    metric_scope="portfolio",
                    period_start=START,
                    period_end=START + timedelta(days=3),
                    started_at=START,
                    completed_at=START + timedelta(minutes=2),
                    status="completed",
                    calculation_version="1.3.0",
                    payload={"sections": ["period_start", "risk", "trades"]},
                )
            )
            await sess.commit()

    asyncio.run(_insert())

    fetched = client.get(f"/performance/runs/{run_id}")
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()
    assert body["result"] is None
    assert body["result_availability"] == "UNAVAILABLE"
    assert body["result_unavailable_reason"] == "legacy_metadata_only_payload"
    assert body["payload_schema_version"] is None
    assert body["legacy_payload"] == {"sections": ["period_start", "risk", "trades"]}
    assert body["calculation_version"] == "1.3.0"


def test_legacy_payload_shapes_are_never_mistaken_for_results() -> None:
    assert result_from_run_payload({"sections": ["risk"]}) is None
    assert result_from_run_payload(None) is None
    assert result_from_run_payload({}) is None
    assert result_from_run_payload({"schema": RUN_PAYLOAD_SCHEMA, "schema_version": 1}) is None
    assert (
        result_from_run_payload(
            {
                "schema": RUN_PAYLOAD_SCHEMA,
                "schema_version": RUN_PAYLOAD_SCHEMA_VERSION,
                "result": ["risk"],
            }
        )
        is None
    )
    assert result_from_run_payload(run_payload({"run_id": "x"})) == {"run_id": "x"}
