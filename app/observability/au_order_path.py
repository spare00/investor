"""AU (ASX) order-path diagnosis — pure, replayable, evidence only.

An AU order that never traded leaves the same silence behind whether the
contract was never resolved, the gateway refused the route, the order was
sent as a native market order the ASX book rejects, a protective stop was
rewritten into a limit, or the broker simply never answered. Those are five
different defects with five different fixes, and none of them can be told
apart from "no fill".

This module separates them using what was actually written down: the order
rows and their ``raw_payload``, the executions persisted against them, the
broker order events, the submit-failure system events, and the position
lifecycles that claim protection. It is pure — no database, no broker, no
clock, no settings lookup. Every input is an argument, so the same evidence
always replays to the same report.

Three rules keep the output evidence rather than narrative:

1. Absence of an observation is never read as a negative result. No broker
   answer is ``UNOBSERVED``, not "the broker did not reject it"; no fill row
   is ``UNOBSERVED``, not "it did not trade"; and a period with no AU order
   at all reports that there is nothing to diagnose instead of declaring the
   path healthy.
2. The broker's own report and our local intent are kept apart. The local
   row says what we meant to send; only ``raw_payload["broker"]`` says what
   the broker acknowledged. Where they disagree the conflict is the finding
   — neither side is quietly preferred.
3. Venue membership comes from persisted evidence (the venue tag written
   with the order, and the exchange/currency/venue the broker reported),
   never from today's symbol-to-venue configuration. A symbol's mapping can
   change after the order; the recorded order cannot.

The AU test itself is borrowed from the live submission path
(``uses_marketable_limit`` plus the AUD-currency check in
``IbkrBroker.submit_order``) so this diagnosis follows the code that shapes
the orders instead of describing a rule nobody runs.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import Any

from app.brokers.models import canonical_order_type
from app.brokers.venue_orders import is_resting_stop, is_sane_equity_price, uses_marketable_limit

AU_ORDER_PATH_VERSION = "au_order_path_v1"

#: How many ids a finding carries. A finding points into the evidence rather
#: than copying it, so ``count`` stays exact when the list is capped.
MAX_FINDING_EXAMPLES = 20

#: Broker error text is operator-facing and can be long. It is truncated and
#: never parsed into a story beyond the classification below.
MAX_ERROR_TEXT = 240

AUD = "AUD"
OBSERVED = "OBSERVED"
UNOBSERVED = "UNOBSERVED"

_EXPLICIT_FILL_SOURCE = "broker_execution"
_AU_EXCHANGES: frozenset[str] = frozenset({"ASX", "ASX2", "XASX"})


class VenueBasis(StrEnum):
    """On what recorded evidence an order is treated as an AU order."""

    BROKER_CONFIRMED_AU = "BROKER_CONFIRMED_AU"
    INTENT_TAGGED_AU = "INTENT_TAGGED_AU"
    CONFLICTING = "CONFLICTING"
    NOT_AU = "NOT_AU"
    UNOBSERVED = "UNOBSERVED"


#: Bases that put an order inside the AU diagnosis. ``CONFLICTING`` is
#: included deliberately: one side of the record says AU, and dropping it
#: would hide the disagreement instead of reporting it.
AU_BASES: frozenset[str] = frozenset(
    {
        VenueBasis.BROKER_CONFIRMED_AU.value,
        VenueBasis.INTENT_TAGGED_AU.value,
        VenueBasis.CONFLICTING.value,
    }
)


class Shaping(StrEnum):
    """What the broker reported receiving for an AU order."""

    MARKETABLE_LIMIT = "MARKETABLE_LIMIT"
    NATIVE_MARKET_UNCONVERTED = "NATIVE_MARKET_UNCONVERTED"
    LIMIT_WITHOUT_PRICE = "LIMIT_WITHOUT_PRICE"
    RESTING_STOP_PRESERVED = "RESTING_STOP_PRESERVED"
    RESTING_STOP_REWRITTEN_TO_LIMIT = "RESTING_STOP_REWRITTEN_TO_LIMIT"
    OTHER_ORDER_TYPE = "OTHER_ORDER_TYPE"
    UNOBSERVED = "UNOBSERVED"


class Ack(StrEnum):
    """What the record says the broker did with the submission."""

    ACKNOWLEDGED = "ACKNOWLEDGED"
    REJECTED = "REJECTED"
    UNKNOWN_AFTER_TIMEOUT = "UNKNOWN_AFTER_TIMEOUT"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
    NOT_SUBMITTED = "NOT_SUBMITTED"
    UNOBSERVED = "UNOBSERVED"


class Protection(StrEnum):
    """Protective-stop evidence for an AU position, inside the period only."""

    STOP_ORDER_OBSERVED = "STOP_ORDER_OBSERVED"
    CLAIMED_WITHOUT_OBSERVED_STOP_ORDER = "CLAIMED_WITHOUT_OBSERVED_STOP_ORDER"
    UNOBSERVED = "UNOBSERVED"


# Rejection classification. Ordered: the first marker found wins, so the
# specific ASX and contract failures are tested before the generic wrappers
# (`ibkr_submit_failed:` carries the gateway's own text inside it).
REASON_CONTRACT_RESOLUTION = "CONTRACT_RESOLUTION_FAILED"
REASON_ROUTING_PRECAUTION = "ROUTING_PRECAUTION"
REASON_PERMISSION = "PERMISSION_OR_ENTITLEMENT"
REASON_REFERENCE_PRICE = "REFERENCE_PRICE_UNAVAILABLE"
REASON_REQUIRED_PRICE_MISSING = "REQUIRED_PRICE_MISSING"
REASON_ORDER_TYPE_UNSUPPORTED = "ORDER_TYPE_UNSUPPORTED"
REASON_BROKER_VALIDATION = "BROKER_VALIDATION_ERROR"
REASON_SUBMIT_TIMEOUT = "SUBMIT_TIMEOUT"
REASON_UNCLASSIFIED = "UNCLASSIFIED_BROKER_ERROR"
REASON_UNOBSERVED = "UNOBSERVED"

REJECTION_MARKERS: tuple[tuple[str, str], ...] = (
    ("ibkr_contract_not_found", REASON_CONTRACT_RESOLUTION),
    ("ibkr_qualify_failed", REASON_CONTRACT_RESOLUTION),
    ("ibkr_contract_symbol_or_conid_required", REASON_CONTRACT_RESOLUTION),
    ("no security definition", REASON_CONTRACT_RESOLUTION),
    ("ambiguous contract", REASON_CONTRACT_RESOLUTION),
    ("10311", REASON_ROUTING_PRECAUTION),
    ("precautionary", REASON_ROUTING_PRECAUTION),
    ("permission", REASON_PERMISSION),
    ("not permitted", REASON_PERMISSION),
    ("entitle", REASON_PERMISSION),
    ("not subscribed", REASON_PERMISSION),
    ("asx_marketable_limit_no_price", REASON_REFERENCE_PRICE),
    ("asx_requires_reference_price", REASON_REFERENCE_PRICE),
    ("must be a sane positive price", REASON_REFERENCE_PRICE),
    ("limit rounded to zero", REASON_REFERENCE_PRICE),
    ("ibkr_limit_requires_price", REASON_REQUIRED_PRICE_MISSING),
    ("ibkr_stop_requires_price", REASON_REQUIRED_PRICE_MISSING),
    ("ibkr_stop_limit_requires_prices", REASON_REQUIRED_PRICE_MISSING),
    ("missing limit_price", REASON_REQUIRED_PRICE_MISSING),
    ("ibkr_unsupported_order_type", REASON_ORDER_TYPE_UNSUPPORTED),
    ("resting_stop_is_not_a_marketable_limit", REASON_ORDER_TYPE_UNSUPPORTED),
    ("not_a_marketable_limit_venue", REASON_ORDER_TYPE_UNSUPPORTED),
    ("validationerror", REASON_BROKER_VALIDATION),
    ("timeout", REASON_SUBMIT_TIMEOUT),
)

#: Local statuses that show the order never reached a broker.
_PRE_SUBMIT_STATUSES: frozenset[str] = frozenset(
    {
        "created",
        "validating",
        "risk_rejected",
        "pending_approval",
        "approved",
        "new",
        "pending_submit",
        "submitting",
    }
)

#: Local statuses only a broker answer can produce.
_POST_ACK_STATUSES: frozenset[str] = frozenset(
    {
        "accepted",
        "submitted",
        "pending_new",
        "partially_filled",
        "filled",
        "cancel_pending",
        "cancelled",
        "canceled",
        "replace_pending",
        "replaced",
        "expired",
    }
)

_REJECTED_STATUSES: frozenset[str] = frozenset({"rejected", "failed"})


def _text(value: Any) -> str | None:
    if value is None:
        return None
    out = str(getattr(value, "value", value)).strip()
    return out or None


def _upper(value: Any) -> str | None:
    out = _text(value)
    return out.upper() if out else None


def _folded(value: Any) -> str:
    return str(value or "").strip().lower()


def _number(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if isfinite(out) else None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def classify_rejection(*texts: Any) -> str:
    """Reason code for a refusal, from the recorded text only.

    Unmatched text stays ``UNCLASSIFIED_BROKER_ERROR`` and is reported with
    the text beside it: a failure this map has not learned yet must stay
    visible rather than be folded into whichever bucket looks closest.
    """
    joined = " ".join(_folded(item) for item in texts if _text(item) is not None)
    if not joined:
        return REASON_UNOBSERVED
    for marker, code in REJECTION_MARKERS:
        if marker in joined:
            return code
    return REASON_UNCLASSIFIED


@dataclass(frozen=True, slots=True)
class ExecutionEvidence:
    """One persisted execution row belonging to an order."""

    execution_id: str | None = None
    qty: float | None = None
    price: float | None = None
    executed_at: datetime | None = None
    fill_source: str | None = None
    currency: str | None = None
    exchange: str | None = None
    venue: str | None = None

    @property
    def explicit(self) -> bool:
        """True only for a broker-reported execution carrying its own id."""
        return self.fill_source == _EXPLICIT_FILL_SOURCE and bool(_text(self.execution_id))


@dataclass(frozen=True, slots=True)
class BrokerEventEvidence:
    """One persisted broker order event (a status transition that was seen)."""

    event_type: str | None = None
    broker_status: str | None = None
    event_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class OrderEvidence:
    """One persisted order row together with the rows that reference it."""

    order_id: str
    symbol: str
    side: str | None = None
    qty: float | None = None
    status: str | None = None
    order_type: str | None = None
    limit_price: float | None = None
    stop_price: float | None = None
    created_at: datetime | None = None
    submitted_at: datetime | None = None
    broker_order_id: str | None = None
    idempotency_key: str | None = None
    raw_payload: Mapping[str, Any] = field(default_factory=dict)
    executions: tuple[ExecutionEvidence, ...] = ()
    broker_events: tuple[BrokerEventEvidence, ...] = ()
    failure_events: tuple[Mapping[str, Any], ...] = ()

    @property
    def broker_raw(self) -> Mapping[str, Any]:
        """What the broker reported for this order, or an empty mapping."""
        payload = _mapping(self.raw_payload)
        broker = _mapping(payload.get("broker"))
        return broker or _mapping(payload.get("broker_sync"))


@dataclass(frozen=True, slots=True)
class LifecycleEvidence:
    """One position lifecycle and what it claims about protection."""

    lifecycle_id: str
    symbol: str
    venue: str | None = None
    currency: str | None = None
    status: str | None = None
    stop_price: float | None = None
    stop_status: str | None = None
    protection_submitted: bool = False
    opened_at: datetime | None = None
    closed_at: datetime | None = None


def _says_au(*, venue: Any = None, exchange: Any = None, currency: Any = None) -> tuple[bool, bool]:
    """``(says AU, says not AU)`` for one side of the record.

    Mirrors the live submission test: the venue/exchange pair that routes to
    a marketable limit, or an AUD-denominated contract.
    """
    venue_text = _upper(venue)
    exchange_text = _upper(exchange)
    currency_text = _upper(currency)
    if venue_text is None and exchange_text is None and currency_text is None:
        return False, False
    au = uses_marketable_limit(venue_text, exchange_text)
    au = au or (exchange_text in _AU_EXCHANGES if exchange_text else False)
    au = au or currency_text == AUD
    return au, not au


def venue_evidence(order: OrderEvidence) -> dict[str, Any]:
    """Venue basis for one order, from that order's own recorded fields."""
    payload = _mapping(order.raw_payload)
    broker = order.broker_raw
    intent_venue = _upper(payload.get("venue"))
    broker_venue = _upper(broker.get("venue"))
    broker_exchange = _upper(broker.get("exchange"))
    broker_currency = _upper(broker.get("currency"))

    intent_au, intent_non_au = _says_au(venue=intent_venue)
    broker_au, broker_non_au = _says_au(
        venue=broker_venue, exchange=broker_exchange, currency=broker_currency
    )

    fill_venues = sorted({_upper(item.venue) or "" for item in order.executions} - {""})
    fill_exchanges = sorted({_upper(item.exchange) or "" for item in order.executions} - {""})
    fill_currencies = sorted({_upper(item.currency) or "" for item in order.executions} - {""})
    fill_au = AUD in fill_currencies
    for token in fill_venues:
        fill_au = fill_au or _says_au(venue=token)[0]
    for token in fill_exchanges:
        fill_au = fill_au or _says_au(exchange=token)[0]
    broker_au = broker_au or fill_au

    if broker_au and intent_non_au:
        basis = VenueBasis.CONFLICTING
    elif intent_au and broker_non_au and not broker_au:
        basis = VenueBasis.CONFLICTING
    elif broker_au:
        basis = VenueBasis.BROKER_CONFIRMED_AU
    elif intent_au:
        basis = VenueBasis.INTENT_TAGGED_AU
    elif intent_non_au or broker_non_au:
        basis = VenueBasis.NOT_AU
    else:
        basis = VenueBasis.UNOBSERVED

    return {
        "basis": basis.value,
        "intent_venue": intent_venue,
        "broker_venue": broker_venue,
        "broker_exchange": broker_exchange,
        "broker_currency": broker_currency,
        "execution_venues": fill_venues,
        "execution_exchanges": fill_exchanges,
        "execution_currencies": fill_currencies,
    }


