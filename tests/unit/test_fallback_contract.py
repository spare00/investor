"""Backlog 14: an empty LLM reply must never look like a successful analysis.

Three properties are pinned here:

* Cloud fails closed. An empty ``{}`` raises ``AgentExecutionError`` and the
  Python rules brain is never consulted — cloud must not trade on local rules.
* The local neutral heuristic is reproducible: ``_probability`` starts at an
  exact 0.50 base and labels itself a rule, so a 0.50 in a report can be told
  apart from a model judgment.
* Local degrades to the deterministic fallback, and the trace says so
  (``model_name == "fallback-rules"``) instead of carrying a sanitized default
  object stamped with the model's name.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.agents.base import AgentExecutionError
from app.agents.devils_advocate import DevilsAdvocateAgent
from app.agents.llm_sanitize import sanitize_for_model
from app.agents.quant_strategist import _probability
from app.core.config import Settings
from app.schemas.common import MomentumState, TrendState
from app.schemas.devils_advocate import DevilsAdvocateInput, DevilsAdvocateOutput
from app.services.llm import StubLLMClient

NOW = datetime(2026, 8, 3, 12, 0, tzinfo=UTC)


def _cloud() -> Settings:
    return Settings(
        llm_runtime="cloud",
        llm_base_url="https://api.openai.com/v1",
        enable_broker_orders=False,
        enable_automated_execution=False,
    )


def _local() -> Settings:
    return Settings(
        llm_runtime="local",
        llm_api_key=None,
        enable_broker_orders=False,
        enable_automated_execution=False,
    )


def _devil_input() -> DevilsAdvocateInput:
    return DevilsAdvocateInput(as_of=NOW)


def test_broker_flags_stay_off_in_both_runtimes() -> None:
    for settings in (_cloud(), _local()):
        assert settings.enable_broker_orders is False
        assert settings.enable_automated_execution is False
        assert settings.is_live_trading_allowed() is False


def test_sanitizer_alone_would_turn_empty_json_into_a_valid_output() -> None:
    """Why the guard lives before sanitize_for_model: {} otherwise validates."""
    sanitized = sanitize_for_model({}, DevilsAdvocateOutput)
    # No exception → the schema defaults are enough to fake a committee answer.
    DevilsAdvocateOutput.model_validate(sanitized)


@pytest.mark.asyncio
async def test_cloud_empty_json_fails_closed_without_rules_fallback() -> None:
    agent = DevilsAdvocateAgent(llm=StubLLMClient({}), settings=_cloud())
    fallback_calls: list[str] = []
    original = agent.fallback_output

    def _record(payload: DevilsAdvocateInput, *, reason: str) -> DevilsAdvocateOutput:
        fallback_calls.append(reason)
        return original(payload, reason=reason)

    agent.fallback_output = _record  # type: ignore[method-assign]

    with pytest.raises(AgentExecutionError) as excinfo:
        await agent.run(_devil_input())

    assert "empty JSON object" in str(excinfo.value)
    assert fallback_calls == []


@pytest.mark.asyncio
async def test_cloud_empty_json_is_rejected_before_sanitizing() -> None:
    """The reply is refused at parse time, not after defaults were filled in."""
    stub = StubLLMClient({})
    agent = DevilsAdvocateAgent(llm=stub, settings=_cloud())
    with pytest.raises(AgentExecutionError) as excinfo:
        await agent.run(_devil_input())
    cause = excinfo.value.__cause__
    assert isinstance(cause, ValueError)
    assert not isinstance(cause, ValidationError)
    assert str(cause) == "LLM returned an empty JSON object"
    # Cloud still spends its configured repair round before giving up.
    assert len(stub.calls) == 2


def test_local_neutral_probability_is_exactly_half_and_labelled_a_rule() -> None:
    score, basis = _probability(TrendState.SIDEWAYS, MomentumState.STEADY)
    assert score == 0.50
    assert basis == "rule: base=0.50"


@pytest.mark.asyncio
async def test_local_empty_json_reaches_the_deterministic_fallback() -> None:
    agent = DevilsAdvocateAgent(llm=StubLLMClient({}), settings=_local())
    out = await agent.run(_devil_input())
    assert isinstance(out, DevilsAdvocateOutput)
    # Source trace names the rules brain, not a sanitized "model answered" shape.
    assert out.trace.model_name == "fallback-rules"
    assert out.strongest_reason_thesis_is_wrong != "Unspecified challenge"
    assert out.opposing_market_scenario != "Unspecified opposing scenario"
