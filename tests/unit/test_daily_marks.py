"""Daily metric sampling must never treat minute marks as daily returns."""

from datetime import UTC, datetime

from app.performance.daily_marks import completed_daily_marks


def test_daily_marks_keep_last_completed_mark_and_exclude_current_day() -> None:
    points = [
        (datetime(2026, 10, 12, 1, 0, tzinfo=UTC), 100.0),
        (datetime(2026, 10, 12, 4, 0, tzinfo=UTC), 101.0),
        (datetime(2026, 10, 13, 3, 0, tzinfo=UTC), 102.0),
        (datetime(2026, 10, 14, 1, 0, tzinfo=UTC), 103.0),
    ]
    result = completed_daily_marks(
        points,
        timezone_name="Australia/Brisbane",
        now=datetime(2026, 10, 14, 6, 0, tzinfo=UTC),
    )
    assert result == [points[1], points[2]]
