"""风控中心视图模型。

风险总览 / 分层卡 / 触发记录均来自用户真实数据；缺失的默认规则只读展示，写入时保持规则标识和事件关联。
"""

from datetime import UTC, datetime

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from forms.risk import (
    RiskEventCreateForm,
    RiskEventResolveForm,
    RiskRuleCreateForm,
    RiskRulesBulkUpdateForm,
    RiskRuleUpdateForm,
)
from libs.auth.permissions import PermissionChecker
from libs.crypto import decrypt_text
from libs.notification_events import notify
from libs.totp import consume_code
from models.audit_log import ActorTypeEnum, AuditActionEnum, AuditCategoryEnum
from models.bot import Bot, BotRunModeEnum
from models.risk import RiskEvent, RiskEventLevelEnum, RiskRule, RiskRuleScopeEnum, RiskRuleTypeEnum
from models.strategy import Strategy
from models.trade import Position
from models.user import User
from responses.risk import (
    RiskEventResponseData,
    RiskLevelCardResponseData,
    RiskMetricResponseData,
    RiskOverviewResponseData,
    RiskRuleResponseData,
)
from view_models.common.base import BaseViewModel
from view_models.user_center import _load_two_factor

__all__ = (
    "CreateRiskEventViewModel",
    "CreateRiskRuleViewModel",
    "ListRiskEventsViewModel",
    "ListRiskLevelsViewModel",
    "ListRiskRulesViewModel",
    "ResolveRiskEventViewModel",
    "RiskOverviewViewModel",
    "UpdateRiskRuleViewModel",
    "UpdateRiskRulesBulkViewModel",
)


# 默认风控规则集（顺序决定旧客户端的负数标识，仅末尾追加）。
# 元组列：(scope, rule_type, label, current_value, limit_value, unit)。
_DefaultRule = tuple[RiskRuleScopeEnum, RiskRuleTypeEnum, str, float | None, float | None, str]
_DEFAULT_RULES: list[_DefaultRule] = [
    (RiskRuleScopeEnum.ACCOUNT, RiskRuleTypeEnum.DAILY_LOSS_LIMIT, "risk.ruleDailyLoss", None, 3.0, "%"),
    (RiskRuleScopeEnum.ACCOUNT, RiskRuleTypeEnum.MAX_DRAWDOWN, "risk.ruleMaxDrawdown", None, 10.0, "%"),
    (RiskRuleScopeEnum.SYMBOL, RiskRuleTypeEnum.MAX_POSITION_SIZE, "risk.ruleMaxPosition", None, 5.0, "%"),
    (RiskRuleScopeEnum.ORDER, RiskRuleTypeEnum.MAX_LEVERAGE, "risk.ruleMaxLeverage", None, 3.0, "x"),
    (RiskRuleScopeEnum.STRATEGY, RiskRuleTypeEnum.COOLDOWN, "risk.ruleCooldown", None, 3.0, ""),
    (RiskRuleScopeEnum.SIGNAL, RiskRuleTypeEnum.NEWS_FILTER, "risk.ruleNews", None, None, ""),
    (RiskRuleScopeEnum.SIGNAL, RiskRuleTypeEnum.VOLATILITY_FILTER, "risk.ruleVolatility", None, None, ""),
    (RiskRuleScopeEnum.SYMBOL, RiskRuleTypeEnum.LIQUIDITY_FILTER, "risk.ruleLiquidity", None, None, ""),
    (RiskRuleScopeEnum.STRATEGY, RiskRuleTypeEnum.COOLDOWN, "risk.ruleCooldownHours", None, 6.0, "h"),
]


def _managed_index(rule: RiskRule) -> int | None:
    if rule.bot_id is not None or rule.strategy_id is not None or rule.symbol is not None:
        return None
    for index, (scope, kind, label, *_) in enumerate(_DEFAULT_RULES):
        legacy = kind == RiskRuleTypeEnum.VOLATILITY_FILTER and rule.scope == RiskRuleScopeEnum.SYMBOL
        if rule.label == label and rule.rule_type == kind and (rule.scope == scope or legacy):
            return index
    return None


