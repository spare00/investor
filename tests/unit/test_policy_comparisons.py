"""Comparison definitions, identical endpoints, and opening-weight diagnostics."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models import PortfolioSnapshot
from app.performance.benchmark_evidence import BenchmarkEvidencePoint, import_benchmark_points
from app.performance.policy_comparisons import CASH, POLICY_WEIGHTS, three_comparisons
from app.performance.service import PerformanceService
from app.performance.snapshot_allocation import snapshot_index_weights, snapshot_inventory

DAYS = ["2024-01-02", "2024-01-03", "2024-01-04"]


def levels():
    return {
        symbol: dict(zip(DAYS, values, strict=True))
        for symbol, values in {
            "SPY": [100, 120, 120],
            "QQQ": [100, 120, 120],
            "VAS": [100, 110, 110],
            "IOZ": [100, 110, 110],
            CASH: [100, 101, 102],
        }.items()
    }


def test_three_portfolios_use_declared_mix_and_opening_weights():
    weights = {
        DAYS[0]: {"VAS": 0.8, CASH: 0.2},
        DAYS[1]: {CASH: 1.0},
        DAYS[2]: {"SPY": 1.0},
    }  # Closing weights cannot rewrite earlier intervals.
    result = three_comparisons(DAYS, levels(), actual_weights=weights)
    assert result["cash_alternative"]["return"] == pytest.approx(0.02)
    assert result["policy_80_20"]["interval_returns"][0] == pytest.approx(0.122)
    assert result["actual_weight_diagnostic"]["interval_returns"][0] == pytest.approx(0.082)
    assert result["actual_weight_diagnostic"]["interval_returns"][1] == pytest.approx(102 / 101 - 1)
    assert result["is_execution_policy"] is False


def test_missing_cash_interest_is_not_assumed_zero():
    source = levels()
    del source[CASH]
    result = three_comparisons(DAYS, source)
    assert result["cash_alternative"]["return"] is None
    assert result["policy_80_20"]["return"] is None


def test_cash_alternative_survives_missing_equity_series_on_same_endpoints():
    result = three_comparisons(DAYS, {CASH: levels()[CASH]})
    assert result["cash_alternative"]["return"] == pytest.approx(0.02)
    assert result["policy_80_20"]["return"] is None


def test_no_fill_no_future_weights_and_no_implicit_financing():
    assert (
        three_comparisons(DAYS, levels(), actual_weights={DAYS[-1]: {CASH: 1}})[
            "actual_weight_diagnostic"
        ]["return"]
        is None
    )
    source = levels()
    del source["SPY"][DAYS[1]]
    assert three_comparisons(DAYS, source)["policy_80_20"]["return"] is None
    with pytest.raises(ValueError):
        three_comparisons([DAYS[1], DAYS[0]], levels())


def snapshot(at, equity=1000.0, cash=200.0, mv=800.0):
    return PortfolioSnapshot(
        id=uuid4(),
        as_of=at,
        equity=equity,
        cash=cash,
        cash_pct=cash / equity * 100,
        gross_exposure_pct=mv / equity * 100,
        open_positions=1,
        payload={
            "account": {
                "account_id_reference": "acct_***1234",
                "environment": "paper",
                "base_currency": "AUD",
            },
            "positions": [
                {
                    "symbol": "CBA",
                    "venue": "AU",
                    "currency": "AUD",
                    "quantity": 8.0,
                    "market_value": mv,
                }
            ],
        },
    )


def test_snapshot_weight_currency_and_nav_checks():
    row = snapshot(datetime(2024, 1, 2, 21, 5, tzinfo=UTC))
    weights, quality = snapshot_index_weights(row)
    assert weights[CASH] == pytest.approx(0.2)
    assert weights["VAS"] == pytest.approx(0.4)
    assert quality["snapshot_id"] == str(row.id)
    row.payload["positions"][0]["currency"] = "USD"
    assert snapshot_index_weights(row)[0] is None
    row.payload["positions"][0]["currency"] = "AUD"
    row.equity = 2000.0
    assert (
        snapshot_index_weights(row)[1]["reason"] == "endpoint_inventory_does_not_reconcile_to_NAV"
    )


def _identity_payload(row, *, accrued=5.0, gpv=800.0, rate=None, stamp_offset=5.0):
    """Turn a snapshot into a live IBKR-shaped one: dated FX + identity rows.

    IBKR closes exactly: NetLiquidation − TotalCashValue − AccruedCash −
    GrossPositionValue = 0 to the cent. Position attribution uses the dated
    ledger rate, which may differ from the broker's own conversion by a few
    bps — the measured slop the allowance exists for.
    """
    from datetime import timedelta

    at = row.as_of
    rate = rate if rate is not None else 1.5
    row.payload["account"]["account_evidence_version"] = 1
    row.payload["account"]["raw_account_values"] = [
        {
            "tag": "AccruedCash",
            "value": str(accrued),
            "currency": "AUD",
            "broker_as_of": (at - timedelta(seconds=stamp_offset)).isoformat(),
        },
        {
            "tag": "GrossPositionValue",
            "value": str(gpv),
            "currency": "AUD",
            "broker_as_of": (at - timedelta(seconds=stamp_offset)).isoformat(),
        },
        {
            "tag": "ExchangeRate",
            "currency": "USD",
            "value": str(rate),
            "broker_as_of": (at - timedelta(seconds=stamp_offset)).isoformat(),
        },
    ]
    row.payload["positions"][0].update(venue="US", currency="USD")
    return row


def test_broker_identity_reconciliation_accepts_measured_fx_conversion_slop():
    """IBKR closes exactly; attribution gaps are bounded by an FX allowance.

    identity: 1005 equity − 200 total cash − 5 accrued − 800 gross = 0.
    The USD position is 533.33 USD at the broker's own 1.5 conversion.
    """
    row = _identity_payload(
        snapshot(datetime(2024, 1, 2, 21, 5, tzinfo=UTC), equity=1005.0, cash=200.0)
    )
    row.payload["positions"][0]["market_value"] = 800.0 / 1.5  # USD ≈ 533.33

    # Baseline: ledger rate equals the broker's own conversion.
    inventory, quality = snapshot_inventory(row)
    assert inventory is not None
    assert quality["status"] == "AVAILABLE"
    assert quality["reconciliation_basis"] == "broker_identity_and_fx_conversion_allowance"
    assert quality["accrued_cash_aud"] == pytest.approx(5.0)
    assert quality["gross_position_value_aud"] == pytest.approx(800.0)
    assert quality["rounding_residual_aud"] == pytest.approx(0.0, abs=1e-6)
    # Accrued interest joins cash for weights.
    weights = snapshot_index_weights(row)[0]
    assert weights[CASH] == pytest.approx(205.0 / 1005.0)

    # ~3bps of ledger/broker conversion slop stays inside the 0.25% fence.
    row.payload["account"]["raw_account_values"][2]["value"] = "1.4995"
    inventory, slop_quality = snapshot_inventory(row)
    assert inventory is not None
    assert (
        abs(slop_quality["rounding_residual_aud"])
        < slop_quality["gross_position_value_aud"] * 0.0025
    )

    # 50bps off is not conversion slop — the mark is not a verified inventory.
    row.payload["account"]["raw_account_values"][2]["value"] = "1.4925"
    inventory, quality = snapshot_inventory(row)
    assert inventory is None
    assert quality["reason"] == "position_FX_conversion_exceeds_allowance"


def test_broker_identity_break_marks_the_inventory_unavailable():
    row = _identity_payload(
        snapshot(datetime(2024, 1, 2, 21, 5, tzinfo=UTC), equity=1006.0, cash=200.0)
    )
    row.payload["positions"][0]["market_value"] = 800.0 / 1.5
    # NetLiquidation does not close against cash + accrued + gross position.
    inventory, quality = snapshot_inventory(row)
    assert inventory is None
    assert quality["reason"] == "endpoint_inventory_does_not_reconcile_to_NAV"


def test_undatable_accrued_fx_leg_fails_closed():
    """An accrued leg in a currency without dated FX evidence fails the mark."""
    from datetime import timedelta

    # AUD-only position: identity rows close, then an EUR accrued leg arrives
    # with no ExchangeRate evidence to date its conversion.
    row = _identity_payload(
        snapshot(datetime(2024, 1, 2, 21, 5, tzinfo=UTC), equity=1005.0, cash=200.0, mv=800.0)
    )
    row.payload["positions"][0].update(venue="AU", currency="AUD", market_value=800.0)
    row.payload["account"]["raw_account_values"].append(
        {
            "tag": "AccruedCash",
            "value": "10.0",
            "currency": "EUR",
            "broker_as_of": (row.as_of - timedelta(seconds=5)).isoformat(),
        }
    )
    inventory, quality = snapshot_inventory(row)
    assert inventory is None
    assert quality["reason"] == "accrued_historical_position_FX_time_unverified"


@pytest.mark.asyncio
async def test_runtime_reports_three_criteria_and_source_evidence():
    start = datetime(2024, 1, 2, 21, 5, tzinfo=UTC)
    end = start + timedelta(days=1)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        session.add_all([snapshot(start), snapshot(end, equity=1082, cash=202, mv=880)])
        await session.flush()
        points = []
        for symbol in POLICY_WEIGHTS:
            for at, value in [(start, levels()[symbol][DAYS[0]]), (end, levels()[symbol][DAYS[1]])]:
                points.append(
                    BenchmarkEvidencePoint(
                        schema_version=1,
                        symbol=symbol,
                        series_id=f"{symbol}_AUD_WEALTH_V1",
                        provider="vendor",
                        source_document_sha256="a" * 64,
                        as_of=at,
                        available_at=at,
                        native_currency="AUD",
                        native_close=value,
                        native_total_return_index=value,
                        return_basis="TOTAL_RETURN_REINVESTED",
                        reporting_currency="AUD",
                        aud_per_native_unit=1.0,
                        fx_as_of=at,
                        fx_available_at=at,
                        fx_source="same_currency",
                        conversion_quality="ACTUAL",
                    )
                )
        await import_benchmark_points(session, points, apply=True)
        result = await PerformanceService(
            session, settings=Settings(app_env="test")
        ).comparison_portfolios(start, end)
        assert result["policy_80_20"]["return"] == pytest.approx(0.122)
        assert result["cash_alternative"]["return"] == pytest.approx(0.01)
        assert result["actual_weight_diagnostic"]["return"] == pytest.approx(0.082)
        assert result["account_time_weighted_return"] is None  # No statement coverage invented.
        assert result["benchmark_sources"]["SPY"]["point_checksums"]
        assert result["actual_weight_evidence"][DAYS[0]]["snapshot_id"]
    await engine.dispose()


def test_diagnostic_fx_needs_dated_evidence_and_borrow_costs_are_not_invented():
    at = datetime(2024, 1, 2, 21, 5, tzinfo=UTC)
    row = snapshot(at)
    row.payload["positions"][0].update(venue="US", currency="USD", market_value=400.0)
    row.payload["account"].update(
        account_evidence_version=1,
        raw_account_values=[
            {
                "tag": "ExchangeRate",
                "currency": "USD",
                "value": "2.0",
                "broker_as_of": at.isoformat(),
            }
        ],
    )
    weights, quality = snapshot_index_weights(row)
    assert weights["SPY"] == pytest.approx(0.4)
    assert quality["fx_evidence"]
    row.payload["account"]["raw_account_values"][0]["broker_as_of"] = None
    assert snapshot_index_weights(row)[0] is None
    row.payload["account"]["raw_account_values"].append(
        {
            "tag": "CashBalance",
            "currency": "USD",
            "value": "-100.0",
        }
    )
    assert "borrow" in snapshot_index_weights(row)[1]["reason"]
