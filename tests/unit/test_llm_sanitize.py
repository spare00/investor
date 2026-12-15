"""Tests for LLM payload sanitization."""

from __future__ import annotations

import json

import pytest

from app.agents.llm_sanitize import coerce_enum_value, salvage_truncated_json, sanitize_llm_payload
from app.schemas.common import NewsCategory, Sentiment, TrendState, VolatilityState
from app.schemas.market_intelligence import MarketIntelligenceOutput
from app.schemas.quant_strategist import QuantStrategistOutput


def test_coerce_sentiment_case_and_synonym() -> None:
    assert coerce_enum_value(Sentiment, "Neutral") is Sentiment.NEUTRAL
    assert coerce_enum_value(Sentiment, "bullish") is Sentiment.POSITIVE


def test_salvage_clean_json_passes_through() -> None:
    assert salvage_truncated_json('{"a": 1}') == {"a": 1}


def test_salvage_recovers_complete_members_from_mid_string_cut() -> None:
    text = (
        '{"events": [{"headline": "one"}, {"headline": "two"}, '
        '{"headline": "three", "facts": ["partial'
    )
    out = salvage_truncated_json(text)
    # The two whole events survive; the third keeps its completed values and
    # drops the string the model was still writing.
    assert out == {
        "events": [
            {"headline": "one"},
            {"headline": "two"},
            {"headline": "three"},
        ]
    }


def test_salvage_keeps_partial_object_with_complete_values() -> None:
    # Cut after a closed value string inside the third event: the two whole
    # events survive plus the third's completed fields (required event fields
    # are defaulted later by the sanitizer).
    text = '{"events": [{"h": 1}, {"h": 2}, {"h": 3, "facts": ["done"], "x": "trunc'
    out = salvage_truncated_json(text)
    assert out["events"][0] == {"h": 1}
    assert out["events"][1] == {"h": 2}
    assert out["events"][2] == {"h": 3, "facts": ["done"]}


def test_salvage_closes_open_arrays_and_objects() -> None:
    text = '{"themes": ["a", "b", "c'
    out = salvage_truncated_json(text)
    assert out == {"themes": ["a", "b"]}


def test_salvage_raises_when_nothing_completes() -> None:
    with pytest.raises(json.JSONDecodeError):
        salvage_truncated_json('{"trunc')
    with pytest.raises(json.JSONDecodeError):
        salvage_truncated_json("not json at all")


def test_coerce_news_category_free_text() -> None:
    assert coerce_enum_value(NewsCategory, "Monetary Policy") is NewsCategory.FED
    assert coerce_enum_value(NewsCategory, "Something Weird") is NewsCategory.OTHER


def test_sanitize_market_intelligence_payload() -> None:
    data = sanitize_llm_payload(
        {
            "market_events": [
                {
                    "headline": "Fed holds",
                    "source": "Reuters",
                    "published_at": "2026-08-03T12:00:00Z",
                    "category": "Monetary Policy",
                    "sentiment": "Neutral",
                    "importance": 4,
                }
            ],
            "top_market_themes": ["rates"],
            "data_quality_score": 4,
        }
    )
    out = MarketIntelligenceOutput.model_validate(data)
    assert out.market_events[0].category is NewsCategory.FED
    assert out.market_events[0].sentiment is Sentiment.NEUTRAL
    assert out.data_quality_score == 1.0


