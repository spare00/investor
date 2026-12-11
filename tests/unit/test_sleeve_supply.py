"""A silent sleeve must say which of four failures produced the silence.

No candidate, no collected input, a symbol filed under the wrong book, and a
book that looked and declined all leave the same empty trade log. These tests
hold the diagnostic to telling them apart on measured values, to replaying
identically, and to never upgrading "reached the gates" into "passed them".
"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models import MarketSnapshot, SystemEvent, WatchlistSymbol
from app.observability.sleeve_supply import (
    SLEEVES,
    BarObservation,
    RosterEntry,
    SupplyCause,
    diagnose_symbol,
    max_observation_age_seconds,
    optional_inputs,
    replay_gates,
    required_inputs,
    sleeve_supply_diagnosis,
)
from app.observability.sleeve_supply_store import sleeve_supply_report

START = datetime(2026, 10, 15, 0, 0, tzinfo=UTC)
END = datetime(2026, 10, 15, 20, 0, tzinfo=UTC)


def roster(symbol: str, horizon: str, **kwargs) -> RosterEntry:
    kwargs.setdefault("venue", "US")
    kwargs.setdefault("in_entry_allowlist", True)
    return RosterEntry(symbol=symbol, horizon=horizon, **kwargs)


def mark(symbol: str, *, minutes_before_end: float = 0.0, **kwargs) -> BarObservation:
    """A clean, liquid, in-bounds observation unless a field is overridden."""
    fields: dict[str, object] = {
        "last": 100.0,
        "avg_volume_20d": 20_000_000.0,
        "spread_bps": 2.0,
        "rsi_14": 55.0,
        "sma_20": 95.0,
        "atr_14": 1.5,
        "open": 99.0,
        "high": 101.0,
        "low": 98.0,
        "volume": 25_000_000.0,
        "quality_score": 0.9,
    }
    fields.update(kwargs)
    return BarObservation(
        symbol=symbol, as_of=END - timedelta(minutes=minutes_before_end), **fields
    )


def diagnose(**kwargs) -> dict:
    kwargs.setdefault("period_start", START)
    kwargs.setdefault("period_end", END)
    kwargs.setdefault("now", END)
    kwargs.setdefault("roster", [])
    return sleeve_supply_diagnosis(**kwargs)


def sleeve(report: dict, name: str) -> dict:
    return next(row for row in report["sleeves"] if row["sleeve"] == name)


# --- the four causes are separated, one per sleeve -------------------------


def test_each_sleeve_reports_its_own_distinct_cause_on_the_same_run():
    """One run, four sleeves, four different diagnoses — not one blanket verdict."""
    report = diagnose(
        roster=[
            # scalp: nothing nominated at all.
            # day: nominated, but no market observation was collected.
            roster("META", "day"),
            # short: nominated and supplied, but a replayable gate said no.
            roster("AMD", "short"),
            # medium: nominated, supplied, and every replayable gate passed.
            roster("SPY", "medium", standing_horizon="medium"),
        ],
        observations={
            "AMD": mark("AMD", spread_bps=900.0),
            "SPY": mark("SPY"),
        },
    )

    assert sleeve(report, "scalp")["cause"] == SupplyCause.CANDIDATE_ABSENT
    assert sleeve(report, "scalp")["reason"] == "no_roster_row_assigned_to_sleeve"
    assert sleeve(report, "scalp")["candidate_count"] == 0

    day = sleeve(report, "day")
    assert day["cause"] == SupplyCause.DATA_MISSING
    assert day["symbols"][0]["reason"] == "no_market_observation_in_period"

    short = sleeve(report, "short")
    assert short["cause"] == SupplyCause.CONDITIONS_UNMET
    failed = short["symbols"][0]["failed_gates"]
    assert [gate["gate"] for gate in failed] == ["max_spread_bps"]
    assert failed[0]["value"] == 900.0 and failed[0]["threshold"] == 40.0

    medium = sleeve(report, "medium")
    assert medium["cause"] == SupplyCause.SUPPLY_OK
    assert medium["supplied_count"] == 1


def test_a_symbol_filed_under_the_wrong_book_is_a_classification_error_not_a_data_gap():
    """Precedence: screening against the wrong sleeve makes later gaps a symptom."""
    report = diagnose(
        roster=[roster("SPY", "scalp", standing_horizon="medium")],
        observations={},  # also has no data, which must not be the reported cause
    )
    row = sleeve(report, "scalp")["symbols"][0]
    assert row["cause"] == SupplyCause.CLASSIFICATION_ERROR
    assert row["reason"] == "roster_horizon_conflicts_with_standing_assignment"
    assert row["rostered_horizon"] == "scalp" and row["standing_horizon"] == "medium"


def test_pipeline_disagreeing_with_the_roster_about_the_book_is_a_classification_error():
    report = diagnose(
        roster=[roster("NVDA", "scalp", standing_horizon="scalp")],
        observations={"NVDA": mark("NVDA")},
        pipeline_events=[
            {"symbol": "NVDA", "horizon": "short", "stage": "horizon", "status": "PASS"}
        ],
    )
    row = sleeve(report, "scalp")["symbols"][0]
    assert row["cause"] == SupplyCause.CLASSIFICATION_ERROR
    assert row["reason"] == "pipeline_observed_a_different_horizon"
    assert row["observed_horizons"] == ["short"]


def test_an_unassigned_or_unknown_book_is_a_classification_error_and_is_listed_off_sleeve():
    report = diagnose(
        roster=[roster("AAA", None), roster("BBB", "swing")],
        observations={},
    )
    off = {row["symbol"]: row for row in report["off_sleeve_roster_rows"]}
    assert off["AAA"]["reason"] == "no_horizon_assigned"
    assert off["BBB"]["reason"] == "horizon_is_not_an_active_sleeve"
    assert all(row["cause"] == SupplyCause.CLASSIFICATION_ERROR for row in off.values())
    assert all(row["candidate_count"] == 0 for row in report["sleeves"])


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"status": "paused"}, "roster_status_paused"),
        ({"status": "removed"}, "roster_status_removed"),
        ({"in_entry_allowlist": False}, "not_in_entry_allowlist_for_venue"),
        ({"created_at": END + timedelta(days=1)}, "roster_row_created_after_period"),
    ],
)
def test_a_row_the_entry_path_could_not_use_is_candidate_absent_not_a_rejection(kwargs, reason):
    """An unusable nomination never reaches a gate, so no gate can be blamed."""
    report = diagnose(
        roster=[roster("AMD", "short", **kwargs)],
        observations={"AMD": mark("AMD")},
    )
    row = sleeve(report, "short")["symbols"][0]
    assert (row["cause"], row["reason"]) == (SupplyCause.CANDIDATE_ABSENT, reason)
    assert "replayed_gates" not in row


# --- data collection failure, told apart from a rejection ------------------


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"last": None}, "unusable_price_observation"),
        ({"last": 0.0}, "unusable_price_observation"),
        ({"last": float("nan")}, "unusable_price_observation"),
        ({"avg_volume_20d": None}, "required_inputs_not_collected"),
        ({"spread_bps": None}, "required_inputs_not_collected"),
        ({"quality_score": 0.1}, "observation_quality_below_floor"),
    ],
)
def test_missing_or_unusable_inputs_are_data_missing_and_never_a_gate_verdict(overrides, reason):
    report = diagnose(
        roster=[roster("AMD", "short")],
        observations={"AMD": mark("AMD", **overrides)},
        quality_floor=0.6,
    )
    row = sleeve(report, "short")["symbols"][0]
    assert (row["cause"], row["reason"]) == (SupplyCause.DATA_MISSING, reason)
    assert "failed_gates" not in row


def test_an_input_a_book_does_not_read_is_not_counted_as_a_missing_requirement():
    """`short` has no hard RSI bound, so an absent RSI degrades it, not starves it."""
    assert "rsi_14" not in [item.field for item in required_inputs("short")]
    assert "rsi_14" in [item.field for item in required_inputs("scalp")]
    assert "rsi_14" in [item.field for item in optional_inputs("short")]

    report = diagnose(
        roster=[roster("AMD", "short"), roster("NVDA", "scalp", standing_horizon="scalp")],
        observations={"AMD": mark("AMD", rsi_14=None), "NVDA": mark("NVDA", rsi_14=None)},
    )
    short_row = sleeve(report, "short")["symbols"][0]
    assert short_row["cause"] == SupplyCause.SUPPLY_OK
    assert "rsi_14" in short_row["missing_optional_inputs"]

    scalp_row = sleeve(report, "scalp")["symbols"][0]
    assert scalp_row["cause"] == SupplyCause.DATA_MISSING
    assert scalp_row["missing_required_inputs"] == ["rsi_14"]


def test_staleness_is_measured_against_each_books_own_reevaluation_clock():
    """The same 10-minute-old print starves scalp and is fine for medium."""
    assert max_observation_age_seconds("scalp") == 120.0
    assert max_observation_age_seconds("medium") == 3600.0

    report = diagnose(
        roster=[
            roster("NVDA", "scalp", standing_horizon="scalp"),
            roster("SPY", "medium", standing_horizon="medium"),
        ],
        observations={
            "NVDA": mark("NVDA", minutes_before_end=10),
            "SPY": mark("SPY", minutes_before_end=10),
        },
    )
    scalp_row = sleeve(report, "scalp")["symbols"][0]
    assert scalp_row["cause"] == SupplyCause.DATA_MISSING
    assert scalp_row["reason"] == "observation_older_than_sleeve_reeval_clock"
    assert scalp_row["observation_age_seconds"] == 600.0
    assert sleeve(report, "medium")["symbols"][0]["cause"] == SupplyCause.SUPPLY_OK


def test_widening_the_staleness_multiple_moves_the_clock_and_is_reported():
    report = diagnose(
        roster=[roster("NVDA", "scalp", standing_horizon="scalp")],
        observations={"NVDA": mark("NVDA", minutes_before_end=10)},
        staleness_multiple=10.0,
    )
    assert report["staleness_multiple"] == 10.0
    assert sleeve(report, "scalp")["max_observation_age_seconds"] == 1200.0
    assert sleeve(report, "scalp")["symbols"][0]["cause"] == SupplyCause.SUPPLY_OK


# --- conditions unmet, replayed from the live code's own thresholds --------


def test_replayed_gates_carry_the_measured_value_and_the_threshold_it_met():
    evaluated, failed = replay_gates(mark("AMD"), horizon="short", venue="US")
    gates = {gate["gate"]: gate for gate in evaluated}
    assert gates["min_daily_turnover"]["value"] == 2_000_000_000.0
    assert gates["min_daily_turnover"]["threshold"] == 50_000_000.0
    assert gates["max_spread_bps"]["threshold"] == 40.0
    assert not failed


def test_a_venue_scaled_floor_is_used_rather_than_the_us_calibrated_number():
    """ASX liquidity is a fraction of the US tape; the same floor would starve it."""
    au, _ = replay_gates(mark("BHP"), horizon="short", venue="AU")
    us, _ = replay_gates(mark("BHP"), horizon="short", venue="US")
    au_floor = next(g for g in au if g["gate"] == "min_daily_turnover")["threshold"]
    us_floor = next(g for g in us if g["gate"] == "min_daily_turnover")["threshold"]
    assert au_floor < us_floor


def test_the_eligibility_screens_price_and_leveraged_etf_rejections_are_replayed():
    """Both are determined by persisted data, so neither may surface as SUPPLY_OK."""
    report = diagnose(
        roster=[roster("PENNY", "short"), roster("TQQQ", "short", leveraged_etf_blocked=True)],
        observations={
            # Keep turnover above the floor so the price gate is the only failure.
            "PENNY": mark("PENNY", last=2.0, avg_volume_20d=100_000_000.0),
            "TQQQ": mark("TQQQ"),
        },
        penny_stock_max_price=5.0,
    )
    rows = {row["symbol"]: row for row in sleeve(report, "short")["symbols"]}
    assert rows["PENNY"]["cause"] == SupplyCause.CONDITIONS_UNMET
    assert [g["gate"] for g in rows["PENNY"]["failed_gates"]] == ["penny_stock_floor"]
    assert rows["TQQQ"]["cause"] == SupplyCause.CONDITIONS_UNMET
    assert [g["gate"] for g in rows["TQQQ"]["failed_gates"]] == ["leveraged_etf_allowed"]


def test_an_unsupplied_threshold_skips_its_gate_rather_than_assuming_a_default():
    evaluated, _ = replay_gates(mark("PENNY", last=2.0), horizon="short")
    assert "penny_stock_floor" not in {gate["gate"] for gate in evaluated}


def test_rsi_hard_bound_rejection_is_reported_only_for_the_books_that_have_one():
    report = diagnose(
        roster=[
            roster("NVDA", "scalp", standing_horizon="scalp"),
            roster("AMD", "short"),
        ],
        observations={"NVDA": mark("NVDA", rsi_14=92.0), "AMD": mark("AMD", rsi_14=92.0)},
    )
    scalp_row = sleeve(report, "scalp")["symbols"][0]
    assert scalp_row["cause"] == SupplyCause.CONDITIONS_UNMET
    assert [g["gate"] for g in scalp_row["failed_gates"]] == ["rsi_hard_max"]
    assert sleeve(report, "short")["symbols"][0]["cause"] == SupplyCause.SUPPLY_OK


# --- the diagnostic never claims more than it measured ---------------------


def test_supply_ok_means_reached_the_gates_and_the_unreplayable_ones_are_listed():
    report = diagnose(
        roster=[roster("SPY", "medium", standing_horizon="medium")],
        observations={"SPY": mark("SPY")},
    )
    row = sleeve(report, "medium")["symbols"][0]
    assert row["cause"] == SupplyCause.SUPPLY_OK
    assert row["reason"] == "reached_non_replayable_gates"
    not_replayable = {gate["gate"] for gate in sleeve(report, "medium")["gates_not_replayable"]}
    assert {
        "entry_probability_floor",
        "regime_allowlist",
        "pre_cio_risk_verdict",
        "cio_entry_plan",
        "execution_validator",
        "trading_halt",
    } <= not_replayable
    assert (
        "not evidence that an entry was taken"
        in (report["cause_definitions"][SupplyCause.SUPPLY_OK])
    )


def test_a_sleeve_with_no_funnel_events_is_unobserved_rather_than_skipped():
    report = diagnose(roster=[roster("AMD", "short")], observations={"AMD": mark("AMD")})
    assert sleeve(report, "short")["pipeline_observation"] == "UNOBSERVED"
    assert sleeve(report, "short")["pipeline_stages"] == []


def test_one_supplied_candidate_keeps_a_sleeve_from_being_called_starved():
    """Sleeve roll-up asks whether the book was supplied, not what most rows did."""
    report = diagnose(
        roster=[roster(sym, "short") for sym in ("A", "B", "C")],
        observations={"A": mark("A"), "B": mark("B", spread_bps=900.0)},
    )
    row = sleeve(report, "short")
    assert row["cause"] == SupplyCause.SUPPLY_OK
    assert row["supplied_count"] == 1 and row["candidate_count"] == 3
    assert row["cause_counts"] == {
        SupplyCause.CONDITIONS_UNMET: 1,
        SupplyCause.DATA_MISSING: 1,
        SupplyCause.SUPPLY_OK: 1,
    }


def test_a_pipeline_symbol_with_no_roster_row_is_surfaced_rather_than_dropped():
    report = diagnose(
        roster=[roster("AMD", "short")],
        observations={"AMD": mark("AMD")},
        pipeline_events=[{"symbol": "GHOST", "horizon": "short", "stage": "universe"}],
    )
    assert report["pipeline_symbols_without_roster_row"] == ["GHOST"]


def test_truncated_reads_add_an_explicit_warning_against_reading_the_counts():
    report = diagnose(
        roster=[roster("AMD", "short")],
        observations={},
        truncated={"observations": True, "roster": True, "pipeline_events": True},
    )
    text = " ".join(report["limitations"])
    assert "DATA_MISSING by truncation" in text
    assert "candidate counts are partial" in text
    assert report["truncated"]["observations"] is True


# --- reproducibility and input validation ----------------------------------


def test_the_same_inputs_replay_to_a_byte_identical_report():
    """`now` and the bounds are arguments, so nothing in the output reads a clock."""
    args = {
        "roster": [roster("AMD", "short"), roster("SPY", "medium", standing_horizon="medium")],
        "observations": {"AMD": mark("AMD", spread_bps=900.0), "SPY": mark("SPY")},
        "pipeline_events": [{"symbol": "AMD", "horizon": "short", "stage": "quant_view"}],
    }
    assert diagnose(**args) == diagnose(**args)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"period_start": END, "period_end": START},
        {"staleness_multiple": 0.0},
        {"staleness_multiple": -1.0},
    ],
)
def test_bad_bounds_or_clock_multiples_are_rejected_instead_of_silently_normalised(kwargs):
    with pytest.raises(ValueError):
        diagnose(roster=[roster("AMD", "short")], **kwargs)


def test_a_roster_row_edited_after_the_period_is_flagged_as_not_describing_it():
    result = diagnose_symbol(
        roster("AMD", "short", updated_at=END + timedelta(days=2)),
        mark("AMD"),
        period_start=START,
        period_end=END,
    )
    assert result.detail["roster_row_mutated_after_period"] is True


# --- the database path reads, and only reads -------------------------------


@pytest.mark.asyncio
async def test_the_report_reads_real_rows_separates_causes_and_writes_nothing():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    settings = Settings(app_env="test")
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        # Timestamps are explicit: a row whose server default lands after the
        # period under test would read as created-after-period, which is a
        # property of the fixture rather than of the diagnostic.
        filed = START - timedelta(days=30)
        nominated = {"status": "active", "source": "seed", "created_at": filed, "updated_at": filed}
        session.add_all(
            [
                # NVDA is a standing scalp name on the default US allowlist.
                WatchlistSymbol(id=uuid4(), symbol="NVDA", horizon="scalp", **nominated),
                WatchlistSymbol(id=uuid4(), symbol="SPY", horizon="medium", **nominated),
                # ZZZT is in no membership pool and neither static allowlist,
                # so the runtime entry universe can never see it.
                WatchlistSymbol(id=uuid4(), symbol="ZZZT", horizon="short", **nominated),
                WatchlistSymbol(
                    id=uuid4(),
                    symbol="META",
                    horizon="day",
                    **{**nominated, "status": "paused"},
                ),
                MarketSnapshot(
                    id=uuid4(),
                    symbol="SPY",
                    as_of=END - timedelta(minutes=5),
                    provider="test",
                    last=600.0,
                    avg_volume_20d=60_000_000.0,
                    spread_bps=1.0,
                    rsi_14=58.0,
                    quality_score=0.95,
                ),
                MarketSnapshot(
                    id=uuid4(),
                    symbol="SPY",
                    as_of=END - timedelta(hours=6),
                    provider="test",
                    last=590.0,
                    avg_volume_20d=60_000_000.0,
                    spread_bps=1.0,
                    quality_score=0.95,
                ),
                SystemEvent(
                    id=uuid4(),
                    level="info",
                    event_type="entry_funnel",
                    message="horizon:PASS:observed_population",
                    context={
                        "stage": "horizon",
                        "status": "PASS",
                        "reason": "observed_population",
                        "horizon": "medium",
                        "symbol": "SPY",
                    },
                    created_at=END - timedelta(minutes=5),
                ),
            ]
        )
        await session.commit()

        before = {
            table: (await session.execute(select(func.count()).select_from(table))).scalar_one()
            for table in (WatchlistSymbol, MarketSnapshot, SystemEvent)
        }

        report = await sleeve_supply_report(
            session, start=START, end=END, now=END, settings=settings
        )

        assert report["read_only"] is True
        assert report["version"] == "sleeve_supply_v1"
        assert report["generated_at"] == END.isoformat()
        assert [row["sleeve"] for row in report["sleeves"]] == list(SLEEVES)
        assert report["truncated"] == {
            "roster": False,
            "observations": False,
            "pipeline_events": False,
        }

        # SPY: two in-period marks, the newest one used, every gate replayed.
        medium = sleeve(report, "medium")
        assert medium["cause"] == SupplyCause.SUPPLY_OK
        spy = medium["symbols"][0]
        assert spy["observation_count"] == 2 and spy["observation_age_seconds"] == 300.0
        assert medium["pipeline_observation"] == "OBSERVED"
        assert medium["pipeline_stages"][0]["event_count"] == 1

        # The other three sleeves each fail for their own reason, read from
        # real rows rather than supplied as test fixtures to the pure layer.
        scalp = sleeve(report, "scalp")["symbols"][0]
        assert (scalp["symbol"], scalp["cause"]) == ("NVDA", SupplyCause.DATA_MISSING)
        assert scalp["reason"] == "no_market_observation_in_period"
        day = sleeve(report, "day")["symbols"][0]
        assert (day["cause"], day["reason"]) == (
            SupplyCause.CANDIDATE_ABSENT,
            "roster_status_paused",
        )
        short = sleeve(report, "short")["symbols"][0]
        assert (short["symbol"], short["cause"], short["reason"]) == (
            "ZZZT",
            SupplyCause.CANDIDATE_ABSENT,
            "not_in_entry_allowlist_for_venue",
        )

        # Reading the same bounds twice returns the same report, and the read
        # left no new rows behind in any table it touched.
        again = await sleeve_supply_report(
            session, start=START, end=END, now=END, settings=settings
        )
        assert again == report
        after = {
            table: (await session.execute(select(func.count()).select_from(table))).scalar_one()
            for table in (WatchlistSymbol, MarketSnapshot, SystemEvent)
        }
        assert after == before
    await engine.dispose()


@pytest.mark.asyncio
async def test_dynamic_roster_promotions_are_entry_allowlisted_beyond_static_env():
    """Universe-manager promotions must not file as allowlist-absent.

    ``UniverseService.entry_universe`` — what the funnel and the execution
    validator actually gate on — is ``active roster ∩ curated membership`` in
    dynamic mode, which is wider than the static env allowlist. The report
    used to measure against the static list and filed live candidates as
    ``not_in_entry_allowlist_for_venue``.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    settings = Settings(app_env="test")
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        filed = START - timedelta(days=30)
        session.add_all(
            [
                # PLTR sits in the curated US membership pool but is NOT on the
                # static TRADE_ALLOWLIST; its active roster row promotes it.
                WatchlistSymbol(
                    id=uuid4(),
                    symbol="PLTR",
                    horizon="short",
                    status="active",
                    source="universe_manager",
                    created_at=filed,
                    updated_at=filed,
                ),
            ]
        )
        await session.commit()

        report = await sleeve_supply_report(
            session, start=START, end=END, now=END, settings=settings
        )
        short = sleeve(report, "short")
        pltr = next(s for s in short["symbols"] if s["symbol"] == "PLTR")
        assert pltr["cause"] != SupplyCause.CANDIDATE_ABSENT
        # No market observation exists in the period, so the honest verdict is
        # DATA_MISSING — the allowlist no longer eats the candidate first.
        assert (pltr["cause"], pltr["reason"]) == (
            SupplyCause.DATA_MISSING,
            "no_market_observation_in_period",
        )
    await engine.dispose()


