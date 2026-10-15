# Portfolio Metrics

## Canonical valuation

`PortfolioValuationRecord` (`portfolio_valuations`) is the canonical store for mark-to-market snapshots. The raw `PortfolioSnapshot` remains the broker evidence payload; every newly accepted broker snapshot writes its matching canonical valuation in the same database transaction.

Fields include cash, long/short market value, gross/net exposure, equity, buying power, daily PnL components, benchmark_values JSON, and source_snapshot_ids for audit.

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
