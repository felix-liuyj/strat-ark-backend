"""策略 view models。

列表 / 详情 / 参数 / 版本 / 回测入口 / 源码 / 风险标签 / 创建 / 导入 / 更新。
策略可见性：平台内置（user_id 为空）对所有登录用户可见，叠加用户私有策略。
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from forms.backtests import BacktestCreateForm
from forms.strategy import StrategyCreateForm, StrategyImportForm, StrategyUpdateForm
from libs.auth.permissions import PermissionChecker
from libs.integrations.strategy_templates import PARAMS, TEMPLATES, template_source
from libs.notification_events import notify
from libs.usage import require_capacity
from models.backtests import BacktestStatusEnum, BacktestTask
from models.strategy import (
    Strategy,
    StrategyRiskEnum,
    StrategyStatusEnum,
    StrategyTypeEnum,
    StrategyVersion,
)
from models.subscription import UsageMetricEnum
from responses.strategy import (
    StrategyBacktestSubmitResponseData,
    StrategyDetailResponseData,
    StrategyListItemResponseData,
    StrategyVersionResponseData,
)
from view_models.backtests import execute_backtest
from view_models.common.base import BaseViewModel

__all__ = (
    "CreateStrategyViewModel",
    "GetStrategyDetailViewModel",
    "ImportStrategyViewModel",
    "ListStrategiesViewModel",
    "ListStrategyVersionsViewModel",
    "SubmitStrategyBacktestViewModel",
    "UpdateStrategyViewModel",
)

_TYPE_LABELS: dict[StrategyTypeEnum, str] = {
    StrategyTypeEnum.TREND: "strategy.typeTrend",
    StrategyTypeEnum.MEAN_REVERSION: "strategy.typeMeanRev",
    StrategyTypeEnum.BREAKOUT: "strategy.typeBreakout",
    StrategyTypeEnum.AI_ASSISTED: "strategy.typeAi",
    StrategyTypeEnum.RISK_GUARD: "strategy.typeRiskGuard",
}
_RISK_LABELS: dict[StrategyRiskEnum, str] = {
    StrategyRiskEnum.LOW: "strategy.riskLow",
    StrategyRiskEnum.MEDIUM: "strategy.riskMed",
    StrategyRiskEnum.HIGH: "strategy.riskHigh",
}
_STATUS_LABELS: dict[StrategyStatusEnum, str] = {
    StrategyStatusEnum.AVAILABLE: "strategy.statusActive",
    StrategyStatusEnum.TESTING: "strategy.statusTesting",
}
_SYMBOL_PATTERN = re.compile(r"\b[A-Z0-9]{2,15}/[A-Z0-9]{2,15}\b")


def _extract_symbol(value: str) -> str | None:
    match = _SYMBOL_PATTERN.search(value.upper())
    return match.group(0) if match else None


def _curve(task: BacktestTask | None) -> str:
    if task is None:
        return ""
    values = [point["value"] for point in task.result_series.get("equityCurve", [])]
    if len(values) < 2:
        return ""
    low, high = min(values), max(values)
    points = []
    for i, value in enumerate(values):
        x = 720 * i / (len(values) - 1)
        y = 90 if low == high else 170 - (value - low) * 160 / (high - low)
        points.append(f"{x:.2f},{y:.2f}")
    return "M" + " L".join(points)


async def _latest(db: AsyncSession, user_id: int, ids: list[int]) -> dict[int, BacktestTask]:
    if not ids:
        return {}
    latest = (
        select(func.max(BacktestTask.id))
        .join(Strategy, Strategy.id == BacktestTask.strategy_id)
        .where(
            BacktestTask.user_id == user_id,
            BacktestTask.strategy_id.in_(ids),
            BacktestTask.status == BacktestStatusEnum.COMPLETED,
            Strategy.freqtrade_class != "",
            BacktestTask.result_series["strategyClass"].as_string() == Strategy.freqtrade_class,
        )
        .group_by(BacktestTask.strategy_id)
    )
    rows = await db.scalars(select(BacktestTask).where(BacktestTask.id.in_(latest)))
    return {row.strategy_id: row for row in rows if row.strategy_id is not None}


def _build_list_item(strategy: Strategy, task: BacktestTask | None = None) -> StrategyListItemResponseData:
    return StrategyListItemResponseData(
        id=strategy.id,
        name=strategy.name,
        strategyType=strategy.strategy_type,
        typeLabel=_TYPE_LABELS.get(strategy.strategy_type, ""),
        icon=strategy.icon,
        iconColor=strategy.icon_color,
        timeframe=strategy.timeframe,
        market=strategy.market,
        risk=strategy.risk,
        riskLabel=_RISK_LABELS.get(strategy.risk, "strategy.riskMed"),
        status=strategy.status,
        statusLabel=_STATUS_LABELS.get(strategy.status, "strategy.statusActive"),
        runnable=bool(strategy.freqtrade_class),
        backtestReturn=f"{task.total_return:+.2f}%" if task and task.total_return is not None else "—",
        maxDrawdown=f"{task.max_drawdown:.2f}%" if task and task.max_drawdown is not None else "—",
        isBuiltin=strategy.is_builtin,
    )


def _build_version_data(version: StrategyVersion) -> StrategyVersionResponseData:
    return StrategyVersionResponseData(
        id=version.id,
        version=version.version,
        isCurrent=version.is_current,
        changelog=version.changelog,
        createdAt=version.created_at.strftime("%Y-%m-%d %H:%M"),
    )


def _build_detail(
    strategy: Strategy, versions: list[StrategyVersion], task: BacktestTask | None = None
) -> StrategyDetailResponseData:
    base = _build_list_item(strategy, task).model_dump()
    return StrategyDetailResponseData(
        **base,
        winRate=f"{task.win_rate:.2f}%" if task and task.win_rate is not None else "—",
        sharpe=f"{task.sharpe:.2f}" if task and task.sharpe is not None else "—",
        equityCurve=_curve(task),
        params=PARAMS.get(strategy.freqtrade_class, strategy.params),
        tags=strategy.tags,
        sourceCode=strategy.source_code or template_source(strategy.freqtrade_class),
        description=strategy.description,
        versions=[_build_version_data(version) for version in versions],
    )


class _AuthedStrategyViewModel(BaseViewModel):
    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def _load_visible_strategy(self, strategy_id: int) -> Strategy | None:
        """加载内置或本人私有策略，其它用户私有策略视为不可见。"""
        strategy = await self.db.get(Strategy, strategy_id, with_for_update=self.request.method == "PUT")
        if strategy is None:
            return None
        if not strategy.is_builtin and strategy.user_id != int(self.checker.user_id):
            return None
        return strategy


class ListStrategiesViewModel(_AuthedStrategyViewModel):
    """策略列表（内置 + 本人私有）。"""

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        statement = (
            select(Strategy)
            .where(or_(Strategy.is_builtin.is_(True), Strategy.user_id == int(self.checker.user_id)))
            .order_by(Strategy.is_builtin.desc(), Strategy.id.asc())
        )
        strategies = (await self.db.scalars(statement)).all()
        latest = await _latest(self.db, int(self.checker.user_id), [s.id for s in strategies])
        self.operating_successfully([_build_list_item(s, latest.get(s.id)) for s in strategies])


class GetStrategyDetailViewModel(_AuthedStrategyViewModel):
    """策略详情（含参数 / 标签 / 源码 / 版本记录）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        strategy_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.strategy_id = strategy_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        strategy = await self._load_visible_strategy(self.strategy_id)
        if strategy is None:
            self.not_found("策略不存在")
            return

        versions = (
            await self.db.scalars(
                select(StrategyVersion)
                .where(StrategyVersion.strategy_id == strategy.id)
                .order_by(StrategyVersion.is_current.desc(), StrategyVersion.id.desc())
            )
        ).all()
        latest = await _latest(self.db, int(self.checker.user_id), [strategy.id])
        self.operating_successfully(_build_detail(strategy, list(versions), latest.get(strategy.id)))


