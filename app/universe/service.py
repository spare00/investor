"""Universe service — seed, AI refresh, entry gate, focus set for collection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.universe_manager import UniverseManagerAgent
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.timeutils import utc_now
from app.models.entities import FocusSetSnapshot, WatchlistSymbol
from app.schemas.common import TraceMetadata
from app.schemas.universe_manager import UniverseManagerInput, UniverseManagerOutput
from app.universe.horizons import UniverseHorizon, all_horizon_summaries, policy_for
from app.universe.tenure import (
    churn_summary,
    clear_active_since,
    consecutive_focus_sessions,
    inclusive_calendar_days,
    listed_since,
    stamp_active_since,
)

logger = get_logger(__name__)

_LIVE_TAPES = frozenset({"REGULAR", "FORCE_CLOSE_WINDOW", "CLOSING_WINDOW"})


def _is_fallback_output(out: UniverseManagerOutput) -> bool:
    if any(str(n).startswith("fallback:") for n in (out.notes or [])):
        return True
    return str(out.focus_rationale or "").lower().startswith("fallback")


class UniverseService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings | None = None,
        agent: UniverseManagerAgent | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.agent = agent or UniverseManagerAgent(settings=self.settings)

    def is_dynamic(self) -> bool:
        return (self.settings.universe_mode or "dynamic").lower() == "dynamic"

    async def ensure_seeded(self) -> int:
        """Bootstrap missing watchlist rows from US/AU allowlists."""
        from app.market.venues import Venue, enabled_venues

        rows = list((await self.session.execute(select(WatchlistSymbol))).scalars().all())
        existing = {r.symbol.upper() for r in rows}
        now = utc_now()
        n = 0

        def _horizon_for(sym: str, venue: Venue, _index: int) -> str:
            from app.universe.allocation import assigned_horizon

            forced = assigned_horizon(sym)
            if forced:
                return forced
            if venue == Venue.AU:
                if sym == "JPEQ":
                    return UniverseHorizon.DAY.value
                return UniverseHorizon.SHORT.value
            if sym in {"AMD", "AAPL"}:
                return UniverseHorizon.DAY.value
            return UniverseHorizon.SHORT.value

        seed_books: list[tuple[Venue, list[str]]] = [
            (Venue.US, list(self.settings.trade_allowlist))
        ]
        if Venue.AU in enabled_venues(self.settings) or self.settings.trade_allowlist_au:
            # Always seed AU allowlist rows when configured so JPEQ etc. are entry-eligible
            # once ENABLED_VENUES includes AU (or allowlist is non-empty for manual books).
            if Venue.AU in enabled_venues(self.settings):
                seed_books.append((Venue.AU, list(self.settings.trade_allowlist_au)))

        for venue, symbols in seed_books:
            for i, raw in enumerate(symbols):
                sym = raw.upper().strip()
                if not sym or sym in existing:
                    continue
                horizon = _horizon_for(sym, venue, i)
                self.session.add(
                    WatchlistSymbol(
                        id=uuid4(),
                        symbol=sym,
                        horizon=horizon,
                        status="active",
                        priority=max(10, 85 - i * 3),
                        thesis=f"Seeded into {horizon} book from {venue.value} allowlist",
                        invalidation="Liquidity failure or thesis break",
                        source="seed",
                        last_reviewed_at=now,
                        payload={
                            "seed_index": i,
                            "venue": venue.value,
                            "active_since": now.isoformat(),
                        },
                    )
                )
                existing.add(sym)
                n += 1
        n += await self._repair_seed_horizons(rows)
        if n:
            await self.session.flush()
            logger.info("universe_seeded", count=n)
        return n

    async def _repair_seed_horizons(self, rows: list[WatchlistSymbol]) -> int:
        """Keep the standing sleeve roster on its book. Held names stay put."""
        from app.models.entities import Position
        from app.universe.allocation import assigned_horizon

        held = {
            str(p.symbol or "").upper()
            for p in (await self.session.execute(select(Position))).scalars().all()
            if abs(float(p.quantity or 0)) > 1e-9
        }
        changed = 0
        for row in rows:
            sym = str(row.symbol or "").upper()
            want = assigned_horizon(sym)
            if not want or sym in held:
                continue
            dirty = False
            if row.horizon != want:
                row.horizon = want
                row.thesis = f"Standing {want} sleeve"
                dirty = True
            if row.status != "active":
                row.status = "active"
                dirty = True
            if dirty:
                row.source = "repair"
                changed += 1
        return changed

    def _default_horizon(self, sym: str) -> str:
        from app.universe.candidates import venue_for_universe_symbol

        name = sym.upper().strip()
        venue = venue_for_universe_symbol(self.settings, name)
        from app.universe.allocation import assigned_horizon

        forced = assigned_horizon(name)
        if forced:
            return forced
        if venue == "AU":
            if name == "JPEQ":
                return UniverseHorizon.DAY.value
            return UniverseHorizon.SHORT.value
        if name in {"AMD", "AAPL"}:
            return UniverseHorizon.DAY.value
        return UniverseHorizon.SHORT.value

    async def reconstitute_watchlist(
        self,
        *,
        holdings: list[str] | None = None,
        screened: set[str] | list[str] | None = None,
        workflow_id: Any = None,
        funnel_invocation_id: str | None = None,
    ) -> dict[str, Any]:
        """Python-owned weekly book: promote membership onto the watch without LLM.

        Holdings always stay. Remaining slots fill by sector rotation so fallback
        cannot pin the firm on seed Mag7. Existing horizon/thesis/priority kept.
        """
        from app.universe.candidates import (
            combined_seed_pool,
            membership_symbols,
            ranked_membership_book,
            venue_for_universe_symbol,
        )

        await self.ensure_seeded()
        held = {h.upper() for h in (holdings or []) if h}
        seed = set(combined_seed_pool(self.settings))
        membership = membership_symbols(self.settings)
        if screened is None:
            passed, _ = await self._screened_candidate_pool(
                record_funnel=True,
                funnel_purpose="watchlist_reconstitution",
                funnel_workflow_id=workflow_id,
                funnel_invocation_id=funnel_invocation_id,
            )
            screened_set = {s.upper() for s in passed}
        else:
            screened_set = {s.upper() for s in screened}
        if not self.settings.universe_screener_enabled:
            eligible = membership | seed | held
        else:
            eligible = (membership & screened_set) | seed | held
        desired = ranked_membership_book(
            self.settings,
            holdings=sorted(held),
            limit=self.settings.universe_watchlist_limit,
            eligible=eligible,
        )
        desired_set = set(desired)
        now = utc_now()
        rows = list((await self.session.execute(select(WatchlistSymbol))).scalars().all())
        by_sym = {r.symbol.upper(): r for r in rows}
        added: list[str] = []
        reactivated: list[str] = []
        paused: list[str] = []
        for i, sym in enumerate(desired):
            row = by_sym.get(sym)
            horizon = self._default_horizon(sym)
            if row is None:
                row = WatchlistSymbol(
                    id=uuid4(),
                    symbol=sym,
                    horizon=horizon,
                    status="active",
                    priority=max(10, 70 - i),
                    thesis=f"Weekly reconstitution into {horizon} book",
                    invalidation="Liquidity failure or thesis break",
                    source="reconstitute",
                    last_reviewed_at=now,
                    payload=stamp_active_since(
                        {"venue": venue_for_universe_symbol(self.settings, sym)},
                        now=now,
                        reset=True,
                    ),
                )
                self.session.add(row)
                by_sym[sym] = row
                added.append(sym)
                continue
            was_active = row.status == "active"
            if not was_active:
                row.status = "active"
                row.payload = stamp_active_since(row.payload, now=now, reset=True)
                reactivated.append(sym)
            row.last_reviewed_at = now
            if not row.horizon:
                row.horizon = horizon
        for row in by_sym.values():
            sym = row.symbol.upper()
            if row.status != "active":
                continue
            if sym in desired_set or sym in held:
                continue
            row.status = "paused"
            row.last_reviewed_at = now
            row.payload = clear_active_since(row.payload, now=now)
            paused.append(sym)
        await self.session.flush()
        logger.info(
            "universe_reconstituted",
            added=len(added),
            reactivated=len(reactivated),
            paused=len(paused),
            active=len(desired_set | held),
        )
        return {
            "added": added,
            "reactivated": reactivated,
            "paused": paused,
            "active": sorted(desired_set | held),
        }

    async def list_active(self) -> list[WatchlistSymbol]:
        result = await self.session.execute(
            select(WatchlistSymbol)
            .where(WatchlistSymbol.status == "active")
            .order_by(WatchlistSymbol.priority.desc(), WatchlistSymbol.symbol.asc())
        )
        return list(result.scalars().all())

    async def entry_universe(self, *, venue: str | None = None) -> set[str]:
        """Symbols allowed for NEW entries (optionally scoped to a venue).

        Dynamic mode: active watchlist ∩ membership (seed ∪ curated candidates).
        Promoted names in the weekend index can trade; invented tickers cannot.
        Static mode: TRADE_ALLOWLIST / TRADE_ALLOWLIST_AU only.
        """
        from app.market.venues import combined_entry_allowlist, parse_venue
        from app.universe.candidates import membership_symbols

        want = parse_venue(venue)
        allow = (
            self.settings.allowlist_for_venue(want)
            if want is not None
            else combined_entry_allowlist(self.settings)
        )
        if not self.is_dynamic():
            return set(allow)
        await self.ensure_seeded()
        active = await self.list_active()
        if not active:
            return set(allow)
        from app.universe.book_strategy import is_active_strategy_horizon

        membership = membership_symbols(
            self.settings, venue=want.value if want is not None else None
        )
        active_syms = {
            row.symbol.upper() for row in active if is_active_strategy_horizon(row.horizon)
        }
        return active_syms & membership

    async def horizon_by_symbol(self) -> dict[str, str]:
        await self.ensure_seeded()
        rows = list((await self.session.execute(select(WatchlistSymbol))).scalars().all())
        return {r.symbol.upper(): r.horizon for r in rows if r.status == "active"}

    async def _watch_context(
        self,
        holdings: list[str],
        venue: str | None,
    ) -> tuple[Any, list[str], dict[str, str], set[str], str]:
        """Venue, scoped holdings, horizons, entry-watch symbols, benchmark."""
        from app.market.venues import Venue, parse_venue
        from app.universe.book_strategy import is_active_strategy_horizon
        from app.universe.candidates import membership_symbols

        want = parse_venue(venue)
        held = [h.upper() for h in holdings if h]
        if want == Venue.AU:
            bench = (self.settings.primary_benchmark_au or "VAS").upper()
            membership = membership_symbols(self.settings, venue="AU")
        elif want == Venue.US:
            bench = (self.settings.primary_benchmark or "SPY").upper()
            membership = membership_symbols(self.settings, venue="US")
        else:
            bench = (self.settings.primary_benchmark or "SPY").upper()
            membership = None
        if membership is None:
            held_scoped = held
        else:
            held_scoped = [h for h in held if h in membership or h == bench]
        rows = await self.list_active()
        horizons: dict[str, str] = {}
        watch: set[str] = set()
        for row in rows:
            sym = row.symbol.upper()
            if membership is not None and sym not in membership and sym not in held_scoped:
                continue
            horizons[sym] = row.horizon
            if sym in held_scoped or is_active_strategy_horizon(row.horizon):
                watch.add(sym)
        watch.update(held_scoped)
        return want, held_scoped, horizons, watch, bench

    async def _latest_watch_bars(self, symbols: set[str]) -> list[Any]:
        if not symbols:
            return []
        from datetime import timedelta

        from app.storage.repositories import MarketSnapshotRepository

        since = utc_now() - timedelta(days=5)
        grouped = await MarketSnapshotRepository(self.session).recent_by_symbol(
            sorted(symbols), since=since
        )
        return [rows[0] for rows in grouped.values() if rows]

    async def _setup_names(
        self,
        *,
        holdings: list[str],
        venue: str | None,
    ) -> tuple[list[str] | None, list[str], str, Any]:
        """Entry-rule names, scoped holdings, benchmark, venue.

        The name list is ``None`` when the watch has no stored tape.
        """
        from app.market.calendar import MarketCalendarService
        from app.universe.tape_focus import select_setup_symbols

        want, held_scoped, horizons, watch, bench = await self._watch_context(holdings, venue)
        regime: str | None = None
        try:
            from app.universe.context import load_last_regime_context

            regime = (await load_last_regime_context(self.session)).get("market_regime")
        except Exception:  # noqa: BLE001 — scoring must not depend on history tables
            regime = None
        status = MarketCalendarService(self.settings, venue=want).get_market_status(utc_now())
        minutes = status.minutes_to_close if status.minutes_to_open is None else None
        selected = select_setup_symbols(
            await self._latest_watch_bars(watch),
            horizon_by_symbol=horizons,
            holdings=held_scoped,
            limit=self.settings.universe_focus_limit,
            regime=str(regime) if regime else None,
            minutes_to_close=float(minutes) if minutes is not None else None,
        )
        return selected, held_scoped, bench, want

    async def ensure_watch_tape(
        self,
        *,
        holdings: list[str] | None = None,
        venue: str | None = None,
        max_age_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Fetch quotes for watch names whose last print is older than the scan age.

        The committee still collects only the setup subset. This keeps a 40-name
        watch from hitting the broker on every intraday tick.
        """
        if not self.is_dynamic():
            return {"skipped": True, "reason": "static"}
        if (
            not self.settings.enable_external_data
            or not self.settings.enable_market_data_collection
        ):
            return {"skipped": True, "reason": "market_data_disabled"}
        await self.ensure_seeded()
        _want, held_scoped, _horizons, watch, _bench = await self._watch_context(
            list(holdings or []), venue
        )
        if not watch:
            return {"skipped": True, "reason": "empty_watch", "fetched": 0}
        from datetime import timedelta

        from app.collectors.base import RawMarketQuote
        from app.collectors.market_data import get_market_data_provider
        from app.services.normalize import normalize_market_quote
        from app.storage.repositories import MarketSnapshotRepository

        max_age = max(1, int(max_age_minutes or self.settings.universe_tape_max_age_minutes))
        since = utc_now() - timedelta(minutes=max_age)
        repo = MarketSnapshotRepository(self.session)
        fresh = await repo.recent_by_symbol(sorted(watch), since=since)
        stale = [sym for sym in sorted(watch) if sym not in fresh]
        if not stale:
            return {"skipped": False, "fetched": 0, "stale": 0}
        try:
            raw_quotes = await get_market_data_provider().fetch_quotes(stale, venue=venue)
        except Exception as exc:  # noqa: BLE001 — scan must not block the committee
            logger.warning("universe_tape_fetch_failed", error=str(exc)[:180], n=len(stale))
            return {"skipped": True, "reason": "fetch_failed", "stale": len(stale)}
        now = utc_now()
        normalized = []
        for raw in raw_quotes or []:
            if not isinstance(raw, RawMarketQuote):
                continue
            try:
                normalized.append(normalize_market_quote(raw, now=now))
            except Exception:  # noqa: BLE001
                logger.exception(
                    "universe_tape_normalize_failed", symbol=getattr(raw, "symbol", None)
                )
        # The IBKR feed supplies OHLCV only; every tape row a screener or
        # supply diagnostic later reads carries the same derived indicators
        # as the collection paths.
        enriched = 0
        try:
            from app.market.indicators import derive_indicators_for_markets

            enriched = await derive_indicators_for_markets(
                self.session, normalized, now=now
            )
        except Exception:  # noqa: BLE001 — indicators are additive, never fail closed
            logger.exception("universe_tape_indicator_derive_failed")
        stored = 0
        for item in normalized:
            try:
                await repo.add(item)
                stored += 1
            except Exception:  # noqa: BLE001
                logger.exception(
                    "universe_tape_persist_failed", symbol=getattr(item, "symbol", None)
                )
        logger.info(
            "universe_tape_refreshed",
            requested=len(stale),
            stored=stored,
            enriched=enriched,
            venue=venue,
        )
        return {"skipped": False, "fetched": stored, "stale": len(stale), "enriched": enriched}

    async def build_session_focus(
        self,
        *,
        holdings: list[str],
        session_date: str | None = None,
        venue: str | None = None,
        allow_rotation: bool = True,
    ) -> dict[str, Any]:
        """Persist tape setups when bars exist.

        With no tape, weekday refresh may rotate inside the watch. Analysis
        passes ``allow_rotation=False`` so a weekend model focus is left in
        place until quotes exist.
        """
        await self.ensure_seeded()
        from app.market.calendar import MarketCalendarService

        status = MarketCalendarService(self.settings, venue=venue).get_market_status(utc_now())
        minutes_left = status.minutes_to_close
        opening = (
            status.session.regular_open is not None
            and 0 <= (status.as_of - status.session.regular_open).total_seconds() < 15 * 60
        )
        late = minutes_left is not None and 30 < minutes_left <= 90
        await self.ensure_watch_tape(
            holdings=holdings, venue=venue, max_age_minutes=2 if opening or late else None
        )
        selected, held_scoped, _bench, _want = await self._setup_names(
            holdings=holdings, venue=venue
        )
        if selected is None:
            if not allow_rotation:
                return {"skipped": True, "reason": "no_tape"}
            return await self.build_focus_without_llm(
                holdings=holdings, session_date=session_date, venue=venue
            )
        latest = await self._latest_focus()
        current = [str(s).upper() for s in (latest.symbols or [])] if latest is not None else []
        if (
            latest is not None
            and latest.source == "tape_setup"
            and current == [s.upper() for s in selected]
        ):
            return {
                "as_of": latest.as_of.isoformat(),
                "session_date": latest.session_date,
                "symbols": current,
                "holdings": list(latest.holdings or []),
                "rationale": latest.rationale,
                "source": latest.source,
            }
        return await self._persist_focus(
            symbols=selected,
            holdings=held_scoped,
            rationale="Active watch names passing entry rules",
            session_date=session_date,
            source="tape_setup",
        )

    async def collection_universe(
        self,
        holdings: list[str] | None = None,
        *,
        venue: str | None = None,
    ) -> list[str]:
        """Symbols for this committee cycle.

        Dynamic mode: holdings plus watch names that currently pass entry rules,
        capped at ``universe_focus_limit``. With no stored tape, rotate inside
        the active watch so the next cycle can score it. The seed allowlist is
        not added back in.
        """
        from app.market.venues import Venue, parse_venue
        from app.universe.candidates import rotating_working_set

        want = parse_venue(venue)
        held = sorted({h.upper() for h in (holdings or []) if h})
        if want == Venue.AU:
            bench = (self.settings.primary_benchmark_au or "VAS").upper()
        elif want == Venue.US:
            bench = (self.settings.primary_benchmark or "SPY").upper()
        else:
            bench = (self.settings.primary_benchmark or "SPY").upper()

        if not self.is_dynamic():
            allow = (
                self.settings.allowlist_for_venue(want)
                if want is not None
                else set(self.settings.trade_allowlist)
            )
            return self._finalize_collection_symbols(sorted({*allow, *held, bench}), want)

        await self.ensure_seeded()
        selected, held_scoped, bench, want = await self._setup_names(holdings=held, venue=venue)
        _want, _held, _horizons, watch, _bench = await self._watch_context(held, venue)
        if selected is None:
            selected = rotating_working_set(
                self.settings,
                holdings=held_scoped,
                limit=self.settings.universe_focus_limit,
                eligible=set(watch),
            )
        allowed = set(watch) | set(held_scoped) | {bench}
        chosen = [s for s in selected if s in allowed]
        for sym in held_scoped:
            if sym not in chosen:
                chosen.append(sym)
        return self._finalize_collection_symbols(
            await self._filter_collection_symbols(
                chosen,
                held=set(held_scoped),
                bench=bench,
            ),
            want,
        )

    def _finalize_collection_symbols(self, symbols: list[str], venue: Any) -> list[str]:
        """Index overlays used for regime. Seed allowlist stays out of the tape."""
        return self._with_index_symbols(list(symbols), venue)

    def _with_index_symbols(self, symbols: list[str], venue: Any) -> list[str]:
        if venue is None:
            return list(symbols)
        from app.market.book_context import index_symbols_for_venue

        return sorted(
            {str(s).upper() for s in symbols} | set(index_symbols_for_venue(venue, self.settings))
        )

    async def _filter_collection_symbols(
        self,
        symbols: list[str],
        *,
        held: set[str],
        bench: str,
    ) -> list[str]:
        """Keep holdings/benchmark always; drop medium from research/entry sets."""
        from app.universe.book_strategy import is_active_strategy_horizon

        hz = await self.horizon_by_symbol()
        out: list[str] = []
        for sym in symbols:
            if sym in held or sym == bench:
                out.append(sym)
                continue
            if is_active_strategy_horizon(hz.get(sym)):
                out.append(sym)
        return out

    async def snapshot(self) -> dict[str, Any]:
        await self.ensure_seeded()
        rows = list(
            (
                await self.session.execute(
                    select(WatchlistSymbol).order_by(
                        WatchlistSymbol.status.asc(),
                        WatchlistSymbol.priority.desc(),
                        WatchlistSymbol.symbol.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        focus = await self._latest_focus()
        focus_set = {str(s).upper() for s in (focus.symbols or [])} if focus is not None else set()
        focus_streaks, focus_unique_30d = await self._focus_session_streaks()
        now = utc_now()
        by_horizon: dict[str, list[dict[str, Any]]] = {h.value: [] for h in UniverseHorizon}
        watchlist = [
            self._row_dict(r, now=now, focus_set=focus_set, focus_streaks=focus_streaks)
            for r in rows
        ]
        for item in watchlist:
            by_horizon.setdefault(str(item.get("horizon") or ""), []).append(item)
        screened, screen_meta = await self._screened_candidate_pool()
        from app.universe.candidates import membership_by_sector, membership_symbols

        roster = self._membership_roster(
            rows,
            now=now,
            focus_set=focus_set,
            focus_streaks=focus_streaks,
        )

        return {
            "mode": self.settings.universe_mode,
            "watchlist": watchlist,
            "roster": roster,
            "churn": churn_summary(roster, focus_unique_30d=focus_unique_30d),
            "by_horizon": by_horizon,
            "horizon_policies": all_horizon_summaries(),
            "limits": {
                "watchlist": self.settings.universe_watchlist_limit,
                "focus": self.settings.universe_focus_limit,
            },
            "membership": sorted(membership_symbols(self.settings)),
            "membership_by_sector": membership_by_sector(self.settings),
            "candidate_pool": screened,
            "screener": screen_meta,
            "allow_candidate_adds": self.settings.universe_allow_candidate_adds,
            "book_usage": await self._book_usage(),
            "recent_outcomes": await self._outcome_snapshot_summary(),
            "last_review": await self._last_review_status(),
            "focus": None
            if focus is None
            else {
                "as_of": focus.as_of.isoformat(),
                "session_date": focus.session_date,
                "symbols": focus.symbols,
                "holdings": focus.holdings,
                "rationale": focus.rationale,
                "source": focus.source,
                "hygiene": (focus.payload or {}).get("hygiene")
                if isinstance(focus.payload, dict)
                else None,
            },
        }

    async def _outcome_snapshot_summary(self) -> dict[str, Any]:
        from app.universe.outcomes import recent_outcome_stats

        try:
            full = await recent_outcome_stats(self.session, lookback_days=90)
        except Exception as exc:  # noqa: BLE001 — snapshot must not fail closed on analytics
            logger.warning("universe_outcome_snapshot_failed", error=str(exc)[:200])
            return {"error": str(exc)[:200]}
        return {
            "lookback_days": full.get("lookback_days"),
            "by_horizon": full.get("by_horizon"),
            "by_source": full.get("by_source"),
            "symbols_with_trades": len(full.get("by_symbol") or []),
            "negative_signals": [
                s for s in (full.get("by_symbol") or []) if s.get("signal") == "negative"
            ][:12],
        }

    async def _stamp_outcome_stats(self, outcomes: dict[str, Any]) -> None:
        """Persist observational stats onto watchlist payload (no priority mutation)."""
        by_sym = {
            str(s.get("symbol") or "").upper(): s
            for s in (outcomes.get("by_symbol") or [])
            if s.get("symbol")
        }
        if not by_sym:
            return
        rows = list(
            (
                await self.session.execute(
                    select(WatchlistSymbol).where(WatchlistSymbol.status != "removed")
                )
            )
            .scalars()
            .all()
        )
        stamped = 0
        for row in rows:
            pack = by_sym.get(row.symbol.upper())
            if not pack:
                continue
            payload = dict(row.payload or {})
            payload["last_outcome_stats"] = {
                "trade_count": pack.get("trade_count"),
                "win_rate": pack.get("win_rate"),
                "expectancy": pack.get("expectancy"),
                "total_pnl": pack.get("total_pnl"),
                "signal": pack.get("signal"),
                "horizon": pack.get("horizon"),
                "as_of": outcomes.get("period_end"),
                "lookback_days": outcomes.get("lookback_days"),
            }
            row.payload = payload
            stamped += 1
        if stamped:
            await self.session.flush()
            logger.info("universe_outcome_stats_stamped", symbols=stamped)

    async def _book_usage(self) -> dict[str, Any]:
        from app.models import Position
        from app.universe.caps import count_open_by_horizon
        from app.universe.horizons import HORIZON_POLICIES, UniverseHorizon

        held = [
            p.symbol.upper()
            for p in (await self.session.execute(select(Position))).scalars().all()
            if p.quantity
        ]
        horizons = await self.horizon_by_symbol()
        counts = count_open_by_horizon(held, horizons)
        out: dict[str, Any] = {}
        for h in UniverseHorizon:
            pol = HORIZON_POLICIES[h]
            cur = int(counts.get(h.value, 0))
            out[h.value] = {
                "open": cur,
                "max_positions": pol.max_positions,
                "label_ko": pol.label_ko,
                "full": cur >= pol.max_positions,
            }
        return out

    def _candidate_pool(
        self,
        *,
        themes: list[str] | None = None,
        market_regime: str | None = None,
    ) -> list[str]:
        from app.universe.candidates import ranked_candidate_pool

        return ranked_candidate_pool(self.settings, themes=themes, market_regime=market_regime)

    async def _screened_candidate_pool(
        self,
        *,
        themes: list[str] | None = None,
        market_regime: str | None = None,
        record_funnel: bool = False,
        funnel_purpose: str = "universe_candidate_pool",
        funnel_workflow_id: Any = None,
        funnel_invocation_id: str | None = None,
    ) -> tuple[list[str], dict[str, Any]]:
        ranked = self._candidate_pool(themes=themes, market_regime=market_regime)
        from app.universe.screener import screen_candidates

        funnel_ctx = (
            self._screener_funnel_context(
                funnel_purpose,
                workflow_id=funnel_workflow_id,
                invocation_id=funnel_invocation_id,
            )
            if record_funnel
            else None
        )
        result = await screen_candidates(self.session, self.settings, ranked, funnel_ctx=funnel_ctx)
        return result.passed, result.to_dict()

    def _screener_funnel_context(
        self,
        purpose: str,
        *,
        workflow_id: Any = None,
        invocation_id: str | None = None,
    ) -> Any:
        """Give a standalone universe-screen run its own honest invocation identity."""
        from app.observability.entry_funnel import funnel_context

        observed_at = utc_now()
        return funnel_context(
            workflow_id=workflow_id,
            run_ref=f"{purpose}:{uuid4()}",
            invocation_id=invocation_id,
            observed_at=observed_at,
            settings=self.settings,
        )

    async def last_llm_refresh_at(self) -> datetime | None:
        """Most recent focus snapshot produced by Universe Manager (LLM)."""
        row = (
            await self.session.execute(
                select(FocusSetSnapshot)
                .where(FocusSetSnapshot.source == "universe_manager")
                .order_by(FocusSetSnapshot.as_of.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return row.as_of if row is not None else None

    def llm_refresh_interval(self) -> timedelta:
        days = max(1, int(self.settings.universe_refresh_min_interval_days))
        return timedelta(days=days)

    async def llm_refresh_due(self, *, now: datetime | None = None) -> bool:
        """True when Universe Manager LLM is allowed (weekly by default)."""
        last = await self.last_llm_refresh_at()
        if last is None:
            return True
        stamp = last if last.tzinfo is not None else last.replace(tzinfo=UTC)
        return (now or utc_now()) - stamp >= self.llm_refresh_interval()

    def _live_tape_open(self) -> bool:
        """True when any enabled venue is in regular/close — do not steal the committee GPU."""
        from app.market.calendar import MarketCalendarService
        from app.market.venues import enabled_venues

        now = utc_now()
        for venue in enabled_venues(self.settings):
            phase = MarketCalendarService(self.settings, venue=venue).get_market_status(now).phase
            if phase in _LIVE_TAPES:
                return True
        return False

    async def _last_review_status(self) -> dict[str, Any]:
        last_ok = await self.last_llm_refresh_at()
        latest = await self._latest_focus()
        src = str(latest.source or "") if latest is not None else ""
        due = await self.llm_refresh_due()
        if last_ok is not None and not due:
            status = "ok"
        elif src == "universe_fallback":
            status = "fallback"
        elif due:
            status = "stale"
        else:
            status = "hygiene"
        return {
            "status": status,
            "last_llm_at": last_ok.isoformat() if last_ok else None,
            "latest_source": src or None,
            "latest_rationale": (latest.rationale if latest is not None else None),
            "due": due,
        }

    async def refresh(
        self,
        *,
        holdings: list[str] | None = None,
        market_regime: str | None = None,
        themes: list[str] | None = None,
        session_date: str | None = None,
        force: bool = False,
        workflow_id: Any = None,
        funnel_invocation_id: str | None = None,
    ) -> dict[str, Any]:
        """Run Universe Manager and persist watchlist + focus.

        LLM runs at most every ``universe_refresh_min_interval_days`` (default 7)
        and, by default, only on operator-timezone weekends unless ``force=True``.
        Between LLM runs, focus is the watch names that pass entry rules.
        """
        await self.ensure_seeded()
        if not self.settings.universe_manager_enabled:
            recon = await self.reconstitute_watchlist(
                holdings=holdings or [],
                workflow_id=workflow_id,
                funnel_invocation_id=funnel_invocation_id,
            )
            focus = await self.build_session_focus(
                holdings=holdings or [], session_date=session_date
            )
            return {
                "skipped": True,
                "reason": "universe_manager_disabled",
                "focus": focus,
                "reconstitute": recon,
            }

        if not force and bool(self.settings.universe_refresh_weekend_only):
            from app.universe.schedule import is_operator_weekend

            if not is_operator_weekend(self.settings):
                due = await self.llm_refresh_due()
                if due and not self._live_tape_open():
                    logger.info("universe_refresh_weekday_catch_up")
                else:
                    recon = None
                    if due:
                        recon = await self.reconstitute_watchlist(
                            holdings=holdings or [],
                            workflow_id=workflow_id,
                            funnel_invocation_id=funnel_invocation_id,
                        )
                    hygiene = await self.hygiene_active_watchlist(
                        holdings=holdings or [],
                        workflow_id=workflow_id,
                        funnel_invocation_id=funnel_invocation_id,
                    )
                    focus = await self.build_session_focus(
                        holdings=holdings or [], session_date=session_date
                    )
                    reason = "weekend_only_live" if due else "weekend_only"
                    logger.info("universe_refresh_deferred_weekend", reason=reason)
                    return {
                        "skipped": True,
                        "reason": reason,
                        "focus": focus,
                        "hygiene": hygiene,
                        "reconstitute": recon,
                    }

        if not force and not await self.llm_refresh_due():
            last = await self.last_llm_refresh_at()
            hygiene = await self.hygiene_active_watchlist(
                holdings=holdings or [],
                workflow_id=workflow_id,
                funnel_invocation_id=funnel_invocation_id,
            )
            focus = await self.build_session_focus(
                holdings=holdings or [], session_date=session_date
            )
            logger.info(
                "universe_refresh_deferred_weekly",
                last_llm_at=last.isoformat() if last else None,
                min_interval_days=int(self.settings.universe_refresh_min_interval_days),
            )
            return {
                "skipped": True,
                "reason": "min_interval",
                "last_llm_at": last.isoformat() if last else None,
                "min_interval_days": int(self.settings.universe_refresh_min_interval_days),
                "focus": focus,
                "hygiene": hygiene,
            }

        screened, screen_meta = await self._screened_candidate_pool(
            themes=themes,
            market_regime=market_regime,
            record_funnel=True,
            funnel_purpose="universe_refresh",
            funnel_workflow_id=workflow_id,
            funnel_invocation_id=funnel_invocation_id,
        )
        recon = await self.reconstitute_watchlist(holdings=holdings or [], screened=set(screened))
        paused = list(
            (
                await self.session.execute(
                    select(WatchlistSymbol).where(WatchlistSymbol.status != "removed")
                )
            )
            .scalars()
            .all()
        )
        from app.market.venues import Venue, enabled_venues
        from app.universe.candidates import combined_seed_pool
        from app.universe.outcomes import recent_outcome_stats

        outcomes = await recent_outcome_stats(self.session, lookback_days=90)
        venues = [v.value for v in enabled_venues(self.settings)]
        seed_by_venue: dict[str, list[str]] = {
            Venue.US.value: [s.upper() for s in self.settings.trade_allowlist if s.strip()],
        }
        if Venue.AU in enabled_venues(self.settings):
            seed_by_venue[Venue.AU.value] = [
                s.upper() for s in self.settings.trade_allowlist_au if s.strip()
            ]
        payload = UniverseManagerInput(
            as_of=utc_now(),
            current_watchlist=[self._row_dict(r) for r in paused],
            holdings=[h.upper() for h in (holdings or [])],
            seed_pool=combined_seed_pool(self.settings),
            seed_pool_by_venue=seed_by_venue,
            enabled_venues=venues,
            candidate_pool=screened,
            market_regime=market_regime,
            themes=themes or [],
            horizon_policies=all_horizon_summaries(),
            watchlist_limit=self.settings.universe_watchlist_limit,
            focus_limit=self.settings.universe_focus_limit,
            recent_outcomes=outcomes,
            trace=TraceMetadata(source_data_timestamp=utc_now()),
        )
        from app.agents.briefs import universe_brief
        from app.agents.roles import role_for
        from app.schemas.common import AgentName

        brief = universe_brief(payload)
        logger.info(
            "universe_manager_brief",
            chars=len(brief),
            est_tokens=max(1, len(brief) // 4),
            candidates=len(screened),
            watch=len(payload.current_watchlist),
            llm_timeout_s=role_for(AgentName.UNIVERSE_MANAGER).timeout_seconds_for(self.settings),
        )
        out = await self.agent.run(payload)
        fallback = _is_fallback_output(out)
        if fallback:
            logger.warning("universe_manager_fallback_reconstitute")
        else:
            await self._apply_proposals(
                out,
                candidate_symbols=set(screened),
                lock_membership=True,
            )
        recon = await self.reconstitute_watchlist(holdings=holdings or [], screened=set(screened))
        await self._stamp_outcome_stats(outcomes)
        hygiene = await self.hygiene_active_watchlist(holdings=holdings or [])
        focus_syms = list(out.focus_symbols or [])
        if fallback:
            from app.universe.candidates import rotating_working_set

            active_eligible = {r.symbol.upper() for r in await self.list_active()}
            focus_syms = rotating_working_set(
                self.settings,
                holdings=holdings or [],
                limit=self.settings.universe_focus_limit,
                eligible=active_eligible,
            )
        focus_doc = await self._persist_focus(
            symbols=focus_syms,
            holdings=holdings or [],
            rationale=out.focus_rationale,
            session_date=session_date,
            source="universe_fallback" if fallback else "universe_manager",
            extra={
                "notes": out.notes,
                "industries": list(out.industries or [])[:12],
                "quality": out.data_quality_score,
                "screener": screen_meta,
                "hygiene": hygiene,
                "reconstitute": recon,
                "enabled_venues": venues,
                "outcomes_summary": {
                    "by_horizon": outcomes.get("by_horizon"),
                    "by_source": outcomes.get("by_source"),
                    "symbol_count": len(outcomes.get("by_symbol") or []),
                },
            },
        )
        return {
            "skipped": False,
            "proposals": 0 if fallback else len(out.proposals),
            "fallback": fallback,
            "focus": focus_doc,
            "notes": out.notes,
            "screener": screen_meta,
            "hygiene": hygiene,
            "reconstitute": recon,
            "outcomes": {
                "by_horizon": outcomes.get("by_horizon"),
                "by_source": outcomes.get("by_source"),
                "symbol_count": len(outcomes.get("by_symbol") or []),
            },
        }

    async def hygiene_active_watchlist(
        self,
        *,
        holdings: list[str] | None = None,
        workflow_id: Any = None,
        funnel_invocation_id: str | None = None,
    ) -> dict[str, Any]:
        """Pause active names that fail liquidity screen (holdings exempt)."""
        from app.universe.screener import screen_candidates

        if not self.settings.universe_screener_enabled:
            return {"skipped": True, "reason": "screener_disabled", "paused": []}
        if not self.settings.universe_screener_pause_illiquid:
            return {"skipped": True, "reason": "pause_illiquid_disabled", "paused": []}

        held = {h.upper() for h in (holdings or [])}
        active = await self.list_active()
        symbols = [r.symbol.upper() for r in active if r.symbol.upper() not in held]
        if not symbols:
            return {"skipped": False, "paused": [], "checked": 0}

        result = await screen_candidates(
            self.session,
            self.settings,
            symbols,
            funnel_ctx=self._screener_funnel_context(
                "active_watchlist_hygiene",
                workflow_id=workflow_id,
                invocation_id=funnel_invocation_id,
            ),
        )
        reject_map = {h.symbol: h for h in result.rejected}
        now = utc_now()
        paused: list[dict[str, Any]] = []
        for row in active:
            sym = row.symbol.upper()
            if sym in held or sym not in reject_map:
                continue
            hit = reject_map[sym]
            row.status = "paused"
            row.last_reviewed_at = now
            row.payload = {
                **clear_active_since(row.payload, now=now),
                "paused_by": "liquidity_screener",
                "reasons": list(hit.reasons),
                "avg_volume_20d": hit.avg_volume_20d,
                "spread_bps": hit.spread_bps,
            }
            paused.append({"symbol": sym, "reasons": list(hit.reasons)})
        if paused:
            await self.session.flush()
            logger.info(
                "universe_hygiene_paused", count=len(paused), symbols=[p["symbol"] for p in paused]
            )
        return {
            "skipped": False,
            "checked": len(symbols),
            "paused": paused,
            "screener_source": result.source,
        }

    async def build_focus_without_llm(
        self,
        *,
        holdings: list[str],
        session_date: str | None = None,
        venue: str | None = None,
    ) -> dict[str, Any]:
        await self.ensure_seeded()
        from app.universe.book_strategy import is_active_strategy_horizon
        from app.universe.candidates import rotating_working_set

        _want, held, hz, watch, _bench = await self._watch_context(holdings, venue)
        held_set_preview = set(held)
        active_rows = [
            r
            for r in await self.list_active()
            if r.symbol.upper() in watch or r.symbol.upper() in held_set_preview
        ]
        active = {r.symbol.upper() for r in active_rows}
        held_set = set(held)
        allowed = active | held_set
        focus = rotating_working_set(
            self.settings,
            holdings=held,
            limit=self.settings.universe_focus_limit,
            eligible=set(watch),
        )
        cleaned: list[str] = []
        for s in focus:
            if s not in allowed or s in cleaned:
                continue
            if s in held_set or is_active_strategy_horizon(hz.get(s)):
                cleaned.append(s)
            if len(cleaned) >= self.settings.universe_focus_limit:
                break
        if len(cleaned) < self.settings.universe_focus_limit:
            for r in sorted(active_rows, key=lambda row: (-row.priority, row.symbol)):
                sym = r.symbol.upper()
                if sym in cleaned:
                    continue
                if not is_active_strategy_horizon(r.horizon) and sym not in held_set:
                    continue
                cleaned.append(sym)
                if len(cleaned) >= self.settings.universe_focus_limit:
                    break
        return await self._persist_focus(
            symbols=cleaned,
            holdings=held,
            rationale="Priority focus without LLM refresh",
            session_date=session_date,
            source="universe_service",
        )

    async def apply_session_context(
        self,
        *,
        holdings: list[str] | None = None,
        market_regime: str | None = None,
        themes: list[str] | None = None,
        session_date: str | None = None,
    ) -> dict[str, Any]:
        """Boost theme-aligned watchlist priorities and rebuild focus (no LLM)."""
        from app.universe.candidates import THEME_SYMBOLS, themes_for_regime

        await self.ensure_seeded()
        tags = [t.strip().lower() for t in (themes or []) if t and str(t).strip()]
        tags.extend(themes_for_regime(market_regime))
        tags = list(dict.fromkeys(tags))
        boosted_syms: set[str] = set()
        for tag in tags:
            boosted_syms.update(s.upper() for s in THEME_SYMBOLS.get(tag, ()))

        now = utc_now()
        boosted = 0
        if boosted_syms:
            active = await self.list_active()
            for row in active:
                if row.symbol.upper() in boosted_syms:
                    before = int(row.priority)
                    row.priority = min(100, before + 8)
                    if row.priority != before:
                        boosted += 1
                    row.last_reviewed_at = now
                    row.payload = {
                        **(row.payload or {}),
                        "regime_boost": market_regime,
                        "themes": tags,
                    }
            await self.session.flush()

        focus = await self.build_session_focus(
            holdings=holdings or [],
            session_date=session_date,
        )
        # Annotate latest focus with context
        latest = await self._latest_focus()
        if latest is not None:
            latest.payload = {
                **(latest.payload or {}),
                "market_regime": market_regime,
                "themes": tags,
                "boosted_count": boosted,
            }
            latest.rationale = f"{latest.rationale} · regime={market_regime or 'n/a'} themes={','.join(tags[:4]) or 'none'}"
            await self.session.flush()
        return {
            "boosted": boosted,
            "themes": tags,
            "market_regime": market_regime,
            "focus": focus,
        }

    async def _apply_proposals(
        self,
        out: UniverseManagerOutput,
        *,
        candidate_symbols: set[str] | None = None,
        lock_membership: bool = False,
    ) -> None:
        now = utc_now()
        by_sym = {
            r.symbol.upper(): r
            for r in (await self.session.execute(select(WatchlistSymbol))).scalars().all()
        }
        # Cap active count after apply
        for prop in out.proposals:
            sym = prop.symbol.upper().strip()
            if not sym:
                continue
            # Soft guard: seed ∪ screened candidates ∪ already-known watchlist
            from app.universe.candidates import addable_universe, venue_for_universe_symbol

            allowed_new = addable_universe(
                self.settings,
                known_symbols=set(by_sym),
                candidate_symbols=candidate_symbols,
            )
            if sym not in allowed_new and prop.action == "add":
                logger.info("universe_reject_unknown_add", symbol=sym)
                continue
            try:
                horizon = UniverseHorizon(prop.horizon).value
            except ValueError:
                continue
            row = by_sym.get(sym)
            action = prop.action.lower()
            if lock_membership and action in {"remove", "pause"}:
                continue
            if action == "remove":
                if row:
                    row.status = "removed"
                    row.last_reviewed_at = now
                    row.payload = clear_active_since(row.payload, now=now)
                continue
            if action == "pause":
                if row:
                    row.status = "paused"
                    row.last_reviewed_at = now
                    row.thesis = prop.thesis or row.thesis
                    row.invalidation = prop.invalidation or row.invalidation
                    row.payload = clear_active_since(row.payload, now=now)
                continue
            venue_tag = venue_for_universe_symbol(self.settings, sym)
            if row is None:
                row = WatchlistSymbol(
                    id=uuid4(),
                    symbol=sym,
                    horizon=horizon,
                    status="active",
                    priority=prop.priority,
                    thesis=prop.thesis,
                    invalidation=prop.invalidation,
                    source="universe_manager",
                    last_reviewed_at=now,
                    payload=stamp_active_since(
                        {"rationale": prop.rationale, "venue": venue_tag},
                        now=now,
                        reset=True,
                    ),
                )
                self.session.add(row)
                by_sym[sym] = row
            else:
                was_active = row.status == "active"
                row.horizon = horizon if action in {"add", "keep", "rehorizon"} else row.horizon
                row.status = "active"
                row.priority = prop.priority
                if prop.thesis:
                    row.thesis = prop.thesis
                if prop.invalidation:
                    row.invalidation = prop.invalidation
                row.source = "universe_manager"
                row.last_reviewed_at = now
                row.payload = stamp_active_since(
                    {
                        **(row.payload or {}),
                        "rationale": prop.rationale,
                        "venue": (row.payload or {}).get("venue") or venue_tag,
                    },
                    now=now,
                    reset=not was_active,
                )

        # Enforce watchlist limit by pausing lowest priority actives
        actives = sorted(
            [r for r in by_sym.values() if r.status == "active"],
            key=lambda r: (-r.priority, r.symbol),
        )
        limit = self.settings.universe_watchlist_limit
        for extra in actives[limit:]:
            extra.status = "paused"
            extra.last_reviewed_at = now
            extra.payload = clear_active_since(extra.payload, now=now)
        await self.session.flush()

    async def _persist_focus(
        self,
        *,
        symbols: list[str],
        holdings: list[str],
        rationale: str,
        session_date: str | None,
        source: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        day = session_date or now.astimezone(UTC).date().isoformat()
        # Prefer ET session date when possible — keep simple UTC date if unknown
        held = [h.upper() for h in holdings]
        from app.universe.candidates import membership_symbols

        active_set = {r.symbol.upper() for r in await self.list_active()}
        membership = membership_symbols(self.settings)
        allowed = active_set | set(held) | membership
        cleaned = []
        for s in symbols:
            u = str(s).upper().strip()
            if u and u in allowed and u not in cleaned:
                cleaned.append(u)
        for h in held:
            if h not in cleaned:
                cleaned.insert(0, h)
        # If LLM/focus listed only stale names, fall back to priority actives.
        if not cleaned:
            ranked = sorted(
                [r for r in (await self.list_active())],
                key=lambda r: (-r.priority, r.symbol),
            )
            cleaned = [r.symbol.upper() for r in ranked[: self.settings.universe_focus_limit]]
        cleaned = cleaned[: max(self.settings.universe_focus_limit, len(held))]
        row = FocusSetSnapshot(
            id=uuid4(),
            as_of=now,
            session_date=day,
            symbols=cleaned,
            holdings=held,
            rationale=rationale,
            source=source,
            payload=extra or {},
        )
        self.session.add(row)
        await self.session.flush()
        return {
            "as_of": now.isoformat(),
            "session_date": day,
            "symbols": cleaned,
            "holdings": held,
            "rationale": rationale,
            "source": source,
        }

    async def _latest_focus(self) -> FocusSetSnapshot | None:
        return (
            await self.session.execute(
                select(FocusSetSnapshot).order_by(FocusSetSnapshot.as_of.desc()).limit(1)
            )
        ).scalar_one_or_none()

    async def _focus_session_streaks(self, *, lookback: int = 180) -> tuple[dict[str, int], int]:
        """Newest-first unique session-date focus membership → consecutive streaks + 30d unique."""
        rows = list(
            (
                await self.session.execute(
                    select(FocusSetSnapshot).order_by(FocusSetSnapshot.as_of.desc()).limit(lookback)
                )
            )
            .scalars()
            .all()
        )
        by_day: dict[str, set[str]] = {}
        order: list[str] = []
        for row in rows:
            day = str(row.session_date or "").strip()
            if not day:
                continue
            names = {str(s).upper() for s in (row.symbols or []) if s}
            if day not in by_day:
                order.append(day)
                by_day[day] = set()
            by_day[day] |= names
        streaks = consecutive_focus_sessions([(d, by_day[d]) for d in order])
        unique_30 = set()
        for day in order[:30]:
            unique_30 |= by_day.get(day, set())
        return streaks, len(unique_30)

    def _membership_roster(
        self,
        rows: list[WatchlistSymbol],
        *,
        now: datetime,
        focus_set: set[str],
        focus_streaks: dict[str, int],
    ) -> list[dict[str, Any]]:
        from app.universe.candidates import (
            SECTOR_BY_SYMBOL,
            combined_seed_pool,
            curated_candidate_pool,
            membership_symbols,
            venue_for_universe_symbol,
        )

        seed = {s.upper() for s in combined_seed_pool(self.settings)}
        cand = {s.upper() for s in curated_candidate_pool(self.settings)}
        membership = {s.upper() for s in membership_symbols(self.settings)}
        watch_by = {r.symbol.upper(): r for r in rows}
        symbols = sorted(membership | set(watch_by))
        roster: list[dict[str, Any]] = []
        for sym in symbols:
            row = watch_by.get(sym)
            if row is not None:
                item = self._row_dict(
                    row, now=now, focus_set=focus_set, focus_streaks=focus_streaks
                )
            else:
                item = {
                    "symbol": sym,
                    "horizon": None,
                    "horizon_label_ko": None,
                    "status": "pool",
                    "priority": None,
                    "thesis": None,
                    "invalidation": None,
                    "source": None,
                    "last_reviewed_at": None,
                    "last_outcome_stats": None,
                    "created_at": None,
                    "listed_since": None,
                    "consecutive_listed_days": 0,
                    "consecutive_focus_sessions": int(focus_streaks.get(sym, 0)),
                    "in_focus": sym in focus_set,
                }
            if sym in seed:
                role = "seed"
            elif sym in cand:
                role = "candidate"
            else:
                role = "watch_only"
            item["in_membership"] = sym in membership
            item["role"] = role
            item["sector"] = SECTOR_BY_SYMBOL.get(sym, "other")
            item["venue"] = venue_for_universe_symbol(self.settings, sym)
            roster.append(item)
        status_rank = {"active": 0, "paused": 1, "removed": 2, "pool": 3}
        roster.sort(
            key=lambda r: (
                0 if r.get("in_focus") else 1,
                status_rank.get(str(r.get("status") or ""), 9),
                -int(r.get("consecutive_listed_days") or 0),
                str(r.get("symbol") or ""),
            )
        )
        return roster

    def _row_dict(
        self,
        r: WatchlistSymbol,
        *,
        now: datetime | None = None,
        focus_set: set[str] | None = None,
        focus_streaks: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        pol = None
        try:
            pol = policy_for(r.horizon)
        except Exception:  # noqa: BLE001
            pol = None
        stamp = now or utc_now()
        active = (r.status or "") == "active"
        payload = r.payload if isinstance(r.payload, dict) else None
        since = listed_since(payload, r.created_at, active=active)
        sym = (r.symbol or "").upper()
        in_focus = bool(focus_set) and sym in focus_set
        created = r.created_at.isoformat() if r.created_at else None
        return {
            "symbol": r.symbol,
            "horizon": r.horizon,
            "horizon_label_ko": pol.label_ko if pol else None,
            "status": r.status,
            "priority": r.priority,
            "thesis": r.thesis,
            "invalidation": r.invalidation,
            "source": r.source,
            "last_reviewed_at": r.last_reviewed_at.isoformat() if r.last_reviewed_at else None,
            "created_at": created,
            "listed_since": since.isoformat() if since else None,
            "consecutive_listed_days": inclusive_calendar_days(since, now=stamp) if active else 0,
            "consecutive_focus_sessions": int((focus_streaks or {}).get(sym, 0)),
            "in_focus": in_focus,
            "last_outcome_stats": (r.payload or {}).get("last_outcome_stats")
            if isinstance(r.payload, dict)
            else None,
        }