def contract_identity(order: OrderEvidence) -> dict[str, Any]:
    """Contract fields the broker confirmed, and what is missing from them."""
    payload = _mapping(order.raw_payload)
    broker = order.broker_raw
    broker_con_id = _number(broker.get("con_id"))
    payload_con_id = _number(payload.get("con_id"))
    con_id: int | None = None
    source: str | None = None
    if broker_con_id:
        con_id, source = int(broker_con_id), "broker_reported"
    elif payload_con_id:
        con_id, source = int(payload_con_id), "local_intent"

    exchange = _upper(broker.get("exchange"))
    currency = _upper(broker.get("currency"))
    observed = bool(broker)

    issues: list[str] = []
    if not observed:
        issues.append("broker_contract_report_unobserved")
    if con_id is None:
        issues.append("con_id_unobserved")
    if observed and exchange is None:
        issues.append("exchange_unobserved")
    if observed and currency is None:
        issues.append("currency_unobserved")
    if currency is not None and currency != AUD:
        issues.append("currency_not_aud")
    return {
        "status": OBSERVED if observed else UNOBSERVED,
        "con_id": con_id,
        "con_id_source": source,
        "exchange": exchange,
        "currency": currency,
        "issues": issues,
    }


def order_shaping(order: OrderEvidence) -> dict[str, Any]:
    """How the order was typed and priced where the broker received it."""
    broker = order.broker_raw
    requested_type = canonical_order_type(order.order_type) if _text(order.order_type) else None
    raw_broker_type = broker.get("order_type") or broker.get("type")
    broker_type = canonical_order_type(raw_broker_type) if _text(raw_broker_type) else None
    broker_limit = _number(broker.get("limit_price"))
    local_limit = _number(order.limit_price)
    stop_price = _number(order.stop_price)
    resting_requested = is_resting_stop(order.order_type)

    issues: list[str] = []
    if resting_requested and stop_price is None:
        issues.append("resting_stop_trigger_price_missing")

    if broker_type is None:
        shaping = Shaping.UNOBSERVED
    elif is_resting_stop(broker_type):
        shaping = Shaping.RESTING_STOP_PRESERVED
    elif resting_requested:
        shaping = Shaping.RESTING_STOP_REWRITTEN_TO_LIMIT
    elif broker_type == "market":
        shaping = Shaping.NATIVE_MARKET_UNCONVERTED
    elif broker_type == "limit":
        price = broker_limit if broker_limit is not None else local_limit
        if is_sane_equity_price(price):
            shaping = Shaping.MARKETABLE_LIMIT
        else:
            shaping = Shaping.LIMIT_WITHOUT_PRICE
    else:
        shaping = Shaping.OTHER_ORDER_TYPE

    return {
        "classification": shaping.value,
        "requested_order_type": requested_type,
        "broker_order_type": broker_type,
        "requested_resting_stop": resting_requested,
        "local_limit_price": local_limit,
        "broker_limit_price": broker_limit,
        "stop_price": stop_price,
        "evidence_source": "broker_reported" if broker_type else UNOBSERVED,
        "issues": issues,
    }


