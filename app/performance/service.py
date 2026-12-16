"""Performance calculation orchestration — deterministic, no LLM, no strategy mutation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from math import isfinite, prod
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import delete, desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.intraday.fills import load_fill_records
from app.intraday.pnl import reconstruct_fifo
from app.models import (
    AgentEvaluationRecord,
    AgentOutcomeEvaluation,
    AgentReport,
    AgentRun,
    BenchmarkSnapshotRecord,
    CIODecisionRecord,
    DailyPerformance,
    DailyWorkflowRun,
    DecisionEvaluationRecord,
    MarketSnapshot,
    MetricCalculationRun,
    PortfolioSnapshot,
    PortfolioValuationRecord,
    PositionLifecycle,
)
from app.performance.agent_eval import (
    AgentPrediction,
    Direction,
    evaluate_agents,
    evaluate_agents_grouped,
)
from app.performance.benchmark_evidence import validated_aud_point
from app.performance.benchmarks import load_and_align
from app.performance.calibration import calibration_gap, expected_calibration_error
from app.performance.cashflow_returns import flow_adjusted_returns
from app.performance.decision_eval import (
    DecisionAction,
    evaluate_decision,
    summarize_decision_evaluations,
    universe_horizon_for_plan,
)
from app.performance.drawdown import compute_drawdowns, current_drawdown, max_drawdown
from app.performance.evidence_store import interval_statement
from app.performance.execution_quality import compute_execution_quality
from app.performance.fifo_ledger import books_from_ledger
from app.performance.operational import aggregate_operational_kpis
from app.performance.providers import compute_provider_reliability
from app.performance.returns import (
    active_return,
    daily_returns,
    excess_return,
    portfolio_absolute_return,
    time_weighted_return,
)
from app.performance.risk import (
    alpha,
    annualized_volatility,
    beta,
    cagr,
    information_ratio,
    sharpe_ratio,
    sortino_ratio,
    tracking_error,
)
from app.performance.session_marks import completed_session_marks
from app.performance.types import CALCULATION_VERSION, MetricResult, MetricStatus, metric_result
from app.performance.valuation import build_portfolio_valuation, positions_from_snapshot_payload
from app.performance.valuation_store import (
    CANONICAL_PORTFOLIO_ID,
    CANONICAL_VALUATION_KIND,
    snapshot_id_from_valuation,
)

RUN_PAYLOAD_SCHEMA = "performance_run_result"
RUN_PAYLOAD_SCHEMA_VERSION = 2

logger = get_logger(__name__)


def _json_key(key: Any) -> str:
    """JSON object keys must be strings; keep the mapping deterministic."""
    if isinstance(key, str):
        return key
    if isinstance(key, Enum):
        return _json_key(key.value)
    if isinstance(key, (datetime, date, time)):
        return key.isoformat()
    if isinstance(key, UUID):
        return str(key)
    if isinstance(key, tuple):
        return ":".join(_json_key(part) for part in key)
    return str(key)


def _jsonable(value: Any) -> Any:
    """Recursively convert a result tree into JSON-safe primitives.

    Handles nested dataclasses, datetime/date/time, UUID, Enum, Decimal and
    tuple/list/set/dict containers. Non-finite floats become ``None`` because
    NaN/Infinity are not valid JSON and are rejected by jsonb.
    """
    if isinstance(value, Enum):
        return _jsonable(value.value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if isfinite(value) else None
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return _jsonable(float(value))
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in dataclass_fields(value)}
    if isinstance(value, Mapping):
        return {_json_key(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        try:
            ordered = sorted(value)
        except TypeError:
            ordered = list(value)
        return [_jsonable(item) for item in ordered]
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "value"):
        return _jsonable(value.value)
    raise TypeError(f"Unsupported performance result type: {type(value).__name__}")


def run_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    """Durable MetricCalculationRun.payload holding the full recalculate result."""
    return {
        "schema": RUN_PAYLOAD_SCHEMA,
        "schema_version": RUN_PAYLOAD_SCHEMA_VERSION,
        "result": _jsonable(dict(result)),
    }


def calculation_run_record(
    result: Mapping[str, Any], *, period_start: datetime, period_end: datetime
) -> MetricCalculationRun:
    """Build the durable row shared by API and non-API recalculation callers.

    The caller owns the session transaction and commit boundary.
    """
    return MetricCalculationRun(
        id=UUID(str(result["run_id"])),
        metric_scope="portfolio",
        period_start=period_start,
        period_end=period_end,
        started_at=datetime.fromisoformat(str(result["started_at"])),
        completed_at=datetime.fromisoformat(str(result["completed_at"])),
        status=str(result["status"]),
        calculation_version=str(result["calculation_version"]),
        records_processed=int(result.get("records_processed", 0)),
        payload=run_payload(result),
    )


def result_from_run_payload(payload: Any) -> dict[str, Any] | None:
    """Return the stored result, or None when the row predates full persistence."""
    if not isinstance(payload, Mapping):
        return None
    if payload.get("schema") != RUN_PAYLOAD_SCHEMA:
        return None
    if payload.get("schema_version") != RUN_PAYLOAD_SCHEMA_VERSION:
        return None
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return None
    return dict(result)


def _decision_book_venue(
    *,
    payload: dict[str, Any],
    workflow_id: Any,
    wf_venues: dict[Any, str],
    symbol: str | None,
    settings: Settings,
) -> str:
    """Resolve US/AU ops book for a CIO decision row (workflow → payload → symbol)."""
    from app.market.venues import resolve_venue, venue_for_symbol

    raw = payload.get("venue") or payload.get("book_venue")
    if raw:
        v = str(raw).upper()
        if v in {"US", "AU"}:
            return v
    if workflow_id is not None and workflow_id in wf_venues:
        return wf_venues[workflow_id]
    if symbol:
        return venue_for_symbol(symbol, settings).value
    return resolve_venue(settings).value


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _annualization_guard(metric: MetricResult, metadata: dict[str, Any]) -> MetricResult:
    if metadata["annualization_blocked_by"]:
        return replace(
            metric,
            value=None,
            status=MetricStatus.UNAVAILABLE,
            data_quality="missing_completed_sessions_inside_observed_span",
        )
    return metric


def _unitized_curve(
    curve: list[tuple[datetime, float]], adjusted: Any
) -> list[tuple[datetime, float]]:
    if not adjusted:
        return curve
    unit = 100.0
    result = [(curve[0][0], unit)]
    for at, value in adjusted:
        unit *= 1.0 + value
        result.append((at, unit))
    return result


def _unverified_flow_metric(metric: MetricResult, reason: str) -> MetricResult:
    if metric.status == MetricStatus.AVAILABLE:
        return replace(metric, status=MetricStatus.UNRELIABLE, data_quality=reason)
    return metric


def _benchmark_for_venue(venue: str, settings: Settings) -> str:
    if str(venue).upper() == "AU":
        return str(settings.primary_benchmark_au or "VAS").upper()
    return str(settings.primary_benchmark or "SPY").upper()


class PerformanceService:
    """Deterministic performance engine. Never auto-applies results to strategy."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings | None = None,
        analysis_as_of: datetime | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or get_settings()
        cutoff = analysis_as_of if analysis_as_of is not None else datetime.now(UTC)
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError("analysis_as_of requires a timezone")
        self.analysis_as_of = cutoff.astimezone(UTC)
        self._last_run: dict[str, Any] | None = None
        self._runs_by_key: dict[str, dict[str, Any]] = {}

    def _period_key(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        benchmark_name: str,
        risk_free_rate: float,
    ) -> str:
        """Full UTC bounds plus the inputs that change the numbers.

        Date-only bounds collided for two same-day windows, and ignoring the
        benchmark / risk-free rate handed back a result computed from other
        inputs.
        """
        return "|".join(
            (
                _as_utc(period_start).isoformat(),
                _as_utc(period_end).isoformat(),
                str(benchmark_name or "").upper(),
                repr(float(risk_free_rate or 0.0)),
            )
        )

    def last_run_for_period(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        benchmark_name: str = "SPY",
        risk_free_rate: float = 0.0,
    ) -> dict[str, Any] | None:
        """In-process cache lookup. Defaults mirror :meth:`recalculate`."""
        return self._runs_by_key.get(
            self._period_key(
                period_start,
                period_end,
                benchmark_name=benchmark_name,
                risk_free_rate=risk_free_rate,
            )
        )

    async def recalculate(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        benchmark_name: str = "SPY",
        risk_free_rate: float = 0.0,
    ) -> dict[str, Any]:
        from app.performance.reaggregation import validate_bounds

        period_start, requested_end = validate_bounds(period_start, period_end)
        period_end = min(requested_end, self.analysis_as_of)
        if period_start > period_end:
            raise ValueError("period_start is after analysis_as_of")
        run = {
            "run_id": str(uuid4()),
            "analysis_as_of": self.analysis_as_of.isoformat(),
            "effective_period_end": period_end.isoformat(),
            "requested_period_end": requested_end.isoformat(),
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "calculation_version": CALCULATION_VERSION,
            "started_at": datetime.now(UTC).isoformat(),
            "benchmark": benchmark_name,
            "risk_free_rate": risk_free_rate,
            "status": "completed",
        }
        run["portfolio_summary"] = await self.portfolio_summary(
            period_start, period_end, benchmark_name=benchmark_name
        )
        run["returns"] = await self.returns_summary(
            period_start, period_end, benchmark_name=benchmark_name
        )
        run["risk"] = await self.risk_summary(
            period_start, period_end, benchmark_name=benchmark_name, risk_free_rate=risk_free_rate
        )
        run["drawdowns"] = await self.drawdowns(period_start, period_end)
        run["trades"] = await self.trade_metrics(period_start, period_end)
        run["completed_at"] = datetime.now(UTC).isoformat()
        run["reproducibility"] = self._run_context(run)
        run["records_processed"] = run["portfolio_summary"].get("equity_points", 0)
        self._last_run = run
        self._runs_by_key[
            self._period_key(
                period_start,
                requested_end,
                benchmark_name=benchmark_name,
                risk_free_rate=risk_free_rate,
            )
        ] = run
        return run

    def _run_context(self, run: dict[str, Any]) -> dict[str, Any]:
        """Disclose available evidence without asserting a frozen database replay."""
        import hashlib
        import json

        from app.performance.entry_provenance import code_sha

        config = _jsonable(
            {
                name: getattr(self.settings, name)
                for name in (
                    "enabled_venues",
                    "performance_close_window_minutes",
                    "operator_timezone",
                    "primary_benchmark",
                    "primary_benchmark_au",
                    "position_lot_method",
                )
            }
        )
        digest = hashlib.sha256(
            json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        returns = run.get("returns") or {}
        session_quality = returns.get("session_quality") or {}
        selected = session_quality.get("selected_count", 0)
        missing = len(session_quality.get("missing_session_dates", []))
        expected = selected + missing
        flow = returns.get("external_flow_adjustment") or {}
        return {
            "analysis_as_of": self.analysis_as_of.isoformat(),
            "code_sha": code_sha(),
            "code_identity_note": "calculation process identity; not historical deployment proof",
            "calculation_config": config,
            "calculation_config_sha256": digest,
            "calculation_runtime_mode": str(self.settings.trading_mode.value),
            "historical_broker_environment": flow.get("broker_environment") or "UNVERIFIED",
            "session_expected_completed": expected,
            "session_selected": selected,
            "session_missing": missing,
            "session_missing_ratio": missing / expected if expected else None,
            "estimate_ratio": None,
            "estimate_ratio_status": "NOT_MEASURED",
            "fixed_input_replay": "NOT_CAPTURED",
            "database_snapshot_isolation": "CALLER_TRANSACTION_NOT_GUARANTEED",
            "as_of_semantics": "availability gate; historical database revisions not restored",
            "record_count_scope": "selected_equity_marks",
        }

    async def _equity_curve(
        self, period_start: datetime, period_end: datetime
    ) -> list[tuple[datetime, float]]:
        period_end = min(_as_utc(period_end), self.analysis_as_of)
        canonical = await self.session.execute(
            select(PortfolioValuationRecord)
            .where(PortfolioValuationRecord.portfolio_id == CANONICAL_PORTFOLIO_ID)
            .where(PortfolioValuationRecord.valuation_kind == CANONICAL_VALUATION_KIND)
            .where(PortfolioValuationRecord.as_of >= period_start)
            .where(PortfolioValuationRecord.as_of <= period_end)
            .order_by(PortfolioValuationRecord.as_of)
        )
        valuations = list(canonical.scalars().all())
        if valuations:
            return [(row.as_of, row.equity) for row in valuations]
        result = await self.session.execute(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.as_of >= period_start)
            .where(PortfolioSnapshot.as_of <= period_end)
            .order_by(PortfolioSnapshot.as_of)
        )
        snaps = list(result.scalars().all())
        if snaps:
            return [(s.as_of, s.equity) for s in snaps]
        result = await self.session.execute(
            select(DailyPerformance).order_by(DailyPerformance.trade_date)
        )
        daily = list(result.scalars().all())
        start_utc = _as_utc(period_start)
        end_utc = _as_utc(period_end)
        curve: list[tuple[datetime, float]] = []
        for d in daily:
            dt = _as_utc(datetime.fromisoformat(d.trade_date))
            if start_utc <= dt <= end_utc:
                curve.append((dt, d.ending_equity))
        return curve

    async def equity_chart(self, period: str) -> dict[str, Any]:
        """Downsampled equity marks for one chart window."""
        from app.performance.equity_chart import (
            CHART_BENCHMARKS,
            chart_window,
            downsample_equity,
            exfx_series,
            prices_at_marks,
            restated_rates,
        )

        now = datetime.now(UTC)
        start, end = chart_window(
            period, now, timezone_name=self.settings.operator_timezone or "Australia/Brisbane"
        )
        snap_count = (
            await self.session.execute(
                select(PortfolioSnapshot.id)
                .where(PortfolioSnapshot.as_of >= start)
                .where(PortfolioSnapshot.as_of <= end)
                .limit(1)
            )
        ).first()
        curve = await self._equity_curve(start, end)
        source = "portfolio_snapshots" if snap_count else ("daily_performance" if curve else "none")
        raw_n = len(curve)
        sampled = downsample_equity(curve, max_points=240)
        fx_rows, usd_rows = await self._fx_and_usd_asset_rows(start, end)
        # Latest dated FX / USD-asset evidence at or before each sample mark.
        rates = prices_at_marks(sampled, fx_rows)
        usd_assets = prices_at_marks(sampled, usd_rows)
        exfx = exfx_series(sampled, usd_assets, rates)
        # Benchmark restatement uses the dated rate where evidence exists and
        # freezes at the first dated rate backward so the lines span the window.
        bench_rates = restated_rates(rates)
        marks = await self._benchmark_marks(start, end, CHART_BENCHMARKS)
        quotes = {
            symbol: prices_at_marks(sampled, marks.get(symbol) or []) for symbol in CHART_BENCHMARKS
        }
        points = []
        for idx, (ts, value) in enumerate(sampled):
            row: dict[str, Any] = {
                "t": _as_utc(ts).isoformat(),
                "equity": round(float(value), 2),
            }
            rate_here = rates[idx]
            if rate_here is not None:
                row["fx_rate"] = round(float(rate_here), 7)
            exfx_here = exfx[idx]
            if exfx_here is not None:
                row["exfx"] = round(float(exfx_here), 2)
            for symbol in CHART_BENCHMARKS:
                price = quotes[symbol][idx]
                if price is None:
                    continue
                key = symbol.lower()
                row[key] = round(float(price), 2)
                row[f"{key}_px"] = round(float(price), 2)
                # Restate the USD quote into AUD at the dated broker rate so
                # the chart compares the account in its own currency; before
                # dated FX evidence the rate freezes at the window's first
                # dated print (disclosed on the chart).
                if bench_rates[idx] is not None:
                    row[f"{key}_aud"] = round(float(price) * float(bench_rates[idx]), 2)
                    row[f"{key}_aud_px"] = row[f"{key}_aud"]
            points.append(row)
        start_eq = points[0]["equity"] if points else None
        end_eq = points[-1]["equity"] if points else None
        change = None
        change_pct = None
        if start_eq is not None and end_eq is not None:
            change = round(end_eq - start_eq, 2)
            if start_eq:
                change_pct = round((end_eq - start_eq) / start_eq, 6)
        benchmarks = []
        for symbol in CHART_BENCHMARKS:
            key = symbol.lower()
            levels = [row[key] for row in points if row.get(key) is not None]
            aud_levels = [row[f"{key}_aud"] for row in points if row.get(f"{key}_aud") is not None]
            if len(levels) < 2 or not levels[0]:
                continue
            entry: dict[str, Any] = {
                "symbol": symbol,
                "currency": "USD",
                "change_pct": round((levels[-1] - levels[0]) / levels[0], 6),
            }
            if len(aud_levels) >= 2 and aud_levels[0]:
                entry["change_pct_aud"] = round((aud_levels[-1] - aud_levels[0]) / aud_levels[0], 6)
            benchmarks.append(entry)
        fx = None
        seen_rates = [r for r in rates if r is not None]
        if seen_rates:
            first_rate = seen_rates[0]
            last_rate = seen_rates[-1]
            fx = {
                "pair": "USD/AUD",
                "start_rate": round(float(first_rate), 7),
                "end_rate": round(float(last_rate), 7),
                "change_pct": round((last_rate - first_rate) / first_rate, 6)
                if first_rate
                else None,
            }
        decomposition = None
        exfx_seen = [v for v in exfx if v is not None]
        if len(exfx_seen) >= 2 and exfx_seen[0]:
            exfx_change_pct = round((exfx_seen[-1] - exfx_seen[0]) / exfx_seen[0], 6)
            total_pct = change_pct if change_pct is not None else 0.0
            decomposition = {
                "basis": "endpoint_exfx_diagnostic",
                "fx_base_rate": fx["start_rate"] if fx else None,
                "nav_change_pct": total_pct,
                "exfx_change_pct": exfx_change_pct,
                # Endpoint convention: everything the NAV moved that the
                # constant-currency view did not — FX repricing plus
                # non-USD-denominated accrual. Not intraperiod attribution.
                "fx_and_rest_pct": round(total_pct - exfx_change_pct, 6),
                "note": (
                    "ex-FX restates the USD leg at the window's first dated "
                    "broker FX rate; marks without dated FX/currency evidence "
                    "are skipped, and intraperiod flows are not attributed"
                ),
            }
        return {
            "period": str(period or "").strip().lower(),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "source": source,
            "raw_points": raw_n,
            "points": points,
            "start_equity": start_eq,
            "end_equity": end_eq,
            "change": change,
            "change_pct": change_pct,
            "benchmarks": benchmarks,
            "fx": fx,
            "decomposition": decomposition,
        }

    async def _fx_and_usd_asset_rows(
        self, start: datetime, end: datetime
    ) -> tuple[list[tuple[datetime, float]], list[tuple[datetime, float]]]:
        """Dated broker FX rate and USD-asset totals per snapshot, in window.

        Scalar extraction stays in Postgres: payload bodies never cross the
        wire. Pre-2026-10 snapshots carry no dated evidence and yield NULL —
        later marks fall back naturally via the latest-at-or-before alignment.
        """
        sql = text(
            """
            SELECT as_of,
                   COALESCE(
                       (payload->'account'->'cash_by_currency'->>'USD')::numeric,
                       0
                   )
                   + COALESCE((
                       SELECT sum((pos->>'market_value')::numeric)
                       FROM jsonb_array_elements(payload->'positions') pos
                       WHERE pos->>'currency' = 'USD'
                   ), 0) AS usd_assets,
                   (
                       SELECT (rate_row->>'value')::numeric
                       FROM jsonb_array_elements(payload->'account'->'raw_account_values') rate_row
                       WHERE rate_row->>'tag' = 'ExchangeRate'
                         AND rate_row->>'currency' = 'USD'
                       LIMIT 1
                   ) AS rate
            FROM portfolio_snapshots
            WHERE as_of >= :start AND as_of <= :end
            ORDER BY as_of
            """
        )
        try:
            result = await self.session.execute(sql, {"start": _as_utc(start), "end": _as_utc(end)})
        except Exception:  # noqa: BLE001 — FX anatomy is diagnostic, never fatal
            logger.exception("equity_chart_fx_rows_failed")
            return [], []
        fx_rows: list[tuple[datetime, float]] = []
        usd_rows: list[tuple[datetime, float]] = []
        for as_of, usd_assets, rate in result.all():
            moment = _as_utc(as_of)
            if rate is not None and float(rate) > 0:
                fx_rows.append((moment, float(rate)))
            if usd_assets is not None and float(usd_assets) >= 0:
                usd_rows.append((moment, float(usd_assets)))
        return fx_rows, usd_rows

    async def _benchmark_marks(
        self,
        start: datetime,
        end: datetime,
        symbols: tuple[str, ...],
    ) -> dict[str, list[tuple[datetime, float]]]:
        result = await self.session.execute(
            select(MarketSnapshot.symbol, MarketSnapshot.as_of, MarketSnapshot.last)
            .where(MarketSnapshot.symbol.in_(symbols))
            .where(MarketSnapshot.as_of >= start - timedelta(days=21))
            .where(MarketSnapshot.as_of <= end)
            .order_by(MarketSnapshot.as_of)
        )
        marks: dict[str, list[tuple[datetime, float]]] = {symbol: [] for symbol in symbols}
        for symbol, as_of, last in result.all():
            if last is None:
                continue
            bucket = marks.get(str(symbol))
            if bucket is not None:
                bucket.append((as_of, float(last)))
        return marks

    async def portfolio_summary(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        benchmark_name: str = "SPY",
    ) -> dict[str, Any]:
        period_end = min(_as_utc(period_end), self.analysis_as_of)
        curve = await self._equity_curve(period_start, period_end)
        latest_valuation = await self.session.execute(
            select(PortfolioValuationRecord)
            .where(PortfolioValuationRecord.portfolio_id == CANONICAL_PORTFOLIO_ID)
            .where(PortfolioValuationRecord.valuation_kind == CANONICAL_VALUATION_KIND)
            .where(PortfolioValuationRecord.as_of >= period_start)
            .where(PortfolioValuationRecord.as_of <= period_end)
            .order_by(PortfolioValuationRecord.as_of.desc())
            .limit(1)
        )
        canonical = latest_valuation.scalar_one_or_none()
        snap = None
        if canonical is not None:
            source_id = snapshot_id_from_valuation(canonical)
            if source_id is not None:
                snap = (
                    await self.session.execute(
                        select(PortfolioSnapshot).where(PortfolioSnapshot.id == source_id)
                    )
                ).scalar_one_or_none()
        if snap is None:
            latest = await self.session.execute(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.as_of >= period_start)
                .where(PortfolioSnapshot.as_of <= period_end)
                .order_by(PortfolioSnapshot.as_of.desc())
                .limit(1)
            )
            snap = latest.scalar_one_or_none()
        valuation = None
        if canonical is not None:
            valuation = {
                "portfolio_id": canonical.portfolio_id,
                "as_of": canonical.as_of,
                "valuation_kind": canonical.valuation_kind,
                "cash": canonical.cash,
                "long_market_value": canonical.long_market_value,
                "short_market_value": canonical.short_market_value,
                "gross_exposure": canonical.gross_exposure,
                "net_exposure": canonical.net_exposure,
                "equity": canonical.equity,
                "fees": canonical.fees_day,
                "slippage": canonical.estimated_slippage_day,
                "benchmarks": canonical.benchmark_values or {},
                "source_snapshot_ids": canonical.source_snapshot_ids or [],
                "positions": positions_from_snapshot_payload(
                    snap.payload if snap is not None else None
                ),
                "data_quality": canonical.data_quality,
            }
        elif snap:
            payload = snap.payload if isinstance(snap.payload, dict) else {}
            valuation = build_portfolio_valuation(
                portfolio_id="default",
                as_of=snap.as_of,
                valuation_kind="mark_to_market",
                cash=snap.cash,
                positions=positions_from_snapshot_payload(payload),
                source_snapshot_ids=[str(snap.id)],
            )
            # Snapshot equity is the broker mark; don't let a cash-only rebuild
            # overwrite it when positions were omitted from an older payload.
            if float(snap.equity or 0) > 0:
                valuation["equity"] = float(snap.equity)
                if valuation["gross_exposure"] <= 0 and float(snap.gross_exposure_pct or 0) > 0:
                    valuation["long_market_value"] = max(
                        0.0, float(snap.equity) - float(snap.cash or 0)
                    )
                    valuation["gross_exposure"] = valuation["long_market_value"]
                    valuation["net_exposure"] = valuation["long_market_value"]
        bench = await self._benchmark_alignment(benchmark_name, curve)
        return {
            "valuation": valuation,
            "equity_points": len(curve),
            "absolute_return": portfolio_absolute_return(curve),
            "benchmark_alignment": bench,
        }

    async def returns_summary(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        benchmark_name: str = "SPY",
        evidence_checksum: str | None = None,
    ) -> dict[str, Any]:
        intraday_curve = await self._equity_curve(period_start, period_end)
        daily_series = self._completed_daily_series(intraday_curve)
        curve = daily_series["points"]
        rets = [r for _, r in daily_returns(curve)]
        port_daily = daily_returns(curve)
        document, flow_quality = await self._statement_evidence(curve, checksum=evidence_checksum)
        adjusted, flow_reason = flow_adjusted_returns(curve, document)
        flow_quality["return_method"] = flow_reason
        twr = (
            time_weighted_return([value for _, value in adjusted])
            if adjusted
            else metric_result(
                "time_weighted_return",
                None,
                status=MetricStatus.UNAVAILABLE,
                method="exact_subperiod_chain_link",
                data_quality=flow_reason,
            )
        )
        if adjusted:
            twr = replace(
                twr,
                method="exact_subperiod_chain_link",
                period_start=curve[0][0],
                period_end=curve[-1][0],
                data_quality="statement_external_flow_coverage_verified",
            )
            port_daily = adjusted
        bench = await self._benchmark_alignment(
            benchmark_name,
            curve,
            session_dates=[row["session_date"] for row in daily_series["metadata"]["sessions"]],
        )
        aligned = bench["aligned_returns"] if bench else None
        out: dict[str, Any] = {
            "time_weighted_return": twr,
            "unadjusted_nav_return": portfolio_absolute_return(curve),
            "external_flow_adjustment": flow_quality,
            "observation_count": len(rets),
            "intraday_observation_count": len(intraday_curve),
            "series_frequency": "completed_market_sessions",
            "session_quality": daily_series["metadata"],
            "benchmark_alignment": bench,
        }
        if aligned and flow_quality.get("reporting_currency") == "AUD":
            bench["currency_alignment"] = "AUD"
            out["excess_return"] = _annualization_guard(
                excess_return(port_daily, aligned, benchmark_name=benchmark_name),
                daily_series["metadata"],
            )
            out["active_return"] = active_return(port_daily, aligned, benchmark_name=benchmark_name)
            if adjusted is None:
                for name in ("excess_return", "active_return"):
                    if out[name].status == MetricStatus.AVAILABLE:
                        out[name] = replace(
                            out[name], status=MetricStatus.UNRELIABLE, data_quality=flow_reason
                        )
        else:
            out["excess_return"] = None
            out["active_return"] = None
        return out

    async def risk_summary(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        benchmark_name: str = "SPY",
        risk_free_rate: float = 0.0,
        evidence_checksum: str | None = None,
    ) -> dict[str, Any]:
        intraday_curve = await self._equity_curve(period_start, period_end)
        daily_series = self._completed_daily_series(intraday_curve)
        curve = daily_series["points"]
        rets = [r for _, r in daily_returns(curve)]
        document, flow_quality = await self._statement_evidence(curve, checksum=evidence_checksum)
        adjusted, flow_reason = flow_adjusted_returns(curve, document)
        flow_quality["return_method"] = flow_reason
        if adjusted:
            rets = [value for _, value in adjusted]
        dd = max_drawdown(_unitized_curve(curve, adjusted))
        if adjusted is None:
            dd = _unverified_flow_metric(dd, flow_reason)
        bench = await self._benchmark_alignment(
            benchmark_name,
            curve,
            session_dates=[row["session_date"] for row in daily_series["metadata"]["sessions"]],
        )
        b_rets = (
            [r for _, r in bench["aligned_returns"]]
            if bench
            and bench["aligned_returns"]
            and flow_quality.get("reporting_currency") == "AUD"
            else []
        )
        if b_rets:
            bench["currency_alignment"] = "AUD"
        observed_start = _as_utc(curve[0][0]) if curve else None
        observed_end = _as_utc(curve[-1][0]) if curve else None
        years = (
            (observed_end - observed_start).total_seconds() / (365.25 * 86400)
            if observed_start is not None and observed_end is not None
            else 0.0
        )
        start_eq = curve[0][1] if curve else 0.0
        end_eq = curve[-1][1] if curve else 0.0
        if adjusted:
            end_eq = start_eq * prod(1.0 + value for _, value in adjusted)
        result = {
            "cagr": cagr(
                start_eq, end_eq, years=years, period_start=observed_start, period_end=observed_end
            ),
            "volatility": annualized_volatility(
                rets, period_start=period_start, period_end=period_end
            ),
            "sharpe": sharpe_ratio(
                rets,
                risk_free_rate=risk_free_rate,
                period_start=period_start,
                period_end=period_end,
            ),
            "sortino": sortino_ratio(rets, risk_free_rate=risk_free_rate),
            "max_drawdown": dd,
            "drawdown_basis": "UNITIZED_TWR" if adjusted else "UNADJUSTED_NAV",
            "intraday_max_drawdown": max_drawdown(intraday_curve),
            "series_frequency": "completed_market_sessions",
            "session_quality": daily_series["metadata"],
            "observation_count": len(rets),
            "intraday_observation_count": len(intraday_curve),
            "observed_start": observed_start.isoformat() if observed_start else None,
            "observed_end": observed_end.isoformat() if observed_end else None,
            "benchmark_alignment": bench,
            "external_flow_adjustment": flow_quality,
            "beta": beta(rets, b_rets, benchmark_name=benchmark_name) if b_rets else None,
            "alpha": alpha(
                rets, b_rets, risk_free_rate=risk_free_rate, benchmark_name=benchmark_name
            )
            if b_rets
            else None,
            "tracking_error": tracking_error(rets, b_rets, benchmark_name=benchmark_name)
            if b_rets
            else None,
            "information_ratio": information_ratio(rets, b_rets, benchmark_name=benchmark_name)
            if b_rets
            else None,
        }
        for name in (
            "volatility",
            "sharpe",
            "sortino",
            "alpha",
            "tracking_error",
            "information_ratio",
        ):
            if isinstance(result.get(name), MetricResult):
                result[name] = _annualization_guard(result[name], daily_series["metadata"])
        if adjusted is None:
            for name in (
                "cagr",
                "volatility",
                "sharpe",
                "sortino",
                "beta",
                "alpha",
                "tracking_error",
                "information_ratio",
            ):
                metric = result.get(name)
                if isinstance(metric, MetricResult) and metric.status == MetricStatus.AVAILABLE:
                    result[name] = replace(
                        metric, status=MetricStatus.UNRELIABLE, data_quality=flow_reason
                    )
        return result

    async def drawdowns(
        self, period_start: datetime, period_end: datetime, *, evidence_checksum: str | None = None
    ) -> dict[str, Any]:
        intraday_curve = await self._equity_curve(period_start, period_end)
        daily_series = self._completed_daily_series(intraday_curve)
        curve = daily_series["points"]
        document, flow_quality = await self._statement_evidence(curve, checksum=evidence_checksum)
        adjusted, flow_reason = flow_adjusted_returns(curve, document)
        performance_curve = _unitized_curve(curve, adjusted)
        periods = compute_drawdowns(performance_curve)
        daily_mdd = max_drawdown(performance_curve)
        daily_current_dd = current_drawdown(performance_curve)
        if adjusted is None:
            daily_mdd = _unverified_flow_metric(daily_mdd, flow_reason)
            daily_current_dd = _unverified_flow_metric(daily_current_dd, flow_reason)
        return {
            "periods": [
                {
                    "peak_at": p.peak_at.isoformat(),
                    "trough_at": p.trough_at.isoformat(),
                    "drawdown_pct": p.drawdown_pct,
                    "duration_days": p.duration_days,
                    "recovery_days": p.recovery_days,
                    "status": p.status.value,
                }
                for p in periods
            ],
            "max_drawdown": daily_mdd,
            "current_drawdown": daily_current_dd,
            "drawdown_basis": "UNITIZED_TWR" if adjusted else "UNADJUSTED_NAV",
            "external_flow_adjustment": flow_quality,
            "intraday_max_drawdown": max_drawdown(intraday_curve),
            "intraday_current_drawdown": current_drawdown(intraday_curve),
            "intraday_observation_count": len(intraday_curve),
            "intraday_series_frequency": "raw_broker_observations",
            "series_frequency": "completed_market_sessions",
            "session_quality": daily_series["metadata"],
        }

    def _completed_daily_curve(
        self, curve: list[tuple[datetime, float]]
    ) -> list[tuple[datetime, float]]:
        return self._completed_daily_series(curve)["points"]

    def _completed_daily_series(self, curve: list[tuple[datetime, float]]) -> dict[str, Any]:
        return completed_session_marks(
            curve,
            now=self.analysis_as_of,
            venues=tuple(self.settings.enabled_venues),
            close_window=timedelta(minutes=self.settings.performance_close_window_minutes),
        )

    async def _statement_evidence(
        self, curve: list[tuple[datetime, float]], *, checksum: str | None = None
    ) -> tuple[Any, dict]:
        if len(curve) < 2:
            return None, {"status": "UNAVAILABLE", "reason": "fewer_than_two_valuations"}
        return await interval_statement(
            self.session,
            start=_as_utc(curve[0][0]),
            end=_as_utc(curve[-1][0]),
            as_of=self.analysis_as_of,
            checksum=checksum,
        )

    async def comparison_portfolios(
        self, period_start: datetime, period_end: datetime
    ) -> dict[str, Any]:
        from app.performance.policy_comparisons import POLICY_WEIGHTS, three_comparisons
        from app.performance.reaggregation import validate_bounds
        from app.performance.snapshot_allocation import snapshot_index_weights

        period_start, period_end = validate_bounds(period_start, period_end)
        series = self._completed_daily_series(await self._equity_curve(period_start, period_end))
        curve, quality = series["points"], series["metadata"]
        dates = [row["session_date"] for row in quality["sessions"]]
        document, account_quality = await self._statement_evidence(curve)
        levels, sources = {}, {}
        if account_quality.get("reporting_currency") == "AUD":
            for symbol in POLICY_WEIGHTS:
                aligned = await self._benchmark_alignment(symbol, curve, session_dates=dates)
                if aligned is not None:
                    levels[symbol] = {
                        at.date().isoformat(): value for at, value in aligned["series"]
                    }
                    sources[symbol] = {
                        key: aligned[key]
                        for key in ("provider_sources", "point_checksums", "source_document_sha256")
                    }
        snapshots = []
        if curve:
            snapshots = list(
                (
                    await self.session.execute(
                        select(PortfolioSnapshot).where(
                            PortfolioSnapshot.as_of.in_([at for at, _ in curve])
                        )
                    )
                ).scalars()
            )
        by_time = {_as_utc(row.as_of): row for row in snapshots}
        time_counts = Counter(_as_utc(row.as_of) for row in snapshots)
        duplicate_times = {at for at, count in time_counts.items() if count > 1}
        weights, weight_quality = {}, {}
        for label, (at, _) in zip(dates, curve, strict=True):
            if _as_utc(at) in duplicate_times:
                weight_quality[label] = {
                    "status": "UNAVAILABLE",
                    "reason": "ambiguous_snapshot_timestamp",
                }
                continue
            row = by_time.get(_as_utc(at))
            if row is not None:
                actual, evidence = snapshot_index_weights(row)
                weight_quality[label] = evidence
                if (
                    actual is not None
                    and account_quality.get("account_reference")
                    and account_quality.get("broker_environment")
                ):
                    weights[label] = actual
        result = three_comparisons(dates, levels, actual_weights=weights)
        adjusted, reason = flow_adjusted_returns(curve, document)
        result.update(
            session_quality=quality,
            account_quality=account_quality,
            benchmark_sources=sources,
            actual_weight_evidence=weight_quality,
            account_time_weighted_return=(
                time_weighted_return([r for _, r in adjusted]) if adjusted else None
            ),
            account_return_unavailable_reason=None if adjusted else reason,
            calculation_version=CALCULATION_VERSION,
        )
        return result

    async def _benchmark_alignment(
        self,
        benchmark_name: str,
        portfolio_curve: list[tuple[datetime, float]],
        *,
        session_dates: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Align only persisted benchmark evidence; never fall back to fixtures."""
        if len(portfolio_curve) < 2:
            return None
        if session_dates is not None and len(session_dates) != len(portfolio_curve):
            raise ValueError("benchmark_session_date_count_mismatch")
        labels = session_dates or [at.date().isoformat() for at, _ in portfolio_curve]
        labelled_curve = [
            (datetime.fromisoformat(label).replace(tzinfo=UTC), value)
            for label, (_, value) in zip(labels, portfolio_curve, strict=True)
        ]
        observed_by_label = dict(
            zip(labels, [_as_utc(at) for at, _ in portfolio_curve], strict=True)
        )
        start = min(at for at, _ in labelled_curve)
        end = max(at for at, _ in portfolio_curve)
        rows = list(
            (
                await self.session.execute(
                    select(BenchmarkSnapshotRecord)
                    .where(BenchmarkSnapshotRecord.symbol == benchmark_name.upper())
                    .where(BenchmarkSnapshotRecord.as_of >= start)
                    .where(BenchmarkSnapshotRecord.as_of <= end)
                    .order_by(BenchmarkSnapshotRecord.as_of)
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return None
        series: dict[str, float] = {}
        chosen: dict[str, Any] = {}
        for row in rows:
            label = row.as_of.date().isoformat()
            if label not in observed_by_label or _as_utc(row.as_of) > observed_by_label[label]:
                continue
            point = validated_aud_point(row, as_of=self.analysis_as_of)
            if point is None:
                continue
            if label in chosen and chosen[label].as_of == point.as_of and chosen[label] != point:
                return None
            chosen[label] = point
            series[label] = point.aud_level
        identities = {
            (point.provider, point.series_id, point.native_currency) for point in chosen.values()
        }
        if len(series) < 2 or len(identities) != 1:
            return None
        aligned = load_and_align(benchmark_name, labelled_curve, source=series)
        if aligned["aligned_returns"] is not None:
            aligned["aligned_returns"] = [
                (at, value)
                for (at, _), (_, value) in zip(
                    portfolio_curve[1:], aligned["aligned_returns"], strict=True
                )
            ]
            aligned["period_return"] = replace(
                aligned["period_return"],
                period_start=portfolio_curve[0][0],
                period_end=portfolio_curve[-1][0],
            )
        aligned["portfolio_session_dates"] = labels
        aligned["source"] = "benchmark_snapshots"
        aligned["provider_sources"] = sorted({point.provider for point in chosen.values()})
        aligned["value_kinds"] = ["AUD_TOTAL_RETURN_REINVESTED"]
        aligned["point_checksums"] = {label: point.checksum() for label, point in chosen.items()}
        aligned["source_document_sha256"] = sorted(
            {point.source_document_sha256 for point in chosen.values()}
        )
        aligned["benchmark_reporting_currency"] = "AUD"
        aligned["currency_alignment"] = "BENCHMARK_AUD_PORTFOLIO_UNVERIFIED"
        aligned["session_alignment"] = "CALENDAR_DATE_ONLY"
        return aligned

    async def trade_metrics(self, period_start: datetime, period_end: datetime) -> dict[str, Any]:
        period_end = min(_as_utc(period_end), self.analysis_as_of)
        fills, skipped = await load_fill_records(self.session)
        ledger = reconstruct_fifo(fills)
        ledger.skipped_fills += skipped
        lifecycles = list((await self.session.execute(select(PositionLifecycle))).scalars().all())
        return books_from_ledger(
            ledger,
            lifecycles=lifecycles,
            period_start=period_start,
            period_end=period_end,
        )

    async def trade_log(self, day_key: str | None = None) -> dict[str, Any]:
        """One session date's fills and per-symbol realized P&L.

        Fills bucket by the venue's market-local session date (US → New York,
        AU → Sydney) so the log lines up with the session_date the postmarket
        settle stamps on trade_pnl rows. Realized P&L is the settle book in
        venue currency: FX, dividends, and transfers are not mixed in.
        """
        from app.models import Execution, Order, TradePnL

        day = str(day_key or "").strip()
        pnl_rows = list((await self.session.execute(select(TradePnL))).scalars().all())
        sessions = sorted(
            {
                str((r.payload or {}).get("session_date"))
                for r in pnl_rows
                if (r.payload or {}).get("session_date")
            },
            reverse=True,
        )
        if not day:
            day = sessions[0] if sessions else datetime.now(UTC).date().isoformat()
        try:
            day_dt = date.fromisoformat(day)
        except ValueError as exc:
            raise ValueError(f"invalid_date:{day}") from exc

        closed: list[dict[str, Any]] = []
        totals: dict[str, dict[str, Any]] = {}
        for row in pnl_rows:
            payload = row.payload if isinstance(row.payload, dict) else {}
            if str(payload.get("session_date") or "") != day:
                continue
            currency = str(payload.get("currency") or "USD")
            entry = {
                "symbol": row.symbol,
                "venue": payload.get("venue"),
                "currency": currency,
                "gross_realized_pl": row.gross_realized_pl,
                "net_realized_pl": row.net_realized_pl,
                "fees": row.fees,
                "method": row.method,
                "conflict_with_broker": bool(row.conflict_with_broker),
                "unknown_basis_count": int(payload.get("unknown_basis_count") or 0),
                "pnl_unavailable": payload.get("pnl_unavailable"),
                "booked_at": row.updated_at.isoformat() if row.updated_at else None,
            }
            closed.append(entry)
            bucket = totals.setdefault(
                currency,
                {
                    "fills": 0,
                    "traded_value": 0.0,
                    "commissions": 0.0,
                    "gross_realized_pl": 0.0,
                    "net_realized_pl": 0.0,
                    "symbols": set(),
                },
            )
            bucket["gross_realized_pl"] += float(row.gross_realized_pl or 0.0)
            bucket["net_realized_pl"] += float(row.net_realized_pl or 0.0)
            bucket["symbols"].add(row.symbol)

        window_start = datetime.combine(day_dt - timedelta(days=1), time.min, tzinfo=UTC)
        window_end = datetime.combine(day_dt + timedelta(days=2), time.min, tzinfo=UTC)
        fill_rows = (
            await self.session.execute(
                select(Execution, Order)
                .join(Order, Execution.order_id == Order.id)
                .where(
                    Execution.executed_at >= window_start,
                    Execution.executed_at < window_end,
                )
            )
        ).all()
        fills: list[dict[str, Any]] = []
        for execution, order in fill_rows:
            payload = execution.raw_payload if isinstance(execution.raw_payload, dict) else {}
            venue = str(payload.get("venue") or "US").upper()
            tz = ZoneInfo("Australia/Sydney" if venue == "AU" else "America/New_York")
            executed_at = _as_utc(execution.executed_at)
            local = executed_at.astimezone(tz)
            if local.date().isoformat() != day:
                continue
            currency = str(payload.get("currency") or ("AUD" if venue == "AU" else "USD"))
            commission = payload.get("commission")
            fills.append(
                {
                    "time": local.strftime("%H:%M:%S"),
                    "utc": executed_at.isoformat(),
                    "symbol": execution.symbol,
                    "venue": venue,
                    "side": getattr(order, "side", None),
                    "qty": execution.qty,
                    "price": execution.price,
                    "value": round(float(execution.qty) * float(execution.price), 2),
                    "commission": commission,
                    "currency": currency,
                    "broker_execution_id": execution.broker_execution_id,
                }
            )
            bucket = totals.setdefault(
                currency,
                {
                    "fills": 0,
                    "traded_value": 0.0,
                    "commissions": 0.0,
                    "gross_realized_pl": 0.0,
                    "net_realized_pl": 0.0,
                    "symbols": set(),
                },
            )
            bucket["fills"] += 1
            bucket["traded_value"] += float(execution.qty) * float(execution.price)
            if commission is not None:
                bucket["commissions"] += float(commission)
            bucket["symbols"].add(execution.symbol)
        fills.sort(key=lambda item: item["utc"])
        for bucket in totals.values():
            bucket["symbols"] = sorted(bucket["symbols"])
            for key in ("traded_value", "commissions"):
                bucket[key] = round(bucket[key], 2)

        return {
            "date": day,
            "sessions": sessions[:30],
            "fills": fills,
            "closed_trades": sorted(closed, key=lambda item: item["symbol"]),
            "totals": totals,
            "note": (
                "Fills bucket by the venue's market-local session date. Realized "
                "P&L is the postmarket-settle FIFO book in venue currency; FX, "
                "dividends, and transfers are not included."
            ),
        }

    async def feedback(self) -> dict[str, Any]:
        """Method trials opened under this record. Reads them. Applies nothing."""
        from app.models import MethodTrial
        from app.performance.method_trial import trial_feedback
        from app.performance.method_trial_store import trial_view

        rows = list(
            (await self.session.execute(select(MethodTrial).order_by(MethodTrial.opened_at)))
            .scalars()
            .all()
        )
        return trial_feedback([trial_view(row) for row in rows])

    def execution(self, order_stats: dict[str, Any]) -> dict[str, Any]:
        return compute_execution_quality(order_stats)

    def decisions(
        self,
        decisions: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            evaluate_decision(
                decision_price=d["decision_price"],
                action=d.get("action", DecisionAction.HOLD),
                horizon_price=d.get("horizon_price"),
                benchmark_return=d.get("benchmark_return"),
            )
            for d in decisions
        ]

    async def agents(self, period_start: datetime, period_end: datetime) -> dict[str, Any]:
        result = await self.session.execute(select(AgentOutcomeEvaluation))
        rows = list(result.scalars().all())
        predictions: list[AgentPrediction] = []
        for row in rows:
            if row.evaluated_at and not (period_start <= row.evaluated_at <= period_end):
                continue
            payload = dict(row.payload or {})
            actual = _actual_return_from_payload(payload)
            abstained = row.directional_view in (None, "ABSTAIN", "NEUTRAL")
            hz = payload.get("universe_horizon")
            if hz is not None:
                hz = str(hz).lower()
            predictions.append(
                AgentPrediction(
                    predicted_direction=row.directional_view or Direction.ABSTAIN,
                    confidence=row.confidence,
                    actual_return=actual,
                    abstained=abstained,
                    universe_horizon=hz,
                    agent_name=str(row.agent_name or "unknown"),
                )
            )
        firm = evaluate_agents(predictions)
        firm["by_horizon"] = evaluate_agents_grouped(predictions, by="universe_horizon")
        firm["by_agent"] = evaluate_agents_grouped(predictions, by="agent_name")
        firm["horizon_note"] = (
            "by_horizon uses AgentOutcomeEvaluation.payload.universe_horizon "
            "(from lifecycle exit_policy at post-trade)"
        )
        return firm

    def calibration(
        self,
        samples: list[tuple[float, float]],
        *,
        min_sample_size: int = 5,
        by_horizon: dict[str, list[tuple[float, float]]] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "calibration_gap": calibration_gap(samples, min_sample_size=min_sample_size),
            "ece": expected_calibration_error(samples, min_sample_size=min_sample_size),
            "sample_count": len(samples),
            "min_sample_size": min_sample_size,
        }
        if by_horizon is not None:
            out["by_horizon"] = {
                book: {
                    "calibration_gap": calibration_gap(items, min_sample_size=min_sample_size),
                    "ece": expected_calibration_error(items, min_sample_size=min_sample_size),
                    "sample_count": len(items),
                    "min_sample_size": min_sample_size,
                }
                for book, items in by_horizon.items()
            }
        return out

    def providers(self, stats: dict[str, Any]) -> dict[str, Any]:
        return compute_provider_reliability(stats)

    def operational(self, counters: dict[str, Any]) -> dict[str, Any]:
        return aggregate_operational_kpis(counters)

    async def calibration_samples(self) -> list[tuple[float, float]]:
        grouped = await self.calibration_samples_by_horizon()
        return list(grouped.get("_all") or [])

    async def calibration_samples_by_horizon(self) -> dict[str, list[tuple[float, float]]]:
        result = await self.session.execute(select(AgentOutcomeEvaluation))
        books = ("scalp", "day", "short", "medium", "unknown")
        by_horizon: dict[str, list[tuple[float, float]]] = {b: [] for b in books}
        all_samples: list[tuple[float, float]] = []
        for row in result.scalars().all():
            if row.confidence is None:
                continue
            payload = dict(row.payload or {})
            actual = payload.get("direction_correct")
            if actual is None:
                ret = _actual_return_from_payload(payload)
                if ret is None:
                    continue
                actual = ret > 0
            sample = (float(row.confidence), 1.0 if actual else 0.0)
            all_samples.append(sample)
            hz = str(payload.get("universe_horizon") or "unknown").lower()
            if hz not in by_horizon:
                hz = "unknown"
            by_horizon[hz].append(sample)
        by_horizon["_all"] = all_samples
        return by_horizon

    async def _workflow_venues(self, wf_ids: set[Any]) -> dict[Any, str]:
        wf_venues: dict[Any, str] = {}
        if not wf_ids:
            return wf_venues
        wf_rows = await self.session.execute(
            select(DailyWorkflowRun.id, DailyWorkflowRun.metadata_json).where(
                DailyWorkflowRun.id.in_(wf_ids)
            )
        )
        for wf_id, meta in wf_rows.all():
            raw = (meta or {}).get("venue")
            if raw:
                v = str(raw).upper()
                if v in {"US", "AU"}:
                    wf_venues[wf_id] = v
        agent_rows = await self.session.execute(
            select(AgentRun.workflow_id, AgentReport.payload)
            .join(AgentReport, AgentReport.agent_run_id == AgentRun.id)
            .where(AgentRun.workflow_id.in_(wf_ids))
            .where(AgentRun.agent_name == "market_intelligence")
        )
        for wf_id, rep_payload in agent_rows.all():
            if wf_id in wf_venues:
                continue
            book = (rep_payload or {}).get("trace", {}).get("book") or {}
            raw = book.get("venue") if isinstance(book, dict) else None
            if raw:
                v = str(raw).upper()
                if v in {"US", "AU"}:
                    wf_venues[wf_id] = v
        return wf_venues

    def _cio_row_venue(
        self,
        *,
        payload: dict[str, Any],
        workflow_id: Any,
        wf_venues: dict[Any, str],
    ) -> str:
        plans = list(payload.get("symbol_actions") or [])
        plan_syms = [
            str(p.get("symbol") or "").upper()
            for p in plans
            if isinstance(p, dict) and p.get("symbol")
        ]
        return _decision_book_venue(
            payload=payload,
            workflow_id=workflow_id,
            wf_venues=wf_venues,
            symbol=plan_syms[0] if plan_syms else None,
            settings=self.settings,
        )

    async def _cio_eval_selection(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        limit: int,
        skip_evaluated: bool,
        venue: str | None,
    ) -> tuple[list[CIODecisionRecord], int]:
        window = [
            CIODecisionRecord.decision_timestamp >= period_start,
            CIODecisionRecord.decision_timestamp <= period_end,
        ]
        done = (
            select(DecisionEvaluationRecord.decision_id)
            .where(DecisionEvaluationRecord.decision_type == "cio")
            .where(DecisionEvaluationRecord.decision_id.is_not(None))
        )
        light = (
            select(
                CIODecisionRecord.decision_id,
                CIODecisionRecord.workflow_id,
                CIODecisionRecord.payload,
            )
            .where(*window)
            .order_by(desc(CIODecisionRecord.decision_timestamp))
        )
        if skip_evaluated:
            light = light.where(CIODecisionRecord.decision_id.notin_(done))
        candidates = list((await self.session.execute(light)).all())
        want = str(venue or "").upper() or None
        if want in {"US", "AU"}:
            wf_venues = await self._workflow_venues(
                {row.workflow_id for row in candidates if row.workflow_id}
            )
            matched_ids = [
                row.decision_id
                for row in candidates
                if self._cio_row_venue(
                    payload=dict(row.payload or {}),
                    workflow_id=row.workflow_id,
                    wf_venues=wf_venues,
                )
                == want
            ]
        else:
            matched_ids = [row.decision_id for row in candidates]
        remaining_after = max(0, len(matched_ids) - limit)
        picked = matched_ids[:limit]
        if not picked:
            return [], remaining_after
        fetched = list(
            (
                await self.session.execute(
                    select(CIODecisionRecord).where(CIODecisionRecord.decision_id.in_(picked))
                )
            )
            .scalars()
            .all()
        )
        by_id = {row.decision_id: row for row in fetched}
        rows = [by_id[i] for i in picked if i in by_id]
        return rows, remaining_after

    async def refresh_pending_evaluations(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        venue: str,
    ) -> int:
        """Drop PENDING scores for this venue's CIO rows so completed horizons retry."""
        rows, _ = await self._cio_eval_selection(
            period_start,
            period_end,
            limit=10_000,
            skip_evaluated=False,
            venue=venue,
        )
        ids = [row.decision_id for row in rows]
        if not ids:
            return 0
        result = await self.session.execute(
            delete(DecisionEvaluationRecord).where(
                DecisionEvaluationRecord.decision_id.in_(ids),
                DecisionEvaluationRecord.status == "PENDING",
            )
        )
        await self.session.flush()
        return int(result.rowcount or 0)

    async def evaluate_decisions_batch(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        limit: int = 50,
        persist: bool = False,
        skip_evaluated: bool = False,
        venue: str | None = None,
    ) -> dict[str, Any]:
        from app.models import WatchlistSymbol
        from app.performance.price_lookup import (
            DecisionPriceResolver,
            evaluation_horizon_delta,
            evaluation_horizon_label,
        )

        rows, remaining_after = await self._cio_eval_selection(
            period_start,
            period_end,
            limit=limit,
            skip_evaluated=skip_evaluated,
            venue=venue,
        )
        if persist and rows:
            await self.session.execute(
                delete(DecisionEvaluationRecord).where(
                    DecisionEvaluationRecord.decision_id.in_([row.decision_id for row in rows]),
                    DecisionEvaluationRecord.status == "PENDING",
                )
            )
            await self.session.flush()
        wf_venues = await self._workflow_venues(
            {row.workflow_id for row in rows if row.workflow_id}
        )
        wl = list((await self.session.execute(select(WatchlistSymbol))).scalars().all())
        watchlist_hz = {r.symbol.upper(): str(r.horizon) for r in wl if r.symbol}
        resolver = DecisionPriceResolver(
            self.session,
            history_start=period_start - timedelta(days=5),
        )

        evaluations: list[dict[str, Any]] = []
        filled = 0
        pending = 0
        missing = 0

        for row in rows:
            payload = dict(row.payload or {})
            plans = list(payload.get("symbol_actions") or [])
            plan_syms = [
                str(p.get("symbol") or "").upper()
                for p in plans
                if isinstance(p, dict) and p.get("symbol")
            ]
            decision_venue = _decision_book_venue(
                payload=payload,
                workflow_id=row.workflow_id,
                wf_venues=wf_venues,
                symbol=plan_syms[0] if plan_syms else None,
                settings=self.settings,
            )
            benchmark = _benchmark_for_venue(decision_venue, self.settings)
            plan_horizons = [
                universe_horizon_for_plan(
                    p if isinstance(p, dict) else {}, watchlist_horizon=watchlist_hz
                )
                for p in plans
                if isinstance(p, dict)
            ]
            primary = "unknown"
            if plan_horizons:
                non_unk = [h for h in plan_horizons if h != "unknown"]
                pick_from = non_unk or plan_horizons
                primary = max(set(pick_from), key=pick_from.count)

            decision_ts = row.decision_timestamp
            if decision_ts.tzinfo is None:
                decision_ts = decision_ts.replace(tzinfo=UTC)

            # Portfolio-level: prefer payload, else benchmark print as market proxy.
            explicit_px = payload.get("reference_price") or payload.get("decision_price")
            try:
                explicit_px_f = float(explicit_px) if explicit_px is not None else None
            except (TypeError, ValueError):
                explicit_px_f = None
            port_dec = await resolver.decision_price(
                benchmark,
                decision_ts,
                book=primary,
                explicit=explicit_px_f if explicit_px_f and explicit_px_f > 0 else None,
            )
            explicit_hp = payload.get("horizon_price")
            try:
                explicit_hp_f = float(explicit_hp) if explicit_hp is not None else None
            except (TypeError, ValueError):
                explicit_hp_f = None
            port_hz = await resolver.horizon_price(
                benchmark,
                decision_ts,
                book=primary,
                explicit=explicit_hp_f if explicit_hp_f and explicit_hp_f > 0 else None,
            )
            bench_ret = payload.get("benchmark_return")
            if bench_ret is None:
                bench_ret = await resolver.benchmark_return(benchmark, decision_ts, book=primary)

            price = float(port_dec.price or 0.0)
            horizon_price = port_hz.price
            if port_hz.source == "pending":
                pending += 1
            elif horizon_price is None:
                missing += 1
            else:
                filled += 1

            ev = evaluate_decision(
                decision_price=price,
                action=payload.get("portfolio_action", row.portfolio_action),
                horizon_price=horizon_price,
                benchmark_return=float(bench_ret) if bench_ret is not None else None,
            )
            eval_label = evaluation_horizon_label(primary)
            item = {
                "decision_id": str(row.decision_id),
                "action": row.portfolio_action,
                "symbol": benchmark if port_dec.price else None,
                "scope": "portfolio",
                "venue": decision_venue,
                "universe_horizon": primary,
                "horizons": sorted(set(plan_horizons)) if plan_horizons else [],
                "evaluation_horizon": eval_label,
                "decision_price": price or None,
                "horizon_price": horizon_price,
                "price_source": {"decision": port_dec.source, "horizon": port_hz.source},
                "evaluated_at": decision_ts.isoformat(),
                "metrics": _jsonable(ev),
            }
            evaluations.append(item)

            sym_prices = dict(payload.get("symbol_horizon_prices") or {})
            for plan in plans:
                if not isinstance(plan, dict):
                    continue
                sym = str(plan.get("symbol") or "").upper()
                if not sym:
                    continue
                hz = universe_horizon_for_plan(plan, watchlist_horizon=watchlist_hz)
                zone = plan.get("entry_zone") if isinstance(plan.get("entry_zone"), dict) else None
                explicit_plan_px = plan.get("decision_price")
                try:
                    explicit_plan_px_f = (
                        float(explicit_plan_px) if explicit_plan_px is not None else None
                    )
                except (TypeError, ValueError):
                    explicit_plan_px_f = None
                plan_dec = await resolver.decision_price(
                    sym,
                    decision_ts,
                    book=hz,
                    explicit=explicit_plan_px_f
                    if explicit_plan_px_f and explicit_plan_px_f > 0
                    else None,
                    entry_zone=zone,
                )
                plan_hp_raw = plan.get("horizon_price")
                if plan_hp_raw is None:
                    plan_hp_raw = sym_prices.get(sym)
                try:
                    plan_hp_f = float(plan_hp_raw) if plan_hp_raw is not None else None
                except (TypeError, ValueError):
                    plan_hp_f = None
                plan_hz = await resolver.horizon_price(
                    sym,
                    decision_ts,
                    book=hz,
                    explicit=plan_hp_f if plan_hp_f and plan_hp_f > 0 else None,
                )
                plan_bench = bench_ret
                if plan_bench is None:
                    plan_bench = await resolver.benchmark_return(benchmark, decision_ts, book=hz)

                plan_price = float(plan_dec.price or 0.0)
                plan_hp = plan_hz.price
                if plan_hz.source == "pending":
                    pending += 1
                elif plan_hp is None:
                    missing += 1
                else:
                    filled += 1

                plan_ev = evaluate_decision(
                    decision_price=plan_price,
                    action=plan.get("action"),
                    horizon_price=plan_hp,
                    benchmark_return=float(plan_bench) if plan_bench is not None else None,
                )
                realized = None
                if plan_price > 0 and plan_hp is not None:
                    realized = (plan_hp - plan_price) / plan_price
                sym_label = evaluation_horizon_label(hz)
                sym_item = {
                    "decision_id": str(row.decision_id),
                    "action": plan.get("action"),
                    "symbol": sym,
                    "scope": "symbol",
                    "venue": _decision_book_venue(
                        payload=payload,
                        workflow_id=row.workflow_id,
                        wf_venues=wf_venues,
                        symbol=sym,
                        settings=self.settings,
                    ),
                    "universe_horizon": hz,
                    "evaluation_horizon": sym_label,
                    "decision_price": plan_price or None,
                    "horizon_price": plan_hp,
                    "price_source": {"decision": plan_dec.source, "horizon": plan_hz.source},
                    "horizon_end": (decision_ts + evaluation_horizon_delta(hz)).isoformat(),
                    "evaluated_at": decision_ts.isoformat(),
                    "metrics": _jsonable(plan_ev),
                }
                evaluations.append(sym_item)
                if persist:
                    status = (
                        "PENDING"
                        if plan_hz.source == "pending"
                        else (
                            "AVAILABLE" if plan_hp is not None and plan_price > 0 else "UNAVAILABLE"
                        )
                    )
                    self.session.add(
                        DecisionEvaluationRecord(
                            decision_id=row.decision_id,
                            decision_type="cio_symbol",
                            action=str(plan.get("action") or row.portfolio_action),
                            symbol=sym,
                            decision_price=plan_price,
                            evaluation_horizon=sym_label,
                            price_at_horizon=plan_hp,
                            return_after_decision=realized,
                            benchmark_return_after_decision=(
                                float(plan_bench) if plan_bench is not None else None
                            ),
                            excess_return=(
                                (realized - float(plan_bench))
                                if realized is not None and plan_bench is not None
                                else None
                            ),
                            evaluated_at=datetime.now(UTC),
                            payload=sym_item,
                            status=status,
                        )
                    )

            if persist:
                port_realized = None
                if price > 0 and horizon_price is not None:
                    port_realized = (horizon_price - price) / price
                port_status = (
                    "PENDING"
                    if port_hz.source == "pending"
                    else ("AVAILABLE" if horizon_price is not None and price > 0 else "UNAVAILABLE")
                )
                self.session.add(
                    DecisionEvaluationRecord(
                        decision_id=row.decision_id,
                        decision_type="cio",
                        action=row.portfolio_action,
                        symbol=benchmark if port_dec.price else None,
                        decision_price=price,
                        evaluation_horizon=eval_label,
                        price_at_horizon=horizon_price,
                        return_after_decision=port_realized,
                        benchmark_return_after_decision=(
                            float(bench_ret) if bench_ret is not None else None
                        ),
                        excess_return=(
                            (port_realized - float(bench_ret))
                            if port_realized is not None and bench_ret is not None
                            else None
                        ),
                        evaluated_at=datetime.now(UTC),
                        payload=item,
                        status=port_status,
                    )
                )
            if persist:
                await self.session.flush()
        evaluations.sort(key=lambda e: str(e.get("evaluated_at") or ""), reverse=True)
        summary = summarize_decision_evaluations(evaluations)
        return {
            "count": len(evaluations),
            "decisions_processed": len(rows),
            "remaining_decisions": remaining_after,
            "evaluations": evaluations,
            "summary": summary,
            "price_resolution": {
                "filled": filled,
                "pending": pending,
                "missing": missing,
                "benchmark": benchmark,
            },
            "horizon_note": (
                "horizon_price from market_snapshots within book max_holding window "
                "(scalp 4h / day 1session / short 10d / medium 60d); "
                "pending until horizon elapses; no look-ahead past horizon_end"
            ),
        }

    async def evaluate_agents_batch(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        persist: bool = False,
    ) -> dict[str, Any]:
        summary = await self.agents(period_start, period_end)
        if persist:
            result = await self.session.execute(select(AgentOutcomeEvaluation))
            for row in result.scalars().all():
                if row.evaluated_at and not (period_start <= row.evaluated_at <= period_end):
                    continue
                payload = dict(row.payload or {})
                actual = _actual_return_from_payload(payload)
                if payload.get("direction_correct") is None and actual is not None:
                    view = row.directional_view
                    if view in {None, "ABSTAIN", "NEUTRAL"}:
                        payload["direction_correct"] = None
                    elif view == "BULLISH":
                        payload["direction_correct"] = actual > 0
                    elif view == "BEARISH":
                        payload["direction_correct"] = actual < 0
                if payload.get("actual_return") is None and actual is not None:
                    payload["actual_return"] = actual
                if "universe_horizon" not in payload:
                    payload["universe_horizon"] = None
                self.session.add(
                    AgentEvaluationRecord(
                        agent_name=row.agent_name,
                        agent_run_id=row.agent_run_id,
                        report_id=row.report_id,
                        prediction_horizon=row.prediction_horizon or "1d",
                        directional_view=row.directional_view,
                        confidence=row.confidence,
                        key_claims=row.key_claims,
                        risk_warnings=row.invalidation_conditions,
                        abstained=row.directional_view in (None, "ABSTAIN", "NEUTRAL"),
                        actual_outcome=row.actual_outcome_reference,
                        direction_correct=payload.get("direction_correct"),
                        evaluated_at=row.evaluated_at or datetime.now(UTC),
                        evaluation_status="EVALUATED",
                        payload=payload,
                    )
                )
            await self.session.flush()
        return summary


def _actual_return_from_payload(payload: dict[str, Any]) -> float | None:
    """Prefer explicit actual_return; fall back to signed PnL as directional proxy."""
    if payload.get("actual_return") is not None:
        try:
            return float(payload["actual_return"])
        except (TypeError, ValueError):
            pass
    if payload.get("pnl") is not None:
        try:
            return float(payload["pnl"])
        except (TypeError, ValueError):
            return None
    return None
