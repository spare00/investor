"""Backlog 29 — an entry's evidence is frozen at entry and never re-invented.

The failure these guard against: a report that reads today's watchlist, today's
config or today's code SHA and presents it as the reason for a trade that
closed months ago.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.brokers.mock import MockBroker
from app.brokers.models import IntentType
from app.core.config import Settings
from app.core.database import Base
from app.execution.safety_controls import TradingControls
from app.execution.service import ExecutionService
from app.performance.decision_eval import universe_horizon_for_plan
from app.performance.entry_provenance import (
    CONFIG_ALLOWLIST,
    PROVENANCE_KEY,
    PROVENANCE_MISSING_KEY,
    allowlisted_config,
    build_entry_provenance,
    code_sha,
    config_hash,
    freeze_into,
    frozen_horizon,
    read_provenance,
)
from app.performance.fifo_ledger import _horizon
from app.risk import PortfolioRiskView
from app.schemas.cio import CIODecision, SymbolActionPlan
from app.schemas.common import MarketRegime, OrderType, PortfolioAction, SymbolAction
from app.universe.entry_attribution import copy_entry_attribution_to_lifecycle


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


def _settings(**kwargs: object) -> Settings:
    base = dict(
        app_env="test",
        broker_provider="mock",
        broker_environment="paper",
        enable_broker_connection=True,
        enable_broker_orders=True,
        enable_automated_execution=False,
        enable_external_data=False,
        enable_market_data_collection=False,
        require_manual_order_approval=False,
        enable_live_trading=False,
        enable_short_selling=False,
        paper_aggressive_entries=False,
        starting_cash=25_000.0,
        llm_api_key="super-secret-llm-key",
        news_api_key="super-secret-news-key",
        live_trading_confirmation_token="super-secret-token",
    )
    base.update(kwargs)
    return Settings(**base)  # type: ignore[arg-type]


def _lifecycle(**kwargs: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "symbol": "SPY",
        "metadata_json": {},
        "exit_policy": {},
        "status": "CLOSED",
        "quantity": 10.0,
        "decision_id": None,
        "opened_at": datetime(2026, 1, 5, 15, 0, tzinfo=UTC),
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------- config hash


def test_config_hash_ignores_field_order_and_moves_with_risk_config() -> None:
    base = _settings()
    assert config_hash(base) == config_hash(_settings())

    import app.performance.entry_provenance as ep

    shuffled = tuple(reversed(CONFIG_ALLOWLIST))
    original = ep.CONFIG_ALLOWLIST
    try:
        ep.CONFIG_ALLOWLIST = shuffled
        assert config_hash(_settings()) == config_hash(base)
    finally:
        ep.CONFIG_ALLOWLIST = original

    riskier = _settings(risk_per_trade_pct=1.75)
    assert config_hash(riskier) != config_hash(base)
    assert config_hash(_settings(max_open_positions=3)) != config_hash(base)


def test_config_hash_moves_with_upstream_screener_policy() -> None:
    base = _settings()

    assert config_hash(_settings(universe_allow_candidate_adds=False)) != config_hash(base)
    assert config_hash(_settings(universe_screener_enabled=False)) != config_hash(base)
    assert config_hash(_settings(universe_screener_min_avg_volume=2_000_000)) != config_hash(base)
    assert config_hash(_settings(universe_screener_max_spread_bps=25)) != config_hash(base)
    assert config_hash(_settings(universe_screener_min_price=10)) != config_hash(base)
    assert config_hash(_settings(universe_screener_fetch_live=True)) != config_hash(base)
    assert config_hash(_settings(universe_screener_pause_illiquid=False)) != config_hash(base)


def test_secrets_are_never_hashed_or_stored() -> None:
    settings = _settings()
    fields = allowlisted_config(settings)
    assert fields, "allowlist resolved nothing"

    secret_names = {"llm_api_key", "news_api_key", "live_trading_confirmation_token"}
    assert not secret_names & set(fields)
    assert not {n for n in fields if "key" in n or "token" in n or "secret" in n}

    frozen = build_entry_provenance(settings=settings, horizon="day")
    blob = repr(frozen)
    assert "super-secret-llm-key" not in blob
    assert "super-secret-news-key" not in blob
    assert "super-secret-token" not in blob
    # The hash commits to the allowlisted names only.
    assert frozen["config"]["field_count"] == len(fields)
    assert frozen["config"]["fields"] == sorted(fields)


def test_non_scalar_or_secret_typed_settings_are_dropped() -> None:
    import app.performance.entry_provenance as ep

    class _Fake:
        risk_per_trade_pct = 0.5
        trade_allowlist = ["SPY", "QQQ"]
        llm_api_key = "plain-but-named-secret"

    original = ep.CONFIG_ALLOWLIST
    try:
        ep.CONFIG_ALLOWLIST = ("risk_per_trade_pct", "trade_allowlist", "llm_api_key")
        fields = allowlisted_config(_Fake())
    finally:
        ep.CONFIG_ALLOWLIST = original
    assert fields == {"risk_per_trade_pct": 0.5}


# ------------------------------------------------------------------ code sha


def test_code_sha_prefers_explicit_env_then_degrades_to_unknown(monkeypatch) -> None:
    import app.performance.entry_provenance as ep

    monkeypatch.setenv("INVESTOR_CODE_SHA", "deadbeefcafe")
    assert code_sha() == "deadbeefcafe"

    monkeypatch.delenv("INVESTOR_CODE_SHA", raising=False)
    monkeypatch.setattr(ep, "_git_head", lambda: None)
    assert code_sha() == "unknown"

    monkeypatch.setattr(ep, "_git_head", lambda: "a" * 40)
    assert code_sha() == "a" * 40


# ------------------------------------------------------------- immutability


def test_an_existing_frozen_record_is_never_rewritten() -> None:
    first = build_entry_provenance(settings=_settings(), horizon="day")
    meta = freeze_into({"other": 1}, first)
    assert meta["other"] == 1

    later = build_entry_provenance(settings=_settings(risk_per_trade_pct=2.0), horizon="medium")
    assert later["config"]["hash"] != first["config"]["hash"]

    again = freeze_into(meta, later)
    assert again[PROVENANCE_KEY] == first
    assert again[PROVENANCE_KEY]["horizon"] == "day"


def test_freezing_copies_so_the_source_cannot_mutate_the_record() -> None:
    provenance = build_entry_provenance(settings=_settings(), horizon="scalp")
    meta = freeze_into({}, provenance)
    provenance["horizon"] = "medium"
    provenance["technique"]["entry_timing"] = "chase"
    assert meta[PROVENANCE_KEY]["horizon"] == "scalp"
    assert meta[PROVENANCE_KEY]["technique"] == {}


def test_nothing_is_frozen_when_there_is_nothing_to_freeze() -> None:
    assert freeze_into({"a": 1}, None) == {"a": 1}
    assert read_provenance(SimpleNamespace(metadata_json={})) is None


# ---------------------------------------------------- historical reporting


def test_todays_watchlist_cannot_relabel_a_closed_trade() -> None:
    bare = _lifecycle()
    # The watchlist says medium today. The trade carries no contemporaneous
    # horizon, so the honest answer is unknown, not today's label.
    assert _horizon(bare, {"SPY": "medium"}) == "unknown"
    assert frozen_horizon(bare) is None

    frozen = _lifecycle(
        metadata_json={PROVENANCE_KEY: {"version": "entry_provenance_v1", "horizon": "day"}}
    )
    assert _horizon(frozen, {"SPY": "medium"}) == "day"


def test_frozen_horizon_trusts_entry_then_trial_then_stored_policy() -> None:
    policy_only = _lifecycle(exit_policy={"horizon": "short"})
    assert frozen_horizon(policy_only) == "short"

    with_trial = _lifecycle(
        metadata_json={"trial": {"horizon": "day", "frozen": True}},
        exit_policy={"horizon": "short"},
    )
    assert frozen_horizon(with_trial) == "day"

    with_entry = _lifecycle(
        metadata_json={PROVENANCE_KEY: {"horizon": "scalp"}, "trial": {"horizon": "day"}},
        exit_policy={"horizon": "short"},
    )
    assert frozen_horizon(with_entry) == "scalp"

    nonsense = _lifecycle(exit_policy={"horizon": "not-a-book"})
    assert frozen_horizon(nonsense) is None


def test_decision_scoring_ignores_todays_watchlist() -> None:
    # Same plan, two different watchlists: the label must not move.
    plan = {"symbol": "QQQ"}
    assert universe_horizon_for_plan(plan, watchlist_horizon={"QQQ": "scalp"}) == "unknown"
    assert universe_horizon_for_plan(plan, watchlist_horizon={"QQQ": "medium"}) == "unknown"
    # Contemporaneous evidence is still honoured.
    assert (
        universe_horizon_for_plan(
            {"symbol": "QQQ", "entry_provenance": {"horizon": "scalp"}},
            watchlist_horizon={"QQQ": "medium"},
        )
        == "scalp"
    )
    assert universe_horizon_for_plan({"symbol": "QQQ", "universe_horizon": "day"}) == "day"
    assert universe_horizon_for_plan({"symbol": "QQQ", "time_horizon": "intraday"}) == "day"


# -------------------------------------------------------------- propagation


def _decision() -> CIODecision:
    return CIODecision(
        timestamp=datetime.now(UTC),
        market_regime=MarketRegime.NEUTRAL,
        portfolio_action=PortfolioAction.BUY,
        symbol_actions=[
            SymbolActionPlan(
                symbol="SPY",
                action=SymbolAction.BUY,
                confidence=70,
                target_position_pct=5,
                order_type=OrderType.LIMIT,
                stop_loss=95.0,
                thesis="provenance unit",
                invalidation="break 95",
            )
        ],
        cash_target_pct=70,
        risk_approval=True,
    )


@pytest.mark.asyncio
async def test_intent_freezes_provenance_and_the_order_carries_it_unchanged(
    session: AsyncSession,
) -> None:
    settings = _settings()
    svc = ExecutionService(session, settings=settings, controls=TradingControls())
    svc._broker = MockBroker(seed=7, starting_cash=25_000)
    svc._broker.prices["SPY"] = 100.0

    decision = _decision()
    intents = await svc.build_intents_from_decision(
        decision,
        portfolio=PortfolioRiskView(equity=25_000, cash=25_000, cash_pct=100, gross_exposure_pct=0),
        latest_prices={"SPY": 100.0},
        horizon_by_symbol={"SPY": "day"},
    )
    intent = next(i for i in intents if i.symbol == "SPY" and i.side == "buy")
    frozen = dict(intent.metadata_json or {})[PROVENANCE_KEY]
    assert frozen["version"] == "entry_provenance_v1"
    assert frozen["horizon"] == "day"
    assert frozen["code_sha"]
    assert frozen["config"]["hash"] == config_hash(settings)
    assert frozen["decision"]["decision_id"] == str(decision.decision_id)
    assert frozen["decision"]["prompt_version"]
    assert frozen["entry_plan"]["symbol"] == "SPY"
    assert frozen["entry_plan"]["confidence"] == decision.symbol_actions[0].confidence
    assert "super-secret-llm-key" not in repr(frozen)

    await svc.validate_intent(
        intent.id, equity=25_000, cash=25_000, buying_power=25_000, gross_exposure=0, position_qty=0
    )
    order = await svc.submit_intent(intent.id)
    assert order is not None
    # Identity, not a recomputation.
    assert order.raw_payload[PROVENANCE_KEY] == frozen


@pytest.mark.asyncio
async def test_lifecycle_copy_refuses_a_later_unrelated_intent(session: AsyncSession) -> None:
    from app.models import OrderIntent, PositionLifecycle

    opened = datetime(2026, 1, 5, 15, 0, tzinfo=UTC)
    decision_id = uuid4()
    old_prov = {"version": "entry_provenance_v1", "horizon": "day", "code_sha": "old"}
    new_prov = {"version": "entry_provenance_v1", "horizon": "medium", "code_sha": "new"}

    for created, prov, timing in (
        (opened - timedelta(hours=2), old_prov, "dip_buy"),
        (opened + timedelta(days=30), new_prov, "chase"),
    ):
        session.add(
            OrderIntent(
                id=uuid4(),
                symbol="SPY",
                decision_id=decision_id,
                intent_type=IntentType.OPEN_LONG.value,
                side="buy",
                quantity=10,
                status="SUBMITTED",
                created_at=created,
                metadata_json={
                    "venue": "US",
                    "entry_timing": timing,
                    "entry_source": "cio",
                    "trend_at_entry": "up",
                    PROVENANCE_KEY: prov,
                },
            )
        )
    await session.flush()

    lc = PositionLifecycle(
        id=uuid4(),
        symbol="SPY",
        decision_id=decision_id,
        status="CLOSED",
        quantity=10,
        opened_at=opened,
        metadata_json={},
        exit_policy={},
    )
    session.add(lc)
    await session.flush()

    await copy_entry_attribution_to_lifecycle(session, lc)
    meta = dict(lc.metadata_json or {})
    assert meta[PROVENANCE_KEY] == old_prov
    assert meta["entry_timing"] == "dip_buy"
    assert frozen_horizon(lc) == "day"


@pytest.mark.asyncio
async def test_lifecycle_copy_requires_the_named_decision(session: AsyncSession) -> None:
    from app.models import OrderIntent, PositionLifecycle

    opened = datetime(2026, 1, 5, 15, 0, tzinfo=UTC)
    other_decision = uuid4()
    session.add(
        OrderIntent(
            id=uuid4(),
            symbol="SPY",
            decision_id=other_decision,
            intent_type=IntentType.OPEN_LONG.value,
            side="buy",
            quantity=10,
            status="SUBMITTED",
            created_at=opened - timedelta(hours=1),
            metadata_json={
                "entry_timing": "chase",
                "entry_source": "cio",
                "trend_at_entry": "up",
                PROVENANCE_KEY: {"horizon": "medium"},
            },
        )
    )
    lc = PositionLifecycle(
        id=uuid4(),
        symbol="SPY",
        status="CLOSED",
        quantity=10,
        decision_id=uuid4(),  # a different decision — the intent above is not ours
        opened_at=opened,
        metadata_json={},
        exit_policy={},
    )
    session.add(lc)
    await session.flush()

    await copy_entry_attribution_to_lifecycle(session, lc)
    meta = dict(lc.metadata_json or {})
    assert PROVENANCE_KEY not in meta
    assert meta[PROVENANCE_MISSING_KEY] is True
    assert frozen_horizon(lc) is None


@pytest.mark.asyncio
async def test_missing_evidence_is_recorded_as_missing_not_backfilled(
    session: AsyncSession,
) -> None:
    from app.models import PositionLifecycle

    lc = PositionLifecycle(
        id=uuid4(),
        symbol="ZZZZ",
        status="CLOSED",
        quantity=4,
        opened_at=datetime(2025, 3, 2, 15, 0, tzinfo=UTC),
        metadata_json={},
        exit_policy={},
    )
    session.add(lc)
    await session.flush()

    await copy_entry_attribution_to_lifecycle(session, lc)
    meta = dict(lc.metadata_json or {})
    assert PROVENANCE_KEY not in meta
    assert meta[PROVENANCE_MISSING_KEY] is True
    assert _horizon(lc, {"ZZZZ": "scalp"}) == "unknown"


@pytest.mark.asyncio
async def test_a_frozen_lifecycle_record_survives_a_later_sync(session: AsyncSession) -> None:
    from app.models import OrderIntent, PositionLifecycle

    opened = datetime(2026, 1, 5, 15, 0, tzinfo=UTC)
    session.add(
        OrderIntent(
            id=uuid4(),
            symbol="SPY",
            intent_type=IntentType.OPEN_LONG.value,
            side="buy",
            quantity=10,
            status="SUBMITTED",
            created_at=opened - timedelta(hours=1),
            metadata_json={
                "entry_timing": "chase",
                "entry_source": "cio",
                "trend_at_entry": "up",
                PROVENANCE_KEY: {"horizon": "medium", "code_sha": "newer"},
            },
        )
    )
    lc = PositionLifecycle(
        id=uuid4(),
        symbol="SPY",
        status="OPEN",
        quantity=10,
        opened_at=opened,
        metadata_json={PROVENANCE_KEY: {"horizon": "day", "code_sha": "original"}},
        exit_policy={},
    )
    session.add(lc)
    await session.flush()

    await copy_entry_attribution_to_lifecycle(session, lc)
    await copy_entry_attribution_to_lifecycle(session, lc)
    assert dict(lc.metadata_json)[PROVENANCE_KEY] == {"horizon": "day", "code_sha": "original"}
    assert frozen_horizon(lc) == "day"


@pytest.mark.asyncio
async def test_symbol_and_past_timestamp_do_not_prove_provenance_link(
    session: AsyncSession,
) -> None:
    from app.models import OrderIntent, PositionLifecycle

    opened = datetime(2026, 1, 5, 15, tzinfo=UTC)
    session.add(
        OrderIntent(
            id=uuid4(),
            symbol="SPY",
            decision_id=uuid4(),
            intent_type="OPEN_LONG",
            side="buy",
            quantity=10,
            status="SUBMITTED",
            created_at=opened - timedelta(minutes=10),
            metadata_json={
                "venue": "US",
                "entry_source": "cio",
                "entry_timing": "dip_buy",
                "trend_at_entry": "up",
                PROVENANCE_KEY: {"horizon": "medium"},
            },
        )
    )
    lc = PositionLifecycle(
        id=uuid4(),
        symbol="SPY",
        venue="US",
        status="CLOSED",
        quantity=10,
        opened_at=opened,
        metadata_json={},
        exit_policy={},
    )
    session.add(lc)
    await session.flush()
    await copy_entry_attribution_to_lifecycle(session, lc)
    assert PROVENANCE_KEY not in lc.metadata_json
    assert lc.metadata_json[PROVENANCE_MISSING_KEY]
    assert lc.metadata_json.get("decision_link_inferred") is True
    # A later pass cannot turn that inferred decision ID into an authoritative link.
    await copy_entry_attribution_to_lifecycle(session, lc)
    assert PROVENANCE_KEY not in lc.metadata_json