class ListStrategyVersionsViewModel(_AuthedStrategyViewModel):
    """策略版本列表。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        strategy_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.strategy_id = strategy_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        strategy = await self._load_visible_strategy(self.strategy_id)
        if strategy is None:
            self.not_found("策略不存在")
            return
        versions = (
            await self.db.scalars(
                select(StrategyVersion)
                .where(StrategyVersion.strategy_id == strategy.id)
                .order_by(StrategyVersion.is_current.desc(), StrategyVersion.id.desc())
            )
        ).all()
        self.operating_successfully([_build_version_data(version) for version in versions])


class CreateStrategyViewModel(_AuthedStrategyViewModel):
    """新建用户私有策略（含初始 v1.0 版本记录）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: StrategyCreateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        name = self.form.name.strip()
        if not name:
            self.illegal_parameters("策略名称不能为空")
            return

        template = TEMPLATES.get(self.form.strategyType, "")
        params = self.form.params if self.form.params is not None else PARAMS.get(template, [])
        if params != PARAMS.get(template):
            template = ""
        await require_capacity(self.db, int(self.checker.user_id), UsageMetricEnum.STRATEGIES)
        strategy = Strategy(
            user_id=int(self.checker.user_id),
            name=name,
            strategy_type=self.form.strategyType,
            timeframe=self.form.timeframe,
            market=(self.form.market or "").strip(),
            status=StrategyStatusEnum.TESTING,
            is_builtin=False,
            params=params,
            tags=[_TYPE_LABELS.get(self.form.strategyType, ""), self.form.timeframe],
            freqtrade_class=template,
            description=(self.form.description or "").strip(),
        )
        self.db.add(strategy)
        await self.db.flush()

        initial = StrategyVersion(
            strategy_id=strategy.id,
            version="v1.0",
            is_current=True,
            changelog="初版创建",
            params_snapshot=params,
        )
        self.db.add(initial)
        await self.db.commit()
        await self.db.refresh(strategy)
        self.operating_successfully(_build_detail(strategy, [initial]))


