"""Gateway reachability probe — no IB API handshake."""

from __future__ import annotations

import asyncio
import socket

import pytest

from app.brokers.gateway import ibkr_gateway_required, probe_ibkr_gateway
from app.core.config import Settings


@pytest.fixture(autouse=True)
def _reset_probe_cache() -> None:
    import app.brokers.gateway as gw

    gw._cache = None
    gw._last_reachable = None
    yield
    gw._cache = None
    gw._last_reachable = None


def _ibkr(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "broker_provider": "ibkr",
        "enable_broker_connection": True,
        "ibkr_host": "127.0.0.1",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_gateway_not_required_for_mock() -> None:
    assert ibkr_gateway_required(Settings()) is False


def test_gateway_required_when_ibkr_connection_enabled() -> None:
    assert ibkr_gateway_required(_ibkr()) is True


def test_gateway_required_for_live_quotes_without_order_connection() -> None:
    cfg = Settings(
        broker_provider="ibkr",
        enable_broker_connection=False,
        enable_broker_orders=True,
    )
    assert ibkr_gateway_required(cfg) is True


async def test_probe_critical_when_port_closed() -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    status = await probe_ibkr_gateway(_ibkr(ibkr_port=port))
    assert status["required"] is True
    assert status["reachable"] is False
    assert status["severity"] == "critical"
    assert status["port"] == port
    assert status["message"]


async def test_probe_ok_when_port_open() -> None:
    server = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", 0)
    sockets = server.sockets or []
    port = sockets[0].getsockname()[1]
    try:
        status = await probe_ibkr_gateway(_ibkr(ibkr_port=port))
    finally:
        server.close()
        await server.wait_closed()
    assert status["reachable"] is True
    assert status["severity"] == "ok"
    assert status["message"] == "port_open"


async def test_probe_trusts_existing_api_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.brokers.gateway._api_session_connected", lambda: True)
    status = await probe_ibkr_gateway(_ibkr(ibkr_port=1))
    assert status["reachable"] is True
    assert status["severity"] == "ok"
    assert status["message"] == "connected"


async def test_probe_cache_skips_second_tcp(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}
    real = probe_ibkr_gateway

    async def _counting(cfg: Settings, required: bool) -> dict:
        calls["n"] += 1
        return {
            "required": required,
            "host": cfg.ibkr_host,
            "port": int(cfg.ibkr_port),
            "reachable": False,
            "severity": "critical",
            "message": "connection refused",
        }

    monkeypatch.setattr("app.brokers.gateway._probe_uncached", _counting)
    cfg = _ibkr(ibkr_port=4002)
    first = await real(cfg, use_cache=True)
    second = await real(cfg, use_cache=True)
    assert calls["n"] == 1
    assert first["severity"] == "critical"
    assert second == first
