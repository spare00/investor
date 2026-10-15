"""AU order-path diagnosis: what the record proves, and what it only omits.

The point of these cases is the difference between a negative result and no
observation. A broker that refused, a broker that never answered and a
broker we never asked all produce "no fill", and the diagnosis is only
useful if it keeps them apart.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.observability.au_order_path import (
    AU_ORDER_PATH_VERSION,
    REASON_CONTRACT_RESOLUTION,
    REASON_PERMISSION,
    REASON_REFERENCE_PRICE,
    REASON_ROUTING_PRECAUTION,
    REASON_SUBMIT_TIMEOUT,
    REASON_UNCLASSIFIED,
    Ack,
    ExecutionEvidence,
    LifecycleEvidence,
    OrderEvidence,
    Protection,
    Shaping,
    VenueBasis,
    au_order_path_diagnosis,
    classify_rejection,
)

START = datetime(2026, 10, 1, tzinfo=UTC)
END = START + timedelta(days=1)
NOW = END + timedelta(minutes=1)


def order(
    order_id: str = "order-1",
    *,
    symbol: str = "BHP",
    status: str = "FILLED",
    order_type: str = "limit",
    limit_price: float | None = 41.2,
    stop_price: float | None = None,
    broker_order_id: str | None = "perm-1",
    raw_payload: dict[str, Any] | None = None,
    executions: tuple[ExecutionEvidence, ...] = (),
    failure_events: tuple[dict[str, Any], ...] = (),
) -> OrderEvidence:
    payload: dict[str, Any] = {"venue": "AU", "con_id": 1234}
    payload.update(raw_payload or {})
    return OrderEvidence(
        order_id=order_id,
        symbol=symbol,
        side="buy",
        qty=100.0,
        status=status,
        order_type=order_type,
        limit_price=limit_price,
        stop_price=stop_price,
        created_at=START + timedelta(hours=1),
        submitted_at=START + timedelta(hours=1),
        broker_order_id=broker_order_id,
        idempotency_key=f"key-{order_id}",
        raw_payload=payload,
        executions=executions,
        failure_events=failure_events,
    )


def broker(**fields: Any) -> dict[str, Any]:
    base = {
        "status": "Filled",
        "order_type": "limit",
        "limit_price": 41.2,
        "currency": "AUD",
        "exchange": "ASX",
        "venue": "AU",
        "con_id": 1234,
    }
    base.update(fields)
    return {"broker": base}


def fill(execution_id: str | None = "exec-1", **fields: Any) -> ExecutionEvidence:
    return ExecutionEvidence(
        execution_id=execution_id,
        qty=fields.pop("qty", 100.0),
        price=fields.pop("price", 41.1),
        executed_at=START + timedelta(hours=1, minutes=1),
        fill_source=fields.pop("fill_source", "broker_execution"),
        currency=fields.pop("currency", "AUD"),
        exchange=fields.pop("exchange", "ASX"),
        venue=fields.pop("venue", "AU"),
    )


def report(*orders: OrderEvidence, lifecycles: tuple[LifecycleEvidence, ...] = ()) -> dict:
    return au_order_path_diagnosis(
        orders=list(orders),
        lifecycles=list(lifecycles),
        period_start=START,
        period_end=END,
        now=NOW,
    )


def codes(result: dict) -> set[str]:
    return {item["code"] for item in result["findings"]}


def only_order(result: dict) -> dict:
    assert len(result["orders"]) == 1
    return result["orders"][0]


def test_a_complete_au_round_trip_reports_no_defect() -> None:
    result = report(order(raw_payload=broker(), executions=(fill(),)))

    row = only_order(result)
    assert result["version"] == AU_ORDER_PATH_VERSION
    assert result["read_only"] is True
    assert result["scope"]["au_orders"] == 1
    assert row["venue_evidence"]["basis"] == VenueBasis.BROKER_CONFIRMED_AU.value
    assert row["contract_identity"]["con_id_source"] == "broker_reported"
    assert row["shaping"]["classification"] == Shaping.MARKETABLE_LIMIT.value
    assert row["broker_ack"]["outcome"] == Ack.ACKNOWLEDGED.value
    assert row["execution"]["explicit_executions"] == 1
    assert codes(result) == set()


def test_no_au_order_reports_absence_rather_than_health() -> None:
    us = order(
        "order-us",
        symbol="NVDA",
        raw_payload={"venue": "US", **broker(currency="USD", exchange="NASDAQ", venue="US")},
    )
    result = report(us)

    assert result["scope"] == {
        "orders_scanned": 1,
        "au_orders": 0,
        "not_au_orders": 1,
        "venue_unobserved_orders": 0,
        "venue_basis_counts": {VenueBasis.NOT_AU.value: 1},
    }
    assert codes(result) == {"AU_ORDER_EVIDENCE_ABSENT"}
    absent = result["findings"][0]
    assert (absent["observation"], absent["count"]) == ("UNOBSERVED", 0)


def test_order_with_no_venue_evidence_is_never_assumed_au() -> None:
    result = report(
        OrderEvidence(order_id="order-bare", symbol="XYZ", status="FILLED", raw_payload={})
    )

    assert result["scope"]["au_orders"] == 0
    assert result["scope"]["venue_unobserved_orders"] == 1
    assert codes(result) == {"AU_ORDER_EVIDENCE_ABSENT"}


def test_missing_broker_report_is_unobserved_not_a_passing_stage() -> None:
    result = report(order(status="pending_submit", broker_order_id=None, raw_payload={}))

    row = only_order(result)
    assert row["venue_evidence"]["basis"] == VenueBasis.INTENT_TAGGED_AU.value
    assert row["contract_identity"]["status"] == "UNOBSERVED"
    assert row["contract_identity"]["con_id_source"] == "local_intent"
    assert row["shaping"]["classification"] == Shaping.UNOBSERVED.value
    assert row["shaping"]["requested_order_type"] == "limit"
    assert row["broker_ack"]["outcome"] == Ack.NOT_SUBMITTED.value
    assert row["execution"]["status"] == "UNOBSERVED"
    assert codes(result) == {
        "ORDER_SHAPING_UNOBSERVED",
        "CONTRACT_IDENTITY_UNOBSERVED",
        "AU_ORDER_NEVER_SUBMITTED",
    }
    assert result["stages"]["contract_identity"]["issue_counts"] == {
        "broker_contract_report_unobserved": 1
    }


def test_native_market_order_reaching_the_broker_is_reported() -> None:
    result = report(
        order(
            order_type="market",
            limit_price=None,
            raw_payload=broker(order_type="MKT", limit_price=None),
        )
    )

    row = only_order(result)
    assert row["shaping"]["classification"] == Shaping.NATIVE_MARKET_UNCONVERTED.value
    assert "NATIVE_MARKET_ORDER_REACHED_BROKER" in codes(result)
    assert result["stages"]["order_shaping"]["counts"] == {
        Shaping.NATIVE_MARKET_UNCONVERTED.value: 1
    }


def test_preserved_and_rewritten_resting_stops_are_separated() -> None:
    preserved = order(
        "order-stop-ok",
        order_type="stop",
        limit_price=None,
        stop_price=38.0,
        raw_payload=broker(order_type="STP", limit_price=None, status="Submitted"),
    )
    rewritten = order(
        "order-stop-bad",
        order_type="stop",
        limit_price=None,
        stop_price=38.0,
        raw_payload=broker(order_type="LMT", limit_price=37.5, status="Submitted"),
    )
    result = report(preserved, rewritten)

    shapes = {row["order_id"]: row["shaping"]["classification"] for row in result["orders"]}
    assert shapes == {
        "order-stop-ok": Shaping.RESTING_STOP_PRESERVED.value,
        "order-stop-bad": Shaping.RESTING_STOP_REWRITTEN_TO_LIMIT.value,
    }
    rewrite = next(f for f in result["findings"] if f["code"] == "RESTING_STOP_REWRITTEN_TO_LIMIT")
    assert rewrite["example_ids"] == ["order-stop-bad"]


def test_resting_stop_without_a_trigger_price_is_flagged() -> None:
    result = report(
        order(
            order_type="stop",
            limit_price=None,
            stop_price=None,
            raw_payload=broker(order_type="STP", limit_price=None, status="Submitted"),
        )
    )

    assert "RESTING_STOP_TRIGGER_PRICE_MISSING" in codes(result)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ibkr_contract_not_found:BHP", REASON_CONTRACT_RESOLUTION),
        ("ibkr_submit_failed:Error 200, No security definition", REASON_CONTRACT_RESOLUTION),
        ("ibkr_submit_failed:Error 10311 precautionary setting", REASON_ROUTING_PRECAUTION),
        ("ibkr_submit_failed:No trading permissions for ASX", REASON_PERMISSION),
        ("asx_marketable_limit_no_price:BHP:asx_requires_reference_price", REASON_REFERENCE_PRICE),
        ("timeout", REASON_SUBMIT_TIMEOUT),
        ("something the map has never seen", REASON_UNCLASSIFIED),
    ],
)
def test_rejection_text_is_classified_or_left_visible(text: str, expected: str) -> None:
    assert classify_rejection(text) == expected


def test_a_refusal_keeps_its_reason_code_and_text() -> None:
    result = report(
        order(
            status="REJECTED",
            broker_order_id=None,
            raw_payload={"error": "ibkr_qualify_failed:BHP:no contract"},
            failure_events=(
                {
                    "event_type": "broker_submit_failed",
                    "message": "ibkr_qualify_failed:BHP:no contract",
                },
            ),
        )
    )

    ack = only_order(result)["broker_ack"]
    assert ack["outcome"] == Ack.REJECTED.value
    assert ack["reason_code"] == REASON_CONTRACT_RESOLUTION
    assert ack["error_text"].startswith("ibkr_qualify_failed")
    assert ack["submit_failure_event_types"] == ["broker_submit_failed"]
    assert result["stages"]["broker_ack"]["rejection_reasons"] == {REASON_CONTRACT_RESOLUTION: 1}
    assert "BROKER_REJECTED_AU_ORDER" in codes(result)


def test_a_refusal_with_no_recorded_text_is_not_invented() -> None:
    result = report(order(status="REJECTED", broker_order_id=None, raw_payload={}))

    ack = only_order(result)["broker_ack"]
    assert (ack["reason_code"], ack["error_text"]) == ("UNOBSERVED", None)


def test_submit_timeout_is_unknown_rather_than_rejected() -> None:
    result = report(
        order(
            status="UNKNOWN",
            broker_order_id=None,
            raw_payload={"error": "timeout", "state": "RECONCILIATION_REQUIRED"},
        )
    )

    ack = only_order(result)["broker_ack"]
    assert ack["outcome"] == Ack.UNKNOWN_AFTER_TIMEOUT.value
    assert ack["reason_code"] == REASON_SUBMIT_TIMEOUT
    finding = next(f for f in result["findings"] if f["code"] == "AU_ORDER_UNKNOWN_AFTER_TIMEOUT")
    assert finding["observation"] == "UNOBSERVED"


def test_an_order_recovered_after_a_timeout_keeps_both_facts() -> None:
    payload = {"error": "timeout", "state": "RECONCILIATION_REQUIRED"}
    payload.update(broker(status="Submitted"))
    result = report(order(status="ACCEPTED", raw_payload=payload))

    ack = only_order(result)["broker_ack"]
    assert ack["outcome"] == Ack.ACKNOWLEDGED.value
    assert (ack["timeout_marker_present"], ack["recovered_after_timeout"]) == (True, True)
    assert "AU_ORDER_UNKNOWN_AFTER_TIMEOUT" not in codes(result)


def test_stale_error_text_from_a_resubmit_is_not_read_as_this_refusal() -> None:
    payload = {"error": "ibkr_submit_failed:earlier attempt", "resubmit": True}
    payload.update(broker())
    result = report(order(raw_payload=payload, executions=(fill(),)))

    ack = only_order(result)["broker_ack"]
    assert ack["outcome"] == Ack.ACKNOWLEDGED.value
    assert (ack["reason_code"], ack["error_text"]) == (None, None)
    assert ack["stale_error_text_present"] is True


def test_venue_disagreement_is_reported_instead_of_resolved() -> None:
    result = report(order(raw_payload=broker(currency="USD", exchange="NASDAQ", venue="US")))

    row = only_order(result)
    assert row["venue_evidence"]["basis"] == VenueBasis.CONFLICTING.value
    assert "currency_not_aud" in row["contract_identity"]["issues"]
    assert {"VENUE_EVIDENCE_CONFLICT", "AU_CONTRACT_CURRENCY_NOT_AUD"} <= codes(result)


def test_execution_rows_can_establish_au_when_the_order_tag_is_missing() -> None:
    bare = OrderEvidence(
        order_id="order-adopted",
        symbol="CSL",
        status="FILLED",
        broker_order_id="perm-9",
        raw_payload={"adopted": True},
        executions=(fill(),),
    )
    result = report(bare)

    row = only_order(result)
    assert row["venue_evidence"]["basis"] == VenueBasis.BROKER_CONFIRMED_AU.value
    assert row["venue_evidence"]["execution_exchanges"] == ["ASX"]


def test_aggregate_only_fill_is_not_counted_as_execution_detail() -> None:
    aggregate = fill(execution_id=None, fill_source="order_aggregate")
    result = report(order(raw_payload=broker(), executions=(aggregate,)))

    execution = only_order(result)["execution"]
    assert (execution["status"], execution["explicit_executions"]) == ("OBSERVED", 0)
    assert execution["aggregate_only"] is True
    assert "EXECUTION_DETAIL_UNOBSERVED_AGGREGATE_ONLY" in codes(result)
    assert result["stages"]["execution"]["explicit_executions"] == 0


def test_acknowledged_without_a_fill_row_is_unobserved_not_a_failure() -> None:
    result = report(order(status="ACCEPTED", raw_payload=broker(status="Submitted")))

    finding = next(
        item
        for item in result["findings"]
        if item["code"] == "ACKNOWLEDGED_WITHOUT_EXECUTION_EVIDENCE"
    )
    assert finding["observation"] == "UNOBSERVED"
    assert result["stages"]["execution"]["orders_without_execution_rows"] == 1


def lifecycle(symbol: str = "BHP", **fields: Any) -> LifecycleEvidence:
    return LifecycleEvidence(
        lifecycle_id=fields.pop("lifecycle_id", "lc-1"),
        symbol=symbol,
        venue="AU",
        status=fields.pop("status", "OPEN"),
        stop_price=fields.pop("stop_price", 38.0),
        stop_status=fields.pop("stop_status", "WORKING"),
        protection_submitted=fields.pop("protection_submitted", True),
    )


def test_protection_claim_matches_an_observed_resting_stop_order() -> None:
    stop = order(
        "order-stop",
        order_type="stop",
        limit_price=None,
        stop_price=38.0,
        raw_payload=broker(order_type="STP", limit_price=None, status="Submitted"),
    )
    result = report(stop, lifecycles=(lifecycle(),))

    row = result["protection"]["lifecycles"][0]
    assert row["status"] == Protection.STOP_ORDER_OBSERVED.value
    assert row["matched_order_ids"] == ["order-stop"]
    assert "PROTECTION_CLAIMED_WITHOUT_OBSERVED_STOP_ORDER" not in codes(result)


def test_protection_claim_without_an_in_period_stop_order_is_unverified() -> None:
    result = report(order(raw_payload=broker()), lifecycles=(lifecycle(),))

    row = result["protection"]["lifecycles"][0]
    assert row["status"] == Protection.CLAIMED_WITHOUT_OBSERVED_STOP_ORDER.value
    finding = next(
        item
        for item in result["findings"]
        if item["code"] == "PROTECTION_CLAIMED_WITHOUT_OBSERVED_STOP_ORDER"
    )
    assert finding["observation"] == "UNOBSERVED"
    assert "may predate the window" in finding["detail"]
    assert result["protection"]["scan_window"].endswith("inside_the_requested_period_only")


def test_a_position_claiming_nothing_is_unobserved_not_unprotected() -> None:
    bare = LifecycleEvidence(lifecycle_id="lc-2", symbol="WES", venue="AU", status="OPEN")
    result = report(order(raw_payload=broker()), lifecycles=(bare,))

    assert result["protection"]["status_counts"] == {Protection.UNOBSERVED.value: 1}
    assert "PROTECTION_CLAIMED_WITHOUT_OBSERVED_STOP_ORDER" not in codes(result)


def test_same_evidence_replays_to_the_same_report() -> None:
    rows = (order(raw_payload=broker(), executions=(fill(),)), order("order-2", status="REJECTED"))

    assert report(*rows) == report(*rows)


def test_reversed_bounds_are_rejected() -> None:
    with pytest.raises(ValueError, match="reversed_bounds"):
        au_order_path_diagnosis(orders=[], period_start=END, period_end=START, now=NOW)

