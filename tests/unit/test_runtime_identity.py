"""A runtime observation must not invent historical deployment evidence."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base
from app.models import SystemEvent
from app.observability.runtime_identity import capture_runtime_identity, persist_runtime_identity


def test_commit_time_is_not_deployment_or_process_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INVESTOR_CODE_SHA", raising=False)
    committed = "2026-09-23T00:00:00+00:00"
    monkeypatch.setattr(
        "app.observability.runtime_identity._checkout_revision", lambda: ("a" * 40, committed)
    )
    identity = capture_runtime_identity(
        Settings(app_env="test", llm_api_key="never-record-this-key")
    )
    assert identity["checkout_committed_at"] == committed
    assert identity["artifact_code_sha"] is None
    assert identity["deployment_at"] is None
    assert identity["os_process_started_at"] is None
    assert datetime.fromisoformat(identity["application_started_at"]) > datetime(
        2026, 9, 23, tzinfo=UTC
    )
    assert "never-record-this-key" not in json.dumps(identity)


@pytest.mark.parametrize(
    "sha,status,expected",
    [("b" * 40, "OPERATOR_SUPPLIED", "b" * 40), ("not-a-sha", "INVALID", None)],
)
def test_artifact_identity_is_separate_from_checkout(
    monkeypatch: pytest.MonkeyPatch, sha: str, status: str, expected: str | None
) -> None:
    monkeypatch.setenv("INVESTOR_CODE_SHA", sha)
    monkeypatch.setattr(
        "app.observability.runtime_identity._checkout_revision", lambda: ("a" * 40, None)
    )
    identity = capture_runtime_identity(Settings(app_env="test"))
    assert identity["artifact_code_sha"] == expected
    assert identity["artifact_identity_status"] == status
    assert identity["checkout_code_sha"] == "a" * 40


@pytest.mark.asyncio
async def test_startup_identity_is_durable_idempotent_and_new_starts_are_distinct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.observability.runtime_identity._checkout_revision", lambda: (None, None)
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            settings = Settings(app_env="test")
            first = capture_runtime_identity(settings)
            second = capture_runtime_identity(settings)
            assert first["application_instance_id"] != second["application_instance_id"]
            await persist_runtime_identity(session, first)
            await persist_runtime_identity(session, first)
            await persist_runtime_identity(session, second)
            await session.commit()
            session.expunge_all()
            rows = list((await session.execute(select(SystemEvent))).scalars())
            assert len(rows) == 2
            assert {row.context["application_instance_id"] for row in rows} == {
                first["application_instance_id"],
                second["application_instance_id"],
            }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lifespan_records_identity_before_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    import app.main as main

    fake_session = AsyncMock()
    fake_session.get.return_value = None
    # add() is synchronous even though flush/commit are asynchronous.
    from unittest.mock import MagicMock

    fake_session.add = MagicMock()
    context = AsyncMock()
    context.__aenter__.return_value = fake_session
    monkeypatch.setattr(main, "get_session_factory", lambda: lambda: context)
    recovery = AsyncMock(return_value={"reclaimed_leases": 0, "emergency_stop": False})
    monkeypatch.setattr(main.RecoveryService, "run", recovery)
    monkeypatch.setattr(main, "start_scheduler", lambda _settings: None)
    monkeypatch.setattr(main, "stop_scheduler", AsyncMock())
    monkeypatch.setattr("app.brokers.factory.disconnect_broker", AsyncMock())
    monkeypatch.setattr(main, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: Settings(
            app_env="test", enable_broker_connection=False, enable_broker_orders=False
        ),
    )
    monkeypatch.setattr(
        "app.observability.runtime_identity._checkout_revision", lambda: (None, None)
    )
    holder = SimpleNamespace(state=SimpleNamespace())
    async with main.lifespan(holder):
        assert holder.state.runtime_identity["application_instance_id"]
        event = fake_session.add.call_args.args[0]
        assert event.event_type == "application_runtime_started"
        assert event.context == holder.state.runtime_identity
        recovery.assert_awaited_once()
