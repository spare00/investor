# Broker reconciliation monitor (read-only)

`ReconciliationService` (see `reconciliation.md`) compares local **open orders**
to broker open orders and can adopt or close rows. This monitor answers the
three questions that comparison leaves open, and it changes nothing:

1. **Holdings** — does the broker's last persisted book match `positions`?
2. **Protection** — is each holding covered by its own *working* protective
   order, on the side that reduces it, for its full size?
3. **Foreign borrow** — is a negative non-base currency balance visible in raw
   per-currency broker evidence rather than inferred from a netted total?

`app/observability/broker_reconciliation.py` is the pure diagnosis (no I/O, no
clock, no settings); `app/observability/broker_reconciliation_store.py` runs the
`SELECT`s and assembles the report. Given the same rows and the same observation
time, the same report comes back.

## Inputs

| Input | Source | Notes |
|---|---|---|
| Broker holdings | newest `portfolio_snapshots.payload["positions"]` within the lookback | the broker's own lines, recorded when the snapshot was accepted |
| Application positions | `positions` current rows | matched on `(symbol, venue)` |
| Protective orders | `orders` rows whose folded status is in `WORKING_ORDER_STATUSES` | all types are read; non-protective ones are listed as disregarded with a reason |
| Currency balances | `account_currency_balance_snapshots` within the lookback | newest row per currency decides |
| Base currency | snapshot `payload["base_currency"]` / `payload["account"]`, else `AUD` | no configured base currency exists |

Protective types: `stop`, `stp`, `stop_limit`, `stp lmt`, `stp_lmt`,
`trailing_stop`, `trail` — the IBKR dialect and the internal one, because
`orders.order_type` holds both.

## Output

`status` is `RECONCILED` | `MISMATCH` | `EVIDENCE_MISSING`. A measured
disagreement outranks a gap in evidence: both are always listed and counted,
but drift and naked positions are facts an operator can act on now.

Per key, `holdings[]` reports `MATCHED`, `QUANTITY_MISMATCH`,
`MARKET_VALUE_MISMATCH`, `BROKER_ONLY` or `APPLICATION_ONLY` with both sides'
quantity, market value, timestamp, age, and provenance (`snapshot_id`,
`position_id`, source label). `protection[]` reports `COVERED`, `PARTIAL` or
`UNPROTECTED` with the covered/uncovered quantity, the required side, the
covering orders, and the orders disregarded and why. `currencies[]` reports
`NO_BORROW`, `BORROW_OBSERVED`, `EVIDENCE_AGGREGATE_ONLY` or `EVIDENCE_MISSING`
with the balance, its `source_tag`, redacted account reference and collection
time. `missing_evidence[]` names each gap and its effect. Every report carries
`truncated` per source, `sources` (including rows read and caps), `code_sha`
and `config_hash`.

Defaults: quantity tolerance `1e-6`, market-value tolerance `1%` of the larger
side, lookback 86,400 s (max 31 days), caps 2,000 positions / 5,000 orders /
5,000 balance rows. `max_evidence_age_seconds` is unset by default; when set, a
broker book older than it is reported as stale evidence.

## API

```
GET  /execution/reconciliation/monitor
       ?lookback_seconds=&max_evidence_age_seconds=&quantity_tolerance=
       &market_value_tolerance_pct=&position_limit=&order_limit=&balance_limit=
POST /execution/reconciliation/monitor/record?lookback_seconds=&max_evidence_age_seconds=
```

The `GET` writes nothing at all. The `POST` runs the same read and appends the
report as a `SystemEvent` (`event_type = broker_reconciliation_monitor`,
`level = info` when reconciled, otherwise `warning`). That diagnostic is the
only write in either path: no order, position, lifecycle or account row is
created, updated or deleted, and no broker call is made.

## Retention

Diagnostics live in `system_events` and are never deleted by the application:
`RetentionPolicy` is plan-only, maps categories (not tables) to cutoffs, and
treats `audit_log` as protected — automatic deletion is not implemented at all
(`docs/data_retention.md`). Growth is bounded by the key, not by a purge. The
event id is derived from the *finding* — status,
evidence time, and the per-key statuses and deltas — not from the read clock, so
polling an unchanged book appends one row and the stored context is that
finding's first observation. A changed finding, or a newer broker snapshot
showing the same drift, records a new row.

## Limitations

- The broker side is the **last persisted snapshot**, not a live query. The
  report describes the snapshot time; use `max_evidence_age_seconds` to have
  staleness declared instead of assumed.
- No snapshot, a payload without a `positions` list, no currency row, and an
  aggregate-only `TotalCashValue` are all reported as missing evidence. None of
  them is read as "flat", "no borrow" or "in sync".
- Protection is measured from *local* working order rows. A stop that exists at
  the broker but was never recorded locally reads as unprotected, and a local
  row the broker has already cancelled reads as cover until order reconciliation
  corrects it. Run `POST /execution/reconcile` first when that matters.
- Orders usually carry no venue, so a stop is matched to its position by symbol
  when the venue key misses. On a dual-listed ticker that can credit the wrong
  leg; the covering orders are listed so the operator can check.
- Market-value comparison is per currency as recorded. No FX conversion is
  performed and no mark is refreshed.
- Protection coverage counts quantity only, not whether the stop price is
  sensible, reachable, or inside the position's risk policy.
- Truncation caps apply per source; a truncated read is declared rather than
  reported as absence.
- Nothing here alerts, blocks trading, or sizes anything. Acting on a finding is
  an operator decision taken through the existing paths.

## Operations

1. Read the report: `GET /execution/reconciliation/monitor`. Check `status`,
   then `summary`, then `missing_evidence`.
2. If `missing_evidence` names `broker_holdings`, the comparison has no current
   broker side. A new snapshot is written by `PositionManager.sync_from_broker`
   — `GET /portfolio` or `GET /positions` trigger it, as does the scheduled
   reconciliation. (`POST /execution/reconcile` compares orders only and does
   not refresh positions or write a snapshot.) Then read the monitor again.
3. For `QUANTITY_MISMATCH` / `BROKER_ONLY` / `APPLICATION_ONLY`: treat the
   broker as the source of truth for the position, record the finding with
   `POST /execution/reconciliation/monitor/record`, then re-sync positions and
   run order reconciliation. Do not edit `positions` by hand — the drift and
   its cause are the evidence.
4. For `UNPROTECTED` / `PARTIAL`: confirm against the broker before acting; the
   gap may be a stop that exists at the broker but is unrecorded locally. The
   intraday protection path resubmits a lifecycle's own stop when it runs.
5. For `EVIDENCE_AGGREGATE_ONLY` on any currency: per-currency balances were not
   collected for that account snapshot. A foreign borrow can be neither
   confirmed nor ruled out — fix collection (`cash_balance_rows`) before using
   the number for exposure or financing decisions.
6. For `BORROW_OBSERVED` on a non-base currency: the account is financing a
   foreign leg. The monitor only reports it; FX and financing are not modeled in
   performance (`docs/portfolio_metrics.md`).
7. Keep an audit trail with `POST /execution/reconciliation/monitor/record`
   before and after any corrective action.