class ImportStrategyViewModel(_AuthedStrategyViewModel):
    """导入 Freqtrade 策略（保存源码 + 初始版本）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: StrategyImportForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        name = self.form.name.strip()
        if not name:
            self.illegal_parameters("策略名称不能为空")
            return
        if not self.form.sourceCode.strip():
            self.illegal_parameters("策略源码不能为空")
            return

        template = TEMPLATES.get(self.form.strategyType, "")
        if self.form.sourceCode.strip() != template_source(template):
            template = ""
        params = PARAMS.get(template, [])
        await require_capacity(self.db, int(self.checker.user_id), UsageMetricEnum.STRATEGIES)
        strategy = Strategy(
            user_id=int(self.checker.user_id),
            name=name,
            strategy_type=self.form.strategyType,
            timeframe=self.form.timeframe,
            status=StrategyStatusEnum.TESTING,
            is_builtin=False,
            params=params,
            tags=[_TYPE_LABELS.get(self.form.strategyType, ""), "导入"],
            market=(self.form.market or "").strip(),
            freqtrade_class=template,
            source_code=self.form.sourceCode.strip(),
            description="由 Freqtrade 策略文件导入",
        )
        self.db.add(strategy)
        await self.db.flush()
        initial = StrategyVersion(
            strategy_id=strategy.id,
            version="v1.0",
            is_current=True,
            changelog="导入初始版本",
            params_snapshot=params,
        )
        self.db.add(initial)
        await self.db.commit()
        await self.db.refresh(strategy)
        self.operating_successfully(_build_detail(strategy, [initial]))


class UpdateStrategyViewModel(_AuthedStrategyViewModel):
    """更新策略参数（仅本人私有策略，内置策略只读）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: StrategyUpdateForm,
        checker: PermissionChecker,
        strategy_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form
        self.strategy_id = strategy_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        strategy = await self._load_visible_strategy(self.strategy_id)
        if strategy is None:
            self.not_found("策略不存在")
            return
        if strategy.is_builtin or strategy.user_id is None:
            self.forbidden("内置策略不可修改")
            return

        changes: dict[str, Any] = {}
        if self.form.name is not None:
            name = self.form.name.strip()
            if not name:
                self.illegal_parameters("策略名称不能为空")
                return
            strategy.name = name
            changes["name"] = name
        if self.form.timeframe is not None:
            strategy.timeframe = self.form.timeframe
            changes["timeframe"] = self.form.timeframe
        if self.form.description is not None:
            strategy.description = self.form.description.strip()
            changes["description"] = strategy.description
        if self.form.market is not None:
            strategy.market = self.form.market.strip()
            changes["market"] = strategy.market
        if self.form.params is not None:
            template = TEMPLATES.get(strategy.strategy_type, "")
            if strategy.params != self.form.params:
                matches = self.form.params == PARAMS.get(template)
                trusted = not strategy.source_code or strategy.source_code.strip() == template_source(template)
                strategy.freqtrade_class = template if matches and trusted else ""
            strategy.params = self.form.params
            changes["params"] = self.form.params

        if not changes or not self.db.is_modified(strategy):
            self.nothing_changed()
            return
        previous = list(
            await self.db.scalars(select(StrategyVersion).where(StrategyVersion.strategy_id == strategy.id))
        )
        for version in previous:
            version.is_current = False
        labels = {"name": "名称", "description": "描述", "market": "市场", "params": "参数", "timeframe": "周期"}
        self.db.add(
            StrategyVersion(
                strategy_id=strategy.id,
                version=f"v1.{len(previous)}",
                is_current=True,
                changelog="更新" + "、".join(labels[k] for k in changes),
                params_snapshot=strategy.params,
            )
        )
        await self.db.commit()
        await self.db.refresh(strategy)
        versions = (
            await self.db.scalars(
                select(StrategyVersion)
                .where(StrategyVersion.strategy_id == strategy.id)
                .order_by(StrategyVersion.is_current.desc(), StrategyVersion.id.desc())
            )
        ).all()
        latest = await _latest(self.db, int(self.checker.user_id), [strategy.id])
        self.operating_successfully(_build_detail(strategy, list(versions), latest.get(strategy.id)))


