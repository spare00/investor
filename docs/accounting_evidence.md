# Broker accounting evidence

Historical returns cannot assume that missing deposits, withdrawals, fees or
FX records were zero. `AccountingDocument` is a strict normalized statement
manifest, not an IBKR XML/PDF parser or an authentication service. The person
normalizing the statement must verify event classification and coverage.

The manifest contains `schema_version: 1`, a source label, original document
SHA256, redacted `account_reference` (`acct_***1234`), `broker_environment`
(`paper` or `live`), `reporting_currency: AUD`, offset-aware `period_start`,
`period_end`, `available_at`, `complete_categories` and `events`.

The required `component_convention` is `DISJOINT_NAV_COMPONENTS`: normalized
components must not overlap or include costs a second time. Coverage is declared
separately for external_flow, interest, dividend, commission, security_pnl,
cash_fx, position_fx and other_adjustment. An empty event list only establishes zero for
a category explicitly declared complete. The statement must be available after
its coverage end, and events must fall inside that coverage. Original source
and normalized manifest checksums are both retained. Imports are append-only
and idempotent by normalized checksum; overlapping revisions require explicit
selection rather than adding the same economic events twice.

Each event has a stable `event_id`, `kind`, `occurred_at`, signed cash `amount`,
original `currency`, `fx_to_aud`, historical `fx_as_of`, `fx_source` and
`conversion_quality` (`ACTUAL` or `ESTIMATED`). A cost/cash outflow is negative.
AUD conversion must be 1; future-dated rates and nonfinite values are rejected.
Current application FX configuration is never substituted for historical rates.
PnL/FX components require `measurement_start` and `measurement_end` (the latter
must equal `occurred_at`). Period aggregates of any kind cannot be smeared over
shorter NAV intervals; only exactly matched measurement intervals are used.

Exact TWR additionally needs `nav_before_flow_aud` for each external cash flow.
The calculation chains pre-flow subperiod returns and restarts with the NAV
plus that flow. It uses broker NAV directly, so commissions are not charged a
second time. Estimated conversions, missing pre-flow NAV, ambiguous simultaneous
flows, missing coverage and nonpositive NAV produce unavailable exact TWR.
Flows at the opening valuation are assumed already included there; flows at
the closing valuation are included before measuring the final post-flow NAV.

Validate only (no database connection):

```bash
PYTHONPATH=. .venv/bin/python scripts/import_accounting_evidence.py --input normalized.json
```

Persist only after reviewing the normalization, with an explicitly selected DB
and original source file whose SHA256 matches the manifest:

```bash
PYTHONPATH=. .venv/bin/python scripts/import_accounting_evidence.py --input normalized.json \
  --source-document original-statement.xml --database-url "$EVIDENCE_DATABASE_URL" --apply
```

Migration `0016_accounting_evidence` must be applied first. No import or
migration is automatically run. The JSON schema is at
`docs/schemas/accounting_evidence.schema.json`. `cashflow_returns.py` is the pure calculation boundary. Runtime returns/risk/
drawdown/NAV reconciliation resolve a matching AUD account and environment,
check availability and normalized checksum, and require one unambiguous covering
statement. Use the optional `evidence_checksum` query argument to select among
overlapping statements. Exact TWR is unavailable without external-flow coverage;
raw NAV return remains a separate diagnostic. Risk/relative metrics computed
without verified flows are flagged UNRELIABLE. Daily drawdown uses a TWR-unitized
series when evidence permits; raw intraday NAV drawdown remains a distinct
sampled account-value diagnostic.
