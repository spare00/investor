"""Deterministic Execution Validator — last gate before broker submit."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.execution.safety_controls import TradingControls, trading_controls
from app.market.venues import get_venue_spec, venue_for_symbol
from app.observability import entry_funnel as funnel
from app.risk import DeterministicRiskEngine, PortfolioRiskView, TradeIntent, engine_from_settings
from app.schemas.cio import CIODecision, SymbolActionPlan
from app.schemas.common import PortfolioAction, SymbolAction

logger = get_logger(__name__)

ENTRY_ACTIONS = {
    SymbolAction.STRONG_BUY,
    SymbolAction.BUY,
    SymbolAction.SCALE_IN,
    SymbolAction.HEDGE,
}

EXIT_ACTIONS = {
    SymbolAction.SELL,
    SymbolAction.PARTIAL_SELL,
    SymbolAction.REDUCE,
}

ANALYSIS_ONLY_PORTFOLIO = {
    PortfolioAction.NO_TRADE,
    PortfolioAction.HOLD,
}

RISK_INCREASING_PORTFOLIO = {
    PortfolioAction.STRONG_BUY,
    PortfolioAction.BUY,
    PortfolioAction.SCALE_IN,
    PortfolioAction.HEDGE,
}


@dataclass(slots=True)
class ValidatedOrderIntent:
    symbol: str
    side: str
    quantity: float
    order_type: str
    limit_price: float | None
    stop_price: float | None
    idempotency_key: str
    decision_id: str
    thesis: str
    venue: str | None = None  # US | AU
    con_id: int | None = None  # IBKR Contract ID when known
    time_in_force: str | None = None
    attribution: dict[str, str] | None = None


@dataclass(slots=True)
class ExecutionValidationResult:
    approved: bool
    intents: list[ValidatedOrderIntent] = field(default_factory=list)
    rejections: list[str] = field(default_factory=list)
    validated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    funnel_events: list[dict] = field(default_factory=list)


class ExecutionValidator:
    """
    CIO output → order intents, only if:
    - trading controls allow new orders
    - risk_approval is true for risk-increasing actions
    - Hard Veto re-check passes on latest portfolio/prices
    - allowlist required for new entries only (exits allowed for any held symbol)
    - stops required for entries
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        engine: DeterministicRiskEngine | None = None,
        controls: TradingControls | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.engine = engine or engine_from_settings(self.settings)
        self.controls = controls or trading_controls

    def validate(
        self,
        decision: CIODecision,
        *,
        portfolio: PortfolioRiskView,
        latest_prices: dict[str, float],
        data_quality_score: float,
        market_session_clear: bool = True,
        broker_data_consistent: bool = True,
        seen_idempotency_keys: set[str] | None = None,
        workflow_id: str | None = None,
        entry_universe: set[str] | None = None,
        horizon_by_symbol: dict[str, str] | None = None,
        block_new_entries: bool = False,
    ) -> ExecutionValidationResult:
        funnel_ctx = funnel.funnel_context(
            workflow_id=workflow_id,
            run_ref=str(decision.decision_id),
            observed_at=decision.timestamp,
            venue=(getattr(decision.trace, "book", None) or {}).get("venue"),
            session_date=(getattr(decision.trace, "book", None) or {}).get("session_date"),
            settings=self.settings,
        )
        plan_count = len(decision.symbol_actions)

        def _result(**kwargs) -> ExecutionValidationResult:
            result = ExecutionValidationResult(**kwargs)
            funnel.emit(
                logger,
                [
                    funnel.stage_event(
                        funnel_ctx,
                        funnel.STAGE_VALIDATOR_RESULT,
                        funnel.STATUS_PASS if result.approved else funnel.STATUS_DROP,
                        reason="batch_approved"
                        if result.approved
                        else "batch_rejected:" + ";".join(result.rejections),
                        count=len(result.intents),
                    )
                ],
            )
            result.funnel_events = list(funnel_ctx.events)
            return result

        if not self.controls.is_new_order_allowed():
            snap = self.controls.snapshot()
            reason = f"trading_controls:{snap.state.value}:{snap.reason}"
            funnel.emit(
                logger,
                [
                    funnel.stage_event(
                        funnel_ctx,
                        funnel.STAGE_VALIDATOR_INPUT,
                        funnel.STATUS_DROP,
                        reason=reason,
                        count=plan_count,
                    )
                ],
            )
            return _result(
                approved=False,
                rejections=[reason],
            )

        if decision.portfolio_action in RISK_INCREASING_PORTFOLIO and not decision.risk_approval:
            funnel.emit(
                logger,
                [
                    funnel.stage_event(
                        funnel_ctx,
                        funnel.STAGE_VALIDATOR_INPUT,
                        funnel.STATUS_DROP,
                        reason="cio_risk_approval_false",
                        count=plan_count,
                    )
                ],
            )
            return _result(
                approved=False,
                rejections=["cio_risk_approval_false"],
            )

        # HOLD / NO_TRADE means no new risk. Per-symbol SELL / REDUCE / PARTIAL_SELL
        # still execute — local CIO often HOLDs the book while flattening 단타.
        skip_entries = block_new_entries or decision.portfolio_action in ANALYSIS_ONLY_PORTFOLIO

        funnel.emit(
            logger,
            funnel.stage_counts(
                funnel_ctx,
                {funnel.STAGE_VALIDATOR_INPUT: plan_count},
                stages=(funnel.STAGE_VALIDATOR_INPUT,),
            ),
        )

        if decision.portfolio_action == PortfolioAction.STAY_CASH and not decision.symbol_actions:
            return _result(approved=True, intents=[], rejections=[])

        intents: list[ValidatedOrderIntent] = []
        entry_rejections: list[str] = []
        exit_rejections: list[str] = []
        horizons = horizon_by_symbol or {}
        seen = seen_idempotency_keys or set()
        funnel_events: list[funnel.FunnelEvent] = []

        def _candidate(plan: SymbolActionPlan, status: str, reason: str) -> None:
            funnel_events.append(
                funnel.stage_event(
                    funnel_ctx,
                    funnel.STAGE_VALIDATOR_CANDIDATE,
                    status,
                    reason=reason,
                    symbol=plan.symbol,
                    horizon=horizons.get(plan.symbol.upper()),
                )
            )

        for plan in decision.symbol_actions:
            if plan.action in {SymbolAction.HOLD, SymbolAction.NO_TRADE, SymbolAction.STAY_CASH}:
                _candidate(plan, funnel.STATUS_DROP, f"informational_action:{plan.action.value}")
                continue  # informational only — not an order, not a rejection
            # The originating book knows dynamic candidates not in the static
            # allowlist. Exits without a book use the held position's venue.
            book_venue = (getattr(decision.trace, "book", None) or {}).get("venue")
            held_venues = {
                p.venue
                for p in portfolio.positions
                if p.symbol.upper() == plan.symbol.upper() and p.quantity
            }
            plan_venue = venue_for_symbol(
                plan.symbol,
                self.settings,
                venue=book_venue or (next(iter(held_venues)) if len(held_venues) == 1 else None),
            ).value
            plan_allowlist = (
                entry_universe
                if entry_universe is not None
                else self.settings.allowlist_for_venue(plan_venue)
            )
            held_syms = [
                p.symbol
                for p in portfolio.positions
                if p.quantity and (getattr(p, "venue", None) or "US").upper() == plan_venue
            ]
            result = self._validate_plan(
                decision,
                plan,
                portfolio=portfolio,
                latest_prices=latest_prices,
                data_quality_score=data_quality_score,
                market_session_clear=market_session_clear,
                broker_data_consistent=broker_data_consistent,
                seen=seen,
                workflow_id=workflow_id,
                allowlist=plan_allowlist,
                horizon_by_symbol=horizons,
                held_symbols=held_syms,
                block_new_entries=skip_entries,
                venue=plan_venue,
            )
            if result is None:
                _candidate(plan, funnel.STATUS_DROP, "new_entry_skipped_by_caller_block")
                continue  # skipped (e.g. new entry in closing window)
            if isinstance(result, str):
                _candidate(plan, funnel.STATUS_DROP, result)
                if plan.action in EXIT_ACTIONS:
                    exit_rejections.append(result)
                else:
                    entry_rejections.append(result)
            else:
                _candidate(plan, funnel.STATUS_PASS, f"validated_{result.side}_intent")
                intents.append(result)
                seen.add(result.idempotency_key)

        funnel.emit(
            logger,
            [
                *funnel_events,
                funnel.stage_event(
                    funnel_ctx,
                    funnel.STAGE_VALIDATOR_CANDIDATE,
                    funnel.STATUS_PASS,
                    reason="validated_order_intents",
                    count=len(intents),
                ),
                funnel.stage_event(
                    funnel_ctx,
                    funnel.STAGE_VALIDATOR_CANDIDATE,
                    funnel.STATUS_DROP,
                    reason="rejected_candidates",
                    count=len(entry_rejections) + len(exit_rejections),
                ),
            ],
        )

        # New risk stays fail-closed. Flatten/reduce proceeds for every symbol
        # that passed so one bad exit cannot freeze the rest of the book.
        if entry_rejections:
            return _result(
                approved=False,
                intents=[],
                rejections=entry_rejections + exit_rejections,
            )
        if intents:
            return _result(approved=True, intents=intents, rejections=exit_rejections)
        if exit_rejections:
            return _result(approved=False, intents=[], rejections=exit_rejections)
        return _result(approved=True, intents=[], rejections=[])

    def _validate_plan(
        self,
        decision: CIODecision,
        plan: SymbolActionPlan,
        *,
        portfolio: PortfolioRiskView,
        latest_prices: dict[str, float],
        data_quality_score: float,
        market_session_clear: bool,
        broker_data_consistent: bool,
        seen: set[str],
        workflow_id: str | None,
        allowlist: set[str],
        horizon_by_symbol: dict[str, str] | None = None,
        held_symbols: list[str] | None = None,
        block_new_entries: bool = False,
        venue: str | None = None,
    ) -> ValidatedOrderIntent | str | None:
        from app.universe.caps import horizon_cap_violation

        symbol = plan.symbol.upper()
        if plan.action in ENTRY_ACTIONS and symbol not in allowlist:
            return f"{symbol}:not_in_allowlist"

        if plan.action in ENTRY_ACTIONS and block_new_entries:
            # Skip entries so exit intents in the same batch can still approve.
            return None

        if plan.action in ENTRY_ACTIONS and not decision.risk_approval:
            return f"{symbol}:entry_without_risk_approval"

        if (
            plan.action in ENTRY_ACTIONS
            and plan.stop_loss is None
            and not plan.invalidation.strip()
        ):
            return f"{symbol}:missing_stop_or_invalidation"

        horizons = horizon_by_symbol or {}
        held = (
            list(held_symbols)
            if held_symbols is not None
            else [p.symbol for p in portfolio.positions if p.quantity]
        )
        if plan.action in ENTRY_ACTIONS:
            cap = horizon_cap_violation(
                symbol=symbol,
                horizon_by_symbol=horizons,
                held_symbols=held,
                is_new_symbol=True,
            )
            if cap:
                return cap

        price = latest_prices.get(symbol)
        if price is None or price <= 0:
            return f"{symbol}:missing_latest_price"

        from app.market.live_prices import looks_like_stub_last, requires_live_market_prices

        if requires_live_market_prices(self.settings) and looks_like_stub_last(
            symbol, float(price)
        ):
            return f"{symbol}:stub_price_forbidden_for_orders"

        if plan.action in {SymbolAction.HOLD, SymbolAction.NO_TRADE, SymbolAction.STAY_CASH}:
            return f"{symbol}:non_executable_action"

        existing = next((p for p in portfolio.positions if p.symbol.upper() == symbol), None)
        sector = existing.sector if existing else "Unknown"

        # Size from risk engine using stop distance when opening/adding risk.
        qty = 0.0
        if plan.action in ENTRY_ACTIONS:
            side = "buy"
            if plan.stop_loss is None:
                return f"{symbol}:buy_requires_numeric_stop_for_sizing"
            risk_mult = 1.0
            hz = horizons.get(symbol)
            if hz:
                from app.universe.book_strategy import risk_mult_for_horizon

                risk_mult = risk_mult_for_horizon(
                    hz, firm_risk_pct=float(self.settings.risk_per_trade_pct)
                )
            sizing = self.engine.position_size(
                equity=portfolio.equity,
                entry_price=price,
                stop_price=plan.stop_loss,
                risk_mult=risk_mult,
            )
            qty = float(sizing.shares)
            target_pct = float(plan.target_position_pct or 0)
            if target_pct > 0 and price > 0 and portfolio.equity > 0:
                slot = int((portfolio.equity * target_pct / 100.0) // price)
                qty = float(min(qty, slot))
            if qty <= 0:
                return f"{symbol}:sized_to_zero"
            intent = TradeIntent(
                symbol=symbol,
                side="buy",
                quantity=qty,
                entry_price=price,
                stop_loss=plan.stop_loss,
                invalidation=plan.invalidation,
                sector=sector,
                idempotency_key=f"{decision.decision_id}:{symbol}:buy",
                venue=venue,
                currency=(get_venue_spec(venue).currency if venue else None),
            )
            pre = self.engine.evaluate_pretrade(
                portfolio,
                intent,
                allowlist=allowlist,
                data_quality_score=data_quality_score,
                market_session_clear=market_session_clear,
                broker_data_consistent=broker_data_consistent,
                seen_idempotency_keys=seen,
            )
            if not pre.approved:
                return f"{symbol}:hard_veto:{','.join(pre.hard_vetoes)}"
            qty = float(pre.adjusted_quantity or 0)
        else:
            # Reduce / flatten existing exposure (long → sell, short → buy to cover).
            if existing is None or existing.quantity == 0:
                return f"{symbol}:no_position_to_exit"
            held = abs(float(existing.quantity))
            if plan.action in {SymbolAction.PARTIAL_SELL, SymbolAction.REDUCE}:
                qty = max(1.0, held * 0.5)
            else:
                qty = held
            side = "sell" if existing.quantity > 0 else "buy"

        limit_price = None
        if plan.entry_zone is not None:
            limit_price = (plan.entry_zone.min + plan.entry_zone.max) / 2.0

        order_type = plan.order_type.value
        # Exits: prefer market so stub/offline quotes cannot park unfillable limits.
        if plan.action not in ENTRY_ACTIONS:
            order_type = "market"
            limit_price = None
        elif (
            plan.action in ENTRY_ACTIONS
            and plan.entry_zone is None
            and order_type
            in {
                "limit",
                "stop_limit",
            }
        ):
            # CIO often omits entry_zone; a last-print limit sits unfilled through RTH.
            order_type = "market"
            limit_price = None
        elif order_type in {"limit", "stop_limit"} and limit_price is None:
            if price and price > 0:
                limit_price = float(price)
            else:
                return f"{symbol}:limit_order_missing_price"

        if plan.action in ENTRY_ACTIONS and limit_price is not None and price and price > 0:
            drift_bps = abs(float(limit_price) - float(price)) / float(price) * 10_000.0
            max_drift = float(self.settings.max_entry_limit_drift_bps)
            if drift_bps > max_drift:
                return f"{symbol}:limit_too_far_from_last:{drift_bps:.0f}bps"

        from app.brokers.pricing import round_equity_price
        from app.universe.entry_attribution import attribution_from_plan

        if limit_price is not None:
            limit_price = round_equity_price(float(limit_price))
        stop_for_intent = (
            round_equity_price(float(plan.stop_loss)) if plan.stop_loss is not None else None
        )

        key = f"{workflow_id or decision.decision_id}:{symbol}:{side}:{plan.action.value}"
        if key in seen:
            return f"{symbol}:duplicate_idempotency_key"

        attr = attribution_from_plan(plan)
        return ValidatedOrderIntent(
            symbol=symbol,
            side=side,
            quantity=qty,
            order_type=order_type,
            limit_price=limit_price,
            stop_price=stop_for_intent,
            idempotency_key=key,
            decision_id=str(decision.decision_id),
            thesis=plan.thesis,
            attribution=attr or None,
            venue=venue or venue_for_symbol(symbol, self.settings).value,
            con_id=next(
                (
                    int(p.con_id)
                    for p in portfolio.positions
                    if p.symbol.upper() == symbol
                    and (p.venue or "US").upper()
                    == (venue or venue_for_symbol(symbol, self.settings).value)
                    and getattr(p, "con_id", None)
                ),
                None,
            ),
        )