def broker_ack(order: OrderEvidence) -> dict[str, Any]:
    """Whether the broker answered, and with what refusal when it refused."""
    payload = _mapping(order.raw_payload)
    broker = order.broker_raw
    status = _folded(order.status)
    error = _text(payload.get("error"))
    state = _upper(payload.get("state"))
    broker_status = _text(broker.get("status"))
    why_held = _text(broker.get("why_held"))
    broker_order_id = _text(order.broker_order_id)

    event_statuses: set[str] = set()
    for item in order.broker_events:
        seen = _text(item.broker_status) or _text(item.event_type)
        if seen:
            event_statuses.add(seen)

    failure_messages: list[str] = []
    failure_types: set[str] = set()
    for event in order.failure_events:
        message = _text(_mapping(event).get("message"))
        if message:
            failure_messages.append(message)
        event_type = _text(_mapping(event).get("event_type"))
        if event_type:
            failure_types.add(event_type)

    # A timed-out submission that was later found by client order id carries
    # both the timeout marker and a real broker answer; the answer wins, and
    # the earlier timeout stays visible in its own field.
    timed_out = state == "RECONCILIATION_REQUIRED"
    recovered = timed_out and bool(broker_order_id) and status in _POST_ACK_STATUSES
    if status in _REJECTED_STATUSES:
        outcome = Ack.REJECTED
    elif status == "unknown" or (timed_out and not recovered):
        outcome = Ack.UNKNOWN_AFTER_TIMEOUT
    elif status == "reconciliation_required":
        outcome = Ack.RECONCILIATION_REQUIRED
    elif broker_order_id or status in _POST_ACK_STATUSES:
        outcome = Ack.ACKNOWLEDGED
    elif status in _PRE_SUBMIT_STATUSES:
        outcome = Ack.NOT_SUBMITTED
    else:
        outcome = Ack.UNOBSERVED

    # A resubmitted row keeps the previous attempt's error text, so stale text
    # is flagged instead of being read as this attempt's refusal.
    stale_error = bool(error) and outcome is Ack.ACKNOWLEDGED and bool(payload.get("resubmit"))
    reason: str | None = None
    refused = {Ack.REJECTED, Ack.UNKNOWN_AFTER_TIMEOUT, Ack.RECONCILIATION_REQUIRED}
    if outcome in refused:
        reason = classify_rejection(error, broker_status, why_held, *failure_messages)

    return {
        "outcome": outcome.value,
        "reason_code": reason,
        "error_text": error[:MAX_ERROR_TEXT] if error and not stale_error else None,
        "stale_error_text_present": stale_error,
        "timeout_marker_present": timed_out,
        "recovered_after_timeout": recovered,
        "broker_order_id": broker_order_id,
        "broker_reported_status": broker_status,
        "why_held": why_held,
        "local_status": _text(order.status),
        "submitted_at": _iso(order.submitted_at),
        "broker_event_statuses": sorted(event_statuses),
        "submit_failure_event_types": sorted(failure_types),
    }


