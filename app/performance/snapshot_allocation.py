"""Diagnostic opening weights from a reconciled, explicitly AUD broker snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from typing import Any

from app.models import PortfolioSnapshot
from app.performance.policy_comparisons import CASH


@dataclass(frozen=True, slots=True)
class InventoryPosition:
    """One broker-reported holding, valued in AUD at the snapshot instant."""

    symbol: str
    venue: str
    currency: str
    quantity: float
    market_value_aud: float


def snapshot_inventory(snapshot: PortfolioSnapshot) -> tuple[dict[str, Any] | None, dict]:
    """Per-position AUD inventory of a snapshot, or the reason it is unusable.

    Every evidence gate lives here so that each reader of a snapshot applies
    the same ones: AUD base currency, no borrow or short financing, a
    position list that matches the recorded count, dated broker FX taken
    within seconds of the mark, and a residual small enough to be rounding.
    """
    payload = snapshot.payload or {}
    account = payload.get("account") or {}
    detail = {
        "snapshot_id": str(snapshot.id),
        "as_of": snapshot.as_of.isoformat(),
        "basis": "broker_reported_endpoint_inventory; not_intraday_use",
    }

    def unavailable(reason):
        return None, {**detail, "status": "UNAVAILABLE", "reason": reason}

    if (account.get("base_currency") or payload.get("base_currency")) != "AUD":
        return unavailable("snapshot_AUD_currency_unverified")
    equity, cash = float(snapshot.equity), float(snapshot.cash)
    if not all(isfinite(value) for value in (equity, cash)) or equity <= 0 or cash < 0:
        return unavailable("invalid_NAV_or_borrow_financing_unsupported")
    for row in account.get("raw_account_values") or []:
        if row.get("tag") == "CashBalance":
            try:
                if float(row.get("value")) < 0:
                    return unavailable("foreign_or_currency_borrow_financing_not_modeled")
            except (TypeError, ValueError):
                return unavailable("currency_cash_evidence_invalid")
    positions = payload.get("positions")
    if not isinstance(positions, list) or len(positions) != snapshot.open_positions:
        return unavailable("endpoint_inventory_missing_or_incomplete")

    def _dated_rate(currency: str) -> tuple[float | None, str | None, str | None]:
        """(rate, broker_as_of, unavailable_reason); rate None iff reason set."""
        if account.get("account_evidence_version") != 1:
            return None, None, "historical_position_FX_unverified"
        candidates = [
            row
            for row in account.get("raw_account_values", [])
            if row.get("tag") == "ExchangeRate" and row.get("currency") == currency
        ]
        if len(candidates) != 1 or not candidates[0].get("broker_as_of"):
            return None, None, "historical_position_FX_time_unverified"
        try:
            observed = datetime.fromisoformat(candidates[0]["broker_as_of"])
            rate = float(candidates[0]["value"])
            if observed.tzinfo is None or not 0 <= (now - observed).total_seconds() <= 30:
                return None, None, "historical_position_FX_not_near_snapshot"
            if not isfinite(rate) or rate <= 0:
                return None, None, "invalid_position_FX_rate"
        except (ValueError, TypeError):
            return None, None, "invalid_position_FX_evidence"
        return rate, observed.isoformat(), None

    holdings: list[InventoryPosition] = []
    fx_evidence = []
    now = (
        snapshot.as_of.replace(tzinfo=UTC)
        if snapshot.as_of.tzinfo is None
        else snapshot.as_of.astimezone(UTC)
    )
    for position in positions:
        try:
            mv = float(position["market_value"])
            quantity = float(position["quantity"])
        except (KeyError, TypeError, ValueError):
            return unavailable("position_values_missing")
        if not isfinite(mv) or not isfinite(quantity) or mv < 0 or quantity < 0:
            return unavailable("invalid_or_short_inventory_financing_unsupported")
        currency, venue = position.get("currency"), position.get("venue")
        if venue not in {"US", "AU"} or not currency:
            return unavailable("position_currency_or_venue_unverified")
        rate = 1.0
        if currency != "AUD":
            position_rate, observed_iso, reason = _dated_rate(currency)
            if position_rate is None:
                return unavailable(reason)
            rate = position_rate
            fx_evidence.append({"currency": currency, "rate": rate, "as_of": observed_iso})
        holdings.append(
            InventoryPosition(
                symbol=str(position.get("symbol") or "").upper(),
                venue=str(venue),
                currency=str(currency),
                quantity=quantity,
                market_value_aud=mv * rate,
            )
        )

    # Broker-identity reconciliation. IBKR's own endpoint numbers close
    # exactly: NetLiquidation − TotalCashValue − AccruedCash −
    # GrossPositionValue is zero to the cent, so when those rows are present
    # the mark is verifiable as a complete inventory and accrued interest
    # joins cash. Positions stay attributed with the dated ledger rate; the
    # gap between that attribution and the broker's own conversion is a
    # bounded allowance (measured in single-digit bps of the converted
    # position value), not rounding to be eaten silently.
    raw_rows = account.get("raw_account_values") or []
    accrued_rows = [
        row
        for row in raw_rows
        if row.get("tag") == "AccruedCash"
        and str(row.get("currency") or "").strip().upper() not in {"", "BASE"}
    ]
    accrued_total = 0.0
    for row in accrued_rows:
        try:
            value = float(row.get("value"))
        except (TypeError, ValueError):
            return unavailable("currency_cash_evidence_invalid")
        if not isfinite(value):
            return unavailable("currency_cash_evidence_invalid")
        currency = str(row.get("currency") or "").upper()
        if value and currency != "AUD":
            accrual_rate, _observed_iso, reason = _dated_rate(currency)
            if accrual_rate is None:
                return unavailable(f"accrued_{reason}")
            value = value * accrual_rate
        accrued_total += value
    gpv_value: float | None = None
    for row in raw_rows:
        if row.get("tag") == "GrossPositionValue" and str(
            row.get("currency") or ""
        ).strip().upper() in {"", "AUD"}:
            try:
                gpv_value = float(row.get("value"))
            except (TypeError, ValueError):
                gpv_value = None
            break
    tolerance = 0.005 * (len(positions) + 2)
    attributed = sum(item.market_value_aud for item in holdings)
    accrued_present = bool(accrued_rows)
    if accrued_present and gpv_value is not None:
        identity = equity - cash - accrued_total - gpv_value
        if not isfinite(identity) or abs(identity) > tolerance:
            return unavailable("endpoint_inventory_does_not_reconcile_to_NAV")
        if not positions and abs(gpv_value) > tolerance:
            return unavailable("endpoint_inventory_does_not_reconcile_to_NAV")
        residual = equity - (cash + accrued_total) - attributed
        # Single-digit-bps broker FX conversion slop is observed in practice;
        # 0.25% of the broker's own converted gross value is the audit fence.
        allowance = tolerance + 0.0025 * abs(gpv_value)
        if abs(residual) > allowance:
            return unavailable("position_FX_conversion_exceeds_allowance")
        cash_aud = cash + accrued_total + residual
        reconciliation_basis = "broker_identity_and_fx_conversion_allowance"
    else:
        # Payloads predating the identity rows keep the legacy algebra.
        residual = equity - cash - attributed
        if abs(residual) > tolerance:
            return unavailable("endpoint_inventory_does_not_reconcile_to_NAV")
        cash_aud = cash + residual
        reconciliation_basis = "legacy_endpoint_algebra"
    if cash_aud < 0:
        return unavailable("rounding_would_create_borrow")
    # A bounded reported-value residual is assigned to cash and disclosed.
    inventory = {
        "equity_aud": equity,
        "reported_cash_aud": cash,
        "accrued_cash_aud": accrued_total if accrued_present else None,
        "gross_position_value_aud": gpv_value
        if (accrued_present and gpv_value is not None)
        else None,
        "cash_aud": cash_aud,
        "rounding_residual_aud": residual,
        "positions": holdings,
        "fx_evidence": fx_evidence,
        "reconciliation_basis": reconciliation_basis,
    }
    # The detail stays JSON-safe; the typed holdings live on the inventory.
    summary = {key: value for key, value in inventory.items() if key != "positions"}
    return inventory, {
        **detail,
        "status": "AVAILABLE",
        **summary,
        "position_count": len(holdings),
    }


def snapshot_index_weights(snapshot: PortfolioSnapshot) -> tuple[dict | None, dict]:
    inventory, detail = snapshot_inventory(snapshot)
    if inventory is None:
        return None, detail
    equity = inventory["equity_aud"]
    venue_values = {"US": 0.0, "AU": 0.0}
    for item in inventory["positions"]:
        venue_values[item.venue] += item.market_value_aud
    weights = {
        "SPY": venue_values["US"] / equity / 2,
        "QQQ": venue_values["US"] / equity / 2,
        "VAS": venue_values["AU"] / equity / 2,
        "IOZ": venue_values["AU"] / equity / 2,
        CASH: inventory["cash_aud"] / equity,
    }
    return weights, {
        "snapshot_id": detail["snapshot_id"],
        "as_of": detail["as_of"],
        "basis": detail["basis"],
        "status": "AVAILABLE",
        "rounding_residual_aud": inventory["rounding_residual_aud"],
        "fx_evidence": inventory["fx_evidence"],
        "weights": weights,
    }