def _materialize(user_id: int, index: int, rules: list[RiskRule]) -> RiskRule:
    for rule in rules:
        if _managed_index(rule) == index:
            return rule
    scope, kind, label, _, limit, unit = _DEFAULT_RULES[index]
    rule = RiskRule(
        user_id=user_id, scope=scope, rule_type=kind, label=label, limit_value=limit, unit=unit, enabled=True
    )
    return rule


async def _rules(db: AsyncSession, user_id: int) -> list[RiskRule]:
    return list((await db.scalars(select(RiskRule).where(RiskRule.user_id == user_id).order_by(RiskRule.id))).all())


async def _requires_totp(db: AsyncSession, user_id: int, state: dict) -> bool:
    if not state.get("requireForLiveActions", True):
        return False
    if state.get("totpEnabled"):
        return True
    return (
        await db.scalar(select(Bot.id).where(Bot.user_id == user_id, Bot.run_mode == BotRunModeEnum.LIVE)) is not None
    )


# 默认分层卡（与前端 6 张分层卡对齐）。
# 元组列：(scope, title, subtitle, status, status_label)。
_DefaultLevel = tuple[RiskRuleScopeEnum, str, str, str, str]
_DEFAULT_LEVELS: list[_DefaultLevel] = [
    (RiskRuleScopeEnum.ACCOUNT, "risk.levelAccount", "risk.levelAccountSub", "run", "status.normal"),
    (RiskRuleScopeEnum.BOT, "risk.levelBot", "risk.levelBotSub", "run", "status.normal"),
    (RiskRuleScopeEnum.STRATEGY, "risk.levelStrategy", "risk.levelStrategySub", "warn", "status.watch"),
    (RiskRuleScopeEnum.SYMBOL, "risk.levelPosition", "risk.levelPositionSub", "warn", "status.watch"),
    (RiskRuleScopeEnum.ORDER, "risk.levelOrder", "risk.levelOrderSub", "run", "status.normal"),
    (RiskRuleScopeEnum.SIGNAL, "risk.levelSignal", "risk.levelSignalSub", "run", "status.normal"),
]

_TOTAL_EXPOSURE_LIMIT = 60.0


def _rule_to_response(rule: RiskRule) -> RiskRuleResponseData:
    return RiskRuleResponseData(
        id=rule.id,
        scope=rule.scope,
        ruleType=rule.rule_type,
        label=rule.label,
        currentValue=rule.current_value,
        limitValue=rule.limit_value,
        unit=rule.unit,
        enabled=rule.enabled,
        botId=rule.bot_id,
        strategyId=rule.strategy_id,
        symbol=rule.symbol,
        description=rule.description,
    )


def _default_rule_to_response(index: int, item: _DefaultRule) -> RiskRuleResponseData:
    # 默认规则用负数 id 标记「未落库」，前端编辑后由 bulk update 写入正式记录。
    scope, rule_type, label, current_value, limit_value, unit = item
    return RiskRuleResponseData(
        id=-(index + 1),
        scope=scope,
        ruleType=rule_type,
        label=label,
        currentValue=current_value,
        limitValue=limit_value,
        unit=unit,
        enabled=True,
        botId=None,
        strategyId=None,
        symbol=None,
        description="",
    )


def _event_to_response(event: RiskEvent) -> RiskEventResponseData:
    return RiskEventResponseData(
        id=event.id,
        level=event.level,
        scope=event.scope,
        ruleType=event.rule_type,
        title=event.title,
        description=event.description,
        symbol=event.symbol,
        actionTaken=event.action_taken,
        resolved=event.resolved,
        occurredAt=event.occurred_at,
    )


async def _position_exposure_pct(db: AsyncSession, user_id: int) -> float | None:
    exposure = await db.scalar(
        select(func.coalesce(func.sum(Position.position_value), 0.0)).where(Position.user_id == user_id)
    )
    capacity = await db.scalar(
        select(func.coalesce(func.sum(Bot.stake_amount * Bot.max_open_trades), 0.0)).where(Bot.user_id == user_id)
    )
    if not capacity:
        return None
    return round(float(exposure or 0.0) / float(capacity) * 100, 4)


