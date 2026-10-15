"""Application-start evidence, with commit, deployment and process times kept distinct."""

from __future__ import annotations

import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import SystemEvent
from app.performance.entry_provenance import config_fingerprint

_SHA = re.compile(r"[0-9a-f]{7,64}\Z")


def _checkout_revision() -> tuple[str | None, str | None]:
    try:
        result = subprocess.run(  # noqa: S603 -- fixed local argv, no shell/user input
            ["git", "show", "-s", "--format=%H%n%cI", "HEAD"],  # noqa: S607
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
        lines = result.stdout.strip().splitlines()
        if result.returncode == 0 and len(lines) == 2 and _SHA.fullmatch(lines[0]):
            at = datetime.fromisoformat(lines[1])
            if at.tzinfo is not None:
                return lines[0], at.astimezone(UTC).isoformat()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None, None


def capture_runtime_identity(settings: Settings) -> dict[str, Any]:
    """Call at application startup, then freeze this object in app.state.

    A checkout can differ from code already imported or a deployed artifact.
    Its commit time is never asserted to be deployment or OS process start.
    """
    observed = datetime.now(UTC).isoformat()
    checkout, committed = _checkout_revision()
    explicit = str(os.environ.get("INVESTOR_CODE_SHA") or "").strip().lower()
    valid_explicit = bool(_SHA.fullmatch(explicit))
    return {
        "schema_version": 1,
        "application_instance_id": str(uuid4()),
        "application_started_at": observed,
        "observed_at": observed,
        "pid": os.getpid(),
        "artifact_code_sha": explicit if valid_explicit else None,
        "artifact_identity_status": "OPERATOR_SUPPLIED"
        if valid_explicit
        else ("INVALID" if explicit else "UNVERIFIED"),
        "checkout_code_sha": checkout,
        "checkout_committed_at": committed,
        "deployment_at": None,
        "deployment_time_status": "NOT_OBSERVED",
        "os_process_started_at": None,
        "os_process_start_status": "NOT_OBSERVED",
        "config": config_fingerprint(settings),
        "calculation_runtime_mode": settings.trading_mode.value,
        "note": "Application startup was observed. Checkout commit time is not deployment or OS process start. Operator-supplied artifact SHA is not independently attested.",
    }


async def persist_runtime_identity(session: AsyncSession, identity: dict[str, Any]) -> None:
    event_id = UUID(identity["application_instance_id"])
    if await session.get(SystemEvent, event_id) is None:
        session.add(
            SystemEvent(
                id=event_id,
                event_type="application_runtime_started",
                level="info",
                message="Application startup identity observed",
                context=identity,
            )
        )
        await session.flush()
