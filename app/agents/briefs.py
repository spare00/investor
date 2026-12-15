"""Decision-first user briefs. Size follows the LLM runtime.

Local tokens are free, so the brief keeps the tape (names, events, session
closes). Answers stay short via the output cap so 14B still finishes.
Cloud clips the same brief because those tokens are billed.
Both stay QUESTION / DATA / ANSWER — never a full Pydantic dump.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.schemas.cio import CIOInput
from app.schemas.devils_advocate import DevilsAdvocateInput
from app.schemas.macro_strategist import MacroStrategistInput
from app.schemas.market_intelligence import MarketIntelligenceInput, MarketIntelligenceOutput
from app.schemas.quant_strategist import BarSnapshot, QuantStrategistInput, QuantStrategistOutput
from app.schemas.risk_manager import RiskManagerInput, RiskManagerOutput
from app.schemas.universe_manager import UniverseManagerInput
from app.universe.allocation import (
    CASH_HARD_PCT,
    CASH_SOFT_PCT,
    sleeve_ceiling,
    sleeve_target,
)
from app.universe.book_strategy import horizon_for_symbol, playbook_cards


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _compact(data: Any) -> str:
    return json.dumps(data, default=str, separators=(",", ":"), ensure_ascii=True)


@dataclass(frozen=True, slots=True)
class BriefBudget:
    """How much tape a brief may include. None means the whole list.

    Local is uncapped. Cloud integers are the billable clip.
    """

    local: bool
    news: int | None
    symbols: int | None
    index_bars: int | None
    events: int | None
    views: int | None
    theses: int | None
    lessons: int | None
    watch: int | None
    positions: int | None
    session_bars: int | None


_LOCAL_BUDGET = BriefBudget(
    local=True,
    # MI's answer must fit its local output token cap; an uncapped wire pile
    # made the 14B emit past the cap and truncate its JSON mid-string.
    news=24,
    symbols=None,
    index_bars=None,
    events=None,
    views=None,
    theses=None,
    lessons=None,
    watch=None,
    positions=None,
    session_bars=None,
)
_CLOUD_BUDGET = BriefBudget(
    local=False,
    news=24,
    symbols=40,
    index_bars=12,
    events=16,
    views=24,
    theses=12,
    lessons=16,
    watch=40,
    positions=24,
    session_bars=8,
)


def brief_budget() -> BriefBudget:
    from app.core.config import get_settings

    try:
        local = get_settings().llm_is_local()
    except Exception:  # noqa: BLE001 — a missing config must not blow the context window
        local = True
    return _LOCAL_BUDGET if local else _CLOUD_BUDGET


def _clip_obj(value: Any, *, n: int | None = 6) -> Any:
    if isinstance(value, dict):
        return dict(list(value.items())[:n])
    if isinstance(value, list):
        return value[:n]
    if isinstance(value, str):
        return value[:200]
    return value


def _drop_empty(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        out[key] = value
    return out


def _watch_by_book(
    rows: list[dict] | None, *, limit: int | None = 16, per_book: int | None = 8
) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {"scalp": [], "day": [], "short": [], "medium": []}
    for raw in (rows or [])[:limit]:
        if not isinstance(raw, dict):
            continue
        sym = str(raw.get("symbol") or "").upper()
        if not sym:
            continue
        hz = str(raw.get("horizon") or "").strip().lower()
        if hz not in grouped:
            continue
        if per_book is not None and len(grouped[hz]) >= per_book:
            continue
        grouped[hz].append(sym)
    return {k: v for k, v in grouped.items() if v}


def _watch_rows(rows: list[dict] | None, *, limit: int | None = 16) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in (rows or [])[:limit]:
        if not isinstance(raw, dict):
            continue
        out.append(
            _drop_empty(
                {
                    "s": str(raw.get("symbol") or "").upper(),
                    "h": raw.get("horizon"),
                    "p": raw.get("priority"),
                    "st": raw.get("status"),
                    "d": raw.get("consecutive_listed_days"),
                }
            )
        )
    return [r for r in out if r.get("s")]


def _bar_row(bar: BarSnapshot, watchlist: list[dict] | None = None) -> dict[str, Any]:
    row = _drop_empty(
        {
            "s": bar.symbol.upper(),
            "last": bar.last,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "rsi": bar.rsi_14,
            "atr": bar.atr_14,
            "sma20": bar.sma_20,
            "sma50": bar.sma_50,
            "sma200": bar.sma_200,
            "vol": bar.volume,
            "avgvol": bar.avg_volume_20d,
            "gap": bar.gap_pct if bar.gap_pct is not None else bar.premarket_change_pct,
            "bid": bar.bid,
            "ask": bar.ask,
        }
    )
    from app.universe.accumulation import detect_stealth_accumulation
    from app.universe.book_strategy import horizon_for_symbol

    hit = detect_stealth_accumulation(bar.session_history, avg_volume=bar.avg_volume_20d)
    if hit.detected and horizon_for_symbol(bar.symbol, watchlist) == "short":
        row["stealth"] = hit.brief()
    keep = brief_budget().session_bars
    if bar.session_history and keep != 0:
        history = bar.session_history if keep is None else bar.session_history[-int(keep) :]
        path = [
            _drop_empty({"d": sess.session_date, "c": sess.close, "v": sess.volume})
            for sess in history
        ]
        path = [item for item in path if item]
        if path:
            row["path"] = path
    return row


def _mi_summary(mi: MarketIntelligenceOutput | None) -> dict[str, Any]:
    if mi is None:
        return {}
    events = []
    for ev in (mi.market_events or [])[: brief_budget().events]:
        events.append(
            _drop_empty(
                {
                    "h": ev.headline[:160],
                    "imp": ev.importance,
                    "sent": getattr(ev.sentiment, "value", ev.sentiment),
                    "sym": ev.symbols[:4],
                }
            )
        )
    return _drop_empty(
        {
            "quality": mi.data_quality_score,
            "themes": (mi.top_market_themes or [])[:5],
            "events": events,
            "missing": (mi.missing_information or [])[:4],
        }
    )


def mi_summary_for_downstream(mi: MarketIntelligenceOutput | None) -> dict[str, Any]:
    """Python-owned compact MI blob for Macro/Quant — never a full model dump."""
    return _mi_summary(mi)


def _quant_summary(quant: QuantStrategistOutput | None) -> dict[str, Any]:
    if quant is None:
        return {}
    views = []
    for view in (quant.symbol_views or [])[: brief_budget().views]:
        ez = view.entry_zone
        views.append(
            _drop_empty(
                {
                    "s": view.symbol.upper(),
                    "trend": getattr(view.trend_state, "value", view.trend_state),
                    "mom": getattr(view.momentum_state, "value", view.momentum_state),
                    "vol": getattr(view.volatility_state, "value", view.volatility_state),
                    "p": view.probability_estimate,
                    "stop": view.stop_or_invalidation,
                    "entry": [ez.min, ez.max] if ez is not None else None,
                }
            )
        )
    return _drop_empty(
        {
            "trend": getattr(quant.market_trend_state, "value", quant.market_trend_state),
            "mom": getattr(quant.market_momentum_state, "value", quant.market_momentum_state),
            "vol": getattr(quant.market_volatility_state, "value", quant.market_volatility_state),
            "breadth": getattr(quant.market_breadth_state, "value", quant.market_breadth_state),
            "views": views,
        }
    )


def _risk_summary(risk: RiskManagerOutput | None) -> dict[str, Any]:
    if risk is None:
        return {}
    return _drop_empty(
        {
            "verdict": getattr(risk.overall_verdict, "value", risk.overall_verdict),
            "vetoes": list(risk.hard_vetoes or [])[:8],
            "halt": bool(risk.halt_new_trades),
            "cash_pct": risk.cash_pct,
            "gross_pct": risk.gross_exposure_pct,
            "warn": list(risk.soft_warnings or [])[:4],
        }
    )


def _ask(question: str, data: Any, answer: str) -> str:
    pace = (
        "Short strings. Decide now."
        if brief_budget().local
        else "Use only DATA. Put the judgment in the schema fields."
    )
    return f"QUESTION: {question}\nDATA: {_compact(data)}\nANSWER: {answer} JSON only. {pace}"


def market_intelligence_brief(payload: MarketIntelligenceInput) -> str:
    budget = brief_budget()
    news = []
    for item in payload.news_items[: budget.news]:
        news.append(
            _drop_empty(
                {
                    "h": item.headline[:180],
                    "src": item.source,
                    "at": _iso(item.published_at),
                    "sym": [s.upper() for s in item.symbols[:6]],
                }
            )
        )
    data = {
        "as_of": _iso(payload.as_of),
        "held": [s.upper() for s in payload.portfolio_symbols[: budget.watch]],
        "allow": [s.upper() for s in payload.allowlist[: budget.watch]],
        "watch": _watch_rows(payload.watchlist, limit=budget.watch),
        "news": news,
        "n_news": len(payload.news_items),
        "earnings_n": len(payload.earnings_summaries or []),
        "filings_n": len(payload.sec_filings or []),
    }
    return _ask(
        "Which facts matter for this book? Cluster duplicates. No trade advice.",
        data,
        "MarketIntelligenceOutput. <=6 market_events. facts one line each."
        if budget.local
        else "MarketIntelligenceOutput. <=8 market_events. facts one line each.",
    )


def macro_brief(payload: MacroStrategistInput) -> str:
    m = payload.macro
    data = _drop_empty(
        {
            "as_of": _iso(payload.as_of),
            "fed": m.fed_funds_rate,
            "cpi": m.cpi_yoy,
            "pce": m.pce_yoy,
            "unemp": m.unemployment_rate,
            "gdp": m.gdp_growth_q_o_q,
            "y10": m.us_10y_yield,
            "y2": m.us_2y_yield,
            "dxy": m.dxy,
            "wti": m.wti_oil,
            "gold": m.gold,
            "hy_bps": m.hy_credit_spread_bps,
            "geo": (payload.geopolitical_events or [])[: brief_budget().events],
            "themes": _clip_obj(payload.market_intelligence_summary, n=brief_budget().events),
        }
    )
    return _ask(
        "Pick exactly one market_regime from the numbers. Confidence 0-1.",
        data,
        "MacroStrategistOutput. <=3 bullish_factors, <=3 bearish_factors, <=3 invalidation_conditions.",
    )


def quant_brief(payload: QuantStrategistInput) -> str:
    budget = brief_budget()
    per_book = None if budget.local else 16
    data = {
        "as_of": _iso(payload.as_of),
        "vix": payload.vix,
        "ad": payload.advance_decline,
        "index": [_bar_row(b, payload.watchlist) for b in payload.index_bars[: budget.index_bars]],
        "symbols": [
            _bar_row(b, payload.watchlist)
            for b in (payload.symbol_bars or payload.index_bars)[: budget.symbols]
        ],
        "watch": _watch_rows(payload.watchlist, limit=budget.watch),
        "books": _watch_by_book(payload.watchlist, limit=budget.watch, per_book=per_book),
        "playbooks": playbook_cards(),
        "themes": _clip_obj(payload.market_intelligence_summary, n=budget.events),
    }
    if payload.recent_lessons:
        data["lessons"] = payload.recent_lessons[: budget.lessons]
    return _ask(
        "From these bars only: trend AND location. Dip in strength / bounce in "
        "weakness. Skip falling knives. If stealth is listed, follow the multi-day "
        "same-price bid on the short book — it is not a chase. Do not keep proposing "
        "negative-signal names unless location/trend flipped. Apply the book playbook. "
        "No invented indicators.",
        data,
        "QuantStrategistOutput. Stop from ATR/horizon policy. p from the numbers. <=12 symbol_views.",
    )


def risk_brief(payload: RiskManagerInput, engine_preview: dict[str, Any] | None = None) -> str:
    budget = brief_budget()
    port = payload.portfolio
    pos = [
        _drop_empty(
            {
                "s": p.symbol.upper(),
                "qty": p.quantity,
                "w": round(p.weight_pct, 2),
                "upnl": round(p.unrealized_pnl, 2),
                "venue": p.venue,
            }
        )
        for p in (port.positions or [])[: budget.positions]
    ]
    trades = [
        _drop_empty(
            {
                "s": t.symbol.upper(),
                "side": t.side,
                "qty": t.quantity,
                "px": t.entry_price,
                "stop": t.stop_loss,
            }
        )
        for t in (payload.proposed_trades or [])[: budget.theses]
    ]
    data = {
        "engine": engine_preview or {},
        "portfolio": {
            "eq": port.equity,
            "cash_pct": port.cash_pct,
            "gross_pct": port.gross_exposure_pct,
            "dd": port.drawdown_pct,
            "day_pnl_pct": port.daily_pnl_pct,
            "halted": port.trading_halted,
        },
        "positions": pos,
        "proposed": trades,
        "dq": payload.data_quality_score,
        "session_clear": payload.market_session_clear,
        "live_px": {
            "required": payload.live_prices_required,
            "live": payload.price_feed_live,
            "providers": payload.price_providers[:4],
        },
        "regime": getattr(payload.macro.market_regime, "value", None) if payload.macro else None,
        "themes": (
            payload.market_intelligence.top_market_themes[:4] if payload.market_intelligence else []
        ),
    }
    return _ask(
        "Engine Hard Vetoes already stand. Name at most 3 extra soft risks, or [].",
        data,
        "RiskManagerOutput. Echo engine verdicts. soft_warnings only for new issues. No data_quality_score.",
    )


def devil_brief(payload: DevilsAdvocateInput) -> str:
    theses = [
        _drop_empty(
            {
                "s": (t.symbol or "").upper() or None,
                "dir": t.direction,
                "sum": t.summary[:160],
            }
        )
        for t in (payload.proposed_theses or [])[: brief_budget().theses]
    ]
    data = {
        "as_of": _iso(payload.as_of),
        "theses": theses or ["none"],
        "consensus": payload.consensus_lean,
        "mi": _mi_summary(payload.market_intelligence),
        "regime": getattr(payload.macro.market_regime, "value", None) if payload.macro else None,
        "macro_conf": payload.macro.confidence if payload.macro else None,
        "quant": _quant_summary(payload.quant),
        "risk": _risk_summary(payload.risk),
        "watch": _watch_rows(payload.watchlist, limit=brief_budget().watch),
    }
    return _ask(
        "Is the thesis already priced in? prefer_no_trade true only on "
        "halt/extreme/broken thesis. One strongest counterpoint.",
        data,
        "DevilsAdvocateOutput. Booleans as true/false. Strings <=140 chars.",
    )


def _sleeve_weights(payload: CIOInput) -> dict[str, dict[str, float]]:
    """Current book weights next to the aim and the band the CIO may use."""
    used = {name: 0.0 for name in ("scalp", "day", "short", "medium")}
    for pos in payload.positions or []:
        horizon = horizon_for_symbol(pos.symbol, payload.watchlist)
        if horizon not in used:
            continue
        used[horizon] += abs(float(pos.weight_pct or 0))
    return {
        name: {
            "w": round(weight, 1),
            "aim": sleeve_target(name),
            "max": sleeve_ceiling(name),
            "room": round(max(0.0, sleeve_ceiling(name) - weight), 2),
        }
        for name, weight in used.items()
    }


def cio_brief(payload: CIOInput) -> str:
    budget = brief_budget()
    per_book = None if budget.local else 16
    positions = [
        _drop_empty(
            {
                "s": p.symbol.upper(),
                "qty": p.quantity,
                "w": round(p.weight_pct, 2),
                "upnl": round(p.unrealized_pnl, 2),
                "venue": p.venue,
            }
        )
        for p in (payload.positions or [])[: budget.positions]
    ]
    data = {
        "as_of": _iso(payload.as_of),
        "cash_pct": payload.portfolio_cash_pct,
        "cash_aim": CASH_SOFT_PCT,
        "cash_floor": CASH_HARD_PCT,
        "sleeves": _sleeve_weights(payload),
        "positions": positions or ["FLAT"],
        "allow": [s.upper() for s in payload.allowlist[: budget.watch]],
        "watch": _watch_rows(payload.watchlist, limit=budget.watch),
        "books": _watch_by_book(payload.watchlist, limit=budget.watch, per_book=per_book),
        "playbooks": playbook_cards(),
        "mi": _mi_summary(payload.market_intelligence),
        "macro": _drop_empty(
            {
                "regime": getattr(
                    payload.macro.market_regime, "value", payload.macro.market_regime
                ),
                "conf": payload.macro.confidence,
                "bull": (payload.macro.bullish_factors or [])[: None if budget.local else 6],
                "bear": (payload.macro.bearish_factors or [])[: None if budget.local else 6],
            }
        ),
        "quant": _quant_summary(payload.quant),
        "risk": _risk_summary(payload.risk),
        "devil": _drop_empty(
            {
                "no_trade": payload.devil.prefer_no_trade,
                "why": (payload.devil.prefer_no_trade_rationale or "")[:160],
                "priced_in": payload.devil.information_already_in_price,
                "score": payload.devil.challenge_score,
                "rec": getattr(payload.devil.recommendation, "value", payload.devil.recommendation),
            }
        ),
    }
    if payload.recent_lessons:
        data["lessons"] = payload.recent_lessons[: budget.lessons]
    return _ask(
        "You own the size of the whole book. Read sleeves and cash before every buy or sell. "
        "Sleeve w and room are code-calculated percent of account equity. "
        "Do not claim a sleeve is full when room is positive. "
        "Each sleeve aims at 20 and may sit a little under or over, up to max. "
        "Cash aims at 20 and may fall to the floor of 10 so a sleeve can use that buffer. "
        "Invested book stops at 90. Do not add once a sleeve is at max. "
        "Top a sleeve up only when that book's own setup fires. "
        "Scalp/day stand down in a sideways box and stay underweight. "
        "Medium is the stable index sleeve (SPY, QQQ, Nasdaq/ASX twins): hold for weeks. "
        "Short is single names that can pay within days to two weeks. "
        "100% cash with a valid setup in an underweight sleeve is a miss. "
        "cash_target falls when you buy and stays at or above the floor. "
        "Take the book target; do not hold a loser hoping for a bounce. "
        "Devil is advisory. Do not repeat negative-signal names "
        "unless the tape is clearly different. "
        "HOLD/NO_TRADE = no new buys; SELL/PARTIAL_SELL/REDUCE still flatten.",
        data,
        "CIODecision. HONOR hard vetoes. Entries need numeric stop_loss. thesis/invalidation <=80 chars.",
    )


def _universe_outcomes(raw: object) -> dict[str, Any]:
    """Keep 90d lessons tiny — full by_symbol dumps blow local 14B prefill."""
    if not isinstance(raw, dict) or not raw:
        return {}
    from app.universe.outcomes import committee_lessons

    return _drop_empty(
        {
            "lookback": raw.get("lookback_days"),
            "by_horizon": raw.get("by_horizon") or {},
            "lessons": committee_lessons(raw, limit=brief_budget().lessons),
        }
    )


def universe_brief(payload: UniverseManagerInput) -> str:
    from app.universe.candidates import SECTOR_BY_SYMBOL
    from app.universe.constituents import gics_sector_buckets

    watch_cap = max(int(payload.watchlist_limit or 40), 16)
    watch = _watch_rows(payload.current_watchlist, limit=watch_cap)
    gics = gics_sector_buckets()
    watch_by_sector: dict[str, list[str]] = {}
    for raw in payload.current_watchlist or []:
        if not isinstance(raw, dict):
            continue
        sym = str(raw.get("symbol") or "").upper().strip()
        if not sym:
            continue
        sector = SECTOR_BY_SYMBOL.get(sym) or gics.get(sym, "other")
        bucket = watch_by_sector.setdefault(sector, [])
        if sym not in bucket:
            bucket.append(sym)
    membership_counts: dict[str, int] = {}
    for raw in payload.candidate_pool:
        sym = str(raw or "").upper().strip()
        if not sym:
            continue
        sector = SECTOR_BY_SYMBOL.get(sym) or gics.get(sym, "other")
        membership_counts[sector] = membership_counts.get(sector, 0) + 1
    data = {
        "as_of": _iso(payload.as_of),
        "venues": payload.enabled_venues,
        "held": [h.upper() for h in payload.holdings],
        "watch": watch,
        "watch_by_sector": watch_by_sector,
        "membership_counts": membership_counts,
        "regime": payload.market_regime,
        "themes": (payload.themes or [])[: brief_budget().events],
        "limits": {"membership": payload.watchlist_limit, "working": payload.focus_limit},
        "outcomes": _universe_outcomes(payload.recent_outcomes),
    }
    return _ask(
        "Python already reconstituted this week's watch. Pick 4-8 industries and working focus <=limit. Do not rebuild the index.",
        data,
        "UniverseManagerOutput. industries + focus_symbols. keep/rehorizon only. thesis/invalidation <=80 chars.",
    )


def dump_model_without_trace(model: BaseModel) -> str:
    """Fallback compact dump if a caller still needs a model blob."""
    payload = model.model_dump(mode="json", exclude={"trace"}, exclude_none=True)
    return _compact(payload)