async def _build_overview_metrics(db: AsyncSession, user_id: int) -> list[RiskMetricResponseData]:
    rules = await _rules(db, user_id)
    metrics: list[RiskMetricResponseData] = []
    for index, key, label in [(0, "daily_loss", "risk.todayLoss"), (1, "drawdown", "risk.accountDrawdown")]:
        rule = next((item for item in rules if _managed_index(item) == index), None)
        if rule and not rule.enabled:
            continue
        metrics.append(
            RiskMetricResponseData(
                key=key,
                label=label,
                current=rule.current_value if rule else None,
                limit=rule.limit_value
                if rule and rule.limit_value is not None
                else float(_DEFAULT_RULES[index][4] or 0),
                unit="%",
            )
        )
    return [
        *metrics,
        RiskMetricResponseData(
            key="exposure",
            label="risk.totalExposure",
            current=await _position_exposure_pct(db, user_id),
            limit=_TOTAL_EXPOSURE_LIMIT,
            unit="%",
        ),
    ]


async def _scopes_with_events(db: AsyncSession, user_id: int, level: RiskEventLevelEnum) -> set[RiskRuleScopeEnum]:
    rows = await db.scalars(
        select(RiskEvent.scope).where(
            RiskEvent.user_id == user_id,
            RiskEvent.resolved.is_(False),
            RiskEvent.level == level,
        )
    )
    return {RiskRuleScopeEnum(scope) for scope in rows.all()}


def _level_status(
    scope: RiskRuleScopeEnum,
    danger_scopes: set[RiskRuleScopeEnum],
    warn_scopes: set[RiskRuleScopeEnum],
) -> str:
    return "warn" if scope in danger_scopes or scope in warn_scopes else "run"


def _level_status_label(
    scope: RiskRuleScopeEnum,
    danger_scopes: set[RiskRuleScopeEnum],
    warn_scopes: set[RiskRuleScopeEnum],
) -> str:
    return "status.watch" if scope in danger_scopes or scope in warn_scopes else "status.normal"


class RiskOverviewViewModel(BaseViewModel):
    """风险总览：关键指标由风控引擎给出，待处理告警数与总体状态由真实风控事件派生。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        user_id = int(self.checker.user_id)

        # 待处理告警数取用户真实未处理风控事件计数；总体状态由是否存在未处理高危事件派生
        pending_alerts = (
            await self.db.scalar(
                select(func.count())
                .select_from(RiskEvent)
                .where(RiskEvent.user_id == user_id, RiskEvent.resolved.is_(False))
            )
        ) or 0
        has_danger = (
            await self.db.scalar(
                select(func.count())
                .select_from(RiskEvent)
                .where(
                    RiskEvent.user_id == user_id,
                    RiskEvent.resolved.is_(False),
                    RiskEvent.level == RiskEventLevelEnum.DANGER,
                )
            )
        ) or 0
        if has_danger:
            overall_status = "critical"
        elif pending_alerts:
            overall_status = "warning"
        else:
            overall_status = "normal"

        metrics = await _build_overview_metrics(self.db, user_id)

        data = RiskOverviewResponseData(
            requiresTotp=await _requires_totp(self.db, user_id, await _load_two_factor(self.db, user_id)),
            overallStatus=overall_status,
            pendingAlerts=int(pending_alerts),
            metrics=metrics,
        )
        self.operating_successfully(data)


class ListRiskLevelsViewModel(BaseViewModel):
    """风控分层卡列表（账户 / Bot / 策略 / 持仓 / 订单 / AI 信号级）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        user_id = int(self.checker.user_id)
        danger_scopes = await _scopes_with_events(self.db, user_id, RiskEventLevelEnum.DANGER)
        warn_scopes = await _scopes_with_events(self.db, user_id, RiskEventLevelEnum.WARN)
        cards = [
            RiskLevelCardResponseData(
                scope=scope,
                title=title,
                subtitle=subtitle,
                status=_level_status(scope, danger_scopes, warn_scopes),
                statusLabel=_level_status_label(scope, danger_scopes, warn_scopes),
            )
            for scope, title, subtitle, _status, _status_label in _DEFAULT_LEVELS
        ]
        self.operating_successfully(cards)


class ListRiskRulesViewModel(BaseViewModel):
    """风控规则列表（DB 为空时只读回落默认规则集）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        rules = await _rules(self.db, int(self.checker.user_id))
        present = {_managed_index(rule) for rule in rules}
        defaults = [_default_rule_to_response(i, item) for i, item in enumerate(_DEFAULT_RULES) if i not in present]
        self.operating_successfully([_rule_to_response(rule) for rule in rules] + defaults)


class ListRiskEventsViewModel(BaseViewModel):
    """风控触发记录列表。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        events = (
            await self.db.scalars(
                select(RiskEvent).where(RiskEvent.user_id == int(self.checker.user_id)).order_by(RiskEvent.id.desc())
            )
        ).all()
        self.operating_successfully([_event_to_response(e) for e in events])


