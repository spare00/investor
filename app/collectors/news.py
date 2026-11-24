"""News collectors — stub and HTTP-ready provider adapters."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import httpx

from app.collectors.base import NewsProvider, RawNewsItem
from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_COMPANY_NAMES = {
    "AAPL": "Apple",
    "AMD": "Advanced Micro Devices",
    "AMZN": "Amazon",
    "AVGO": "Broadcom",
    "GOOGL": "Alphabet",
    "META": "Meta Platforms",
    "MSFT": "Microsoft",
    "NVDA": "Nvidia",
    "ORCL": "Oracle",
    "PLTR": "Palantir",
    "TSLA": "Tesla",
}


class StubNewsProvider:
    """Deterministic offline news for tests and paper dry-runs."""

    name = "stub"

    def __init__(self, items: list[RawNewsItem] | None = None) -> None:
        self._items = items

    async def fetch_news(
        self,
        *,
        symbols: list[str] | None = None,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[RawNewsItem]:
        now = datetime.now(UTC)
        default = self._items or [
            RawNewsItem(
                headline="Fed officials signal patience on rate cuts",
                source="Reuters",
                published_at=now - timedelta(minutes=45),
                provider=self.name,
                external_id="stub-fed-1",
                symbols=["SPY", "QQQ"],
                category="fed",
                url="https://example.com/fed-patience",
            ),
            RawNewsItem(
                headline="Megacap tech leads premarket gains",
                source="Bloomberg",
                published_at=now - timedelta(minutes=30),
                provider=self.name,
                external_id="stub-tech-1",
                symbols=["NVDA", "MSFT", "AAPL", "QQQ"],
                category="corporate",
            ),
            RawNewsItem(
                headline="Fed officials signal patience on rate cuts",
                source="AP",
                published_at=now - timedelta(minutes=40),
                provider=self.name,
                external_id="stub-fed-dup",
                symbols=["SPY"],
                category="fed",
            ),
            RawNewsItem(
                headline="BHP lifts iron ore guidance on China demand",
                source="AFR",
                published_at=now - timedelta(minutes=25),
                provider=self.name,
                external_id="stub-asx-bhp-1",
                symbols=["BHP", "VAS"],
                category="guidance",
                url="https://example.com/bhp-guidance",
            ),
            RawNewsItem(
                headline="ASX banks steady ahead of RBA decision",
                source="AAP",
                published_at=now - timedelta(minutes=20),
                provider=self.name,
                external_id="stub-asx-banks-1",
                symbols=["CBA", "VAS", "IOZ"],
                category="macro",
            ),
        ]
        filtered = default
        if symbols:
            symset = {s.upper() for s in symbols}
            # AU-only universes should not inherit US megacap stubs.
            filtered = [
                i
                for i in filtered
                if not i.symbols or symset.intersection(s.upper() for s in i.symbols)
            ]
        if since:
            filtered = [i for i in filtered if i.published_at >= since]
        return filtered[:limit]


class NewsAPIProvider:
    """Recent English-language symbol news from NewsAPI."""

    name = "newsapi"

    def __init__(self, api_key: str | None = None, *, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        secret = self.settings.news_api_key
        self.api_key = api_key or (secret.get_secret_value() if secret else None)

    async def fetch_news(
        self,
        *,
        symbols: list[str] | None = None,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[RawNewsItem]:
        if not self.api_key:
            raise RuntimeError("newsapi_missing_key")
        tickers = [
            symbol
            for symbol in dict.fromkeys(symbols or [])
            if re.fullmatch(r"[A-Z][A-Z0-9.\-]{1,11}", symbol)
        ]
        parts: list[str] = []
        for symbol in tickers:
            names = [_COMPANY_NAMES[symbol], symbol] if symbol in _COMPANY_NAMES else [symbol]
            part = " OR ".join(f'"{name}"' for name in names)
            if len(" OR ".join([*parts, part])) > 500:
                break
            parts.append(part)
        if not parts or limit <= 0:
            return []
        now = datetime.now(UTC)
        cutoff = since or (now - timedelta(hours=12))
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=UTC)
        async with httpx.AsyncClient(
            timeout=self.settings.provider_request_timeout_seconds
        ) as client:
            response = await client.get(
                "https://newsapi.org/v2/everything",
                headers={"X-Api-Key": self.api_key},
                params={
                    "q": " OR ".join(parts),
                    "searchIn": "title,description",
                    "from": cutoff.astimezone(UTC).isoformat(),
                    "language": "en",
                    "sortBy": "publishedAt",
                    "pageSize": min(limit, 100),
                },
            )
        if response.is_error:
            raise RuntimeError(f"newsapi_http_{response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise RuntimeError("newsapi_invalid_response")
        items = []
        for article in payload.get("articles") or []:
            if not isinstance(article, dict):
                continue
            headline = str(article.get("title") or "").strip()
            url = str(article.get("url") or "")
            source = article.get("source")
            if (
                not headline
                or not url.startswith(("https://", "http://"))
                or not isinstance(source, dict)
            ):
                continue
            try:
                published = datetime.fromisoformat(str(article.get("publishedAt") or ""))
            except ValueError:
                continue
            if published.tzinfo is None or not cutoff <= published <= now:
                continue
            description = str(article.get("description") or "")
            content = f"{headline} {description}"
            matched = [
                symbol
                for symbol in tickers
                if re.search(rf"\b{re.escape(symbol)}\b", content)
                or (
                    symbol in _COMPANY_NAMES
                    and re.search(rf"\b{re.escape(_COMPANY_NAMES[symbol])}\b", content, re.I)
                )
            ]
            if not matched:
                continue
            leadership = bool(
                re.search(
                    r"\b(?:CEO|chief executive)\b.*\b(?:reinstat\w*|return\w*|resign\w*|appoint\w*)\b"
                    r"|\b(?:reinstat\w*|return\w*|resign\w*|appoint\w*)\b.*\b(?:CEO|chief executive)\b",
                    headline,
                    re.I,
                )
            )
            items.append(
                RawNewsItem(
                    headline=headline[:500],
                    source=str(source.get("name") or "NewsAPI")[:100],
                    published_at=published,
                    provider=self.name,
                    external_id=sha256(url.encode()).hexdigest(),
                    url=url,
                    symbols=matched,
                    category="leadership" if leadership else "corporate",
                    raw_payload={"importance": "high"} if leadership else {},
                )
            )
        return items[:limit]


def get_news_provider(name: str | None = None, *, settings: Settings | None = None) -> NewsProvider:
    settings = settings or get_settings()
    provider_name = (name or settings.news_provider).lower()
    if provider_name == "newsapi":
        return NewsAPIProvider(settings=settings)
    return StubNewsProvider()
