"""Normalize messy LLM JSON before Pydantic validation."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.schemas.common import (
    BreadthState,
    LiquidityState,
    MarketRegime,
    MomentumState,
    NewsCategory,
    OrderType,
    PortfolioAction,
    RiskVerdict,
    Sentiment,
    SymbolAction,
    TimeHorizon,
    TrendState,
    VolatilityState,
)

_ENUM_SYNONYMS: dict[type[StrEnum], dict[str, str]] = {
    Sentiment: {
        "pos": "positive",
        "neg": "negative",
        "bullish": "positive",
        "bearish": "negative",
    },
    NewsCategory: {
        "monetary policy": "fed",
        "monetary_policy": "fed",
        "fed policy": "fed",
        "central bank": "fed",
        "market performance": "macro",
        "markets": "macro",
        "economy": "macro",
        "economic": "macro",
        "politics": "geopolitics",
        "company": "corporate",
        "m&a": "corporate",
        "sec": "regulatory",
        "regulation": "regulatory",
    },
    TrendState: {
        "bullish": "up",
        "bearish": "down",
        "neutral": "sideways",
        "flat": "sideways",
        "range": "sideways",
        "ranging": "sideways",
    },
    MomentumState: {
        "neutral": "steady",
        "strong": "accelerating",
        "weak": "decelerating",
        "fading": "exhausted",
    },
    VolatilityState: {
        "moderate": "normal",
        "medium": "normal",
        "high": "elevated",
        "very high": "extreme",
        "very_high": "extreme",
    },
    BreadthState: {
        "neutral": "mixed",
        "ok": "healthy",
        "poor": "weak",
        "bad": "deteriorating",
    },
    LiquidityState: {
        "adequate": "normal",
        "good": "ample",
        "poor": "tight",
        "bad": "stressed",
        "moderate": "normal",
    },
    MarketRegime: {
        "risk on": "RISK_ON",
        "risk-on": "RISK_ON",
        "risk_off": "RISK_OFF",
        "risk off": "RISK_OFF",
        "risk-off": "RISK_OFF",
        "bullish": "RISK_ON",
        "bearish": "RISK_OFF",
    },
}

_ENUM_TYPES: tuple[type[StrEnum], ...] = (
    Sentiment,
    NewsCategory,
    MarketRegime,
    TrendState,
    MomentumState,
    VolatilityState,
    BreadthState,
    LiquidityState,
    RiskVerdict,
    PortfolioAction,
    SymbolAction,
    OrderType,
    TimeHorizon,
)

_FIELD_ALIASES: dict[str, str] = {
    "trend": "trend_state",
    "momentum": "momentum_state",
    "volatility": "volatility_state",
    "breadth": "breadth_state",
    "liquidity": "liquidity_state",
    "market_trend": "market_trend_state",
    "market_momentum": "market_momentum_state",
    "market_volatility": "market_volatility_state",
    "market_breadth": "market_breadth_state",
    "market_liquidity": "market_liquidity_state",
    "upside": "upside_scenario",
    "downside": "downside_scenario",
    "sector_impacts": "expected_sector_impact",
    "sector_impact": "expected_sector_impact",
    "events": "market_events",
    "realistic_opposing_catalyst": "opposing_market_scenario",
    "no_trade_better": "prefer_no_trade",
    "immediate_withdrawal_conditions_if_entered": "immediate_withdrawal_conditions",
    "missing_or_conflicting_data": "missing_information",
    "withdrawal_conditions": "immediate_withdrawal_conditions",
    "affected_symbols": "symbols",
    "verified_facts": "facts",
    "directional_bias": "sentiment",
}

_CROSS_AGENT_EXTRAS = frozenset(
    {
        "overall_verdict",
        "cash_target_pct",
        "gross_exposure_pct",
        "devil",
        "cash_pct",
        "hard_vetoes",
        "soft_warnings",
        "trade_adjustments",
        "halt_new_trades",
        "engine_checks",
        "risk_approval",
        "portfolio_action",
        "symbol_actions",
        "hedge_required",
        "risk",
        "macro",
        "market_intelligence",
        "quant",
        "proposed_theses",
    }
)

_DEVIL_JUNK = frozenset(
    {
        "cash_pct",
        "gross_exposure_pct",
        "notes",
        "can_wait_for_better_price_confirmation",
        "can_we_wait_for_better_price_confirmation",
        "multiple_agents_over_reliant_on_thin_data",
        "are_multiple_agents_over_reliant_on_the_same_thin_data",
        "wait_for_confirmation",
        "missing_data",
        "overall_verdict",
    }
)

_BOOL_FIELDS = {
    "information_already_in_price",
    "prefer_no_trade",
    "crowd_trade_risk",
    "hedge_required",
    "risk_approval",
    "hard_veto_honored",
    "halt_new_trades",
}

_SCORE_FIELDS = {
    "data_quality_score",
    "challenge_score",
    "confidence",
    "probability_estimate",
    "probability",
}


def coerce_enum_value(enum_cls: type[StrEnum], value: Any) -> Any:
    if isinstance(value, enum_cls):
        return value
    if not isinstance(value, str):
        return value
    raw = value.strip()
    if not raw:
        return value
    try:
        return enum_cls(raw)
    except ValueError:
        pass
    lower = raw.lower()
    by_value = {e.value.lower(): e for e in enum_cls}
    if lower in by_value:
        return by_value[lower]
    by_name = {e.name.lower(): e for e in enum_cls}
    if lower in by_name:
        return by_name[lower]
    syn = _ENUM_SYNONYMS.get(enum_cls, {}).get(lower)
    if syn is not None:
        return enum_cls(syn)
    if enum_cls is NewsCategory:
        return NewsCategory.OTHER
    return value


def _clamp_unit(value: Any, *, percent_ok: bool = False) -> Any:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return value
    if num > 1.0:
        if percent_ok and num <= 100.0:
            num = num / 100.0
        else:
            num = 1.0
    return max(0.0, min(1.0, num))


def _unwrap_bool(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        for key in ("value", "flag", "result", "bool", "is_true", "answer"):
            if key in value and isinstance(value[key], bool):
                return value[key]
        # Nested prose without explicit bool — conservative True if content present.
        return True
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in {"true", "yes", "y", "1"}:
            return True
        if lower in {"false", "no", "n", "0"}:
            return False
    return value


def _extract_bool_rationale(node: dict[str, Any], bool_key: str, rationale_key: str) -> None:
    raw = node.get(bool_key)
    if isinstance(raw, dict):
        if rationale_key not in node:
            node[rationale_key] = _as_text(raw)
        node[bool_key] = _unwrap_bool(raw)


def _normalize_price_zone(value: Any) -> Any:
    if isinstance(value, dict) and "min" in value and "max" in value:
        return value
    if isinstance(value, (int, float)):
        px = float(value)
        return {"min": px * 0.99, "max": px * 1.01}
    if isinstance(value, list) and len(value) >= 2:
        try:
            return {"min": float(value[0]), "max": float(value[1])}
        except (TypeError, ValueError):
            return None
    return value


def _normalize_scenario(value: Any) -> Any:
    if value is None:
        return value
    if isinstance(value, dict):
        out = dict(value)
        if "target" in out and "target_price" not in out:
            out["target_price"] = out.pop("target")
        out.setdefault("name", "scenario")
        out.setdefault("description", out.get("summary") or out.get("name") or "scenario")
        if "probability" in out:
            out["probability"] = _clamp_unit(out["probability"], percent_ok=True)
        else:
            out["probability"] = 0.5
        # Drop unknown keys that StrictModel would reject.
        keep = {"name", "description", "probability", "target_price"}
        return {k: v for k, v in out.items() if k in keep}
    if isinstance(value, str):
        return {"name": "scenario", "description": value, "probability": 0.5}
    if isinstance(value, (int, float)):
        return {
            "name": "scenario",
            "description": "LLM numeric scenario",
            "probability": 0.5,
            "target_price": float(value),
        }
    return value


def _as_text(value: Any) -> Any:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in (
            "factor",
            "condition",
            "fact",
            "headline",
            "description",
            "rationale",
            "reason",
            "summary",
            "text",
            "name",
            "value",
            "label",
        ):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
        return json_dumps_safe(value)
    if isinstance(value, list):
        return "; ".join(str(x) for x in value)
    return value


def _as_string_list(value: Any) -> list[str]:
    """Coerce LLM list[str] lookalikes: a string, {factor:…}, or mixed list."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, dict):
        text = str(_as_text(value)).strip()
        return [text] if text else []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, str):
                if item.strip():
                    out.append(item)
            elif isinstance(item, dict):
                text = str(_as_text(item)).strip()
                if text:
                    out.append(text)
            else:
                out.append(str(item))
        return out
    return [str(value)]


