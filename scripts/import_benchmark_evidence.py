"""Validate total-return/AUD evidence; persist atomically only with --apply."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.performance.benchmark_evidence import BenchmarkEvidencePoint, import_benchmark_points


async def run(args: argparse.Namespace) -> dict:
    path = Path(args.input)
    if path.stat().st_size > 20_000_000:
        raise ValueError("benchmark_manifest_exceeds_20MB")
    payload = json.loads(path.read_bytes())
    if not isinstance(payload, list) or not 1 <= len(payload) <= 5000:
        raise ValueError("benchmark_manifest_requires_1_to_5000_points")
    points = [BenchmarkEvidencePoint.model_validate(point) for point in payload]
    if not args.apply:
        return {
            "status": "VALIDATED",
            "writes": 0,
            "point_count": len(points),
            "point_checksums": [point.checksum() for point in points],
        }
    if not args.database_url or not args.source_document:
        raise ValueError("apply_requires_explicit_database_and_original_document")
    digest = hashlib.sha256()
    with Path(args.source_document).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if any(point.source_document_sha256 != digest.hexdigest() for point in points):
        raise ValueError("benchmark_original_document_checksum_mismatch")
    engine = create_async_engine(args.database_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            async with session.begin():
                return await import_benchmark_points(session, points, apply=True)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-url")
    parser.add_argument("--source-document")
    print(json.dumps(asyncio.run(run(parser.parse_args())), indent=2))


if __name__ == "__main__":
    main()
