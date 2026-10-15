"""Statement coverage and flow NAV, not a silent zero-flow assumption, enable TWR."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models import AccountingEvidenceRecord
from app.performance.accounting_evidence import AccountingDocument, import_accounting_document
from app.performance.cashflow_returns import flow_adjusted_returns

START = datetime(2026, 10, 1, tzinfo=UTC)
END = START + timedelta(days=1)


def document(*, amount=100.0, before=110.0, complete=True, events=True):
    return AccountingDocument.model_validate(
        {
            "schema_version": 1,
            "source": "normalized_IBKR_activity_statement",
            "source_document_sha256": "a" * 64,
            "account_reference": "acct_***1234",
            "broker_environment": "paper",
            "reporting_currency": "AUD",
            "component_convention": "DISJOINT_NAV_COMPONENTS",
            "period_start": START,
            "period_end": END,
            "available_at": END,
            "complete_categories": ["external_flow"] if complete else [],
            "events": [
                {
                    "event_id": "deposit_1",
                    "kind": "external_flow",
                    "occurred_at": START + timedelta(hours=12),
                    "amount": amount,
                    "currency": "AUD",
                    "fx_to_aud": 1.0,
                    "fx_as_of": START,
                    "fx_source": "same_currency",
                    "conversion_quality": "ACTUAL",
                    "nav_before_flow_aud": before,
                }
            ]
            if events
            else [],
        }
    )


def test_deposit_does_not_count_as_investment_return() -> None:
    returns, reason = flow_adjusted_returns([(START, 100.0), (END, 231.0)], document())
    assert reason == "exact_subperiod_TWR"
    assert returns[0][1] == pytest.approx(0.21)  # 10% before deposit, then 10% after.


def test_withdrawal_is_adjusted_without_charging_costs_again() -> None:
    returns, _ = flow_adjusted_returns(
        [(START, 100.0), (END, 66.0)], document(amount=-40.0, before=100.0)
    )
    assert returns[0][1] == pytest.approx(0.1)


def test_zero_flows_require_explicit_complete_coverage() -> None:
    curve = [(START, 100.0), (END, 110.0)]
    assert flow_adjusted_returns(curve, None)[0] is None
    assert flow_adjusted_returns(curve, document(complete=False, events=False))[0] is None
    assert flow_adjusted_returns(curve, document(events=False))[0][0][1] == pytest.approx(0.1)


@pytest.mark.parametrize(
    "patch,reason",
    [
        ({"nav_before_flow_aud": None}, "pre_flow_NAV_missing"),
        ({"conversion_quality": "ESTIMATED"}, "external_flow_conversion_estimated"),
    ],
)
def test_missing_or_estimated_flow_valuation_is_not_exact_twr(patch, reason) -> None:
    payload = document().model_dump()
    payload["events"][0].update(patch)
    result, actual = flow_adjusted_returns(
        [(START, 100.0), (END, 231.0)], AccountingDocument.model_validate(payload)
    )
    assert result is None and actual == reason


@pytest.mark.parametrize(
    "patch",
    [
        {"period_start": END},
        {"account_reference": "RAW_ACCOUNT_ID"},
        {"available_at": START},
    ],
)
def test_invalid_statement_envelope_is_rejected(patch) -> None:
    payload = document().model_dump()
    payload.update(patch)
    with pytest.raises(ValidationError):
        AccountingDocument.model_validate(payload)


def test_future_fx_and_duplicate_events_are_rejected() -> None:
    payload = document().model_dump()
    payload["events"][0]["fx_as_of"] = END
    with pytest.raises(ValidationError, match="future_conversion"):
        AccountingDocument.model_validate(payload)
    payload = document().model_dump()
    payload["events"].append(payload["events"][0])
    with pytest.raises(ValidationError, match="duplicate_statement_event"):
        AccountingDocument.model_validate(payload)


@pytest.mark.asyncio
async def test_import_is_explicit_idempotent_and_preserves_source() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        evidence = document()
        dry = await import_accounting_document(session, evidence)
        assert dry["status"] == "DRY_RUN"
        assert list((await session.execute(select(AccountingEvidenceRecord))).scalars()) == []
        first = await import_accounting_document(session, evidence, apply=True)
        repeat = await import_accounting_document(session, evidence, apply=True)
        assert first["status"] == "IMPORTED" and repeat["status"] == "EXISTING"
        row = (await session.execute(select(AccountingEvidenceRecord))).scalar_one()
        assert row.source_document_sha256 == "a" * 64
        assert row.checksum == evidence.checksum()
        assert row.payload == evidence.canonical_payload()
    await engine.dispose()


@pytest.mark.asyncio
async def test_cli_validates_without_db_and_rejects_wrong_original_before_connection(
    tmp_path,
    monkeypatch,
) -> None:
    from argparse import Namespace

    from scripts import import_accounting_evidence as cli

    path = tmp_path / "manifest.json"
    path.write_text(document().model_dump_json())
    source = tmp_path / "statement.xml"
    source.write_text("different original statement")

    def no_connection(*args, **kwargs):
        raise AssertionError("validation must not connect to a database")

    monkeypatch.setattr(cli, "create_async_engine", no_connection)
    args = Namespace(input=str(path), apply=False, database_url=None, source_document=None)
    assert (await cli.run(args))["writes"] == 0
    args.apply, args.database_url, args.source_document = True, "not-a-db-url", str(source)
    with pytest.raises(ValueError, match="source_document_checksum_mismatch"):
        await cli.run(args)
