"""Four-sleeve candidate and signal-input supply — pure, replayable diagnosis.

A sleeve that took no trade says nothing about *why*. Four very different
failures look identical from the outside: nobody was nominated for the book,
the inputs its signals need were never collected, the symbol was filed under
the wrong book, or everything was supplied and the book's own rules said no.
Only the last one is the strategy working as designed; the first three are
defects that no amount of market regime explains.

This module separates them. It takes what was actually recorded — the roster
rows, the persisted market observations, the persisted entry-funnel events —
and returns one primary cause per symbol and per sleeve, with the measured
values that produced it. It is pure: no I/O, no clock, no settings lookup.
``now`` and the period bounds are arguments, so the same inputs replay to the
same output.

Three rules keep the output evidence rather than narrative:

1. The requirements are *derived* from the live code's own objects —
   ``HorizonPolicy`` for liquidity and the re-evaluation clock,
   ``BookPlaybook`` for the structural gates. Retune a book and this
   diagnosis follows it instead of describing a policy nobody runs.
2. A gate that cannot be replayed from persisted data is listed as such and
   is never guessed. Trend/momentum labels, the probability estimate, the
   regime and the CIO's choice all live in an LLM response that is not
   re-derivable here, so a symbol that clears every replayable gate is
   reported as having *reached* those gates, not as having passed them.
3. Absence of an observation is absence of evidence. No roster row, no
   market snapshot and no funnel event each produce their own explicit
   status; none of them is read as proof that the pipeline skipped a sleeve.

Cause precedence is classification → candidate → data → conditions. A symbol
filed under the wrong book is screened against the wrong floors and the wrong
gates, so its downstream data gap or rejection is a consequence, not the
defect; reporting the misfiling first keeps the fix on the real cause.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from math import isfinite
from typing import Any

from app.market.venues import venue_liquidity_floor, venue_spread_cap
from app.universe.book_strategy import entry_probability_floor, playbook_for
from app.universe.horizons import HorizonPolicy, UniverseHorizon, policy_for

SLEEVE_SUPPLY_VERSION = "sleeve_supply_v1"

#: The four standing books, in capital-allocation order.
SLEEVES: tuple[str, ...] = (
    UniverseHorizon.SCALP.value,
    UniverseHorizon.DAY.value,
    UniverseHorizon.SHORT.value,
    UniverseHorizon.MEDIUM.value,
)

ROSTER_ACTIVE = "active"


class SupplyCause(StrEnum):
    """Mutually exclusive reasons a sleeve produced no entry candidate."""

    CLASSIFICATION_ERROR = "CLASSIFICATION_ERROR"
    CANDIDATE_ABSENT = "CANDIDATE_ABSENT"
    DATA_MISSING = "DATA_MISSING"
    CONDITIONS_UNMET = "CONDITIONS_UNMET"
    SUPPLY_OK = "SUPPLY_OK"


#: Reported with every run so a reader does not have to infer the taxonomy.
CAUSE_DEFINITIONS: Mapping[str, str] = {
    SupplyCause.CLASSIFICATION_ERROR: (
        "The symbol's book assignment is unusable or two sources disagree about it, "
        "so any screen applied to it used the wrong sleeve's thresholds."
    ),
    SupplyCause.CANDIDATE_ABSENT: (
        "Nothing was nominated to this sleeve for the period: no roster row, an "
        "inactive row, a row created after the period, or a row the entry path "
        "was never allowed to consider."
    ),
    SupplyCause.DATA_MISSING: (
        "A candidate existed but the inputs this sleeve's own gates read were not "
        "collected, were unusable, or were older than the sleeve's re-evaluation clock."
    ),
    SupplyCause.CONDITIONS_UNMET: (
        "Candidate and inputs were supplied and a replayable gate of this sleeve "
        "rejected the symbol on measured values."
    ),
    SupplyCause.SUPPLY_OK: (
        "Candidate, classification and required inputs were supplied and every "
        "replayable gate passed. Whatever happened next is in the non-replayable "
        "gates, reported separately — it is not evidence that an entry was taken."
    ),
}

#: Resolution order when several causes apply to one symbol or sleeve.
CAUSE_PRECEDENCE: tuple[SupplyCause, ...] = (
    SupplyCause.CLASSIFICATION_ERROR,
    SupplyCause.CANDIDATE_ABSENT,
    SupplyCause.DATA_MISSING,
    SupplyCause.CONDITIONS_UNMET,
    SupplyCause.SUPPLY_OK,
)

OBSERVED = "OBSERVED"
UNOBSERVED = "UNOBSERVED"


@dataclass(frozen=True, slots=True)
class RequiredInput:
    """One field a sleeve's gates read, and the gate that reads it."""

    field: str
    gate: str


