"""Entry-funnel stage events — builders and the two real call sites.

The point of these records is that they cannot be faked after the fact, so
most of what is asserted here is what the builders *refuse* to do.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from app.execution.safety_controls import TradingControls
from app.execution.validation import ExecutionValidationResult, ExecutionValidator
from app.observability import entry_funnel as funnel
from app.risk import PortfolioRiskView
from app.schemas.cio import CIODecision, SymbolActionPlan
from app.schemas.common import (
    MarketRegime,
    OrderType,
    PortfolioAction,
    PriceZone,
    SymbolAction,
)

NOW = datetime(2026, 8, 3, 14, 0, tzinfo=UTC)


class FakeLogger:
    """Captures structlog-style calls without configuring logging."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.calls.append((event, fields))


def _ctx(**kw: Any) -> funnel.FunnelContext:
    return funnel.funnel_context(
        workflow_id=kw.pop("workflow_id", "wf-1"),
        run_ref=kw.pop("run_ref", "2026-08-03T14:00:00+00:00"),
        observed_at=kw.pop("observed_at", NOW),
        version=kw.pop("version", funnel.VersionStamp(code_sha="abc1234", config_hash="cfg-hash")),
        **kw,
    )


def _buy_decision() -> CIODecision:
    return CIODecision(
        decision_id=uuid4(),
        timestamp=NOW,
        market_regime=MarketRegime.RISK_ON,
        portfolio_action=PortfolioAction.BUY,
        symbol_actions=[
            SymbolActionPlan(
                symbol="QQQ",
                action=SymbolAction.BUY,
                confidence=70,
                target_position_pct=5,
                order_type=OrderType.LIMIT,
                entry_zone=PriceZone(min=99, max=101),
                stop_loss=95,
                thesis="test",
                invalidation="break 95",
            )
        ],
        cash_target_pct=50,
        risk_approval=True,
        hard_veto_honored=True,
    )


# ---------------------------------------------------------------- stage order


def test_stage_order_is_the_real_execution_order() -> None:
    order = funnel.STAGE_ORDER
    assert order.index(funnel.STAGE_RISK_GATE) < order.index(funnel.STAGE_CIO_PLAN)
    assert order.index(funnel.STAGE_CIO_PLAN) < order.index(funnel.STAGE_VALIDATOR_INPUT)
    assert order.index(funnel.STAGE_VALIDATOR_INPUT) < order.index(funnel.STAGE_VALIDATOR_CANDIDATE)
    assert [funnel.stage_index(s) for s in order] == list(range(len(order)))


def test_unknown_stage_is_an_error_not_a_silent_gap() -> None:
    with pytest.raises(ValueError, match="unknown funnel stage"):
        funnel.stage_index("made_up_stage")
    with pytest.raises(ValueError, match="unknown funnel status"):
        funnel.stage_event(_ctx(), funnel.STAGE_TAPE, "MAYBE", reason="x")


def test_stage_counts_emit_in_declared_order() -> None:
    events = funnel.stage_counts(
        _ctx(),
        {funnel.STAGE_CIO_PLAN: 1, funnel.STAGE_COLLECTION: 9},
        stages=(funnel.STAGE_COLLECTION, funnel.STAGE_QUANT_VIEW, funnel.STAGE_CIO_PLAN),
    )
    assert [e.stage for e in events] == [
        funnel.STAGE_COLLECTION,
        funnel.STAGE_QUANT_VIEW,
        funnel.STAGE_CIO_PLAN,
    ]
    assert [e.order for e in events] == sorted(e.order for e in events)


# ------------------------------------------------- no survivor-as-input fakes


def test_missing_input_stage_is_unobserved_not_inferred() -> None:
    # Only the two downstream stages were measured. The earlier ones must stay
    # blank rather than inherit the survivor count.
    events = funnel.stage_counts(
        _ctx(),
        {funnel.STAGE_QUANT_VIEW: 4, funnel.STAGE_CIO_PLAN: 2},
        stages=(
            funnel.STAGE_COLLECTION,
            funnel.STAGE_HORIZON,
            funnel.STAGE_QUANT_VIEW,
            funnel.STAGE_CIO_PLAN,
        ),
        unobserved_reasons={funnel.STAGE_HORIZON: "no_watchlist_context_supplied"},
    )
    by_stage = {e.stage: e for e in events}
    assert by_stage[funnel.STAGE_COLLECTION].status == funnel.STATUS_UNOBSERVED
    assert by_stage[funnel.STAGE_COLLECTION].count is None
    assert by_stage[funnel.STAGE_COLLECTION].reason == funnel.REASON_NOT_INSTRUMENTED
    assert by_stage[funnel.STAGE_HORIZON].reason == "no_watchlist_context_supplied"
    assert by_stage[funnel.STAGE_HORIZON].count is None
    assert by_stage[funnel.STAGE_QUANT_VIEW].status == funnel.STATUS_INPUT
    assert by_stage[funnel.STAGE_QUANT_VIEW].count == 4


