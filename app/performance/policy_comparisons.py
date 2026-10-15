"""Three declared comparison portfolios; no orders or allocation policy changes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from math import isclose, isfinite, prod

POLICY_VERSION = "comparison_policy_v1"
CASH = "AUD_CASH"
# Equal US/AU equity mix, with equal index weights inside each venue.
POLICY_WEIGHTS = {"SPY": 0.20, "QQQ": 0.20, "VAS": 0.20, "IOZ": 0.20, CASH: 0.20}


def _valid_weights(weights: Mapping[str, float], symbols: set[str]) -> bool:
    return (
        set(weights) <= symbols
        and all(isfinite(value) and value >= 0 for value in weights.values())
        and isclose(sum(weights.values()), 1.0, abs_tol=1e-8)
    )


def three_comparisons(
    session_dates: Sequence[str],
    levels: Mapping[str, Mapping[str, float]],
    *,
    actual_weights: Mapping[str, Mapping[str, float]] | None = None,
) -> dict:
    """Chain comparison-endpoint rebalanced portfolios over identical intervals.

    Input levels must already be verified AUD total-return wealth indexes.
    Cash interest comes from AUD_CASH; no risk-free-rate default is invented.
    Diagnostic weights are dated at each OPENING endpoint, never the closing
    endpoint of the return being predicted. All three portfolios require the
    same exact endpoint levels and never fill a missing value.
    """
    symbols = set(POLICY_WEIGHTS)
    metadata = {
        "policy_version": POLICY_VERSION,
        "currency": "AUD",
        "policy_weights": dict(POLICY_WEIGHTS),
        "us_share_of_equities": 0.5,
        "au_share_of_equities": 0.5,
        "cash_interest_source": CASH,
        "rebalancing": "at_each_completed_comparison_endpoint_for_next_interval",
        "rebalance_cost_assumption": "zero_cost_model; evaluate_cost_sensitivity_before_adoption",
        "diagnostic_rule": "opening_endpoint_actual_venue_weights; US split SPY/QQQ equally, AU split VAS/IOZ equally",
        "fill_policy": "none",
        "session_dates": list(session_dates),
        "is_execution_policy": False,
    }

    def unavailable(reason):
        return {"status": "UNAVAILABLE", "reason": reason, "return": None}

    result = {
        **metadata,
        "cash_alternative": unavailable("insufficient_endpoints"),
        "policy_80_20": unavailable("insufficient_endpoints"),
        "actual_weight_diagnostic": unavailable("actual_weights_missing"),
    }
    if len(session_dates) < 2:
        return result
    if list(session_dates) != sorted(set(session_dates)):
        raise ValueError("comparison_session_dates_must_be_unique_and_increasing")
    missing = [
        f"{symbol}:{day}"
        for symbol in sorted(symbols)
        for day in session_dates
        if day not in levels.get(symbol, {})
        or not isfinite(levels[symbol][day])
        or levels[symbol][day] <= 0
    ]
    if missing:
        result.update(
            cash_alternative=unavailable("required_common_levels_missing"),
            policy_80_20=unavailable("required_common_levels_missing"),
            actual_weight_diagnostic=unavailable("required_common_levels_missing"),
            missing_levels=missing,
        )
        # A cash-only comparator can stand alone on the same account endpoints.
        if not any(item.startswith(f"{CASH}:") for item in missing):
            cash_returns = [
                levels[CASH][end] / levels[CASH][start] - 1
                for start, end in zip(session_dates[:-1], session_dates[1:], strict=True)
            ]
            result["cash_alternative"] = {
                "status": "AVAILABLE",
                "return": prod(1 + r for r in cash_returns) - 1,
                "interval_returns": cash_returns,
            }
        return result
    cash_returns, policy_returns, diagnostic_returns = [], [], []
    diagnostic_reason = None
    for start, end in zip(session_dates[:-1], session_dates[1:], strict=True):
        returns = {symbol: levels[symbol][end] / levels[symbol][start] - 1 for symbol in symbols}
        cash_returns.append(returns[CASH])
        policy_returns.append(
            sum(weight * returns[symbol] for symbol, weight in POLICY_WEIGHTS.items())
        )
        weights = (actual_weights or {}).get(start)
        if weights is None:
            diagnostic_reason = "opening_endpoint_actual_weights_missing"
        elif not _valid_weights(weights, symbols):
            diagnostic_reason = "invalid_or_leveraged_diagnostic_weights"
        else:
            diagnostic_returns.append(
                sum(weight * returns[symbol] for symbol, weight in weights.items())
            )

    def available(returns):
        return {
            "status": "AVAILABLE",
            "return": prod(1 + value for value in returns) - 1,
            "interval_returns": returns,
            "observation_count": len(returns),
        }

    result["cash_alternative"] = available(cash_returns)
    result["policy_80_20"] = available(policy_returns)
    result["actual_weight_diagnostic"] = (
        unavailable(diagnostic_reason) if diagnostic_reason else available(diagnostic_returns)
    )
    return result
