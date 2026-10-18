from __future__ import annotations

import pytest

import app.api.intraday as intraday_api


@pytest.mark.asyncio
async def test_intraday_evaluate_uses_real_llm_by_default_and_fake_only_when_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[bool] = []

    class SessionStub:
        commits = 0

        async def commit(self) -> None:
            self.commits += 1

    class AgentStub:
        async def evaluate(self, *, fake_llm: bool) -> dict[str, bool]:
            seen.append(fake_llm)
            return {"fake_llm": fake_llm}

    class ServiceStub:
        def __init__(self, _session: SessionStub) -> None:
            self.agents = AgentStub()

    monkeypatch.setattr(intraday_api, "IntradayService", ServiceStub)
    session = SessionStub()

    default_result = await intraday_api.evaluate(session=session)  # type: ignore[arg-type]
    explicit_fake_result = await intraday_api.evaluate(
        fake_llm=True,
        session=session,  # type: ignore[arg-type]
    )

    assert seen == [False, True]
    assert default_result == {"fake_llm": False}
    assert explicit_fake_result == {"fake_llm": True}
    assert session.commits == 2
