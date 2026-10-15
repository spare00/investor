# Cash and sleeve target deviation

Read-only measurement of what the broker actually held against the standing
capital policy. It changes no order, size, target, selection or execution
path, writes no row, and emits no alert.

## Targets measured against

Read from `app/universe/allocation.py`; this report never redefines them.

| Target | Value | Meaning |
|---|---|---|
| `cash_target_pct` | 20% | Preferred cash. A soft buffer a book may spend. |
| `cash_floor_pct` | 10% | Hard floor. Risk vetoes a buy that would leave less. |
| `sleeve_target_pct` | 20% each | Standing aim of `scalp`, `day`, `short`, `medium`. |
| `sleeve_band_pct` | 5pp | A book may sit this far over its aim. |
| `sleeve_ceiling_pct` | 25% each | Aim plus the band. |

## Evidence rules

- **Inventory.** Only a reconciled AUD snapshot is used: AUD base currency,
  positive NAV, no negative currency cash, a position list matching the
  recorded count, dated broker FX within 30s of the mark for a non-AUD
  holding, and a residual small enough to be rounding. The gate is
  `snapshot_allocation.snapshot_inventory` — the same one the exposure and
  comparison reports use. A mark that fails it is `UNAVAILABLE` with its
  reason, never a zero weight.
- **Sleeve membership.** A holding joins a book only through the horizon
  frozen while the position was live (`entry_provenance.frozen_horizon`:
  entry freeze, then a frozen method trial, then the stored exit policy).
  Today's watchlist is re-ranked continuously and is deliberately not read.
  Per-holding failure reasons: `no_open_position_lifecycle_at_mark`,
  `ambiguous_open_lifecycles_for_symbol`, `horizon_not_frozen_at_entry`,
  `position_symbol_missing`.
- **Unattributed capital.** Anything unattributed is reported as its own
  amount and share. While it is non-zero every sleeve weight is a **lower
  bound** and every shortfall an **upper bound**; the report says so in each
  sleeve's `reasons.structural`.
- **Time.** Each mark is held until the next mark or
  `max_observation_age_seconds` (default 300, maximum 1800), whichever comes
  first. The rest is unknown, excluded from time-weighted weights and from
  every duration. Paper and live, or two accounts, are never blended.

## Amounts, deviation and uninvested capital

Per sleeve, at the latest covered mark and for the window:

| Field | Meaning |
|---|---|
| `current_amount_aud` / `current_weight_pct` | Attributed AUD held in the book. |
| `target_pct` / `target_amount_aud` | 20% of NAV at that mark. |
| `deviation_pct_points` / `deviation_amount_aud` | Signed distance from the aim. |
| `uninvested_amount_aud` | `max(0, target − current)`: capital the aim asks for and the book does not hold. |
| `time_weighted_weight_pct_observed` | Covered-time average weight. |

Cash additionally reports `above_target_amount_aud`,
`below_floor_amount_aud` and `deployable_above_floor_aud`. The observation's
`uninvested` block separates the total sleeve shortfall from what cash can
actually fund: `fundable_within_floor_aud` and
`not_fundable_without_breaching_floor_aud`.

## Duration

Durations are covered observed seconds, never wall-clock:

- `below_target_seconds_observed` / `above_ceiling_seconds_observed` per sleeve.
- `above_target_seconds_observed` / `below_floor_seconds_observed` for cash.
- `current_below_target`, `current_above_target`, `current_below_floor`: the
  contiguous run ending at the last covered mark, with `since`, `as_of` and
  `truncated_at_window_start` (the run reaches the window start, so it may
  have begun earlier). An unknown interval ends a run rather than bridging it.

## Reasons

Each sleeve carries `reasons`, which are observations and not proven causes:

- `structural`, read off the latest mark: `no_shortfall_at_latest_mark`,
  `no_attributed_inventory_in_this_book`,
  `attribution_incomplete_weight_is_a_lower_bound`,
  `cash_at_or_below_floor_cannot_fund_more`,
  `shortfall_exceeds_cash_deployable_above_floor`,
  `no_verified_fresh_inventory`.
- `observed_entry_funnel`: `PASS` counts and `stage:reason` drop counts for
  that book from `SystemEvent.event_type=entry_funnel` inside the window
  (see `docs/entry_funnel.md`). A truncated scan is a partial count, and an
  absent reason is not evidence of absence.

## Allowed exceptions

Returned in `exceptions` with `allowed: true`. These are policy-permitted
states, not failures:

| Code | When | Why it is allowed |
|---|---|---|
| `sleeve_over_target_within_band` | 20% < weight ≤ 25% | A book may sit up to the band over its aim. |
| `shortfall_not_fundable_without_breaching_cash_floor` | Shortfall exceeds cash above the floor | The 10% floor is hard. |
| `cash_above_target_with_no_observed_entry_candidate` | Cash above 20% and no observed funnel `PASS` in the window | A book stands down until its own setup appears. |

## Alert candidates

Returned in `alerts.candidates` with `delivery: NOT_EMITTED_READ_ONLY`. This
endpoint does not call `AlertService` and does not create, acknowledge or
resolve anything; wiring any of these into `app/alerts` is separate work.

| Code | Severity | Condition |
|---|---|---|
| `cash_below_floor` | critical | Observed cash < 10%. Carries worst observed pct and observed seconds. |
| `sleeve_above_band_ceiling` | warning | Observed weight > 25% for a book. |
| `sleeve_below_target_persistently` | warning | Current below-target run ≥ `persistent_deviation_seconds` (default 86,400). |
| `cash_above_target_persistently` | warning | Current above-target run ≥ the same threshold. |

Candidates describe covered observed time only. An unobserved breach cannot
appear, so an empty list is not proof that none occurred; read
`coverage_ratio` and `evaluated_through` with it. A `cash_below_floor`
candidate is an observation of the held book, not a statement that the risk
engine's own pre-trade floor veto failed.

## API

`GET /performance/cash-sleeve-targets`

| Parameter | Default | Notes |
|---|---|---|
| `period_start`, `period_end` | required | Offset-aware; `period_end` is clamped to now and the request value is echoed as `requested_period_end`. |
| `max_observation_age_seconds` | 300 | 1–1800. |
| `persistent_deviation_seconds` | 86400 | 60–2,592,000. |
| `limit` | 10000 | Snapshot/lifecycle row cap; exceeding it is a 400, never a silent truncation. |
| `funnel_limit` | 2000 | Entry-funnel scan cap; truncation is reported. |

Top level: `status` (`AVAILABLE` / `PARTIAL` / `UNAVAILABLE`), `reason`,
`targets`, `coverage_ratio`, `covered_seconds`, `unknown_seconds`,
`attribution_incomplete_seconds_observed`, `historical_broker_environment`,
`latest_observation`, `cash`, `sleeves`, `exceptions`, `alerts`,
`entry_funnel_reasons` and the bounded per-mark `observations`.

## Not covered

- No order, sizing, selection, rebalance or execution behaviour changes.
- Sleeve weights depend on frozen horizons; positions opened before entry
  provenance existed stay unattributed rather than being relabelled.
- Intraday peaks between marks are not reconstructed; this is sampled state.
- No alert delivery, no persistence, no backfill of historical rows.

