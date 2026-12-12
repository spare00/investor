"""News collectors — stub, NewsAPI and IBKR Gateway provider adapters."""

from __future__ import annotations

import asyncio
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
    if provider_name == "ibkr":
        return IbkrNewsProvider(settings=settings)
    return StubNewsProvider()


# --- IBKR Gateway news ---------------------------------------------------------

# Process-local IBKR news session (own clientId; shared across fetches).
_IBKR_NEWS_IB: object | None = None
_IBKR_NEWS_LOCK = asyncio.Lock()
# News provider codes the account is entitled to (discovered once per process)
# and the conId lookups that made them news-queryable.
_IBKR_NEWS_CODES: list[str] | None = None
_IBKR_NEWS_CON_IDS: dict[str, int] = {}

_IBKR_NEWS_SOURCES = {
    "BRFG": "Briefing.com General Market Columns",
    "BRFUPDN": "Briefing.com Analyst Actions",
    "DJNL": "Dow Jones Newswires",
    "DJ": "Dow Jones Newswires",
    "BRF": "Briefing.com",
    "REU": "Reuters News",
}

# Briefing headlines arrive with a story-metadata prefix like "{A:800015:L:en}!".
_IBKR_NEWS_PREFIX = re.compile(r"^\{[^}]*\}\s*!?\s*")


