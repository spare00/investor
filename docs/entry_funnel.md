# Entry-funnel observations

Pipeline and validator stages record measured input populations, per-symbol
presence/drop reasons, horizon, workflow/run/invocation identifiers, source
observation time, actual record time, code SHA and nonsecret config hash.
Pipeline session labels come from the supplied book or the market-local input
date; their basis is retained in the decision trace. These labels do not by
themselves establish a completed market session.

The pipeline observes its supplied collection, entry allowlist, horizon context,
index/symbol bar inputs, quant views, pre-CIO risk verdict and CIO entry plans.
Risk runs before CIO in this code path. The validator then records individual
candidates and its final batch result. A candidate pass does not imply that the
batch returned an intent, that an order was submitted or that it filled.

Missing instrumentation/context is UNOBSERVED with no invented count. A
measured empty population has count 0. CIO omission of a previously observed
entry-zone candidate is recorded as absence from its entry plan; the CIO's
internal motive is not inferred from that absence.

Events are persisted under `SystemEvent.event_type=entry_funnel` with stable
UUIDs. Pipeline sinks preserve observations made before an analysis failure;
successful analysis audit and execution-intent materialization retain the same
records idempotently. Entry workflows, daily workflows, intraday agents and the
analysis API supply the sink. Diagnostic CLI-only runs log observations without
a persistent sink.

`GET /performance/entry-funnel` requires offset-aware period_start/period_end
and optionally symbol/limit (default 2,000; maximum 10,000). It returns bounded
raw events and groups by stage/status/horizon, symbol-vs-stage scope, session,
venue and code/config version. `declared_population_sum` is kept distinct from
event_count. Truncation is explicit; aggregates from a truncated query are
partial and cannot be used as a complete funnel denominator.

Coverage still excludes the upstream screener's original population, broker
acknowledgements and individual fills. Those stages are listed as not yet
instrumented rather than reconstructed from downstream survivors. Order policy,
risk thresholds and approval semantics are unchanged.