def json_dumps_safe(value: Any) -> str:
    try:
        import json

        return json.dumps(value, default=str)
    except Exception:  # noqa: BLE001
        return str(value)


def _fill_symbol_action_defaults(plan: dict[str, Any]) -> dict[str, Any]:
    plan.setdefault("confidence", 50)
    plan.setdefault("target_position_pct", 0.0)
    plan.setdefault("thesis", plan.get("reason") or plan.get("summary") or "LLM plan")
    plan.setdefault("invalidation", plan.get("stop_condition") or "n/a")
    plan.setdefault("order_type", "limit")
    plan.setdefault("time_horizon", "intraday")
    plan.setdefault("take_profit", [])
    if "entry_zone" in plan:
        plan["entry_zone"] = _normalize_price_zone(plan["entry_zone"])
    # confidence sometimes 0-1
    conf = plan.get("confidence")
    if isinstance(conf, float) and 0.0 <= conf <= 1.0:
        plan["confidence"] = int(round(conf * 100))
    return plan


def _split_scenarios_list(view: dict[str, Any]) -> None:
    """Map LLM ``scenarios`` list/dict onto upside/downside_scenario keys."""
    raw = view.pop("scenarios", None)
    if raw is None:
        return
    upside = view.get("upside_scenario")
    downside = view.get("downside_scenario")
    items: list[Any]
    if isinstance(raw, dict):
        # Common LLM shapes: {upside/downside} or {upside_scenario/downside_scenario}
        if upside is None:
            for key in ("upside", "upside_scenario", "bull", "positive"):
                if raw.get(key) is not None:
                    view["upside_scenario"] = _normalize_scenario(raw.get(key))
                    upside = view["upside_scenario"]
                    break
        if downside is None:
            for key in ("downside", "downside_scenario", "bear", "negative"):
                if raw.get(key) is not None:
                    view["downside_scenario"] = _normalize_scenario(raw.get(key))
                    downside = view["downside_scenario"]
                    break
        if upside is not None and downside is not None:
            return
        items = [
            v
            for k, v in raw.items()
            if k
            not in {
                "upside",
                "downside",
                "upside_scenario",
                "downside_scenario",
                "bull",
                "bear",
                "positive",
                "negative",
            }
        ]
    elif isinstance(raw, list):
        items = raw
    else:
        items = [raw]
    for item in items:
        scen = _normalize_scenario(item)
        if not isinstance(scen, dict):
            continue
        name = str(scen.get("name") or "").lower()
        desc = str(scen.get("description") or "").lower()
        blob = f"{name} {desc}"
        if upside is None and any(t in blob for t in ("up", "bull", "rally", "positive")):
            view["upside_scenario"] = scen
            upside = scen
        elif downside is None and any(t in blob for t in ("down", "bear", "sell", "negative")):
            view["downside_scenario"] = scen
            downside = scen
        elif upside is None:
            view["upside_scenario"] = scen
            upside = scen
        elif downside is None:
            view["downside_scenario"] = scen
            downside = scen


