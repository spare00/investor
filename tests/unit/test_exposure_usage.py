"""Exposure integration must not turn missing observations or flat EOD into idle time."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.models import PortfolioSnapshot
from app.performance.exposure_usage import exposure_usage

START = datetime(2026, 10, 1, tzinfo=UTC)
AGE = timedelta(minutes=5)


def mark(minutes: int, exposure: float, *, environment: str = "paper") -> PortfolioSnapshot:
    positions = (
        []
        if exposure == 0
        else [
            {
                "symbol": "VAS",
                "venue": "AU",
                "currency": "AUD",
                "quantity": 1.0,
                "market_value": exposure,
            }
        ]
    )
    return PortfolioSnapshot(
        id=uuid4(),
        as_of=START + timedelta(minutes=minutes),
        equity=100,
        cash=100 - exposure,
        cash_pct=100 - exposure,
        gross_exposure_pct=exposure,
        open_positions=len(positions),
        payload={
            "positions": positions,
            "account": {
                "base_currency": "AUD",
                "account_id_reference": "acct_***1234",
                "environment": environment,
            },
        },
    )


def test_flat_last_mark_does_not_erase_intraday_use() -> None:
    result = exposure_usage(
        [mark(0, 100), mark(5, 50), mark(10, 0)],
        start=START,
        end=START + timedelta(minutes=15),
        max_age=AGE,
    )
    assert result["status"] == "AVAILABLE"
    assert result["time_weighted_gross_exposure_pct_observed"] == 50
    assert result["peak_sampled_gross_exposure_pct"] == 100
    assert result["coverage_ratio"] == 1
    assert result["historical_broker_environment"] == "paper"


def test_gap_is_unknown_rather_than_zero_or_held_forever() -> None:
    result = exposure_usage(
        [mark(0, 100), mark(15, 0)], start=START, end=START + timedelta(minutes=20), max_age=AGE
    )
    assert result["status"] == "PARTIAL"
    assert result["unknown_seconds"] == 600
    assert result["time_weighted_gross_exposure_pct_observed"] == 50
    assert result["coverage_ratio"] == 0.5


def test_fresh_opening_mark_and_future_sample_do_not_leak() -> None:
    result = exposure_usage(
        [mark(-2, 80), mark(10, 0)], start=START, end=START + timedelta(minutes=5), max_age=AGE
    )
    assert result["covered_seconds"] == 180
    assert result["time_weighted_gross_exposure_pct_observed"] == 80
    assert len(result["observations"]) == 1


def test_conflicting_same_time_and_unverified_currency_are_missing() -> None:
    bad = mark(0, 50)
    bad.payload["account"]["base_currency"] = "USD"
    result = exposure_usage(
        [bad, mark(5, 60), mark(5, 70)], start=START, end=START + timedelta(minutes=10), max_age=AGE
    )
    assert result["status"] == "UNAVAILABLE"
    assert result["covered_seconds"] == 0
    assert result["time_weighted_gross_exposure_pct_observed"] is None
    assert {row["reason"] for row in result["observations"]} == {
        "snapshot_AUD_currency_unverified",
        "ambiguous_same_time_inventory",
    }


def test_paper_and_live_are_not_combined() -> None:
    result = exposure_usage(
        [mark(0, 100), mark(5, 50, environment="live")],
        start=START,
        end=START + timedelta(minutes=10),
        max_age=AGE,
    )
    assert result["reason"] == "mixed_account_or_environment"
    assert result["status"] == "UNAVAILABLE"
    assert result["peak_sampled_gross_exposure_pct"] is None


def test_missing_inputs_are_not_zero_exposure() -> None:
    result = exposure_usage([], start=START, end=START + timedelta(minutes=10), max_age=AGE)
    assert result["unknown_seconds"] == 600
    assert result["time_weighted_gross_exposure_pct_observed"] is None
    with pytest.raises(ValueError):
        exposure_usage([], start=START, end=START, max_age=AGE)


@pytest.mark.asyncio
async def test_database_window_is_bounded_and_refuses_truncated_inputs() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.database import Base
    from app.performance.exposure_usage import exposure_usage_report

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as session:
            session.add_all([mark(-20, 100), mark(0, 50), mark(5, 0), mark(50, 100)])
            await session.flush()
            result = await exposure_usage_report(
                session, start=START, end=START + timedelta(minutes=10), max_age=AGE, limit=2
            )
            assert len(result["observations"]) == 2
            assert result["time_weighted_gross_exposure_pct_observed"] == 25
            with pytest.raises(ValueError, match="input_limit_exceeded"):
                await exposure_usage_report(
                    session, start=START, end=START + timedelta(minutes=10), max_age=AGE, limit=1
                )
    finally:
        await engine.dispose()
