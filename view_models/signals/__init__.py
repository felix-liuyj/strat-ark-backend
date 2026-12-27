"""信号中心 ViewModel。

状态机：Generated → Reviewed → Approved → Executed；任意未终态可转 Rejected / Expired。
approve / reject / execute 为人工 + 风控动作；批准不等于自动下单。
"""

from itertools import pairwise

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forms.signals import SignalCreateForm, SignalExecutionForm
from libs.auth.permissions import PermissionChecker
from libs.notification_events import notify
from models.ai import AgentReport, AgentReportTypeEnum
from models.audit_log import ActorTypeEnum, AuditActionEnum, AuditCategoryEnum
from models.signals import (
    Signal,
    SignalSourceEnum,
    SignalStatusEnum,
)
from responses.signals import SignalData
from view_models.common.base import BaseViewModel

__all__ = (
    "ApproveSignalViewModel",
    "CreateSignalViewModel",
    "ExecuteSignalViewModel",
    "GetSignalViewModel",
    "ListSignalsViewModel",
    "RejectSignalViewModel",
)

# 状态机允许的迁移：源状态 → 可达目标状态集合。
_ALLOWED_TRANSITIONS: dict[SignalStatusEnum, set[SignalStatusEnum]] = {
    SignalStatusEnum.GENERATED: {
        SignalStatusEnum.REVIEWED,
        SignalStatusEnum.APPROVED,
        SignalStatusEnum.REJECTED,
        SignalStatusEnum.EXPIRED,
    },
    SignalStatusEnum.REVIEWED: {
        SignalStatusEnum.APPROVED,
        SignalStatusEnum.REJECTED,
        SignalStatusEnum.EXPIRED,
    },
    SignalStatusEnum.APPROVED: {
        SignalStatusEnum.EXECUTED,
        SignalStatusEnum.REJECTED,
        SignalStatusEnum.EXPIRED,
    },
    SignalStatusEnum.EXECUTED: set(),
    SignalStatusEnum.REJECTED: set(),
    SignalStatusEnum.EXPIRED: set(),
}


async def _with_reviews(db: AsyncSession, user_id: int, signals: list[Signal]) -> list[SignalData]:
    if not signals:
        return []
    statement = (
        select(AgentReport.signal_id, AgentReport.summary, AgentReport.signal)
        .where(
            AgentReport.user_id == user_id,
            AgentReport.signal_id.in_([row.id for row in signals]),
            AgentReport.report_type == AgentReportTypeEnum.SIGNAL_REVIEW,
        )
        .order_by(AgentReport.id)
    )
    reviews = {key: (summary, recommendation) for key, summary, recommendation in await db.execute(statement)}
    return [_build_signal(row, reviews.get(row.id)) for row in signals]


def _build_signal(signal: Signal, review: tuple[str, str] | None = None) -> SignalData:
    return SignalData(
        id=signal.id,
        symbol=signal.symbol,
        direction=signal.direction,
        source=signal.source,
        confidence=signal.confidence,
        entryPrice=signal.entry_price,
        stopLoss=signal.stop_loss,
        takeProfit=signal.take_profit,
        riskLevel=signal.risk_level,
        status=signal.status,
        note=signal.note,
        reviewSummary=review[0] if review else None,
        reviewRecommendation=review[1] if review else None,
        createdAt=signal.created_at,
    )


def _can_transition(current: SignalStatusEnum, target: SignalStatusEnum) -> bool:
    return target in _ALLOWED_TRANSITIONS.get(current, set())