def _clamp_importance(value: Any) -> Any:
    """MarketEvent.importance is 1–5; LLMs often emit 0–100."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return value
    if num > 5:
        # 0–100 scale → 1–5
        if num <= 100:
            return max(1, min(5, int(round(num / 20.0))))
        return 5
    if num < 1:
        return 1
    return int(round(num))


def _normalize_market_event(ev: dict[str, Any]) -> dict[str, Any]:
    if "headline" not in ev or not str(ev.get("headline") or "").strip():
        for alt in ("title", "summary", "text", "name", "event", "description"):
            if ev.get(alt):
                ev["headline"] = _as_text(ev.get(alt))
                break
    if "interpretations" in ev:
        interps = ev.pop("interpretations")
        if "interpretation" not in ev and interps:
            if isinstance(interps, list) and interps:
                ev["interpretation"] = _as_text(interps[0])
            else:
                ev["interpretation"] = _as_text(interps)
    # facts/uncertainties: list[str], a single string, or {fact/factor: …}
    ev["facts"] = _as_string_list(ev.get("facts"))
    if "headline" not in ev or not str(ev.get("headline") or "").strip():
        if ev["facts"]:
            ev["headline"] = ev["facts"][0]
    if "headline" not in ev or not str(ev.get("headline") or "").strip():
        ev["headline"] = "Untitled market event"
    for junk in (
        "themes",
        "conflicts",
        "missing_information",
        "data_quality_score",
        "as_of",
        "title",
        "summary",
        "text",
    ):
        if junk == "headline":
            continue
        ev.pop(junk, None)
    if "importance" in ev:
        ev["importance"] = _clamp_importance(ev["importance"])
    else:
        ev["importance"] = 3
    if isinstance(ev.get("uncertainties"), (str, dict, list)):
        ev["uncertainties"] = _as_string_list(ev.get("uncertainties"))
    ev.setdefault("source", "unknown")
    if isinstance(ev.get("symbols"), (str, dict)):
        ev["symbols"] = _as_string_list(ev.get("symbols"))
    ev.setdefault("symbols", [])
    ev.setdefault("facts", [])
    ev.setdefault("uncertainties", [])
    ev.setdefault("category", "other")
    ev.setdefault("sentiment", "neutral")
    if "published_at" not in ev:
        ev["published_at"] = datetime.now(UTC).isoformat()
    return ev


def _none_to_empty_list(out: dict[str, Any], *keys: str) -> None:
    for key in keys:
        if key in out and out[key] is None:
            out[key] = []


def _normalize_sector_impact(value: Any) -> Any:
    if value is None:
        return []
    if isinstance(value, list):
        out: list[Any] = []
        for item in value:
            if isinstance(item, dict):
                row = {
                    "sector": str(item.get("sector") or item.get("name") or "unknown"),
                    "bias": str(item.get("bias") or item.get("direction") or "neutral"),
                    "rationale": str(
                        item.get("rationale") or item.get("reason") or item.get("summary") or ""
                    ),
                }
                out.append(row)
            elif isinstance(item, str):
                out.append({"sector": item, "bias": "neutral", "rationale": ""})
        return out
    if isinstance(value, dict):
        # {"technology": "Potential ...", ...} or already SectorImpact-shaped
        if {"sector", "bias"} <= set(value.keys()):
            return [
                {
                    "sector": str(value.get("sector") or "unknown"),
                    "bias": str(value.get("bias") or "neutral"),
                    "rationale": str(value.get("rationale") or ""),
                }
            ]
        return [
            {
                "sector": str(k),
                "bias": "neutral",
                "rationale": v if isinstance(v, str) else _as_text(v),
            }
            for k, v in value.items()
        ]
    return value


def _regime_from(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        for key in ("market_regime", "regime", "value", "label"):
            found = value.get(key)
            if found:
                return found
        return None
    return value


def _first_explicit_regime(out: dict[str, Any]) -> Any:
    buckets: list[Any] = [out.get("market_regime"), out.get("regime")]
    nested = out.get("macro")
    if isinstance(nested, dict):
        buckets.extend([nested.get("market_regime"), nested.get("regime")])
    elif isinstance(nested, str) and nested.strip():
        buckets.append(nested)
    for raw in buckets:
        found = _regime_from(raw)
        if found:
            return found
    return None


def salvage_truncated_json(text: str) -> Any:
    """Parse an LLM JSON reply, recovering the complete prefix on truncation.

    Local models stop at their output token cap anywhere — often inside a
    quoted string — and ``json.loads`` rejects the cut text wholesale. The
    complete values before the cut are still usable analysis: close what is
    still open at the last complete value boundary and re-parse. Raises the
    original ``json.JSONDecodeError`` when nothing complete can be recovered.
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        salvaged = _salvage_prefix(text)
        if salvaged is None:
            raise exc from None
        return salvaged


