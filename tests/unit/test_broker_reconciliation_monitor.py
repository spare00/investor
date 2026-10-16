"""A book is only the book we believe we hold if four records agree.

The existing reconciliation compares open *orders*. These tests hold the
monitor to the other three comparisons — broker holdings against the
application's positions, each holding against its own working protective
order, and every currency against raw per-currency broker evidence — and to
three refusals: absence is never reported as agreement, an aggregate cash
total never establishes a per-currency fact, and nothing the monitor touches
is ever written back.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.database import Base, get_db_session
from app.main import app as fastapi_app
from app.models import (
    AccountCurrencyBalanceSnapshot,
    Order,
    PortfolioSnapshot,
    Position,
    SystemEvent,
)
from app.observability.broker_reconciliation import (
    BorrowStatus,
    BrokerHolding,
    CurrencyBalance,
    HoldingStatus,
    LocalPosition,
    MonitorStatus,
    ProtectionStatus,
    ProtectiveOrder,
    reconciliation_diagnosis,
)
from app.observability.broker_reconciliation_store import (
    EVENT_TYPE,
    broker_reconciliation_monitor_report,
    diagnostic_event_id,
    persist_monitor_diagnostic,
)

NOW = datetime(2026, 10, 16, 3, 0, tzinfo=UTC)
BROKER_AT = NOW - timedelta(minutes=2)
MONITOR = "/execution/reconciliation/monitor"


# --- pure diagnosis --------------------------------------------------------


def holding(symbol: str, qty: float, **kwargs) -> BrokerHolding:
    kwargs.setdefault("venue", "US")
    kwargs.setdefault("currency", "USD")
    kwargs.setdefault("market_value", qty * 100.0)
    kwargs.setdefault("as_of", BROKER_AT)
    kwargs.setdefault("snapshot_id", "snapshot-1")
    return BrokerHolding(symbol=symbol, quantity=qty, **kwargs)


def position(symbol: str, qty: float, **kwargs) -> LocalPosition:
    kwargs.setdefault("venue", "US")
    kwargs.setdefault("currency", "USD")
    kwargs.setdefault("market_value", qty * 100.0)
    kwargs.setdefault("as_of", BROKER_AT)
    kwargs.setdefault("position_id", f"position-{symbol.lower()}")
    return LocalPosition(symbol=symbol, quantity=qty, **kwargs)


def protective(symbol: str, qty: float, **kwargs) -> ProtectiveOrder:
    kwargs.setdefault("side", "sell")
    kwargs.setdefault("order_type", "stop")
    kwargs.setdefault("status", "ACCEPTED")
    kwargs.setdefault("stop_price", 90.0)
    kwargs.setdefault("order_id", f"order-{symbol.lower()}")
    return ProtectiveOrder(symbol=symbol, quantity=qty, **kwargs)


def balance(currency: str, amount: float, **kwargs) -> CurrencyBalance:
    kwargs.setdefault("source_tag", "CashBalance")
    kwargs.setdefault("collected_at", BROKER_AT)
    kwargs.setdefault("account_id_reference", "acct_***1234")
    return CurrencyBalance(currency=currency, balance=amount, **kwargs)


def diagnose(**kwargs) -> dict:
    """A run whose currency evidence is complete unless a test changes it."""
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("broker_holdings", [])
    kwargs.setdefault("local_positions", [])
    kwargs.setdefault("base_currency", "AUD")
    kwargs.setdefault("broker_observed_at", BROKER_AT)
    kwargs.setdefault("currency_balances", [balance("AUD", 5_000.0), balance("USD", 1_000.0)])
    return reconciliation_diagnosis(**kwargs)


def row_for(report: dict, section: str, symbol: str) -> dict:
    return next(row for row in report[section] if row["symbol"] == symbol)


def currency(report: dict, code: str) -> dict:
    return next(row for row in report["currencies"] if row["currency"] == code)


def test_agreeing_records_with_full_protection_and_cash_evidence_reconcile() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0)],
        local_positions=[position("NVDA", 10.0)],
        protective_orders=[protective("NVDA", 10.0)],
    )

    assert report["status"] == MonitorStatus.RECONCILED
    assert report["read_only"] is True
    assert report["missing_evidence"] == []
    assert row_for(report, "holdings", "NVDA")["status"] == HoldingStatus.MATCHED
    assert row_for(report, "protection", "NVDA")["status"] == ProtectionStatus.COVERED
    assert currency(report, "USD")["status"] == BorrowStatus.NO_BORROW
    assert report["summary"]["matched"] == 1
    assert report["summary"]["positions_protected"] == 1


def test_each_holding_disagreement_is_named_with_both_sides_provenance() -> None:
    """Drift, broker-only and application-only are three different defects."""
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0), holding("AMD", 5.0)],
        local_positions=[position("NVDA", 8.0), position("IWM", 3.0)],
        protective_orders=[
            protective("NVDA", 10.0),
            protective("AMD", 5.0),
            protective("IWM", 3.0),
        ],
    )

    drift = row_for(report, "holdings", "NVDA")
    assert drift["status"] == HoldingStatus.QUANTITY_MISMATCH
    assert drift["reason"] == "quantity_differs_beyond_tolerance"
    assert (drift["broker"]["quantity"], drift["application"]["quantity"]) == (10.0, 8.0)
    assert drift["quantity_delta"] == -2.0
    assert drift["broker"]["snapshot_id"] == "snapshot-1"
    assert drift["broker"]["source"] == "portfolio_snapshot_payload"
    assert drift["application"]["position_id"] == "position-nvda"
    assert drift["application"]["source"] == "positions_table"
    assert drift["broker"]["age_seconds"] == 120.0

    broker_only = row_for(report, "holdings", "AMD")
    assert broker_only["status"] == HoldingStatus.BROKER_ONLY
    assert broker_only["application"] is None

    app_only = row_for(report, "holdings", "IWM")
    assert app_only["status"] == HoldingStatus.APPLICATION_ONLY
    assert app_only["broker"] is None

    assert report["status"] == MonitorStatus.MISMATCH
    assert report["summary"]["mismatched"] == 3
    assert (report["summary"]["broker_only"], report["summary"]["application_only"]) == (1, 1)


def test_matching_quantities_with_diverging_marks_are_a_value_mismatch() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0, market_value=1_000.0)],
        local_positions=[position("NVDA", 10.0, market_value=1_500.0)],
        protective_orders=[protective("NVDA", 10.0)],
    )

    row = row_for(report, "holdings", "NVDA")
    assert row["status"] == HoldingStatus.MARKET_VALUE_MISMATCH
    assert row["market_value_delta"] == 500.0
    assert row["quantity_delta"] == 0.0


def test_quantity_tolerance_absorbs_representation_noise_but_not_a_share() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0)],
        local_positions=[position("NVDA", 10.0 + 1e-9)],
        protective_orders=[protective("NVDA", 10.0)],
    )
    assert row_for(report, "holdings", "NVDA")["status"] == HoldingStatus.MATCHED

    one_share = diagnose(
        broker_holdings=[holding("NVDA", 10.0)],
        local_positions=[position("NVDA", 11.0)],
        protective_orders=[protective("NVDA", 11.0)],
    )
    assert row_for(one_share, "holdings", "NVDA")["status"] == HoldingStatus.QUANTITY_MISMATCH


def test_partial_and_absent_protection_are_separated_and_sized() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0), holding("AMD", 4.0)],
        local_positions=[position("NVDA", 10.0), position("AMD", 4.0)],
        protective_orders=[protective("NVDA", 6.0)],
    )

    partial = row_for(report, "protection", "NVDA")
    assert partial["status"] == ProtectionStatus.PARTIAL
    assert (partial["covered_quantity"], partial["uncovered_quantity"]) == (6.0, 4.0)
    assert partial["protective_orders"][0]["order_id"] == "order-nvda"
    assert partial["protective_orders"][0]["stop_price"] == 90.0
    assert partial["quantity_basis"] == "broker_holdings"

    naked = row_for(report, "protection", "AMD")
    assert naked["status"] == ProtectionStatus.UNPROTECTED
    assert naked["reason"] == "no_working_protective_order_on_reducing_side"
    assert naked["protective_orders"] == []

    assert report["summary"]["positions_partially_protected"] == 1
    assert report["summary"]["positions_unprotected"] == 1
    assert report["summary"]["positions_protected"] == 0


def test_a_resting_limit_or_wrong_side_order_is_not_protection() -> None:
    """Both appear in the raw order list; neither stands between us and a gap."""
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0)],
        local_positions=[position("NVDA", 10.0)],
        protective_orders=[
            protective("NVDA", 10.0, order_type="limit", order_id="take-profit"),
            protective("NVDA", 10.0, side="buy", order_id="wrong-side"),
        ],
    )

    row = row_for(report, "protection", "NVDA")
    assert row["status"] == ProtectionStatus.UNPROTECTED
    assert {item["order_id"]: item["reason"] for item in row["disregarded_orders"]} == {
        "take-profit": "order_type_is_not_protective",
        "wrong-side": "wrong_side_for_this_position",
    }


def test_a_short_position_is_protected_by_a_buy_stop_not_a_sell_stop() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", -10.0)],
        local_positions=[position("NVDA", -10.0)],
        protective_orders=[protective("NVDA", 10.0, side="buy")],
    )

    row = row_for(report, "protection", "NVDA")
    assert (row["required_side"], row["status"]) == ("buy", ProtectionStatus.COVERED)


def test_protection_falls_back_to_the_application_size_when_only_it_holds_the_key() -> None:
    report = diagnose(
        broker_holdings=[],
        local_positions=[position("IWM", 3.0)],
        protective_orders=[protective("IWM", 3.0)],
    )

    row = row_for(report, "protection", "IWM")
    assert (row["quantity_basis"], row["status"]) == (
        "application_positions",
        ProtectionStatus.COVERED,
    )


def test_a_stop_without_a_venue_still_covers_its_position() -> None:
    report = diagnose(
        broker_holdings=[holding("BHP", 10.0, venue="AU", currency="AUD")],
        local_positions=[position("BHP", 10.0, venue="AU", currency="AUD")],
        protective_orders=[protective("BHP", 10.0, venue=None)],
    )

    assert row_for(report, "protection", "BHP")["status"] == ProtectionStatus.COVERED


def test_a_negative_foreign_balance_is_reported_as_a_borrow_with_its_evidence() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0)],
        local_positions=[position("NVDA", 10.0)],
        protective_orders=[protective("NVDA", 10.0)],
        currency_balances=[
            balance("AUD", 5_000.0),
            balance("USD", -2_000.0, source_tag="CashBalance"),
        ],
    )

    usd = currency(report, "USD")
    assert usd["status"] == BorrowStatus.BORROW_OBSERVED
    assert usd["foreign_borrow"] is True
    assert usd["reason"] == "negative_foreign_currency_balance_is_foreign_borrow"
    assert usd["balance"] == -2_000.0
    assert usd["holdings_in_currency"] == ["NVDA"]
    assert usd["evidence"]["source_tag"] == "CashBalance"
    assert usd["evidence"]["is_aggregate_fallback"] is False
    assert usd["evidence"]["account_id_reference"] == "acct_***1234"
    assert report["summary"]["foreign_borrows"] == 1
    # A borrow backed by raw evidence is a fact, not a missing record.
    assert report["missing_evidence"] == []
    assert report["status"] == MonitorStatus.RECONCILED


def test_a_negative_base_balance_is_a_borrow_but_not_a_foreign_one() -> None:
    report = diagnose(currency_balances=[balance("AUD", -500.0)])

    aud = currency(report, "AUD")
    assert aud["status"] == BorrowStatus.BORROW_OBSERVED
    assert aud["foreign_borrow"] is False
    assert aud["reason"] == "negative_base_currency_balance_is_margin_borrow"
    assert report["summary"]["foreign_borrows"] == 0


def test_only_an_aggregate_cash_total_cannot_rule_a_borrow_in_or_out() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0)],
        local_positions=[position("NVDA", 10.0)],
        protective_orders=[protective("NVDA", 10.0)],
        currency_balances=[
            balance("AUD", 5_000.0, source_tag="TotalCashValue", is_aggregate_fallback=True)
        ],
    )

    assert currency(report, "AUD")["status"] == BorrowStatus.EVIDENCE_AGGREGATE_ONLY
    assert currency(report, "USD")["status"] == BorrowStatus.EVIDENCE_MISSING
    assert currency(report, "USD")["reason"] == "no_persisted_currency_balance_row"
    reasons = {(item["evidence"], item.get("currency")) for item in report["missing_evidence"]}
    assert reasons == {("currency_balance", "AUD"), ("currency_balance", "USD")}
    assert report["status"] == MonitorStatus.EVIDENCE_MISSING
    assert all(
        item["effect"] == "foreign_borrow_can_be_neither_confirmed_nor_ruled_out"
        for item in report["missing_evidence"]
    )


def test_the_newest_balance_per_currency_decides_and_older_rows_do_not() -> None:
    report = diagnose(
        currency_balances=[
            balance("AUD", 5_000.0),
            balance("USD", -900.0, collected_at=BROKER_AT - timedelta(hours=2)),
            balance("USD", 400.0, collected_at=BROKER_AT),
        ]
    )

    usd = currency(report, "USD")
    assert (usd["status"], usd["balance"]) == (BorrowStatus.NO_BORROW, 400.0)


def test_no_broker_snapshot_is_missing_evidence_not_an_empty_book() -> None:
    report = diagnose(
        broker_holdings=[],
        broker_holdings_observed=False,
        broker_observed_at=None,
        local_positions=[position("NVDA", 10.0)],
        protective_orders=[protective("NVDA", 10.0)],
    )

    assert report["status"] == MonitorStatus.EVIDENCE_MISSING
    assert report["holdings"] == []
    assert report["missing_evidence"][0] == {
        "evidence": "broker_holdings",
        "reason": "no_persisted_broker_holdings_snapshot_in_window",
        "effect": "holding_agreement_cannot_be_established_absence_is_not_a_flat_book",
    }
    # The local position is still checked for cover: its risk did not pause.
    assert row_for(report, "protection", "NVDA")["status"] == ProtectionStatus.COVERED


def test_a_snapshot_that_recorded_no_position_list_says_so() -> None:
    report = diagnose(broker_holdings=[], broker_holdings_observed=False)

    assert report["missing_evidence"][0]["reason"] == (
        "persisted_broker_snapshot_recorded_no_position_list"
    )


def test_holdings_older_than_the_declared_age_are_declared_stale() -> None:
    report = diagnose(
        broker_holdings=[holding("NVDA", 10.0)],
        local_positions=[position("NVDA", 10.0)],
        protective_orders=[protective("NVDA", 10.0)],
        max_evidence_age_seconds=60,
    )

    stale = next(
        item for item in report["missing_evidence"] if item["evidence"] == "broker_holdings"
    )
    assert stale["reason"] == "persisted_broker_holdings_older_than_max_evidence_age"
    assert (stale["age_seconds"], stale["max_evidence_age_seconds"]) == (120.0, 60)
    assert report["status"] == MonitorStatus.EVIDENCE_MISSING
    assert report["broker_holdings_age_seconds"] == 120.0


def test_the_same_inputs_replay_to_the_same_report() -> None:
    def run() -> dict:
        return diagnose(
            broker_holdings=[holding("NVDA", 10.0), holding("AMD", 5.0)],
            local_positions=[position("NVDA", 8.0)],
            protective_orders=[protective("NVDA", 4.0)],
        )

    assert run() == run()


def test_unusable_bounds_and_tolerances_are_errors_not_quiet_defaults() -> None:
    with pytest.raises(ValueError, match="now_must_be_timezone_aware"):
        diagnose(now=datetime(2026, 10, 16, 3, 0))
    with pytest.raises(ValueError, match="quantity_tolerance"):
        diagnose(quantity_tolerance=-1.0)
    with pytest.raises(ValueError, match="market_value_tolerance_pct"):
        diagnose(market_value_tolerance_pct=-0.5)
    with pytest.raises(ValueError, match="max_evidence_age_seconds"):
        diagnose(max_evidence_age_seconds=0)


# --- persisted rows --------------------------------------------------------


def snapshot_row(*, as_of: datetime, positions: list[dict] | None, base: str = "AUD"):
    payload: dict = {"account": {"base_currency": base}}
    if positions is not None:
        payload["positions"] = positions
    return PortfolioSnapshot(
        id=uuid4(),
        as_of=as_of,
        equity=10_000.0,
        cash=5_000.0,
        cash_pct=50.0,
        gross_exposure_pct=50.0,
        payload=payload,
    )


def position_row(symbol: str, qty: float, *, as_of: datetime, venue="US", currency_code="USD"):
    return Position(
        id=uuid4(),
        symbol=symbol,
        quantity=qty,
        avg_entry_price=100.0,
        market_value=qty * 100.0,
        cost_basis=qty * 100.0,
        unrealized_pnl=0.0,
        venue=venue,
        currency=currency_code,
        as_of=as_of,
    )


def order_row(symbol: str, qty: float, *, order_type="stop", status="ACCEPTED", side="sell"):
    return Order(
        id=uuid4(),
        idempotency_key=f"protect-stop:{symbol}:{status}:{order_type}:{uuid4()}",
        symbol=symbol,
        side=side,
        qty=qty,
        order_type=order_type,
        status=status,
        stop_price=90.0,
        raw_payload={},
    )


def balance_row(code: str, amount: float, *, collected_at: datetime, aggregate=False):
    return AccountCurrencyBalanceSnapshot(
        id=uuid4(),
        account_id_reference="acct_***1234",
        currency=code,
        source_tag="TotalCashValue" if aggregate else "CashBalance",
        raw_value=str(amount),
        balance=amount,
        is_aggregate_fallback=aggregate,
        collected_at=collected_at,
    )


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as sess:
        yield sess
    await engine.dispose()


async def _seed(session: AsyncSession, *, local_qty: float = 10.0) -> None:
    session.add(
        snapshot_row(
            as_of=BROKER_AT,
            positions=[
                {
                    "symbol": "NVDA",
                    "venue": "US",
                    "currency": "USD",
                    "quantity": 10.0,
                    "market_value": 1_000.0,
                }
            ],
        )
    )
    session.add(position_row("NVDA", local_qty, as_of=BROKER_AT))
    session.add(order_row("NVDA", 10.0))
    session.add(balance_row("AUD", 5_000.0, collected_at=BROKER_AT))
    session.add(balance_row("USD", -2_000.0, collected_at=BROKER_AT))
    await session.commit()


@pytest.mark.asyncio
async def test_the_store_reads_every_record_from_disk_and_reconciles(
    session: AsyncSession,
) -> None:
    await _seed(session)

    report = await broker_reconciliation_monitor_report(session, now=NOW)

    assert report["status"] == MonitorStatus.RECONCILED
    assert report["base_currency"] == "AUD"
    assert row_for(report, "holdings", "NVDA")["status"] == HoldingStatus.MATCHED
    assert row_for(report, "protection", "NVDA")["status"] == ProtectionStatus.COVERED
    assert currency(report, "USD")["foreign_borrow"] is True
    assert report["sources"]["application_positions"] == "positions_table_current_rows"
    assert report["sources"]["position_rows_read"] == 1
    assert report["sources"]["broker_snapshot_id"] == str(
        (await session.execute(select(PortfolioSnapshot.id))).scalar_one()
    )
    assert report["truncated"] == {
        "positions": False,
        "working_orders": False,
        "currency_balances": False,
    }


@pytest.mark.asyncio
async def test_the_store_finds_drift_and_writes_nothing_while_doing_it(
    session: AsyncSession,
) -> None:
    await _seed(session, local_qty=7.0)

    report = await broker_reconciliation_monitor_report(session, now=NOW)

    assert report["status"] == MonitorStatus.MISMATCH
    assert row_for(report, "holdings", "NVDA")["quantity_delta"] == -3.0
    # Nothing the monitor read was corrected, closed or recorded.
    assert (
        await session.execute(select(Position.quantity).where(Position.symbol == "NVDA"))
    ).scalar_one() == 7.0
    assert (await session.execute(select(func.count()).select_from(Order))).scalar_one() == 1
    assert (await session.execute(select(func.count()).select_from(SystemEvent))).scalar_one() == 0


@pytest.mark.asyncio
async def test_a_filled_stop_no_longer_protects_and_the_store_knows_it(
    session: AsyncSession,
) -> None:
    await _seed(session)
    for row in (await session.execute(select(Order))).scalars():
        row.status = "FILLED"
    await session.commit()

    report = await broker_reconciliation_monitor_report(session, now=NOW)

    assert row_for(report, "protection", "NVDA")["status"] == ProtectionStatus.UNPROTECTED
    assert report["sources"]["working_order_rows_read"] == 0


@pytest.mark.asyncio
async def test_a_snapshot_outside_the_lookback_is_not_evidence_for_now(
    session: AsyncSession,
) -> None:
    session.add(snapshot_row(as_of=NOW - timedelta(days=3), positions=[]))
    session.add(position_row("NVDA", 10.0, as_of=NOW - timedelta(days=3)))
    await session.commit()

    report = await broker_reconciliation_monitor_report(session, now=NOW, lookback_seconds=3_600)

    assert report["broker_holdings_observed"] is False
    assert report["missing_evidence"][0]["reason"] == (
        "no_persisted_broker_holdings_snapshot_in_window"
    )


@pytest.mark.asyncio
async def test_a_payload_without_a_position_list_is_not_a_flat_book(
    session: AsyncSession,
) -> None:
    session.add(snapshot_row(as_of=BROKER_AT, positions=None))
    await session.commit()

    report = await broker_reconciliation_monitor_report(session, now=NOW)

    assert report["broker_holdings_observed"] is False
    assert report["missing_evidence"][0]["reason"] == (
        "persisted_broker_snapshot_recorded_no_position_list"
    )
    assert report["broker_observed_at"] == BROKER_AT.isoformat()


@pytest.mark.asyncio
async def test_a_truncated_read_is_declared_instead_of_under_reporting(
    session: AsyncSession,
) -> None:
    await _seed(session)
    session.add(position_row("AMD", 4.0, as_of=BROKER_AT))
    await session.commit()

    report = await broker_reconciliation_monitor_report(session, now=NOW, position_limit=1)

    assert report["truncated"]["positions"] is True
    assert report["sources"]["position_rows_read"] == 1


@pytest.mark.asyncio
async def test_out_of_range_bounds_are_rejected(session: AsyncSession) -> None:
    for kwargs, match in (
        ({"lookback_seconds": 0}, "lookback_seconds"),
        ({"position_limit": 0}, "position_limit"),
        ({"order_limit": 10**9}, "order_limit"),
        ({"balance_limit": 0}, "balance_limit"),
    ):
        with pytest.raises(ValueError, match=match):
            await broker_reconciliation_monitor_report(session, now=NOW, **kwargs)


@pytest.mark.asyncio
async def test_an_unchanged_finding_is_recorded_once(session: AsyncSession) -> None:
    await _seed(session, local_qty=7.0)

    first = await broker_reconciliation_monitor_report(session, now=NOW)
    event_id = await persist_monitor_diagnostic(session, first)
    # A later read of the same rows is the same finding, not a second one.
    again = await broker_reconciliation_monitor_report(session, now=NOW + timedelta(minutes=5))
    assert await persist_monitor_diagnostic(session, again) == event_id
    await session.commit()

    rows = list((await session.execute(select(SystemEvent))).scalars())
    assert len(rows) == 1
    assert rows[0].event_type == EVENT_TYPE
    assert rows[0].level == "warning"
    assert rows[0].context["status"] == MonitorStatus.MISMATCH
    assert rows[0].context["holdings"][0]["quantity_delta"] == -3.0
    assert "mismatched=1" in rows[0].message
    assert str(rows[0].id) == diagnostic_event_id(first)


@pytest.mark.asyncio
async def test_a_changed_finding_is_recorded_as_a_new_diagnostic(
    session: AsyncSession,
) -> None:
    await _seed(session, local_qty=7.0)
    drifted = await broker_reconciliation_monitor_report(session, now=NOW)
    await persist_monitor_diagnostic(session, drifted)

    # The whole row is repaired: a mark left at the old size is itself a
    # mismatch, so quantity alone would not return the book to agreement.
    for row in (await session.execute(select(Position))).scalars():
        row.quantity = 10.0
        row.market_value = 1_000.0
    await session.commit()
    repaired = await broker_reconciliation_monitor_report(session, now=NOW)
    await persist_monitor_diagnostic(session, repaired)
    await session.commit()

    rows = list((await session.execute(select(SystemEvent).order_by(SystemEvent.level))).scalars())
    assert {row.context["status"] for row in rows} == {
        MonitorStatus.MISMATCH,
        MonitorStatus.RECONCILED,
    }
    assert len(rows) == 2


# --- HTTP contract ---------------------------------------------------------


@pytest.fixture
def http_client(tmp_path):
    """TestClient on a file-backed SQLite DB shared across event loops."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'reconciliation.db'}"
    engine = create_async_engine(url, poolclass=NullPool)
    recent = datetime.now(UTC) - timedelta(minutes=1)

    async def _prepare() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as sess:
            sess.add(
                snapshot_row(
                    as_of=recent,
                    positions=[
                        {
                            "symbol": "NVDA",
                            "venue": "US",
                            "currency": "USD",
                            "quantity": 10.0,
                            "market_value": 1_000.0,
                        }
                    ],
                )
            )
            sess.add(position_row("NVDA", 7.0, as_of=recent))
            sess.add(balance_row("AUD", 5_000.0, collected_at=recent))
            sess.add(balance_row("USD", -2_000.0, collected_at=recent))
            await sess.commit()
        await engine.dispose()

    asyncio.run(_prepare())
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with factory() as sess:
            yield sess

    def count_events() -> int:
        """Count diagnostics on the same file DB, outside the request path."""

        async def _count() -> int:
            reader = create_async_engine(url, poolclass=NullPool)
            async with async_sessionmaker(reader)() as sess:
                total = (
                    await sess.execute(select(func.count()).select_from(SystemEvent))
                ).scalar_one()
            await reader.dispose()
            return int(total)

        return asyncio.run(_count())

    fastapi_app.dependency_overrides[get_db_session] = _override_db
    client = TestClient(fastapi_app)
    client.count_events = count_events
    try:
        yield client
    finally:
        fastapi_app.dependency_overrides.pop(get_db_session, None)
        asyncio.run(engine.dispose())