class ListSignalsViewModel(BaseViewModel):
    """信号列表，支持按状态与来源筛选（按生成时间倒序）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        status: str | None = None,
        source: str | None = None,
    ) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db
        self.status = status
        self.source = source

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        statement = select(Signal).where(Signal.user_id == int(self.checker.user_id))
        if self.status:
            if self.status == "pending":
                statement = statement.where(Signal.status.in_([SignalStatusEnum.GENERATED, SignalStatusEnum.REVIEWED]))
            else:
                statement = statement.where(Signal.status == self.status)
        if self.source:
            statement = statement.where(Signal.source == self.source)
        statement = statement.order_by(Signal.created_at.desc(), Signal.id.desc())

        signals = (await self.db.scalars(statement)).all()
        self.operating_successfully(await _with_reviews(self.db, int(self.checker.user_id), list(signals)))


class CreateSignalViewModel(BaseViewModel):
    """手动创建信号（来源固定 manual，初始状态 Generated）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: SignalCreateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        symbol = self.form.symbol.strip().upper()
        if self.form.direction != "neutral":
            prices = [p for p in (self.form.stopLoss, self.form.entryPrice, self.form.takeProfit) if p is not None]
            if self.form.direction == "short":
                prices.reverse()
            if any(left >= right for left, right in pairwise(prices)):
                self.illegal_parameters("请核对方向与入场、止损、止盈的价格顺序")
                return

        signal = Signal(
            user_id=int(self.checker.user_id),
            symbol=symbol,
            direction=self.form.direction,
            source=SignalSourceEnum.MANUAL,
            confidence=self.form.confidence,
            entry_price=self.form.entryPrice,
            stop_loss=self.form.stopLoss,
            take_profit=self.form.takeProfit,
            risk_level=self.form.riskLevel,
            status=SignalStatusEnum.GENERATED,
            note=self.form.note,
        )
        self.db.add(signal)
        await self.db.commit()
        await self.db.refresh(signal)
        notify(self.request, signal.user_id, "new_signal", "signal", signal.id, signal.symbol)
        self.operating_successfully(_build_signal(signal))


class GetSignalViewModel(BaseViewModel):
    """信号详情（仅本人可见）。"""

    def __init__(self, request: Request, db: AsyncSession, signal_id: int, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.signal_id = signal_id
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        signal = await self.db.get(Signal, self.signal_id)
        if signal is None or signal.user_id != int(self.checker.user_id):
            self.not_found("信号不存在")
            return
        self.operating_successfully((await _with_reviews(self.db, signal.user_id, [signal]))[0])


class _SignalTransitionViewModel(BaseViewModel):
    """信号状态迁移基类（approve / reject / execute 共用校验与落库）。"""

    audit_enabled = True
    audit_resource = "signal"
    target_status: SignalStatusEnum

    def _confirmed(self) -> bool:
        return True

    def __init__(self, request: Request, db: AsyncSession, signal_id: int, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.signal_id = signal_id
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        if self._audit_context:
            self._audit_context.actor_id = str(self.checker.user_id)
            self._audit_context.actor_type = ActorTypeEnum.USER
            self._audit_context.category = AuditCategoryEnum.SIGNAL
            self.set_audit_resource_id(str(self.signal_id))
        signal = await self.db.scalar(
            select(Signal)
            .where(
                Signal.id == self.signal_id,
                Signal.user_id == int(self.checker.user_id),
            )
            .with_for_update()
        )
        if signal is None:
            self.not_found("信号不存在")
            return
        if not self._confirmed():
            self.illegal_parameters("请确认已经执行该信号")
            return
        current = SignalStatusEnum(signal.status)
        if current == self.target_status:
            self.operating_successfully(_build_signal(signal))
            return
        if not _can_transition(current, self.target_status):
            self.illegal_parameters("信号状态已变化，请刷新核对")
            return

        signal.status = self.target_status
        await self.db.commit()
        await self.db.refresh(signal)
        self.operating_successfully(_build_signal(signal))


class ApproveSignalViewModel(_SignalTransitionViewModel):
    """批准信号（→ Approved）。批准不等于自动下单，仍受 Live Mode 与风控约束。"""

    audit_action = AuditActionEnum.APPROVE
    target_status = SignalStatusEnum.APPROVED


class RejectSignalViewModel(_SignalTransitionViewModel):
    """拒绝信号（→ Rejected）。"""

    audit_action = AuditActionEnum.REJECT
    target_status = SignalStatusEnum.REJECTED


class ExecuteSignalViewModel(_SignalTransitionViewModel):
    """执行信号（→ Executed），仅允许从 Approved 迁移。"""

    audit_action = AuditActionEnum.UPDATE
    target_status = SignalStatusEnum.EXECUTED

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        signal_id: int,
        checker: PermissionChecker,
        form: SignalExecutionForm,
    ) -> None:
        super().__init__(request, db, signal_id, checker)
        self.form = form

    def _confirmed(self) -> bool:
        self.set_audit_metadata("manualConfirmation", self.form.manualConfirmation)
        return self.form.manualConfirmation