def _salvage_prefix(text: str) -> Any | None:
    """Close a truncated JSON document at its last complete value, or None."""
    stack: list[str] = []
    in_string = False
    escaped = False
    after_colon = False
    last_good = -1
    last_good_stack: list[str] = []
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
                is_value = after_colon or (bool(stack) and stack[-1] == "[")
                if is_value:
                    j = i + 1
                    while j < len(text) and text[j] in " \t\r\n":
                        j += 1
                    if j >= len(text) or text[j] in ",}]":
                        last_good = i + 1
                        last_good_stack = list(stack)
            continue
        if ch == '"':
            in_string = True
        elif ch == ":":
            after_colon = True
        elif ch in "{[":
            stack.append(ch)
            after_colon = False
        elif ch in "}]":
            if not stack:
                return None
            stack.pop()
            after_colon = False
            if stack:
                last_good = i + 1
                last_good_stack = list(stack)
        elif ch == ",":
            after_colon = False
    if last_good < 0 or not last_good_stack:
        return None
    cut = text[:last_good].rstrip()
    if cut.endswith(","):
        cut = cut[:-1].rstrip()
    cut += "".join("}" if b == "{" else "]" for b in reversed(last_good_stack))
    try:
        return json.loads(cut)
    except json.JSONDecodeError:
        return None


