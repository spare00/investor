"""NAV reports use actual source tags and leave unavailable attribution missing."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models import PortfolioSnapshot
from app.performance.nav_reconciliation import ObservedComponent, reconcile_nav_change
from app.performance.nav_report import nav_reconciliation_report, snapshot_pair_report


def snapshot(day: int, *, rate: float = 1.5, balance: float = -100.0) -> PortfolioSnapshot:
    return PortfolioSnapshot(
        id=uuid4(),
        as_of=datetime(2026, 10, day, tzinfo=UTC),
        equity=1000.0 + day,
        cash=1000.0,
        cash_pct=100.0,
        gross_exposure_pct=0.0,
        open_positions=0,
        payload={
            "account": {
                "account_id_reference": "DU***TEST",
                "base_currency": "AUD",
                "account_evidence_version": 1,
                "raw_account_values": [
                    {"tag": "CashBalance", "currency": "USD", "value": str(balance)},
                    {"tag": "ExchangeRate", "currency": "USD", "value": str(rate)},
                ],
            }
        },
    )


def test_negative_foreign_balance_fx_uses_actual_historical_rates() -> None:
    opening, closing = snapshot(1), snapshot(2, rate=1.6)
    report = snapshot_pair_report(opening, closing)
    assert report["components"]["cash_fx"]["amount"] == pytest.approx(-10.0)
    assert report["nav_change"] == 1.0
    assert report["unattributed_residual"] == pytest.approx(11.0)
    assert report["no_positions_at_endpoints"]
    assert report["components"]["security_pnl"]["amount"] is None
    assert report["components"]["external_flow"]["amount"] is None
    assert report["status"] == "INCOMPLETE"


@pytest.mark.parametrize("legacy", [False, True])
def test_missing_rates_or_legacy_aggregate_do_not_become_zero(legacy: bool) -> None:
    opening, closing = snapshot(1), snapshot(2)
    if legacy:
        del opening.payload["account"]["account_evidence_version"]
        opening.payload["account"]["cash_by_currency"] = {"USD": -100.0}
    else:
        closing.payload["account"]["raw_account_values"] = []
    report = snapshot_pair_report(opening, closing)
    assert report["components"]["cash_fx"]["amount"] is None
    assert report["unattributed_residual"] == 1.0


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("base_currency", "USD", "nav_currency_unverified"),
        ("account_id_reference", "OTHER", "account_identity_unverified"),
    ],
)
def test_incompatible_accounts_or_unconverted_nav_are_unavailable(field, value, reason) -> None:
    opening, closing = snapshot(1), snapshot(2)
    closing.payload["account"][field] = value
    report = snapshot_pair_report(opening, closing)
    assert report["status"] == "UNAVAILABLE"
    assert report["reason"] == reason
    assert "nav_change" not in report


def test_decomposition_rejects_duplicates_and_nonfinite_amounts() -> None:
    for components in [
        [ObservedComponent("cash_fx", 1.0, "AUD")] * 2,
        [ObservedComponent("cash_fx", float("nan"), "AUD")],
    ]:
        with pytest.raises(ValueError):
            reconcile_nav_change(
                opening_nav=100, closing_nav=101, reporting_currency="AUD", components=components
            )


@pytest.mark.asyncio
async def test_report_is_bounded_read_only_and_records_source_ids() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        rows = [snapshot(day) for day in (1, 2, 3, 4)]
        session.add_all(rows)
        await session.commit()
        report = await nav_reconciliation_report(
            session,
            start=rows[1].as_of,
            end=rows[-1].as_of,
            limit=2,
        )
        assert report["truncated"]
        assert report["snapshot_count"] == 2
        assert report["pairs"][0]["opening_snapshot_id"] == str(rows[1].id)
        assert report["pairs"][0]["closing_snapshot_id"] == str(rows[2].id)
        assert not session.new and not session.dirty and not session.deleted
        assert len(list((await session.execute(select(PortfolioSnapshot))).scalars())) == 4
        with pytest.raises(ValueError, match="naive_bound"):
            await nav_reconciliation_report(
                session, start=datetime(2026, 10, 1), end=rows[-1].as_of
            )
        empty = await nav_reconciliation_report(
            session,
            start=rows[-1].as_of + timedelta(days=1),
            end=rows[-1].as_of + timedelta(days=2),
        )
        assert empty["status"] == "INSUFFICIENT_DATA"
    await engine.dispose()
