"""Requested date ranges must not replace the actual valuation observation span."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.performance.drawdown import max_drawdown
from app.performance.service import PerformanceService
from app.performance.types import MetricStatus


def service_with_curve(curve: list[tuple[datetime, float]]) -> PerformanceService:
    svc = PerformanceService(AsyncMock(spec=AsyncSession), settings=Settings(app_env="test"))
    svc._equity_curve = AsyncMock(return_value=curve)
    svc._benchmark_alignment = AsyncMock(return_value=None)
    return svc


@pytest.mark.asyncio
async def test_cagr_uses_observed_span_instead_of_requested_window() -> None:
    start = datetime(2024, 1, 2, tzinfo=UTC)
    end = start + timedelta(days=365)
    svc = service_with_curve([(start, 100.0), (end, 110.0)])
    result = await svc.risk_summary(start - timedelta(days=300), end + timedelta(days=100))
    metric = result["cagr"]
    assert metric.value == pytest.approx(1.1 ** (365.25 / 365) - 1)
    assert metric.period_start == start
    assert metric.period_end == end
    assert result["observed_start"] == start.isoformat()
    assert result["observed_end"] == end.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [[], [100.0]])
async def test_cagr_is_unavailable_without_two_distinct_observations(values: list[float]) -> None:
    start = datetime(2024, 1, 2, tzinfo=UTC)
    svc = service_with_curve([(start, value) for value in values])
    result = await svc.risk_summary(start, start + timedelta(days=365))
    assert result["cagr"].value is None
    assert result["cagr"].status == MetricStatus.INSUFFICIENT_DATA


@pytest.mark.asyncio
async def test_daily_and_intraday_drawdowns_use_separate_observations() -> None:
    start = datetime(2024, 1, 2, tzinfo=UTC)
    curve = [
        (start, 100.0),
        (start + timedelta(days=1), 120.0),
        (start + timedelta(days=1, hours=1), 60.0),
        (start + timedelta(days=1, hours=2), 110.0),
        (start + timedelta(days=2), 99.0),
        (datetime.now(UTC), 55.0),  # Today's uncompleted mark belongs only to intraday.
    ]
    svc = service_with_curve(curve)
    end = datetime.now(UTC)
    result = await svc.drawdowns(start, end)
    assert result["max_drawdown"].value == pytest.approx(-0.1)
    assert result["intraday_max_drawdown"].value == pytest.approx(55 / 120 - 1)
    assert result["current_drawdown"].value == pytest.approx(-0.1)
    assert result["intraday_current_drawdown"].value == pytest.approx(55 / 120 - 1)
    assert result["intraday_observation_count"] == 6
    risk = await svc.risk_summary(start, end)
    assert risk["max_drawdown"].value == pytest.approx(-0.1)
    assert risk["intraday_max_drawdown"].value == result["intraday_max_drawdown"].value
    assert risk["observation_count"] == 2


def test_observed_monotonic_curve_has_zero_drawdown() -> None:
    start = datetime(2024, 1, 2, tzinfo=UTC)
    result = max_drawdown([(start, 100.0), (start + timedelta(days=1), 110.0)])
    assert result.value == 0.0
    assert result.status == MetricStatus.AVAILABLE
    assert max_drawdown([(start, 100.0)]).value is None
