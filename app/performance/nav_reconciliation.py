"""NAV-change reconciliation that makes missing evidence explicit."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Literal

ComponentName = Literal[
    "security_pnl",
    "cash_fx",
    "position_fx",
    "interest",
    "dividend",
    "commission",
    "external_flow",
    "other_adjustment",
]

COMPONENTS: tuple[ComponentName, ...] = (
    "security_pnl",
    "cash_fx",
    "position_fx",
    "interest",
    "dividend",
    "commission",
    "external_flow",
    "other_adjustment",
)


@dataclass(frozen=True, slots=True)
class ObservedComponent:
    """One component already converted to the reporting currency.

    A component with ``amount=None`` is not treated as zero. Callers must
    supply a known conversion before a foreign-currency observation can enter
    this model.
    """

    name: ComponentName
    amount: float | None
    currency: str
    evidence: str | None = None


def reconcile_nav_change(
    *,
    opening_nav: float,
    closing_nav: float,
    reporting_currency: str,
    components: list[ObservedComponent],
) -> dict[str, object]:
    """Reconcile a base-currency NAV movement without inventing missing data."""
    currency = reporting_currency.upper()
    if not currency or not all(isfinite(value) for value in (opening_nav, closing_nav)):
        raise ValueError("invalid_nav_or_reporting_currency")
    known: dict[ComponentName, ObservedComponent] = {}
    for component in components:
        if component.name not in COMPONENTS or component.name in known:
            raise ValueError(f"invalid_or_duplicate_component:{component.name}")
        if component.amount is not None and not isfinite(component.amount):
            raise ValueError(f"nonfinite_component:{component.name}")
        if component.currency.upper() != currency:
            raise ValueError(
                f"component_currency_mismatch:{component.name}:{component.currency}->{currency}"
            )
        known[component.name] = component

    component_rows: dict[str, dict[str, object]] = {}
    observed_total = 0.0
    missing: list[str] = []
    for name in COMPONENTS:
        observed = known.get(name)
        amount = None if observed is None else observed.amount
        if amount is None:
            missing.append(name)
            component_rows[name] = {
                "amount": None,
                "currency": currency,
                "status": "MISSING",
                "evidence": None if observed is None else observed.evidence,
            }
            continue
        assert observed is not None
        observed_total += amount
        component_rows[name] = {
            "amount": amount,
            "currency": currency,
            "status": "OBSERVED",
            "evidence": observed.evidence,
        }

    nav_change = closing_nav - opening_nav
    residual = nav_change - observed_total
    return {
        "currency": currency,
        "opening_nav": opening_nav,
        "closing_nav": closing_nav,
        "nav_change": nav_change,
        "components": component_rows,
        "observed_component_total": observed_total,
        "unattributed_residual": residual,
        "missing_components": missing,
        "status": "COMPLETE" if not missing and abs(residual) < 0.005 else "INCOMPLETE",
    }
