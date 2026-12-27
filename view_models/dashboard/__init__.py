"""Dashboard 聚合 ViewModel。"""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from libs.auth.permissions import PermissionChecker
from libs.equity_history import read_history
from libs.handler.exceptions import AppServiceException
from libs.integrations import freqtrade as ft
from models.ai import AgentReport, AgentReportTypeEnum
from models.bot import Bot, BotRunModeEnum, BotStatusEnum
from models.exchange import ExchangeAccount
from models.notification import Notification
from models.risk import RiskEvent, RiskRule, RiskRuleTypeEnum
from models.signals import Signal
from models.strategy import Strategy
from responses.dashboard import (
    DashboardAiSummaryResponseData,
    DashboardBotResponseData,
    DashboardMetricResponseData,
    DashboardOverviewResponseData,
    DashboardPositionResponseData,
    DashboardRiskLimitResponseData,
    DashboardRiskStatusResponseData,
    DashboardSignalResponseData,
    DashboardTopbarResponseData,
)
from view_models.common.base import BaseViewModel
from view_models.risk import _materialize, _rules
from view_models.trades import _gather, _running_instances, _snapshot, _stats

__all__ = ("GetDashboardOverviewViewModel",)

_RISK_LIMIT_LABELS = {
    RiskRuleTypeEnum.DAILY_LOSS_LIMIT: ("dailyLoss", "dashboard.dailyLossLimit"),
    RiskRuleTypeEnum.MAX_DRAWDOWN: ("maxDrawdown", "dashboard.maxDrawdownLimit"),
    RiskRuleTypeEnum.MAX_POSITION_SIZE: ("singleExposure", "dashboard.singleExposure"),
    RiskRuleTypeEnum.COOLDOWN: ("losingStreak", "dashboard.losingStreak"),
}
_RISK_LEVEL_KEYS = {"high": "strategy.riskHigh", "low": "strategy.riskLow", "medium": "strategy.riskMed"}