def execution_evidence(order: OrderEvidence) -> dict[str, Any]:
    """Fill rows observed for the order, keeping detail apart from aggregate."""
    explicit = 0
    aggregate = 0
    quantities: list[float] = []
    for item in order.executions:
        if item.explicit:
            explicit += 1
        else:
            aggregate += 1
        qty = _number(item.qty)
        if qty is not None:
            quantities.append(qty)
    return {
        "status": OBSERVED if order.executions else UNOBSERVED,
        "execution_rows": len(order.executions),
        "explicit_executions": explicit,
        "aggregate_only": bool(aggregate) and explicit == 0,
        "observed_filled_qty": sum(quantities) if quantities else None,
        "quantity_unobserved_rows": len(order.executions) - len(quantities),
    }


def diagnose_order(order: OrderEvidence) -> dict[str, Any]:
    """Full per-order evidence row. Deterministic for fixed input."""
    return {
        "order_id": order.order_id,
        "symbol": _upper(order.symbol),
        "side": _folded(order.side) or None,
        "qty": _number(order.qty),
        "created_at": _iso(order.created_at),
        "venue_evidence": venue_evidence(order),
        "contract_identity": contract_identity(order),
        "shaping": order_shaping(order),
        "broker_ack": broker_ack(order),
        "execution": execution_evidence(order),
    }