@dataclass(frozen=True, slots=True)
class RosterEntry:
    """A nomination to a book, as the roster recorded it."""

    symbol: str
    horizon: str | None
    status: str = ROSTER_ACTIVE
    source: str | None = None
    #: Standing book for the symbol (``allocation.assigned_horizon``); ``None``
    #: means the universe is free to choose and no conflict can exist.
    standing_horizon: str | None = None
    #: Whether the entry path was allowed to consider the symbol at all.
    #: ``None`` means membership was not checked, not that it failed.
    in_entry_allowlist: bool | None = None
    venue: str | None = None
    #: Symbol is a leveraged ETF while the firm disallows them. A standing
    #: property of the symbol, so it is carried here rather than re-derived.
    leveraged_etf_blocked: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BarObservation:
    """The newest persisted market observation for a symbol inside the period."""

    symbol: str
    as_of: datetime
    provider: str | None = None
    observation_count: int = 1
    distinct_session_dates: int = 1
    last: float | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None
    avg_volume_20d: float | None = None
    atr_14: float | None = None
    rsi_14: float | None = None
    sma_20: float | None = None
    sma_50: float | None = None
    sma_200: float | None = None
    spread_bps: float | None = None
    quality_score: float | None = None
    freshness_score: float | None = None

    def value(self, field: str) -> float | None:
        raw = getattr(self, field, None)
        if raw is None:
            return None
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None
        return number if isfinite(number) else None


@dataclass(frozen=True, slots=True)
class SymbolSupply:
    """One symbol's primary cause plus the measurements behind it."""

    symbol: str
    sleeve: str | None
    cause: SupplyCause
    reason: str
    detail: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "sleeve": self.sleeve,
            "cause": self.cause.value,
            "reason": self.reason,
            **self.detail,
        }


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _normalised_horizon(value: str | None) -> str | None:
    text = str(value or "").strip().lower()
    return text or None


def is_sleeve(value: str | None) -> bool:
    return _normalised_horizon(value) in SLEEVES


def required_inputs(horizon: str) -> tuple[RequiredInput, ...]:
    """Fields the sleeve's own screens and gates read, derived from its objects.

    Only fields a gate actually consults are required. Nothing is required
    "for completeness": a missing field that changes no decision is a gap in
    the record, not a reason to call the sleeve starved.
    """
    policy_for(horizon)  # rejects a horizon that is not one of the four books
    book = playbook_for(horizon)
    needed: list[RequiredInput] = [
        RequiredInput("last", "price_validity_and_turnover_floor"),
        RequiredInput("avg_volume_20d", "min_daily_turnover"),
        RequiredInput("spread_bps", "max_spread_bps"),
    ]
    if book is None:
        return tuple(needed)
    if book.rsi_hard_min is not None or book.rsi_hard_max is not None:
        needed.append(RequiredInput("rsi_14", "rsi_hard_bounds"))
    if book.require_volume_accel:
        needed.append(RequiredInput("volume", "volume_acceleration"))
    if book.require_short_ma:
        needed.append(RequiredInput("sma_20", "price_above_short_ma"))
    if book.require_session_structure:
        needed.extend(
            (
                RequiredInput("open", "session_structure"),
                RequiredInput("high", "session_structure"),
                RequiredInput("low", "session_structure"),
            )
        )
    return tuple(needed)


