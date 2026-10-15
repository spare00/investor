"""Promote intraday NAV observations to completed market-session marks.

Daily metrics need one NAV per completed trading session, but a mixed US/AU
book has no single "end of day": each venue closes in its own local afternoon.
The policy here is a *combined regular-close observation*. For every calendar
date on which any tracked venue traded, the account's session is final once the
latest regular close among the venues that actually traded that date has
passed, plus a settling window for the valuation job to land. The mark is one
account-wide NAV observed at a known instant after every leg has stopped
printing — not a stitch of simultaneous per-venue EOD marks. An AU-only date is
marked after the ASX close; a US+AU date is marked after the NYSE close, with
the ASX leg long since shut and carried at its last price.

Nothing here invents a mark: a session with no observation inside its window is
reported as missing rather than filled, and an in-progress session is excluded
with its date named.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Any

import exchange_calendars as xcals
import pandas as pd

EquityPoint = tuple[datetime, float]

VENUE_CALENDARS: dict[str, str] = {"US": "XNYS", "AU": "XASX"}

POLICY = (
    "last NAV actually observed in [session_cutoff, session_cutoff + close_window], "
    "where session_cutoff is the latest regular close among the venues trading that "
    "calendar session date; a session is finalised only once cutoff + close_window <= now"
)


@lru_cache(maxsize=8)
def _calendar(code: str) -> Any:
    """Calendar objects are expensive to build; one per venue per process."""
    return xcals.get_calendar(code)


def _as_utc(value: datetime) -> datetime:
    """Naive timestamps are stored UTC by the valuation writer."""
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _resolve_venues(venues: Sequence[str]) -> tuple[str, ...]:
    resolved: list[str] = []
    for raw in venues:
        key = str(raw).strip().upper()
        if key not in VENUE_CALENDARS:
            raise ValueError(f"unknown_venue:{raw!r}")
        if key not in resolved:
            resolved.append(key)
    if not resolved:
        raise ValueError("venues_required")
    return tuple(resolved)


def _normalise_points(points: Sequence[tuple[datetime, float]]) -> list[EquityPoint]:
    out: list[EquityPoint] = []
    for observed_at, equity in points:
        if not isinstance(observed_at, datetime):
            raise ValueError(f"observation_timestamp_required:{observed_at!r}")
        nav = float(equity)
        if not math.isfinite(nav):
            raise ValueError(f"nonfinite_nav:{equity!r}")
        out.append((_as_utc(observed_at), nav))
    out.sort(key=lambda row: row[0])
    return out


def _session_cutoff(day: date, venues: tuple[str, ...]) -> tuple[datetime, list[str]] | None:
    """Latest regular close on ``day`` plus the venues that actually traded it."""
    ts = pd.Timestamp(day)
    cutoff: datetime | None = None
    open_venues: list[str] = []
    for venue in venues:
        cal = _calendar(VENUE_CALENDARS[venue])
        if not cal.is_session(ts):
            continue
        open_venues.append(venue)
        close = _as_utc(cal.session_close(ts).to_pydatetime())
        if cutoff is None or close > cutoff:
            cutoff = close
    if cutoff is None:
        return None
    return cutoff, open_venues


def _union_sessions(
    observations: Sequence[EquityPoint],
    venues: tuple[str, ...],
    now_utc: datetime,
) -> tuple[list[tuple[date, datetime, list[str]]], date | None, date | None]:
    """Union-of-venues sessions over the observed UTC span, padded one day each side.

    The padding covers marks that land on the far side of UTC midnight from
    their own close (a Friday NYSE close observed on UTC Saturday) and a session
    that finalised after the last observation. Weekends and holidays are never
    invented: only dates the calendars call sessions are returned.
    """
    if not observations:
        return [], None, None
    scan_start = observations[0][0].date() - timedelta(days=1)
    scan_end = min(observations[-1][0].date() + timedelta(days=1), now_utc.date())
    sessions: list[tuple[date, datetime, list[str]]] = []
    day = scan_start
    while day <= scan_end:
        found = _session_cutoff(day, venues)
        if found is not None:
            sessions.append((day, found[0], found[1]))
        day += timedelta(days=1)
    return sessions, scan_start, scan_end


def _last_in_window(
    observations: Sequence[EquityPoint],
    times: Sequence[datetime],
    start: datetime,
    end: datetime,
    limit: datetime | None,
) -> EquityPoint | None:
    """Last observation in the inclusive ``[start, end]`` window, strictly before ``limit``."""
    lo = bisect_left(times, start)
    hi = bisect_right(times, end)
    if limit is not None:
        hi = min(hi, bisect_left(times, limit))
    if hi <= lo:
        return None
    return observations[hi - 1]


def completed_session_marks(
    points: Sequence[tuple[datetime, float]],
    *,
    now: datetime,
    venues: tuple[str, ...] = ("US", "AU"),
    close_window: timedelta = timedelta(minutes=30),
) -> dict[str, Any]:
    """Select one observed NAV per completed combined-close session.

    Returns ``{"points": [EquityPoint, ...], "metadata": {...}}`` where each
    point keeps the timestamp the NAV was actually observed at — the cutoff is
    reported alongside it in metadata rather than substituted for it — and the
    metadata is JSON-safe.
    """
    if close_window <= timedelta(0):
        raise ValueError(f"close_window_must_be_positive:{close_window!r}")
    if now.tzinfo is None:
        raise ValueError("now_must_be_timezone_aware")
    now_utc = now.astimezone(UTC)
    resolved = _resolve_venues(venues)
    observations = _normalise_points(points)
    times = [row[0] for row in observations]

    sessions, scan_start, scan_end = _union_sessions(observations, resolved, now_utc)
    selected: list[EquityPoint] = []
    selected_dates: list[date] = []
    detail: list[dict[str, Any]] = []
    missing: list[date] = []
    in_progress: list[date] = []
    for index, (session_date, cutoff, open_venues) in enumerate(sessions):
        if cutoff + close_window > now_utc:
            # Still trading, or inside the settling window: not yet a mark.
            in_progress.append(session_date)
            continue
        # A window wide enough to reach the next session must still stop short
        # of it; the next session's own mark is never borrowed backwards.
        limit = None
        if index + 1 < len(sessions):
            next_date, _, next_venues = sessions[index + 1]
            limit = min(
                _as_utc(
                    _calendar(VENUE_CALENDARS[venue])
                    .session_open(pd.Timestamp(next_date))
                    .to_pydatetime()
                )
                for venue in next_venues
            )
        mark = _last_in_window(observations, times, cutoff, cutoff + close_window, limit)
        if mark is None:
            missing.append(session_date)
            continue
        selected.append(mark)
        selected_dates.append(session_date)
        detail.append(
            {
                "session_date": session_date.isoformat(),
                "cutoff": cutoff.isoformat(),
                "observed_at": mark[0].isoformat(),
                "equity": mark[1],
                "venues_open": list(open_venues),
            }
        )

    blocking: list[date] = []
    if len(selected_dates) >= 2:
        # Sessions before the first mark are simply range the account had not
        # been observed over yet; only holes inside the covered span make a
        # daily return series non-contiguous.
        first, last = selected_dates[0], selected_dates[-1]
        blocking = [day for day in missing if first < day < last]
        eligible = not blocking
        reason = None if eligible else "missing_sessions_inside_observed_span"
    else:
        eligible = False
        reason = "fewer_than_two_completed_sessions"

    metadata: dict[str, Any] = {
        "policy": POLICY,
        "policy_name": "combined_regular_close",
        "policy_note": (
            "a mixed-venue account is marked once per calendar session date at the latest "
            "regular close among the venues trading that date, not once per venue EOD"
        ),
        "calendars": {venue: VENUE_CALENDARS[venue] for venue in resolved},
        "venues": list(resolved),
        "close_window_seconds": close_window.total_seconds(),
        "now": now_utc.isoformat(),
        "scan_start": scan_start.isoformat() if scan_start else None,
        "scan_end": scan_end.isoformat() if scan_end else None,
        "observation_count": len(observations),
        "session_count": len(sessions),
        "selected_count": len(selected),
        "sessions": detail,
        "missing_session_dates": [day.isoformat() for day in missing],
        "excluded_in_progress_session_dates": [day.isoformat() for day in in_progress],
        "annualization_eligible": eligible,
        "annualization_blocked_by": [day.isoformat() for day in blocking],
        "annualization_blocked_reason": reason,
        "fill_policy": "none",
    }
    return {"points": selected, "metadata": metadata}
