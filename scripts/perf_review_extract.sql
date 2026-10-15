-- Read-only performance extract for market-relative review.
-- Run: psql "$DATABASE_URL" -X -A -F'|' -P pager=off -f scripts/perf_review_extract.sql
SET default_transaction_read_only = on;
\timing off

\echo ===== 01_table_spans =====
SELECT 'portfolio_valuations' AS t, count(*) AS n, min(as_of)::date AS first, max(as_of)::date AS last FROM portfolio_valuations
UNION ALL SELECT 'portfolio_snapshots', count(*), min(as_of)::date, max(as_of)::date FROM portfolio_snapshots
UNION ALL SELECT 'daily_performance', count(*), min(trade_date)::date, max(trade_date)::date FROM daily_performance
UNION ALL SELECT 'method_trials', count(*), min(opened_at)::date, max(opened_at)::date FROM method_trials
UNION ALL SELECT 'position_lifecycles', count(*), min(created_at)::date, max(created_at)::date FROM position_lifecycles
UNION ALL SELECT 'executions', count(*), min(executed_at)::date, max(executed_at)::date FROM executions
UNION ALL SELECT 'orders', count(*), min(created_at)::date, max(created_at)::date FROM orders
UNION ALL SELECT 'market_snapshots', count(*), min(as_of)::date, max(as_of)::date FROM market_snapshots
UNION ALL SELECT 'benchmark_snapshots', count(*), min(as_of)::date, max(as_of)::date FROM benchmark_snapshots
UNION ALL SELECT 'trade_pnl', count(*), min(created_at)::date, max(created_at)::date FROM trade_pnl;

\echo ===== 02_equity_daily (portfolio_valuations, last row per day) =====
SELECT DISTINCT ON (portfolio_id, as_of::date)
       portfolio_id, as_of::date AS d, valuation_kind,
       round(equity::numeric,2) AS equity,
       round(cash::numeric,2) AS cash,
       round(long_market_value::numeric,2) AS long_mv,
       round(short_market_value::numeric,2) AS short_mv,
       round(gross_exposure::numeric,2) AS gross_exp,
       round(net_exposure::numeric,2) AS net_exp,
       round(realized_pl_day::numeric,2) AS realized_day,
       round(unrealized_pl::numeric,2) AS unrealized,
       round(fees_day::numeric,2) AS fees_day
FROM portfolio_valuations
ORDER BY portfolio_id, as_of::date, as_of DESC;

\echo ===== 03_snapshots_daily (portfolio_snapshots, last row per day) =====
SELECT DISTINCT ON (as_of::date)
       as_of::date AS d,
       round(equity::numeric,2) AS equity,
       round(cash::numeric,2) AS cash,
       round((cash_pct)::numeric,4) AS cash_pct,
       round((gross_exposure_pct)::numeric,4) AS gross_pct,
       round((daily_pnl_pct)::numeric,5) AS daily_pnl_pct,
       round((drawdown_pct)::numeric,4) AS dd_pct,
       open_positions
FROM portfolio_snapshots
ORDER BY as_of::date, as_of DESC;

\echo ===== 04_daily_performance =====
SELECT trade_date, round(starting_equity::numeric,2) AS start_eq, round(ending_equity::numeric,2) AS end_eq,
       round(pnl::numeric,2) AS pnl, round(pnl_pct::numeric,5) AS pnl_pct,
       trades_count, wins, losses, round(max_drawdown_pct::numeric,4) AS max_dd
FROM daily_performance ORDER BY trade_date;

\echo ===== 05_benchmark_daily (market_snapshots last per symbol per day) =====
SELECT DISTINCT ON (symbol, as_of::date)
       symbol, as_of::date AS d, round(last::numeric,4) AS last, round(vix::numeric,2) AS vix
FROM market_snapshots
WHERE upper(symbol) IN ('SPY','QQQ','IWM','DIA','VAS','IOZ','NDQ','JPEQ','VTI','XJO','^GSPC','^AXJO')
ORDER BY symbol, as_of::date, as_of DESC;

\echo ===== 06_vix_daily =====
SELECT DISTINCT ON (as_of::date) as_of::date AS d, round(vix::numeric,2) AS vix
FROM market_snapshots WHERE vix IS NOT NULL ORDER BY as_of::date, as_of DESC;

\echo ===== 07_trials_by_month_horizon_ccy =====
SELECT to_char(closed_at,'YYYY-MM') AS ym, coalesce(horizon,'?') AS horizon, coalesce(currency,'?') AS ccy,
       count(*) AS n,
       count(*) FILTER (WHERE gross_pnl > 0) AS wins,
       round(sum(gross_pnl)::numeric,2) AS gross_pnl,
       round(sum(coalesce(fee,0))::numeric,2) AS fees,
       round(avg(holding_minutes)::numeric,1) AS avg_hold_min,
       round(avg(gross_pnl)::numeric,2) AS avg_pnl,
       round((sum(gross_pnl) FILTER (WHERE gross_pnl>0))::numeric,2) AS gross_win,
       round((sum(gross_pnl) FILTER (WHERE gross_pnl<0))::numeric,2) AS gross_loss