def _agent_shape_fixes(out: dict[str, Any]) -> dict[str, Any]:
    """Coerce common LLM shape mistakes that StrictModel would reject."""
    # MI often emits as_of/events instead of timestamp/market_events.
    if "as_of" in out and "timestamp" not in out:
        out["timestamp"] = out.pop("as_of")
    elif "as_of" in out:
        out.pop("as_of", None)

    looks_mi = "market_events" in out or "top_market_themes" in out
    looks_macro = (
        "expected_sector_impact" in out or "bullish_factors" in out or "market_regime" in out
    )
    looks_quant = "symbol_views" in out or "market_trend_state" in out
    looks_risk = "overall_verdict" in out or "hard_vetoes" in out or "trade_adjustments" in out
    looks_devil = (
        "strongest_reason_thesis_is_wrong" in out
        or "challenge_score" in out
        or "opposing_market_scenario" in out
        or "prefer_no_trade" in out
    )
    looks_cio = "portfolio_action" in out or "symbol_actions" in out or "cash_target_pct" in out

    if looks_mi:
        if "data_quality_score" not in out:
            missing = out.get("missing_information") or []
            out["data_quality_score"] = 0.3 if missing else 0.5
        if isinstance(out.get("market_events"), list):
            out["market_events"] = [
                _normalize_market_event(ev) if isinstance(ev, dict) else ev
                for ev in out["market_events"]
            ]
        for key in ("top_market_themes", "conflicts", "missing_information"):
            if key in out:
                out[key] = _as_string_list(out.get(key))
        _none_to_empty_list(
            out, "market_events", "top_market_themes", "conflicts", "missing_information"
        )

    if "expected_sector_impact" in out:
        out["expected_sector_impact"] = _normalize_sector_impact(out["expected_sector_impact"])

    if looks_quant:
        for key in _CROSS_AGENT_EXTRAS:
            out.pop(key, None)
        if "data_quality_score" not in out or out.get("data_quality_score") is None:
            out["data_quality_score"] = 0.6
        _none_to_empty_list(out, "symbol_views", "conflicts")
        market_defaults = {
            "trend_state": out.get("market_trend_state") or "sideways",
            "momentum_state": out.get("market_momentum_state") or "steady",
            "volatility_state": out.get("market_volatility_state") or "normal",
            "liquidity_state": out.get("market_liquidity_state") or "normal",
        }
        if isinstance(out.get("symbol_views"), list):
            for view in out["symbol_views"]:
                if not isinstance(view, dict):
                    continue
                _split_scenarios_list(view)
                view.pop("scenarios", None)
                conf = view.pop("confidence", None)
                if "probability_estimate" not in view and conf is not None:
                    try:
                        c = float(conf)
                        view["probability_estimate"] = c / 100.0 if c > 1.0 else c
                    except (TypeError, ValueError):
                        view["probability_estimate"] = 0.5
                view.setdefault("probability_estimate", 0.5)
                view.setdefault("probability_basis", "llm")
                view.setdefault("notes", [])
                view["notes"] = _as_string_list(view.get("notes"))
                for state_key, default in market_defaults.items():
                    if view.get(state_key) is None:
                        view[state_key] = default
                for scen_key in ("upside_scenario", "downside_scenario"):
                    if scen_key in view:
                        view[scen_key] = _normalize_scenario(view[scen_key])

    if looks_risk and not looks_cio and not looks_quant and not looks_mi:
        # Input-only / prompt-echo field — not on RiskManagerOutput.
        # Keep it when the payload is also a market-intelligence sheet.
        out.pop("data_quality_score", None)
        out.setdefault("cash_pct", 50.0)
        out.setdefault("gross_exposure_pct", 0.0)
        out.setdefault("notes", [])
        out["notes"] = _as_string_list(out.get("notes"))

    if looks_devil and not looks_cio:
        if "prefer_no_trade" not in out:
            rec = str(out.get("recommendation") or out.get("overall_verdict") or "").upper()
            try:
                challenge = float(out.get("challenge_score") or 0.0)
            except (TypeError, ValueError):
                challenge = 0.0
            out["prefer_no_trade"] = rec in {"WAIT", "NO_TRADE"} or challenge >= 0.7
        if "recommendation" not in out and out.get("overall_verdict") is not None:
            out["recommendation"] = out.pop("overall_verdict")
        else:
            out.pop("overall_verdict", None)
        for junk in _DEVIL_JUNK:
            out.pop(junk, None)
        out.setdefault("prefer_no_trade_rationale", "")
        if "information_already_in_price" not in out:
            out["information_already_in_price"] = False
        out.setdefault("information_already_in_price_rationale", "")
        if "challenge_score" not in out:
            out["challenge_score"] = 0.5
        if "opposing_market_scenario" not in out:
            out["opposing_market_scenario"] = "Unspecified opposing scenario"
        else:
            out["opposing_market_scenario"] = _as_text(out["opposing_market_scenario"])
        out["immediate_withdrawal_conditions"] = _as_string_list(
            out.get("immediate_withdrawal_conditions")
        )
        out["missing_information"] = _as_string_list(out.get("missing_information"))
        if "strongest_reason_thesis_is_wrong" not in out:
            out["strongest_reason_thesis_is_wrong"] = "Unspecified challenge"

    if looks_macro and "data_quality_score" not in out and "market_regime" in out:
        out.setdefault("data_quality_score", 0.5)
    if looks_macro and not looks_cio:
        out.pop("sector_impacts", None)  # aliased earlier; drop leftovers
        for key in ("bullish_factors", "bearish_factors", "invalidation_conditions", "conflicts"):
            if key in out:
                out[key] = _as_string_list(out.get(key))

    if looks_cio:
        _unwrap_portfolio_action(out)
        explicit_regime = _first_explicit_regime(out)
        out["market_regime"] = explicit_regime or MarketRegime.NEUTRAL.value
        ra = out.get("risk_approval")
        if isinstance(ra, dict):
            verdict = str(ra.get("overall_verdict") or ra.get("verdict") or "").lower()
            out["risk_approval"] = verdict in {
                RiskVerdict.APPROVED.value,
                RiskVerdict.CONDITIONAL.value,
                RiskVerdict.SIZE_REDUCED.value,
            }
        elif not isinstance(ra, bool):
            out["risk_approval"] = _unwrap_bool(ra) if ra is not None else True
        junk = [
            "devil",
            "overall_verdict",
            "risk",
            "macro",
            "market_intelligence",
            "quant",
            "positions",
            "allowlist",
            "watchlist",
            "portfolio_cash_pct",
        ]
        # A kitchen-sink reply can look like CIO and MI at once. Dropping the
        # score here makes MarketIntelligenceOutput fail after prune.
        if not looks_mi:
            junk.insert(0, "data_quality_score")
        for key in junk:
            out.pop(key, None)
        out.setdefault("hedge_required", False)
        out.setdefault("risk_conditions", [])
        out["risk_conditions"] = _as_string_list(out.get("risk_conditions"))
        if explicit_regime is None:
            out["risk_conditions"].append("market_regime omitted by model; defaulted to NEUTRAL")
        out.setdefault("symbol_actions", [])
        if "cash_target_pct" not in out:
            out["cash_target_pct"] = 50.0
        # Local CIO often HOLDs the book while emitting PARTIAL_SELL on 단타.
        current_pa = str(out.get("portfolio_action") or "").upper()
        if out["symbol_actions"] and current_pa in {"HOLD", "NO_TRADE"}:
            from app.universe.book_strategy import portfolio_action_from_symbol_actions

            derived = portfolio_action_from_symbol_actions(out["symbol_actions"])
            if derived.value not in {"HOLD", "NO_TRADE"}:
                out["portfolio_action"] = derived.value

    return out