class IbkrNewsProvider:
    """Broker-consolidated professional news via the IB Gateway the app runs on.

    The paper account is already entitled to newswires (Briefing.com General /
    Analyst Actions, Dow Jones Newswires here), so news needs no new vendor or
    key — just ``reqNewsProviders`` plus per-conId ``reqHistoricalNews``. Every
    failure degrades to an empty list: missing news returns the MI analyst to
    the no-news state, never to a fabricated story.
    """

    name = "ibkr"

    def __init__(self, *, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    async def _ensure_connected(self) -> object | None:
        """Return a connected readonly IB client, or None on failure."""
        global _IBKR_NEWS_IB
        settings = self.settings
        async with _IBKR_NEWS_LOCK:
            if _IBKR_NEWS_IB is not None and _news_ib_is_connected(_IBKR_NEWS_IB):
                return _IBKR_NEWS_IB
            try:
                from ib_async import IB
            except ImportError:
                logger.error("ib_async_not_installed")
                return None

            if _IBKR_NEWS_IB is not None:
                try:
                    _IBKR_NEWS_IB.disconnect()  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
                _IBKR_NEWS_IB = None

            host = settings.ibkr_host
            port = int(settings.ibkr_port)
            client_id = int(settings.ibkr_news_client_id)
            timeout = max(5, int(settings.provider_request_timeout_seconds))
            ib = IB()
            try:
                await ib.connectAsync(
                    host, port, clientId=client_id, readonly=True, timeout=timeout
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "ibkr_news_connect_failed", host=host, port=port, error=str(exc)[:160]
                )
                return None
            if not ib.isConnected():
                logger.warning("ibkr_news_not_connected", host=host, port=port)
                return None
            _IBKR_NEWS_IB = ib
            logger.info("ibkr_news_connected", host=host, port=port, client_id=client_id)
            return ib

    @classmethod
    async def disconnect(cls) -> None:
        """Drop the shared news session (tests / broker disconnect)."""
        global _IBKR_NEWS_IB
        async with _IBKR_NEWS_LOCK:
            if _IBKR_NEWS_IB is not None:
                try:
                    _IBKR_NEWS_IB.disconnect()  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
                _IBKR_NEWS_IB = None

    async def _provider_codes(self, ib: object) -> list[str]:
        global _IBKR_NEWS_CODES
        override = str(self.settings.ibkr_news_provider_codes or "").strip().upper()
        if override:
            return [code for code in re.split(r"[+,\s]+", override) if code]
        if _IBKR_NEWS_CODES is not None:
            return list(_IBKR_NEWS_CODES)
        try:
            providers = await ib.reqNewsProvidersAsync()  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            logger.warning("ibkr_news_providers_failed", error=str(exc)[:160])
            return []
        codes = [str(p.code) for p in providers or [] if getattr(p, "code", "")]
        if not codes:
            logger.error(
                "ibkr_news_providers_empty",
                hint="no subscribed news feeds on this account; see IBKR market data subscriptions",
            )
            return []
        _IBKR_NEWS_CODES = codes
        logger.info("ibkr_news_providers", codes=codes)
        return list(codes)

    async def _con_id(self, ib: object, symbol: str) -> int | None:
        from app.market.venues import Venue, venue_for_symbol

        key = symbol.upper()
        cached = _IBKR_NEWS_CON_IDS.get(key)
        if cached:
            return cached
        try:
            from ib_async import Stock
        except ImportError:
            logger.error("ib_async_not_installed")
            return None
        if venue_for_symbol(symbol, self.settings) == Venue.AU:
            contract = Stock(key, "ASX", "AUD")
        else:
            contract = Stock(key, "SMART", "USD")
        try:
            qualified = await ib.qualifyContractsAsync(contract)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            logger.warning("ibkr_news_qualify_failed", symbol=key, error=str(exc)[:160])
            return None
        if not qualified:
            logger.info("ibkr_news_symbol_unqualified", symbol=key)
            return None
        con_id = int(getattr(qualified[0], "conId", 0) or 0)
        if con_id <= 0:
            return None
        _IBKR_NEWS_CON_IDS[key] = con_id
        return con_id

    def _to_raw(self, symbol: str, item: object) -> RawNewsItem | None:
        raw_headline = str(getattr(item, "headline", "") or "").strip()
        if not raw_headline:
            return None
        headline = _IBKR_NEWS_PREFIX.sub("", raw_headline).strip()
        if not headline:
            return None
        published = getattr(item, "time", None)
        if not isinstance(published, datetime):
            return None
        published = published if published.tzinfo else published.replace(tzinfo=UTC)
        published = published.astimezone(UTC)
        code = str(getattr(item, "providerCode", "") or "")
        article_id = str(getattr(item, "articleId", "") or "")
        return RawNewsItem(
            headline=headline,
            source=_IBKR_NEWS_SOURCES.get(code, code or "IBKR News"),
            published_at=published,
            provider=self.name,
            external_id=f"{code}:{article_id}" if article_id else None,
            symbols=[symbol.upper()],
            category="analyst_action" if code == "BRFUPDN" else "corporate",
            raw_payload={
                "provider_code": code,
                "article_id": article_id,
                "raw_headline": raw_headline,
            },
        )

    async def fetch_news(
        self,
        *,
        symbols: list[str] | None = None,
        since: datetime | None = None,
        limit: int = 50,
        settings: Settings | None = None,
    ) -> list[RawNewsItem]:
        cfg = settings or self.settings
        if not cfg.enable_external_data:
            return []
        if not cfg.enable_news_collection:
            return []
        syms = sorted({str(s).upper() for s in (symbols or []) if s})
        syms = syms[: max(1, int(cfg.ibkr_news_symbol_cap))]
        if not syms:
            return []
        ib = await self._ensure_connected()
        if ib is None:
            return []
        codes = await self._provider_codes(ib)
        if not codes:
            return []
        blob = "+".join(codes)
        per_symbol = max(1, int(cfg.ibkr_news_per_symbol))
        delay = max(0.0, float(cfg.ibkr_news_request_delay_seconds))
        since_text = ""
        if since:
            normalized = since if since.tzinfo else since.replace(tzinfo=UTC)
            since_text = normalized.astimezone(UTC).strftime("%Y%m%d-%H:%M:%S")
        collected: list[RawNewsItem] = []
        for index, sym in enumerate(syms):
            if index and delay:
                await asyncio.sleep(delay)
            con_id = await self._con_id(ib, sym)
            if not con_id:
                continue
            try:
                items = await ib.reqHistoricalNewsAsync(  # type: ignore[attr-defined]
                    con_id, blob, since_text, "", per_symbol, []
                )
            except Exception as exc:  # noqa: BLE001 — news is additive, never fail closed
                logger.warning("ibkr_news_symbol_failed", symbol=sym, error=str(exc)[:160])
                continue
            for item in items or []:
                mapped = self._to_raw(sym, item)
                if mapped is not None:
                    collected.append(mapped)
        by_key: dict[str, RawNewsItem] = {}
        for item in collected:
            key = item.external_id or f"{item.headline}|{item.published_at.isoformat()}"
            by_key.setdefault(key, item)
        ordered = sorted(by_key.values(), key=lambda x: x.published_at, reverse=True)
        return ordered[: max(1, int(limit))]


def _news_ib_is_connected(ib: object) -> bool:
    try:
        return bool(ib.isConnected())  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return False