def test_sanitize_agent_shape_coercions() -> None:
    from app.schemas.devils_advocate import DevilsAdvocateOutput
    from app.schemas.macro_strategist import MacroStrategistOutput
    from app.schemas.risk_manager import RiskManagerOutput

    mi = MarketIntelligenceOutput.model_validate(
        sanitize_llm_payload(
            {
                "market_events": [],
                "top_market_themes": ["ai"],
                "missing_information": ["quotes"],
            }
        )
    )
    assert mi.data_quality_score == 0.3

    macro = MacroStrategistOutput.model_validate(
        sanitize_llm_payload(
            {
                "market_regime": "RISK_ON",
                "confidence": 0.6,
                "sector_impacts": {"technology": "Potential upside from AI"},
                "data_quality_score": 0.8,
            }
        )
    )
    assert macro.expected_sector_impact[0].sector == "technology"

    quant = QuantStrategistOutput.model_validate(
        sanitize_llm_payload(
            {
                "market_trend_state": "up",
                "market_momentum_state": "steady",
                "market_volatility_state": "normal",
                "market_breadth_state": "healthy",
                "market_liquidity_state": "normal",
                "data_quality_score": 0.7,
                "symbol_views": [
                    {
                        "symbol": "QQQ",
                        "trend_state": "up",
                        "momentum_state": "steady",
                        "volatility_state": "normal",
                        "liquidity_state": "normal",
                        "probability_estimate": 0.55,
                        "probability_basis": "test",
                        "scenarios": [
                            {
                                "name": "upside",
                                "description": "rally",
                                "probability": 0.6,
                            },
                            {
                                "name": "downside",
                                "description": "selloff",
                                "probability": 0.4,
                            },
                        ],
                    }
                ],
            }
        )
    )
    assert quant.symbol_views[0].upside_scenario is not None
    assert quant.symbol_views[0].downside_scenario is not None

    risk = RiskManagerOutput.model_validate(
        sanitize_llm_payload(
            {
                "overall_verdict": "approved",
                "data_quality_score": 0.9,
                "hard_vetoes": [],
            }
        )
    )
    assert risk.cash_pct == 50.0

    devil = DevilsAdvocateOutput.model_validate(
        sanitize_llm_payload(
            {
                "strongest_reason_thesis_is_wrong": "priced in",
                "opposing_market_scenario": "fade",
                "challenge_score": 0.8,
                "recommendation": "WAIT",
            }
        )
    )
    assert devil.prefer_no_trade is True


def test_sanitize_quant_synonyms_and_aliases() -> None:
    data = sanitize_llm_payload(
        {
            "market_trend_state": "bullish",
            "market_momentum_state": "neutral",
            "market_volatility_state": "moderate",
            "market_breadth_state": "healthy",
            "market_liquidity_state": "adequate",
            "data_quality_score": 0.8,
            "symbol_views": [
                {
                    "symbol": "QQQ",
                    "trend": "up",
                    "momentum_state": "steady",
                    "volatility_state": "normal",
                    "liquidity_state": "normal",
                    "probability_estimate": 0.55,
                    "probability_basis": "test",
                    "entry_zone": 100,
                }
            ],
        }
    )
    out = QuantStrategistOutput.model_validate(data)
    assert out.market_trend_state is TrendState.UP
    assert out.market_volatility_state is VolatilityState.NORMAL
    assert out.symbol_views[0].trend_state is TrendState.UP
    assert out.symbol_views[0].entry_zone is not None


def test_sanitize_live_schema_fallbacks_v2() -> None:
    """Coerce shapes seen in live RTH logs (MI as_of, Quant extras, Devil aliases, CIO risk dict)."""
    from app.schemas.cio import CIODecision
    from app.schemas.devils_advocate import DevilsAdvocateOutput

    mi = MarketIntelligenceOutput.model_validate(
        sanitize_llm_payload(
            {
                "as_of": "2026-08-06T14:10:00Z",
                "events": [],
                "top_market_themes": ["ai"],
            }
        )
    )
    assert mi.timestamp is not None
    assert mi.data_quality_score == 0.5

    quant = QuantStrategistOutput.model_validate(
        sanitize_llm_payload(
            {
                "market_trend_state": "up",
                "market_momentum_state": "steady",
                "market_volatility_state": "normal",
                "market_breadth_state": "healthy",
                "market_liquidity_state": "normal",
                "overall_verdict": "approved",
                "cash_pct": 40,
                "devil": {"prefer_no_trade": True},
                "symbol_views": [
                    {
                        "symbol": "QQQ",
                        "trend_state": "up",
                        "momentum_state": "steady",
                        "volatility_state": "normal",
                        "liquidity_state": "normal",
                        "confidence": 62,
                        "probability_basis": "llm",
                    }
                ],
            }
        )
    )
    assert quant.data_quality_score == 0.6
    assert quant.symbol_views[0].probability_estimate == 0.62

    devil = DevilsAdvocateOutput.model_validate(
        sanitize_llm_payload(
            {
                "strongest_reason_thesis_is_wrong": "priced in",
                "realistic_opposing_catalyst": "fade into close",
                "no_trade_better": True,
                "challenge_score": 0.7,
                "overall_verdict": "WAIT",
                "cash_pct": 50,
            }
        )
    )
    assert devil.prefer_no_trade is True
    assert "fade" in devil.opposing_market_scenario.lower()

    cio = CIODecision.model_validate(
        sanitize_llm_payload(
            {
                "portfolio_action": "HOLD",
                "cash_target_pct": 100,
                "symbol_actions": [],
                "risk_approval": {"overall_verdict": "approved"},
                "data_quality_score": 0.9,
                "market_regime": "RISK_ON",
            }
        )
    )
    assert cio.risk_approval is True


