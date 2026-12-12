# Dashboard (Phase 7)

## Access

- `GET /dashboard` — static HTML (read-only)
- `GET /dashboard/summary` — overview JSON (existing)

## Tabs

| Tab | Data sources | UI |
|-----|----------------|-----|
| Overview | `/dashboard/summary`, `/performance/cash-sleeve-targets` | Session, portfolio, **capital deployment vs policy (cash 20% aim / 10% floor, sleeves 20% ±5pp)**, risk, CIO, **recent IBKR news**, positions/orders, jobs, compact universe + ops strip (hard/force/alerts) |
| Office | `/dashboard/summary`, `GET /dashboard/office-gossip` | Idle wander vs live-job sit/type. Staff speak short role-thoughts from the live book (local LLM, skipped while the committee holds the GPU; deterministic fallback otherwise) |
| Briefing | `/dashboard/briefing`, `/dashboard/picks` | Daily CIO briefing **plus the pick ledger** (selected vs rejected, one line each) |
| Performance | `/performance/*` | NAV / **ex-FX NAV and FX rate from `/performance/equity-curve` (endpoint decomposition: total vs ex-FX vs FX+rest)**, returns / risk / drawdown / trades |
| Agents | `/performance/agents`, `/calibration`, `/decisions` | Attribution KPIs, horizon/agent slices, decision evals with `summary.by_horizon` |
| Operations | `/dashboard/summary` + `/operations/*` | Monitor, force-close, settlement/recon/overnight, recovery, alerts, LLM budget, universe horizons, ops KPIs |
| Audit | `/status`, `/health`, `/decisions` | Status pills, risk caps, decision audit table |

Overview and the top strip show **US equity session phase** (`REGULAR`, `PREMARKET`, `AFTER_HOURS`, …) from `MarketCalendarService` via `market_status.us_session`, plus operator trading controls and daily workflow state when present. `session_jobs` lists DB-planned daily jobs (not only APScheduler pollers in `next_jobs`) and a **Took** column (wall seconds when `started_at`/`completed_at` exist).

`committee_watch` on `/dashboard/summary` compares the last `intraday_eval` wall time to the 8-minute job cap, counts `job_action_timeout` failures this session, and shows watchlist/focus size. Overview renders it under Market Sessions; Operations repeats recent evals under LLM Budget. Token/A$ bars remain OpenAI counters — **monitor only** when `LLM_RUNTIME=local`. See [operations_runbook.md](operations_runbook.md#committee-wall-time-watch).

Each non-Overview panel keeps a collapsed **Raw JSON** details block for debugging.

## Timestamps (GUI)

Storage stays UTC. The dashboard **never shows UTC**.

| Clock | Zone | Used for |
|-------|------|----------|
| **ET** | `America/New_York` | Market session, jobs, settlement/recon/closing, news, performance as-of, decision evals |
| **BNE** | `Australia/Brisbane` | Ops logs, alerts, errors, recovery, LLM budget day/month roll, universe focus, agent-run stamps |

LLM daily/monthly budget counters roll at **BNE midnight** (`OPERATOR_TIMEZONE`); storage timestamps remain UTC.

## Money display

Storage stays UTC; the dashboard **never shows UTC**. Money renders in the
account's base currency (`A$` for AUD, per-row `US$` for USD positions) —
there is no bare `$`. The equity chart is a percent-trend view: USD ETF
prices are restated into AUD at the dated broker FX rate (frozen at the
window's first dated print where evidence is older than 2026-10), the ex-FX
NAV series and the USD→AUD rate are overlaid, and the window decomposition
(total / ex-FX / FX+rest) appears as chips under the total.
The overview day figure is the measured NAV move since the first mark of the
UTC day (labelled `Today (UTC)`); broker-reported daily PnL is only shown
when the broker supplied it.

## Data-integrity labels

- **Performance → Returns** carries an *unverified* banner whenever TWR /
  flow-adjusted metrics lack statement reconciliation, and the `NAV (unadj.)`
  card is the diagnostic number.
- **Performance → Trade Metrics** leads with the ledger badge
  (`execution_fifo`), unknown-basis close count, and *no dividend / split /
  FX / cash-transfer* pills: per-currency books that are never mixed.
- Overview's universe section stays a summary; outcomes, paused names and
  the full roster live on the Operations tab.

## Safety

- **DEV ONLY** banner when `env` is development/test or live trading is blocked
- No credentials, full account IDs, or Live enable button
- `DASHBOARD_READ_ONLY=true` by default
- Workflow buttons (Premarket, Intraday, Emergency Stop) remain — they do not create arbitrary orders from the Performance tab

## Not supported

- Authentication / RBAC
- Embedded Prometheus graphs (use `/metrics` scrape target)