Row = Mapping[str, Any]
Predicate = Callable[[Row], bool]


def _basis_of(row: Row) -> str:
    return str(_mapping(row.get("venue_evidence")).get("basis"))


def _shape_of(row: Row) -> str:
    return str(_mapping(row.get("shaping")).get("classification"))


def _shape_issues(row: Row) -> Iterable[str]:
    return _mapping(row.get("shaping")).get("issues") or ()


def _ack_of(row: Row) -> str:
    return str(_mapping(row.get("broker_ack")).get("outcome"))


def _ack_reason(row: Row) -> str | None:
    value = _mapping(row.get("broker_ack")).get("reason_code")
    return str(value) if value else None


def _identity_status(row: Row) -> str:
    return str(_mapping(row.get("contract_identity")).get("status"))


def _identity_issues(row: Row) -> Iterable[str]:
    return _mapping(row.get("contract_identity")).get("issues") or ()


def _execution_status(row: Row) -> str:
    return str(_mapping(row.get("execution")).get("status"))


def _aggregate_only(row: Row) -> bool:
    return bool(_mapping(row.get("execution")).get("aggregate_only"))


def _explicit_executions(row: Row) -> int:
    return int(_mapping(row.get("execution")).get("explicit_executions") or 0)


def _acknowledged_without_execution(row: Row) -> bool:
    return _ack_of(row) == Ack.ACKNOWLEDGED.value and _execution_status(row) == UNOBSERVED


