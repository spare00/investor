"""Broker ↔ application ↔ protection ↔ borrow agreement — pure diagnosis.

``ReconciliationService`` already answers one question: do the *open orders*
the broker reports match the ones this application thinks are working. It
does not answer the three that decide whether the book is actually the book
we believe we hold:

1. Does every holding the broker last reported still exist, at the same
   size, in ``positions`` — and vice versa? A position that lives on only
   one side is not a rounding difference, it is a wrong book.
2. Is each holding covered by a *working protective order* of its own, for
   its own size and on the side that reduces it? A resting take-profit or a
   stop for a smaller quantity is partial cover, not cover.
3. When a non-base currency balance is negative, the account is borrowing
   that currency. That must be visible in raw per-currency broker evidence,
   not inferred from an aggregate cash total.

This module is pure: no I/O, no clock, no settings lookup, no ORM. The
caller passes what was persisted and the observation time, so the same
inputs replay to the same report. It changes nothing — it cannot, having
nothing to change.

Three rules keep the output evidence rather than reassurance:

1. Absence of evidence is reported as absence, never as agreement. No
   broker snapshot does not mean "flat"; no currency row does not mean
   "no borrow"; no stop row does not mean "the broker holds one".
2. Every finding carries its provenance — which snapshot, which row, how
   old at the observation time — so a report read back next month can be
   traced to the rows that produced it rather than re-argued.
3. An aggregate fallback balance (``TotalCashValue``) can never establish a
   per-currency fact. It is recorded as evidence that is *missing* for that
   purpose, because one netted number cannot show a negative USD leg behind
   a positive total.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from math import isfinite
from typing import Any

BROKER_RECONCILIATION_VERSION = "broker_reconciliation_monitor_v1"

#: Folded order types that can stand between a position and an adverse move.
PROTECTIVE_ORDER_TYPES: frozenset[str] = frozenset(
    {"stop", "stp", "stop_limit", "stp lmt", "stp_lmt", "trailing_stop", "trail"}
)

#: Share-count difference treated as representation noise rather than drift.
DEFAULT_QUANTITY_TOLERANCE = 1e-6

#: Fraction of the larger market value below which a value gap is not drift.
DEFAULT_MARKET_VALUE_TOLERANCE_PCT = 1.0


class HoldingStatus(StrEnum):
    """How a single (symbol, venue) key compares across the two records."""

    MATCHED = "MATCHED"
    QUANTITY_MISMATCH = "QUANTITY_MISMATCH"
    MARKET_VALUE_MISMATCH = "MARKET_VALUE_MISMATCH"
    BROKER_ONLY = "BROKER_ONLY"
    APPLICATION_ONLY = "APPLICATION_ONLY"


class ProtectionStatus(StrEnum):
    """How much of a holding a working protective order actually covers."""

    COVERED = "COVERED"
    PARTIAL = "PARTIAL"
    UNPROTECTED = "UNPROTECTED"


class BorrowStatus(StrEnum):
    """What the persisted per-currency evidence says about a borrow."""

    NO_BORROW = "NO_BORROW"
    BORROW_OBSERVED = "BORROW_OBSERVED"
    EVIDENCE_AGGREGATE_ONLY = "EVIDENCE_AGGREGATE_ONLY"
    EVIDENCE_MISSING = "EVIDENCE_MISSING"


class MonitorStatus(StrEnum):
    """Overall verdict: a measured disagreement outranks a gap in evidence."""

    RECONCILED = "RECONCILED"
    MISMATCH = "MISMATCH"
    EVIDENCE_MISSING = "EVIDENCE_MISSING"


#: Reported with every run so the reader does not have to infer the taxonomy.
STATUS_DEFINITIONS: Mapping[str, str] = {
    HoldingStatus.MATCHED: (
        "Broker and application agree on quantity and market value for this key, "
        "within the declared tolerances."
    ),
    HoldingStatus.QUANTITY_MISMATCH: "Both sides hold the key but the share counts differ.",
    HoldingStatus.MARKET_VALUE_MISMATCH: (
        "Quantities agree but the recorded market values differ by more than the "
        "declared tolerance; usually a stale local mark rather than a wrong book."
    ),
    HoldingStatus.BROKER_ONLY: (
        "The broker's last persisted snapshot holds this key and the application does not."
    ),
    HoldingStatus.APPLICATION_ONLY: (
        "The application holds this key and the broker's last persisted snapshot does not."
    ),
    ProtectionStatus.COVERED: (
        "Working protective orders on the reducing side cover the whole position."
    ),
    ProtectionStatus.PARTIAL: "Working protective orders cover only part of the position.",
    ProtectionStatus.UNPROTECTED: "No working protective order was found for this position.",
    BorrowStatus.NO_BORROW: "The latest per-currency balance for this currency is not negative.",
    BorrowStatus.BORROW_OBSERVED: (
        "The latest per-currency balance is negative: the account is borrowing this currency."
    ),
    BorrowStatus.EVIDENCE_AGGREGATE_ONLY: (
        "Only an aggregate cash total was persisted for this account. A netted total "
        "cannot establish or rule out a per-currency borrow."
    ),
    BorrowStatus.EVIDENCE_MISSING: (
        "A holding or balance implies this currency is in use, but no per-currency "
        "balance row was persisted for it."
    ),
}

_MISMATCH_STATUSES = frozenset(
    {
        HoldingStatus.QUANTITY_MISMATCH,
        HoldingStatus.MARKET_VALUE_MISMATCH,
        HoldingStatus.BROKER_ONLY,
        HoldingStatus.APPLICATION_ONLY,
    }
)


@dataclass(frozen=True, slots=True)
class BrokerHolding:
    """One position line from the broker book that was persisted."""

    symbol: str
    quantity: float
    venue: str | None = None
    currency: str | None = None
    market_value: float | None = None
    as_of: datetime | None = None
    snapshot_id: str | None = None
    source: str = "portfolio_snapshot_payload"


@dataclass(frozen=True, slots=True)
class LocalPosition:
    """One row of the application's own ``positions`` table."""

    symbol: str
    quantity: float
    venue: str | None = None
    currency: str | None = None
    market_value: float | None = None
    as_of: datetime | None = None
    position_id: str | None = None
    source: str = "positions_table"


