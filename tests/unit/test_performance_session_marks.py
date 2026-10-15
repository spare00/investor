"""Completed-session NAV sampling for a mixed US/AU book.

These tests run against the real exchange_calendars schedules (XNYS / XASX) so
holidays, early closes and DST come from calendar data rather than hard-coded
UTC offsets. Cutoffs are derived from the calendars and then asserted in
*market local* time, which is what the policy is actually written in.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd
import pytest

from app.performance.session_marks import completed_session_marks

ET = ZoneInfo("America/New_York")
SYD = ZoneInfo("Australia/Sydney")
BNE = ZoneInfo("Australia/Brisbane")

XNYS = xcals.get_calendar("XNYS")
XASX = xcals.get_calendar("XASX")

MINUTE = timedelta(minutes=1)


def close_of(calendar, day: date) -> datetime:
    """Regular close of ``day`` on ``calendar``, in UTC."""
    return calendar.session_close(pd.Timestamp(day)).to_pydatetime().astimezone(UTC)


def session_dates(metadata: dict) -> list[str]:
    return [row["session_date"] for row in metadata["sessions"]]


# --- cutoff is the latest regular close of the venues that actually traded ---


def test_us_only_session_marks_after_nyse_close() -> None:
    # Australia Day (observed Mon 2025-01-27): ASX shut, NYSE trading.
    day = date(2025, 1, 27)
    assert XNYS.is_session(pd.Timestamp(day))
    assert not XASX.is_session(pd.Timestamp(day))
    cutoff = close_of(XNYS, day)
    assert cutoff.astimezone(ET).hour == 16

    result = completed_session_marks(
        [
            (cutoff - 5 * MINUTE, 100.0),
            (cutoff + MINUTE, 101.0),
            (cutoff + 20 * MINUTE, 102.0),
            (cutoff + 45 * MINUTE, 999.0),
        ],
        now=cutoff + timedelta(hours=2),
    )

    assert result["points"] == [(cutoff + 20 * MINUTE, 102.0)]
    session = result["metadata"]["sessions"][0]
    assert session["session_date"] == "2025-01-27"
    assert session["venues_open"] == ["US"]
    assert session["cutoff"] == cutoff.isoformat()
    # The observation keeps its own timestamp; the cutoff is reported, not substituted.
    assert session["observed_at"] == (cutoff + 20 * MINUTE).isoformat()


def test_au_only_session_marks_after_asx_close() -> None:
    # US Thanksgiving 2025-11-27: NYSE shut, ASX trading.
    day = date(2025, 11, 27)
    assert not XNYS.is_session(pd.Timestamp(day))
    assert XASX.is_session(pd.Timestamp(day))
    cutoff = close_of(XASX, day)
    assert cutoff.astimezone(SYD).hour == 16

    result = completed_session_marks(
        [(cutoff - MINUTE, 50.0), (cutoff + 10 * MINUTE, 51.0)],
        now=cutoff + timedelta(hours=1),
    )

    assert result["points"] == [(cutoff + 10 * MINUTE, 51.0)]
    assert result["metadata"]["sessions"][0]["venues_open"] == ["AU"]


def test_mixed_session_waits_for_the_later_close_even_on_an_early_close_day() -> None:
    # Black Friday 2025-11-28: NYSE early close 13:00 ET, ASX a normal session.
    day = date(2025, 11, 28)
    us_close = close_of(XNYS, day)
    au_close = close_of(XASX, day)
    assert us_close.astimezone(ET).hour == 13  # early close, honoured by the calendar
    assert au_close < us_close

    result = completed_session_marks(
        [
            # Already a valid AU end-of-day print, but the US leg is still open.
            (au_close + 10 * MINUTE, 200.0),
            (us_close + 5 * MINUTE, 210.0),
        ],
        now=us_close + timedelta(hours=1),
    )

    assert result["points"] == [(us_close + 5 * MINUTE, 210.0)]
    session = result["metadata"]["sessions"][0]
    assert session["session_date"] == "2025-11-28"
    assert session["venues_open"] == ["US", "AU"]
    assert session["cutoff"] == us_close.isoformat()
    # The AU-only session the day before had no mark of its own.
    assert "2025-11-27" in result["metadata"]["missing_session_dates"]


@pytest.mark.parametrize(
    ("venue", "calendar", "zone", "winter", "summer"),
    [
        ("US", XNYS, ET, date(2025, 1, 6), date(2025, 7, 1)),
        ("AU", XASX, SYD, date(2025, 7, 1), date(2025, 1, 6)),
    ],
)
def test_cutoff_follows_local_close_across_dst(
    venue: str, calendar, zone: ZoneInfo, winter: date, summer: date
) -> None:
    cutoffs = []
    for day in (winter, summer):
        cutoff = close_of(calendar, day)
        result = completed_session_marks(
            [(cutoff + MINUTE, 10.0)],
            now=cutoff + timedelta(hours=1),
            venues=(venue,),
        )
        reported = datetime.fromisoformat(result["metadata"]["sessions"][0]["cutoff"])
        assert reported == cutoff
        assert reported.astimezone(zone).hour == 16
        cutoffs.append(reported)
    # Same local close, different UTC instant: the offset moved, the policy did not.
    assert cutoffs[0].hour != cutoffs[1].hour


def test_date_closed_on_both_venues_is_not_a_session_at_all() -> None:
    # Christmas 2025-12-25: NYSE and ASX both shut.
    assert not XNYS.is_session(pd.Timestamp(date(2025, 12, 25)))
    assert not XASX.is_session(pd.Timestamp(date(2025, 12, 25)))
    eve = close_of(XNYS, date(2025, 12, 24))
    boxing = close_of(XNYS, date(2025, 12, 26))

    result = completed_session_marks(
        [(eve + MINUTE, 300.0), (boxing + MINUTE, 301.0)],
        now=boxing + timedelta(hours=2),
    )
    meta = result["metadata"]

    reported = set(
        session_dates(meta)
        + meta["missing_session_dates"]
        + meta["excluded_in_progress_session_dates"]
    )
    assert "2025-12-25" not in reported
    # No weekend is ever invented either.
    assert all(date.fromisoformat(day).weekday() < 5 for day in reported)
    # Boxing Day is an ASX holiday, so that date is a US-only session.
    assert meta["sessions"][-1]["venues_open"] == ["US"]


# --- window selection ---


def test_utc_saturday_observation_still_marks_the_friday_session() -> None:
    friday = date(2025, 1, 3)
    cutoff = close_of(XNYS, friday)
    observed = cutoff + timedelta(hours=3, minutes=30)
    assert observed.astimezone(UTC).date() == date(2025, 1, 4)  # UTC Saturday
    assert observed.astimezone(UTC).weekday() == 5

    result = completed_session_marks(
        [(observed, 400.0)],
        now=observed + timedelta(hours=3),
        close_window=timedelta(hours=5),
    )

    assert result["points"] == [(observed, 400.0)]
    session = result["metadata"]["sessions"][0]
    assert session["session_date"] == "2025-01-03"
    assert session["observed_at"] == observed.isoformat()


def test_pre_close_only_marks_leave_the_session_missing() -> None:
    day = date(2025, 1, 6)
    cutoff = close_of(XNYS, day)

    result = completed_session_marks(
        [(cutoff - timedelta(hours=2), 500.0), (cutoff - MINUTE, 501.0)],
        now=cutoff + timedelta(hours=2),
        venues=("US",),
    )

    assert result["points"] == []
    assert result["metadata"]["missing_session_dates"] == ["2025-01-06"]
    assert result["metadata"]["selected_count"] == 0


def test_mark_after_the_window_leaves_the_session_missing() -> None:
    day = date(2025, 1, 6)
    cutoff = close_of(XNYS, day)

    result = completed_session_marks(
        [(cutoff + timedelta(minutes=31), 502.0)],
        now=cutoff + timedelta(hours=2),
        venues=("US",),
    )

    assert result["points"] == []
    assert result["metadata"]["missing_session_dates"] == ["2025-01-06"]


def test_window_boundaries_are_inclusive() -> None:
    day = date(2025, 1, 6)
    cutoff = close_of(XNYS, day)
    window = timedelta(minutes=30)

    at_cutoff = completed_session_marks(
        [(cutoff, 600.0)], now=cutoff + timedelta(hours=2), venues=("US",)
    )
    at_edge = completed_session_marks(
        [(cutoff + window, 601.0)], now=cutoff + timedelta(hours=2), venues=("US",)
    )

    assert at_cutoff["points"] == [(cutoff, 600.0)]
    assert at_edge["points"] == [(cutoff + window, 601.0)]


def test_wide_window_never_borrows_the_next_sessions_mark() -> None:
    monday, tuesday = date(2025, 1, 6), date(2025, 1, 7)
    mon_cutoff = close_of(XNYS, monday)
    tue_cutoff = close_of(XNYS, tuesday)
    mon_mark = mon_cutoff + 10 * MINUTE
    tue_mark = tue_cutoff + timedelta(hours=1)

    result = completed_session_marks(
        [(mon_mark, 700.0), (tue_mark, 701.0)],
        now=datetime(2025, 1, 9, 12, tzinfo=UTC),
        close_window=timedelta(hours=36),
    )
    meta = result["metadata"]

    assert result["points"] == [(mon_mark, 700.0), (tue_mark, 701.0)]
    assert session_dates(meta) == ["2025-01-06", "2025-01-07"]
    assert meta["missing_session_dates"] == []


# --- completion gating ---


def test_in_progress_session_is_excluded_with_its_date_named() -> None:
    day = date(2025, 1, 6)
    cutoff = close_of(XNYS, day)

    result = completed_session_marks(
        [(cutoff + 5 * MINUTE, 800.0)],
        now=cutoff + 10 * MINUTE,  # inside the 30 minute settling window
        venues=("US",),
    )
    meta = result["metadata"]

    assert result["points"] == []
    assert meta["excluded_in_progress_session_dates"] == ["2025-01-06"]
    assert meta["missing_session_dates"] == []


def test_completed_us_session_is_usable_before_operator_midnight() -> None:
    day = date(2025, 1, 3)
    cutoff = close_of(XNYS, day)
    now = cutoff + timedelta(minutes=35)
    # The operator (Brisbane) is already on the next calendar day; a local-day
    # policy would hold this mark back for most of another day.
    assert now.astimezone(BNE).date() == date(2025, 1, 4)

    result = completed_session_marks([(cutoff + 5 * MINUTE, 900.0)], now=now)

    assert result["points"] == [(cutoff + 5 * MINUTE, 900.0)]
    assert session_dates(result["metadata"]) == ["2025-01-03"]


def test_marks_after_now_are_never_selected() -> None:
    cutoff = close_of(XNYS, date(2025, 1, 6))
    future = close_of(XNYS, date(2025, 1, 7)) + 5 * MINUTE

    result = completed_session_marks(
        [(cutoff + 5 * MINUTE, 1000.0), (future, 1001.0)],
        now=cutoff + timedelta(minutes=35),
        venues=("US",),
    )

    assert result["points"] == [(cutoff + 5 * MINUTE, 1000.0)]
    assert "2025-01-07" not in session_dates(result["metadata"])


# --- annualization eligibility ---


def test_contiguous_completed_sessions_are_annualizable() -> None:
    days = [date(2025, 1, 6), date(2025, 1, 7), date(2025, 1, 8)]
    marks = [(close_of(XNYS, day) + 5 * MINUTE, 100.0 + i) for i, day in enumerate(days)]

    result = completed_session_marks(
        marks, now=datetime(2025, 1, 9, 12, tzinfo=UTC), venues=("US",)
    )
    meta = result["metadata"]

    assert len(result["points"]) == 3
    assert meta["annualization_eligible"] is True
    assert meta["annualization_blocked_reason"] is None
    assert meta["annualization_blocked_by"] == []


def test_missing_internal_session_disables_annualization() -> None:
    marks = [
        (close_of(XNYS, date(2025, 1, 13)) + 5 * MINUTE, 100.0),
        (close_of(XNYS, date(2025, 1, 14)) + 5 * MINUTE, 101.0),
        # 2025-01-15 never observed inside its window.
        (close_of(XNYS, date(2025, 1, 16)) + 5 * MINUTE, 103.0),
    ]

    result = completed_session_marks(
        marks, now=datetime(2025, 1, 17, 12, tzinfo=UTC), venues=("US",)
    )
    meta = result["metadata"]

    assert len(result["points"]) == 3
    assert "2025-01-15" in meta["missing_session_dates"]
    assert meta["annualization_eligible"] is False
    assert meta["annualization_blocked_by"] == ["2025-01-15"]
    assert meta["annualization_blocked_reason"] == "missing_sessions_inside_observed_span"


def test_uncovered_leading_session_does_not_block_annualization() -> None:
    marks = [
        (close_of(XNYS, date(2025, 1, 15)) + 5 * MINUTE, 100.0),
        (close_of(XNYS, date(2025, 1, 16)) + 5 * MINUTE, 101.0),
    ]

    result = completed_session_marks(
        marks, now=datetime(2025, 1, 17, 12, tzinfo=UTC), venues=("US",)
    )
    meta = result["metadata"]

    # The scan reaches back one day, so the unobserved 7th is reported...
    assert meta["missing_session_dates"] == ["2025-01-14"]
    # ...but it sits before the first mark, so the covered span is still contiguous.
    assert meta["annualization_eligible"] is True
    assert meta["annualization_blocked_by"] == []


def test_single_session_is_not_annualizable() -> None:
    cutoff = close_of(XNYS, date(2025, 1, 6))

    result = completed_session_marks(
        [(cutoff + 5 * MINUTE, 100.0)], now=cutoff + timedelta(hours=2), venues=("US",)
    )

    assert result["metadata"]["annualization_eligible"] is False
    assert result["metadata"]["annualization_blocked_reason"] == "fewer_than_two_completed_sessions"


# --- metadata and input handling ---


def test_metadata_is_json_safe_and_states_the_policy() -> None:
    cutoff = close_of(XNYS, date(2025, 1, 6))
    result = completed_session_marks(
        [(cutoff + 5 * MINUTE, 100.0)], now=cutoff + timedelta(hours=2)
    )
    meta = result["metadata"]

    json.dumps(meta)  # no datetimes, dates or sets leak into the payload
    assert "regular close" in meta["policy"]
    assert meta["policy_name"] == "combined_regular_close"
    assert meta["calendars"] == {"US": "XNYS", "AU": "XASX"}
    assert meta["venues"] == ["US", "AU"]
    assert meta["close_window_seconds"] == 1800.0
    assert meta["observation_count"] == 1
    assert meta["selected_count"] == 1
    assert meta["fill_policy"] == "none"
    assert meta["now"] == (cutoff + timedelta(hours=2)).isoformat()


def test_empty_input_reports_nothing_rather_than_failing() -> None:
    result = completed_session_marks([], now=datetime(2025, 1, 6, 12, tzinfo=UTC))
    meta = result["metadata"]

    assert result["points"] == []
    assert meta["observation_count"] == 0
    assert meta["sessions"] == []
    assert meta["missing_session_dates"] == []
    assert meta["scan_start"] is None
    assert meta["annualization_eligible"] is False


def test_naive_observations_are_read_as_utc() -> None:
    cutoff = close_of(XNYS, date(2025, 1, 6))
    naive = (cutoff + 5 * MINUTE).replace(tzinfo=None)

    result = completed_session_marks(
        [(naive, 100.0)], now=cutoff + timedelta(hours=2), venues=("US",)
    )

    assert result["points"] == [(cutoff + 5 * MINUTE, 100.0)]


def test_unsorted_input_still_selects_the_last_mark_in_the_window() -> None:
    cutoff = close_of(XNYS, date(2025, 1, 6))

    result = completed_session_marks(
        [(cutoff + 20 * MINUTE, 102.0), (cutoff + MINUTE, 101.0)],
        now=cutoff + timedelta(hours=2),
        venues=("US",),
    )

    assert result["points"] == [(cutoff + 20 * MINUTE, 102.0)]


@pytest.mark.parametrize("window", [timedelta(0), timedelta(minutes=-1)])
def test_non_positive_window_is_rejected(window: timedelta) -> None:
    with pytest.raises(ValueError, match="close_window_must_be_positive"):
        completed_session_marks([], now=datetime(2025, 1, 6, 12, tzinfo=UTC), close_window=window)


def test_unknown_venue_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown_venue"):
        completed_session_marks([], now=datetime(2025, 1, 6, 12, tzinfo=UTC), venues=("US", "JP"))


def test_empty_venues_is_rejected() -> None:
    with pytest.raises(ValueError, match="venues_required"):
        completed_session_marks([], now=datetime(2025, 1, 6, 12, tzinfo=UTC), venues=())


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError, match="now_must_be_timezone_aware"):
        completed_session_marks([], now=datetime(2025, 1, 6, 12))


def test_reference_clock_is_explicit_and_can_be_replayed() -> None:
    result = completed_session_marks([], now=datetime(2027, 1, 4, tzinfo=UTC))
    assert result["metadata"]["now"] == "2027-01-04T00:00:00+00:00"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_nav_is_rejected(value: float) -> None:
    cutoff = close_of(XNYS, date(2025, 1, 6))
    with pytest.raises(ValueError, match="nonfinite_nav"):
        completed_session_marks([(cutoff, value)], now=cutoff + timedelta(hours=2))
