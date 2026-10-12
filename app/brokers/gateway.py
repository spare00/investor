"""IBKR Gateway reachability — port probe, not an API login.

Quotes and orders both die when Gateway is off. A full client handshake would
take a clientId slot and can block for the broker timeout, so health checks
only see whether the API port accepts TCP (or an existing session is already up).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.market.live_prices import requires_live_market_prices

logger = get_logger(__name__)

_PROBE_TIMEOUT_S = 1.0
_CACHE_TTL_S = 8.0
_cache_lock = asyncio.Lock()
_cache: tuple[float, tuple[Any, ...], dict[str, Any]] | None = None
_last_reachable: bool | None = None


def ibkr_gateway_required(cfg: Settings) -> bool:
    """True when this process cannot quote or trade without Gateway."""
    provider = (cfg.broker_provider or "").lower()
    if provider == "ibkr" and cfg.enable_broker_connection:
        return True
    if requires_live_market_prices(cfg):
        return True
    md = (cfg.market_data_provider or "").lower()
    if (
        cfg.enable_external_data
        and cfg.enable_market_data_collection
        and (md == "ibkr" or (provider == "ibkr" and md in {"", "auto"}))
    ):
        return True
    return False


def _api_session_connected() -> bool:
    """True when the broker or market-data client already holds a live session."""
    try:
        from app.brokers import factory as broker_factory

        broker = broker_factory._IBKR_SINGLETON
        ib = getattr(broker, "_ib", None)
        if ib is not None and bool(ib.isConnected()):
            return True
    except Exception:  # noqa: BLE001
        logger.debug("ibkr_gateway_broker_session_check_failed", exc_info=True)
    try:
        from app.collectors import market_data as md

        ib = md._IBKR_MD_IB
        if ib is not None and bool(ib.isConnected()):
            return True
    except Exception:  # noqa: BLE001
        logger.debug("ibkr_gateway_md_session_check_failed", exc_info=True)
    return False


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    text = str(exc).strip() or exc.__class__.__name__
    return text[:120]


async def _tcp_open(host: str, port: int) -> tuple[bool, str]:
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=_PROBE_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001
        return False, _failure_reason(exc)
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass
    return True, "port_open"


def _status(
    cfg: Settings,
    *,
    required: bool,
    reachable: bool | None,
    severity: str,
    message: str | None,
) -> dict[str, Any]:
    return {
        "required": required,
        "host": cfg.ibkr_host,
        "port": int(cfg.ibkr_port),
        "reachable": reachable,
        "severity": severity,
        "message": message,
    }


def _note_transition(status: dict[str, Any]) -> None:
    global _last_reachable
    if not status.get("required"):
        return
    reachable = status.get("reachable")
    if not isinstance(reachable, bool):
        return
    if reachable is False and _last_reachable is not False:
        logger.error(
            "ibkr_gateway_unreachable",
            host=status.get("host"),
            port=status.get("port"),
            message=status.get("message"),
        )
    elif reachable is True and _last_reachable is False:
        logger.info(
            "ibkr_gateway_reachable",
            host=status.get("host"),
            port=status.get("port"),
        )
    _last_reachable = reachable


async def _probe_uncached(cfg: Settings, required: bool) -> dict[str, Any]:
    if not required:
        return _status(cfg, required=False, reachable=None, severity="ok", message="not_required")
    if _api_session_connected():
        return _status(cfg, required=True, reachable=True, severity="ok", message="connected")
    reachable, message = await _tcp_open(cfg.ibkr_host, int(cfg.ibkr_port))
    if reachable:
        return _status(cfg, required=True, reachable=True, severity="ok", message=message)
    return _status(
        cfg,
        required=True,
        reachable=False,
        severity="critical",
        message=message,
    )


def _cache_key(cfg: Settings, required: bool) -> tuple[Any, ...]:
    return (required, cfg.ibkr_host, int(cfg.ibkr_port))


def _cache_get(key: tuple[Any, ...]) -> dict[str, Any] | None:
    if _cache is None:
        return None
    stored_at, stored_key, payload = _cache
    if stored_key != key:
        return None
    if time.monotonic() - stored_at > _CACHE_TTL_S:
        return None
    return dict(payload)


async def probe_ibkr_gateway(
    settings: Settings | None = None,
    *,
    use_cache: bool = False,
) -> dict[str, Any]:
    """Return Gateway status. ``severity`` is ``critical`` when it is required and down."""
    cfg = settings or get_settings()
    required = ibkr_gateway_required(cfg)
    if not use_cache:
        status = await _probe_uncached(cfg, required)
        _note_transition(status)
        return status
    key = _cache_key(cfg, required)
    async with _cache_lock:
        cached = _cache_get(key)
        if cached is not None:
            return cached
        status = await _probe_uncached(cfg, required)
        global _cache
        _cache = (time.monotonic(), key, dict(status))
        _note_transition(status)
        return dict(status)