def _unwrap_annotation(ann: Any) -> Any:
    from types import UnionType
    from typing import Union, get_args, get_origin

    origin = get_origin(ann)
    if origin is Union or origin is UnionType:
        args = [a for a in get_args(ann) if a is not type(None)]
        return _unwrap_annotation(args[0]) if len(args) == 1 else (args[0] if args else ann)
    return ann


def prune_to_model(data: dict[str, Any], model: type[Any]) -> dict[str, Any]:
    """Drop unknown keys so StrictModel(extra=forbid) can validate LLM JSON."""
    from typing import get_args, get_origin

    from pydantic import BaseModel

    if not isinstance(data, dict) or not issubclass(model, BaseModel):
        return data
    out: dict[str, Any] = {}
    for name, field in model.model_fields.items():
        if name not in data:
            continue
        val = data[name]
        # Explicit nulls for list fields → empty list (LLM loves null).
        ann = _unwrap_annotation(field.annotation)
        origin = get_origin(ann)
        if val is None and origin is list:
            out[name] = []
            continue
        if origin is list:
            inner = get_args(ann)[0] if get_args(ann) else None
            inner = _unwrap_annotation(inner) if inner is not None else None
            if inner is str:
                out[name] = _as_string_list(val)
            elif isinstance(val, list) and isinstance(inner, type) and issubclass(inner, BaseModel):
                out[name] = [
                    prune_to_model(item, inner) if isinstance(item, dict) else item for item in val
                ]
            else:
                out[name] = val
        elif isinstance(ann, type) and issubclass(ann, BaseModel) and isinstance(val, dict):
            out[name] = prune_to_model(val, ann)
        else:
            out[name] = val
    return out


def _unwrap_portfolio_action(out: dict[str, Any]) -> None:
    """gpt-5 sometimes nests the book action: {action, cash_target_pct}."""
    pa = out.get("portfolio_action")
    if not isinstance(pa, dict):
        return
    if "cash_target_pct" not in out and pa.get("cash_target_pct") is not None:
        out["cash_target_pct"] = pa.get("cash_target_pct")
    inner = pa.get("portfolio_action", pa.get("action", pa.get("value")))
    if hasattr(inner, "value"):
        inner = inner.value
    if inner is None or inner == "":
        out.pop("portfolio_action", None)
        return
    out["portfolio_action"] = inner


