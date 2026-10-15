# Four-sleeve candidate and signal-input supply

A sleeve that took no trade does not say why. Four different failures look
identical from outside the system: nothing was nominated to the book, the
inputs its gates read were never collected, the symbol was filed under the
wrong book, or everything was supplied and the book's own rules declined.
Only the last is the strategy working as designed. This diagnostic separates
them from what was actually recorded.

`GET /performance/sleeve-supply?period_start=...&period_end=...` is read-only
and makes no provider call. It executes `SELECT` statements only; it writes,
flushes and commits nothing, and it changes no policy, order or execution
behaviour. Bounds must be offset-aware and are inclusive. Optional
`staleness_multiple` (default 1.0, maximum 100), `roster_limit` (maximum
2,000), `observation_limit` (maximum 50,000) and `event_limit` (maximum
10,000) are accepted. Invalid bounds, a non-positive multiple and
out-of-range limits are rejected with 400 rather than silently normalised.

## Causes

One primary cause per symbol, resolved in this precedence:

1. `CLASSIFICATION_ERROR` — the book assignment is missing, is not one of the
   four sleeves, or two sources disagree about it (roster row versus standing
   assignment, or roster row versus the horizon the pipeline recorded). A
   misfiled symbol was screened against the wrong floors and the wrong gates,
   so any data gap or rejection below it is a consequence, not the defect.
2. `CANDIDATE_ABSENT` — no roster row, a row that is not `active`, a row
   created after the period, or a symbol outside the entry allowlist for its
   venue. Such a row never reaches a gate, so no gate is blamed.
3. `DATA_MISSING` — a candidate existed but the inputs its own gates read were
   not collected, were unusable (absent, non-finite or non-positive price),
   scored below the configured data-quality floor, or were older than the
   sleeve's re-evaluation clock.
4. `CONDITIONS_UNMET` — candidate and inputs were supplied and a replayable
   gate rejected the symbol on measured values.
5. `SUPPLY_OK` — everything replayable passed.

Sleeve roll-up differs deliberately: `SUPPLY_OK` wins there even though it is
last in the symbol precedence. For a symbol the question is which defect came
first; for a sleeve the question is whether the book was supplied at all, and
one usable candidate answers it. `cause_counts` keeps the per-symbol
distribution next to the sleeve verdict.

## What is derived, replayed, and not replayed

Requirements are derived from the live objects — `HorizonPolicy` for liquidity
floors, spread caps and the re-evaluation clock, `BookPlaybook` for the
structural gates — so retuning a book moves the diagnosis with it. Only fields
a gate actually consults are required: `short` and `medium` have no hard RSI
bound, so a missing RSI there is reported as a missing optional input and does
not make the sleeve starved, while `scalp` and `day` do read it and a missing
RSI there is `DATA_MISSING`.

Replayed gates carry the measured value and the threshold compared against:
turnover floor, spread cap, hard RSI bounds, short-MA, volume acceleration,
session structure, the penny-price floor and the leveraged-ETF switch.
Liquidity numbers are calibrated on the US tape, so the venue-scaled floor is
used, matching `evaluate_symbol_eligibility`. A threshold that is not supplied
skips its gate rather than assuming a default; an unevaluated gate is reported
absent, never as passed.

Gates whose inputs are not recoverable from persisted market data are listed
per sleeve rather than guessed: the probability estimate, trend/momentum/
liquidity/volatility labels, timing classification, regime allowlist, trading
halt state, the pre-CIO risk verdict, the CIO entry plan, the execution
validator, the scalp flatten guard and the short accumulation overlay. So
`SUPPLY_OK` means the symbol *reached* those gates. It is not evidence that an
entry was taken.

## Reproducibility and limits

The pure layer takes `now` and both bounds as arguments and performs no I/O,
no clock read and no settings lookup, so the same persisted rows and the same
bounds return the same report. The response carries `version`, `code_sha`,
`config_hash`, the thresholds in force, the cause definitions, the precedence
order, per-source row counts and per-source truncation flags.

`watchlist_symbols` keeps no history, so roster rows are current state; a row
re-filed after the period explains today's assignment, not that day's, and
that case is flagged per symbol. Freshness is measured against `period_end`;
outside a trading session a stale input reflects the session, and this report
does not evaluate market hours. Gate replay uses the newest in-period mark,
not the exact observation a past run read. A sleeve with no funnel events is
`UNOBSERVED`, which is not evidence that the pipeline skipped it. When a read
hits its cap the report says so per source and adds an explicit warning that
the affected counts are partial — in particular, a `DATA_MISSING` verdict
under a truncated observation read may be a property of the query rather than
of collection.

