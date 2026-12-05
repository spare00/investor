# Simulation Framework

## Runner

`MultiDaySimulationRunner` — deterministic multi-day scenarios using `MockBroker` + `FakeLLM`. No real broker or external LLM calls.

## Scenarios

`bull-market`, `bear-market`, `sideways`, `volatility-shock`, `provider-outage`, `broker-outage`, `emergency-stop`, `drawdown`, `early-close`

## API / CLI

| Command | Description |
|---------|-------------|
| `POST /simulations/run` | Start run |
| `GET /simulations` | List persisted runs |
| `GET /simulations/{id}` | Detail |
| `POST /simulations/{id}/cancel` | Mark cancelled |
| `python -m app.cli simulation run --scenario bull-market --days 5` | CLI |
| `python -m app.cli simulation report --id <uuid>` | Report |

## Persistence

`simulation_runs` table via `SimulationRunRecord`.

## Limitations

- Synthetic price paths, not historical replay
- Agent pipeline not fully replayed per day (LLM stub only)
- `ENABLE_LONG_RUNNING_SIMULATION=false` caps days at 30
- Cancel only updates DB status; no in-flight thread to interrupt

### Short-book paper support cohort

The paper runtime enables this experiment with `PAPER_SHORT_SUPPORT=true`.
The per-entry route check requires one matching IBKR paper account. An eligible
flat-symbol BUY uses the lowest regular-hours low from the previous five
exchange sessions. Missing bars skip that entry. The simulation comparison is
available through `python -m app.cli simulation compare-short-stops --fixture
tests/simulation/short_stop_example.json`.

Use these read-only PostgreSQL queries on the running application's database.
Orders and positions have different denominators. An unfilled order has no
realized outcome. Review execution-derived close records for P&L.

```sql
SELECT status, count(*) FROM orders
WHERE raw_payload->>'initial_stop_strategy' = 'prior_5_session_low_v1'
GROUP BY status;

SELECT venue, currency, status, count(*) FROM position_lifecycles
WHERE exit_policy->>'initial_stop_strategy' = 'prior_5_session_low_v1'
GROUP BY venue, currency, status;
```
