"""Stamp and read entry/exit attribution on CIO plans and lifecycles.

Public entry-reason labels (operator language):
  uptrend_dip | oversold_bounce | chase | stealth_buy | aggressive_injected

Internal timing from classify_timing:
  dip_buy | bounce | chase | continuation | falling_knife | blowoff | accumulation

`aggressive_injected` is a source, not a timing. A trade can be both
oversold_bounce and aggressive_injected; report buckets are independent gates.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.universe.book_strategy import classify_timing, tape_from_view

TIMING_TO_REASON: dict[str, str] = {
    "dip_buy": "uptrend_dip",
    "bounce": "oversold_bounce",
    "chase": "chase",
    "accumulation": "stealth_buy",
    "selloff_recovery": "selloff_recovery",
    "opening_gap_reclaim": "opening_gap_reclaim",
}

ENTRY_REASONS: tuple[str, ...] = (
    "uptrend_dip",
    "oversold_bounce",
    "chase",
    "stealth_buy",
    "aggressive_injected",
    "selloff_recovery",
    "opening_gap_reclaim",
)

SOURCE_CIO = "cio"
SOURCE_INJECTED = "aggressive_injected"

EXIT_TAKE_PROFIT = "take_profit"
EXIT_STOP = "stop"
EXIT_GIVEBACK = "giveback_exit"
EXIT_SESSION_FLATTEN = "session_flatten"
EXIT_MAX_HOLDING = "max_holding"
EXIT_UNKNOWN = "unknown"

# Marks an exit_reason reconstructed from the row's own levels, not observed.
EXIT_INFERRED_KEY = "exit_reason_inferred"
# Marks a closed row no source can attribute, so the lookup stops retrying.
ATTR_MISSING_KEY = "entry_attribution_missing"

COHORT_INJECTED_SIDEWAYS = "aggressive_injected_sideways"
COHORT_SHORT_BOUNCE = "short_oversold_bounce"
COHORT_SCALP_FLATTEN = "scalp_session_flatten"

_ATTR_KEYS = ("entry_timing", "entry_source", "trend_at_entry")


def public_entry_reason(timing: str | None) -> str | None:
    if not timing:
        return None
    return TIMING_TO_REASON.get(str(timing).strip().lower())


def _timing_from_notes(notes: list[Any] | None) -> str | None:
    for raw in notes or []:
        text = str(raw)
        if text.startswith("timing="):
            label = text.split("=", 1)[1].strip().lower()
            return label or None
    return None


def trend_value(view: Any) -> str | None:
    trend = (
        view.get("trend_state") if isinstance(view, dict) else getattr(view, "trend_state", None)
    )
    if trend is None:
        return None
    return str(getattr(trend, "value", trend) or "") or None


def timing_from_view(view: Any) -> str | None:
    """Prefer Quant notes (`timing=`), else recompute from tape + trend."""
    notes = view.get("notes") if isinstance(view, dict) else getattr(view, "notes", None)
    stamped = _timing_from_notes(list(notes or []))
    if stamped:
        return stamped
    explicit = (
        view.get("entry_timing") if isinstance(view, dict) else getattr(view, "entry_timing", None)
    )
    if explicit:
        return str(explicit).strip().lower() or None
    trend = (
        view.get("trend_state") if isinstance(view, dict) else getattr(view, "trend_state", None)
    )
    momentum = (
        view.get("momentum_state")
        if isinstance(view, dict)
        else getattr(view, "momentum_state", None)
    )
    if trend is None or momentum is None:
        return None
    tape = tape_from_view(view)
    tape.pop("gap_pct", None)
    return classify_timing(trend=trend, momentum=momentum, rsi=None, **tape)


def attribution_from_view(view: Any, *, source: str = SOURCE_CIO) -> dict[str, str]:
    out: dict[str, str] = {"entry_source": source}
    timing = timing_from_view(view)
    if timing:
        out["entry_timing"] = timing
    trend = trend_value(view)
    if trend:
        out["trend_at_entry"] = trend
    return out


def merge_attribution(base: dict[str, Any] | None, extra: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(base or {})
    for key in _ATTR_KEYS:
        val = (extra or {}).get(key)
        if val and not merged.get(key):
            merged[key] = val
    return merged


def stamp_plan(plan: Any, *, view: Any | None = None, source: str | None = None) -> Any:
    """Copy timing/trend/source onto a SymbolActionPlan. Does not overwrite source."""
    patch: dict[str, Any] = {}
    current_source = getattr(plan, "entry_source", None)
    if source and not current_source:
        patch["entry_source"] = source
    elif not current_source:
        patch["entry_source"] = SOURCE_CIO
    if view is not None:
        attr = attribution_from_view(
            view, source=patch.get("entry_source") or current_source or SOURCE_CIO
        )
        if not getattr(plan, "entry_timing", None) and attr.get("entry_timing"):
            patch["entry_timing"] = attr["entry_timing"]
        if not getattr(plan, "trend_at_entry", None) and attr.get("trend_at_entry"):
            patch["trend_at_entry"] = attr["trend_at_entry"]
    if not patch:
        return plan
    return plan.model_copy(update=patch)


def stamp_cio_entry_attribution(decision: Any, quant: Any) -> Any:
    """Fill missing entry tags on surviving CIO entry plans from Quant views."""
    from app.schemas.common import SymbolAction

    entry_actions = {SymbolAction.STRONG_BUY, SymbolAction.BUY, SymbolAction.SCALE_IN}
    views = list(getattr(quant, "symbol_views", None) or [])
    by_sym = {
        str(getattr(v, "symbol", "") or "").upper(): v for v in views if getattr(v, "symbol", None)
    }
    updated = []
    changed = False
    for plan in getattr(decision, "symbol_actions", None) or []:
        if plan.action not in entry_actions:
            updated.append(plan)
            continue
        view = by_sym.get(str(plan.symbol or "").upper())
        stamped = stamp_plan(
            plan, view=view, source=getattr(plan, "entry_source", None) or SOURCE_CIO
        )
        changed = changed or stamped is not plan
        updated.append(stamped)
    if not changed:
        return decision
    return decision.model_copy(update={"symbol_actions": updated})


def attribution_from_plan(plan: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(plan, dict):
        for key in _ATTR_KEYS:
            val = plan.get(key)
            if val:
                out[key] = str(val)
        return out
    for key in _ATTR_KEYS:
        val = getattr(plan, key, None)
        if val:
            out[key] = str(val)
    return out


def apply_attribution(meta: dict[str, Any] | None, attr: dict[str, Any] | None) -> dict[str, Any]:
    return merge_attribution(meta, attr)


def read_attribution(lc: Any) -> dict[str, str | None]:
    meta = dict(getattr(lc, "metadata_json", None) or {})
    policy = dict(getattr(lc, "exit_policy", None) or {})
    out: dict[str, str | None] = {}
    for key in _ATTR_KEYS:
        val = meta.get(key) or policy.get(key)
        out[key] = str(val) if val else None
    return out


_CANONICAL_EXITS = {
    EXIT_TAKE_PROFIT,
    EXIT_STOP,
    EXIT_GIVEBACK,
    EXIT_SESSION_FLATTEN,
    EXIT_MAX_HOLDING,
}


def classify_exit_reason(
    *,
    thesis: str | None = None,
    reason: str | None = None,
    metadata: dict[str, Any] | None = None,
    horizon: str | None = None,
) -> str:
    meta = dict(metadata or {})
    existing = str(meta.get("exit_reason") or "").strip().lower()
    if existing in _CANONICAL_EXITS:
        return existing
    if str(reason or "").strip().lower() in _CANONICAL_EXITS:
        return str(reason).strip().lower()
    draft = meta.get("exit_draft") if isinstance(meta.get("exit_draft"), dict) else {}
    parts = [
        str(reason or ""),
        str(thesis or ""),
        str(draft.get("reason") or ""),
        str(meta.get("exit_reason") or ""),
        str(meta.get("closed_by") or ""),
    ]
    blob = " ".join(parts).lower()
    if "giveback" in blob:
        return EXIT_GIVEBACK
    if "take_profit" in blob:
        return EXIT_TAKE_PROFIT
    if "hard_stop" in blob or "stop_triggered" in blob or "protection_stop" in blob:
        return EXIT_STOP
    if (
        "force_close" in blob
        or "closing:" in blob
        or "intraday-only" in blob
        or "session_flatten" in blob
    ):
        return EXIT_SESSION_FLATTEN
    if "max_holding" in blob:
        return EXIT_MAX_HOLDING
    _ = horizon  # reserved: callers may fold scalp max-hold into session later
    return EXIT_UNKNOWN


def _float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) != float("inf") else None


def infer_exit_reason(lc: Any) -> str | None:
    """Reconstruct why a position is gone when the close carried no reason.

    A reactive broker sync stamps only ``closed_by=broker_position_sync``, which
    matches none of the text patterns and classifies to ``unknown`` — the outcome
    for every close in the book so far, which leaves the expectancy report with
    nothing to group by. But the row still holds the levels the trade was managed
    against, and those say more than "unknown" does.

    Only claims a reason the geometry makes unambiguous. Session flattens are not
    inferred: "not overnight_allowed" is true of every intraday position, so it
    would be a catch-all label rather than evidence.
    """
    entry = _float(getattr(lc, "average_entry_price", None))
    mark = _float(getattr(lc, "current_price", None))
    stop = _float(getattr(lc, "stop_price", None))
    target = _float(getattr(lc, "take_profit_price", None))

    long_side: bool | None = None
    if entry and stop:
        long_side = stop < entry
    elif entry and target:
        long_side = target > entry

    if mark is not None and long_side is not None:
        if target is not None and (mark >= target if long_side else mark <= target):
            return EXIT_TAKE_PROFIT
        if stop is not None and (mark <= stop if long_side else mark >= stop):
            return EXIT_STOP

    opened = getattr(lc, "opened_at", None)
    closed = getattr(lc, "closed_at", None)
    cap = _float(getattr(lc, "max_holding_minutes", None))
    if cap and isinstance(opened, datetime) and isinstance(closed, datetime):
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=UTC)
        if closed.tzinfo is None:
            closed = closed.replace(tzinfo=UTC)
        if (closed - opened).total_seconds() >= cap * 60.0:
            return EXIT_MAX_HOLDING
    return None


def stamp_lifecycle_exit_reason(
    lc: Any, *, raw: str | None = None, thesis: str | None = None
) -> str:
    meta = dict(getattr(lc, "metadata_json", None) or {})
    existing = str(meta.get("exit_reason") or "")
    if existing and existing != EXIT_UNKNOWN:
        return existing
    policy = dict(getattr(lc, "exit_policy", None) or {})
    classified = classify_exit_reason(
        thesis=thesis,
        reason=raw,
        metadata=meta,
        horizon=str(policy.get("horizon") or "") or None,
    )
    if classified == EXIT_UNKNOWN:
        inferred = infer_exit_reason(lc)
        if inferred is not None:
            # Flagged so the report can separate an observed exit from a
            # reconstructed one rather than reading both as equally certain.
            classified = inferred
            meta[EXIT_INFERRED_KEY] = True
        elif existing:
            return existing
    meta["exit_reason"] = classified
    if raw and not meta.get("exit_reason_raw"):
        meta["exit_reason_raw"] = str(raw)
    lc.metadata_json = meta
    return classified


async def _linked_entry_intents(session: Any, lc: Any, *, decision_id: Any) -> list[Any]:
    """Entry intents that could plausibly have opened this row.

    Matching on symbol alone picked whichever intent was newest, which for a
    symbol traded more than once meant a later, unrelated entry supplying the
    tags and the frozen record for an older position. Two bounds fix that: the
    intent must pre-date the open, and when the row already names a decision
    the intent must belong to that decision.
    """
    symbol = str(getattr(lc, "symbol", "") or "").upper()
    if not symbol:
        return []
    opened = getattr(lc, "opened_at", None)
    if opened is None and decision_id is None:
        # No decision link and no open time: nothing here bounds the search to
        # this trade, so there is no honest answer to give.
        return []

    from app.brokers.models import IntentType
    from app.models import OrderIntent

    query = (
        select(OrderIntent)
        .where(OrderIntent.symbol == symbol)
        .where(OrderIntent.intent_type.in_([IntentType.OPEN_LONG.value, IntentType.ADD_LONG.value]))
    )
    if decision_id is not None:
        query = query.where(OrderIntent.decision_id == decision_id)
    if opened is not None:
        query = query.where(OrderIntent.created_at <= _as_utc(opened))
    venue = getattr(lc, "venue", None)
    if venue:
        query = query.where(OrderIntent.metadata_json["venue"].as_string() == str(venue).upper())
    rows = list(
        (await session.execute(query.order_by(OrderIntent.created_at.desc()).limit(20)))
        .scalars()
        .all()
    )
    if opened is None:
        return rows

    # Recheck normalized UTC timestamps after the SQL bound as well.
    cutoff = _as_utc(opened)
    bounded = []
    for row in rows:
        created = _as_utc(getattr(row, "created_at", None))
        if created is None or created > cutoff:
            continue
        bounded.append(row)
    return bounded


def _as_utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def copy_entry_attribution_to_lifecycle(session: Any, lc: Any) -> None:
    """Pull CIO/intent tags and the frozen entry record onto a lifecycle.

    Idempotent, and the provenance copy is write-once: a record already on the
    row describes the entry, so a later sync must not restate it.
    """
    from app.performance.entry_provenance import (
        PROVENANCE_KEY,
        PROVENANCE_MISSING_KEY,
        freeze_into,
        read_provenance,
    )

    meta = dict(getattr(lc, "metadata_json", None) or {})
    qty = abs(float(getattr(lc, "quantity", 0) or 0))
    if qty > 0 and not meta.get("opened_quantity"):
        meta["opened_quantity"] = qty

    # `any` here left a row stamped with only entry_source permanently missing
    # its timing and trend — the two fields the expectancy report groups by.
    have_attr = bool(all(meta.get(k) for k in _ATTR_KEYS) or meta.get(ATTR_MISSING_KEY))
    have_prov = bool(meta.get(PROVENANCE_KEY)) or bool(meta.get(PROVENANCE_MISSING_KEY))
    if have_attr and have_prov:
        lc.metadata_json = meta
        return

    attr: dict[str, Any] = {}
    provenance: dict[str, Any] | None = None
    decision_id = getattr(lc, "decision_id", None)
    reliable_decision_link = decision_id is not None and not meta.get("decision_link_inferred")
    symbol = str(getattr(lc, "symbol", "") or "").upper()

    if decision_id is not None and not have_attr:
        from app.models import CIODecisionRecord

        row = (
            await session.execute(
                select(CIODecisionRecord).where(CIODecisionRecord.decision_id == decision_id)
            )
        ).scalar_one_or_none()
        if row is not None:
            payload = dict(row.payload or {})
            for plan in payload.get("symbol_actions") or []:
                if not isinstance(plan, dict):
                    continue
                if str(plan.get("symbol") or "").upper() != symbol:
                    continue
                attr = attribution_from_plan(plan)
                if attr:
                    break

    want_attr = not have_attr and not attr
    linked: list[Any] = []
    if symbol and (want_attr or not have_prov):
        linked = await _linked_entry_intents(session, lc, decision_id=decision_id)
    for intent in linked:
        intent_meta = dict(intent.metadata_json or {})
        if want_attr and not attr:
            pulled = {k: intent_meta[k] for k in _ATTR_KEYS if intent_meta.get(k)}
            if pulled:
                attr = pulled
                if not decision_id and intent.decision_id:
                    lc.decision_id = intent.decision_id
                    meta["decision_link_inferred"] = True
        if provenance is None and not have_prov and reliable_decision_link:
            provenance = read_provenance(intent_meta)
        if (attr or not want_attr) and (provenance is not None or have_prov):
            break

    if provenance is not None:
        meta = freeze_into(meta, provenance)
    elif not have_prov and str(getattr(lc, "status", "") or "").upper() == "CLOSED":
        # No contemporaneous record exists for this row and none ever will.
        # Stamping today's code and config here would be an invention, so the
        # report is told the evidence is missing instead.
        meta[PROVENANCE_MISSING_KEY] = True

    if attr:
        meta = apply_attribution(meta, attr)
        policy = dict(getattr(lc, "exit_policy", None) or {})
        for key in _ATTR_KEYS:
            if attr.get(key) and not policy.get(key):
                policy[key] = attr[key]
        lc.exit_policy = policy
    elif not have_attr and str(getattr(lc, "status", "") or "").upper() == "CLOSED":
        # Nothing can attribute this row any more, so stop re-querying the
        # decision and intent tables on every sync — and let the report count
        # what is genuinely unattributable instead of silently dropping it.
        meta[ATTR_MISSING_KEY] = True
    lc.metadata_json = meta
