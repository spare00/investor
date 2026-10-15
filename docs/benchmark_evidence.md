# AUD total-return benchmark evidence

Operational relative performance requires a documented total-return series
with distributions reinvested, converted to AUD with observed historical FX at
the same mark timestamp. Review the provider's methodology and original data
when normalizing it. The validator verifies the declared contract and source
hashes; it does not authenticate the provider's financial methodology.

`BenchmarkEvidencePoint` records symbol, provider, stable series_id, original
document SHA256, observation/availability timestamps, native close and total
return index, native currency, AUD per native unit, FX timestamps/source and
actual/estimated conversion quality. The AUD wealth index equals native wealth
index times AUD-per-unit. AUD-native data uses rate 1. Estimated conversions
are preserved but not used for verified comparisons.

Every account endpoint session needs a matching level. Missing endpoints,
provider/series/native-unit switches, conflicting simultaneous observations,
unavailable-at-analysis-time evidence and unverified portfolio currency make
relative performance unavailable. Raw or unverified adjusted prices are
insufficient. The runtime exposes point checksums and original document hashes.

The manifest is a JSON array of 1–5,000 points; schema:
`docs/schemas/benchmark_evidence_point.schema.json`.

Validation only, with no DB connection:

```bash
PYTHONPATH=. .venv/bin/python scripts/import_benchmark_evidence.py --input benchmark.json
```

Atomic import of reviewed points from one original document:

```bash
PYTHONPATH=. .venv/bin/python scripts/import_benchmark_evidence.py --input benchmark.json \
  --source-document original.csv --database-url "$BENCHMARK_DATABASE_URL" --apply
```

The source file hash must match every imported point. Existing differing
provider/symbol/timestamp evidence is rejected; repeating an identical import
adds nothing. Avoid concurrent writers to the same series range. Downloads,
provider credentials, production imports and order policies are not configured
by this tool. Native-price chart lines remain separate market-price diagnostics;
their UI presentation is tracked under backlog 32.
