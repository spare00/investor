# AU (ASX) order-path diagnostic

An AU order that never traded leaves the same silence behind whatever killed
it: the contract was never resolved, the gateway refused the route or the
permission, the order reached the book as a native market order, a
protective stop was rewritten into a limit, or the broker never answered at
all. Those are five defects with five different fixes and one shared
symptom. This diagnostic separates them from the rows the system already
wrote.

`GET /execution/au-order-path?period_start=...&period_end=...` is read-only.
It executes `SELECT` statements only, contacts no broker and no provider,
writes/flushes/commits nothing, and changes no order, policy, signal or
execution behaviour. Bounds must be offset-aware and are inclusive. Optional
`order_limit` (max 5,000), `execution_limit` (max 20,000),
`broker_event_limit` (max 20,000) and `lifecycle_limit` (max 2,000) are
accepted; naive or reversed bounds give 400 and out-of-range limits give 422
rather than being silently normalised.

## What counts as an AU order

Venue membership comes from the recorded evidence of that order, never from
today's symbol-to-venue configuration — a symbol's mapping can change after
the order, the order cannot. Two independent sides are read: the venue tag
written with the order (`raw_payload.venue`), and what the broker reported
(`raw_payload.broker.exchange` / `.currency` / `.venue`, plus the
exchange/currency on its persisted executions). The AU test itself is the
live submission path's own (`uses_marketable_limit`, plus the AUD-currency
check in `IbkrBroker.submit_order`), so retuning that routing moves this
diagnosis with it.

| `venue_evidence.basis` | Meaning |
|---|---|
| `BROKER_CONFIRMED_AU` | The broker's own contract report (or a fill) says ASX/AUD/AU. |
| `INTENT_TAGGED_AU` | Only the local venue tag says AU; the broker never reported a contract. |
| `CONFLICTING` | The two sides disagree. Kept in scope and reported, not resolved. |
| `NOT_AU` | Evidence present and not AU. Counted, not diagnosed. |
| `UNOBSERVED` | No venue evidence at all. Never assumed to be AU. |

## Stages

Each AU order carries four stage records plus its identifiers.

- **`contract_identity`** — conId (broker-reported preferred over the local
  intent value), exchange and currency as the broker confirmed them.
  `UNOBSERVED` when no broker contract report was persisted; `currency_not_aud`
  when an AU-scoped order was confirmed in another currency.
- **`shaping`** — what the broker says it received. `MARKETABLE_LIMIT`,
  `NATIVE_MARKET_UNCONVERTED` (the conversion that exists for ASX did not
  happen), `LIMIT_WITHOUT_PRICE`, `RESTING_STOP_PRESERVED`,
  `RESTING_STOP_REWRITTEN_TO_LIMIT` (a protective trigger turned into an
  order that trades through the quote), `OTHER_ORDER_TYPE`, or `UNOBSERVED`.
  The local row's requested type is reported beside it but never substituted
  for the broker's: the local `order_type` is overwritten after a successful
  submission, so on its own it cannot say what the broker received.
- **`broker_ack`** — `ACKNOWLEDGED`, `REJECTED`, `UNKNOWN_AFTER_TIMEOUT`,
  `RECONCILIATION_REQUIRED`, `NOT_SUBMITTED` (no broker order id and a
  pre-submit local status) or `UNOBSERVED`. A refusal carries a reason code
  and the recorded text. A row that was resubmitted keeps the *previous*
  attempt's error text, so that text is flagged
  (`stale_error_text_present`) instead of being read as this attempt's
  refusal. A submission that timed out and was then found again by client
  order id is `ACKNOWLEDGED` with `timeout_marker_present` and
  `recovered_after_timeout` both true — the broker's answer wins, and the
  timeout stays visible rather than being erased.
- **`execution`** — persisted fill rows, with broker-reported executions
  (`fill_source=broker_execution` plus an execution id) counted apart from
  order-level aggregates. No fill row is `UNOBSERVED`, never "did not trade".

## Rejection reason codes

Classified from the recorded text only (`raw_payload.error`, the broker's
reported status, `why_held`, and the matched `broker_submit_failed` /
`broker_submit_timeout` system events — matched by idempotency key):
`CONTRACT_RESOLUTION_FAILED`, `ROUTING_PRECAUTION` (e.g. IB 10311 on direct
ASX routing), `PERMISSION_OR_ENTITLEMENT`, `REFERENCE_PRICE_UNAVAILABLE`,
`REQUIRED_PRICE_MISSING`, `ORDER_TYPE_UNSUPPORTED`, `BROKER_VALIDATION_ERROR`,
`SUBMIT_TIMEOUT`. Text the map has not learned stays
`UNCLASSIFIED_BROKER_ERROR` with the text beside it, and a refusal with no
recorded text is `UNOBSERVED` rather than a guess.

## Protection

AU position lifecycles that were open during the period are matched against
AU resting-stop orders **created inside the same period**. A lifecycle that
claims protection (`protection_submitted`, or a stop price) without such an
order is `CLAIMED_WITHOUT_OBSERVED_STOP_ORDER`: an unverified claim, because
the stop may simply predate the window. It is not reported as a proven
unprotected position. A lifecycle that claims nothing and has no matching
order is `UNOBSERVED`.

## Findings

`findings` lists only checks that matched, each with `observation`
(`OBSERVED` for something the record shows, `UNOBSERVED` for something the
record is silent about), an exact `count`, and up to 20 example ids. A period
with no AU order at all produces the single finding
`AU_ORDER_EVIDENCE_ABSENT` — the path is undiagnosed there, which is not
evidence that it works.

## Limits of this report

- It is bounded. `truncated` is reported per source; an aggregate over a
  truncated row set is a partial count, not the period's population.
- It replays what was persisted. A gateway refusal that was never written
  down cannot be recovered here, and `UNOBSERVED` is the honest answer.
- Orders are selected by `created_at` inside the period; their executions
  and broker events are read whenever they occurred, so a fill reported
  after `period_end` still counts for its order.
- It verifies nothing about live deployment: a clean report over a period in
  which nothing was submitted says only that nothing was submitted.

