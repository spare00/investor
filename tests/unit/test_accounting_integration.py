"""Persisted statements feed runtime TWR and NAV decomposition for one account."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models import PortfolioSnapshot
from app.performance.accounting_evidence import AccountingDocument, import_accounting_document
from app.performance.nav_report import nav_reconciliation_report
from app.performance.service import PerformanceService
from app.performance.types import MetricStatus

START = datetime(2024, 1, 2, 21, 5, tzinfo=UTC)
END = datetime(2024, 1, 3, 21, 5, tzinfo=UTC)


def statement(environment="paper", source_hash="a" * 64):
    return AccountingDocument.model_validate(
        {
            "schema_version": 1,
            "source": "normalized_statement",
            "source_document_sha256": source_hash,
            "account_reference": "acct_***1234",
            "broker_environment": environment,
            "reporting_currency": "AUD",
            "component_convention": "DISJOINT_NAV_COMPONENTS",
            "period_start": START,
            "period_end": END,
            "available_at": END,
            "complete_categories": ["external_flow"],
            "events": [
                {
                    "event_id": "deposit_1",
                    "kind": "external_flow",
                    "occurred_at": datetime(2024, 1, 3, 12, tzinfo=UTC),
                    "amount": 100.0,
                    "currency": "AUD",
                    "fx_to_aud": 1.0,
                    "fx_as_of": START,
                    "fx_source": "same_currency",
                    "conversion_quality": "ACTUAL",
                    "nav_before_flow_aud": 110.0,
                }
            ],
        }
    )


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        for at, nav in [(START, 100.0), (END, 231.0)]:
            session.add(
                PortfolioSnapshot(
                    id=uuid4(),
                    as_of=at,
                    equity=nav,
                    cash=nav,
                    cash_pct=100.0,
                    gross_exposure_pct=0.0,
                    open_positions=0,
                    payload={
                        "account": {
                            "account_id_reference": "acct_***1234",
                            "environment": "paper",
                            "base_currency": "AUD",
                            "account_evidence_version": 1,
                            "raw_account_values": [
                                {"tag": "CashBalance", "currency": "AUD", "value": str(nav)}
                            ],
                        }
                    },
                )
            )
        await session.flush()
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_twr_and_reconciliation_use_matching_statement(session):
    document = statement()
    await import_accounting_document(session, document, apply=True)
    svc = PerformanceService(session, settings=Settings(app_env="test"))
    result = await svc.returns_summary(START, END)
    assert result["time_weighted_return"].value == pytest.approx(0.21)
    assert result["unadjusted_nav_return"].value == pytest.approx(1.31)
    assert result["external_flow_adjustment"]["statement_checksum"] == document.checksum()
    report = await nav_reconciliation_report(session, start=START, end=END)
    pair = report["pairs"][0]
    assert pair["components"]["external_flow"]["amount"] == 100.0
    assert pair["components"]["commission"]["amount"] is None
    assert pair["unattributed_residual"] == pytest.approx(31.0)
    assert pair["status"] == "INCOMPLETE"


@pytest.mark.asyncio
async def test_missing_or_live_statement_never_assumes_zero_flows(session):
    await import_accounting_document(session, statement(environment="live"), apply=True)
    svc = PerformanceService(session, settings=Settings(app_env="test"))
    result = await svc.returns_summary(START, END)
    assert result["time_weighted_return"].value is None
    assert result["time_weighted_return"].status == MetricStatus.UNAVAILABLE
    assert result["unadjusted_nav_return"].value == pytest.approx(1.31)
    assert result["external_flow_adjustment"]["reason"] == "statement_coverage_missing"


@pytest.mark.asyncio
async def test_conflicting_coverage_requires_explicit_statement_selection(session):
    first = statement()
    await import_accounting_document(session, first, apply=True)
    await import_accounting_document(session, statement(source_hash="b" * 64), apply=True)
    svc = PerformanceService(session, settings=Settings(app_env="test"))
    result = await svc.returns_summary(START, END)
    assert result["time_weighted_return"].value is None
    assert result["external_flow_adjustment"]["reason"] == "ambiguous_statement_coverage"
    selected = await nav_reconciliation_report(
        session,
        start=START,
        end=END,
        evidence_checksum=first.checksum(),
    )
    assert selected["statement_evidence"]["status"] == "AVAILABLE"


@pytest.mark.asyncio
async def test_explicit_disjoint_statement_components_complete_NAV(session):
    from app.performance.nav_reconciliation import COMPONENTS

    payload = statement().model_dump()
    payload["complete_categories"] = list(COMPONENTS)
    payload["events"].append(
        {
            "event_id": "statement_security_pnl",
            "kind": "security_pnl",
            "occurred_at": END,
            "measurement_start": START,
            "measurement_end": END,
            "amount": 31.0,
            "currency": "AUD",
            "fx_to_aud": 1.0,
            "fx_as_of": END,
            "fx_source": "same_currency",
            "conversion_quality": "ACTUAL",
        }
    )
    document = AccountingDocument.model_validate(payload)
    await import_accounting_document(session, document, apply=True)
    report = await nav_reconciliation_report(session, start=START, end=END)
    pair = report["pairs"][0]
    assert pair["status"] == "COMPLETE"
    assert pair["unattributed_residual"] == pytest.approx(0.0)
    assert pair["components"]["security_pnl"]["amount"] == 31.0
    assert pair["components"]["cash_fx"]["amount"] == 0.0
    assert pair["cash_fx_method"] == "broker_statement_component"


@pytest.mark.asyncio
async def test_withdrawal_does_not_create_daily_drawdown_when_evidence_is_complete(session):
    from sqlalchemy import select

    closing = (
        await session.execute(select(PortfolioSnapshot).where(PortfolioSnapshot.as_of == END))
    ).scalar_one()
    closing.equity, closing.cash = 66.0, 66.0
    payload = statement().model_dump()
    payload["events"][0].update(amount=-40.0, nav_before_flow_aud=100.0)
    await import_accounting_document(
        session, AccountingDocument.model_validate(payload), apply=True
    )
    await session.flush()
    svc = PerformanceService(session, settings=Settings(app_env="test"))
    result = await svc.drawdowns(START, END)
    assert result["drawdown_basis"] == "UNITIZED_TWR"
    assert result["max_drawdown"].value == 0.0
    assert result["intraday_max_drawdown"].value == pytest.approx(-0.34)
    risk = await svc.risk_summary(START, END)
    assert risk["max_drawdown"].value == 0.0
    assert risk["cagr"].value > 0


@pytest.mark.asyncio
async def test_period_pnl_is_not_smeared_into_shorter_nav_intervals(session):
    from datetime import timedelta

    payload = statement().model_dump()
    before, after = START - timedelta(days=1), END + timedelta(days=1)
    payload.update(period_start=before, period_end=after, available_at=after)
    payload["complete_categories"] = ["security_pnl"]
    payload["events"] = [
        {
            "event_id": "period_pnl",
            "kind": "security_pnl",
            "occurred_at": after,
            "measurement_start": before,
            "measurement_end": after,
            "amount": 31.0,
            "currency": "AUD",
            "fx_to_aud": 1.0,
            "fx_as_of": after,
            "fx_source": "same_currency",
            "conversion_quality": "ACTUAL",
        }
    ]
    await import_accounting_document(
        session, AccountingDocument.model_validate(payload), apply=True
    )
    report = await nav_reconciliation_report(session, start=START, end=END)
    assert report["pairs"][0]["components"]["security_pnl"]["amount"] is None
