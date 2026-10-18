"""Cash and sleeve deviation is measured, never assumed, and never acted on.

Unknown time must not read as on-target time, an unattributed holding must not
be dropped into a book, and today's watchlist must not relabel a position.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.models import PortfolioSnapshot, PositionLifecycle
from app.performance.sleeve_targets import (
    ALERT_CASH_BELOW_FLOOR,
    ALERT_CASH_PERSISTENT_SURPLUS,
    ALERT_SLEEVE_ABOVE_CEILING,
    ALERT_SLEEVE_PERSISTENT_SHORTFALL,
    EXCEPTION_FLOOR_LIMITS_FUNDING,
    EXCEPTION_NO_OBSERVED_CANDIDATE,
    EXCEPTION_WITHIN_BAND,
    SLEEVES,
    cash_sleeve_targets,
)

START = datetime(2026, 10, 1, tzinfo=UTC)
AGE = timedelta(minutes=5)
NAV = 1000.0


def mark(
    minutes: int,
    holdings: dict[str, float],
    *,
    environment: str = "paper",
    base_currency: str = "AUD",
) -> PortfolioSnapshot:
    """One reconciled AUD mark; ``holdings`` is symbol -> AUD market value."""
    positions = [
        {
            "symbol": symbol,
            "venue": "AU",
            "currency": "AUD",
            "quantity": 1.0,
            "market_value": value,
        }
        for symbol, value in holdings.items()
    ]
    cash = NAV - sum(holdings.values())
    return PortfolioSnapshot(
        id=uuid4(),
        as_of=START + timedelta(minutes=minutes),
        equity=NAV,
        cash=cash,
        cash_pct=cash / NAV * 100,
        gross_exposure_pct=sum(holdings.values()) / NAV * 100,
        open_positions=len(positions),
        payload={
            "positions": positions,
            "account": {
                "base_currency": base_currency,
                "account_id_reference": "acct_***1234",
                "environment": environment,
            },
        },
    )


def lifecycle(
    symbol: str,
    horizon: str | None,
    *,
    opened: int = -60,
    closed: int | None = None,
    source: str = "entry_provenance",
) -> PositionLifecycle:
    """A live position whose horizon was frozen at entry, trial or exit policy."""
    meta: dict = {}
    policy: dict = {}
    if source == "entry_provenance":
        meta["entry_provenance"] = {"version": "entry_provenance_v1", "horizon": horizon}
    elif source == "trial":
        meta["trial"] = {"frozen": True, "horizon": horizon}
    else:
        policy["horizon"] = horizon
    return PositionLifecycle(
        id=uuid4(),
        symbol=symbol,
        venue="AU",
        opened_at=START + timedelta(minutes=opened),
        closed_at=None if closed is None else START + timedelta(minutes=closed),
        metadata_json=meta,
        exit_policy=policy,
    )


def report(snapshots, lifecycles=(), *, minutes: int = 5, **kwargs):
    return cash_sleeve_targets(
        snapshots,
        lifecycles,
        start=START,
        end=START + timedelta(minutes=minutes),
        max_age=AGE,
        **kwargs,
    )


def codes(items) -> set[str]:
    return {item["code"] for item in items}


def test_targets_are_the_standing_cash_and_sleeve_policy() -> None:
    result = report([mark(0, {})])
    targets = result["targets"]
    assert targets["cash_target_pct"] == 20.0
    assert targets["cash_floor_pct"] == 10.0
    assert targets["sleeve_target_pct"] == dict.fromkeys(SLEEVES, 20.0)
    assert targets["sleeve_ceiling_pct"] == dict.fromkeys(SLEEVES, 25.0)


def test_amount_weight_deviation_and_uninvested_capital() -> None:
    result = report([mark(0, {"VAS": 100.0})], [lifecycle("VAS", "medium")])
    assert result["status"] == "AVAILABLE"
    assert result["coverage_ratio"] == 1.0
    medium = result["sleeves"]["medium"]["latest"]
    assert medium["current_amount_aud"] == 100.0
    assert medium["current_weight_pct"] == 10.0
    assert medium["target_pct"] == 20.0
    assert medium["target_amount_aud"] == 200.0
    assert medium["deviation_pct_points"] == -10.0
    assert medium["deviation_amount_aud"] == -100.0
    assert medium["uninvested_amount_aud"] == 100.0
    assert result["sleeves"]["medium"]["time_weighted_weight_pct_observed"] == 10.0
    cash = result["cash"]["latest"]
    assert cash["amount_aud"] == 900.0
    assert cash["weight_pct"] == 90.0
    assert cash["deviation_pct_points"] == 70.0
    assert cash["above_target_amount_aud"] == 700.0
    assert cash["below_floor_amount_aud"] == 0.0
    assert cash["deployable_above_floor_aud"] == 800.0
    # Three empty books at 20% of NAV, plus the half-filled medium book.
    uninvested = result["latest_observation"]["uninvested"]
    assert uninvested["sleeve_shortfall_total_aud"] == 700.0
    assert uninvested["deployable_cash_above_floor_aud"] == 800.0
    assert uninvested["fundable_within_floor_aud"] == 700.0
    assert uninvested["not_fundable_without_breaching_floor_aud"] == 0.0


def test_shortfall_beyond_the_cash_floor_is_a_documented_exception() -> None:
    held = {"VAS": 200.0, "IOZ": 200.0, "BHP": 200.0, "CBA": 190.0}
    books = [
        lifecycle("VAS", "medium"),
        lifecycle("IOZ", "medium"),
        lifecycle("BHP", "short"),
        lifecycle("CBA", "day"),
    ]
    result = report([mark(0, held)], books)
    latest = result["latest_observation"]
    assert latest["cash"]["weight_pct"] == 21.0
    assert latest["sleeves"]["medium"]["current_weight_pct"] == 40.0
    assert latest["sleeves"]["short"]["uninvested_amount_aud"] == 0.0
    # scalp is empty (200) and day is 10 short; only 110 sits above the floor.
    assert latest["uninvested"]["sleeve_shortfall_total_aud"] == 210.0
    assert latest["uninvested"]["deployable_cash_above_floor_aud"] == 110.0
    assert latest["uninvested"]["fundable_within_floor_aud"] == 110.0
    assert latest["uninvested"]["not_fundable_without_breaching_floor_aud"] == 100.0
    assert codes(result["exceptions"]) == {EXCEPTION_FLOOR_LIMITS_FUNDING}
    scalp_reasons = result["sleeves"]["scalp"]["reasons"]["structural"]
    assert "no_attributed_inventory_in_this_book" in scalp_reasons
    assert "shortfall_exceeds_cash_deployable_above_floor" in scalp_reasons


def test_holding_without_a_frozen_horizon_is_unattributed_not_booked() -> None:
    result = report(
        [mark(0, {"VAS": 100.0, "XYZ": 50.0})],
        [lifecycle("VAS", "medium"), lifecycle("XYZ", None)],
    )
    attribution = result["latest_observation"]["attribution"]
    assert attribution["complete"] is False
    assert attribution["attributed_amount_aud"] == 100.0
    assert attribution["unattributed_amount_aud"] == 50.0
    assert attribution["unattributed_pct"] == 5.0
    assert [row["reason"] for row in attribution["holdings"]] == ["horizon_not_frozen_at_entry"]
    booked = sum(result["sleeves"][name]["latest"]["current_amount_aud"] for name in SLEEVES)
    assert booked == 100.0
    assert (
        "attribution_incomplete_weight_is_a_lower_bound"
        in (result["sleeves"]["medium"]["reasons"]["structural"])
    )
    assert result["attribution_incomplete_seconds_observed"] == 300.0


def test_unmatched_and_ambiguous_lifecycles_do_not_guess_a_book() -> None:
    no_record = report([mark(0, {"VAS": 100.0})])
    holdings = no_record["latest_observation"]["attribution"]["holdings"]
    assert [row["reason"] for row in holdings] == ["no_open_position_lifecycle_at_mark"]
    ambiguous = report(
        [mark(0, {"VAS": 100.0})],
        [lifecycle("VAS", "medium"), lifecycle("VAS", "short")],
    )
    holdings = ambiguous["latest_observation"]["attribution"]["holdings"]
    assert [row["reason"] for row in holdings] == ["ambiguous_open_lifecycles_for_symbol"]


def test_horizon_comes_from_the_lifecycle_open_at_that_mark() -> None:
    # An earlier, closed scalp trade in the same symbol must not relabel the book.
    result = report(
        [mark(0, {"VAS": 100.0})],
        [
            lifecycle("VAS", "scalp", opened=-600, closed=-120),
            lifecycle("VAS", "medium", opened=-60),
        ],
    )
    assert result["sleeves"]["medium"]["latest"]["current_amount_aud"] == 100.0
    assert result["sleeves"]["scalp"]["latest"]["current_amount_aud"] == 0.0


def test_frozen_trial_and_stored_exit_policy_also_label_a_book() -> None:
    for source in ("trial", "exit_policy"):
        result = report([mark(0, {"VAS": 100.0})], [lifecycle("VAS", "day", source=source)])
        assert result["sleeves"]["day"]["latest"]["current_amount_aud"] == 100.0
        assert result["latest_observation"]["attribution"]["complete"] is True


def test_unknown_time_is_not_on_target_time_and_breaks_a_streak() -> None:
    result = report(
        [mark(0, {"VAS": 100.0}), mark(15, {"VAS": 100.0})],
        [lifecycle("VAS", "medium")],
        minutes=20,
    )
    assert result["status"] == "PARTIAL"
    assert result["covered_seconds"] == 600.0
    assert result["unknown_seconds"] == 600.0
    medium = result["sleeves"]["medium"]
    assert medium["below_target_seconds_observed"] == 600.0
    # The stale five-minute gap ends the claim of continuity.
    streak = medium["current_below_target"]
    assert streak["seconds"] == 300.0
    assert streak["since"] == (START + timedelta(minutes=15)).isoformat()
    assert streak["truncated_at_window_start"] is False
    assert result["cash"]["above_target_seconds_observed"] == 600.0


def test_streak_reaching_the_window_start_is_marked_truncated() -> None:
    result = report([mark(0, {}), mark(5, {})], minutes=10)
    assert result["coverage_ratio"] == 1.0
    cash = result["cash"]["current_above_target"]
    assert cash["seconds"] == 600.0
    assert cash["since"] == START.isoformat()
    assert cash["as_of"] == (START + timedelta(minutes=10)).isoformat()
    assert cash["truncated_at_window_start"] is True


def test_a_mark_inside_the_target_clears_the_streak_but_not_the_total() -> None:
    result = report(
        [mark(0, {}), mark(5, {"VAS": 950.0})],
        [lifecycle("VAS", "medium")],
        minutes=10,
    )
    assert result["cash"]["above_target_seconds_observed"] == 300.0
    assert result["cash"]["current_above_target"]["seconds"] == 0.0
    assert result["cash"]["below_floor_seconds_observed"] == 300.0
    assert result["cash"]["current_below_floor"]["seconds"] == 300.0


def test_cash_below_floor_is_a_critical_candidate_and_is_never_emitted() -> None:
    result = report([mark(0, {"VAS": 950.0})], [lifecycle("VAS", "medium")])
    alerts = result["alerts"]
    assert alerts["delivery"] == "NOT_EMITTED_READ_ONLY"
    breach = [item for item in alerts["candidates"] if item["code"] == ALERT_CASH_BELOW_FLOOR]
    assert len(breach) == 1
    assert breach[0]["severity"] == "critical"
    assert breach[0]["subject"] == "cash"
    assert breach[0]["observed_seconds"] == 300.0
    assert breach[0]["worst_observed_pct"] == 5.0
    assert result["latest_observation"]["cash"]["below_floor_amount_aud"] == 50.0
    assert result["latest_observation"]["cash"]["deployable_above_floor_aud"] == 0.0
    assert (
        "cash_at_or_below_floor_cannot_fund_more"
        in (result["sleeves"]["scalp"]["reasons"]["structural"])
    )


def test_band_overweight_is_allowed_but_the_ceiling_is_a_candidate() -> None:
    within = report([mark(0, {"VAS": 230.0})], [lifecycle("VAS", "medium")])
    allowed = [item for item in within["exceptions"] if item["subject"] == "medium"]
    assert [item["code"] for item in allowed] == [EXCEPTION_WITHIN_BAND]
    assert allowed[0]["allowed"] is True
    assert allowed[0]["observed_pct"] == 23.0
    assert ALERT_SLEEVE_ABOVE_CEILING not in codes(within["alerts"]["candidates"])

    over = report([mark(0, {"VAS": 260.0})], [lifecycle("VAS", "medium")])
    breach = [
        item for item in over["alerts"]["candidates"] if item["code"] == ALERT_SLEEVE_ABOVE_CEILING
    ]
    assert len(breach) == 1
    assert breach[0]["subject"] == "medium"
    assert breach[0]["worst_observed_pct"] == 26.0
    assert [item for item in over["exceptions"] if item["subject"] == "medium"] == []


def test_persistent_deviation_candidates_respect_their_threshold() -> None:
    snapshots = [mark(0, {}), mark(5, {})]
    impatient = report(snapshots, minutes=10, persistent_deviation=timedelta(minutes=5))
    shortfalls = [
        item
        for item in impatient["alerts"]["candidates"]
        if item["code"] == ALERT_SLEEVE_PERSISTENT_SHORTFALL
    ]
    assert {item["subject"] for item in shortfalls} == set(SLEEVES)
    assert shortfalls[0]["observed_seconds"] == 600.0
    assert shortfalls[0]["threshold_seconds"] == 300.0
    assert ALERT_CASH_PERSISTENT_SURPLUS in codes(impatient["alerts"]["candidates"])

    patient = report(snapshots, minutes=10, persistent_deviation=timedelta(days=1))
    assert ALERT_SLEEVE_PERSISTENT_SHORTFALL not in codes(patient["alerts"]["candidates"])
    assert ALERT_CASH_PERSISTENT_SURPLUS not in codes(patient["alerts"]["candidates"])


def test_unverified_snapshot_is_unavailable_rather_than_a_zero_weight() -> None:
    result = report([mark(0, {"VAS": 100.0}, base_currency="USD")], [lifecycle("VAS", "medium")])
    assert result["status"] == "UNAVAILABLE"
    assert result["reason"] == "no_verified_fresh_inventory"
    assert result["observations"][0]["reason"] == "snapshot_AUD_currency_unverified"
    assert result["unknown_seconds"] == 300.0
    assert result["coverage_ratio"] == 0.0
    assert result["latest_observation"] is None
    assert result["sleeves"]["medium"]["time_weighted_weight_pct_observed"] is None
    assert result["sleeves"]["medium"]["below_target_seconds_observed"] is None
    assert result["alerts"]["candidates"] == []
    assert result["exceptions"] == []
    assert result["sleeves"]["medium"]["reasons"]["structural"] == ["no_verified_fresh_inventory"]


def test_paper_and_live_marks_are_not_blended() -> None:
    result = report(
        [mark(0, {"VAS": 100.0}), mark(5, {"VAS": 100.0}, environment="live")],
        [lifecycle("VAS", "medium")],
    )
    assert result["status"] == "UNAVAILABLE"
    assert result["reason"] == "mixed_account_or_environment"
    assert result["historical_broker_environment"] == "UNVERIFIED"
    assert result["latest_observation"] is None


def test_bounds_age_and_threshold_are_validated() -> None:
    minute = START + timedelta(minutes=1)
    with pytest.raises(ValueError):
        cash_sleeve_targets([], start=START, end=START, max_age=AGE)
    with pytest.raises(ValueError):
        cash_sleeve_targets([], start=START, end=minute, max_age=timedelta(hours=1))
    with pytest.raises(ValueError):
        cash_sleeve_targets(
            [], start=START, end=minute, max_age=AGE, persistent_deviation=timedelta(0)
        )
    with pytest.raises(ValueError):
        cash_sleeve_targets(
            [], start=START.replace(tzinfo=None), end=minute.replace(tzinfo=None), max_age=AGE
        )


def test_observed_funnel_reasons_are_association_not_cause() -> None:
    funnel = {
        "status": "OBSERVED",
        "totals": {"pass_events": 0, "drop_events": 2},
        "by_horizon": {
            "scalp": {
                "status": "OBSERVED",
                "pass_events": 0,
                "drop_reasons": [{"stage_and_reason": "risk_gate:cash_floor", "event_count": 2}],
            }
        },
    }
    result = report([mark(0, {})], funnel_reasons=funnel)
    scalp = result["sleeves"]["scalp"]["reasons"]
    assert scalp["observed_entry_funnel"]["drop_reasons"][0]["event_count"] == 2
    assert "not a proven cause" in scalp["basis"]
    assert scalp["observed_below_target_seconds"] == 300.0
    day = result["sleeves"]["day"]["reasons"]["observed_entry_funnel"]
    assert day["status"] == "NO_OBSERVED_FUNNEL_EVENTS"
    # No candidate passed any observed stage, so standing down is allowed.
    assert EXCEPTION_NO_OBSERVED_CANDIDATE in codes(result["exceptions"])
    assert result["entry_funnel_reasons"]["status"] == "OBSERVED"
    assert report([mark(0, {})])["entry_funnel_reasons"]["status"] == "NOT_SUPPLIED"


@pytest.mark.asyncio
async def test_report_reads_marks_lifecycles_and_funnel_events_without_writing() -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.database import Base
    from app.models import SystemEvent
    from app.performance.sleeve_targets import cash_sleeve_targets_report

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as session:
            session.add_all(
                [
                    mark(-20, {"VAS": 100.0}),
                    mark(0, {"VAS": 100.0}),
                    mark(5, {"VAS": 100.0}),
                    lifecycle("VAS", "medium"),
                    lifecycle("OLD", "scalp", opened=-6000, closed=-3000),
                    SystemEvent(
                        id=uuid4(),
                        level="info",
                        event_type="entry_funnel",
                        message="risk_gate:DROP:cash_floor",
                        context={
                            "stage": "risk_gate",
                            "status": "DROP",
                            "reason": "cash_floor",
                            "horizon": "scalp",
                        },
                        created_at=START + timedelta(minutes=1),
                    ),
                ]
            )
            await session.commit()

            result = await cash_sleeve_targets_report(
                session, start=START, end=START + timedelta(minutes=10), max_age=AGE
            )
            assert result["status"] == "AVAILABLE"
            assert result["coverage_ratio"] == 1.0
            assert result["historical_broker_environment"] == "paper"
            assert result["sleeves"]["medium"]["latest"]["current_weight_pct"] == 10.0
            assert result["latest_observation"]["attribution"]["complete"] is True
            observed = result["sleeves"]["scalp"]["reasons"]["observed_entry_funnel"]
            assert observed["drop_reasons"] == [
                {"stage_and_reason": "risk_gate:cash_floor", "event_count": 1}
            ]
            assert result["entry_funnel_reasons"]["event_count"] == 1
            assert result["entry_funnel_reasons"]["truncated"] is False
            assert not session.new
            assert not session.dirty
            assert not session.deleted

            with pytest.raises(ValueError, match="input_limit_exceeded"):
                await cash_sleeve_targets_report(
                    session,
                    start=START,
                    end=START + timedelta(minutes=10),
                    max_age=AGE,
                    limit=1,
                )

            counts = {}
            for model in (PortfolioSnapshot, PositionLifecycle, SystemEvent):
                rows = (await session.execute(select(model))).scalars().all()
                counts[model.__name__] = len(rows)
            assert counts == {"PortfolioSnapshot": 3, "PositionLifecycle": 2, "SystemEvent": 1}
    finally:
        await engine.dispose()
