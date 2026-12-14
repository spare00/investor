"""IBKR Gateway news provider — mapping, bounds and honest degradation."""

from __future__ import annotations

from datetime import (
    UTC,
    date,  # noqa: F401 — ib_async uses date for str|date unions
    datetime,
    timedelta,
)
from types import SimpleNamespace
from typing import Any

import pytest

import app.collectors.news as news_mod
from app.collectors.news import IbkrNewsProvider, get_news_provider
from app.core.config import Settings
from app.providers.registry import IbkrNewsAdapter, resolve_news_provider

NOW = datetime(2026, 12, 12, 4, 0, tzinfo=UTC)


def _settings(**overrides: Any) -> Settings:
    base = dict(
        app_env="test",
        broker_provider="ibkr",
        broker_environment="paper",
        enable_broker_connection=True,
        enable_live_trading=False,
        ibkr_port=4002,
        news_provider="ibkr",
        enable_external_data=True,
        enable_news_collection=True,
        ibkr_news_request_delay_seconds=0.0,
    )
    base.update(overrides)
    return Settings(**base)


class FakeIB:
    """Stand-in for the shared IB session with recorded news calls."""

    def __init__(
        self,
        providers: list[SimpleNamespace] | None = None,
        headlines_by_symbol: dict[str, list[tuple[datetime, str, str, str]]] | None = None,
        unqualified: set[str] | None = None,
    ) -> None:
        self.providers = providers or [
            SimpleNamespace(code="BRFG", name="Briefing.com General"),
            SimpleNamespace(code="BRFUPDN", name="Briefing.com Analyst Actions"),
        ]
        self.headlines = headlines_by_symbol or {}
        self.unqualified = unqualified or set()
        self.news_calls: list[dict[str, Any]] = []
        self.con_ids: dict[str, int] = {}
        self.next_con_id = 900000

    def isConnected(self) -> bool:
        return True

    def disconnect(self) -> None:
        return None

    async def reqNewsProvidersAsync(self) -> list[SimpleNamespace]:
        return self.providers

    async def qualifyContractsAsync(self, contract: Any) -> list[Any]:
        symbol = contract.symbol.upper()
        if symbol in self.unqualified:
            return []
        if symbol not in self.con_ids:
            self.next_con_id += 1
            self.con_ids[symbol] = self.next_con_id
        contract.conId = self.con_ids[symbol]
        return [contract]

    async def reqHistoricalNewsAsync(
        self,
        con_id: int,
        provider_codes: str,
        start_date_time: str,
        end_date_time: str,
        total_results: int,
        options: list[Any],
    ) -> list[Any]:
        symbol = next((s for s, cid in self.con_ids.items() if cid == con_id), "")
        self.news_calls.append(
            {
                "con_id": con_id,
                "symbol": symbol,
                "codes": provider_codes,
                "start": start_date_time,
                "total": total_results,
            }
        )
        rows = self.headlines.get(symbol, [])
        from ib_async.objects import HistoricalNews

        return [
            HistoricalNews(time=row[0], providerCode=row[1], articleId=row[2], headline=row[3])
            for row in rows[:total_results]
        ]


@pytest.fixture(autouse=True)
def _reset_session_state():

    news_mod._IBKR_NEWS_IB = None
    news_mod._IBKR_NEWS_CODES = None
    news_mod._IBKR_NEWS_CON_IDS = {}
    yield
    news_mod._IBKR_NEWS_IB = None
    news_mod._IBKR_NEWS_CODES = None
    news_mod._IBKR_NEWS_CON_IDS = {}