@dataclass(frozen=True, slots=True)
class ProtectiveOrder:
    """A working order that can reduce a position if price moves against it."""

    symbol: str
    side: str
    quantity: float
    order_type: str
    status: str
    venue: str | None = None
    stop_price: float | None = None
    order_id: str | None = None
    broker_order_id: str | None = None
    idempotency_key: str | None = None
    source: str = "orders_table_working_rows"


@dataclass(frozen=True, slots=True)
class CurrencyBalance:
    """A persisted raw broker cash balance for one currency."""

    currency: str
    balance: float
    source_tag: str
    is_aggregate_fallback: bool = False
    collected_at: datetime | None = None
    broker_as_of: datetime | None = None
    account_id_reference: str | None = None
    snapshot_id: str | None = None
    source: str = "account_currency_balance_snapshots"


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    at = _utc(value)
    return at.isoformat() if at is not None else None


def _age_seconds(value: datetime | None, now: datetime) -> float | None:
    at = _utc(value)
    if at is None:
        return None
    return round((now - at).total_seconds(), 3)


def _number(value: Any) -> float | None:
    """Parse a stored value, refusing NaN/inf rather than letting them compare."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if isfinite(parsed) else None


def _key(symbol: str, venue: str | None) -> tuple[str, str]:
    return (str(symbol or "").upper(), str(venue or "UNKNOWN").upper())


def normalize_order_type(value: Any) -> str:
    return str(value or "").strip().lower()


def is_protective(order: ProtectiveOrder) -> bool:
    return normalize_order_type(order.order_type) in PROTECTIVE_ORDER_TYPES


def _reducing_side(quantity: float) -> str:
    """The order side that closes the position: sell a long, buy back a short."""
    return "sell" if quantity >= 0 else "buy"


def _holding_finding(
    key: tuple[str, str],
    broker: BrokerHolding | None,
    local: LocalPosition | None,
    *,
    now: datetime,
    quantity_tolerance: float,
    market_value_tolerance_pct: float,
) -> dict[str, Any]:
    symbol, venue = key
    broker_qty = _number(broker.quantity) if broker is not None else None
    local_qty = _number(local.quantity) if local is not None else None
    broker_mv = _number(broker.market_value) if broker is not None else None
    local_mv = _number(local.market_value) if local is not None else None

    if broker is None:
        status = HoldingStatus.APPLICATION_ONLY
        reason = "absent_from_latest_persisted_broker_holdings"
    elif local is None:
        status = HoldingStatus.BROKER_ONLY
        reason = "absent_from_application_positions"
    elif broker_qty is None or local_qty is None:
        status = HoldingStatus.QUANTITY_MISMATCH
        reason = "unparsable_quantity_on_one_side"
    elif abs(broker_qty - local_qty) > quantity_tolerance:
        status = HoldingStatus.QUANTITY_MISMATCH
        reason = "quantity_differs_beyond_tolerance"
    else:
        status = HoldingStatus.MATCHED
        reason = "quantity_matches_within_tolerance"
        if broker_mv is not None and local_mv is not None:
            largest = max(abs(broker_mv), abs(local_mv))
            gap = abs(broker_mv - local_mv)
            if largest > 0 and (gap / largest) * 100.0 > market_value_tolerance_pct:
                status = HoldingStatus.MARKET_VALUE_MISMATCH
                reason = "market_value_differs_beyond_tolerance"

    quantity_delta = (
        round(local_qty - broker_qty, 10)
        if broker_qty is not None and local_qty is not None
        else None
    )
    market_value_delta = (
        round(local_mv - broker_mv, 6) if broker_mv is not None and local_mv is not None else None
    )
    return {
        "symbol": symbol,
        "venue": venue,
        "status": status,
        "reason": reason,
        "broker": (
            None
            if broker is None
            else {
                "quantity": broker_qty,
                "market_value": broker_mv,
                "currency": broker.currency,
                "as_of": _iso(broker.as_of),
                "age_seconds": _age_seconds(broker.as_of, now),
                "snapshot_id": broker.snapshot_id,
                "source": broker.source,
            }
        ),
        "application": (
            None
            if local is None
            else {
                "quantity": local_qty,
                "market_value": local_mv,
                "currency": local.currency,
                "as_of": _iso(local.as_of),
                "age_seconds": _age_seconds(local.as_of, now),
                "position_id": local.position_id,
                "source": local.source,
            }
        ),
        "quantity_delta": quantity_delta,
        "market_value_delta": market_value_delta,
    }


def _protection_finding(
    key: tuple[str, str],
    quantity: float,
    orders: Sequence[ProtectiveOrder],
    *,
    basis: str,
    quantity_tolerance: float,
) -> dict[str, Any]:
    symbol, venue = key
    size = abs(quantity)
    want_side = _reducing_side(quantity)
    covers = [
        is_protective(order) and str(order.side or "").lower() == want_side for order in orders
    ]
    covering = [order for order, ok in zip(orders, covers, strict=True) if ok]
    covered = sum(abs(_number(order.quantity) or 0.0) for order in covering)
    if not covering:
        status = ProtectionStatus.UNPROTECTED
        reason = "no_working_protective_order_on_reducing_side"
    elif covered + quantity_tolerance >= size:
        status = ProtectionStatus.COVERED
        reason = "working_protective_quantity_covers_position"
    else:
        status = ProtectionStatus.PARTIAL
        reason = "working_protective_quantity_below_position_size"
    # A same-side resting order is not protection; naming it keeps an operator
    # from reading the raw order list and concluding the position is covered.
    non_protective = [
        {
            "order_id": order.order_id,
            "order_type": normalize_order_type(order.order_type),
            "side": str(order.side or "").lower(),
            "status": order.status,
            "reason": (
                "wrong_side_for_this_position"
                if is_protective(order)
                else "order_type_is_not_protective"
            ),
        }
        for order, ok in zip(orders, covers, strict=True)
        if not ok
    ]
    return {
        "symbol": symbol,
        "venue": venue,
        "status": status,
        "reason": reason,
        "position_quantity": quantity,
        "quantity_basis": basis,
        "required_side": want_side,
        "covered_quantity": round(covered, 10),
        "uncovered_quantity": round(max(size - covered, 0.0), 10),
        "protective_orders": [
            {
                "order_id": order.order_id,
                "broker_order_id": order.broker_order_id,
                "order_type": normalize_order_type(order.order_type),
                "side": str(order.side or "").lower(),
                "status": order.status,
                "quantity": _number(order.quantity),
                "stop_price": _number(order.stop_price),
                "idempotency_key": order.idempotency_key,
                "source": order.source,
            }
            for order in covering
        ],
        "disregarded_orders": non_protective,
    }


def _currency_finding(
    currency: str,
    balance: CurrencyBalance | None,
    *,
    now: datetime,
    base_currency: str,
    holding_symbols: Sequence[str],
    aggregate_only: bool,
) -> dict[str, Any]:
    is_base = currency == base_currency
    value = _number(balance.balance) if balance is not None else None
    if balance is None:
        status = BorrowStatus.EVIDENCE_MISSING
        reason = "no_persisted_currency_balance_row"
    elif balance.is_aggregate_fallback or aggregate_only:
        status = BorrowStatus.EVIDENCE_AGGREGATE_ONLY
        reason = "only_aggregate_cash_total_persisted"
    elif value is None:
        status = BorrowStatus.EVIDENCE_MISSING
        reason = "unparsable_persisted_balance"
    elif value < 0:
        status = BorrowStatus.BORROW_OBSERVED
        reason = (
            "negative_base_currency_balance_is_margin_borrow"
            if is_base
            else "negative_foreign_currency_balance_is_foreign_borrow"
        )
    else:
        status = BorrowStatus.NO_BORROW
        reason = "latest_persisted_balance_is_not_negative"
    return {
        "currency": currency,
        "is_base_currency": is_base,
        "status": status,
        "reason": reason,
        "foreign_borrow": status == BorrowStatus.BORROW_OBSERVED and not is_base,
        "balance": value,
        "holdings_in_currency": list(holding_symbols),
        "evidence": (
            None
            if balance is None
            else {
                "source_tag": balance.source_tag,
                "is_aggregate_fallback": bool(balance.is_aggregate_fallback),
                "collected_at": _iso(balance.collected_at),
                "age_seconds": _age_seconds(balance.collected_at, now),
                "broker_as_of": _iso(balance.broker_as_of),
                "account_id_reference": balance.account_id_reference,
                "snapshot_id": balance.snapshot_id,
                "source": balance.source,
            }
        ),
    }


def reconciliation_diagnosis(
    *,
    broker_holdings: Iterable[BrokerHolding],
    local_positions: Iterable[LocalPosition],
    protective_orders: Iterable[ProtectiveOrder] = (),
    currency_balances: Iterable[CurrencyBalance] = (),
    now: datetime,
    base_currency: str = "AUD",
    broker_observed_at: datetime | None = None,
    broker_holdings_observed: bool = True,
    max_evidence_age_seconds: float | None = None,
    quantity_tolerance: float = DEFAULT_QUANTITY_TOLERANCE,
    market_value_tolerance_pct: float = DEFAULT_MARKET_VALUE_TOLERANCE_PCT,
    truncated: Mapping[str, bool] | None = None,
    sources: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare persisted broker holdings, positions, protection and borrow evidence.

    ``broker_holdings_observed`` is explicit and separate from an empty
    ``broker_holdings``: a snapshot that recorded zero positions is evidence
    of a flat book, while no snapshot at all is no evidence of anything, and
    the two must not produce the same report.
    """
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now_must_be_timezone_aware")
    if quantity_tolerance < 0:
        raise ValueError("quantity_tolerance_must_not_be_negative")
    if market_value_tolerance_pct < 0:
        raise ValueError("market_value_tolerance_pct_must_not_be_negative")
    if max_evidence_age_seconds is not None and max_evidence_age_seconds <= 0:
        raise ValueError("max_evidence_age_seconds_must_be_positive")
    observed_at = now.astimezone(UTC)
    base = str(base_currency or "").upper() or "UNKNOWN"

    broker_by_key: dict[tuple[str, str], BrokerHolding] = {}
    for holding in broker_holdings:
        broker_by_key[_key(holding.symbol, holding.venue)] = holding
    local_by_key: dict[tuple[str, str], LocalPosition] = {}
    for position in local_positions:
        local_by_key[_key(position.symbol, position.venue)] = position
    # Materialised once: the orders are grouped twice and a consumed iterator
    # would silently report every position as unprotected on the second pass.
    orders = list(protective_orders)
    orders_by_key: dict[tuple[str, str], list[ProtectiveOrder]] = {}
    orders_by_symbol: dict[str, list[ProtectiveOrder]] = {}
    for order in orders:
        orders_by_key.setdefault(_key(order.symbol, order.venue), []).append(order)
        # Venue is not recorded on orders everywhere; falling back to the
        # symbol matches a stop to its position instead of calling it missing.
        orders_by_symbol.setdefault(str(order.symbol or "").upper(), []).append(order)

    missing_evidence: list[dict[str, Any]] = []
    if not broker_holdings_observed:
        missing_evidence.append(
            {
                "evidence": "broker_holdings",
                "reason": (
                    "persisted_broker_snapshot_recorded_no_position_list"
                    if broker_observed_at is not None
                    else "no_persisted_broker_holdings_snapshot_in_window"
                ),
                "effect": "holding_agreement_cannot_be_established_absence_is_not_a_flat_book",
            }
        )

    holdings: list[dict[str, Any]] = []
    if broker_holdings_observed:
        for key in sorted(set(broker_by_key) | set(local_by_key)):
            holdings.append(
                _holding_finding(
                    key,
                    broker_by_key.get(key),
                    local_by_key.get(key),
                    now=observed_at,
                    quantity_tolerance=quantity_tolerance,
                    market_value_tolerance_pct=market_value_tolerance_pct,
                )
            )

    # Protection is measured against the broker's size where there is one: the
    # broker is the authority on what is actually at risk.
    protection: list[dict[str, Any]] = []
    for key in sorted(set(broker_by_key) | set(local_by_key)):
        broker = broker_by_key.get(key)
        local = local_by_key.get(key)
        if broker is not None and _number(broker.quantity) is not None:
            quantity, basis = float(broker.quantity), "broker_holdings"
        elif local is not None and _number(local.quantity) is not None:
            quantity, basis = float(local.quantity), "application_positions"
        else:
            continue
        if quantity == 0:
            continue
        matched = orders_by_key.get(key) or orders_by_symbol.get(key[0], [])
        protection.append(
            _protection_finding(
                key,
                quantity,
                matched,
                basis=basis,
                quantity_tolerance=quantity_tolerance,
            )
        )

    latest_balance: dict[str, CurrencyBalance] = {}
    for row in currency_balances:
        code = str(row.currency or "").upper()
        if not code:
            continue
        current = latest_balance.get(code)
        current_at = _utc(current.collected_at) if current is not None else None
        row_at = _utc(row.collected_at)
        if current is None or (row_at is not None and (current_at is None or row_at >= current_at)):
            latest_balance[code] = row
    aggregate_only = bool(latest_balance) and all(
        row.is_aggregate_fallback for row in latest_balance.values()
    )

    symbols_by_currency: dict[str, list[str]] = {}
    for holding in broker_by_key.values():
        code = str(holding.currency or "").upper()
        if code:
            symbols_by_currency.setdefault(code, []).append(str(holding.symbol).upper())
    for position in local_by_key.values():
        code = str(position.currency or "").upper()
        if code:
            symbols_by_currency.setdefault(code, []).append(str(position.symbol).upper())

    currencies = sorted(set(latest_balance) | set(symbols_by_currency) | {base})
    currency_findings = [
        _currency_finding(
            code,
            latest_balance.get(code),
            now=observed_at,
            base_currency=base,
            holding_symbols=sorted(set(symbols_by_currency.get(code, []))),
            aggregate_only=aggregate_only,
        )
        for code in currencies
    ]
    unverifiable = {BorrowStatus.EVIDENCE_MISSING, BorrowStatus.EVIDENCE_AGGREGATE_ONLY}
    for finding in currency_findings:
        if finding["status"] in unverifiable:
            missing_evidence.append(
                {
                    "evidence": "currency_balance",
                    "currency": finding["currency"],
                    "reason": finding["reason"],
                    "effect": "foreign_borrow_can_be_neither_confirmed_nor_ruled_out",
                }
            )

    stale_seconds = max_evidence_age_seconds
    broker_age = _age_seconds(broker_observed_at, observed_at)
    if (
        broker_holdings_observed
        and stale_seconds is not None
        and broker_age is not None
        and broker_age > stale_seconds
    ):
        missing_evidence.append(
            {
                "evidence": "broker_holdings",
                "reason": "persisted_broker_holdings_older_than_max_evidence_age",
                "age_seconds": broker_age,
                "max_evidence_age_seconds": stale_seconds,
                "effect": "agreement_describes_the_snapshot_time_not_now",
            }
        )

    mismatches = [row for row in holdings if row["status"] in _MISMATCH_STATUSES]
    unprotected = [
        row
        for row in protection
        if row["status"] in {ProtectionStatus.UNPROTECTED, ProtectionStatus.PARTIAL}
    ]
    foreign_borrows = [row for row in currency_findings if row["foreign_borrow"]]

    # A measured disagreement outranks a gap in the evidence: both are always
    # listed and counted, but a drift or a naked position is a fact an
    # operator can act on now, and must not be filed behind a missing row.
    if mismatches or unprotected:
        status = MonitorStatus.MISMATCH
    elif missing_evidence:
        status = MonitorStatus.EVIDENCE_MISSING
    else:
        status = MonitorStatus.RECONCILED

    return {
        "version": BROKER_RECONCILIATION_VERSION,
        "status": status,
        "read_only": True,
        "observed_at": observed_at.isoformat(),
        "base_currency": base,
        "broker_holdings_observed": bool(broker_holdings_observed),
        "broker_observed_at": _iso(broker_observed_at),
        "broker_holdings_age_seconds": broker_age,
        "tolerances": {
            "quantity": quantity_tolerance,
            "market_value_pct": market_value_tolerance_pct,
            "max_evidence_age_seconds": stale_seconds,
        },
        "summary": {
            "holdings_compared": len(holdings),
            "matched": sum(1 for row in holdings if row["status"] == HoldingStatus.MATCHED),
            "mismatched": len(mismatches),
            "broker_only": sum(
                1 for row in holdings if row["status"] == HoldingStatus.BROKER_ONLY
            ),
            "application_only": sum(
                1 for row in holdings if row["status"] == HoldingStatus.APPLICATION_ONLY
            ),
            "positions_protected": sum(
                1 for row in protection if row["status"] == ProtectionStatus.COVERED
            ),
            "positions_unprotected": sum(
                1 for row in protection if row["status"] == ProtectionStatus.UNPROTECTED
            ),
            "positions_partially_protected": sum(
                1 for row in protection if row["status"] == ProtectionStatus.PARTIAL
            ),
            "foreign_borrows": len(foreign_borrows),
            "missing_evidence": len(missing_evidence),
        },
        "holdings": holdings,
        "protection": protection,
        "currencies": currency_findings,
        "missing_evidence": missing_evidence,
        "status_definitions": dict(STATUS_DEFINITIONS),
        "truncated": dict(truncated or {}),
        "sources": dict(sources or {}),
    }
