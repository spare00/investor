"""Freeze what the system knew when an entry was created.

A report that reads today's watchlist, today's config, or today's code to
explain a trade from two months ago is not describing that trade. It is
describing now, with an old symbol attached. The only honest defence is to
write the facts down at entry time and never rewrite them.

What is frozen: the code revision, a hash over an explicit allowlist of
nonsecret decision/risk/trading settings, the entry horizon, the technique
tags, and whatever decision trace (model / prompt / version) exists. Secrets
are never hashed and never stored -- the allowlist is a positive list and
every value still passes a secret guard before it is read.

Rows written before this existed have no provenance, and that stays the
answer. Backfilling them with today's SHA and today's config would invent
evidence, which is the failure this module is here to prevent.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess  # noqa: S404 - local `git rev-parse` only, no user input
from copy import deepcopy
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

PROVENANCE_KEY = "entry_provenance"
PROVENANCE_VERSION = "entry_provenance_v1"
HASH_ALGORITHM = "sha256"
UNKNOWN = "unknown"

#: Marks a row no reliable intent can supply provenance for, so the lookup
#: stops retrying and the report can count honest gaps instead of guessing.
PROVENANCE_MISSING_KEY = "entry_provenance_missing"

# EXPLICIT allowlist. Only nonsecret scalar decision / risk / trading knobs.
# Never `settings.model_dump()`: that sweeps in API keys, tokens, DSNs and
# every future field somebody adds without thinking about this file.
CONFIG_ALLOWLIST: tuple[str, ...] = (
    # Position and portfolio risk
    "max_position_pct",
    "max_sector_pct",
    "max_gross_exposure_pct",
    "max_venue_gross_pct",
    "min_cash_pct",
    "cash_soft_pct",
    "risk_per_trade_pct",
    "daily_max_loss_pct",
    "max_drawdown_pct",
    "max_open_positions",
    "max_consecutive_losses",
    "max_consecutive_losses_halt_day",
    "cooldown_after_loss_minutes",
    "force_close_before_market_close_minutes",
    # Tradability and data gates
    "min_avg_daily_volume",
    "max_bid_ask_spread_bps",
    "min_data_quality_score",
    "max_slippage_bps",
    "penny_stock_max_price",
    "allow_leveraged_etfs",
    # Trading and order policy
    "trading_mode",
    "live_trading_enabled",
    "paper_aggressive_entries",
    "paper_relaxed_data_gates",
    "enable_short_selling",
    "enable_extended_hours_orders",
    "enable_automated_execution",
    "enable_broker_orders",
    "require_manual_order_approval",
    "max_order_slippage_bps",
    "max_order_spread_bps",
    "max_entry_limit_drift_bps",
    "default_closing_policy",
    "position_lot_method",
    "allow_stop_widening",
    "allow_stop_tightening",
    "allow_new_positions_in_closing_window",
    # Decision generation
    "llm_runtime",
    "llm_model",
    "llm_local_model",
    "llm_temperature",
    "llm_reasoning_effort",
    "analysis_decision_ttl_minutes",
    "calculation_version",
    "universe_mode",
    "universe_focus_limit",
    "universe_watchlist_limit",
    "universe_allow_candidate_adds",
    # Upstream screener policy and observation-source controls
    "universe_screener_enabled",
    "universe_screener_min_avg_volume",
    "universe_screener_max_spread_bps",
    "universe_screener_min_price",
    "universe_screener_fetch_live",
    "universe_screener_pause_illiquid",
)

_SECRET_NAME = re.compile(
    r"(secret|token|password|passwd|api_key|credential|private|_dsn$|_url$)", re.IGNORECASE
)
_SHA_RE = re.compile(r"\A[0-9a-f]{7,64}\Z")
_BOOKS = ("scalp", "day", "short", "medium")

_OMIT = object()


# --------------------------------------------------------------------------
# code revision
# --------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _git_head() -> str | None:
    """Repo HEAD, read once. A build with no git tree simply has no SHA."""
    root = Path(__file__).resolve().parents[2]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", "rev-parse", "HEAD"],  # noqa: S607
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip().lower()
    return sha if _SHA_RE.match(sha) else None


def code_sha() -> str:
    """Explicit `INVESTOR_CODE_SHA`, else the git HEAD, else ``unknown``.

    Deployed images have no .git, so the env var is the supported answer
    there. Guessing is not an option: a wrong SHA is worse than no SHA.
    """
    explicit = str(os.environ.get("INVESTOR_CODE_SHA") or "").strip()
    if explicit:
        return explicit.lower() if _SHA_RE.fullmatch(explicit.lower()) else UNKNOWN
    return _git_head() or UNKNOWN


# --------------------------------------------------------------------------
# config fingerprint
# --------------------------------------------------------------------------


def _canonical_value(name: str, value: Any) -> Any:
    if _SECRET_NAME.search(name):
        return _OMIT
    # pydantic SecretStr and anything else that hides itself
    if hasattr(value, "get_secret_value"):
        return _OMIT
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str | int | float | bool):
        return enum_value
    if isinstance(value, str):
        return value
    # Lists, dicts and objects are not in the allowlist by design; if one is
    # added later it is skipped rather than stringified into a fake-stable key.
    return _OMIT


def allowlisted_config(settings: Any) -> dict[str, Any]:
    """The frozen subset, name -> scalar. Missing fields are simply absent."""
    out: dict[str, Any] = {}
    for name in CONFIG_ALLOWLIST:
        if not hasattr(settings, name):
            continue
        canon = _canonical_value(name, getattr(settings, name))
        if canon is _OMIT:
            continue
        out[name] = canon
    return out


def config_hash(settings: Any) -> str:
    """SHA256 over the allowlist, sorted by name.

    Sorting is what makes the hash a fact about the values rather than about
    the order somebody happened to list the fields in.
    """
    fields = allowlisted_config(settings)
    blob = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def config_fingerprint(settings: Any) -> dict[str, Any]:
    fields = allowlisted_config(settings)
    return {
        "algorithm": HASH_ALGORITHM,
        "hash": config_hash(settings),
        "field_count": len(fields),
        "fields": sorted(fields),
    }


# --------------------------------------------------------------------------
# building and freezing
# --------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    if value is None:
        return None
    out = str(getattr(value, "value", value)).strip()
    return out or None


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        stamped = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return stamped.astimezone(UTC).isoformat()
    return _text(value)


def _trace_fields(trace: Any) -> dict[str, Any]:
    if trace is None:
        return {}
    keys = ("model_name", "prompt_version", "prompt_sha256", "agent_version", "schema_version")
    out: dict[str, Any] = {}
    for key in keys:
        raw = trace.get(key) if isinstance(trace, dict) else getattr(trace, key, None)
        val = _text(raw)
        if val:
            out[key] = val
    return out


def _horizon_text(value: Any) -> str | None:
    key = (_text(value) or "").lower()
    return key if key in _BOOKS else None


def build_entry_provenance(
    *,
    settings: Any,
    horizon: Any = None,
    attribution: dict[str, Any] | None = None,
    trace: Any = None,
    decision_id: Any = None,
    decision_timestamp: Any = None,
    entry_plan: dict[str, Any] | None = None,
    frozen_at: datetime | None = None,
) -> dict[str, Any]:
    """The payload stored once, at entry, and never recomputed."""
    technique = {
        key: val
        for key in ("entry_timing", "entry_source", "trend_at_entry")
        if (val := _text((attribution or {}).get(key)))
    }
    decision: dict[str, Any] = {}
    if decision_id is not None:
        decision["decision_id"] = str(decision_id)
    stamped = _iso(decision_timestamp)
    if stamped:
        decision["decision_timestamp"] = stamped
    decision.update(_trace_fields(trace))

    return {
        "version": PROVENANCE_VERSION,
        "frozen_at": _iso(frozen_at or datetime.now(UTC)),
        "code_sha": code_sha(),
        "config": config_fingerprint(settings),
        "horizon": _horizon_text(horizon),
        "technique": technique,
        "decision": decision,
        "entry_plan": deepcopy(entry_plan) if entry_plan is not None else None,
    }


def freeze_into(
    payload: dict[str, Any] | None, provenance: dict[str, Any] | None
) -> dict[str, Any]:
    """Attach provenance to a JSON column. An existing record is never replaced.

    Immutability is the whole point: a rewrite on a later sync would make the
    record describe whenever it was last touched, not the entry.
    """
    out = dict(payload or {})
    existing = out.get(PROVENANCE_KEY)
    if isinstance(existing, dict) and existing:
        return out
    if not provenance:
        return out
    out[PROVENANCE_KEY] = deepcopy(provenance)
    return out


def read_provenance(row: Any) -> dict[str, Any] | None:
    """Frozen record off a row or a plain mapping, or None."""
    if isinstance(row, dict):
        container: Any = row
    else:
        container = getattr(row, "metadata_json", None) or getattr(row, "raw_payload", None) or {}
    if not isinstance(container, dict):
        return None
    found = container.get(PROVENANCE_KEY)
    if isinstance(found, dict) and found:
        return deepcopy(found)
    return None


def provenance_horizon(provenance: dict[str, Any] | None) -> str | None:
    if not isinstance(provenance, dict):
        return None
    return _horizon_text(provenance.get("horizon"))


def frozen_horizon(row: Any) -> str | None:
    """Horizon recorded while the position was live, or None.

    Order of trust: the entry freeze, then the method-trial record opened with
    the position, then the stored exit policy. Today's watchlist is not in the
    list and must not be -- it is re-ranked continuously, so reading it would
    relabel a closed trade every time the universe moves.
    """
    meta = getattr(row, "metadata_json", None)
    meta = dict(meta) if isinstance(meta, dict) else {}

    found = provenance_horizon(meta.get(PROVENANCE_KEY))
    if found:
        return found

    trial = meta.get("trial")
    if isinstance(trial, dict) and trial.get("frozen") is True:
        found = _horizon_text(trial.get("horizon"))
        if found:
            return found

    policy = getattr(row, "exit_policy", None)
    if isinstance(policy, dict):
        found = _horizon_text(policy.get("horizon"))
        if found:
            return found
    return None
