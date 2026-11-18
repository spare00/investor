"""Endpoint and cross-currency coverage for the cash/sleeve deviation report.

The measurement itself is covered in ``test_cash_sleeve_targets.py``. This
file covers what only shows up at the edges: the read-only HTTP contract, a
non-AUD holding reaching its book through dated broker FX, and a funnel scan
that declares truncation instead of under-reporting silently.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import Base, get_db_session
from app.main import app as fastapi_app
from app.models import PortfolioSnapshot, PositionLifecycle, SystemEvent
from app.performance.sleeve_targets import cash_sleeve_targets, entry_funnel_reasons

START = datetime(2026, 10, 1, tzinfo=UTC)
END = START + timedelta(minutes=10)
AGE = timedelta(minutes=5)
ENDPOINT = "/performance/cash-sleeve-targets"


def mark(
    minutes: int,
    *,
    cash: float,
    aud: dict[str, float] | None = None,
    usd: dict[str, float] | None = None,
    usd_rate: float = 1.5,
) -> PortfolioSnapshot:
    at = START + timedelta(minutes=minutes)
    positions = [
        {"symbol": symbol, "venue": "AU", "currency": "AUD", "quantity": 1.0, "market_value": value}
        for symbol, value in (aud or {}).items()
    ]
    positions += [
        {"symbol": symbol, "venue": "US", "currency": "USD", "quantity": 1.0, "market_value": value}
        for symbol, value in (usd or {}).items()
    ]
    account: dict = {
        "base_currency": "AUD",
        "account_id_reference": "acct_***1234",
        "environment": "paper",
    }
    equity = cash + sum((aud or {}).values()) + sum((usd or {}).values()) * usd_rate
    if usd:
        account["account_evidence_version"] = 1
        account["raw_account_values"] = [
            {
                "tag": "ExchangeRate",
                "currency": "USD",
                "value": usd_rate,
                "broker_as_of": at.isoformat(),
            }
        ]
    return PortfolioSnapshot(
        id=uuid4(),
        as_of=at,
        equity=equity,
        cash=cash,
        cash_pct=cash / equity * 100,
        gross_exposure_pct=(equity - cash) / equity * 100,
        open_positions=len(positions),
        payload={"positions": positions, "account": account},
    )


def lifecycle(symbol: str, horizon: str, *, venue: str = "AU") -> PositionLifecycle:
    return PositionLifecycle(
        id=uuid4(),
        symbol=symbol,
        status="OPEN",
        venue=venue,
        opened_at=START - timedelta(hours=1),
        metadata_json={"entry_provenance": {"horizon": horizon}},
    )


def funnel_event(minutes: int) -> SystemEvent:
    return SystemEvent(
        id=uuid4(),
        level="info",
        event_type="entry_funnel",
        message="risk_gate:DROP:no_setup",
        context={
            "stage": "risk_gate",
            "status": "DROP",
            "reason": "no_setup",
            "horizon": "day",
        },
        created_at=START + timedelta(minutes=minutes),
    )


def test_dated_broker_fx_puts_a_us_holding_in_its_own_book() -> None:
    marks = [mark(minutes, cash=850, usd={"NVDA": 100.0}) for minutes in (0, 5)]
    result = cash_sleeve_targets(
        marks,
        [lifecycle("NVDA", "scalp", venue="US")],
        start=START,
        end=END,
        max_age=AGE,
    )

    assert result["status"] == "AVAILABLE"
    assert result["latest_observation"]["attribution"]["complete"] is True
    scalp = result["sleeves"]["scalp"]["latest"]
    # 100 USD at a broker rate of 1.5 is 150 AUD of a 1,000 AUD book.
    assert (scalp["current_amount_aud"], scalp["current_weight_pct"]) == (150, 15)
    assert scalp["uninvested_amount_aud"] == 50
    assert result["cash"]["latest"]["weight_pct"] == 85


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


@pytest.mark.asyncio
async def test_funnel_scan_declares_its_own_truncation(session: AsyncSession) -> None:
    for minutes in (1, 2, 3):
        session.add(funnel_event(minutes))
    await session.commit()

    summary = await entry_funnel_reasons(session, start=START, end=END, limit=2)
    assert (summary["truncated"], summary["event_count"]) == (True, 2)
    assert summary["by_horizon"]["day"]["drop_reasons"][0]["event_count"] == 2

    whole = await entry_funnel_reasons(session, start=START, end=END)
    assert (whole["truncated"], whole["event_count"]) == (False, 3)

    with pytest.raises(ValueError, match="funnel_limit"):
        await entry_funnel_reasons(session, start=START, end=END, limit=0)


@pytest.fixture
def http_client(tmp_path):
    """TestClient on a file-backed SQLite DB shared across event loops."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'sleeves.db'}"
    engine = create_async_engine(url, poolclass=NullPool)

    async def _prepare() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as sess:
            for minutes in (0, 5):
                sess.add(mark(minutes, cash=600, aud={"VAS": 200.0, "IWM": 200.0}))
            sess.add(lifecycle("VAS", "medium"))
            sess.add(lifecycle("IWM", "day"))
            await sess.commit()
        await engine.dispose()

    asyncio.run(_prepare())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with factory() as sess:
            yield sess

    fastapi_app.dependency_overrides[get_db_session] = _override_db
    try:
        yield TestClient(fastapi_app)
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        asyncio.run(engine.dispose())


