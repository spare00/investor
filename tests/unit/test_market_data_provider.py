"""Tests for market data provider selection (stub / IBKR)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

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


async def test_ibkr_session_snapshot_supplies_scalp_filter_inputs(monkeypatch) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.normalize import normalize_market_quote
    from app.universe.tape_focus import select_setup_symbols

    provider = IbkrMarketDataProvider(Settings(_env_file=None))
    contract = SimpleNamespace(symbol="NVDA", currency="USD")
    snapshot = SimpleNamespace(
        contract=contract,
        last=105,
        open=102,
        high=106,
        low=101,
        close=100,
        bid=104.99,
        ask=105.01,
        volume=5000,
        marketDataType=1,
    )
    ib = SimpleNamespace(reqTickersAsync=AsyncMock(return_value=[snapshot]))
    monkeypatch.setattr(provider, "_qualify", AsyncMock(return_value=contract))
    regular = datetime(2026, 11, 23, 15, tzinfo=UTC)
    premarket = datetime(2026, 11, 23, 14, tzinfo=UTC)

    async def collect(now):
        return (
            await provider._fetch_quotes_inner(
                ib, object, ["NVDA"], con_ids=None, now=now, venue="US", ticker_timeout=15
            )
        )[0]

    quote = await collect(regular)
    assert (quote.open, quote.high, quote.low) == (102, 106, 101)
    assert quote.gap_pct == pytest.approx(2.0)
    assert select_setup_symbols(
        [normalize_market_quote(quote)],
        horizon_by_symbol={"NVDA": "scalp"},
        holdings=[],
        limit=10,
        regime="RISK_ON",
    ) == ["NVDA"]
    quote = await collect(premarket)
    assert (quote.open, quote.high, quote.low, quote.gap_pct) == (None, None, None, None)
    assert quote.premarket_change_pct == pytest.approx(5.0)
