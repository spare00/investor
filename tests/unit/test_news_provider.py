"""Company news reaches the canonical event path with real provenance."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx

from app.core.config import Settings
from app.events.market_events import build_market_events
from app.providers.registry import resolve_news_provider


async def test_newsapi_leadership_headline_becomes_a_reanalysis_event(monkeypatch):
    now = datetime.now(UTC)
    published = now - timedelta(minutes=5)
    request = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "status": "ok",
                "articles": [
                    {
                        "title": "Nvidia board reinstates Jensen Huang as CEO",
                        "url": "https://example.com/nvidia",
                        "source": {"name": "Example Wire"},
                        "publishedAt": published.isoformat(),
                    },
                    {
                        "title": "Unrelated company appoints new CEO",
                        "url": "https://example.com/unrelated",
                        "source": {"name": "Example Wire"},
                        "publishedAt": published.isoformat(),
                    },
                ],
            },
        )
    )
    client = AsyncMock()
    client.__aenter__.return_value.get = request
    monkeypatch.setattr("app.collectors.news.httpx.AsyncClient", lambda **_: client)
    settings = Settings(
        _env_file=None,
        enable_external_data=True,
        enable_news_collection=True,
        news_provider="newsapi",
        news_api_key="test-key",
    )
    news, meta = await resolve_news_provider(settings).fetch_news(
        symbols=["NVDA"], since=now - timedelta(minutes=15), settings=settings
    )
    assert len(news) == 1
    assert news[0].symbols == ["NVDA"]
    assert news[0].importance == "high"
    assert meta.provider_name == "newsapi"
    assert "Nvidia" in request.await_args.kwargs["params"]["q"]
    events = build_market_events(
        news=news, filings=[], economic=[], premarket=[], conflicts=[], stale_symbols=[]
    )
    assert events[0]["requires_reanalysis"] is True


async def test_paper_external_run_with_news_disabled_gets_no_canned_headlines():
    settings = Settings(_env_file=None, enable_external_data=True, enable_news_collection=False)
    news, meta = await resolve_news_provider(settings).fetch_news(
        symbols=["NVDA"], settings=settings
    )
    assert news == []
    assert meta.status.value == "disabled"
