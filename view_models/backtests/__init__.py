"""回测中心 ViewModel。"""

import asyncio
import re
from datetime import UTC, date, datetime, timedelta

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from forms.backtests import BacktestCreateForm
from libs.auth.permissions import PermissionChecker
from libs.handler.exceptions import AppServiceException
from libs.integrations import backtest_engine, trading_agents
from libs.integrations.freqtrade import resolve_orchestrator_config
from models.backtests import BacktestStatusEnum, BacktestTask
from models.engine import EngineKindEnum, get_engine_connection_config
from models.strategy import Strategy
from models.user import User
from responses.backtests import (
    AgentOpinionData,
    BacktestAiReviewData,
    BacktestDetailData,
    BacktestMetricsData,
    BacktestResultData,
    BacktestSeriesData,
    BacktestTaskData,
    DailyReturnPointData,
    DrawdownPointData,
    EquityPointData,
    PairReturnData,
)
from view_models.common.base import BaseViewModel

__all__ = (
    "CreateBacktestViewModel",
    "GetBacktestResultViewModel",
    "GetBacktestViewModel",
    "ListBacktestsViewModel",
    "ReviewBacktestViewModel",
    "execute_backtest",
)


def _build_task_summary(task: BacktestTask) -> BacktestTaskData:
    return BacktestTaskData(
        id=task.id,
        engine="freqtrade"
        if (task.result_series or {}).get("strategyClass")
        else ("baseline" if task.status == BacktestStatusEnum.COMPLETED else None),
        strategyName=task.strategy_name,
        symbol=task.symbol,
        timeframe=task.timeframe,
        startDate=task.start_date,
        endDate=task.end_date,
        status=BacktestStatusEnum(task.status),
        totalReturn=task.total_return,
        maxDrawdown=task.max_drawdown,
        sharpe=task.sharpe,
    )


def _build_metrics(task: BacktestTask) -> BacktestMetricsData | None:
    if task.total_return is None:
        return None
    return BacktestMetricsData(
        totalReturn=task.total_return,
        cagr=task.cagr or 0.0,
        maxDrawdown=task.max_drawdown or 0.0,
        sharpe=task.sharpe or 0.0,
        winRate=task.win_rate or 0.0,
        profitFactor=task.profit_factor or 0.0,
        avgDurationHours=task.avg_duration_hours or 0.0,
        trades=task.trades or 0,
        bestPair=task.best_pair or "",
        worstPair=task.worst_pair or "",
        finalBalance=task.final_balance or 0.0,
    )


def _build_series(task: BacktestTask) -> BacktestSeriesData | None:
    series = task.result_series or {}
    if not series:
        return None
    return BacktestSeriesData(
        equityCurve=[EquityPointData(**p) for p in series.get("equityCurve", [])],
        drawdownCurve=[DrawdownPointData(**p) for p in series.get("drawdownCurve", [])],
        dailyReturns=[DailyReturnPointData(**p) for p in series.get("dailyReturns", [])],
        pairReturns=[PairReturnData(**p) for p in series.get("pairReturns", [])],
    )


def _build_ai_review(task: BacktestTask) -> BacktestAiReviewData | None:
    review = task.ai_review
    if not review:
        return None
    return BacktestAiReviewData(
        verdict=review["verdict"],
        strength=review["strength"],
        weakness=review["weakness"],
        suggestion=review["suggestion"],
        summary=review["summary"],
        agents=[AgentOpinionData(**a) for a in review.get("agents", [])],
    )


def _build_detail(task: BacktestTask) -> BacktestDetailData:
    return BacktestDetailData(
        task=_build_task_summary(task),
        metrics=_build_metrics(task),
        series=_build_series(task),
        aiReview=_build_ai_review(task),
    )


def _build_result(task: BacktestTask) -> BacktestResultData:
    return BacktestResultData(
        task=_build_task_summary(task),
        metrics=_build_metrics(task),
        series=_build_series(task),
    )


