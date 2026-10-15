"""Validate a normalized statement manifest; persist only with --apply."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.performance.accounting_evidence import AccountingDocument, import_accounting_document


async def run(args: argparse.Namespace) -> dict:
    path = Path(args.input)
    if path.stat().st_size > 20_000_000:
        raise ValueError("accounting_manifest_exceeds_20MB")
    document = AccountingDocument.model_validate_json(path.read_bytes())
    if not args.apply:
        return {
            "status": "VALIDATED",
            "checksum": document.checksum(),
            "events": len(document.events),
            "writes": 0,
        }
    if not args.database_url:
        raise ValueError("apply_requires_explicit_database_url")
    if not args.source_document:
        raise ValueError("apply_requires_original_source_document")
    digest = hashlib.sha256()
    with Path(args.source_document).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != document.source_document_sha256:
        raise ValueError("source_document_checksum_mismatch")
    engine = create_async_engine(args.database_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            async with session.begin():
                return await import_accounting_document(session, document, apply=True)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--database-url")
    parser.add_argument("--source-document")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args)), indent=2))


if __name__ == "__main__":
    main()