def _restore_stripped_scores(
    pruned: dict[str, Any],
    model: type[Any],
    source: dict[str, Any],
) -> None:
    """Put back scores the CIO/risk cleanup removes from a kitchen-sink reply.

    gpt-5.4-nano often emits every agent's fields in one object. The CIO cleanup
    drops ``data_quality_score`` so CIO validation stays strict. After prune, the
    target model still needs that score.
    """
    from pydantic import BaseModel

    if (
        not isinstance(pruned, dict)
        or not isinstance(model, type)
        or not issubclass(model, BaseModel)
    ):
        return
    specs = (
        ("data_quality_score", 0.4, False),
        ("confidence", 0.5, True),
    )
    for name, default, percent_ok in specs:
        field = model.model_fields.get(name)
        if field is None or name in pruned or not field.is_required():
            continue
        raw = source.get(name) if isinstance(source, dict) else None
        if raw is None:
            pruned[name] = default
            continue
        clamped = _clamp_unit(raw, percent_ok=percent_ok)
        pruned[name] = clamped if isinstance(clamped, (int, float)) else default
    field = model.model_fields.get("overall_verdict")
    raw_verdict = source.get("overall_verdict") if isinstance(source, dict) else None
    if (
        field is not None
        and "overall_verdict" not in pruned
        and field.is_required()
        and raw_verdict not in (None, "")
    ):
        coerced = coerce_enum_value(RiskVerdict, raw_verdict)
        if isinstance(coerced, RiskVerdict):
            pruned["overall_verdict"] = coerced.value


_REQUIRED_TEXT_DEFAULTS: dict[str, Any] = {
    # Filled only when the target model requires the field and the reply omitted it.
    # Kitchen-sink objects look like CIO, so the devil cleanup (which skips CIO-shaped
    # payloads) never runs, and these required strings would otherwise fail the job.
    "strongest_reason_thesis_is_wrong": "Unspecified challenge",
    "information_already_in_price": False,
    "information_already_in_price_rationale": "",
    "opposing_market_scenario": "Unspecified opposing scenario",
    "prefer_no_trade": False,
    "prefer_no_trade_rationale": "",
    "challenge_score": 0.5,
    # Risk LLM is commentary only. A missing verdict must not buy a second call.
    "overall_verdict": "approved",
}


def _fill_omitted_required(pruned: dict[str, Any], model: type[Any]) -> None:
    from pydantic import BaseModel

    if (
        not isinstance(pruned, dict)
        or not isinstance(model, type)
        or not issubclass(model, BaseModel)
    ):
        return
    for name, default in _REQUIRED_TEXT_DEFAULTS.items():
        field = model.model_fields.get(name)
        if field is None or name in pruned or not field.is_required():
            continue
        pruned[name] = default


def sanitize_for_model(data: dict[str, Any], model: type[Any]) -> dict[str, Any]:
    """Sanitize then prune to the agent's output model fields."""
    cleaned = sanitize_llm_payload(data)
    if not isinstance(cleaned, dict):
        return cleaned
    pruned = prune_to_model(cleaned, model)
    _restore_stripped_scores(pruned, model, data if isinstance(data, dict) else {})
    _fill_omitted_required(pruned, model)
    return pruned


