"""Position Monitor — observe only; never submits broker orders."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.intraday.events import IntradayEventBus
from app.intraday.pnl import usable_mark
from app.models import PositionLifecycle, PositionSnapshotRecord


class MonitorVerdict(str):
    pass


HEALTHY = "HEALTHY"
WATCH = "WATCH"
RISK_REVIEW_REQUIRED = "RISK_REVIEW_REQUIRED"
ANALYSIS_REQUIRED = "ANALYSIS_REQUIRED"
EXIT_INTENT_REQUIRED = "EXIT_INTENT_REQUIRED"
RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
EMERGENCY_ACTION_REQUIRED = "EMERGENCY_ACTION_REQUIRED"


def known_book(value: Any) -> str | None:
    """Normalised horizon name the policy table knows, else None."""
    from app.universe.horizons import UniverseHorizon

    try:
        return UniverseHorizon(str(value or "").strip().lower()).value
    except ValueError:
        return None


def recorded_horizon(lifecycle: PositionLifecycle) -> str | None:
    """The book this row is already assigned to, or None if never assigned.

    Today's watchlist is deliberately not consulted. It is re-ranked every
    session, so reading it for a live row turned a recorded day trade into a
    medium one on the next broker sync and disarmed its armed time-stop.
    """
    policy = lifecycle.exit_policy
    if not isinstance(policy, dict):
        return None
    return known_book(policy.get("horizon"))


def flatten_on_max_holding(lifecycle: PositionLifecycle) -> bool:
    """Scalp/day time-stops flatten. Short/medium overnight books review instead."""
    hz = str((lifecycle.exit_policy or {}).get("horizon") or "").lower()
    if hz in {"scalp", "day"}:
        return True
    if hz in {"short", "medium"}:
        return False
    return not bool(lifecycle.overnight_allowed)


_ACTIVE_LIFECYCLE_STATUSES = (
    "OPEN",
    "PENDING_OPEN",
    "ADDING",
    "REDUCING",
    "PENDING_CLOSE",
)


@dataclass(slots=True)
class MonitorResult:
    verdict: str
    symbol: str
    reasons: list[str] = field(default_factory=list)
    snapshot_id: str | None = None


class PositionMonitor:
    def __init__(self, session: AsyncSession, *, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()
        self.bus = IntradayEventBus(session, settings=self.settings)

    async def list_lifecycles(self, *, venue: str | None = None) -> list[PositionLifecycle]:
        clauses = [PositionLifecycle.status.in_(list(_ACTIVE_LIFECYCLE_STATUSES))]
        if venue:
            clauses.append(PositionLifecycle.venue == str(venue).upper())
        return list(
            (await self.session.execute(select(PositionLifecycle).where(*clauses))).scalars().all()
        )

    async def evaluate(
        self,
        lifecycle: PositionLifecycle,
        *,
        current_price: float | None,
        quote_age_seconds: float | None = 0.0,
        spread_bps: float | None = 10.0,
        halted: bool = False,
        broker_qty: float | None = None,
        equity: float = 25_000.0,
        daily_pnl_pct: float = 0.0,
        drawdown_pct: float = 0.0,
    ) -> MonitorResult:
        reasons: list[str] = []
        verdict = HEALTHY
        qty = float(lifecycle.quantity or 0)
        entry = float(lifecycle.average_entry_price or 0)
        mark = usable_mark(current_price, lifecycle.current_price, entry)
        price = float(mark or 0.0)
        stop = lifecycle.stop_price
        now = datetime.now(UTC)

        if current_price is not None and usable_mark(current_price) is None:
            verdict = WATCH
            reasons.append("mark_rejected")
        if mark is None:
            verdict = RISK_REVIEW_REQUIRED if verdict != EMERGENCY_ACTION_REQUIRED else verdict
            reasons.append("mark_unusable")
        if halted:
            verdict = RISK_REVIEW_REQUIRED
            reasons.append("trading_halt")
        if (
            quote_age_seconds is not None
            and quote_age_seconds > self.settings.latest_quote_max_age_seconds * 20
        ):
            verdict = RISK_REVIEW_REQUIRED
            reasons.append("stale_quote")
        if spread_bps is not None and spread_bps > self.settings.max_order_spread_bps:
            verdict = WATCH
            reasons.append("spread_wide")
        if broker_qty is not None and abs(broker_qty - qty) > 1e-6:
            verdict = RECONCILIATION_REQUIRED
            reasons.append("broker_qty_drift")
        if lifecycle.reconciliation_required:
            verdict = RECONCILIATION_REQUIRED
            reasons.append("flagged_reconciliation")

        # Stop proximity / trigger. `qty > 0` and a bare `price <= stop` made
        # every exit rule below long-only: a short's stop sits above the mark,
        # so it could never trigger, never take profit and never give back.
        # The short book had no exit at all bar a manual close.
        long_side = qty >= 0
        if stop is not None and price > 0 and qty != 0:
            if (price <= float(stop)) if long_side else (price >= float(stop)):
                verdict = EXIT_INTENT_REQUIRED
                reasons.append("stop_triggered")
                await self.bus.publish(
                    event_type="STOP_TRIGGERED",
                    source="position_monitor",
                    symbols=[lifecycle.symbol],
                    deduplication_key=f"stop:{lifecycle.id}:{now.strftime('%Y%m%d%H%M')}",
                    position_id=lifecycle.id,
                    requires_analysis=False,
                    requires_execution_review=True,
                    bypass_cooldown=True,
                    importance="critical",
                    payload={
                        "stop": stop,
                        "price": price,
                        "venue": getattr(lifecycle, "venue", None) or "US",
                    },
                )
            else:
                dist = abs(price - float(stop)) / price * 100.0
                if dist < 1.0:
                    verdict = WATCH if verdict == HEALTHY else verdict
                    reasons.append("stop_proximity")

        # Take profit
        tp = lifecycle.take_profit_price
        if (
            tp is not None
            and qty != 0
            and ((price >= float(tp)) if long_side else (0 < price <= float(tp)))
        ):
            verdict = EXIT_INTENT_REQUIRED if verdict != EMERGENCY_ACTION_REQUIRED else verdict
            reasons.append("take_profit_triggered")
            await self.bus.publish(
                event_type="TAKE_PROFIT_TRIGGERED",
                source="position_monitor",
                symbols=[lifecycle.symbol],
                deduplication_key=f"tp:{lifecycle.id}:{now.strftime('%Y%m%d%H%M')}",
                position_id=lifecycle.id,
                requires_analysis=False,
                requires_execution_review=True,
                importance="high",
                payload={
                    "take_profit": tp,
                    "price": price,
                    "venue": getattr(lifecycle, "venue", None) or "US",
                },
            )

        # Once a trade has been a real winner, it may not close as a loss.
        hz = str((lifecycle.exit_policy or {}).get("horizon") or "") or None
        peak = await self._remember_peak_price(lifecycle, price=price)
        trough = await self._remember_trough_price(lifecycle, price=price)
        # A short's best print is its lowest, not its highest.
        best = peak if long_side else trough
        lock = None
        if entry > 0:
            from app.universe.book_strategy import lock_level

            lock = lock_level(entry=entry, take_profit=tp, horizon=hz, long_side=long_side)
        if (
            mark is not None
            and qty != 0
            and entry > 0
            and best is not None
            and lock is not None
            and ((best >= lock) if long_side else (best <= lock))
            and ((price < entry) if long_side else (price > entry))
            and "take_profit_triggered" not in reasons
        ):
            verdict = EXIT_INTENT_REQUIRED if verdict != EMERGENCY_ACTION_REQUIRED else verdict
            reasons.append("giveback_to_loss")
            await self.bus.publish(
                event_type="TAKE_PROFIT_TRIGGERED",
                source="position_monitor",
                symbols=[lifecycle.symbol],
                deduplication_key=f"giveback:{lifecycle.id}:{now.date().isoformat()}",
                position_id=lifecycle.id,
                requires_analysis=False,
                requires_execution_review=True,
                bypass_cooldown=True,
                importance="high",
                payload={
                    "best": best,
                    "lock": lock,
                    "entry": entry,
                    "price": price,
                    "venue": getattr(lifecycle, "venue", None) or "US",
                },
            )
        elif (
            mark is not None
            and qty != 0
            and entry > 0
            and lock is not None
            and ((price >= lock) if long_side else (price <= lock))
            and stop is not None
            and ((float(stop) < entry) if long_side else (float(stop) > entry))
        ):
            lifecycle.stop_price = round(float(entry), 4)
            policy = dict(lifecycle.exit_policy or {})
            policy["stop_loss"] = lifecycle.stop_price
            policy["stop_source"] = "breakeven_trail"
            lifecycle.exit_policy = policy
            if bool(lifecycle.protection_submitted):
                lifecycle.protection_submitted = False

        # Max holding: scalp/day flatten; short/medium overnight is a review, not a stop.
        if lifecycle.opened_at and lifecycle.max_holding_minutes:
            opened = lifecycle.opened_at
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=UTC)
            held = (now - opened).total_seconds() / 60.0
            if held >= lifecycle.max_holding_minutes:
                hard_exit = flatten_on_max_holding(lifecycle)
                if hard_exit:
                    verdict = (
                        EXIT_INTENT_REQUIRED
                        if verdict not in {EMERGENCY_ACTION_REQUIRED}
                        else verdict
                    )
                    reasons.append("max_holding_time")
                else:
                    verdict = (
                        RISK_REVIEW_REQUIRED
                        if verdict not in {EMERGENCY_ACTION_REQUIRED, EXIT_INTENT_REQUIRED}
                        else verdict
                    )
                    reasons.append("max_holding_review")
                await self.bus.publish(
                    event_type="MAX_HOLDING_TIME_REACHED",
                    source="position_monitor",
                    symbols=[lifecycle.symbol],
                    deduplication_key=f"hold:{lifecycle.id}:{now.date().isoformat()}",
                    position_id=lifecycle.id,
                    requires_analysis=hard_exit is False,
                    requires_risk_review=not hard_exit,
                    requires_execution_review=hard_exit,
                    bypass_cooldown=hard_exit,
                    importance="high" if hard_exit else "medium",
                    payload={
                        "held_minutes": round(held, 1),
                        "max_holding_minutes": lifecycle.max_holding_minutes,
                        "horizon": str((lifecycle.exit_policy or {}).get("horizon") or ""),
                        "flatten": hard_exit,
                        "venue": getattr(lifecycle, "venue", None) or "US",
                    },
                )

        # Protection order missing. `qty > 0` here meant a short position was
        # never reported as unprotected, so the whole short book ran naked —
        # _submit_protection_stop picks the side itself and handles either.
        if not lifecycle.protection_submitted and abs(qty) > 0 and stop is not None:
            verdict = WATCH if verdict == HEALTHY else verdict
            reasons.append("protection_order_missing")

        # Portfolio risk
        if daily_pnl_pct <= -self.settings.daily_max_loss_pct:
            verdict = EMERGENCY_ACTION_REQUIRED
            reasons.append("daily_loss_limit")
        if drawdown_pct >= self.settings.max_drawdown_pct:
            verdict = EMERGENCY_ACTION_REQUIRED
            reasons.append("drawdown_limit")

        weight = (abs(qty) * price / equity * 100.0) if equity and price else 0.0
        if weight > self.settings.max_position_pct * 1.1:
            verdict = RISK_REVIEW_REQUIRED if verdict == HEALTHY else verdict
            reasons.append("position_concentration")

        snap = await self._snapshot(lifecycle, price=price, equity=equity)
        if mark is not None:
            lifecycle.current_price = mark
            lifecycle.unrealized_pl = (mark - entry) * qty if entry else 0.0
        lifecycle.last_monitor_verdict = verdict
        await self.session.flush()
        return MonitorResult(
            verdict=verdict, symbol=lifecycle.symbol, reasons=reasons, snapshot_id=str(snap.id)
        )

    async def _snapshot(
        self, lifecycle: PositionLifecycle, *, price: float, equity: float
    ) -> PositionSnapshotRecord:
        qty = float(lifecycle.quantity or 0)
        entry = float(lifecycle.average_entry_price or 0)
        mv = qty * price
        upnl = (price - entry) * qty if entry else 0.0
        upnl_pct = ((price - entry) / entry * 100.0) if entry else 0.0
        weight = (abs(mv) / equity * 100.0) if equity else 0.0
        stop = lifecycle.stop_price
        dist = None
        if stop is not None and price > 0:
            dist = (price - float(stop)) / price * 100.0
        held = None
        if lifecycle.opened_at:
            opened = lifecycle.opened_at
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=UTC)
            held = (datetime.now(UTC) - opened).total_seconds() / 60.0
        snap = PositionSnapshotRecord(
            id=uuid4(),
            position_lifecycle_id=lifecycle.id,
            symbol=lifecycle.symbol,
            quantity=qty,
            market_value=mv,
            average_entry_price=entry or None,
            current_price=price,
            unrealized_pl=upnl,
            unrealized_pl_pct=upnl_pct,
            realized_pl=float(lifecycle.realized_pl or 0),
            portfolio_weight_pct=weight,
            stop_price=stop,
            distance_to_stop_pct=dist,
            take_profit_state=lifecycle.take_profit_state,
            holding_minutes=held,
            risk_amount=None,
            data_quality=1.0 if price > 0 else 0.0,
            as_of=datetime.now(UTC),
            source="position_monitor",
        )
        self.session.add(snap)
        await self.session.flush()
        return snap

    async def ensure_lifecycle_from_broker(
        self,
        *,
        symbol: str,
        quantity: float,
        avg_entry: float,
        decision_id: UUID | None = None,
        stop_price: float | None = None,
        current_price: float | None = None,
        venue: str | None = None,
        currency: str | None = None,
        con_id: int | None = None,
    ) -> PositionLifecycle:
        from app.market.venues import venue_for_symbol

        resolved_venue = venue_for_symbol(
            symbol, self.settings, currency=currency, venue=venue
        ).value
        existing = None
        if con_id:
            existing = (
                await self.session.execute(
                    select(PositionLifecycle)
                    .where(PositionLifecycle.con_id == int(con_id))
                    .where(PositionLifecycle.status.in_(_ACTIVE_LIFECYCLE_STATUSES))
                    .limit(1)
                )
            ).scalar_one_or_none()
        if existing is None:
            existing = (
                await self.session.execute(
                    select(PositionLifecycle)
                    .where(PositionLifecycle.symbol == symbol.upper())
                    .where(PositionLifecycle.venue == resolved_venue)
                    .where(PositionLifecycle.status.in_(_ACTIVE_LIFECYCLE_STATUSES))
                    .limit(1)
                )
            ).scalar_one_or_none()
        px = float(usable_mark(current_price, avg_entry) or 0.0)
        if existing:
            if abs(float(existing.quantity or 0) - quantity) > 1e-6:
                # A stop for the previous size does not establish protection
                # after an add, reduction or direction change.
                existing.protection_submitted = False
            existing.quantity = quantity
            existing.average_entry_price = avg_entry
            existing.venue = resolved_venue
            if currency:
                existing.currency = currency
            if con_id:
                existing.con_id = int(con_id)
            if px > 0:
                existing.current_price = px
            if existing.status == "PENDING_CLOSE" and quantity > 0:
                # Broker still holds size — do not spawn a second OPEN row (uq_lifecycles_con_id_open).
                existing.status = "OPEN"
                existing.closed_at = None
                meta = dict(existing.metadata_json or {})
                meta.pop("closed_by", None)
                meta.pop("closed_at", None)
                meta["reopened_by"] = "broker_position_sync"
                existing.metadata_json = meta
            if stop_price is not None and existing.stop_price is None:
                existing.stop_price = stop_price
                policy = dict(existing.exit_policy or {})
                policy["stop_loss"] = stop_price
                existing.exit_policy = policy
            await self._attach_entry_attribution(existing)
            self._freeze_entry_trial(existing)
            await self._open_method_trial(existing, captured_at_open=False)
            # A live row keeps the book it is already recorded under. This
            # used to re-read the current watchlist on every sync, so a
            # recorded day position became medium overnight and its armed
            # time-stop stopped flattening. Only a row that never carried an
            # assignment is initialised here, from the frozen entry record
            # first and today's watchlist only as a last resort.
            policy = dict(existing.exit_policy or {})
            if stop_price is not None:
                policy["stop_loss"] = existing.stop_price
            assigned = recorded_horizon(existing)
            hz = assigned or await self._live_horizon(existing)
            if hz:
                from app.universe.horizons import (
                    closing_policy_for_horizon,
                    overnight_allowed_for_horizon,
                    policy_for,
                )

                policy["horizon"] = hz
                if assigned is None:
                    # First assignment carries the book's own defaults with it.
                    existing.overnight_allowed = (
                        bool(policy["overnight_allowed"])
                        if policy.get("overnight_allowed") is not None
                        else overnight_allowed_for_horizon(hz)
                    )
                    existing.closing_policy = (
                        str(policy["closing_policy"])
                        if policy.get("closing_policy")
                        else closing_policy_for_horizon(hz)
                    )
                    policy["overnight_allowed"] = bool(existing.overnight_allowed)
                    policy["closing_policy"] = str(existing.closing_policy)
                if existing.max_holding_minutes is None:
                    try:
                        existing.max_holding_minutes = (
                            int(policy_for(hz).max_holding_minutes or 0) or None
                        )
                    except ValueError:
                        pass
                if policy.get("overnight_allowed") is None:
                    policy["overnight_allowed"] = bool(existing.overnight_allowed)
                if not policy.get("closing_policy") and existing.closing_policy:
                    policy["closing_policy"] = str(existing.closing_policy)
            existing.exit_policy = policy
            if existing.stop_price is None:
                await self.stamp_horizon_stop_if_missing(existing)
            await self.session.flush()
            return existing
        holding = await self._default_max_holding(symbol)
        overnight = await self._overnight_allowed(symbol)
        hz = await self._watchlist_horizon(symbol)
        from app.universe.horizons import closing_policy_for_horizon

        closing = closing_policy_for_horizon(hz) if hz else self.settings.default_closing_policy
        exit_policy: dict = {
            "stop_loss": stop_price,
            "overnight_allowed": overnight,
            "closing_policy": closing,
        }
        if hz:
            exit_policy["horizon"] = hz
        from app.execution.paper_support import TAG, filled_entry, paper_scope

        support_order = None
        if quantity > 0 and paper_scope(self.settings):
            support_order = await filled_entry(
                self.session, symbol.upper(), resolved_venue, quantity
            )
        if support_order is not None:
            stop_price = support_order.stop_price
            decision_id = support_order.decision_id
            exit_policy.update(stop_loss=stop_price, initial_stop_strategy=TAG)
        row = PositionLifecycle(
            id=uuid4(),
            symbol=symbol.upper(),
            status="OPEN",
            quantity=quantity,
            average_entry_price=avg_entry,
            current_price=px or avg_entry,
            venue=resolved_venue,
            currency=currency,
            con_id=int(con_id) if con_id else None,
            stop_price=stop_price,
            decision_id=decision_id,
            opened_at=datetime.now(UTC),
            overnight_allowed=overnight,
            closing_policy=closing,
            protection_submitted=False,
            max_holding_minutes=holding,
            exit_policy=exit_policy,
        )
        self.session.add(row)
        await self.session.flush()
        if row.stop_price is None:
            await self.stamp_horizon_stop_if_missing(row)
        if row.take_profit_price is None:
            await self.stamp_horizon_take_profit_if_missing(row)
        await self._attach_entry_attribution(row)
        self._freeze_entry_trial(row)
        await self._open_method_trial(row, captured_at_open=True)
        await self.session.flush()
        return row

    async def _stamp_close_from_fills(
        self, lc: PositionLifecycle, *, observed_at: datetime
    ) -> None:
        """Price a flat close from executions. A missing fill is unknown, not the last mark."""
        from app.intraday.fills import load_fill_records
        from app.intraday.pnl import as_utc, reconstruct_fifo, stamp_lifecycle_close_pnl

        fills, _skipped = await load_fill_records(self.session, symbol=str(lc.symbol or ""))
        venue = str(getattr(lc, "venue", "") or "").upper()
        if venue and any(fill.venue == venue for fill in fills):
            fills = [fill for fill in fills if fill.venue == venue]
        currency = str(getattr(lc, "currency", "") or "").upper()
        ledger = reconstruct_fifo(fills)
        books = ledger.books
        if currency and any(book.currency == currency for book in books):
            books = [book for book in books if book.currency == currency]
        opened = getattr(lc, "opened_at", None)
        opened_at = as_utc(opened) if isinstance(opened, datetime) else None
        closes = []
        for book in books:
            for close in book.closes:
                if close.closed_at is None:
                    continue
                if opened_at is not None and as_utc(close.closed_at) < opened_at:
                    continue
                closes.append(close)
        known = [close for close in closes if close.gross_pnl is not None]
        unknown = [close for close in closes if close.gross_pnl is None]
        if known and not unknown:
            gross = round(sum(float(close.gross_pnl or 0.0) for close in known), 4)
            fee_parts = [close.fee for close in known]
            if all(part is not None for part in fee_parts):
                fee = round(sum(float(part or 0.0) for part in fee_parts), 4)
                stamp_lifecycle_close_pnl(
                    lc,
                    realized=round(gross - fee, 4),
                    filled_at=max(as_utc(close.closed_at) for close in known if close.closed_at),
                    basis="fill",
                )
            else:
                stamp_lifecycle_close_pnl(
                    lc,
                    realized=gross,
                    filled_at=max(as_utc(close.closed_at) for close in known if close.closed_at),
                    basis="fill_gross",
                )
            return
        stamp_lifecycle_close_pnl(lc)
        if lc.closed_at is None:
            lc.closed_at = observed_at

    async def sync_from_broker_positions(
        self,
        positions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Upsert OPEN lifecycles from broker position rows; close flats.

        Expected keys per row: symbol, qty (or quantity), avg_entry_price,
        optional current_price / market_value / stop_price.
        """
        held: dict[tuple[str, str], dict[str, Any]] = {}
        upserted = 0
        for raw in positions:
            symbol = str(raw.get("symbol") or "").upper()
            qty = float(raw.get("qty") if raw.get("qty") is not None else raw.get("quantity") or 0)
            if not symbol or abs(qty) < 1e-12:
                continue
            avg = float(raw.get("avg_entry_price") or raw.get("average_entry_price") or 0)
            mv = raw.get("market_value")
            cur = raw.get("current_price")
            if cur is None and mv is not None and qty:
                cur = float(mv) / abs(qty)
            stop = raw.get("stop_price")
            exchange = str(raw.get("exchange") or "") or None
            currency = str(raw.get("currency") or "") or None
            from app.market.venues import venue_for_symbol

            venue = venue_for_symbol(
                symbol, self.settings, exchange=exchange, currency=currency
            ).value
            con_id = int(raw.get("con_id") or 0) or None
            await self.ensure_lifecycle_from_broker(
                symbol=symbol,
                quantity=qty,
                avg_entry=avg,
                stop_price=float(stop) if stop is not None else None,
                current_price=float(cur) if cur is not None else None,
                venue=venue,
                currency=currency,
                con_id=con_id,
            )
            held[(symbol, venue)] = raw
            upserted += 1

        open_rows = await self.list_lifecycles()
        closed = 0
        now = datetime.now(UTC)
        for lc in open_rows:
            key = (lc.symbol.upper(), (getattr(lc, "venue", None) or "US").upper())
            if key in held:
                continue
            if lc.status in {"OPEN", "ADDING", "REDUCING", "PENDING_OPEN", "PENDING_CLOSE"}:
                await self._stamp_close_from_fills(lc, observed_at=now)
                lc.status = "CLOSED"
                lc.quantity = 0.0
                if lc.closed_at is None:
                    lc.closed_at = now
                    meta = dict(lc.metadata_json or {})
                    meta["closed_at_source"] = "broker_flat_observed"
                    lc.metadata_json = meta
                meta = dict(lc.metadata_json or {})
                meta["closed_by"] = "broker_position_sync"
                meta["closed_at"] = lc.closed_at.isoformat() if lc.closed_at else now.isoformat()
                lc.metadata_json = meta
                from app.universe.entry_attribution import stamp_lifecycle_exit_reason

                stamp_lifecycle_exit_reason(
                    lc,
                    raw=str(meta.get("exit_reason_raw") or meta.get("closed_by") or ""),
                    thesis=str((meta.get("exit_draft") or {}).get("reason") or ""),
                )
                from app.performance.method_trial_store import complete_method_trial

                await complete_method_trial(self.session, lc)
                closed += 1
        await self.session.flush()
        return {
            "upserted": upserted,
            "closed": closed,
            "held": [f"{s}:{v}" for s, v in sorted(held.keys())],
        }

    async def stamp_horizon_take_profit_if_missing(
        self, lifecycle: PositionLifecycle
    ) -> float | None:
        """Attach the book's target as take_profit_price when the row has none."""
        if lifecycle.take_profit_price is not None:
            return float(lifecycle.take_profit_price)
        ref = float(lifecycle.average_entry_price or 0)
        if ref <= 0:
            return None
        from app.universe.book_strategy import horizon_for_symbol, playbook_take_profit

        hz = await self._live_horizon(lifecycle) or horizon_for_symbol(lifecycle.symbol)
        tp = playbook_take_profit(entry=ref, horizon=hz)
        if tp is None:
            return None
        lifecycle.take_profit_price = tp
        policy = dict(lifecycle.exit_policy or {})
        policy["take_profit"] = tp
        policy["horizon"] = hz
        lifecycle.exit_policy = policy
        await self.session.flush()
        return float(tp)

    async def _remember_peak_price(
        self, lifecycle: PositionLifecycle, *, price: float
    ) -> float | None:
        policy = dict(lifecycle.exit_policy or {})
        cached = policy.get("peak_price")
        peak = float(price or 0)
        if cached is not None:
            try:
                peak = max(peak, float(cached))
            except (TypeError, ValueError):
                pass
        elif lifecycle.id is not None:
            hist = (
                await self.session.execute(
                    select(func.max(PositionSnapshotRecord.current_price)).where(
                        PositionSnapshotRecord.position_lifecycle_id == lifecycle.id
                    )
                )
            ).scalar_one_or_none()
            if hist is not None:
                peak = max(peak, float(hist))
        if peak <= 0:
            return None
        if cached is None or float(cached) < peak:
            policy["peak_price"] = peak
            lifecycle.exit_policy = policy
        return peak

    async def _remember_trough_price(
        self, lifecycle: PositionLifecycle, *, price: float
    ) -> float | None:
        policy = dict(lifecycle.exit_policy or {})
        cached = policy.get("trough_price")
        trough = float(price or 0)
        if trough <= 0:
            return None
        if cached is not None:
            try:
                trough = min(trough, float(cached))
            except (TypeError, ValueError):
                pass
        elif lifecycle.id is not None:
            hist = (
                await self.session.execute(
                    select(func.min(PositionSnapshotRecord.current_price)).where(
                        PositionSnapshotRecord.position_lifecycle_id == lifecycle.id
                    )
                )
            ).scalar_one_or_none()
            if hist is not None and float(hist) > 0:
                trough = min(trough, float(hist))
        if cached is None or float(cached) > trough:
            policy["trough_price"] = trough
            lifecycle.exit_policy = policy
        return trough

    async def _attach_entry_attribution(self, lifecycle: PositionLifecycle) -> None:
        from app.universe.entry_attribution import copy_entry_attribution_to_lifecycle

        await copy_entry_attribution_to_lifecycle(self.session, lifecycle)
        await self.session.flush()

    def _freeze_entry_trial(self, lifecycle: PositionLifecycle) -> None:
        """Write the technique once. A later horizon change does not rewrite it."""
        from app.performance.trade_lesson import freeze_entry_trial
        from app.universe.entry_attribution import read_attribution

        meta = dict(lifecycle.metadata_json or {})
        if isinstance(meta.get("trial"), dict) and meta["trial"].get("frozen") is True:
            return
        attr = read_attribution(lifecycle)
        policy = dict(lifecycle.exit_policy or {})
        opened = lifecycle.opened_at
        score = meta.get("entry_score")
        if score is None:
            score = meta.get("probability_estimate")
        meta["trial"] = freeze_entry_trial(
            meta.get("trial") if isinstance(meta.get("trial"), dict) else None,
            {
                "horizon": policy.get("horizon"),
                "entry_reason": attr.get("entry_timing"),
                "entry_source": attr.get("entry_source"),
                "trend_at_entry": attr.get("trend_at_entry"),
                "score": score,
                "stop_price": lifecycle.stop_price,
                "target_price": lifecycle.take_profit_price,
                "venue": lifecycle.venue,
                "currency": lifecycle.currency,
                "decision_id": str(lifecycle.decision_id) if lifecycle.decision_id else None,
                "entry_price": lifecycle.average_entry_price,
                "intended_hold_minutes": lifecycle.max_holding_minutes,
                "opened_at": opened.isoformat() if opened is not None else None,
            },
        )
        lifecycle.metadata_json = meta

    async def _open_method_trial(
        self, lifecycle: PositionLifecycle, *, captured_at_open: bool
    ) -> None:
        from app.performance.method_trial_store import open_method_trial

        await open_method_trial(self.session, lifecycle, captured_at_open=captured_at_open)

    async def stamp_horizon_stop_if_missing(self, lifecycle: PositionLifecycle) -> float | None:
        """Attach the watchlist book's ATR/pct stop when the row has none.

        Broker sync never carries IBKR stop_price, so hard-stops were a no-op
        on every open name. Idempotent: leaves an existing stop untouched.
        """
        if lifecycle.stop_price is not None:
            return float(lifecycle.stop_price)
        ref = float(lifecycle.average_entry_price or lifecycle.current_price or 0)
        if ref <= 0:
            return None
        from app.universe.book_strategy import horizon_for_symbol
        from app.universe.horizons import policy_for, suggested_long_stop

        hz = await self._live_horizon(lifecycle) or horizon_for_symbol(lifecycle.symbol)
        try:
            pol = policy_for(hz)
        except ValueError:
            return None
        atr = await self._latest_atr(lifecycle.symbol)
        stop = suggested_long_stop(reference=ref, atr=atr, policy=pol)
        if stop is None:
            return None
        lifecycle.stop_price = stop
        policy = dict(lifecycle.exit_policy or {})
        policy["stop_loss"] = stop
        policy["stop_source"] = "horizon_policy"
        policy["horizon"] = hz
        lifecycle.exit_policy = policy
        await self.session.flush()
        return float(stop)

    async def _latest_atr(self, symbol: str) -> float | None:
        from app.models import MarketSnapshot

        row = (
            await self.session.execute(
                select(MarketSnapshot)
                .where(MarketSnapshot.symbol == symbol.upper())
                .order_by(MarketSnapshot.as_of.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None or row.atr_14 is None:
            return None
        atr = float(row.atr_14)
        return atr if atr > 0 else None

    async def _live_horizon(self, lifecycle: PositionLifecycle) -> str | None:
        """Book that governs this open row's exits.

        Order of trust: the assignment the row already carries, then the
        frozen entry record, and only then today's watchlist for a row that
        has never been assigned. The live assignment comes first so an
        explicit exit-policy edit is not reverted by old entry provenance.
        """
        from app.performance.entry_provenance import frozen_horizon

        return (
            recorded_horizon(lifecycle)
            or known_book(frozen_horizon(lifecycle))
            or known_book(await self._watchlist_horizon(lifecycle.symbol))
        )

    async def _watchlist_horizon(self, symbol: str) -> str | None:
        from app.models import WatchlistSymbol

        row = (
            await self.session.execute(
                select(WatchlistSymbol).where(WatchlistSymbol.symbol == symbol.upper()).limit(1)
            )
        ).scalar_one_or_none()
        return None if row is None else str(row.horizon)

    async def _default_max_holding(self, symbol: str) -> int | None:
        """Prefer watchlist horizon policy; otherwise leave unset."""
        from app.universe.horizons import policy_for

        horizon = await self._watchlist_horizon(symbol)
        if horizon is None:
            return None
        try:
            return int(policy_for(horizon).max_holding_minutes or 0) or None
        except ValueError:
            return None

    async def _overnight_allowed(self, symbol: str) -> bool:
        """Scalp/day books default to flatten; short/medium may hold overnight."""
        from app.universe.horizons import overnight_allowed_for_horizon

        return overnight_allowed_for_horizon(await self._watchlist_horizon(symbol))