def _serialize_series(result: backtest_engine.BacktestRunResult) -> dict:
    """将引擎产出的各序列转为可 JSON 落库的字典。"""
    return {
        "equityCurve": [{"x": p.x, "value": p.value} for p in result.equity_curve],
        "drawdownCurve": [{"x": p.x, "value": p.value} for p in result.drawdown_curve],
        "dailyReturns": [{"day": p.day, "value": p.value} for p in result.daily_returns],
        "pairReturns": [{"name": p.name, "value": p.value} for p in result.pair_returns],
    }


def _dates(form: BacktestCreateForm) -> tuple[date, date]:
    try:
        start = date.fromisoformat(form.startDate)
        end = date.fromisoformat(form.endDate)
    except ValueError as exc:
        raise AppServiceException("请填写完整的回测日期") from exc
    if start.year < 2002 or start > end or end >= datetime.now(UTC).date():
        raise AppServiceException("请按先后顺序选择已结束的 UTC 日期")
    if form.feeRate + form.slippageRate >= 1:
        raise AppServiceException("手续费与滑点之和必须小于 100%")
    return start, end


async def _strategy(db: AsyncSession, user_id: int, form: BacktestCreateForm) -> Strategy:
    match = (
        Strategy.id == form.strategyId if form.strategyId is not None else Strategy.name == form.strategyName.strip()
    )
    found = list(
        await db.scalars(
            select(Strategy).where(match, or_(Strategy.user_id == user_id, Strategy.is_builtin.is_(True))).limit(2)
        )
    )
    if len(found) != 1:
        raise AppServiceException("请重新选择可用的策略")
    strategy = found[0]
    if not strategy.freqtrade_class:
        raise AppServiceException("请先选择有引擎实现的策略，导入源码不能直接运行")
    return strategy


async def _reserve_task(db: AsyncSession, task: BacktestTask) -> None:
    # 序列化同一账号的受理阶段，运行时释放事务和连接。
    await db.get(User, task.user_id, with_for_update=True)
    active = await db.scalars(
        select(BacktestTask)
        .where(
            BacktestTask.user_id == task.user_id,
            BacktestTask.status == BacktestStatusEnum.RUNNING,
        )
        .with_for_update()
    )
    now = await db.scalar(select(func.current_timestamp()))
    for row in active:
        if row.created_at < now.replace(tzinfo=None) - timedelta(minutes=5):
            row.status = BacktestStatusEnum.FAILED
            row.error_message = "回测进程中断，请重新运行"
        elif all(
            getattr(row, k) == getattr(task, k)
            for k in (
                "strategy_id",
                "symbol",
                "timeframe",
                "start_date",
                "end_date",
                "initial_balance",
                "fee_rate",
                "slippage_rate",
            )
        ):
            raise AppServiceException("相同回测正在运行，请查看最近任务")
    db.add(task)
    await db.commit()


def _complete_task(task: BacktestTask, result: backtest_engine.BacktestRunResult, strategy_class: str) -> None:
    task.total_return = result.total_return
    task.cagr = result.cagr
    task.max_drawdown = result.max_drawdown
    task.sharpe = result.sharpe
    task.win_rate = result.win_rate
    task.profit_factor = result.profit_factor
    task.avg_duration_hours = result.avg_duration_hours
    task.trades = result.trades
    task.best_pair = result.best_pair
    task.worst_pair = result.worst_pair
    task.final_balance = result.final_balance
    task.result_series = _serialize_series(result) | {"strategyClass": strategy_class}
    task.status = BacktestStatusEnum.COMPLETED


async def execute_backtest(db: AsyncSession, user_id: int, form: BacktestCreateForm) -> BacktestTask:
    start, end = _dates(form)
    symbol = form.symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,30}/USDT", symbol):
        raise AppServiceException("请使用 USDT 交易对，例如 BTC/USDT")
    if form.timeframe not in {"5m", "15m", "1h", "4h", "1d"}:
        raise AppServiceException("请选择可用的回测周期")
    strategy = await _strategy(db, user_id, form)
    config = resolve_orchestrator_config(await get_engine_connection_config(db, EngineKindEnum.FREQTRADE))
    task = BacktestTask(
        user_id=user_id,
        strategy_id=strategy.id,
        strategy_name=strategy.name,
        symbol=symbol,
        timeframe=form.timeframe,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        initial_balance=form.initialBalance,
        fee_rate=form.feeRate,
        slippage_rate=form.slippageRate,
        status=BacktestStatusEnum.RUNNING,
    )
    await _reserve_task(db, task)
    try:
        result = await backtest_engine.run_backtest(
            config=config,
            strategy_class=strategy.freqtrade_class,
            symbol=task.symbol,
            timeframe=task.timeframe,
            start_date=task.start_date,
            end_date=task.end_date,
            initial_balance=task.initial_balance,
            fee_rate=task.fee_rate,
            slippage_rate=task.slippage_rate,
        )
    except (Exception, asyncio.CancelledError) as exc:
        task.status = BacktestStatusEnum.FAILED
        task.error_message = str(exc) if isinstance(exc, backtest_engine.BacktestDataUnavailableError) else "回测中断"
        await db.commit()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise AppServiceException(task.error_message) from exc
    _complete_task(task, result, strategy.freqtrade_class)
    await db.commit()
    await db.refresh(task)
    return task


