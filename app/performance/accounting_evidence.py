"""Validated, immutable accounting evidence supplied from broker statements.

This normalized import contract records the operator's source declaration; it
is not a parser that authenticates a broker statement. Missing coverage is not
proof of zero transactions. No current/static FX rate is used for history.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from math import isfinite
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AccountingEvidenceRecord
from app.performance.nav_reconciliation import ComponentName


class AccountingEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)
    event_id: str = Field(min_length=1, max_length=128)
    kind: ComponentName
    occurred_at: AwareDatetime
    amount: float
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    fx_to_aud: float = Field(gt=0)
    fx_as_of: AwareDatetime
    fx_source: str = Field(min_length=1, max_length=128)
    conversion_quality: Literal["ACTUAL", "ESTIMATED"]
    nav_before_flow_aud: float | None = Field(default=None, gt=0)
    measurement_start: AwareDatetime | None = None
    measurement_end: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_conversion(self) -> Self:
        if (self.measurement_start is None) != (self.measurement_end is None):
            raise ValueError("measurement_requires_both_bounds")
        if self.measurement_start is not None:
            if self.kind == "external_flow":
                raise ValueError("external_flow_requires_instant_not_period_total")
            if (
                self.measurement_start >= self.measurement_end
                or self.measurement_end != self.occurred_at
            ):
                raise ValueError("invalid_measurement_interval")
        if (
            self.kind in {"security_pnl", "cash_fx", "position_fx"}
            and self.measurement_start is None
        ):
            raise ValueError("PnL_component_requires_measurement_interval")
        if not isfinite(self.amount * self.fx_to_aud):
            raise ValueError("nonfinite_converted_amount")
        if self.currency == "AUD" and self.fx_to_aud != 1.0:
            raise ValueError("AUD_conversion_must_be_one")
        if self.fx_as_of > self.occurred_at:
            raise ValueError("future_conversion_rate")
        if self.kind != "external_flow" and self.nav_before_flow_aud is not None:
            raise ValueError("pre_flow_NAV_only_for_external_flow")
        return self

    @property
    def amount_aud(self) -> float:
        return self.amount * self.fx_to_aud


class AccountingDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)
    schema_version: Literal[1]
    source: str = Field(min_length=1, max_length=128)
    source_document_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    account_reference: str = Field(pattern=r"^acct_\*\*\*[A-Za-z0-9]{1,4}$")
    broker_environment: Literal["paper", "live"]
    reporting_currency: Literal["AUD"]
    component_convention: Literal["DISJOINT_NAV_COMPONENTS"]
    period_start: AwareDatetime
    period_end: AwareDatetime
    available_at: AwareDatetime
    complete_categories: list[ComponentName] = Field(default_factory=list)
    events: list[AccountingEvent] = Field(default_factory=list, max_length=50000)

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.period_start >= self.period_end:
            raise ValueError("invalid_statement_interval")
        if self.available_at < self.period_end:
            raise ValueError("statement_available_before_coverage_end")
        ids: set[str] = set()
        for event in self.events:
            if not self.period_start <= event.occurred_at <= self.period_end:
                raise ValueError("event_outside_statement_interval")
            if event.event_id in ids:
                raise ValueError("duplicate_statement_event_id")
            ids.add(event.event_id)
            if event.measurement_start is not None and event.measurement_start < self.period_start:
                raise ValueError("measurement_outside_statement_interval")
        if len(set(self.complete_categories)) != len(self.complete_categories):
            raise ValueError("duplicate_coverage_category")
        return self

    def canonical_payload(self) -> dict:
        payload = self.model_dump(mode="json")
        payload["complete_categories"] = sorted(payload["complete_categories"])
        payload["events"] = sorted(payload["events"], key=lambda row: row["event_id"])
        return payload

    def checksum(self) -> str:
        return hashlib.sha256(
            json.dumps(self.canonical_payload(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


async def import_accounting_document(
    session: AsyncSession,
    document: AccountingDocument,
    *,
    apply: bool = False,
) -> dict:
    checksum = document.checksum()
    existing = (
        await session.execute(
            select(AccountingEvidenceRecord).where(AccountingEvidenceRecord.checksum == checksum)
        )
    ).scalar_one_or_none()
    if existing is None and apply:
        session.add(
            AccountingEvidenceRecord(
                checksum=checksum,
                source=document.source,
                source_document_sha256=document.source_document_sha256,
                account_reference=document.account_reference,
                broker_environment=document.broker_environment,
                period_start=document.period_start,
                period_end=document.period_end,
                available_at=document.available_at,
                payload=document.canonical_payload(),
            )
        )
        await session.flush()
    return {
        "checksum": checksum,
        "source_document_sha256": document.source_document_sha256,
        "status": "EXISTING" if existing else ("IMPORTED" if apply else "DRY_RUN"),
        "event_count": len(document.events),
        "account_reference": document.account_reference,
        "broker_environment": document.broker_environment,
        "complete_categories": sorted(document.complete_categories),
        "generated_at": datetime.now(UTC).isoformat(),
    }