def test_explicit_none_is_unobserved_but_zero_is_measured() -> None:
    events = funnel.stage_counts(
        _ctx(),
        {funnel.STAGE_TAPE: None, funnel.STAGE_QUANT_VIEW: 0},
        stages=(funnel.STAGE_TAPE, funnel.STAGE_QUANT_VIEW),
    )
    assert events[0].status == funnel.STATUS_UNOBSERVED
    assert events[1].status == funnel.STATUS_INPUT
    assert events[1].count == 0


def test_unobserved_stage_cannot_carry_a_count() -> None:
    with pytest.raises(ValueError, match="fabricate"):
        funnel.stage_event(
            _ctx(),
            funnel.STAGE_COLLECTION,
            funnel.STATUS_UNOBSERVED,
            reason="guessed_from_survivors",
            count=3,
        )


# ------------------------------------------------------------------- reasons


def test_every_event_needs_an_explicit_reason() -> None:
    with pytest.raises(ValueError, match="explicit reason"):
        funnel.stage_event(_ctx(), funnel.STAGE_CIO_PLAN, funnel.STATUS_DROP, reason="  ")


def test_symbol_events_record_drop_reason_and_horizon() -> None:
    events = funnel.symbol_events(
        _ctx(),
        funnel.STAGE_CIO_PLAN,
        passed=["qqq"],
        dropped={"TSLA": "absent_from_cio_entry_plan"},
        horizons={"QQQ": "day", "TSLA": "scalp"},
        pass_reason="cio_entry_action",
    )
    assert [(e.symbol, e.status, e.reason, e.horizon) for e in events] == [
        ("QQQ", funnel.STATUS_PASS, "cio_entry_action", "day"),
        ("TSLA", funnel.STATUS_DROP, "absent_from_cio_entry_plan", "scalp"),
    ]


def test_negative_counts_are_rejected() -> None:
    with pytest.raises(ValueError, match="negative"):
        funnel.stage_event(
            _ctx(), funnel.STAGE_TAPE, funnel.STATUS_INPUT, reason="observed", count=-1
        )


# -------------------------------------------------------- version metadata