def _finding(
    code: str,
    *,
    observation: str,
    detail: str,
    ids: Sequence[str] = (),
    count: int | None = None,
) -> dict[str, Any]:
    listed = list(ids)
    return {
        "code": code,
        "observation": observation,
        "detail": detail,
        "count": len(listed) if count is None else count,
        "example_ids": listed[:MAX_FINDING_EXAMPLES],
        "examples_truncated": len(listed) > MAX_FINDING_EXAMPLES,
    }


#: (code, predicate, observation, detail). Evaluated against the AU rows; a
#: check that matches nothing emits no finding, so the list is what was seen.
_ORDER_CHECKS: tuple[tuple[str, Predicate, str, str], ...] = (
    (
        "NATIVE_MARKET_ORDER_REACHED_BROKER",
        lambda row: _shape_of(row) == Shaping.NATIVE_MARKET_UNCONVERTED.value,
        OBSERVED,
        "The broker reported a native market order on an AU book, which the ASX "
        "marketable-limit conversion exists to prevent.",
    ),
    (
        "RESTING_STOP_REWRITTEN_TO_LIMIT",
        lambda row: _shape_of(row) == Shaping.RESTING_STOP_REWRITTEN_TO_LIMIT.value,
        OBSERVED,
        "A protective stop was requested but the broker reported a non-trigger order "
        "type, which trades through the current quote instead of resting.",
    ),
    (
        "AU_LIMIT_WITHOUT_OBSERVED_PRICE",
        lambda row: _shape_of(row) == Shaping.LIMIT_WITHOUT_PRICE.value,
        OBSERVED,
        "The broker reported a limit order with no usable limit price recorded.",
    ),
    (
        "ORDER_SHAPING_UNOBSERVED",
        lambda row: _shape_of(row) == Shaping.UNOBSERVED.value,
        UNOBSERVED,
        "No broker order type was persisted, so what the broker received cannot be "
        "read back from the record.",
    ),
    (
        "RESTING_STOP_TRIGGER_PRICE_MISSING",
        lambda row: "resting_stop_trigger_price_missing" in _shape_issues(row),
        OBSERVED,
        "A resting-stop order was recorded without a trigger price.",
    ),
    (
        "BROKER_REJECTED_AU_ORDER",
        lambda row: _ack_of(row) == Ack.REJECTED.value,
        OBSERVED,
        "The broker refused the order. Reason codes are in "
        "stages.broker_ack.rejection_reasons.",
    ),
    (
        "AU_ORDER_UNKNOWN_AFTER_TIMEOUT",
        lambda row: _ack_of(row) == Ack.UNKNOWN_AFTER_TIMEOUT.value,
        UNOBSERVED,
        "The submission timed out or the row was left unknown, so the broker's own "
        "outcome for it was never observed.",
    ),
    (
        "AU_ORDER_RECONCILIATION_REQUIRED",
        lambda row: _ack_of(row) == Ack.RECONCILIATION_REQUIRED.value,
        OBSERVED,
        "The order row was parked for reconciliation; its broker-side truth is "
        "unresolved in this record.",
    ),
    (
        "AU_ORDER_NEVER_SUBMITTED",
        lambda row: _ack_of(row) == Ack.NOT_SUBMITTED.value,
        OBSERVED,
        "The order row never reached a broker: no broker order id and a pre-submit "
        "local status.",
    ),
    (
        "AU_ORDER_ACK_UNOBSERVED",
        lambda row: _ack_of(row) == Ack.UNOBSERVED.value,
        UNOBSERVED,
        "Neither an acknowledgement nor a refusal was persisted for this order.",
    ),
    (
        "CONTRACT_IDENTITY_UNOBSERVED",
        lambda row: _identity_status(row) == UNOBSERVED,
        UNOBSERVED,
        "No broker contract report (exchange, currency, conId) was persisted, so "
        "contract resolution and routing cannot be verified.",
    ),
    (
        "AU_CONTRACT_CURRENCY_NOT_AUD",
        lambda row: "currency_not_aud" in _identity_issues(row),
        OBSERVED,
        "An order treated as AU was confirmed by the broker in another currency.",
    ),
    (
        "VENUE_EVIDENCE_CONFLICT",
        lambda row: _basis_of(row) == VenueBasis.CONFLICTING.value,
        OBSERVED,
        "The local venue tag and the broker's contract report disagree about the "
        "venue of this order.",
    ),
    (
        "ACKNOWLEDGED_WITHOUT_EXECUTION_EVIDENCE",
        _acknowledged_without_execution,
        UNOBSERVED,
        "The broker acknowledged the order and no execution row was persisted for it "
        "in this period. Working, cancelled and unfilled orders look alike here.",
    ),
    (
        "EXECUTION_DETAIL_UNOBSERVED_AGGREGATE_ONLY",
        _aggregate_only,
        UNOBSERVED,
        "Only an order-level aggregate fill was persisted; no broker execution detail "
        "was observed for this order.",
    ),
)


