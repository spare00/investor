"""NAV reconciliation keeps unknown values unknown rather than zero."""

import pytest

from app.performance.nav_reconciliation import ObservedComponent, reconcile_nav_change


def test_reconciliation_leaves_missing_components_and_residual_visible() -> None:
    result = reconcile_nav_change(
        opening_nav=1_000.0,
        closing_nav=1_025.0,
        reporting_currency="AUD",
        components=[
            ObservedComponent("security_pnl", 10.0, "AUD", evidence="fifo"),
            ObservedComponent("commission", -2.0, "AUD", evidence="broker_fee"),
        ],
    )
    assert result["nav_change"] == 25.0
    assert result["observed_component_total"] == 8.0
    assert result["unattributed_residual"] == 17.0
    assert result["components"]["cash_fx"]["amount"] is None
    assert "cash_fx" in result["missing_components"]
    assert result["status"] == "INCOMPLETE"


def test_reconciliation_rejects_unconverted_foreign_component() -> None:
    with pytest.raises(ValueError, match="component_currency_mismatch:cash_fx:USD->AUD"):
        reconcile_nav_change(
            opening_nav=1_000.0,
            closing_nav=1_000.0,
            reporting_currency="AUD",
            components=[ObservedComponent("cash_fx", 3.0, "USD")],
        )
