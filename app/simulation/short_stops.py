"""Paired paper replay of one short-book long signal at the opening auction."""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, model_validator

from app.execution.sizing import SizingInput, size_position
from app.universe.horizons import policy_for, suggested_long_stop


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Bar(Input):
    day: date
    open: PositiveFloat
    low: PositiveFloat
    close: PositiveFloat
    fx: PositiveFloat  # base currency per quote currency, constant within session

    @model_validator(mode="after")
    def check_prices(self):
        if self.low > min(self.open, self.close):
            raise ValueError("low exceeds open or close")
        return self


class Replay(Input):
    symbol: str = Field(min_length=1)
    horizon: Literal["short"]
    entry_day: date
    bars: list[Bar]
    support_sessions: int = Field(default=5, ge=1)
    prior_atr: PositiveFloat | None = None
    fixed_shares: int = Field(gt=0)
    equity_quote: PositiveFloat
    risk_pct: PositiveFloat = Field(le=100)
    position_cap_pct: PositiveFloat = Field(le=100)
    commission_bps: Annotated[float, Field(ge=0, lt=10000)]
    slippage_bps: Annotated[float, Field(ge=0, lt=10000)]

    @model_validator(mode="after")
    def check_sessions(self):
        days = [bar.day for bar in self.bars]
        if days != sorted(set(days)) or self.entry_day not in days:
            raise ValueError("ordered unique sessions including entry_day required")
        if days.index(self.entry_day) < self.support_sessions:
            raise ValueError("insufficient completed support sessions")
        return self


def compare(case: Replay) -> dict:
    start = next(i for i, bar in enumerate(case.bars) if bar.day == case.entry_day)
    first = case.bars[start]
    baseline = suggested_long_stop(
        reference=first.open, atr=case.prior_atr, policy=policy_for("short")
    )
    support = min(bar.low for bar in case.bars[start - case.support_sessions : start])
    slip = case.slippage_bps / 10000
    fee = case.commission_bps / 10000
    entry = first.open * (1 + slip)
    rows = []
    for mode in ("fixed", "risk"):
        for method, stop in (("existing", baseline), ("support", support)):
            row = dict(mode=mode, method=method, stop=stop)
            rows.append(row)
            if stop is None or stop >= first.open:
                row.update(status="invalid_initial_stop")
                continue
            qty = case.fixed_shares
            if mode == "risk":
                sizing = size_position(
                    SizingInput(
                        portfolio_equity=case.equity_quote,
                        risk_per_trade_pct=case.risk_pct,
                        entry_price=entry,
                        stop_price=stop,
                        max_position_pct=case.position_cap_pct,
                        available_buying_power=case.equity_quote,
                        min_cash_pct=0,
                        fractionable=False,
                    )
                )
                if not sizing.approved:
                    row.update(status=sizing.reason)
                    continue
                qty = sizing.quantity
            bar = case.bars[-1]
            raw, reason = bar.close, "end_of_replay"
            for session in case.bars[start:]:
                if session.low <= stop:
                    bar = session
                    raw = min(stop, bar.open)
                    reason = "gap" if bar.open < stop else "stop"
                    break
            fill = raw * (1 - slip)
            proceeds = qty * fill * (1 - fee)
            quote = proceeds - qty * entry * (1 + fee)
            fx_effect = proceeds * (bar.fx - first.fx)
            row.update(
                status=reason,
                quantity=qty,
                exit_day=str(bar.day),
                entry_fill=entry,
                exit_fill=fill,
                commission_quote=qty * (entry + fill) * fee,
                slippage_quote=qty * (entry - first.open + raw - fill),
                net_quote=quote,
                price_net_base=quote * first.fx,
                fx_effect_base=fx_effect,
                total_base=quote * first.fx + fx_effect,
            )
    return dict(symbol=case.symbol, entry_day=str(first.day), rows=rows)
