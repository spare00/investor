"""Phase 7 dashboard / metrics tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agents.pipeline import AnalysisBundle
from app.core.database import Base, get_db_session
from app.core.metrics import WORKFLOW_RUNS, metrics_payload
from app.main import app as fastapi_app
from app.schemas import (
    CIODecision,
    DevilsAdvocateOutput,
    MacroStrategistOutput,
    MarketIntelligenceOutput,
    MarketRegime,
    PortfolioAction,
    QuantStrategistOutput,
    RiskManagerOutput,
    RiskVerdict,
)
from app.schemas.common import (
    BreadthState,
    LiquidityState,
    MomentumState,
    TrendState,
    VolatilityState,
)
from app.services.audit import AuditService

NOW = datetime(2026, 8, 3, 16, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


def _analysis() -> AnalysisBundle:
    return AnalysisBundle(
        workflow_id=uuid4(),
        market_intelligence=MarketIntelligenceOutput(
            timestamp=NOW, data_quality_score=0.8, market_events=[], top_market_themes=[]
        ),
        macro=MacroStrategistOutput(
            timestamp=NOW,
            market_regime=MarketRegime.NEUTRAL,
            confidence=0.5,
            data_quality_score=0.8,
        ),
        quant=QuantStrategistOutput(
            timestamp=NOW,
            market_trend_state=TrendState.SIDEWAYS,
            market_momentum_state=MomentumState.STEADY,
            market_volatility_state=VolatilityState.NORMAL,
            market_breadth_state=BreadthState.MIXED,
            market_liquidity_state=LiquidityState.NORMAL,
            data_quality_score=0.8,
        ),
        risk=RiskManagerOutput(
            timestamp=NOW,
            overall_verdict=RiskVerdict.APPROVED,
            cash_pct=80,
            gross_exposure_pct=20,
        ),
        devil=DevilsAdvocateOutput(
            timestamp=NOW,
            strongest_reason_thesis_is_wrong="x",
            information_already_in_price=False,
            information_already_in_price_rationale="n",
            opposing_market_scenario="fade",
            prefer_no_trade=True,
            prefer_no_trade_rationale="wait",
            challenge_score=0.5,
        ),
        cio=CIODecision(
            timestamp=NOW,
            market_regime=MarketRegime.NEUTRAL,
            portfolio_action=PortfolioAction.NO_TRADE,
            cash_target_pct=80,
            risk_approval=True,
            reason_not_to_trade="dashboard test",
        ),
        completed_at=NOW,
    )


@pytest.mark.asyncio
async def test_audit_persist_and_metrics(session: AsyncSession) -> None:
    await AuditService(session).persist_analysis(_analysis())
    await session.commit()
    body, ctype = metrics_payload()
    assert b"investor_app" in body or b"investor_workflow" in body or b"python_info" in body
    assert "text/plain" in ctype
    WORKFLOW_RUNS.labels(kind="premarket", outcome="ok").inc()


def test_dashboard_routes_exist() -> None:
    """HTTP smoke without local Postgres (CI has none on :5432)."""
    import app.models as _models  # noqa: F401
    from app.core import database as db
    from app.core.config import clear_settings_cache

    clear_settings_cache()
    db._engine = None
    db._session_factory = None

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _prepare() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_prepare())

    async def _override_db():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    fastapi_app.dependency_overrides[get_db_session] = _override_db
    try:
        with TestClient(fastapi_app) as client:
            health = client.get("/health").json()
            assert health["phase"] == 7
            assert health["ibkr_gateway"]["required"] is False
            assert health["ibkr_gateway"]["severity"] == "ok"
            dash = client.get("/dashboard")
            assert dash.status_code == 200
            assert b"Investor Ops" in dash.content
            # Picks merged into Briefing; the standalone tab no longer exists.
            assert b'data-tab="picks"' not in dash.content
            assert b'data-tab="briefing"' in dash.content
            assert b'data-tab="office"' in dash.content
            assert b"officeFloor" in dash.content
            assert b"office-stage" in dash.content
            assert b"function renderOffice" in dash.content
            assert b"function startOfficeLoop" in dash.content
            assert b"function officeBusy" in dash.content
            assert b"function officeSeparate" in dash.content
            assert b"function officeHalt" in dash.content
            assert b"function officeIsCamp" in dash.content
            assert b"weekend camp" in dash.content
            assert "야영 게시판".encode() in dash.content
            assert b"After-hours / inactive still wander" in dash.content
            assert b"function officeWorkTarget" in dash.content
            assert b"function refreshOfficeGossip" in dash.content
            assert b"function officeTakeBeat" in dash.content
            assert b"bubble-down" in dash.content
            assert b"word-break: keep-all" in dash.content
            assert b"width: max-content" in dash.content
            assert b'if (actor.id === "cio" && actor.pose === "working")' not in dash.content
            assert b"data-shift" in dash.content
            assert b"OFFICE_STAFF" in dash.content
            assert b"refreshPicks" in dash.content
            assert b"kpi-grid" in dash.content
            assert b"function kpiFromMetric" in dash.content
            assert b"Raw JSON" in dash.content
            assert b"usSessionChip" in dash.content
            assert b"renderUsSession" in dash.content
            assert b"renderIntradayCadence" in dash.content
            assert b"universePaused" in dash.content
            assert b"universeRoster" in dash.content
            assert b"universeRosterFull" in dash.content
            assert b"consecutive_listed_days" in dash.content
            assert b"refreshStrip" in dash.content
            assert b"Promise.allSettled" in dash.content
            assert b"renderMonitor" in dash.content
            assert b"renderSettlement" in dash.content
            assert b"renderRecovery" in dash.content
            assert b"renderActiveAlerts" in dash.content
            assert b"ackAlert" in dash.content
            assert b"overnightDetail" in dash.content
            assert b"renderLlmBudgetPanel" in dash.content
            assert b"committeeWatch" in dash.content
            assert b"renderCommitteeWatch" in dash.content
            assert b"overviewOpsStrip" in dash.content
            assert b"renderOverviewOpsStrip" in dash.content
            assert b'id="gatewayBanner"' in dash.content
            assert b"function renderGatewayBanner" in dash.content
            assert b"function scrollRowWithin" in dash.content
            assert b"scrollIntoView(" not in dash.content
            assert b"agentPerfNote" in dash.content
            assert b"Universe roster" in dash.content
            assert b"Universe by Horizon" in dash.content
            assert b"By entry reason (gate expectancy after costs)" in dash.content
            assert b"Policy cohorts" in dash.content
            assert b'id="perfCapitalTargets"' in dash.content
            assert b"/performance/cash-sleeve-targets?" in dash.content
            assert b'id="perfSleeveSupply"' in dash.content
            assert b"/performance/sleeve-supply?" in dash.content
            assert b"NOT_EMITTED_READ_ONLY" in dash.content
            assert b"Reached replayable gates" in dash.content
            assert b"Startup / Intraday Recovery" in dash.content
            assert b"Active Alerts" in dash.content
            assert b"Position Monitor / Hard Stops" in dash.content
            assert b'data-tab="trades"' in dash.content
            assert b'id="panel-trades"' in dash.content
            assert b'id="tradeLogDates"' in dash.content
            assert b'id="tradeLogFills"' in dash.content
            assert b'id="tradeLogPnl"' in dash.content
            assert b"function loadTradeLog" in dash.content
            assert b"/performance/trade-log" in dash.content
            assert b"Realized P&amp;L booked at settle" in dash.content
            summary = client.get("/dashboard/summary")
            assert summary.status_code == 200, summary.text
            body = summary.json()
            assert "force_close" in body
            assert "hard_stop" in body
            assert "monitor_positions" in body
            assert "pending_events" in body
            assert "llm_budget" in body
            assert "latest_settlement" in body
            assert "latest_reconciliation" in body
            assert "latest_recovery" in body
            assert "active_alerts" in body
            assert "overnight_reviews" in body
            assert "session_jobs" in body
            assert "committee_watch" in body
            picks = client.get("/dashboard/picks")
            assert picks.status_code == 200, picks.text
            assert "rows" in picks.json()
            trade_log = client.get("/performance/trade-log")
            assert trade_log.status_code == 200, trade_log.text
            log_body = trade_log.json()
            assert log_body["fills"] == []
            assert log_body["closed_trades"] == []
            assert "sessions" in log_body and "totals" in log_body
            assert client.get("/performance/trade-log?date=not-a-date").status_code == 422
            assert client.get("/performance/trade-log?date=2026-02-30").status_code == 400
            # Money layer: base-currency glyphs, deployment card data keys,
            # today's measured NAV window, and the FX anatomy hooks.
            assert b"A$" in dash.content
            assert b"US$" in dash.content
            assert b"deploymentCard" in dash.content
            assert b"nav_day_change_pct" in dash.content

            async def _seed_snapshots() -> None:
                from datetime import UTC, datetime, timedelta
                from uuid import uuid4

                from app.models import PortfolioSnapshot

                async with factory() as s2:
                    now = datetime.now(UTC)
                    s2.add(
                        PortfolioSnapshot(
                            id=uuid4(),
                            as_of=now - timedelta(hours=1),
                            equity=1000.0,
                            cash=900.0,
                            cash_pct=90.0,
                            gross_exposure_pct=10.0,
                            daily_pnl=0.0,
                            daily_pnl_pct=0.0,
                            drawdown_pct=0.0,
                            peak_equity=1000.0,
                            open_positions=0,
                            payload={},
                        )
                    )
                    s2.add(
                        PortfolioSnapshot(
                            id=uuid4(),
                            as_of=now,
                            equity=1005.0,
                            cash=905.0,
                            cash_pct=90.05,
                            gross_exposure_pct=10.0,
                            daily_pnl=0.0,
                            daily_pnl_pct=0.0,
                            drawdown_pct=0.0,
                            peak_equity=1005.0,
                            open_positions=0,
                            payload={},
                        )
                    )
                    await s2.commit()

            asyncio.run(_seed_snapshots())
            body2 = client.get("/dashboard/summary").json()
            assert body2["portfolio"]["nav_day_change"] == 5.0
            assert body2["portfolio"]["nav_day_change_pct"] == pytest.approx(0.5, abs=0.01)
            assert body2["portfolio"]["nav_day_base_as_of"]
            assert "counts" in picks.json()
            assert "timeout_cap_seconds" in body["committee_watch"]
            gossip = client.get("/dashboard/office-gossip")
            assert gossip.status_code == 200, gossip.text
            gbody = gossip.json()
            assert gbody.get("lines")
            assert "thoughts" in gbody
            assert gbody.get("source") in {"fallback", "skipped", "cache", "llm"}
            assert "workflows_by_venue" in body.get("market_status", {})
            assert "universe" in body
            picks = client.get("/dashboard/picks")
            assert picks.status_code == 200, picks.text
            assert "rows" in picks.json()
            assert "counts" in picks.json()
            metrics = client.get("/metrics")
            assert metrics.status_code == 200
            assert b"investor_" in metrics.content or b"python_" in metrics.content
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        asyncio.run(engine.dispose())
        clear_settings_cache()
        db._engine = None
        db._session_factory = None