def optional_inputs(horizon: str) -> tuple[RequiredInput, ...]:
    """Fields that improve a decision but have a documented fallback.

    Missing these degrades the sleeve rather than starving it, so they are
    reported without being counted as a data failure.
    """
    book = playbook_for(horizon)
    optional = [RequiredInput("atr_14", "stop_width_atr_else_pct_fallback")]
    if book is not None and not book.require_short_ma:
        optional.append(RequiredInput("sma_20", "timing_classification_hint"))
    if book is not None and book.rsi_hard_min is None and book.rsi_hard_max is None:
        optional.append(RequiredInput("rsi_14", "timing_classification_hint"))
    return tuple(optional)


def unreplayable_gates(horizon: str) -> tuple[dict[str, Any], ...]:
    """Gates whose inputs are not recoverable from persisted market data.

    Reported on every sleeve so that "reached the gates" is never read as
    "passed the gates". The reference values are the thresholds in force, not
    a claim about what any run produced.
    """
    book = playbook_for(horizon)
    gates: list[dict[str, Any]] = [
        {
            "gate": "entry_probability_floor",
            "needs": "quant_view.probability_estimate",
            "threshold": entry_probability_floor(horizon) if book is not None else None,
        },
        {
            "gate": "structure_state_labels",
            "needs": "quant_view.trend/momentum/liquidity/volatility",
            "threshold": None,
        },
        {
            "gate": "timing_classification",
            "needs": "quant_view state labels plus the bar at decision time",
            "threshold": None,
        },
        {
            "gate": "regime_allowlist",
            "needs": "macro_view.market_regime",
            "threshold": sorted(regime.value for regime in book.new_only_regimes)
            if book is not None
            else None,
        },
        {"gate": "trading_halt", "needs": "halt state at decision time", "threshold": None},
        {"gate": "pre_cio_risk_verdict", "needs": "risk manager output", "threshold": None},
        {"gate": "cio_entry_plan", "needs": "CIO decision", "threshold": None},
        {"gate": "execution_validator", "needs": "validator run", "threshold": None},
    ]
    if _normalised_horizon(horizon) == UniverseHorizon.SCALP.value:
        gates.append(
            {
                "gate": "minutes_to_close_flatten_guard",
                "needs": "minutes to close at decision time",
                "threshold": 45,
            }
        )
    if _normalised_horizon(horizon) == UniverseHorizon.SHORT.value:
        gates.append(
            {
                "gate": "accumulation_overlay",
                "needs": "multi-session accumulation state at decision time",
                "threshold": None,
            }
        )
    return tuple(gates)


def _turnover_floor(policy: HorizonPolicy, venue: str | None) -> float:
    return venue_liquidity_floor(venue, float(policy.min_daily_turnover))


def _spread_cap(policy: HorizonPolicy, venue: str | None) -> float:
    return venue_spread_cap(venue, float(policy.max_spread_bps))