class CreateBacktestViewModel(BaseViewModel):
    """创建并运行回测任务（同步使用真实行情计算结果）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: BacktestCreateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        task = await execute_backtest(self.db, int(self.checker.user_id), self.form)
        self.operating_successfully(_build_detail(task))


class ListBacktestsViewModel(BaseViewModel):
    """当前用户的回测任务列表（按创建时间倒序）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        tasks = (
            await self.db.scalars(
                select(BacktestTask)
                .where(BacktestTask.user_id == int(self.checker.user_id))
                .order_by(BacktestTask.created_at.desc())
            )
        ).all()
        self.operating_successfully([_build_task_summary(t) for t in tasks])


class GetBacktestViewModel(BaseViewModel):
    """回测任务详情（指标 + 序列 + AI 复盘）。"""

    def __init__(self, request: Request, db: AsyncSession, task_id: int, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.task_id = task_id
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        task = await self.db.get(BacktestTask, self.task_id)
        if task is None or task.user_id != int(self.checker.user_id):
            self.not_found("回测任务不存在")
            return

        self.operating_successfully(_build_detail(task))


class GetBacktestResultViewModel(BaseViewModel):
    """回测任务结果（指标 + 序列）。"""

    def __init__(self, request: Request, db: AsyncSession, task_id: int, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.task_id = task_id
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        task = await self.db.get(BacktestTask, self.task_id)
        if task is None or task.user_id != int(self.checker.user_id):
            self.not_found("回测任务不存在")
            return

        self.operating_successfully(_build_result(task))


class ReviewBacktestViewModel(BaseViewModel):
    """对回测结果发起 AI 多智能体复盘（调 TradingAgents 网关）。"""

    def __init__(self, request: Request, db: AsyncSession, task_id: int, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.task_id = task_id
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        task = await self.db.get(BacktestTask, self.task_id)
        if task is None or task.user_id != int(self.checker.user_id):
            self.not_found("回测任务不存在")
            return
        if task.status != BacktestStatusEnum.COMPLETED or task.total_return is None:
            self.illegal_parameters("回测尚未完成，无法复盘")
            return

        if not (task.result_series or {}).get("strategyClass"):
            self.illegal_parameters("历史基线未执行策略，请重新回测后复盘")
            return
        gateway = trading_agents.resolve_gateway_config(
            await get_engine_connection_config(self.db, EngineKindEnum.TRADINGAGENTS)
        )
        try:
            review = await trading_agents.review_backtest(
                strategy_name=task.strategy_name,
                symbol=task.symbol,
                total_return=task.total_return,
                max_drawdown=task.max_drawdown or 0.0,
                sharpe=task.sharpe or 0.0,
                gateway=gateway,
            )
        except trading_agents.GatewayUnavailableError as exc:
            self.operating_failed(str(exc))
            return
        task.ai_review = {
            "verdict": review.verdict,
            "strength": review.strength,
            "weakness": review.weakness,
            "suggestion": review.suggestion,
            "summary": review.summary,
            "agents": [
                {
                    "role": a.role.value,
                    "name": a.name,
                    "stance": a.stance,
                    "summary": a.summary,
                    "points": a.points,
                }
                for a in review.agents
            ],
        }
        await self.db.commit()
        await self.db.refresh(task)

        self.operating_successfully(_build_detail(task))
