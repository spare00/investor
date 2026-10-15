# Portfolio Metrics

## Canonical valuation

`PortfolioValuationRecord` (`portfolio_valuations`) is the canonical store for mark-to-market snapshots. The raw `PortfolioSnapshot` remains the broker evidence payload; every newly accepted broker snapshot writes its matching canonical valuation in the same database transaction.

Fields include cash, long/short market value, gross/net exposure, equity, buying power, daily PnL components, benchmark_values JSON, and source_snapshot_ids for audit.

Raw broker cash evidence is stored separately in `account_currency_balance_snapshots`: account reference, currency, source tag, raw value, broker timestamp (when supplied), collection timestamp, and the source portfolio snapshot. Actual `CashBalance` currency rows—including negative balances—are preserved. A `TotalCashValue` row is recorded only as an explicitly flagged aggregate fallback when the broker did not supply currency rows.

Performance returns, risk metrics, and drawdowns use completed market sessions. For each session date in the union of enabled US/AU calendars, the cutoff is the latest regular close among venues trading that date. The last actual NAV observed in the following 30 minutes is selected only once that window has finished. Holidays, DST and early closes come from XNYS/XASX calendars. No pre-close or later-session observation is substituted. This is a combined account observation, not simultaneous per-venue EOD marks. `session_quality` names missing/in-progress dates, calendars, cutoffs and actual observation times. The window is configurable with `PERFORMANCE_CLOSE_WINDOW_MINUTES` (1–360, default 30). Unchanged accounts still write a valuation heartbeat at `PERFORMANCE_SNAPSHOT_MAX_GAP_SECONDS` (30–1800, default 300).

CAGR uses the timestamps of the first and last completed session observations, rather than the requested query window. Fewer than two distinct daily observations leave CAGR unavailable. The risk response includes `observed_start`, `observed_end` and observation counts. `max_drawdown` remains the completed-session measure; `intraday_max_drawdown` uses all available raw broker observations, including the current day. The drawdown endpoint also reports `intraday_current_drawdown`. Intraday fields are sampled raw NAV drawdowns, rather than continuous extremes; daily flow-adjusted measurement is described below. A sufficiently observed non-decreasing curve has zero maximum drawdown.

Runtime relative-performance calculations use only persisted `benchmark_snapshots`; the development fixture series is never used by `PerformanceService`. If an aligned real series is unavailable, excess return, alpha, and related values remain unavailable rather than being replaced with a different period's data.

Benchmark levels must exist on every portfolio endpoint date, including the opening anchor. Returns are calculated between those matched endpoints: a Friday-to-Tuesday portfolio move is compared with the Friday-to-Tuesday benchmark move. Missing endpoints remain unavailable without filling, and the reported period return excludes loaded history outside the portfolio endpoints. Persisted rows marked `fixture` are excluded, as are series mixing total-return-index, adjusted-close and raw-price units. This date alignment does not establish simultaneous US/AU closing prices. Runtime benchmarks additionally require AUD conversion and total-return provenance as described in `benchmark_evidence.md`. Annualized volatility, Sharpe, Sortino, alpha, tracking error, information ratio and excess return are unavailable when an internal union-session mark is missing. The 252-session annualization convention remains explicit in metric metadata. Nonannualized cumulative comparisons and elapsed-period CAGR can still be reported over known endpoints. Exact external-flow-adjusted TWR is provided only with the verified coverage described below. Benchmark matching uses the calendar session label even when the observed NAV timestamp is UTC Saturday, and never uses a quote later than its associated NAV endpoint.

`app.performance.nav_reconciliation` is the P0 NAV decomposition boundary. It accepts only amounts already converted into one reporting currency and records every absent component as `MISSING`; the difference between NAV movement and observed components remains an `unattributed_residual`, never an implied zero.

`GET /performance/nav-reconciliation?period_start=<offset-datetime>&period_end=<offset-datetime>` reads adjacent raw broker snapshots (bounded to 500 by default, maximum 5,000; truncation is explicit). It requires matching account identity and AUD-denominated broker NAV. With versioned raw `CashBalance` and `ExchangeRate` evidence it reports cash FX using opening currency balances times the change in the broker's rates to AUD; negative balances are retained. The source IDs, period and rates are included. Missing or legacy aggregate-only evidence remains missing. This opening-exposure convention leaves FX effects of intraperiod cash movements in the residual; it does not reconstruct trades, interest, dividends, fees or external flows from their absence. Zero positions at both endpoints do not prove zero intraperiod activity. The endpoint is read-only and never subtracts costs from broker NAV again.

Unique key: `(portfolio_id, as_of, valuation_kind)`.

## Cash-flow evidence in runtime reports

The returns, risk, drawdown and NAV reconciliation endpoints resolve one covering statement with a matching redacted account, paper/live environment and AUD base currency. Available-at timestamps and normalized checksums are verified; conflicting coverage is unavailable unless `evidence_checksum` explicitly selects one record. Without verified external-flow coverage, `time_weighted_return` is unavailable and `unadjusted_nav_return` is reported separately. Relative/risk metrics based on those unadjusted observations are flagged `UNRELIABLE`, not verified investment performance.