class GetDashboardOverviewViewModel(BaseViewModel):
    """Dashboard 页面聚合入口。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        overview = await _build_overview(self.db, int(self.checker.user_id))
        self.operating_successfully(overview)


@dataclass
class TradingSummary:
    bots: list[Bot]
    positions: list[tuple[Bot, ft.PositionSnapshot]] = field(default_factory=list)
    closed: list[ft.TradeRecord] = field(default_factory=list)
    unavailable: bool = False

    @property
    def mode(self) -> str:
        modes = {b.run_mode for b in self.bots if b.status != BotStatusEnum.STOPPED}
        if len(modes) > 1:
            return "mixed"
        if not modes:
            return "idle"
        return "live" if BotRunModeEnum.LIVE in modes else "dry"

    @property
    def pnl(self) -> float | None:
        if self.unavailable or self.mode == "idle":
            return None
        today = datetime.now(UTC).date()
        return round(sum(t.pnl_amount for t in self.closed if t.closed_at.astimezone(UTC).date() == today), 8)


async def _trading(db: AsyncSession, user_id: int) -> TradingSummary:
    bots = list((await db.scalars(select(Bot).where(Bot.user_id == user_id).order_by(Bot.id))).all())
    summary = TradingSummary(bots)
    try:
        async with asyncio.timeout(10):
            results = await _gather(await _running_instances(db, user_id), _snapshot)
        if {b.id for b, _ in results} != {b.id for b in bots if b.status != BotStatusEnum.STOPPED}:
            summary.unavailable = True
            return summary
    except (AppServiceException, TimeoutError):
        summary.unavailable = True
        return summary
    for bot, (positions, _, trades) in results:
        summary.positions.extend((bot, position) for position in positions)
        # 混合运行时只汇总实盘成交，不能把模拟盈亏相加。
        if summary.mode != "mixed" or bot.run_mode == BotRunModeEnum.LIVE:
            summary.closed.extend(trades)
    return summary


async def _build_overview(db: AsyncSession, user_id: int) -> DashboardOverviewResponseData:
    equity, history = await read_history(db, user_id)
    trading = await _trading(db, user_id)
    topbar = DashboardTopbarResponseData(
        totalEquity=equity or 0,
        totalEquityLabel=_money_label(equity) if equity is not None else "—",
        todayPnlLabel=_money_label(trading.pnl) if trading.pnl is not None else "—",
        mode=trading.mode,
        unreadNotifications=await _count_notifications(db, user_id),
    )
    return DashboardOverviewResponseData(
        topbar=topbar,
        equityHistory=history,
        tradingUnavailable=trading.unavailable,
        risk=await _build_risk(db, user_id),
        metrics=_build_metrics(trading, topbar, history),
        aiSummary=await _build_ai_summary(db, user_id),
        bots=await _build_bots(db, trading),
        signals=await _build_signals(db, user_id),
        positions=[_position_response(bot, p) for bot, p in trading.positions],
    )


async def _build_risk(db: AsyncSession, user_id: int) -> DashboardRiskStatusResponseData:
    unresolved = await _count_risk_events(db, user_id)
    limits = await _build_risk_limits(db, user_id)
    unresolved = unresolved or any(not item.safe for item in limits)
    return DashboardRiskStatusResponseData(
        status="degraded" if unresolved else "healthy",
        headlineKey="dashboard.systemAttention" if unresolved else "dashboard.systemNormal",
        statusKey="status.degraded" if unresolved else "dashboard.systemNormal",
        limits=limits,
    )


async def _build_ai_summary(db: AsyncSession, user_id: int) -> DashboardAiSummaryResponseData:
    report = await db.scalar(
        select(AgentReport)
        .where(AgentReport.user_id == user_id, AgentReport.report_type == AgentReportTypeEnum.MARKET_ANALYSIS)
        .order_by(AgentReport.created_at.desc())
        .limit(1)
    )
    if report is None:
        return DashboardAiSummaryResponseData(bias="", confidencePct=0, updatedLabel="", summary="", focusSymbols=[])
    return DashboardAiSummaryResponseData(
        bias=report.market_state or report.signal or "",
        confidencePct=round(report.confidence * 100),
        updatedLabel=report.created_at.strftime("%m-%d %H:%M"),
        summary=report.summary,
        focusSymbols=[report.symbol] if report.symbol else [],
    )


def _build_metrics(
    trading: TradingSummary,
    topbar: DashboardTopbarResponseData,
    history: list[tuple[int, float]],
) -> list[DashboardMetricResponseData]:
    running = sum(b.status == BotStatusEnum.RUNNING for b in trading.bots)
    pnl = trading.pnl
    scope = {
        "mixed": "dashboard.runningLive",
        "live": "dashboard.runningLive",
        "dry": "dashboard.runningDry",
        "idle": "dashboard.idle",
    }[trading.mode]
    if trading.unavailable:
        scope = "bots.unknown"
    rate = _stats(trading.closed).winRate if trading.closed else None
    equity = _metric(
        "totalEquity",
        "dashboard.totalEquity",
        topbar.totalEquity,
        topbar.totalEquityLabel,
        "dashboard.syncedBalance" if history else "dashboard.syncBalance",
        "brand",
    )
    equity.sparkline = [amount for _, amount in history[-30:]]
    return [
        equity,
        _metric(
            "todayPnl",
            "dashboard.dayClose",
            pnl or 0,
            topbar.todayPnlLabel,
            scope,
            "muted" if not pnl else "positive" if pnl > 0 else "negative",
        ),
        _metric(
            "activeBots",
            "dashboard.activeBots",
            running,
            f"{running} / {len(trading.bots)}" if not trading.unavailable else "—",
            "dashboard.runningCount",
            "brand",
        ),
        _metric("winRate", "dashboard.winRate", rate or 0, f"{rate:.1f}%" if rate is not None else "—", scope, "brand"),
    ]


def _metric(
    key: str,
    label_key: str,
    value: float,
    value_label: str,
    change_label: str,
    tone: str,
) -> DashboardMetricResponseData:
    return DashboardMetricResponseData(
        key=key,
        labelKey=label_key,
        value=value,
        valueLabel=value_label,
        changeLabel=change_label,
        tone=tone,
        sparkline=[],
    )


async def _build_bots(db: AsyncSession, trading: TradingSummary) -> list[DashboardBotResponseData]:
    bots = sorted(trading.bots, key=lambda b: b.status == BotStatusEnum.STOPPED)[:3]
    return [await _bot_response(db, bot, trading) for bot in bots]


async def _bot_response(db: AsyncSession, bot: Bot, trading: TradingSummary) -> DashboardBotResponseData:
    positions = [p for b, p in trading.positions if b.id == bot.id]
    available = not trading.unavailable and bot.status == BotStatusEnum.RUNNING
    exchange = await db.get(ExchangeAccount, bot.exchange_account_id)
    strategy = await db.get(Strategy, bot.strategy_id)
    strategy_name = strategy.name if strategy and (strategy.is_builtin or strategy.user_id == bot.user_id) else ""
    name = exchange.name if exchange and exchange.user_id == bot.user_id else ""
    return DashboardBotResponseData(
        id=str(bot.id),
        icon=_bot_icon(strategy_name),
        name=bot.name,
        subtitle=" · ".join(filter(None, (strategy_name, name, bot.timeframe))),
        status="unknown" if trading.unavailable and bot.status != BotStatusEnum.STOPPED else str(bot.status),
        pnlLabel=_money_label(sum(p.unrealized_pnl_amount for p in positions)) if available else "—",
        positionsCount=len(positions) if available else None,
    )


async def _build_signals(db: AsyncSession, user_id: int) -> list[DashboardSignalResponseData]:
    statement = select(Signal).where(Signal.user_id == user_id).order_by(Signal.created_at.desc()).limit(6)
    return [_signal_response(signal) for signal in (await db.scalars(statement)).all()]


def _signal_response(signal: Signal) -> DashboardSignalResponseData:
    return DashboardSignalResponseData(
        id=str(signal.id),
        time=signal.created_at.strftime("%H:%M"),
        symbol=signal.symbol,
        direction=signal.direction,
        source=signal.source,
        confidenceLabel=_confidence_label(signal.confidence),
        riskLevelKey=_RISK_LEVEL_KEYS.get(signal.risk_level, "strategy.riskMed"),
        status=signal.status,
    )


def _position_response(bot: Bot, position: ft.PositionSnapshot) -> DashboardPositionResponseData:
    return DashboardPositionResponseData(
        symbol=position.pair,
        direction=position.side,
        runMode=bot.run_mode,
        entryPriceLabel=_number_label(position.open_price),
        markPriceLabel=_number_label(position.current_price),
        sizeLabel=_number_label(position.amount),
        valueLabel=_money_label(position.value_usdt),
        pnlLabel=f"{_money_label(position.unrealized_pnl_amount)} ({_pct_label(position.unrealized_pnl_pct)})",
        botName=bot.name,
    )


async def _build_risk_limits(db: AsyncSession, user_id: int) -> list[DashboardRiskLimitResponseData]:
    rules = await _rules(db, user_id)
    managed = [_materialize(user_id, index, rules) for index in (0, 1, 2, 4)]
    return [_risk_limit(rule) for rule in managed if rule.enabled]


def _risk_limit(rule: RiskRule) -> DashboardRiskLimitResponseData:
    key, label_key = _RISK_LIMIT_LABELS[RiskRuleTypeEnum(rule.rule_type)]
    current = _limit_label(rule.current_value, rule.unit)
    limit = _limit_label(rule.limit_value, rule.unit)
    safe = rule.limit_value is None or rule.current_value is None or rule.current_value <= rule.limit_value
    return DashboardRiskLimitResponseData(
        key=key,
        labelKey=label_key,
        currentLabel=current,
        limitLabel=limit,
        safe=safe,
    )


async def _count_notifications(db: AsyncSession, user_id: int) -> int:
    stmt = (
        select(func.count())
        .select_from(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.is_read.is_(False),
        )
    )
    return int(await db.scalar(stmt) or 0)


async def _count_risk_events(db: AsyncSession, user_id: int) -> int:
    stmt = (
        select(func.count())
        .select_from(RiskEvent)
        .where(
            RiskEvent.user_id == user_id,
            RiskEvent.resolved.is_(False),
        )
    )
    return int(await db.scalar(stmt) or 0)


def _money_label(value: float) -> str:
    prefix = "-" if value < 0 else ""
    return f"{prefix}{abs(value):,.2f} USDT"


def _pct_label(value: float) -> str:
    prefix = "+" if value > 0 else ""
    return f"{prefix}{value:.2f}%"


def _number_label(value: float) -> str:
    return f"{value:,.8g}"


def _limit_label(value: float | None, unit: str) -> str:
    return "—" if value is None else f"{_number_label(value)}{unit}"


def _confidence_label(value: float) -> str:
    pct = value * 100 if value <= 1 else value
    return f"{round(pct)}%"


def _bot_icon(strategy_name: str) -> str:
    name = strategy_name.lower()
    if "mean" in name or "rsi" in name:
        return "mean"
    if "break" in name or "donchian" in name:
        return "breakout"
    return "trend"