def test_the_endpoint_serves_the_report_and_writes_nothing(http_client) -> None:
    response = http_client.get(MONITOR)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == "broker_reconciliation_monitor_v1"
    assert body["read_only"] is True
    assert body["status"] == "MISMATCH"
    assert body["holdings"][0]["status"] == "QUANTITY_MISMATCH"
    assert body["holdings"][0]["quantity_delta"] == -3.0
    assert body["protection"][0]["status"] == "UNPROTECTED"
    assert next(row for row in body["currencies"] if row["currency"] == "USD")["foreign_borrow"]
    assert "code_sha" in body and "config_hash" in body

    # A read must leave no diagnostic behind; only the record endpoint writes.
    assert http_client.get(MONITOR).json()["status"] == "MISMATCH"
    assert http_client.count_events() == 0


def test_the_record_endpoint_persists_one_diagnostic_and_no_other_change(http_client) -> None:
    first = http_client.post(f"{MONITOR}/record")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["report"]["status"] == "MISMATCH"

    second = http_client.post(f"{MONITOR}/record")
    assert second.json()["event_id"] == body["event_id"]
    assert http_client.count_events() == 1


def test_the_endpoint_rejects_an_out_of_range_lookback(http_client) -> None:
    assert http_client.get(MONITOR, params={"lookback_seconds": 0}).status_code == 422
    assert http_client.get(MONITOR, params={"quantity_tolerance": -1}).status_code == 422