def test_sanitize_live_log_failures_v3() -> None:
    """Reproduce Aug-6 RTH validation failures that caused fallback despite OpenAI 200 OK."""
    from app.agents.llm_sanitize import sanitize_for_model
    from app.schemas.cio import CIODecision
    from app.schemas.devils_advocate import DevilsAdvocateOutput

    mi = MarketIntelligenceOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-06T14:50:00Z",
                "top_market_themes": ["rates"],
                "data_quality_score": 0.8,
                "market_events": [
                    {
                        "headline": "Fed patience",
                        "source": "Reuters",
                        "published_at": "2026-08-06T14:00:00Z",
                        "category": "fed",
                        "sentiment": "neutral",
                        "importance": 80,
                        "verified_facts": ["Fed officials signal patience"],
                        "interpretations": [],
                        "affected_symbols": ["SPY", "QQQ"],
                        "directional_bias": "neutral",
                        "themes": ["Monetary Policy"],
                        "conflicts": [],
                        "missing_information": [],
                        "data_quality_score": 1.0,
                    }
                ],
            },
            MarketIntelligenceOutput,
        )
    )
    assert mi.market_events[0].importance == 4
    assert mi.market_events[0].symbols == ["SPY", "QQQ"]
    assert mi.market_events[0].facts == ["Fed officials signal patience"]

    quant = QuantStrategistOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-06T14:50:00Z",
                "market_trend_state": "up",
                "market_momentum_state": "steady",
                "market_volatility_state": "normal",
                "market_breadth_state": "healthy",
                "market_liquidity_state": "normal",
                "data_quality_score": 0.7,
                "symbol_views": [
                    {
                        "symbol": "AAPL",
                        "trend_state": "up",
                        "momentum_state": "steady",
                        "volatility_state": "normal",
                        "liquidity_state": "normal",
                        "probability_estimate": 0.55,
                        "probability_basis": "llm",
                        "scenarios": {
                            "upside_scenario": {
                                "name": "up",
                                "description": "rally",
                                "probability": 0.6,
                            },
                            "downside_scenario": {
                                "name": "down",
                                "description": "fade",
                                "probability": 0.4,
                            },
                        },
                    }
                ],
            },
            QuantStrategistOutput,
        )
    )
    assert quant.symbol_views[0].upside_scenario is not None
    assert quant.symbol_views[0].downside_scenario is not None

    devil = DevilsAdvocateOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-06T14:50:00Z",
                "strongest_reason_thesis_is_wrong": "thin data",
                "opposing_market_scenario": "fade",
                "information_already_in_price": False,
                "information_already_in_price_rationale": "n/a",
                "prefer_no_trade": False,
                "prefer_no_trade_rationale": "ok",
                "challenge_score": 0.4,
                "can_we_wait_for_better_price_confirmation": True,
                "are_multiple_agents_over_reliant_on_the_same_thin_data": False,
            },
            DevilsAdvocateOutput,
        )
    )
    assert devil.prefer_no_trade is False

    cio = CIODecision.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-06T14:50:00Z",
                "portfolio_action": "HOLD",
                "cash_target_pct": 100,
                "symbol_actions": [],
                "risk_approval": True,
                "data_quality_score": 0.5,
                "macro": {"market_regime": "NEUTRAL"},
                "risk": {"overall_verdict": "approved", "cash_pct": 100, "gross_exposure_pct": 0},
            },
            CIODecision,
        )
    )
    assert cio.market_regime.value == "NEUTRAL"
    assert cio.portfolio_action.value == "HOLD"


