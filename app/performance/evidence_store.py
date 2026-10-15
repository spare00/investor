"""Resolve one contemporaneously available statement for one verified account."""

from __future__ import annotations

from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AccountingEvidenceRecord, PortfolioSnapshot
from app.performance.accounting_evidence import AccountingDocument


async def interval_statement(
    session: AsyncSession,
    *,
    start: datetime,
    end: datetime,
    as_of: datetime,
    checksum: str | None = None,
) -> tuple[AccountingDocument | None, dict]:
    identities = list(
        (
            await session.execute(
                select(
                    PortfolioSnapshot.payload["account"]["account_id_reference"].as_string(),
                    PortfolioSnapshot.payload["account"]["environment"].as_string(),
                    PortfolioSnapshot.payload["account"]["base_currency"].as_string(),
                )
                .where(PortfolioSnapshot.as_of >= start, PortfolioSnapshot.as_of <= end)
                .distinct()
            )
        ).all()
    )
    metadata = {
        "status": "UNAVAILABLE",
        "statement_checksum": None,
        "analysis_as_of": as_of.isoformat(),
    }
    if len(identities) != 1:
        return None, {**metadata, "reason": "missing_or_mixed_account_identity"}
    account, environment, currency = identities[0]
    metadata["reporting_currency"] = currency
    if not account or environment not in {"paper", "live"} or currency != "AUD":
        return None, {**metadata, "reason": "account_environment_or_AUD_currency_unverified"}
    metadata.update(account_reference=account, broker_environment=environment)
    connection = await session.connection()
    if not await connection.run_sync(lambda conn: inspect(conn).has_table("accounting_evidence")):
        return None, {**metadata, "reason": "accounting_evidence_schema_missing"}
    query = select(AccountingEvidenceRecord).where(
        AccountingEvidenceRecord.account_reference == account,
        AccountingEvidenceRecord.broker_environment == environment,
        AccountingEvidenceRecord.period_start <= start,
        AccountingEvidenceRecord.period_end >= end,
        AccountingEvidenceRecord.available_at <= as_of,
    )
    if checksum:
        query = query.where(AccountingEvidenceRecord.checksum == checksum)
    rows = list((await session.execute(query.limit(2))).scalars())
    if len(rows) != 1:
        reason = "statement_coverage_missing" if not rows else "ambiguous_statement_coverage"
        return None, {**metadata, "reason": reason}
    row = rows[0]
    try:
        document = AccountingDocument.model_validate(row.payload)
    except ValidationError:
        return None, {**metadata, "reason": "invalid_stored_statement"}
    if document.checksum() != row.checksum:
        return None, {**metadata, "reason": "statement_checksum_mismatch"}
    if (
        document.account_reference != account
        or document.broker_environment != environment
        or document.reporting_currency != currency
        or document.period_start > start
        or document.period_end < end
        or document.available_at > as_of
    ):
        return None, {**metadata, "reason": "statement_context_mismatch"}
    return document, {
        **metadata,
        "status": "AVAILABLE",
        "reason": None,
        "statement_checksum": row.checksum,
        "source_document_sha256": row.source_document_sha256,
        "complete_categories": sorted(document.complete_categories),
    }