def test_the_endpoint_serves_the_report_and_refuses_bad_bounds_with_400():
    """Wiring check: a GET reaches the diagnostic and errors stay client errors."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.performance import router
    from app.core.database import get_db_session

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def _prepare() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(_prepare())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    api = FastAPI()
    api.include_router(router)
    api.dependency_overrides[get_db_session] = _session
    with TestClient(api) as client:
        ok = client.get(
            "/performance/sleeve-supply",
            params={"period_start": START.isoformat(), "period_end": END.isoformat()},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["read_only"] is True
        assert [row["sleeve"] for row in body["sleeves"]] == list(SLEEVES)
        assert all(row["cause"] == SupplyCause.CANDIDATE_ABSENT for row in body["sleeves"])

        reversed_bounds = client.get(
            "/performance/sleeve-supply",
            params={"period_start": END.isoformat(), "period_end": START.isoformat()},
        )
        assert reversed_bounds.status_code == 400
        assert "reversed_bounds" in reversed_bounds.json()["detail"]

        naive = client.get(
            "/performance/sleeve-supply",
            params={"period_start": "2026-10-15T00:00:00", "period_end": "2026-10-15T20:00:00"},
        )
        assert naive.status_code == 400
        assert "naive_bound" in naive.json()["detail"]

        out_of_range = client.get(
            "/performance/sleeve-supply",
            params={
                "period_start": START.isoformat(),
                "period_end": END.isoformat(),
                "staleness_multiple": 0,
            },
        )
        assert out_of_range.status_code == 422
    asyncio.run(engine.dispose())


@pytest.mark.asyncio
async def test_naive_bounds_and_out_of_range_limits_are_refused():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    settings = Settings(app_env="test")
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        with pytest.raises(ValueError, match="naive_bound"):
            await sleeve_supply_report(
                session, start=START.replace(tzinfo=None), end=END, settings=settings
            )
        with pytest.raises(ValueError, match="reversed_bounds"):
            await sleeve_supply_report(session, start=END, end=START, settings=settings)
        with pytest.raises(ValueError, match="staleness_multiple"):
            await sleeve_supply_report(
                session, start=START, end=END, staleness_multiple=0.0, settings=settings
            )
        with pytest.raises(ValueError, match="roster_limit"):
            await sleeve_supply_report(
                session, start=START, end=END, roster_limit=0, settings=settings
            )
        with pytest.raises(ValueError, match="observation_limit"):
            await sleeve_supply_report(
                session, start=START, end=END, observation_limit=10**9, settings=settings
            )
    await engine.dispose()
