# Portfolio Metrics

## Canonical valuation

`PortfolioValuationRecord` (`portfolio_valuations`) is the canonical store for mark-to-market snapshots. The raw `PortfolioSnapshot` remains the broker evidence payload; every newly accepted broker snapshot writes its matching canonical valuation in the same database transaction.

Fields include cash, long/short market value, gross/net exposure, equity, buying power, daily PnL components, benchmark_values JSON, and source_snapshot_ids for audit.

Raw broker cash evidence is stored separately in `account_currency_balance_snapshots`: account reference, currency, source tag, raw value, broker timestamp (when supplied), collection timestamp, and the source portfolio snapshot. Actual `CashBalance` currency rows—including negative balances—are preserved. A `TotalCashValue` row is recorded only as an explicitly flagged aggregate fallback when the broker did not supply currency rows.

Performance returns, risk metrics, and drawdowns use the final mark of each completed operator-local day. Intraday observations remain available to the equity chart and are reported separately; the current local day is excluded from daily metrics until a session-close policy verifies it.

Runtime relative-performance calculations use only persisted `benchmark_snapshots`; the development fixture series is never used by `PerformanceService`. If an aligned real series is unavailable, excess return, alpha, and related values remain unavailable rather than being replaced with a different period's data.

`app.performance.nav_reconciliation` is the P0 NAV decomposition boundary. It accepts only amounts already converted into one reporting currency and records every absent component as `MISSING`; the difference between NAV movement and observed components remains an `unattributed_residual`, never an implied zero.

Unique key: `(portfolio_id, as_of, valuation_kind)`.

## Current behavior

- `GET /performance/portfolio` and the performance equity curve prefer canonical `PortfolioValuationRecord` rows
- The latest raw `PortfolioSnapshot` is consulted only to show position detail referenced by the canonical row
- Legacy `PortfolioSnapshot` / `DailyPerformance` rows are fallback-only when a canonical series is unavailable
- `build_portfolio_valuation()` is pure/deterministic

## Limitations

- Historical legacy rows are not silently backfilled or mixed into a canonical series. A future reaggregation must record its source range and calculation version.
- Buying power and net liquidation value default from snapshot payload when broker fields absent
- No intraday sub-minute valuation series
