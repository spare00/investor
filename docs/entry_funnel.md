# Entry-funnel observations

Pipeline and validator stages record measured input populations, per-symbol
presence/drop reasons, horizon, workflow/run/invocation identifiers, source
observation time, actual record time, code SHA and nonsecret config hash.
Pipeline session labels come from the supplied book or the market-local input
date; their basis is retained in the decision trace. These labels do not by
themselves establish a completed market session.

The bounded upstream liquidity screener records the candidate population and
per-symbol pass, rejection, or UNOBSERVED outcome when universe reconstitution,
refresh, or active-watchlist hygiene runs it. Missing quote data and a disabled
screener remain UNOBSERVED even when the existing fail-soft selection keeps a
symbol. Read-only snapshot/report calls do not create funnel events. When
refresh runs inside `WorkflowService.run`, screener and pipeline events share
the workflow and funnel invocation ids; each screener call keeps its own run
reference. Scheduler/manual refreshes have no analysis workflow or pipeline
invocation to share. The report distinguishes workflow-level linkage from
invocation-level linkage.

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

## Broker stages

Two stages follow the validator: `broker_ack`, the broker's own answer about a
submitted order, and `broker_execution`, the individual executions the broker
reported for it. Three code paths can observe the same broker fact — order
submission, the order-manager status sync and the intraday poller — so both
stages are keyed by the fact rather than by the observation:

- a `broker_ack` event id is derived from the local order id plus the broker's
  outcome token, so one order plus one outcome is one record whichever path
  saw it first. A rejected or unknown outcome is a DROP; any other reported
  status is a PASS. An order that moves through several broker statuses has
  one row per distinct outcome, so acknowledgement rows are not a count of
  acknowledged orders.
- a `broker_execution` event id is derived from the local order id plus the
  broker's execution id, so re-submission, a status sync and repeated polls of
  the same order add no rows. Events are only written for executions actually
  persisted from the broker's per-execution detail.
- quantity, price and commission are not copied into funnel events. They live
  in `executions` and keep one source of truth there.
- the write skips an id already on record, so the first path to observe a fact
  keeps its observation time and reason; a later path re-observing the same
  fact adds nothing and overwrites nothing.

`observed_at_source` separates the instant the broker supplied from the instant
we happened to look: `broker_execution_time` for an execution, and for an
acknowledgement `broker_submitted_at` when the broker returned a timezone-aware
submission instant, otherwise `local_observation_time`. A broker-time source is
rejected outright when no broker instant was supplied.

An order-level aggregate fill — one averaged number the broker derived rather
than an execution it reported — is recorded as `broker_execution` UNOBSERVED
with no execution id, keyed by the `aggregate` outcome. A filled order for
which the broker returned no usable detail at all is the same stage UNOBSERVED
keyed by `missing`. Neither is ever counted as a broker execution.

Observation failures never affect the broker action that already happened:
events are built inside the guarded recording call, so a builder that refuses
to make a dishonest record (an order with no id, a broker instant that was
never sent) cannot take the order path down with it, and a write that fails is
a lost record rather than a lost order.

## Reading the report

`GET /performance/entry-funnel` requires offset-aware period_start/period_end
and optionally symbol/limit (default 2,000; maximum 10,000). It returns bounded
raw events and groups by stage/status/horizon, symbol-vs-stage scope, session,
venue and code/config version. `declared_population_sum` is kept distinct from
event_count. Truncation is explicit; aggregates from a truncated query are
partial and cannot be used as a complete funnel denominator.

`upstream_screener` reports the measured candidate count and per-symbol
outcomes. Symbol-filtered reports omit the population denominator, while a
truncated report labels the upstream summary `TRUNCATED` and also omits that
denominator. When no input event exists, status is `UNOBSERVED` and the
population count is null; zero is reserved for a measured empty input.
`linked_by_workflow_id` and `linked_by_invocation_id` report the
two correlation levels. Each distinct screener run is counted by its run
reference even when it shares a funnel invocation id with the pipeline.
Linkage results are bounded by the returned event set. Filtered or truncated
reports return null for an unproven linkage and describe the visibility limit
in `linkage_gaps`.

`broker_observations` reports `acknowledged_orders` (distinct order ids with a
broker response at `broker_ack`, including rejection and excluding UNOBSERVED
submission failures), distinct `explicit_broker_executions`
(order id plus broker execution id) and `execution_detail_unobserved_events`
— execution-stage rows carrying no execution id, which are counted separately
precisely because they are not executions. All three are derived from the same
bounded row set as `groups`. Under truncation these are partial counts, not an execution census.
A window with no broker rows keeps `broker_acknowledgements` and `fills` listed
in `not_yet_instrumented`; neither is inferred from the orders that exist.

## Known gaps

The upstream screener and later entry pipeline share workflow and funnel
invocation ids when refresh is part of `WorkflowService.run`; scheduler/manual
refresh has no parent analysis workflow to share. A submission timeout or
`BrokerError` writes an `UNOBSERVED` broker-ack stage
event with a stable order/outcome identity. It records that no broker outcome
was observed through the submission call; it is not counted as an acknowledged
order. The existing `broker_submit_timeout` / `broker_submit_failed` system
events remain available for the detailed error. Both submission and polling
write the same stable UNOBSERVED execution-stage event when the only fill
detail is an order aggregate (or no usable detail); it is never counted as an
execution. Order policy, risk thresholds and approval semantics are unchanged.

## Paper database coverage checkpoint — 2026-10-18

In the 90-day paper window, 10 distinct submitted orders had broker-ack funnel
events, and all 21 persisted executions marked `fill_source=broker_execution`
matched one explicit broker-execution event. The other 520 execution rows had
no fill-source marker or broker execution id, so they cannot be retroactively
represented as detailed broker executions. From the broker-funnel rollout on
2026-10-16 through this checkpoint, all 7 submitted orders had ACK events and
all 21 explicit execution rows matched; no execution-detail UNOBSERVED event
was present. The sample is early forward coverage, not a long-term rate.

The same 90-day report has no upstream screener rows yet. On 2026-10-18 the API
was restarted on checkout `f6bbf51`; health and the new report shape were
verified, but no refresh was triggered during that smoke check. Actual
population coverage still needs a later allowed refresh. An absent input event
is reported as UNOBSERVED, not as a measured population of zero.