def test_version_metadata_is_immutable_and_carried_on_every_event() -> None:
    ctx = _ctx()
    event = funnel.stage_event(
        ctx, funnel.STAGE_TAPE, funnel.STATUS_INPUT, reason="observed_population", count=7
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.status = funnel.STATUS_PASS  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.version.code_sha = "rewritten"  # type: ignore[misc]

    payload = event.as_dict()
    payload["code_sha"] = "rewritten"
    payload["count"] = 999
    assert event.as_dict()["code_sha"] == "abc1234"
    assert event.as_dict()["count"] == 7
    assert event.as_dict()["config_hash"] == "cfg-hash"
    assert event.as_dict()["funnel_version"] == funnel.FUNNEL_VERSION
    assert event.as_dict()["workflow_id"] == "wf-1"
    assert event.as_dict()["run_ref"] == "2026-08-03T14:00:00+00:00"
    assert event.as_dict()["observed_at"] == NOW.isoformat()


def test_version_stamp_degrades_to_unknown_without_settings() -> None:
    stamp = funnel.version_stamp(None)
    assert stamp.funnel_version == funnel.FUNNEL_VERSION
    assert stamp.config_hash == funnel.UNKNOWN


def test_naive_observed_at_is_treated_as_utc() -> None:
    ctx = funnel.funnel_context(
        observed_at=datetime(2026, 8, 3, 14, 0), version=funnel.VersionStamp()
    )
    assert ctx.observed_at.tzinfo is not None
    assert ctx.observed_at == NOW


# ------------------------------------------------------------------ emission


def test_emit_routes_symbol_and_stage_events() -> None:
    log = FakeLogger()
    funnel.emit(
        log,
        [
            funnel.stage_event(
                _ctx(), funnel.STAGE_TAPE, funnel.STATUS_INPUT, reason="observed", count=3
            ),
            funnel.stage_event(
                _ctx(),
                funnel.STAGE_CIO_PLAN,
                funnel.STATUS_PASS,
                reason="cio_entry_action",
                symbol="QQQ",
            ),
        ],
    )
    assert [name for name, _ in log.calls] == [funnel.STAGE_EVENT, funnel.SYMBOL_EVENT]


def test_emit_never_raises_through_a_broken_logger() -> None:
    class Broken:
        def info(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("log sink down")

    events = [
        funnel.stage_event(_ctx(), funnel.STAGE_TAPE, funnel.STATUS_INPUT, reason="x", count=1)
    ]
    assert funnel.emit(Broken(), events) == events


# ------------------------------------------------------- real validator hooks


def _validate(decision: CIODecision, controls: TradingControls) -> ExecutionValidationResult:
    return ExecutionValidator(controls=controls).validate(
        decision,
        portfolio=PortfolioRiskView(equity=25_000, cash=25_000, cash_pct=100, gross_exposure_pct=0),
        latest_prices={"QQQ": 100},
        data_quality_score=0.95,
        workflow_id="wf-99",
        horizon_by_symbol={"QQQ": "day"},
    )


def test_validator_logs_candidate_pass_and_preserves_return_type(monkeypatch) -> None:
    from app.execution import validation

    log = FakeLogger()
    monkeypatch.setattr(validation, "logger", log)

    decision = _buy_decision()
    result = _validate(decision, TradingControls())

    assert isinstance(result, ExecutionValidationResult)
    assert result.approved is True
    assert len(result.intents) == 1

    fields = [f for _, f in log.calls]
    stages = [f["stage"] for f in fields]
    assert funnel.STAGE_VALIDATOR_INPUT in stages
    assert stages == sorted(stages, key=funnel.stage_index)
    assert [f["stage_order"] for f in fields] == sorted(f["stage_order"] for f in fields)

    passed = [
        f
        for f in fields
        if f["stage"] == funnel.STAGE_VALIDATOR_CANDIDATE
        and f["status"] == funnel.STATUS_PASS
        and f["symbol"] == "QQQ"
    ]
    assert passed, fields
    assert passed[0]["horizon"] == "day"
    assert passed[0]["workflow_id"] == "wf-99"
    assert passed[0]["run_ref"] == str(decision.decision_id)
    assert passed[0]["funnel_version"] == funnel.FUNNEL_VERSION
    assert passed[0]["code_sha"]
    assert passed[0]["config_hash"]


def test_validator_logs_drop_reason_when_controls_block(monkeypatch) -> None:
    from app.execution import validation

    log = FakeLogger()
    monkeypatch.setattr(validation, "logger", log)

    controls = TradingControls()
    controls.pause("maintenance")
    result = _validate(_buy_decision(), controls)

    assert result.approved is False
    drops = [
        f
        for _, f in log.calls
        if f["stage"] == funnel.STAGE_VALIDATOR_INPUT and f["status"] == funnel.STATUS_DROP
    ]
    assert len(drops) == 1
    assert drops[0]["reason"].startswith("trading_controls:")
    assert drops[0]["count"] == 1
    # Blocked before any plan was examined: no candidate stage may be invented.
    assert all(f["stage"] != funnel.STAGE_VALIDATOR_CANDIDATE for _, f in log.calls)


def test_validator_logs_rejection_reason_per_symbol(monkeypatch) -> None:
    from app.execution import validation

    log = FakeLogger()
    monkeypatch.setattr(validation, "logger", log)

    decision = _buy_decision()
    result = ExecutionValidator(controls=TradingControls()).validate(
        decision,
        portfolio=PortfolioRiskView(equity=25_000, cash=25_000, cash_pct=100, gross_exposure_pct=0),
        latest_prices={"QQQ": 100},
        data_quality_score=0.95,
        entry_universe=set(),  # QQQ is not in the book
    )
    assert result.approved is False
    drops = [
        f
        for _, f in log.calls
        if f["stage"] == funnel.STAGE_VALIDATOR_CANDIDATE
        and f["status"] == funnel.STATUS_DROP
        and f["symbol"] == "QQQ"
    ]
    assert drops and drops[0]["reason"] == "QQQ:not_in_allowlist"
