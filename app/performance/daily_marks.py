"""Turn intraday equity observations into an explicit daily metric series."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from app.performance.returns import EquityPoint


def completed_daily_marks(
    points: Sequence[EquityPoint],
    *,
    timezone_name: str,
    now: datetime,
) -> list[EquityPoint]:
    """Use the last mark of each completed local day.

    Charts may display intraday observations, but applying daily annualisation
    to those observations is invalid. The current local day remains an
    explicitly in-progress mark and is excluded from all daily metrics until a
    later completed-session policy can promote it.
    """
    zone = ZoneInfo(timezone_name)
    now_local_date = now.astimezone(zone).date()
    last_by_day: dict[date, EquityPoint] = {}
    for observed_at, equity in sorted(points, key=lambda row: row[0]):
        at = observed_at.astimezone(UTC) if observed_at.tzinfo else observed_at.replace(tzinfo=UTC)
        local_day = at.astimezone(zone).date()
        if local_day >= now_local_date:
            continue
        last_by_day[local_day] = (at, equity)
    return [last_by_day[day] for day in sorted(last_by_day)]