class SubmitStrategyBacktestViewModel(_AuthedStrategyViewModel):
    """提交回测（按策略自身交易对与周期创建真实回测任务）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        strategy_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.strategy_id = strategy_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        strategy = await self._load_visible_strategy(self.strategy_id)
        if strategy is None:
            self.not_found("策略不存在")
            return

        symbol = _extract_symbol(strategy.market)
        if symbol is None:
            self.illegal_parameters("策略未配置可回测交易对，请先填写如 BTC/USDT 的适用市场")
            return
        today = datetime.now(UTC).date()
        task = await execute_backtest(
            self.db,
            int(self.checker.user_id),
            BacktestCreateForm(
                strategyId=strategy.id,
                strategyName=strategy.name,
                symbol=symbol,
                timeframe=strategy.timeframe.split("/")[0].strip(),
                startDate=(today - timedelta(days=30)).isoformat(),
                endDate=(today - timedelta(days=1)).isoformat(),
            ),
        )
        notify(self.request, task.user_id, "backtest_done", "backtest", task.id, f"{task.symbol} 回测已完成")
        self.operating_successfully(
            StrategyBacktestSubmitResponseData(
                taskId=str(task.id),
                strategyId=strategy.id,
                status=task.status,
                message=f"{strategy.name} 回测已完成",
            )
        )
