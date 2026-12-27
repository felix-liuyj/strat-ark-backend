"""调用 Freqtrade 隔离回测，核对实际交易与期末余额，按 UTC 汇总已实现权益。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from statistics import mean

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from libs.integrations.freqtrade import OrchestratorConfig

__all__ = (
    "BacktestDataUnavailableError",
    "BacktestRunResult",
    "DailyReturnPoint",
    "DrawdownPoint",
    "EquityPoint",
    "PairReturn",
    "run_backtest",
)


@dataclass(frozen=True)
class EquityPoint:
    x: int
    value: float


@dataclass(frozen=True)
class DrawdownPoint:
    x: int
    value: float


@dataclass(frozen=True)
class DailyReturnPoint:
    day: int
    value: float


@dataclass(frozen=True)
class PairReturn:
    name: str
    value: float


@dataclass(frozen=True)
class BacktestRunResult:
    total_return: float
    cagr: float
    max_drawdown: float
    sharpe: float
    win_rate: float
    profit_factor: float
    avg_duration_hours: float
    trades: int
    best_pair: str
    worst_pair: str
    final_balance: float
    equity_curve: list[EquityPoint]
    drawdown_curve: list[DrawdownPoint]
    daily_returns: list[DailyReturnPoint]
    pair_returns: list[PairReturn]


class BacktestDataUnavailableError(RuntimeError):
    """历史行情不可用，不能执行真实回测。"""


def _pct(value: float) -> float:
    return round(value * 100, 4)


class _Trade(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    pair: str
    profit_abs: float
    close_timestamp: int
    trade_duration: float = Field(ge=0)


class _Report(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    strategy_name: str
    timeframe: str
    starting_balance: float = Field(gt=0)
    final_balance: float
    total_trades: int
    trades: list[_Trade]
    profit_factor: float
    cagr: float
    sharpe: float
    max_drawdown_account: float
    backtest_start_ts: int
    backtest_end_ts: int


def _date(timestamp: int) -> date:
    return datetime.fromtimestamp(timestamp / 1000, tz=UTC).date()


def _summarize(report: _Report, symbol: str, start: date, end: date) -> BacktestRunResult:
    step = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}[report.timeframe]
    first = int(datetime.combine(start, datetime.min.time(), UTC).timestamp()) * 1000
    last = first + ((end - start).days + 1) * 86400000 - step * 60000
    if report.backtest_start_ts != first or report.backtest_end_ts != last:
        raise BacktestDataUnavailableError("历史行情未覆盖完整日期，请缩短日期范围")
    changes: dict[date, float] = {}
    for trade in report.trades:
        day = _date(trade.close_timestamp)
        if trade.pair != symbol or not start <= day <= end:
            raise BacktestDataUnavailableError("成交记录与本次回测条件不符")
        changes[day] = changes.get(day, 0.0) + trade.profit_abs
    balance = peak = report.starting_balance
    equity = [EquityPoint(0, balance)]
    drawdown = [DrawdownPoint(0, 0.0)]
    daily: list[DailyReturnPoint] = []
    for offset in range((end - start).days + 1):
        change = changes.get(start + timedelta(days=offset), 0.0)
        daily.append(DailyReturnPoint(offset + 1, _pct(change / balance) if balance > 0 else 0.0))
        balance += change
        peak = max(balance, peak)
        equity.append(EquityPoint(offset + 1, round(balance, 8)))
        drawdown.append(DrawdownPoint(offset + 1, _pct(balance / peak - 1)))
    if not math.isclose(report.final_balance, balance, abs_tol=0.0001, rel_tol=1e-7):
        raise BacktestDataUnavailableError("回测成交与期末权益不一致，请重新运行")
    total = _pct(balance / report.starting_balance - 1)
    count = len(report.trades)
    return BacktestRunResult(
        total_return=total,
        cagr=_pct(report.cagr),
        max_drawdown=-abs(_pct(report.max_drawdown_account)),
        sharpe=report.sharpe,
        win_rate=_pct(sum(t.profit_abs > 0 for t in report.trades) / count) if count else 0,
        profit_factor=report.profit_factor,
        avg_duration_hours=round(mean(t.trade_duration for t in report.trades) / 60, 4) if count else 0,
        trades=count,
        best_pair=symbol if count else "",
        worst_pair=symbol if count else "",
        final_balance=report.final_balance,
        equity_curve=equity,
        drawdown_curve=drawdown,
        daily_returns=daily,
        pair_returns=[PairReturn(symbol, total)] if count else [],
    )


async def run_backtest(
    *,
    config: OrchestratorConfig,
    strategy_class: str,
    symbol: str,
    timeframe: str,
    start_date: str,
    end_date: str,
    initial_balance: float,
    fee_rate: float,
    slippage_rate: float,
) -> BacktestRunResult:
    if not strategy_class:
        raise BacktestDataUnavailableError("策略尚无已审核的引擎实现，请选择可运行的策略")
    if not config.ready:
        raise BacktestDataUnavailableError("请先在引擎管理中配置 Freqtrade 编排器")
    payload = {
        "strategy": strategy_class,
        "symbol": symbol,
        "timeframe": timeframe,
        "start": start_date,
        "end": end_date,
        "balance": initial_balance,
        # Freqtrade 的 fee 在开仓、平仓时各计一次；滑点按固定单边成本计入。
        "cost": fee_rate + slippage_rate,
    }
    try:
        async with httpx.AsyncClient(timeout=225) as client:
            response = await client.post(
                f"{config.url}/backtests", json=payload, headers={"Authorization": f"Bearer {config.token}"}
            )
            response.raise_for_status()
            report = _Report.model_validate(response.json())
        if (
            report.strategy_name != strategy_class
            or report.timeframe != timeframe
            or report.starting_balance != initial_balance
            or report.total_trades != len(report.trades)
        ):
            raise BacktestDataUnavailableError("回测结果与请求条件不一致，请重新运行")
        return _summarize(report, symbol, date.fromisoformat(start_date), date.fromisoformat(end_date))
    except (httpx.HTTPError, ValidationError, ValueError, OverflowError, OSError) as exc:
        raise BacktestDataUnavailableError("未取得完整回测结果，请检查行情区间和引擎连接后重试") from exc