FROM method_trials WHERE status='closed' AND closed_at IS NOT NULL
GROUP BY 1,2,3 ORDER BY 1,2,3;

\echo ===== 08_trials_by_strategy =====
SELECT coalesce(strategy_id,'?') AS strategy, coalesce(entry_reason,'?') AS entry_reason, coalesce(currency,'?') AS ccy,
       count(*) AS n, count(*) FILTER (WHERE gross_pnl>0) AS wins,
       round(sum(gross_pnl)::numeric,2) AS gross_pnl, round(avg(holding_minutes)::numeric,1) AS avg_hold_min,
       count(*) FILTER (WHERE counts_for_method) AS counted
FROM method_trials WHERE status='closed'
GROUP BY 1,2,3 HAVING count(*) >= 2 ORDER BY 6 ASC LIMIT 60;

\echo ===== 09_trials_verdicts =====
SELECT coalesce(execution_verdict,'?') AS exec_v, coalesce(strategy_verdict,'?') AS strat_v, coalesce(cause,'?') AS cause,
       count(*) AS n, round(sum(gross_pnl)::numeric,2) AS gross_pnl
FROM method_trials WHERE status='closed' GROUP BY 1,2,3 ORDER BY 4 DESC LIMIT 40;

\echo ===== 10_lifecycles_by_month_venue =====
SELECT to_char(closed_at,'YYYY-MM') AS ym, venue, coalesce(currency,'?') AS ccy, count(*) AS n,
       count(*) FILTER (WHERE realized_pl>0) AS wins,
       round(sum(realized_pl)::numeric,2) AS realized,
       round(avg(EXTRACT(epoch FROM (closed_at-opened_at))/60)::numeric,1) AS avg_hold_min
FROM position_lifecycles WHERE closed_at IS NOT NULL GROUP BY 1,2,3 ORDER BY 1,2,3;

\echo ===== 11_exec_activity_by_day =====
SELECT executed_at::date AS d, count(*) AS fills, count(DISTINCT symbol) AS symbols,
       round(sum(abs(qty*price))::numeric,0) AS notional
FROM executions GROUP BY 1 ORDER BY 1;

\echo ===== 12_open_positions =====
SELECT symbol, venue, coalesce(currency,'?') AS ccy, round(quantity::numeric,2) AS qty,
       round(avg_entry_price::numeric,4) AS avg_px, round(market_value::numeric,2) AS mv,
       round(unrealized_pnl::numeric,2) AS upl, stop_loss, opened_at::date AS opened, as_of
FROM positions WHERE quantity <> 0 ORDER BY abs(market_value) DESC;

\echo ===== 13_orders_recent_status =====
SELECT date_trunc('month', created_at)::date AS ym, side, order_type, status, count(*) AS n
FROM orders GROUP BY 1,2,3,4 ORDER BY 1,5 DESC;

\echo ===== 14_hold_time_buckets =====
SELECT CASE WHEN holding_minutes < 5 THEN 'a_<5m' WHEN holding_minutes < 30 THEN 'b_<30m'
            WHEN holding_minutes < 390 THEN 'c_<1d' WHEN holding_minutes < 3900 THEN 'd_<10d'
            ELSE 'e_10d+' END AS bucket,
       count(*) AS n, count(*) FILTER (WHERE gross_pnl>0) AS wins, round(sum(gross_pnl)::numeric,2) AS pnl
FROM method_trials WHERE status='closed' AND holding_minutes IS NOT NULL GROUP BY 1 ORDER BY 1;

\echo ===== 15_symbol_concentration =====
SELECT symbol, count(*) AS trades, round(sum(gross_pnl)::numeric,2) AS pnl
FROM method_trials WHERE status='closed' GROUP BY 1 ORDER BY 2 DESC LIMIT 25;

\echo ===== 17_cash_by_currency_daily =====
SELECT DISTINCT ON (as_of::date)
       as_of::date AS d,
       payload->>'base_currency' AS base_ccy,
       payload->'cash_by_currency' AS cash_by_ccy,
       round(equity::numeric,2) AS equity
FROM portfolio_snapshots
ORDER BY as_of::date, as_of DESC;

\echo ===== 18_account_start =====
SELECT as_of, round(equity::numeric,2) AS equity, round(cash::numeric,2) AS cash,
       round(cash_pct::numeric,2) AS cash_pct, open_positions
FROM portfolio_snapshots ORDER BY as_of ASC LIMIT 5;

\echo ===== 16_fees_and_pnl_ledger =====
SELECT count(*) AS n, round(sum(gross_realized_pl)::numeric,2) AS gross, round(sum(net_realized_pl)::numeric,2) AS net,
       round(sum(fees)::numeric,2) AS fees, round(sum(estimated_slippage)::numeric,2) AS slippage,
       count(*) FILTER (WHERE conflict_with_broker) AS broker_conflicts
FROM trade_pnl;