With pre-flow NAV and actual historical conversion evidence, daily returns use exact subperiod TWR, CAGR uses that adjusted growth, and daily drawdowns use a unitized TWR curve. Intraday NAV drawdown remains a raw sampled account-value diagnostic. Statement components must declare `DISJOINT_NAV_COMPONENTS`; period PnL/FX needs explicit measurement bounds and cannot be assigned to shorter intervals. See `accounting_evidence.md` for the import contract. Calculation version: 1.5.0.

## Current behavior

- `GET /performance/portfolio` and the performance equity curve prefer canonical `PortfolioValuationRecord` rows
- The latest raw `PortfolioSnapshot` is consulted only to show position detail referenced by the canonical row
- Legacy `PortfolioSnapshot` / `DailyPerformance` rows are fallback-only when a canonical series is unavailable
- `build_portfolio_valuation()` is pure/deterministic

## Limitations

- Historical legacy rows are not silently backfilled or mixed into a canonical series. Explicit coverage repair is available as described below; it records its source range and calculation version.
- Buying power and net liquidation value default from snapshot payload when broker fields absent
- No intraday sub-minute valuation series

## Explicit historical coverage repair

Run `PYTHONPATH=. .venv/bin/python scripts/reaggregate_valuations.py --start 2026-08-10T00:00:00+00:00 --end 2026-10-14T23:59:59+00:00 --database-url "$REAGGREGATION_DATABASE_URL"` to inspect a deliberately selected database. The URL is required; ambient application configuration is not used. Both bounds are inclusive and require timezone offsets.

The default is read-only. Save its JSON output to preserve bounds, calculation version, timestamps, counts and source snapshot evidence. Add `--apply` to commit missing canonical rows only. Existing canonical rows remain unchanged, and repeating a completed repair writes nothing. A write failure rolls back the entire transaction. Run repairs without a concurrent writer to the same historical range.

Loads are capped at 5,000 source/canonical rows; `truncated: true` means counts are incomplete. Applying a truncated scan is rejected: narrow the time range or explicitly increase `--max-source-rows`. Evidence defaults to 200 rows; `--evidence-limit` controls that separate JSON limit.

This repairs canonical valuation coverage from raw broker NAV. It does not recover missing broker snapshots, attribute NAV changes, reconstruct fees or convert position values to AUD. The inherited zero-valued component fields remain unattributed (`BROKER_EQUITY_UNATTRIBUTED`), not observed zeros. Full backlog 08 and P0 completion still require data validation and the remaining calculation work.

## Verified benchmark basis

Operational relative metrics require persisted `BenchmarkEvidencePoint` provenance declaring reinvested total returns, stable provider/series units, same-mark historical FX and AUD wealth levels. Native price or unverified adjusted-close rows remain unavailable. Source hashes and point checksums are exposed. Unknown portfolio currency disables relative metrics. Existing equity chart native price lines are a separate market-price diagnostic; The dashboard labels these as an unadjusted NAV/native-price diagnostic, shows each first available observation as its own base, and excludes them from verified relative performance. NAV can include external flows and native prices exclude AUD FX and reinvested distributions. The three comparison portfolios and full confidence presentation remain under backlog 32. See `benchmark_evidence.md` for validation-only and explicit import commands.


### Persisted recalculation results

`POST /performance/recalculate` stores the full JSON result, schema version, calculation cutoff, actual effective end, calculation code/config identity, observed equity count and completed-session gap ratio. `GET /performance/runs/{run_id}` reads that exact result without running calculations; legacy metadata-only rows explicitly have no recoverable result. Different intraday bounds, benchmarks and risk-free rates have separate in-process identities.

Each service instance captures one aware `analysis_as_of`. Session completion, statement availability and benchmark availability use that same clock. Account valuation queries respect both the requested end and that cutoff, so a historical summary cannot silently show today's balance. Started/completed timestamps remain actual execution wall time. The API response uses the same serialization as storage.

This is durable result retention, not a frozen-input replay. Database revision history, exact extraction SQL and an immutable full input export are not yet captured. The result declares `NOT_CAPTURED` and does not promise repeatable-read isolation in a caller-owned transaction. Calculation runtime paper/live mode is separate from historical broker environment, which comes from verified source identity or is `UNVERIFIED`. An unmeasured estimate ratio remains null with `NOT_MEASURED`, rather than a fabricated zero. Non-API callers must explicitly persist results; they do not acquire an automatic commit.

### Sampled intraday capital use

`GET /performance/exposure-usage?period_start=...&period_end=...` reports time-weighted gross exposure and cash over verified, fresh inventory intervals. Required aware UTC bounds are inclusive for observations; integrated duration is `[start,end)`. A prior mark is usable only inside `max_observation_age_seconds` (default 300, maximum 1800); the API caps the end at actual current time. AUD inventory must reconcile to NAV with known account/environment and actual dated foreign FX. Unmodeled borrowing, shorts, ambiguous simultaneous marks and unverified inventory leave time unknown.

The observed-time average always accompanies covered/unknown seconds and coverage ratio. It is not a full-window average when coverage is partial, and the maximum is a sampled maximum. A final zero position does not imply no intraday use. The 20% cash reference is an analysis target, not evidence of historical execution settings; duration above it does not trigger orders. Fill notional and new risk are explicitly `NOT_MEASURED` until connected. The bounded query rejects excess rows instead of silently returning a biased truncated period. This report neither forecasts returns nor changes allocation.