def _protection_rows(
    lifecycles: Sequence[LifecycleEvidence], au_rows: Sequence[Row]
) -> list[dict[str, Any]]:
    """Match protection claims against AU resting-stop orders *in the period*."""
    stop_shapes = {
        Shaping.RESTING_STOP_PRESERVED.value,
        Shaping.RESTING_STOP_REWRITTEN_TO_LIMIT.value,
    }
    stop_orders: dict[str, list[Row]] = {}
    for row in au_rows:
        requested = bool(_mapping(row.get("shaping")).get("requested_resting_stop"))
        if not requested and _shape_of(row) not in stop_shapes:
            continue
        symbol = str(row.get("symbol") or "")
        stop_orders.setdefault(symbol, []).append(row)

    out: list[dict[str, Any]] = []
    for item in lifecycles:
        symbol = _upper(item.symbol) or ""
        matches = stop_orders.get(symbol, [])
        claims = bool(item.protection_submitted) or _number(item.stop_price) is not None
        if matches:
            status = Protection.STOP_ORDER_OBSERVED
        elif claims:
            status = Protection.CLAIMED_WITHOUT_OBSERVED_STOP_ORDER
        else:
            status = Protection.UNOBSERVED
        matched = [str(row["order_id"]) for row in matches][:MAX_FINDING_EXAMPLES]
        rewritten = [
            str(row["order_id"])
            for row in matches
            if _shape_of(row) == Shaping.RESTING_STOP_REWRITTEN_TO_LIMIT.value
        ]
        out.append(
            {
                "lifecycle_id": item.lifecycle_id,
                "symbol": symbol,
                "venue": _upper(item.venue),
                "lifecycle_status": _text(item.status),
                "protection_submitted": bool(item.protection_submitted),
                "stop_status": _text(item.stop_status),
                "stop_price": _number(item.stop_price),
                "status": status.value,
                "matched_order_ids": matched,
                "rewritten_stop_order_ids": rewritten[:MAX_FINDING_EXAMPLES],
            }
        )
    return out