class _RiskWrite(BaseViewModel):
    audit_enabled = True
    audit_resource = "risk_rule"
    audit_action = AuditActionEnum.UPDATE
    db: AsyncSession
    checker: PermissionChecker

    async def _lock_user(self) -> int:
        self.checker.require_auth()
        user_id = int(self.checker.user_id)
        if self._audit_context:
            self._audit_context.actor_id = str(user_id)
            self._audit_context.actor_type = ActorTypeEnum.USER
            self._audit_context.category = AuditCategoryEnum.RISK
        await self.db.scalar(select(User.id).where(User.id == user_id).with_for_update())
        return user_id

    async def _verify(self, user_id: int, code: str | None, mandatory: bool = False) -> bool:
        state = await _load_two_factor(self.db, user_id)
        if not mandatory and not await _requires_totp(self.db, user_id, state):
            return True
        secret = decrypt_text(state.get("secretCipher")) if state.get("totpEnabled") else None
        if not secret:
            self.forbidden("请先在账号安全中开启两步验证")
            return False
        if not await consume_code(user_id, secret, code or ""):
            self.illegal_parameters("请使用身份验证器中最新的验证码")
            return False
        return True

    async def _save_rule(self, rule: RiskRule) -> None:
        if rule.unit == "%" and rule.limit_value is not None and rule.limit_value > 100:
            self.illegal_parameters("百分比不能超过 100")
            return
        self.db.add(rule)
        await self.db.commit()
        await self.db.refresh(rule)
        self.set_audit_resource_id(str(rule.id))
        self.operating_successfully(_rule_to_response(rule))


class CreateRiskRuleViewModel(_RiskWrite):
    """创建单条风控规则。"""

    audit_action = AuditActionEnum.CREATE

    def __init__(
        self, request: Request, db: AsyncSession, form: RiskRuleCreateForm, checker: PermissionChecker
    ) -> None:
        super().__init__(request=request)
        self.db = db
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        user_id = await self._lock_user()
        if self.form.botId is not None:
            bot = await self.db.get(Bot, self.form.botId)
            if not bot or bot.user_id != user_id:
                self.not_found("机器人不存在")
                return
        if self.form.strategyId is not None:
            strategy = await self.db.get(Strategy, self.form.strategyId)
            if not strategy or (not strategy.is_builtin and strategy.user_id != user_id):
                self.not_found("策略不存在")
                return
        rule = RiskRule(
            user_id=user_id,
            scope=self.form.scope,
            rule_type=self.form.ruleType,
            label=self.form.label.strip(),
            current_value=self.form.currentValue,
            limit_value=self.form.limitValue,
            unit=self.form.unit,
            enabled=self.form.enabled,
            bot_id=self.form.botId,
            strategy_id=self.form.strategyId,
            symbol=self.form.symbol,
            description=self.form.description,
        )
        if any(rule.label == row[2] for row in _DEFAULT_RULES):
            self.illegal_parameters("请为自定义规则选择其他名称")
            return
        if await self._verify(user_id, self.form.totpCode):
            await self._save_rule(rule)