def test_sanitize_mi_null_lists_and_headline_from_facts() -> None:
    from app.agents.llm_sanitize import sanitize_for_model

    mi = MarketIntelligenceOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-06T15:09:00Z",
                "top_market_themes": ["rates"],
                "data_quality_score": 0.8,
                "market_events": [
                    {
                        "source": "Reuters",
                        "published_at": "2026-08-06T14:00:00Z",
                        "category": "fed",
                        "sentiment": "neutral",
                        "importance": 4,
                        "facts": ["Fed officials signal patience on rate cuts."],
                    }
                ],
                "missing_information": None,
                "conflicts": None,
            },
            MarketIntelligenceOutput,
        )
    )
    assert mi.missing_information == []
    assert mi.conflicts == []
    assert mi.market_events[0].headline.startswith("Fed officials")


def test_sanitize_quant_defaults_missing_states() -> None:
    from app.agents.llm_sanitize import sanitize_for_model

    quant = QuantStrategistOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-06T15:09:00Z",
                "market_trend_state": "up",
                "market_momentum_state": "steady",
                "market_volatility_state": "normal",
                "market_breadth_state": "mixed",
                "market_liquidity_state": "normal",
                "symbol_views": [
                    {
                        "symbol": "AAPL",
                        "entry_zone": {"min": 1.0, "max": 2.0},
                        "probability_estimate": 0.5,
                        "probability_basis": "llm",
                        "notes": [],
                    }
                ],
            },
            QuantStrategistOutput,
        )
    )
    assert quant.data_quality_score == 0.6
    assert quant.symbol_views[0].trend_state.value == "up"


def test_sanitize_local_14b_list_and_missing_regime_types() -> None:
    """Aug-18 local 14B: content was fine, field types were not.

    MI facts arrived as a string; Macro factors as {factor:…} objects;
    CIO omitted market_regime while echoing allowlist.
    """
    from app.agents.llm_sanitize import sanitize_for_model
    from app.schemas.cio import CIODecision
    from app.schemas.macro_strategist import MacroStrategistOutput

    mi = MarketIntelligenceOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-18T15:31:00Z",
                "top_market_themes": "rates, megacap tech",
                "data_quality_score": 0.7,
                "market_events": [
                    {
                        "headline": "Fed officials indicate a data-dependent approach",
                        "source": "Reuters",
                        "published_at": "2026-08-18T14:00:00Z",
                        "category": "fed",
                        "sentiment": "neutral",
                        "importance": 4,
                        "facts": "Fed officials indicate a data-dependent approach to rate cuts.",
                    },
                    {
                        "headline": "Large-cap technology stocks driving premarket gains",
                        "source": "WSJ",
                        "published_at": "2026-08-18T14:05:00Z",
                        "category": "corporate",
                        "sentiment": "positive",
                        "importance": 3,
                        "facts": "Large-cap technology stocks driving premarket gains.",
                    },
                ],
            },
            MarketIntelligenceOutput,
        )
    )
    assert mi.market_events[0].facts == [
        "Fed officials indicate a data-dependent approach to rate cuts."
    ]
    assert mi.top_market_themes == ["rates, megacap tech"]

    macro = MacroStrategistOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-18T15:31:00Z",
                "market_regime": "RISK_ON",
                "confidence": 0.7,
                "data_quality_score": 0.8,
                "bullish_factors": [
                    {"factor": "Fed officials supporting risk assets."},
                    {"factor": "Megacap tech is investor confidence."},
                ],
                "bearish_factors": [
                    {"factor": "CPI above target and economic growth."},
                ],
                "invalidation_conditions": [
                    {"condition": "Fed signals pressure risk assets."},
                ],
            },
            MacroStrategistOutput,
        )
    )
    assert macro.bullish_factors[0] == "Fed officials supporting risk assets."
    assert macro.bearish_factors[0].startswith("CPI above")
    assert macro.invalidation_conditions[0].startswith("Fed signals")

    cio = CIODecision.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-18T15:32:00Z",
                "portfolio_action": "HOLD",
                "cash_target_pct": 70,
                "symbol_actions": [],
                "risk_approval": True,
                "allowlist": ["QQQ", "IWM", "DIA"],
                "watchlist": ["SPY"],
            },
            CIODecision,
        )
    )
    assert cio.market_regime.value == "NEUTRAL"
    assert cio.portfolio_action.value == "HOLD"
    assert any("market_regime omitted" in c for c in cio.risk_conditions)


