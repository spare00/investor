"""Verified-basis benchmark imports: native total-return wealth converted to AUD."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from math import isclose, isfinite
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BenchmarkSnapshotRecord


class BenchmarkEvidencePoint(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)
    schema_version: Literal[1]
    symbol: str = Field(pattern=r"^[A-Z0-9.^_-]{1,32}$")
    series_id: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    source_document_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    as_of: AwareDatetime
    available_at: AwareDatetime
    native_currency: str = Field(pattern=r"^[A-Z]{3}$")
    native_close: float = Field(gt=0)
    native_total_return_index: float = Field(gt=0)
    return_basis: Literal["TOTAL_RETURN_REINVESTED"]
    reporting_currency: Literal["AUD"]
    aud_per_native_unit: float = Field(gt=0)
    fx_as_of: AwareDatetime
    fx_available_at: AwareDatetime
    fx_source: str = Field(min_length=1, max_length=128)
    conversion_quality: Literal["ACTUAL", "ESTIMATED"]

    @model_validator(mode="after")
    def verify_basis(self) -> Self:
        if self.provider.strip().lower() in {"", "fixture", "synthetic", "test"}:
            raise ValueError("operational_benchmark_requires_real_source")
        if self.available_at < self.as_of or self.fx_available_at < self.fx_as_of:
            raise ValueError("evidence_available_before_observation")
        if self.fx_as_of > self.as_of:
            raise ValueError("future_benchmark_FX_rate")
        if self.native_currency != "AUD" and self.fx_as_of != self.as_of:
            raise ValueError("benchmark_FX_must_share_mark_timestamp")
        if self.native_currency == "AUD" and self.aud_per_native_unit != 1.0:
            raise ValueError("AUD_conversion_must_be_one")
        if not isfinite(self.aud_level):
            raise ValueError("nonfinite_AUD_total_return_index")
        return self

    @property
    def aud_level(self) -> float:
        return self.native_total_return_index * self.aud_per_native_unit

    def checksum(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


def validated_aud_point(
    row: BenchmarkSnapshotRecord, *, as_of: datetime
) -> BenchmarkEvidencePoint | None:
    try:
        point = BenchmarkEvidencePoint.model_validate(row.provenance)
    except (ValueError, TypeError):
        return None
    if point.conversion_quality != "ACTUAL" or point.provider != row.source:
        return None
    observed_at = (
        row.as_of.replace(tzinfo=UTC) if row.as_of.tzinfo is None else row.as_of.astimezone(UTC)
    )
    if point.as_of != observed_at:
        return None
    if point.symbol != row.symbol or max(point.available_at, point.fx_available_at) > as_of:
        return None
    if row.total_return_index is None or not isclose(
        float(row.total_return_index), point.aud_level, rel_tol=1e-12, abs_tol=1e-10
    ):
        return None
    return point


async def import_benchmark_points(
    session: AsyncSession,
    points: list[BenchmarkEvidencePoint],
    *,
    apply: bool = False,
) -> dict:
    keys = [(point.symbol, point.as_of, point.provider) for point in points]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate_benchmark_import_key")
    pending = []
    existing_count = 0
    # Validate all conflicts before adding any records; callers own the atomic transaction.
    for point in points:
        rows = list(
            (
                await session.execute(
                    select(BenchmarkSnapshotRecord).where(
                        BenchmarkSnapshotRecord.symbol == point.symbol,
                        BenchmarkSnapshotRecord.as_of == point.as_of,
                        BenchmarkSnapshotRecord.source == point.provider,
                    )
                )
            ).scalars()
        )
        if rows:
            if len(rows) != 1 or rows[0].provenance != point.model_dump(mode="json"):
                raise ValueError(
                    f"conflicting_benchmark_evidence:{point.symbol}:{point.as_of.isoformat()}"
                )
            existing_count += 1
        else:
            pending.append(point)
    if apply:
        for point in pending:
            session.add(
                BenchmarkSnapshotRecord(
                    symbol=point.symbol,
                    as_of=point.as_of,
                    price=point.native_close,
                    total_return_index=point.aud_level,
                    source=point.provider,
                    provenance=point.model_dump(mode="json"),
                )
            )
        await session.flush()
    return {
        "mode": "apply" if apply else "dry_run",
        "input_count": len(points),
        "existing_count": existing_count,
        "missing_count": len(pending),
        "imported_count": len(pending) if apply else 0,
        "point_checksums": [point.checksum() for point in points],
    }
