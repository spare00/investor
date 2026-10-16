# Reconciliation

`ReconciliationService` compares local open orders to broker open orders and records `broker_reconciliation_runs` with result:

`IN_SYNC` | `MINOR_DRIFT` | `MATERIAL_DRIFT` | `BROKER_UNAVAILABLE` | `LOCAL_STATE_INVALID`

Material drift should block new risk-taking (operator review). Broker is source of truth for positions; local history is not blindly overwritten — issues are append-only events.

Triggers: `ON_DEMAND`, `SCHEDULED` (APScheduler when `ENABLE_SCHEDULER` and broker connection/orders are on), startup/recovery hooks, CLI `execution reconcile`, `POST /execution/reconcile`.

Cadence: `BROKER_RECONCILIATION_INTERVAL_SECONDS` (default 60, min 30). Scheduled runs poll order status (`BrokerUpdateProcessor`), then soft-sync positions via `PositionManager` (which also upserts `position_lifecycles`).

This service compares *open orders* and can adopt or close rows. It does not check whether persisted broker holdings match `positions`, whether each holding has its own working protective order, or whether a negative foreign currency balance is backed by raw per-currency evidence. Those three comparisons are the read-only monitor in `docs/reconciliation_monitor.md` (`GET /execution/reconciliation/monitor`), which persists diagnostics only and never mutates broker or order state.
