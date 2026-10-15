#!/usr/bin/env python
"""Inspect and repair canonical portfolio valuation coverage for a bounded range.

Read-only by default: without ``--apply`` the transaction is rolled back and the
JSON report describes what *would* be written.  The target database must be
named explicitly with ``--database-url``; this tool never picks up the ambient
``DATABASE_URL`` configuration, so pointing it at production is always a
deliberate act.

Examples::

    # Inspect only (no writes, no commit)
    .venv/bin/python scripts/reaggregate_valuations.py \
        --start 2026-08-01T00:00:00+00:00 --end 2026-09-01T00:00:00+00:00 \
        --database-url postgresql+asyncpg://user:pass@host:5432/db

    # Fill the gaps found above
    .venv/bin/python scripts/reaggregate_valuations.py \
        --start 2026-08-01T00:00:00+00:00 --end 2026-09-01T00:00:00+00:00 \
        --database-url postgresql+asyncpg://user:pass@host:5432/db --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.performance.reaggregation import (
    DEFAULT_EVIDENCE_LIMIT,
    DEFAULT_MAX_SOURCE_ROWS,
    parse_bound,
    reaggregate_valuations,
)

EXIT_OK = 0
EXIT_INVALID_ARGS = 2
EXIT_FAILED = 3


def _bound_type(label: str) -> Callable[[str], datetime]:
    def parse(value: str) -> datetime:
        try:
            return parse_bound(value, label=label)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reaggregate_valuations",
        description=(
            "Report canonical valuation gaps against raw portfolio snapshots and, "
            "with --apply, fill only the missing rows."
        ),
    )
    parser.add_argument(
        "--start",
        required=True,
        type=_bound_type("start"),
        help="Inclusive ISO-8601 lower bound; a UTC offset is required (e.g. 2026-08-01T00:00:00+00:00).",
    )
    parser.add_argument(
        "--end",
        required=True,
        type=_bound_type("end"),
        help="Inclusive ISO-8601 upper bound; a UTC offset is required.",
    )
    parser.add_argument(
        "--database-url",
        required=True,
        help="SQLAlchemy async URL of the target database. Never defaulted.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit the repair. Without this flag the run is read-only and rolled back.",
    )
    parser.add_argument(
        "--max-source-rows",
        type=int,
        default=DEFAULT_MAX_SOURCE_ROWS,
        help="Cap on snapshots loaded per run; the report flags truncation.",
    )
    parser.add_argument(
        "--evidence-limit",
        type=int,
        default=DEFAULT_EVIDENCE_LIMIT,
        help="Cap on per-snapshot evidence rows included in the JSON report.",
    )
    parser.add_argument("--indent", type=int, default=2, help="JSON indent for the report.")
    return parser


async def run_async(args: argparse.Namespace) -> dict[str, Any]:
    """Execute one bounded run against ``args.database_url``."""
    engine = create_async_engine(args.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            try:
                report = await reaggregate_valuations(
                    session,
                    start=args.start,
                    end=args.end,
                    apply=args.apply,
                    max_source_rows=args.max_source_rows,
                    evidence_limit=args.evidence_limit,
                )
            except Exception:
                await session.rollback()
                raise
            if args.apply:
                await session.commit()
            else:
                # Belt and braces: the dry-run path issues no writes, but an
                # explicit rollback guarantees nothing escapes this process.
                await session.rollback()
        return report
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_source_rows < 1:
        print(
            json.dumps({"error": f"invalid_max_source_rows:{args.max_source_rows}"}),
            file=sys.stderr,
        )
        return EXIT_INVALID_ARGS
    if args.evidence_limit < 0:
        print(
            json.dumps({"error": f"invalid_evidence_limit:{args.evidence_limit}"}),
            file=sys.stderr,
        )
        return EXIT_INVALID_ARGS
    try:
        report = asyncio.run(run_async(args))
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return EXIT_INVALID_ARGS
    except Exception as exc:  # pragma: no cover - surfaced verbatim to the operator
        print(json.dumps({"error": f"{type(exc).__name__}:{exc}"}), file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(report, indent=args.indent, default=str))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