class UpdateRiskRuleViewModel(_RiskWrite):
    """更新单条风控规则。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        rule_id: int,
        form: RiskRuleUpdateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.db = db
        self.rule_id = rule_id
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        user_id = await self._lock_user()
        rules = await _rules(self.db, user_id)
        if -len(_DEFAULT_RULES) <= self.rule_id < 0:
            rule = _materialize(user_id, -1 - self.rule_id, rules)
        else:
            rule = next((item for item in rules if item.id == self.rule_id), None)
        if rule is None:
            self.not_found("风控规则不存在")
            return

        if _managed_index(rule) is not None and self.form.model_fields_set - {"enabled", "totpCode"}:
            self.illegal_parameters("请通过编辑规则调整账户阈值")
            return
        if (self.form.unit or rule.unit) == "%" and self.form.limitValue and self.form.limitValue > 100:
            self.illegal_parameters("百分比不能超过 100")
            return
        if not await self._verify(user_id, self.form.totpCode):
            return
        if self.form.label is not None:
            if any(self.form.label.strip() == row[2] for row in _DEFAULT_RULES):
                self.illegal_parameters("请为自定义规则选择其他名称")
                return
            rule.label = self.form.label.strip()
        if "currentValue" in self.form.model_fields_set:
            rule.current_value = self.form.currentValue
        if "limitValue" in self.form.model_fields_set:
            rule.limit_value = self.form.limitValue
        if self.form.unit is not None:
            rule.unit = self.form.unit
        if self.form.enabled is not None:
            rule.enabled = self.form.enabled
        if self.form.description is not None:
            rule.description = self.form.description

        await self._save_rule(rule)


class UpdateRiskRulesBulkViewModel(_RiskWrite):
    """更新账户规则，保留历史关联和非本次编辑的设置。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: RiskRulesBulkUpdateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.db = db
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        user_id = await self._lock_user()
        if not await self._verify(user_id, self.form.totpCode):
            return
        existing = await _rules(self.db, user_id)
        form = self.form
        values = {
            "risk.ruleDailyLoss": form.dailyLossLimit,
            "risk.ruleMaxDrawdown": form.maxDrawdown,
            "risk.ruleMaxPosition": form.maxPositionSize,
            "risk.ruleMaxLeverage": form.maxLeverage,
            "risk.ruleCooldown": form.cooldownCount,
            "risk.ruleCooldownHours": form.cooldownHours,
            "risk.ruleNews": form.newsFilter,
            "risk.ruleVolatility": form.volatilityFilter,
            "risk.ruleLiquidity": form.liquidityFilter,
        }
        for index, (_, _, label, *_) in enumerate(_DEFAULT_RULES):
            rule = _materialize(user_id, index, existing)
            self.db.add(rule)
            value = values[label]
            if isinstance(value, bool):
                rule.enabled = value
            else:
                rule.limit_value = value
        await self.db.commit()
        self.operating_successfully([_rule_to_response(r) for r in await _rules(self.db, user_id)])


class CreateRiskEventViewModel(BaseViewModel):
    """落地一条风控触发记录（评估命中 / 拦截后调用）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: RiskEventCreateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request)
        self.db = db
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        event = RiskEvent(
            user_id=int(self.checker.user_id),
            level=self.form.level,
            scope=self.form.scope,
            rule_type=self.form.ruleType,
            title=self.form.title.strip(),
            description=self.form.description,
            symbol=self.form.symbol,
            action_taken=self.form.actionTaken,
            occurred_at=datetime.now(UTC).isoformat(),
        )
        self.db.add(event)
        await self.db.commit()
        await self.db.refresh(event)
        if event.rule_type == RiskRuleTypeEnum.DAILY_LOSS_LIMIT:
            notify(self.request, event.user_id, "daily_loss", "risk", event.id, event.title)
        self.operating_successfully(_event_to_response(event))


class ResolveRiskEventViewModel(_RiskWrite):
    """由本人登记处置，高风险事件必须验证身份。"""

    audit_resource = "risk_event"

    def __init__(
        self, request: Request, db: AsyncSession, event_id: int, form: RiskEventResolveForm, checker: PermissionChecker
    ) -> None:
        super().__init__(request=request)
        self.db = db
        self.event_id = event_id
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        user_id = await self._lock_user()
        event = await self.db.scalar(
            select(RiskEvent)
            .where(
                RiskEvent.id == self.event_id,
                RiskEvent.user_id == user_id,
            )
            .with_for_update()
        )
        if not event:
            self.not_found("告警不存在")
            return
        self.set_audit_resource_id(str(event.id))
        if not event.resolved:
            action = " / ".join(filter(None, (event.action_taken, self.form.actionTaken.strip())))
            if event.action_taken == self.form.actionTaken.strip():
                action = event.action_taken
            if len(action) > 120:
                self.illegal_parameters("处置记录总长度不能超过 120 个字符")
                return
            if not await self._verify(user_id, self.form.totpCode, event.level == RiskEventLevelEnum.DANGER):
                return
            event.action_taken = action
            event.resolved = True
            await self.db.commit()
        self.operating_successfully(_event_to_response(event))
