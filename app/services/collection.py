"""Orchestrate premarket-style data collection, normalize, and persist."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.collectors.earnings import get_earnings_provider
from app.collectors.macro_data import get_macro_data_provider
from app.collectors.market_data import get_market_data_provider
from app.collectors.news import get_news_provider
from app.collectors.sec_filings import get_sec_filings_provider
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.normalize import (
    NormalizedMacroSnapshot,
    NormalizedMarketSnapshot,
    NormalizedNews,
    aggregate_data_quality,
    normalize_macro,
    normalize_market_quote,
    normalize_news_item,
)
from app.services.universe import EligibilityResult, evaluate_symbol_eligibility
from app.storage.repositories import (
    MacroSnapshotRepository,
    MarketSnapshotRepository,
    NewsRepository,
    SystemEventRepository,
)

logger = get_logger(__name__)


@dataclass(slots=True)
class CollectionBundle:
    workflow_id: UUID
    collected_at: datetime
    news: list[NormalizedNews] = field(default_factory=list)
    markets: list[NormalizedMarketSnapshot] = field(default_factory=list)
    macro: NormalizedMacroSnapshot | None = None
    earnings: list[dict[str, Any]] = field(default_factory=list)
    filings: list[dict[str, Any]] = field(default_factory=list)
    eligibility: list[EligibilityResult] = field(default_factory=list)
    aggregate_quality: float = 0.0
    errors: list[str] = field(default_factory=list)
    session_history: dict[str, list[Any]] = field(default_factory=dict)

    @property
    def fail_closed(self) -> bool:
        """True when data is too weak to take new risk."""
        if self.errors:
            return True
        if self.macro is None:
            return True
        if not self.markets:
            return True
        if self.aggregate_quality < 0.6:
            return True
        return False


class DataCollectionService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings | None = None,
        persist: bool = True,
        persist_markets: bool | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.persist = persist
        # Market prints feed decision-eval density; default on even when news/macro skip DB.
        self.persist_markets = persist if persist_markets is None else persist_markets
        self.news_repo = NewsRepository(session)
        self.market_repo = MarketSnapshotRepository(session)
        self.macro_repo = MacroSnapshotRepository(session)
        self.events = SystemEventRepository(session)

    async def collect_premarket(
        self,
        *,
        symbols: list[str] | None = None,
        news_symbols: list[str] | None = None,
        workflow_id: UUID | None = None,
        horizon_by_symbol: dict[str, str] | None = None,
        venue: str | None = None,
    ) -> CollectionBundle:
        wf = workflow_id or uuid4()
        now = datetime.now(UTC)
        universe = symbols or list(self.settings.trade_allowlist)
        horizons = {k.upper(): v for k, v in (horizon_by_symbol or {}).items()}
        bundle = CollectionBundle(workflow_id=wf, collected_at=now)

        try:
            from app.universe.horizons import news_lookback_minutes_for_symbols

            lookback = news_lookback_minutes_for_symbols(
                horizons,
                default_minutes=int(self.settings.intraday_news_lookback_minutes),
            )
            since = now - timedelta(minutes=lookback)
            real_news = (
                self.settings.enable_external_data
                and self.settings.enable_news_collection
                # Any real provider counts, not just NewsAPI (IBKR Gateway news
                # is the standing source here).
                and self.settings.news_provider.lower() not in {"stub", "fixture"}
            )
            raw_news = (
                await get_news_provider(settings=self.settings).fetch_news(
                    symbols=news_symbols or universe, limit=100, since=since
                )
                if real_news or not self.settings.enable_external_data
                else []
            )
            seen: set[str] = set()
            for raw in raw_news:
                norm = normalize_news_item(raw, collected_at=now, now=now, seen_hashes=seen)
                bundle.news.append(norm)
                if (self.persist or real_news) and not norm.is_duplicate:
                    await self.news_repo.upsert_normalized(norm)
        except Exception as exc:  # noqa: BLE001 — record and fail closed
            msg = f"news_collection_failed: {exc}"
            bundle.errors.append(msg)
            logger.exception("news_collection_failed", workflow_id=str(wf))
            if self.persist:
                await self.events.record(
                    level="error",
                    event_type="collector_news_error",
                    message=msg,
                    workflow_id=wf,
                )

        try:
            raw_quotes = await get_market_data_provider().fetch_quotes(universe, venue=venue)
            for raw_quote in raw_quotes:
                quote = normalize_market_quote(raw_quote, now=now)
                bundle.markets.append(quote)
        except Exception as exc:  # noqa: BLE001
            msg = f"market_collection_failed: {exc}"
            bundle.errors.append(msg)
            logger.exception("market_collection_failed", workflow_id=str(wf))
            if self.persist:
                await self.events.record(
                    level="error",
                    event_type="collector_market_error",
                    message=msg,
                    workflow_id=wf,
                )

        # Session history + derived indicators must land before persistence and
        # eligibility so stored rows and risk gates see measured inputs.
        await self._attach_session_history(bundle, universe)

        for quote in bundle.markets:
            if self.persist_markets:
                await self.market_repo.add(quote)
            bundle.eligibility.append(
                evaluate_symbol_eligibility(
                    quote,
                    settings=self.settings,
                    horizon=horizons.get(quote.symbol.upper()),
                    # Authoritative here; venue_for_symbol cannot tell which
                    # side of a dual listing (BHP, CBA) this quote came from.
                    venue=str(venue) if venue else None,
                )
            )

        try:
            raw_macro = await get_macro_data_provider().fetch_macro()
            bundle.macro = normalize_macro(raw_macro, now=now)
            if self.persist and bundle.macro is not None:
                await self.macro_repo.add(bundle.macro)
        except Exception as exc:  # noqa: BLE001
            msg = f"macro_collection_failed: {exc}"
            bundle.errors.append(msg)
            logger.exception("macro_collection_failed", workflow_id=str(wf))
            if self.persist:
                await self.events.record(
                    level="error",
                    event_type="collector_macro_error",
                    message=msg,
                    workflow_id=wf,
                )

        try:
            earnings = await get_earnings_provider().fetch_earnings(universe)
            bundle.earnings = [
                {
                    "symbol": e.symbol,
                    "report_date": e.report_date.isoformat(),
                    "period": e.period,
                    "eps_actual": e.eps_actual,
                    "eps_estimate": e.eps_estimate,
                    "provider": e.provider,
                }
                for e in earnings
            ]
            filings = await get_sec_filings_provider().fetch_filings(universe)
            bundle.filings = [
                {
                    "symbol": f.symbol,
                    "filed_at": f.filed_at.isoformat(),
                    "form_type": f.form_type,
                    "title": f.title,
                    "provider": f.provider,
                }
                for f in filings
            ]
        except Exception as exc:  # noqa: BLE001
            msg = f"fundamentals_collection_failed: {exc}"
            bundle.errors.append(msg)
            logger.exception("fundamentals_collection_failed", workflow_id=str(wf))

        news_scores = [n.quality_score for n in bundle.news if not n.is_duplicate]
        market_scores = [m.quality_score for m in bundle.markets]
        macro_score = bundle.macro.quality_score if bundle.macro else None
        bundle.aggregate_quality = aggregate_data_quality(news_scores, market_scores, macro_score)

        # Never collect stub/fixture prints when the live/order path is on.
        from app.market.live_prices import is_simulation_price_provider, requires_live_market_prices

        if requires_live_market_prices(self.settings):
            if any(is_simulation_price_provider(m.provider) for m in bundle.markets):
                msg = "stub_quotes_blocked_while_live_prices_required"
                bundle.errors.append(msg)
                logger.error(msg, workflow_id=str(wf), markets=len(bundle.markets))
            if not bundle.markets:
                msg = "live_market_quotes_missing"
                bundle.errors.append(msg)
                logger.error(msg, workflow_id=str(wf))

        if bundle.fail_closed and self.persist:
            await self.events.record(
                level="warning",
                event_type="collection_fail_closed",
                message="Premarket collection quality insufficient for new risk",
                context={
                    "aggregate_quality": bundle.aggregate_quality,
                    "errors": bundle.errors,
                    "markets": len(bundle.markets),
                    "news": len(bundle.news),
                },
                workflow_id=wf,
            )

        logger.info(
            "premarket_collection_complete",
            workflow_id=str(wf),
            news=len(bundle.news),
            markets=len(bundle.markets),
            quality=bundle.aggregate_quality,
            fail_closed=bundle.fail_closed,
        )
        return bundle

    async def _attach_session_history(self, bundle: CollectionBundle, universe: list[str]) -> None:
        """Load recent session prints so Quant can see multi-day split-buy boxes.

        Also derives the daily-bar indicators the IBKR quote feed omits
        (``avg_volume_20d``, ``rsi_14``, ``atr_14``, ``sma_20/50/200``) from
        the same stored prints, so persistence and eligibility see measured
        inputs instead of structural ``None``s (see ``docs/sleeve_supply.md``).
        """
        from app.market.indicators import INDICATOR_SESSIONS, enrich_market_snapshots
        from app.universe.accumulation import (
            collapse_snapshots_to_sessions,
            session_date_for,
            session_print_from_row,
            upsert_session,
        )

        now = bundle.collected_at
        history: dict[str, list[Any]] = {}
        indicator_prints: dict[str, list[Any]] = {}
        try:
            # sma_200 needs a long window; the accumulation overlay slices its
            # own short window from the same rows.
            since = now - timedelta(days=INDICATOR_SESSIONS + 15)
            by_sym = await self.market_repo.recent_by_symbol(universe, since=since)
            for sym, rows in by_sym.items():
                history[sym] = collapse_snapshots_to_sessions(rows, symbol=sym)
                indicator_prints[sym] = collapse_snapshots_to_sessions(
                    rows, symbol=sym, max_sessions=INDICATOR_SESSIONS
                )
        except Exception:  # noqa: BLE001 — overlay is optional, never fail closed
            logger.exception("session_history_load_failed", workflow_id=str(bundle.workflow_id))
            history = {}
            indicator_prints = {}
        for m in bundle.markets:
            printed = session_print_from_row(m)
            if printed is None:
                date = session_date_for(m.as_of, m.symbol)
                printed = session_print_from_row(m, session_date=date)
            if printed is None:
                continue
            key = m.symbol.upper()
            history[key] = upsert_session(history.get(key, []), printed)
            indicator_prints[key] = upsert_session(
                indicator_prints.get(key, []), printed, max_sessions=INDICATOR_SESSIONS
            )
        bundle.session_history = history
        enriched = enrich_market_snapshots(bundle.markets, indicator_prints, now=now)
        if enriched:
            logger.info(
                "market_indicators_derived",
                workflow_id=str(bundle.workflow_id),
                enriched=enriched,
            )
