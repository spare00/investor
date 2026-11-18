"""Tests for market data provider selection (stub / IBKR)."""

from __future__ import annotations

from unittest.mock import patch

from app.collectors.market_data import (
    IbkrMarketDataProvider,
    StubMarketDataProvider,
    get_market_data_provider,
)
from app.core.config import Settings


def test_get_market_data_provider_uses_ibkr_when_enabled() -> None:
    with (
        patch(
            "app.collectors.market_data.get_settings",
            return_value=Settings(
                enable_external_data=True,
                enable_market_data_collection=True,
                market_data_provider="ibkr",
                broker_provider="ibkr",
                enable_broker_orders=False,
                enable_automated_execution=False,
            ),
        ),
        patch(
            "app.market.live_prices.requires_live_market_prices",
            return_value=False,
        ),
    ):
        provider = get_market_data_provider()
    assert isinstance(provider, IbkrMarketDataProvider)


def test_get_market_data_provider_falls_back_to_stub_when_disabled() -> None:
    with (
        patch(
            "app.collectors.market_data.get_settings",
            return_value=Settings(
                enable_external_data=False,
                enable_market_data_collection=False,
                enable_broker_orders=False,
                enable_automated_execution=False,
                market_data_provider="ibkr",
            ),
        ),
        patch(
            "app.market.live_prices.requires_live_market_prices",
            return_value=False,
        ),
    ):
        provider = get_market_data_provider()
    assert isinstance(provider, StubMarketDataProvider)


def test_get_market_data_provider_forces_ibkr_when_live_required() -> None:
    with (
        patch(
            "app.collectors.market_data.get_settings",
            return_value=Settings(
                enable_external_data=True,
                enable_market_data_collection=True,
                market_data_provider="stub",
                broker_provider="ibkr",
                enable_broker_orders=True,
                enable_automated_execution=True,
            ),
        ),
        patch(
            "app.market.live_prices.requires_live_market_prices",
            return_value=True,
        ),
    ):
        provider = get_market_data_provider()
    assert isinstance(provider, IbkrMarketDataProvider)


async def test_snapshot_waits_for_ibkr_completion_window(monkeypatch) -> None:
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    settings = Settings(
        _env_file=None, enable_external_data=True, enable_market_data_collection=True
    )
    provider = IbkrMarketDataProvider(settings)
    contract = SimpleNamespace(symbol="VAS", conId=123, currency="AUD", primaryExchange="ASX")
    ticker = SimpleNamespace(
        contract=contract,
        last=100,
        bid=99,
        ask=101,
        volume=5000,
        close=99,
        marketDataType=1,
        time=datetime.now(UTC),
    )
    ib = SimpleNamespace(reqTickersAsync=AsyncMock(return_value=[ticker]))
    monkeypatch.setattr(provider, "_ensure_connected", AsyncMock(return_value=ib))
    monkeypatch.setattr(provider, "_qualify", AsyncMock(return_value=contract))
    original = asyncio.wait_for
    timeouts = []

    async def wait_for(coro, timeout):
        timeouts.append(timeout)
        return await original(coro, timeout)

    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    quotes = await provider.fetch_quotes(["VAS"], venue="AU")
    assert quotes[0].last == 100
    assert quotes[0].raw_payload["market_data_type"] == 1
    assert all(t > 11 for t in timeouts)