def test_endpoint_serves_targets_deviation_and_unemitted_candidates(http_client) -> None:
    response = http_client.get(
        ENDPOINT,
        params={
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "persistent_deviation_seconds": 600,
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["policy_version"] == "cash_sleeve_targets_v1"
    assert body["status"] == "AVAILABLE"
    assert body["targets"]["cash_target_pct"] == 20
    assert body["targets"]["cash_floor_pct"] == 10
    assert body["cash"]["latest"]["weight_pct"] == 60
    assert body["sleeves"]["medium"]["latest"]["current_weight_pct"] == 20
    assert body["sleeves"]["medium"]["latest"]["uninvested_amount_aud"] == 0
    assert body["sleeves"]["short"]["latest"]["uninvested_amount_aud"] == 200
    assert body["alerts"]["delivery"] == "NOT_EMITTED_READ_ONLY"
    assert {item["code"] for item in body["alerts"]["candidates"]} == {
        "sleeve_below_target_persistently",
        "cash_above_target_persistently",
    }
    assert body["requested_period_end"] == END.isoformat()


def test_endpoint_rejects_a_naive_bound(http_client) -> None:
    response = http_client.get(
        ENDPOINT,
        params={
            "period_start": "2026-10-01T00:00:00",
            "period_end": "2026-10-01T00:10:00",
        },
    )

    assert response.status_code == 400
    assert "naive_bound" in response.json()["detail"]


def test_endpoint_rejects_an_out_of_range_observation_age(http_client) -> None:
    response = http_client.get(
        ENDPOINT,
        params={
            "period_start": START.isoformat(),
            "period_end": END.isoformat(),
            "max_observation_age_seconds": 3600,
        },
    )

    assert response.status_code == 422


async def test_unlabelled_risk_halt_is_visible_in_cash_reasons(session) -> None:
    event = funnel_event(1)
    event.context = {
        "stage": "risk_gate",
        "status": "DROP",
        "reason": "no_market_quotes",
        "venue": "AU",
    }
    session.add(event)
    await session.flush()
    result = await entry_funnel_reasons(session, start=START, end=END)
    assert result["observed_blocks"] == [
        {
            "venue": "AU",
            "horizon": "unassigned",
            "stage": "risk_gate",
            "status": "DROP",
            "reason": "no_market_quotes",
            "event_count": 1,
        }
    ]