def sanitize_llm_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Best-effort cleanup so StrictModel validation succeeds more often."""

    def walk(node: Any, key: str | None = None) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                nk = _FIELD_ALIASES.get(k, k)
                if nk in out and k != nk:
                    continue
                out[nk] = walk(v, nk)
            if key is None or key in {"", "root"}:
                out.setdefault("timestamp", datetime.now(UTC).isoformat())
            if "cash_target_pct" in out:
                try:
                    out["cash_target_pct"] = max(0.0, min(100.0, float(out["cash_target_pct"])))
                except (TypeError, ValueError):
                    pass
            if "symbol_actions" in out and isinstance(out["symbol_actions"], list):
                out["symbol_actions"] = [
                    _fill_symbol_action_defaults(x) if isinstance(x, dict) else x
                    for x in out["symbol_actions"]
                ]
            if "entry_zone" in out:
                out["entry_zone"] = _normalize_price_zone(out["entry_zone"])
            for scen_key in ("upside_scenario", "downside_scenario"):
                if scen_key in out:
                    out[scen_key] = _normalize_scenario(out[scen_key])
            if "scenarios" in out:
                _split_scenarios_list(out)
            if "importance" in out and (
                "headline" in out or "category" in out or "sentiment" in out
            ):
                _normalize_market_event(out)
            _extract_bool_rationale(
                out, "information_already_in_price", "information_already_in_price_rationale"
            )
            _extract_bool_rationale(out, "prefer_no_trade", "prefer_no_trade_rationale")
            if "opposing_market_scenario" in out:
                out["opposing_market_scenario"] = _as_text(out["opposing_market_scenario"])
            if "crowd_trade_risk" in out and not isinstance(out["crowd_trade_risk"], bool):
                # Sometimes LLM returns prose instead of bool.
                text = _as_text(out["crowd_trade_risk"])
                out["crowd_trade_risk"] = bool(text) and text.lower() not in {"false", "none", "no"}
                if "trap_risk" not in out or not out["trap_risk"]:
                    out.setdefault("missing_information", [])
            return out
        if isinstance(node, list):
            return [walk(x, key) for x in node]
        if key in _BOOL_FIELDS:
            return _unwrap_bool(node)
        if key in _SCORE_FIELDS or (key and key.endswith("_score")):
            # confidence on SymbolActionPlan is 0-100 int — handled in defaults.
            if key == "confidence" and isinstance(node, (int, float)) and node > 1:
                return node
            # Probabilities may arrive as 0-100; quality scores >1 are clamped to 1.
            percent_ok = key in {"probability_estimate", "probability", "confidence"}
            return _clamp_unit(node, percent_ok=percent_ok)
        if key and isinstance(node, str):
            for enum_cls in _ENUM_TYPES:
                # Heuristic: only coerce when field name suggests the enum.
                name = enum_cls.__name__.replace("State", "").lower()
                kn = key.lower()
                if (
                    kn == enum_cls.__name__.lower()
                    or kn.endswith(enum_cls.__name__.lower())
                    or name in kn
                    or kn
                    in {
                        "category",
                        "sentiment",
                        "market_regime",
                        "overall_verdict",
                        "portfolio_action",
                        "action",
                        "order_type",
                        "time_horizon",
                        "verdict",
                    }
                    or kn.endswith("_state")
                    or kn.endswith("_verdict")
                ):
                    # Narrow: match field to enum more carefully below.
                    pass
            coerced = _coerce_by_field(key, node)
            if coerced is not node:
                return coerced
        return node

    cleaned = walk(data, None)
    if isinstance(cleaned, dict):
        return _agent_shape_fixes(cleaned)
    return cleaned


def _coerce_by_field(key: str, value: str) -> Any:
    mapping: dict[str, type[StrEnum]] = {
        "category": NewsCategory,
        "sentiment": Sentiment,
        "market_regime": MarketRegime,
        "overall_verdict": RiskVerdict,
        "verdict": RiskVerdict,
        "portfolio_action": PortfolioAction,
        "action": SymbolAction,
        "order_type": OrderType,
        "time_horizon": TimeHorizon,
        "trend_state": TrendState,
        "market_trend_state": TrendState,
        "momentum_state": MomentumState,
        "market_momentum_state": MomentumState,
        "volatility_state": VolatilityState,
        "market_volatility_state": VolatilityState,
        "breadth_state": BreadthState,
        "market_breadth_state": BreadthState,
        "liquidity_state": LiquidityState,
        "market_liquidity_state": LiquidityState,
    }
    enum_cls = mapping.get(key)
    if enum_cls is None:
        return value
    return coerce_enum_value(enum_cls, value)


def schema_enum_hint() -> str:
    """Compact allowed-values block for system prompts."""
    lines = [
        "ENUMS (use exact strings):",
        f"- sentiment: {', '.join(e.value for e in Sentiment)}",
        f"- category: {', '.join(e.value for e in NewsCategory)}",
        f"- market_regime: {', '.join(e.value for e in MarketRegime)}",
        f"- trend/momentum/volatility/breadth/liquidity *_state: "
        f"{', '.join(e.value for e in TrendState)} / "
        f"{', '.join(e.value for e in MomentumState)} / "
        f"{', '.join(e.value for e in VolatilityState)} / "
        f"{', '.join(e.value for e in BreadthState)} / "
        f"{', '.join(e.value for e in LiquidityState)}",
        f"- overall_verdict: {', '.join(e.value for e in RiskVerdict)}",
        f"- portfolio_action/action: {', '.join(e.value for e in PortfolioAction)}",
        "Booleans must be JSON true/false (not objects).",
        "Scores (data_quality_score, challenge_score, probability*): 0.0-1.0.",
        "cash_target_pct: 0-100. timestamp: ISO-8601 required.",
        "entry_zone must be {min,max}; use upside_scenario/downside_scenario objects "
        "(name/description/probability) — never a bare scenarios key.",
        "macro: expected_sector_impact is [{sector, bias, rationale}, ...] not sector_impacts.",
        "list[str] fields (facts, bullish_factors, …): JSON arrays of strings, not a single string or {factor:…}.",
        "risk output: overall_verdict, cash_pct, gross_exposure_pct — do NOT echo data_quality_score.",
        "devil: prefer_no_trade (bool) + prefer_no_trade_rationale required.",
        "symbol_actions items need: symbol, action, confidence(0-100), target_position_pct, thesis, invalidation.",
    ]
    return "\n".join(lines)
