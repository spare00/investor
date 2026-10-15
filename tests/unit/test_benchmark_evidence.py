"""Actual native total-return wealth and dated FX establish an AUD benchmark."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models import BenchmarkSnapshotRecord
from app.performance.benchmark_evidence import (
    BenchmarkEvidencePoint,
    import_benchmark_points,
    validated_aud_point,
)
from app.performance.service import PerformanceService

START = datetime(2024, 1, 2, 21, 0, tzinfo=UTC)


def point(*, at=START, index=100.0, fx=1.5, **changes):
    payload = dict(
        schema_version=1,
        symbol="SPY",
        series_id="SPY_VENDOR_USD_TRI_2020",
        provider="vendor",
        source_document_sha256="a" * 64,
        as_of=at,
        available_at=at,
        native_currency="USD",
        native_close=500.0,
        native_total_return_index=index,
        return_basis="TOTAL_RETURN_REINVESTED",
        reporting_currency="AUD",
        aud_per_native_unit=fx,
        fx_as_of=at,
        fx_available_at=at,
        fx_source="broker_historical_FX",
        conversion_quality="ACTUAL",
    )
    payload.update(changes)
    return BenchmarkEvidencePoint.model_validate(payload)


@pytest.mark.parametrize(
    "changes",
    [
        {"provider": "fixture"},
        {"return_basis": "RAW_PRICE"},
        {"fx_as_of": START + timedelta(seconds=1)},
        {"fx_as_of": START - timedelta(minutes=1)},
        {"native_total_return_index": float("inf")},
        {"native_currency": "AUD", "aud_per_native_unit": 1.5},
    ],
)
def test_incompatible_or_missing_total_return_evidence_is_rejected(changes):
    with pytest.raises(ValidationError):
        point(**changes)


@pytest.mark.asyncio
async def test_import_aud_fx_and_idempotency_and_conflict() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        points = [point(), point(at=START + timedelta(days=1), index=121.0, fx=1.6)]
        dry = await import_benchmark_points(session, points)
        assert dry["imported_count"] == 0
        assert list((await session.execute(select(BenchmarkSnapshotRecord))).scalars()) == []
        first = await import_benchmark_points(session, points, apply=True)
        again = await import_benchmark_points(session, points, apply=True)
        assert first["imported_count"] == 2 and again["imported_count"] == 0
        rows = list(
            (
                await session.execute(
                    select(BenchmarkSnapshotRecord).order_by(BenchmarkSnapshotRecord.as_of)
                )
            ).scalars()
        )
        assert rows[0].total_return_index == 150.0
        assert rows[1].total_return_index == pytest.approx(193.6)
        result = await PerformanceService(
            session, settings=Settings(app_env="test")
        )._benchmark_alignment("SPY", [(START, 150.0), (START + timedelta(days=1), 193.6)])
        assert result["period_return"].value == pytest.approx(193.6 / 150 - 1)
        assert result["benchmark_reporting_currency"] == "AUD"
        with pytest.raises(ValueError, match="conflicting_benchmark_evidence"):
            await import_benchmark_points(session, [point(index=999.0)], apply=True)
        assert len(list((await session.execute(select(BenchmarkSnapshotRecord))).scalars())) == 2
        assert validated_aud_point(rows[0], as_of=START - timedelta(seconds=1)) is None
        rows[0].total_return_index = 100.0  # Native index masquerading as AUD is rejected.
        assert validated_aud_point(rows[0], as_of=START + timedelta(days=1)) is None
    await engine.dispose()


def test_estimated_conversion_is_not_operationally_verified():
    sample = point(conversion_quality="ESTIMATED")
    row = BenchmarkSnapshotRecord(
        symbol="SPY",
        as_of=START,
        price=500.0,
        total_return_index=150.0,
        source="vendor",
        provenance=sample.model_dump(mode="json"),
    )
    assert validated_aud_point(row, as_of=START) is None


@pytest.mark.asyncio
async def test_cli_validation_never_connects_and_apply_checks_original(tmp_path, monkeypatch):
    import json
    from argparse import Namespace

    from scripts import import_benchmark_evidence as cli

    manifest, original = tmp_path / "manifest.json", tmp_path / "original.json"
    manifest.write_text(json.dumps([point().model_dump(mode="json")]))
    original.write_text("wrong original")

    def no_connection(*args, **kwargs):
        raise AssertionError("validation must not connect")

    monkeypatch.setattr(cli, "create_async_engine", no_connection)
    args = Namespace(input=str(manifest), apply=False, database_url=None, source_document=None)
    assert (await cli.run(args))["writes"] == 0
    args.apply, args.database_url, args.source_document = True, "not-a-db-url", str(original)
    with pytest.raises(ValueError, match="benchmark_original_document_checksum_mismatch"):
        await cli.run(args)
