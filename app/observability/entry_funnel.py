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
the risk manager runs *before* the CIO in ``AgentPipeline``, and the
execution validator stages come last, inside a separate process boundary.

Context identity: ``workflow_id`` is the analysis workflow; ``run_ref`` is
the narrower run/session reference supplied by the caller — the collection
session timestamp in the pipeline, the CIO ``decision_id`` in the validator.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any
from uuid import uuid4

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
STAGE_UNIVERSE = "universe"
STAGE_HORIZON = "horizon"
STAGE_TAPE = "tape"
STAGE_QUANT_VIEW = "quant_view"
STAGE_RISK_GATE = "risk_gate"
STAGE_CIO_PLAN = "cio_plan"
STAGE_VALIDATOR_INPUT = "validator_input"
STAGE_VALIDATOR_CANDIDATE = "validator_candidate"
STAGE_VALIDATOR_RESULT = "validator_result"

#: Actual execution order (risk gate precedes the CIO plan).
STAGE_ORDER: tuple[str, ...] = (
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
)
_STAGE_INDEX = MappingProxyType({stage: i for i, stage in enumerate(STAGE_ORDER)})

REASON_NOT_INSTRUMENTED = "stage_not_observed_in_this_run"
REASON_OBSERVED = "observed_population"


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
            "workflow_id": ctx.workflow_id,
            "invocation_id": ctx.invocation_id,
            "venue": ctx.venue,
            "session_date": ctx.session_date,
            "run_ref": ctx.run_ref,
            "observed_at": ctx.observed_at.isoformat(),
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