def au_order_path_diagnosis(
    *,
    orders: Sequence[OrderEvidence],
    lifecycles: Sequence[LifecycleEvidence] = (),
    period_start: datetime,
    period_end: datetime,
    now: datetime,
    truncated: Mapping[str, bool] | None = None,
    sources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Diagnose the AU order path from supplied evidence. Pure and replayable."""
    if period_start > period_end:
        raise ValueError("reversed_bounds")

    scanned = [diagnose_order(order) for order in orders]
    au_rows = [row for row in scanned if _basis_of(row) in AU_BASES]
    basis_counts: Counter[str] = Counter(_basis_of(row) for row in scanned)

    identity_issues: Counter[str] = Counter()
    for row in au_rows:
        identity_issues.update(_identity_issues(row))
    shaping_counts: Counter[str] = Counter(_shape_of(row) for row in au_rows)
    ack_counts: Counter[str] = Counter(_ack_of(row) for row in au_rows)
    reason_counts: Counter[str] = Counter()
    for row in au_rows:
        reason = _ack_reason(row)
        if reason:
            reason_counts[reason] += 1

    protection = _protection_rows(lifecycles, au_rows)
    protection_counts: Counter[str] = Counter(str(item["status"]) for item in protection)

    findings: list[dict[str, Any]] = []
    if not au_rows:
        findings.append(
            _finding(
                "AU_ORDER_EVIDENCE_ABSENT",
                observation=UNOBSERVED,
                detail=(
                    "No order in this period carries AU venue evidence. The AU order "
                    "path is undiagnosed here; that is not evidence that it works."
                ),
                count=0,
            )
        )
    for code, predicate, observation, detail in _ORDER_CHECKS:
        ids = [str(row["order_id"]) for row in au_rows if predicate(row)]
        if ids:
            findings.append(_finding(code, observation=observation, detail=detail, ids=ids))

    claimed = [
        str(item["lifecycle_id"])
        for item in protection
        if item["status"] == Protection.CLAIMED_WITHOUT_OBSERVED_STOP_ORDER.value
    ]
    if claimed:
        findings.append(
            _finding(
                "PROTECTION_CLAIMED_WITHOUT_OBSERVED_STOP_ORDER",
                observation=UNOBSERVED,
                detail=(
                    "A position lifecycle claims protection but no AU resting-stop "
                    "order for its symbol was observed inside this period. The stop "
                    "may predate the window; this is an unverified claim, not a "
                    "proven gap."
                ),
                ids=claimed,
            )
        )

    identity_observed = sum(1 for row in au_rows if _identity_status(row) == OBSERVED)
    executions_observed = sum(1 for row in au_rows if _execution_status(row) == OBSERVED)
    return {
        "version": AU_ORDER_PATH_VERSION,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "generated_at": now.isoformat(),
        "read_only": True,
        "scope": {
            "orders_scanned": len(scanned),
            "au_orders": len(au_rows),
            "not_au_orders": basis_counts.get(VenueBasis.NOT_AU.value, 0),
            "venue_unobserved_orders": basis_counts.get(VenueBasis.UNOBSERVED.value, 0),
            "venue_basis_counts": dict(sorted(basis_counts.items())),
        },
        "stages": {
            "contract_identity": {
                "observed": identity_observed,
                "unobserved": len(au_rows) - identity_observed,
                "issue_counts": dict(sorted(identity_issues.items())),
            },
            "order_shaping": {"counts": dict(sorted(shaping_counts.items()))},
            "broker_ack": {
                "counts": dict(sorted(ack_counts.items())),
                "rejection_reasons": dict(sorted(reason_counts.items())),
            },
            "execution": {
                "orders_with_execution_rows": executions_observed,
                "orders_without_execution_rows": len(au_rows) - executions_observed,
                "explicit_executions": sum(_explicit_executions(row) for row in au_rows),
                "aggregate_only_orders": sum(1 for row in au_rows if _aggregate_only(row)),
            },
        },
        "protection": {
            "lifecycles_scanned": len(protection),
            "status_counts": dict(sorted(protection_counts.items())),
            "scan_window": "au_resting_stop_orders_created_inside_the_requested_period_only",
            "lifecycles": protection,
        },
        "findings": findings,
        "orders": au_rows,
        "truncated": dict(truncated or {}),
        "sources": dict(sources or {}),
    }