def test_sanitize_cio_promotes_hold_when_symbol_exits() -> None:
    from app.agents.llm_sanitize import sanitize_for_model
    from app.schemas.cio import CIODecision

    cio = CIODecision.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-08-19T02:00:00Z",
                "portfolio_action": "HOLD",
                "cash_target_pct": 70,
                "risk_approval": True,
                "symbol_actions": [
                    {
                        "symbol": "VAS",
                        "action": "PARTIAL_SELL",
                        "confidence": 70,
                        "target_position_pct": 2,
                        "thesis": "Day trade trend exhaustion",
                        "invalidation": "n/a",
                    }
                ],
            },
            CIODecision,
        )
    )
    assert cio.portfolio_action.value == "REDUCE"
    assert cio.symbol_actions[0].action.value == "PARTIAL_SELL"


def test_kitchen_sink_mi_keeps_data_quality_score() -> None:
    """gpt-5.4-nano emits CIO fields next to events; the score must survive prune."""
    from app.agents.llm_sanitize import sanitize_for_model

    mi = MarketIntelligenceOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-10-06T14:48:39+00:00",
                "data_quality_score": 0.1,
                "challenge_score": 0.6,
                "market_regime": "INSUFFICIENT_DATA",
                "overall_verdict": "rejected",
                "portfolio_action": "NO_TRADE",
                "cash_target_pct": 100,
                "events": [],
                "symbol_actions": [],
                "trend_state": "sideways",
            },
            MarketIntelligenceOutput,
        )
    )
    assert mi.data_quality_score == 0.1
    assert mi.market_events == []


def test_kitchen_sink_macro_and_quant_keep_scores() -> None:
    from app.agents.llm_sanitize import sanitize_for_model
    from app.schemas.macro_strategist import MacroStrategistOutput
    from app.schemas.quant_strategist import QuantStrategistOutput

    shared = {
        "timestamp": "2026-10-06T14:55:00+00:00",
        "portfolio_action": "NO_TRADE",
        "symbol_actions": [],
        "cash_target_pct": 100,
        "overall_verdict": "rejected",
    }
    macro = MacroStrategistOutput.model_validate(
        sanitize_for_model(
            {
                **shared,
                "market_regime": "NEUTRAL",
                "data_quality_score": 0.2,
            },
            MacroStrategistOutput,
        )
    )
    assert macro.data_quality_score == 0.2
    assert macro.confidence == 0.5

    quant = QuantStrategistOutput.model_validate(
        sanitize_for_model(
            {
                **shared,
                "market_trend_state": "sideways",
                "market_momentum_state": "steady",
                "market_volatility_state": "normal",
                "market_breadth_state": "mixed",
                "market_liquidity_state": "normal",
                "data_quality_score": 0.7,
            },
            QuantStrategistOutput,
        )
    )
    assert quant.data_quality_score == 0.7


def test_kitchen_sink_devil_fills_omitted_required_fields() -> None:
    from app.agents.llm_sanitize import sanitize_for_model
    from app.schemas.devils_advocate import DevilsAdvocateOutput

    devil = DevilsAdvocateOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-10-06T15:00:00+00:00",
                "portfolio_action": "NO_TRADE",
                "symbol_actions": [],
                "cash_target_pct": 100,
                "market_regime": "NEUTRAL",
            },
            DevilsAdvocateOutput,
        )
    )
    assert devil.prefer_no_trade is False
    assert devil.strongest_reason_thesis_is_wrong
    assert devil.challenge_score == 0.5


def test_nested_portfolio_action_becomes_an_enum() -> None:
    from app.agents.llm_sanitize import sanitize_for_model
    from app.schemas.cio import CIODecision
    from app.schemas.risk_manager import RiskManagerOutput

    cio = CIODecision.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-10-06T15:11:00+00:00",
                "portfolio_action": {"action": "HOLD", "cash_target_pct": 99.9},
                "symbol_actions": [],
                "market_regime": "NEUTRAL",
            },
            CIODecision,
        )
    )
    assert cio.portfolio_action.value == "HOLD"
    assert cio.cash_target_pct == 99.9

    risk = RiskManagerOutput.model_validate(
        sanitize_for_model(
            {
                "timestamp": "2026-10-06T15:11:00+00:00",
                "portfolio_action": "NO_TRADE",
                "cash_target_pct": 100,
                "cash_pct": 100,
                "gross_exposure_pct": 0,
                "symbol_actions": [],
            },
            RiskManagerOutput,
        )
    )
    assert risk.overall_verdict.value == "approved"