@pytest.mark.asyncio
async def test_ibkr_news_maps_cleans_and_orders_headlines(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeIB(
        headlines_by_symbol={
            "NVDA": [
                (
                    NOW - timedelta(hours=1),
                    "BRFUPDN",
                    "art-2",
                    "{A:800015:L:en}!Canaccord initiated NVIDIA with Buy",
                ),
                (
                    NOW - timedelta(hours=2),
                    "BRFG",
                    "art-1",
                    "NVIDIA extends sell-off as delayed 10-Q lands",
                ),
            ],
            "SPY": [
                (
                    NOW - timedelta(minutes=30),
                    "BRFG",
                    "art-3",
                    "Index futures steady ahead of CPI",
                ),
            ],
        }
    )
    monkeypatch.setattr(news_mod, "_IBKR_NEWS_IB", fake)

    provider = IbkrNewsProvider(settings=_settings())
    items = await provider.fetch_news(symbols=["NVDA", "SPY"], limit=50)

    assert len(items) == 3
    # Newest first, regardless of fetch order.
    assert [i.headline.split()[0] for i in items] == ["Index", "Canaccord", "NVIDIA"]
    # Metadata prefix stripped, source resolved, provider recorded.
    first = items[1]
    assert first.headline == "Canaccord initiated NVIDIA with Buy"
    assert first.source == "Briefing.com Analyst Actions"
    assert first.provider == "ibkr"
    assert first.external_id == "BRFUPDN:art-2"
    assert first.symbols == ["NVDA"]
    assert first.category == "analyst_action"
    assert items[2].category == "corporate"
    # Both symbols queried through the joined entitled codes with bounded rows.
    assert {c["symbol"] for c in fake.news_calls} == {"NVDA", "SPY"}
    assert all(c["codes"] == "BRFG+BRFUPDN" for c in fake.news_calls)
    assert all(c["total"] == 8 for c in fake.news_calls)


@pytest.mark.asyncio
async def test_ibkr_news_respects_since_lookback_and_symbol_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeIB(headlines_by_symbol={})
    monkeypatch.setattr(news_mod, "_IBKR_NEWS_IB", fake)
    provider = IbkrNewsProvider(settings=_settings(ibkr_news_symbol_cap=3))
    since = datetime(2026, 12, 11, 14, 30, tzinfo=UTC)
    await provider.fetch_news(
        symbols=["A", "B", "C", "D", "E"],
        since=since,
        limit=50,
        settings=_settings(ibkr_news_symbol_cap=3),
    )
    assert len(fake.news_calls) == 3  # capped alphabetically
    assert all(c["start"] == "20261211-14:30:00" for c in fake.news_calls)


@pytest.mark.asyncio
async def test_ibkr_news_degrades_to_empty_not_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = IbkrNewsProvider(settings=_settings(enable_news_collection=False))
    assert await provider.fetch_news(symbols=["NVDA"]) == []

    # Unqualifiable symbols are skipped without aborting the batch.
    fake = FakeIB(headlines_by_symbol={"NVDA": []}, unqualified={"ZZZZ"})
    monkeypatch.setattr(news_mod, "_IBKR_NEWS_IB", fake)
    provider = IbkrNewsProvider(settings=_settings())
    items = await provider.fetch_news(symbols=["NVDA", "ZZZZ"])
    assert items == []
    assert {c["symbol"] for c in fake.news_calls} == {"NVDA"}

    # No entitled providers → honest empty result, no invented headlines.
    fake_empty = FakeIB(providers=[])
    monkeypatch.setattr(news_mod, "_IBKR_NEWS_IB", fake_empty)
    monkeypatch.setattr(news_mod, "_IBKR_NEWS_CODES", None)
    assert await provider.fetch_news(symbols=["NVDA"]) == []


@pytest.mark.asyncio
async def test_ibkr_news_gateway_down_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    class DownIB:
        def __init__(self) -> None:
            pass

        async def connectAsync(self, *args: object, **kwargs: object) -> None:
            raise ConnectionError("gateway down")

        def isConnected(self) -> bool:
            return False

    from ib_async import IB

    monkeypatch.setattr(IB, "connectAsync", DownIB.connectAsync)
    provider = IbkrNewsProvider(settings=_settings())
    assert await provider.fetch_news(symbols=["NVDA"]) == []


@pytest.mark.asyncio
async def test_ibkr_news_naive_publish_time_is_utc() -> None:
    naive = datetime(2026, 12, 12, 3, 15)  # no tzinfo, as IBKR returns them
    item = IbkrNewsProvider(settings=_settings())._to_raw(
        "NVDA", SimpleNamespace(headline="x", time=naive, providerCode="BRFG", articleId="a")
    )
    assert item is not None and item.published_at.tzinfo is not None


def test_get_news_provider_and_resolver_wiring() -> None:
    assert isinstance(get_news_provider(name="ibkr", settings=_settings()), IbkrNewsProvider)
    assert isinstance(
        get_news_provider(settings=_settings(news_provider="stub")), news_mod.StubNewsProvider
    )
    adapter = resolve_news_provider(_settings())
    assert isinstance(adapter, IbkrNewsAdapter)
    assert resolve_news_provider(_settings(news_provider="newsapi")).name == "newsapi"
    # Fixture mode (external data off) keeps the fixture provider.
    assert resolve_news_provider(_settings(enable_external_data=False)).name == "fixture"


@pytest.mark.asyncio
async def test_ibkr_news_adapter_gates_and_converts(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = IbkrNewsAdapter()

    # Flag off → DISABLED meta, no calls.
    items, meta = await adapter.fetch_news(
        symbols=["NVDA"], settings=_settings(enable_news_collection=False)
    )
    assert items == []
    assert meta.status.value == "disabled" or str(meta.status).lower() == "disabled"

    fake = FakeIB(
        headlines_by_symbol={
            "NVDA": [
                (NOW - timedelta(hours=1), "BRFG", "art-9", "NVIDIA sells off"),
            ]
        }
    )
    monkeypatch.setattr(news_mod, "_IBKR_NEWS_IB", fake)
    items, meta = await adapter.fetch_news(symbols=["NVDA"], settings=_settings())
    assert len(items) == 1
    assert items[0].news_id == "BRFG:art-9"
    assert items[0].source_name == "Briefing.com General Market Columns"
    assert items[0].provenance is not None
    assert items[0].provenance.provider_name == "ibkr"


@pytest.mark.asyncio
@pytest.mark.skipif(
    __import__("os").environ.get("RUN_IBKR_PAPER_SMOKE_TESTS", "").lower()
    not in {"1", "true", "yes"},
    reason="Opt-in: requires IB Gateway paper on IBKR_PORT",
)
async def test_ibkr_news_live_smoke_opt_in() -> None:
    """Live check: entitled providers and real headlines come back."""
    settings = _settings(
        ibkr_host=__import__("os").environ.get("IBKR_HOST", "127.0.0.1"),
        ibkr_port=int(__import__("os").environ.get("IBKR_PORT", "4002")),
    )
    provider = IbkrNewsProvider(settings=settings)
    try:
        items = await provider.fetch_news(
            symbols=["NVDA", "SPY"], limit=20, since=datetime.now(UTC) - timedelta(days=7)
        )
        assert items, "no headlines returned from entitled news feeds"
        assert all(item.provider == "ibkr" for item in items)
        assert all("{A:" not in item.headline for item in items)
    finally:
        await IbkrNewsProvider.disconnect()
