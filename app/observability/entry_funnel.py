"""Entry-funnel stage events — pure builders, no trading policy.

An entry that never happened leaves no row anywhere. The only way to say
*where* a symbol fell out is to write down what each stage actually saw,
while the run is still in the code path that saw it.

Two rules make these records evidence rather than a story:

1. A stage that was not observed is ``UNOBSERVED``. It is never backfilled
   from the symbols that survived further downstream — survivors are a
   subset of the input by definition, so reconstructing an input population
   from them invents a funnel that nobody measured.
2. Every event carries an explicit reason and the version metadata of the
   run that produced it (funnel schema, code SHA, config hash), so a record
   read back next month still describes that run and not today's config.

``STAGE_ORDER`` is the order the real code runs in, not a nominal diagram:
the risk manager runs *before* the CIO in ``AgentPipeline``, the execution
validator stages come next inside a separate process boundary, and the two
broker stages come last — the broker's own acknowledgement of a submitted
order, then the individual executions the broker reported for it.

Context identity: ``workflow_id`` is the analysis workflow; ``run_ref`` is
the narrower run/session reference supplied by the caller — the collection
session timestamp in the pipeline, the CIO ``decision_id`` in the validator
and in the broker stages (an order that carries no decision has none).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any
from uuid import UUID, uuid4, uuid5

FUNNEL_VERSION = "entry_funnel_v1"
UNKNOWN = "unknown"

#: structlog event names.
STAGE_EVENT = "entry_funnel_stage"
SYMBOL_EVENT = "entry_funnel_symbol"

STATUS_INPUT = "INPUT"
STATUS_PASS = "PASS"
STATUS_DROP = "DROP"
STATUS_UNOBSERVED = "UNOBSERVED"
STATUSES: frozenset[str] = frozenset({STATUS_INPUT, STATUS_PASS, STATUS_DROP, STATUS_UNOBSERVED})

STAGE_COLLECTION = "collection"
STAGE_UPSTREAM_SCREENER = "upstream_screener"
STAGE_UNIVERSE = "universe"
STAGE_HORIZON = "horizon"
STAGE_TAPE = "tape"
STAGE_QUANT_VIEW = "quant_view"
STAGE_RISK_GATE = "risk_gate"
STAGE_CIO_PLAN = "cio_plan"
STAGE_VALIDATOR_INPUT = "validator_input"
STAGE_VALIDATOR_CANDIDATE = "validator_candidate"
STAGE_VALIDATOR_RESULT = "validator_result"
STAGE_BROKER_ACK = "broker_ack"
STAGE_BROKER_EXECUTION = "broker_execution"

#: Chronological stage order; upstream screening may share the analysis
#: funnel invocation id while keeping its own run reference.
STAGE_ORDER: tuple[str, ...] = (
    STAGE_UPSTREAM_SCREENER,
    STAGE_COLLECTION,
    STAGE_UNIVERSE,
    STAGE_HORIZON,
    STAGE_TAPE,
    STAGE_QUANT_VIEW,
    STAGE_RISK_GATE,
    STAGE_CIO_PLAN,
    STAGE_VALIDATOR_INPUT,
    STAGE_VALIDATOR_CANDIDATE,
    STAGE_VALIDATOR_RESULT,
    STAGE_BROKER_ACK,
    STAGE_BROKER_EXECUTION,
)
_STAGE_INDEX = MappingProxyType({stage: i for i, stage in enumerate(STAGE_ORDER)})

REASON_NOT_INSTRUMENTED = "stage_not_observed_in_this_run"
REASON_OBSERVED = "observed_population"

#: Where the event's ``observed_at`` actually came from. A broker-supplied
#: instant and the instant we happened to look are not interchangeable, so
#: the difference is recorded rather than smoothed over.
OBSERVED_FROM_CONTEXT = "context_observation"
OBSERVED_FROM_BROKER_SUBMIT = "broker_submitted_at"
OBSERVED_FROM_BROKER_EXECUTION = "broker_execution_time"
OBSERVED_LOCALLY = "local_observation_time"
OBSERVED_AT_SOURCES: frozenset[str] = frozenset(
    {
        OBSERVED_FROM_CONTEXT,
        OBSERVED_FROM_BROKER_SUBMIT,
        OBSERVED_FROM_BROKER_EXECUTION,
        OBSERVED_LOCALLY,
    }
)
#: Sources that assert the broker told us the instant; they may not be used
#: without one.
_BROKER_TIME_SOURCES = frozenset({OBSERVED_FROM_BROKER_SUBMIT, OBSERVED_FROM_BROKER_EXECUTION})

REASON_BROKER_EXECUTION = "broker_reported_execution"
REASON_EXECUTION_AGGREGATE_ONLY = "execution_detail_unobserved_order_aggregate_fallback"
REASON_EXECUTION_UNAVAILABLE = "execution_detail_unobserved_broker_reported_none"

OUTCOME_SUBMIT_TIMEOUT = "submit_timeout"
OUTCOME_SUBMIT_FAILED = "submit_failed"
OUTCOME_AGGREGATE_FALLBACK = "order_aggregate_fallback"
OUTCOME_NO_EXECUTION_DETAIL = "no_execution_detail"

#: Namespace for repeatable observation ids. Fixed forever: changing it would
#: silently re-emit every broker observation already on record.
_OBSERVATION_NAMESPACE = UUID("3a7b1c58-4d2e-4f6a-9b0c-7e1d5f2a8c43")


def observation_id(*parts: Any) -> str:
    """Stable event id for an observation that repeats across polls and paths.

    The same broker fact seen twice — by the submission path and then by the
    poller, or by two polls — must be one record, not two. Deriving the id
    from the fact itself (order, execution id, outcome) is what makes the
    existing ``SystemEvent`` id de-duplication do that work.
    """
    key = "|".join("" if part is None else str(part) for part in parts)
    return str(uuid5(_OBSERVATION_NAMESPACE, f"{FUNNEL_VERSION}|{key}"))


def stage_index(stage: str) -> int:
    """Position in the real execution order. Unknown stages are a bug, not a gap."""
    try:
        return _STAGE_INDEX[stage]
    except KeyError:
        raise ValueError(f"unknown funnel stage: {stage!r}") from None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    out = str(getattr(value, "value", value)).strip()
    return out or None


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class VersionStamp:
    """What produced the event. Frozen so a later read cannot rewrite it."""

    funnel_version: str = FUNNEL_VERSION
    code_sha: str = UNKNOWN
    config_hash: str = UNKNOWN


def version_stamp(settings: Any = None) -> VersionStamp:
    """Reuse the entry-provenance fingerprints, imported lazily.

    Observability must never be the reason a run dies: if the SHA or the
    config hash cannot be read, the stamp says ``unknown`` instead of
    guessing or raising.
    """
    try:
        from app.performance.entry_provenance import code_sha, config_hash

        sha = code_sha() or UNKNOWN
        cfg = config_hash(settings) if settings is not None else UNKNOWN
    except Exception:  # noqa: BLE001 - never break a run for a log field
        return VersionStamp()
    return VersionStamp(code_sha=sha, config_hash=cfg)


@dataclass(frozen=True, slots=True)
class FunnelContext:
    workflow_id: str | None
    run_ref: str | None
    observed_at: datetime
    version: VersionStamp
    invocation_id: str = field(default_factory=lambda: str(uuid4()))
    venue: str | None = None
    session_date: str | None = None
    events: list[dict] = field(default_factory=list, compare=False, repr=False)


def funnel_context(
    *,
    workflow_id: Any = None,
    run_ref: Any = None,
    invocation_id: Any = None,
    observed_at: datetime | None = None,
    settings: Any = None,
    version: VersionStamp | None = None,
    venue: str | None = None,
    session_date: str | None = None,
) -> FunnelContext:
    return FunnelContext(
        workflow_id=_text(workflow_id),
        run_ref=_text(run_ref),
        observed_at=_utc(observed_at),
        version=version or version_stamp(settings),
        invocation_id=_text(invocation_id) or str(uuid4()),
        venue=venue,
        session_date=session_date,
    )


@dataclass(frozen=True, slots=True)
class FunnelEvent:
    stage: str
    order: int
    status: str
    reason: str
    context: FunnelContext
    symbol: str | None = None
    horizon: str | None = None
    count: int | None = None
    order_id: str | None = None
    broker_order_id: str | None = None
    execution_id: str | None = None
    observed_at: datetime | None = None
    observed_at_source: str = OBSERVED_FROM_CONTEXT
    event_id: str = field(default_factory=lambda: str(uuid4()))
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def as_dict(self) -> dict[str, Any]:
        """Flat structlog kwargs. A fresh dict each call — the event is frozen."""
        ctx = self.context
        return {
            "event_id": self.event_id,
            "recorded_at": self.recorded_at.isoformat(),
            "stage": self.stage,
            "stage_order": self.order,
            "status": self.status,
            "reason": self.reason,
            "symbol": self.symbol,
            "horizon": self.horizon,
            "count": self.count,
            "order_id": self.order_id,
            "broker_order_id": self.broker_order_id,
            "execution_id": self.execution_id,
            "workflow_id": ctx.workflow_id,
            "invocation_id": ctx.invocation_id,
            "venue": ctx.venue,
            "session_date": ctx.session_date,
            "run_ref": ctx.run_ref,
            "observed_at": (self.observed_at or ctx.observed_at).isoformat(),
            "observed_at_source": self.observed_at_source,
            "funnel_version": ctx.version.funnel_version,
            "code_sha": ctx.version.code_sha,
            "config_hash": ctx.version.config_hash,
        }


def stage_event(
    ctx: FunnelContext,
    stage: str,
    status: str,
    *,
    reason: str,
    count: int | None = None,
    symbol: Any = None,
    horizon: Any = None,
    order_id: Any = None,
    broker_order_id: Any = None,
    execution_id: Any = None,
    observed_at: datetime | None = None,
    observed_at_source: str = OBSERVED_FROM_CONTEXT,
    event_id: str | None = None,
) -> FunnelEvent:
    order = stage_index(stage)
    if status not in STATUSES:
        raise ValueError(f"unknown funnel status: {status!r}")
    text = (reason or "").strip()
    if not text:
        raise ValueError("every funnel event needs an explicit reason")
    if status == STATUS_UNOBSERVED and count is not None:
        raise ValueError("an unobserved stage has no population; a count would fabricate one")
    if count is not None and int(count) < 0:
        raise ValueError("stage counts cannot be negative")
    if observed_at_source not in OBSERVED_AT_SOURCES:
        raise ValueError(f"unknown observed_at source: {observed_at_source!r}")
    if observed_at is None and observed_at_source in _BROKER_TIME_SOURCES:
        raise ValueError(f"{observed_at_source} claimed without a broker-supplied instant")
    sym = _text(symbol)
    return FunnelEvent(
        stage=stage,
        order=order,
        status=status,
        reason=text,
        context=ctx,
        symbol=sym.upper() if sym else None,
        horizon=_text(horizon),
        count=None if count is None else int(count),
        order_id=_text(order_id),
        broker_order_id=_text(broker_order_id),
        execution_id=_text(execution_id),
        observed_at=None if observed_at is None else _utc(observed_at),
        observed_at_source=observed_at_source,
        **({"event_id": event_id} if event_id else {}),
    )


def unobserved_stage(
    ctx: FunnelContext, stage: str, *, reason: str = REASON_NOT_INSTRUMENTED
) -> FunnelEvent:
    return stage_event(ctx, stage, STATUS_UNOBSERVED, reason=reason)


def stage_counts(
    ctx: FunnelContext,
    observed: Mapping[str, int | None],
    *,
    stages: Sequence[str] = STAGE_ORDER,
    unobserved_reasons: Mapping[str, str] | None = None,
    default_unobserved_reason: str = REASON_NOT_INSTRUMENTED,
    observed_reason: str = REASON_OBSERVED,
) -> list[FunnelEvent]:
    """Ordered ``INPUT`` counts; any stage without its own measurement is ``UNOBSERVED``.

    ``observed[stage] is None`` (or a missing key) means *we did not look*,
    which is different from ``0`` (we looked and the population was empty).
    Neither is ever filled in from a downstream stage's survivors.
    """
    gaps = unobserved_reasons or {}
    events: list[FunnelEvent] = []
    for stage in stages:
        count = observed.get(stage)
        if count is None:
            events.append(
                unobserved_stage(ctx, stage, reason=gaps.get(stage, default_unobserved_reason))
            )
            continue
        events.append(
            stage_event(ctx, stage, STATUS_INPUT, count=int(count), reason=observed_reason)
        )
    return events


def symbol_events(
    ctx: FunnelContext,
    stage: str,
    *,
    passed: Iterable[Any] = (),
    dropped: Mapping[str, str] | None = None,
    horizons: Mapping[str, str] | None = None,
    pass_reason: str = "stage_survivor",
) -> list[FunnelEvent]:
    """Per-symbol ``PASS`` / ``DROP`` records for one stage, survivors first."""
    books = horizons or {}
    events = [
        stage_event(
            ctx,
            stage,
            STATUS_PASS,
            reason=pass_reason,
            symbol=sym,
            horizon=books.get(str(_text(sym) or "").upper()),
        )
        for sym in passed
        if _text(sym)
    ]
    for sym, reason in (dropped or {}).items():
        events.append(
            stage_event(
                ctx,
                stage,
                STATUS_DROP,
                reason=reason,
                symbol=sym,
                horizon=books.get(str(_text(sym) or "").upper()),
            )
        )
    return events


def _required_order(order_id: Any) -> str:
    oid = _text(order_id)
    if not oid:
        raise ValueError("a broker-stage observation must name the local order it belongs to")
    return oid


def broker_ack_event(
    ctx: FunnelContext,
    *,
    order_id: Any,
    outcome: str,
    status: str,
    reason: str,
    symbol: Any,
    broker_order_id: Any = None,
    observed_at: datetime | None = None,
    observed_at_source: str = OBSERVED_LOCALLY,
) -> FunnelEvent:
    """What the broker actually said about a submitted order, once.

    ``outcome`` is the short token the observation is keyed by — the broker's
    own status, or ``submit_failed`` / ``submit_timeout`` when the broker
    returned an error or nothing at all. One order plus one outcome is one
    record, whether the submission path, a status sync or a poll saw it
    first; the first observer's time and reason are the ones kept, because
    those are the ones that were actually observed.
    """
    oid = _required_order(order_id)
    token = _text(outcome)
    if not token:
        raise ValueError("a broker acknowledgement needs an explicit outcome token")
    return stage_event(
        ctx,
        STAGE_BROKER_ACK,
        status,
        reason=reason,
        symbol=symbol,
        order_id=oid,
        broker_order_id=broker_order_id,
        observed_at=observed_at,
        observed_at_source=observed_at_source,
        event_id=observation_id(STAGE_BROKER_ACK, oid, token),
    )


def broker_execution_event(
    ctx: FunnelContext,
    *,
    order_id: Any,
    execution_id: Any,
    symbol: Any,
    executed_at: datetime,
    broker_order_id: Any = None,
    reason: str = REASON_BROKER_EXECUTION,
) -> FunnelEvent:
    """One individual execution the broker reported, keyed by its execution id.

    Only call this for an execution that was actually persisted from the
    broker's own per-execution detail. Quantity and price are deliberately
    not copied here: they live in ``executions`` and must have exactly one
    source of truth.
    """
    oid = _required_order(order_id)
    exec_id = _text(execution_id)
    if not exec_id:
        raise ValueError("a broker execution observation needs the broker's execution id")
    if executed_at is None:
        raise ValueError("a broker execution observation needs the broker's execution instant")
    return stage_event(
        ctx,
        STAGE_BROKER_EXECUTION,
        STATUS_PASS,
        reason=reason,
        symbol=symbol,
        order_id=oid,
        broker_order_id=broker_order_id,
        execution_id=exec_id,
        observed_at=executed_at,
        observed_at_source=OBSERVED_FROM_BROKER_EXECUTION,
        event_id=observation_id(STAGE_BROKER_EXECUTION, oid, exec_id),
    )


def unobserved_execution_detail(
    ctx: FunnelContext,
    *,
    order_id: Any,
    outcome: str,
    reason: str,
    symbol: Any,
    broker_order_id: Any = None,
    observed_at: datetime | None = None,
    observed_at_source: str = OBSERVED_LOCALLY,
) -> FunnelEvent:
    """The broker gave no usable per-execution detail for this order.

    An order-level aggregate fill is this case, not an execution: it is one
    averaged number the broker derived, so it is recorded as the execution
    stage being ``UNOBSERVED`` and never carries an execution id.
    """
    oid = _required_order(order_id)
    token = _text(outcome)
    if not token:
        raise ValueError("an unobserved execution stage needs an explicit outcome token")
    return stage_event(
        ctx,
        STAGE_BROKER_EXECUTION,
        STATUS_UNOBSERVED,
        reason=reason,
        symbol=symbol,
        order_id=oid,
        broker_order_id=broker_order_id,
        observed_at=observed_at,
        observed_at_source=observed_at_source,
        event_id=observation_id(STAGE_BROKER_EXECUTION, oid, token),
    )


def emit(logger: Any, events: Iterable[FunnelEvent]) -> list[FunnelEvent]:
    """Log each event through the caller's structlog logger, in order."""
    out = list(events)
    for event in out:
        event.context.events.append(event.as_dict())
        try:
            logger.info(SYMBOL_EVENT if event.symbol else STAGE_EVENT, **event.as_dict())
        except Exception:  # noqa: BLE001 - a broken log line must not kill a run
            continue
    return out