def replay_gates(
    observation: BarObservation,
    *,
    horizon: str,
    venue: str | None = None,
    penny_stock_max_price: float | None = None,
    leveraged_etf_blocked: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Re-evaluate the sleeve gates that persisted data fully determines.

    Returns ``(evaluated, failed)``. Each entry carries the measured value and
    the threshold it was compared against, so a reader can check the verdict
    instead of trusting it. A gate whose input is missing is not evaluated
    here at all — that case is a data gap, reported before gates are replayed.

    The eligibility screen's own thresholds (``penny_stock_max_price``, the
    leveraged-ETF switch) are arguments rather than settings reads, so this
    stays pure. Omitting one skips its gate instead of assuming a default:
    an unevaluated gate is reported as absent, never as passed.
    """
    policy = policy_for(horizon)
    book = playbook_for(horizon)
    evaluated: list[dict[str, Any]] = []

    def record(gate: str, passed: bool, value: Any, threshold: Any) -> None:
        evaluated.append({"gate": gate, "passed": passed, "value": value, "threshold": threshold})

    last = observation.value("last")
    avg_volume = observation.value("avg_volume_20d")
    if last is not None and avg_volume is not None:
        floor = _turnover_floor(policy, venue)
        turnover = last * avg_volume
        record("min_daily_turnover", turnover >= floor, round(turnover, 2), round(floor, 2))
    if last is not None and penny_stock_max_price is not None:
        # `evaluate_symbol_eligibility` drops `last < penny_stock_max_price`.
        record(
            "penny_stock_floor",
            last >= float(penny_stock_max_price),
            last,
            float(penny_stock_max_price),
        )
    if leveraged_etf_blocked:
        record("leveraged_etf_allowed", False, True, False)
    spread = observation.value("spread_bps")
    if spread is not None:
        cap = _spread_cap(policy, venue)
        record("max_spread_bps", spread <= cap, spread, round(cap, 2))
    if book is not None:
        rsi = observation.value("rsi_14")
        if rsi is not None and book.rsi_hard_max is not None:
            record("rsi_hard_max", rsi <= book.rsi_hard_max, rsi, book.rsi_hard_max)
        if rsi is not None and book.rsi_hard_min is not None:
            record("rsi_hard_min", rsi >= book.rsi_hard_min, rsi, book.rsi_hard_min)
        if book.require_short_ma:
            sma_20 = observation.value("sma_20")
            if last is not None and sma_20 is not None:
                record("price_above_short_ma", last > sma_20, last, sma_20)
        if book.require_volume_accel:
            volume = observation.value("volume")
            if volume is not None and avg_volume is not None and avg_volume > 0:
                threshold = book.volume_accel_mult * avg_volume
                record("volume_acceleration", volume >= threshold, volume, round(threshold, 2))
        if book.require_session_structure and last is not None:
            open_ = observation.value("open")
            high = observation.value("high")
            low = observation.value("low")
            if open_ is not None:
                record("above_session_open", last >= open_, last, open_)
            if high is not None and low is not None and high > low:
                typical = (high + low + last) / 3.0
                record("above_session_vwap_proxy", last >= typical, last, round(typical, 4))
    return evaluated, [gate for gate in evaluated if not gate["passed"]]


def max_observation_age_seconds(horizon: str, *, staleness_multiple: float = 1.0) -> float:
    """How old an input may be for this book, from the book's own re-eval clock.

    A scalp view built on a two-hour-old print is not a scalp view. Rather
    than invent a freshness constant, each sleeve inherits the interval at
    which it is supposed to re-decide.
    """
    if staleness_multiple <= 0:
        raise ValueError("staleness_multiple_must_be_positive")
    return float(policy_for(horizon).reeval_seconds) * float(staleness_multiple)


def _classification_defect(
    entry: RosterEntry, observed_horizons: set[str]
) -> tuple[str, dict] | None:
    rostered = _normalised_horizon(entry.horizon)
    standing = _normalised_horizon(entry.standing_horizon)
    if rostered is None:
        return "no_horizon_assigned", {}
    if rostered not in SLEEVES:
        return "horizon_is_not_an_active_sleeve", {"rostered_horizon": rostered}
    if standing is not None and standing != rostered:
        return (
            "roster_horizon_conflicts_with_standing_assignment",
            {"rostered_horizon": rostered, "standing_horizon": standing},
        )
    conflicting = sorted(h for h in observed_horizons if h and h != rostered)
    if conflicting:
        return (
            "pipeline_observed_a_different_horizon",
            {"rostered_horizon": rostered, "observed_horizons": conflicting},
        )
    return None


def diagnose_symbol(
    entry: RosterEntry,
    observation: BarObservation | None,
    *,
    period_start: datetime,
    period_end: datetime,
    observed_horizons: set[str] | None = None,
    staleness_multiple: float = 1.0,
    quality_floor: float | None = None,
    penny_stock_max_price: float | None = None,
) -> SymbolSupply:
    """Assign one primary cause to one nominated symbol.

    Checks run in ``CAUSE_PRECEDENCE`` order and stop at the first hit, so the
    reported cause is the earliest defect in the chain rather than the last
    symptom it produced.
    """
    symbol = entry.symbol.upper()
    rostered = _normalised_horizon(entry.horizon)
    detail: dict[str, Any] = {
        "roster_status": entry.status,
        "roster_source": entry.source,
        "venue": entry.venue,
    }
    if entry.updated_at is not None and _utc(entry.updated_at) > _utc(period_end):
        # The row may have been re-filed since the period it is being used to explain.
        detail["roster_row_mutated_after_period"] = True

    defect = _classification_defect(entry, observed_horizons or set())
    if defect is not None:
        reason, extra = defect
        return SymbolSupply(
            symbol, rostered, SupplyCause.CLASSIFICATION_ERROR, reason, {**detail, **extra}
        )

    sleeve = rostered if rostered in SLEEVES else None
    if sleeve is None:  # the classification check above already proved otherwise
        raise ValueError("unclassified_symbol_reached_supply_checks")

    if entry.created_at is not None and _utc(entry.created_at) > _utc(period_end):
        return SymbolSupply(
            symbol,
            sleeve,
            SupplyCause.CANDIDATE_ABSENT,
            "roster_row_created_after_period",
            {**detail, "roster_created_at": _utc(entry.created_at).isoformat()},
        )
    if str(entry.status or "").strip().lower() != ROSTER_ACTIVE:
        return SymbolSupply(
            symbol,
            sleeve,
            SupplyCause.CANDIDATE_ABSENT,
            f"roster_status_{str(entry.status or 'unknown').strip().lower()}",
            detail,
        )
    if entry.in_entry_allowlist is False:
        return SymbolSupply(
            symbol,
            sleeve,
            SupplyCause.CANDIDATE_ABSENT,
            "not_in_entry_allowlist_for_venue",
            detail,
        )

    max_age = max_observation_age_seconds(sleeve, staleness_multiple=staleness_multiple)
    detail["max_observation_age_seconds"] = max_age
    needed = required_inputs(sleeve)
    detail["required_inputs"] = [item.field for item in needed]

    if observation is None:
        return SymbolSupply(
            symbol,
            sleeve,
            SupplyCause.DATA_MISSING,
            "no_market_observation_in_period",
            {
                **detail,
                "period_start": _utc(period_start).isoformat(),
                "period_end": _utc(period_end).isoformat(),
            },
        )

    as_of = _utc(observation.as_of)
    age = max(0.0, (_utc(period_end) - as_of).total_seconds())
    detail.update(
        {
            "observed_at": as_of.isoformat(),
            "observation_age_seconds": round(age, 3),
            "observation_count": observation.observation_count,
            "distinct_session_dates": observation.distinct_session_dates,
            "provider": observation.provider,
            "quality_score": observation.quality_score,
        }
    )
    missing_optional = [
        item.field for item in optional_inputs(sleeve) if observation.value(item.field) is None
    ]
    if missing_optional:
        detail["missing_optional_inputs"] = sorted(set(missing_optional))

    last = observation.value("last")
    if last is None or last <= 0:
        return SymbolSupply(
            symbol, sleeve, SupplyCause.DATA_MISSING, "unusable_price_observation", detail
        )
    missing = [item.field for item in needed if observation.value(item.field) is None]
    if missing:
        return SymbolSupply(
            symbol,
            sleeve,
            SupplyCause.DATA_MISSING,
            "required_inputs_not_collected",
            {**detail, "missing_required_inputs": missing},
        )
    if quality_floor is not None and observation.quality_score is not None:
        if float(observation.quality_score) < float(quality_floor):
            return SymbolSupply(
                symbol,
                sleeve,
                SupplyCause.DATA_MISSING,
                "observation_quality_below_floor",
                {**detail, "quality_floor": float(quality_floor)},
            )
    if age > max_age:
        # Says the input was too old for this book's clock. Outside a trading
        # session that is the session, not necessarily a collector defect.
        return SymbolSupply(
            symbol,
            sleeve,
            SupplyCause.DATA_MISSING,
            "observation_older_than_sleeve_reeval_clock",
            detail,
        )

    evaluated, failed = replay_gates(
        observation,
        horizon=sleeve,
        venue=entry.venue,
        penny_stock_max_price=penny_stock_max_price,
        leveraged_etf_blocked=entry.leveraged_etf_blocked,
    )
    detail["replayed_gates"] = evaluated
    if failed:
        return SymbolSupply(
            symbol,
            sleeve,
            SupplyCause.CONDITIONS_UNMET,
            "replayable_gate_rejected:" + ",".join(gate["gate"] for gate in failed),
            {**detail, "failed_gates": failed},
        )
    return SymbolSupply(
        symbol,
        sleeve,
        SupplyCause.SUPPLY_OK,
        "reached_non_replayable_gates",
        detail,
    )


def _pipeline_index(
    events: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, list[Mapping[str, Any]]], dict[str, list[Mapping[str, Any]]]]:
    """Split persisted funnel events into per-symbol and per-sleeve buckets."""
    by_symbol: dict[str, list[Mapping[str, Any]]] = {}
    by_sleeve: dict[str, list[Mapping[str, Any]]] = {}
    for event in events:
        symbol = event.get("symbol")
        if symbol:
            by_symbol.setdefault(str(symbol).upper(), []).append(event)
        horizon = _normalised_horizon(event.get("horizon"))  # type: ignore[arg-type]
        if horizon:
            by_sleeve.setdefault(horizon, []).append(event)
    return by_symbol, by_sleeve


def _stage_summary(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    counts: Counter[tuple[Any, Any, Any]] = Counter()
    for event in events:
        counts[(event.get("stage"), event.get("status"), event.get("reason"))] += 1
    return [
        {"stage": stage, "status": status, "reason": reason, "event_count": count}
        for (stage, status, reason), count in sorted(
            counts.items(), key=lambda item: (str(item[0][0]), str(item[0][1]), str(item[0][2]))
        )
    ]


def _dominant_cause(causes: Iterable[SupplyCause]) -> SupplyCause | None:
    """Roll per-symbol causes up to one sleeve verdict.

    SUPPLY_OK wins here even though it is last in ``CAUSE_PRECEDENCE``. The
    two questions differ: for a symbol the question is which defect came
    first, so the earliest one is reported; for a sleeve the question is
    whether the book was supplied at all, and one fully supplied candidate
    answers that regardless of how many others fell out. Calling a sleeve
    starved while it held a usable candidate would point the fix at the
    collector instead of at the sleeve's own gates.
    """
    present = set(causes)
    if not present:
        return None
    if SupplyCause.SUPPLY_OK in present:
        return SupplyCause.SUPPLY_OK
    for cause in CAUSE_PRECEDENCE:
        if cause in present:
            return cause
    return None


def sleeve_supply_diagnosis(
    *,
    roster: Sequence[RosterEntry],
    observations: Mapping[str, BarObservation] | None = None,
    pipeline_events: Sequence[Mapping[str, Any]] = (),
    period_start: datetime,
    period_end: datetime,
    now: datetime,
    staleness_multiple: float = 1.0,
    quality_floor: float | None = None,
    penny_stock_max_price: float | None = None,
    truncated: Mapping[str, bool] | None = None,
    sources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Diagnose all four sleeves from supplied evidence. Deterministic for fixed inputs."""
    if period_start > period_end:
        raise ValueError("reversed_bounds")
    if staleness_multiple <= 0:
        raise ValueError("staleness_multiple_must_be_positive")
    marks = observations or {}
    by_symbol_events, by_sleeve_events = _pipeline_index(pipeline_events)

    diagnoses: list[SymbolSupply] = []
    for entry in roster:
        symbol = entry.symbol.upper()
        observed_horizons = {
            horizon
            for horizon in (
                _normalised_horizon(event.get("horizon"))  # type: ignore[arg-type]
                for event in by_symbol_events.get(symbol, ())
            )
            if horizon
        }
        diagnoses.append(
            diagnose_symbol(
                entry,
                marks.get(symbol),
                period_start=period_start,
                period_end=period_end,
                observed_horizons=observed_horizons,
                staleness_multiple=staleness_multiple,
                quality_floor=quality_floor,
                penny_stock_max_price=penny_stock_max_price,
            )
        )

    sleeves: list[dict[str, Any]] = []
    for sleeve in SLEEVES:
        rows = [item for item in diagnoses if item.sleeve == sleeve]
        counts = Counter(item.cause.value for item in rows)
        events = by_sleeve_events.get(sleeve, [])
        if rows:
            cause = _dominant_cause(item.cause for item in rows) or SupplyCause.CANDIDATE_ABSENT
            reason = (
                "candidates_reached_non_replayable_gates"
                if cause is SupplyCause.SUPPLY_OK
                else f"all_candidates_blocked_earliest_cause_{cause.value.lower()}"
            )
        else:
            cause = SupplyCause.CANDIDATE_ABSENT
            reason = "no_roster_row_assigned_to_sleeve"
        sleeves.append(
            {
                "sleeve": sleeve,
                "cause": cause.value,
                "reason": reason,
                "candidate_count": len(rows),
                "supplied_count": counts.get(SupplyCause.SUPPLY_OK.value, 0),
                "cause_counts": {key: counts[key] for key in sorted(counts)},
                "max_observation_age_seconds": max_observation_age_seconds(
                    sleeve, staleness_multiple=staleness_multiple
                ),
                "required_inputs": [
                    {"field": item.field, "gate": item.gate} for item in required_inputs(sleeve)
                ],
                "optional_inputs": [
                    {"field": item.field, "gate": item.gate} for item in optional_inputs(sleeve)
                ],
                "gates_not_replayable": list(unreplayable_gates(sleeve)),
                "pipeline_observation": OBSERVED if events else UNOBSERVED,
                "pipeline_stages": _stage_summary(events),
                "symbols": [item.as_dict() for item in rows],
            }
        )

    off_sleeve = [item.as_dict() for item in diagnoses if item.sleeve not in SLEEVES]
    observed_symbols = set(by_symbol_events)
    rostered_symbols = {entry.symbol.upper() for entry in roster}
    truncation = dict(truncated or {})
    limitations = [
        "Roster rows are current state; `watchlist_symbols` keeps no history, so a "
        "row re-filed after the period explains today's assignment, not that day's.",
        "SUPPLY_OK means the symbol reached the non-replayable gates. The quant "
        "probability, state labels, regime, risk verdict and CIO plan are not "
        "re-derivable from persisted market data and are never assumed to pass.",
        "Freshness is measured against period_end using the sleeve's own re-eval "
        "clock. Outside a trading session a stale input reflects the session; this "
        "diagnostic does not evaluate market hours.",
        "Gate replay uses the newest observation in the period, not the exact "
        "observation a past run read, so a verdict is about supply at that mark.",
        "A sleeve with no funnel events is UNOBSERVED, which is not evidence that "
        "the pipeline skipped it.",
    ]
    if truncation.get("observations"):
        # A dropped row set can hide a symbol's only mark, and DATA_MISSING is
        # then a property of the query rather than of collection.
        limitations.append(
            "The observation read hit its cap. A symbol whose only marks fell outside "
            "the returned rows is reported DATA_MISSING by truncation, not by evidence; "
            "narrow the period or raise the limit before acting on that verdict."
        )
    if truncation.get("roster"):
        limitations.append(
            "The roster read hit its cap, so candidate counts are partial and a sleeve "
            "reported CANDIDATE_ABSENT may have unread rows."
        )
    if truncation.get("pipeline_events"):
        limitations.append(
            "The funnel read hit its cap, so stage counts are partial and OBSERVED/"
            "UNOBSERVED reflects only the returned rows."
        )
    return {
        "diagnostic": "sleeve_supply",
        "version": SLEEVE_SUPPLY_VERSION,
        "generated_at": _utc(now).isoformat(),
        "period_start": _utc(period_start).isoformat(),
        "period_end": _utc(period_end).isoformat(),
        "staleness_multiple": float(staleness_multiple),
        "quality_floor": quality_floor,
        "penny_stock_max_price": penny_stock_max_price,
        "cause_precedence": [cause.value for cause in CAUSE_PRECEDENCE],
        "cause_definitions": {str(key): value for key, value in CAUSE_DEFINITIONS.items()},
        "sleeves": sleeves,
        "off_sleeve_roster_rows": off_sleeve,
        "pipeline_symbols_without_roster_row": sorted(observed_symbols - rostered_symbols),
        "truncated": truncation,
        "sources": dict(sources or {}),
        "limitations": limitations,
    }
