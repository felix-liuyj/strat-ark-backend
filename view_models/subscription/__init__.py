"""订阅域 ViewModel：套餐目录 / 当前订阅 / 用量 / 账单 / Stripe Checkout / 客户门户 / Webhook / 后台套餐管理。

升级走 Stripe 订阅 Checkout，取消 / 管理走 Customer Portal，订阅激活与发票以 Stripe Webhook 为准；
后台可编辑套餐元数据（落库 plans 表）并「同步到 Stripe」（创建 Product + Price 并回填价格 ID）。
"""

import asyncio
from datetime import UTC, datetime

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from configs import get_settings
from forms.subscription import ChangePlanForm, PlanUpdateForm
from libs.auth.permissions import PermissionChecker
from libs.billing_events import accept_event
from libs.checkout import checkout
from libs.handler.exceptions import AppServiceException
from libs.integrations import billing
from libs.logger import logger
from libs.sso import AUTH_INVALID_MESSAGE
from libs.usage import actual_usage, metric_limit
from models.account import PlanEnum, UserTypeEnum
from models.audit_log import ActorTypeEnum, AuditActionEnum, AuditCategoryEnum
from models.subscription import (
    BillingCycleEnum,
    Invoice,
    Plan,
    Subscription,
    SubscriptionStatusEnum,
    UsageMetricEnum,
)
from models.user import User
from responses.subscription import (
    CheckoutResponseData,
    CurrentSubscriptionResponseData,
    InvoiceDownloadResponseData,
    InvoiceResponseData,
    PlanLimitsResponseData,
    PlanResponseData,
    PortalResponseData,
    UsageBarResponseData,
)
from view_models.common.base import BaseViewModel

__all__ = (
    "CancelSubscriptionViewModel",
    "ChangePlanViewModel",
    "CreateCheckoutViewModel",
    "CreatePortalViewModel",
    "DownloadInvoiceViewModel",
    "GetCurrentSubscriptionViewModel",
    "ListInvoicesViewModel",
    "ListPlansViewModel",
    "ListUsageViewModel",
    "StripeWebhookViewModel",
    "SyncPlanToStripeViewModel",
    "UpdatePlanViewModel",
)

# 用量维度展示标签 i18n key。
_USAGE_LABELS: dict[UsageMetricEnum, str] = {
    UsageMetricEnum.BOTS: "subscription.usage.bots",
    UsageMetricEnum.STRATEGIES: "subscription.usage.strategies",
    UsageMetricEnum.AI_ANALYSIS: "subscription.usage.ai",
    UsageMetricEnum.BACKTESTS: "subscription.usage.backtests",
}


def _iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _build_plan_response(plan: Plan) -> PlanResponseData:
    # 注意：Stripe 产品 / 价格 ID 属于内部对接信息，不随响应外泄（/plans 公开可读）。
    return PlanResponseData(
        id=plan.code,
        name=plan.name,
        tagline=plan.tagline,
        priceMonthly=float(plan.price_monthly),
        priceYearlyPerMonth=float(plan.price_yearly_per_month),
        highlight=plan.highlight,
        features=list(plan.features or []),
        limits=PlanLimitsResponseData(
            bots=plan.limit_bots,
            strategies=plan.limit_strategies,
            aiAnalysis=plan.limit_ai_analysis,
            backtests=plan.limit_backtests,
        ),
    )


def _build_current_subscription(
    plan_code: PlanEnum, sub: Subscription | None, *, fallback_unit_price: float = 0.0
) -> CurrentSubscriptionResponseData:
    """从 users.plan + 最新 active 订阅记录构造当前订阅概况（含 Stripe Billing 开关）。"""
    return CurrentSubscriptionResponseData(
        planCode=plan_code,
        status=sub.status if sub else SubscriptionStatusEnum.ACTIVE,
        billingCycle=sub.billing_cycle if sub else BillingCycleEnum.MONTHLY,
        unitPrice=float(sub.unit_price) if sub else fallback_unit_price,
        startedAt=_iso_or_none(sub.started_at) if sub else None,
        currentPeriodEnd=_iso_or_none(sub.current_period_end) if sub else None,
        canceledAt=_iso_or_none(sub.canceled_at) if sub else None,
        stripeEnabled=billing.stripe_enabled(),
    )


async def _get_plan(db: AsyncSession, code: PlanEnum) -> Plan | None:
    return await db.scalar(select(Plan).where(Plan.code == code))


class ListPlansViewModel(BaseViewModel):
    """套餐目录（free / pro / team），公开可读，无需登录。"""

    def __init__(self, request: Request, db: AsyncSession) -> None:
        super().__init__(request=request)
        self.db = db

    async def before(self) -> None:
        await super().before()
        plans = list((await self.db.scalars(select(Plan).order_by(Plan.sort_order.asc()))).all())
        self.operating_successfully([_build_plan_response(p) for p in plans])


class GetCurrentSubscriptionViewModel(BaseViewModel):
    """当前订阅概况（基于 users.plan + 最新 active 订阅记录）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        user = await self.db.get(User, int(self.checker.user_id))
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return

        sub = await self.db.scalar(
            select(Subscription)
            .where(
                Subscription.user_id == user.id,
                Subscription.status == SubscriptionStatusEnum.ACTIVE,
            )
            .order_by(Subscription.id.desc())
            .limit(1)
        )

        plan = await _get_plan(self.db, user.plan)
        unit_price = float(plan.price_monthly) if plan else 0.0
        self.operating_successfully(_build_current_subscription(user.plan, sub, fallback_unit_price=unit_price))


class ListUsageViewModel(BaseViewModel):
    """本月用量条（按当前套餐额度上限给出占比）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        user = await self.db.get(User, int(self.checker.user_id))
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return

        plan = await _get_plan(self.db, user.plan)
        if plan is None:
            self.not_found("套餐不存在")
            return

        bars = [
            self._build_bar(plan, metric, await actual_usage(self.db, user.id, metric)) for metric in UsageMetricEnum
        ]
        self.operating_successfully(bars)

    @staticmethod
    def _build_bar(plan: Plan, metric: UsageMetricEnum, used: int) -> UsageBarResponseData:
        limit = metric_limit(plan, metric)
        if limit < 0:
            value = "subscription.usageValue.unlimited"
            width = "100%"
        else:
            pct = 0 if limit == 0 else min(100, round(used / limit * 100))
            value = f"{used} / {limit}"
            width = f"{pct}%"
        return UsageBarResponseData(
            metric=metric,
            label=_USAGE_LABELS[metric],
            used=used,
            limit=limit,
            value=value,
            width=width,
        )


class ListInvoicesViewModel(BaseViewModel):
    """账单 / 发票历史（按时间倒序）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        invoices = (
            await self.db.scalars(
                select(Invoice).where(Invoice.user_id == int(self.checker.user_id)).order_by(Invoice.id.desc())
            )
        ).all()
        self.operating_successfully([self._build_invoice(i) for i in invoices])

    @staticmethod
    def _build_invoice(invoice: Invoice) -> InvoiceResponseData:
        return InvoiceResponseData(
            id=invoice.id,
            invoiceNo=invoice.invoice_no,
            planCode=invoice.plan_code,
            item=invoice.item,
            amount=float(invoice.amount),
            currency=invoice.currency,
            status=invoice.status,
            issuedAt=_iso_or_none(invoice.issued_at),
        )


class DownloadInvoiceViewModel(BaseViewModel):
    """发票下载：返回 Stripe 托管发票 PDF 链接（前端新开窗口打开）。"""

    audit_action = AuditActionEnum.EXPORT
    audit_resource = "invoice"
    audit_enabled = True

    def __init__(self, request: Request, db: AsyncSession, invoice_id: int, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.invoice_id = invoice_id
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        invoice = await self.db.get(Invoice, self.invoice_id)
        if invoice is None or invoice.user_id != int(self.checker.user_id):
            self.not_found("发票不存在")
            return
        if not billing.stripe_hosted_url(invoice.external_url):
            self.not_found("发票文件暂不可用")
            return

        if self._audit_context:
            self._audit_context.category = AuditCategoryEnum.SUBSCRIPTION
            self._audit_context.actor_type = ActorTypeEnum.USER
            self._audit_context.actor_id = self.checker.user_id
        self.set_audit_resource_id(str(invoice.id))
        self.operating_successfully(
            InvoiceDownloadResponseData(
                invoiceNo=invoice.invoice_no,
                filename=f"{invoice.invoice_no}.pdf",
                contentType="application/pdf",
                url=invoice.external_url,
            )
        )


class ChangePlanViewModel(BaseViewModel):
    """套餐变更兼容入口：付费套餐必须走 Stripe Checkout。"""

    audit_action = AuditActionEnum.UPDATE
    audit_resource = "subscription"
    audit_enabled = True

    def __init__(self, request: Request, db: AsyncSession, form: ChangePlanForm, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        user = await self.db.get(User, int(self.checker.user_id))
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        target = self.form.targetPlan
        if target == PlanEnum.FREE:
            self.illegal_parameters("降级为免费版请走取消订阅")
            return
        if target == user.plan:
            self.nothing_changed()
            return
        self.illegal_parameters("付费套餐必须通过结账流程完成支付")


class CancelSubscriptionViewModel(BaseViewModel):
    """取消订阅（POST /subscription/cancel）：撤销 active 订阅并降回免费套餐。

    若订阅由 Stripe 管理（有 stripe_subscription_id 且已配置 Stripe API），先取消 Stripe 侧订阅，
    避免本地降级后 Stripe 继续扣费。
    """

    audit_action = AuditActionEnum.UPDATE
    audit_resource = "subscription"
    audit_enabled = True

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        # 串行化同一账号的取消、结账与回调。
        user = await self.db.get(User, int(self.checker.user_id), with_for_update=True)
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        actives = (
            await self.db.scalars(
                select(Subscription).where(
                    Subscription.user_id == user.id,
                    Subscription.status == SubscriptionStatusEnum.ACTIVE,
                )
            )
        ).all()
        if not actives:
            if user.plan == PlanEnum.FREE:
                self.nothing_changed()
            else:
                self.operating_failed("找不到可取消的订阅，请先核对客户门户记录")
            return

        for sub in actives:
            if not sub.stripe_subscription_id:
                continue
            if not billing.stripe_enabled():
                self.system_error("支付服务未配置，无法安全取消 Stripe 订阅")
                return
            try:
                await asyncio.to_thread(
                    billing.cancel_subscription, sub.stripe_subscription_id, user.stripe_customer_id
                )
            except Exception as exc:
                logger.error(f"Stripe 订阅取消未确认 {type(exc).__name__}")
                self.system_error("取消订阅失败，请稍后重试或通过客户门户操作")
                return

        now = datetime.now(UTC).replace(tzinfo=None)
        for sub in actives:
            sub.status = SubscriptionStatusEnum.CANCELED
            sub.canceled_at = now
        user.plan = PlanEnum.FREE
        await self.db.commit()
        if self._audit_context:
            self._audit_context.category = AuditCategoryEnum.SUBSCRIPTION
            self._audit_context.actor_type = ActorTypeEnum.USER
            self._audit_context.actor_id = self.checker.user_id
        self.operating_successfully({})


class CreateCheckoutViewModel(BaseViewModel):
    """发起套餐升级 / 切换：创建 Stripe Checkout 会话返回跳转 URL。"""

    def __init__(self, request: Request, db: AsyncSession, form: ChangePlanForm, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.form = form
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        target = self.form.targetPlan
        user = await self.db.get(User, int(self.checker.user_id), with_for_update=True)
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        if target == PlanEnum.FREE:
            self.illegal_parameters("降级为免费版请走取消订阅")
            return
        if target == user.plan:
            self.nothing_changed()
            return
        plan = await _get_plan(self.db, target)
        if plan is None:
            self.not_found("目标套餐不存在")
            return

        cycle = self.form.billingCycle
        if not billing.stripe_enabled():
            self.illegal_parameters("结账服务未启用，请联系管理员")
            return
        try:
            checkout_url = await checkout(self.db, user, plan, cycle)
        except AppServiceException as exc:
            self.illegal_parameters(exc.message)
            return
        except Exception as exc:
            logger.warning(f"Stripe 结账未确认 {type(exc).__name__}")
            self.operating_failed("无法确认结账状态，请刷新套餐与用量后重试")
            return
        self.operating_successfully(CheckoutResponseData(mode="checkout", checkoutUrl=checkout_url, subscription=None))


class CreatePortalViewModel(BaseViewModel):
    """创建 Stripe Customer Portal 会话（管理订阅 / 支付方式 / 发票）。需已启用 Stripe 且已有客户。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        user = await self.db.get(User, int(self.checker.user_id))
        if user is None:
            self.unauthorized(AUTH_INVALID_MESSAGE)
            return
        if not billing.stripe_api_enabled():
            self.illegal_parameters("未启用 Stripe 客户门户")
            return
        if not user.stripe_customer_id:
            self.illegal_parameters("当前账户无可管理的 Stripe 订阅")
            return
        try:
            portal_url = await asyncio.to_thread(
                billing.create_billing_portal_session,
                customer_id=user.stripe_customer_id,
                return_url=f"{get_settings().frontend_base_url}/user?tab=plan&billing=portal",
            )
        except Exception as exc:
            logger.warning(f"Stripe 客户门户未确认 {type(exc).__name__}")
            self.operating_failed("无法打开客户门户，请稍后重试")
            return
        self.operating_successfully(PortalResponseData(portalUrl=portal_url))


class StripeWebhookViewModel(BaseViewModel):
    """处理 Stripe Webhook：验签 → 按事件更新本地订阅 / 发票 / users.plan。公开端点（仅靠签名鉴别）。"""

    def __init__(self, request: Request, db: AsyncSession, payload: bytes, sig_header: str) -> None:
        super().__init__(request=request)
        self.db = db
        self.payload = payload
        self.sig_header = sig_header

    async def before(self) -> None:
        await super().before()
        if not billing.stripe_enabled():
            self.system_error("结账服务未启用")
            return
        try:
            event = billing.construct_webhook_event(self.payload, self.sig_header)
        except Exception as exc:
            logger.warning(f"Stripe 回调验签失败 {type(exc).__name__}")
            self.illegal_parameters("Webhook 验签失败")
            return
        try:
            await accept_event(self.db, event)
        except Exception as exc:
            logger.error(f"Stripe 回调处理未完成 {type(exc).__name__}")
            self.system_error("Webhook 处理失败")
            return
        self.operating_successfully({"received": True})


class _AdminSubscriptionViewModel(BaseViewModel):
    """订阅后台基类：统一管理员校验。"""

    checker: PermissionChecker

    def _require_admin(self) -> bool:
        self.checker.require_auth()
        if self.checker.user_type != UserTypeEnum.ADMIN:
            self.forbidden("仅管理员可访问")
            return False
        return True


class UpdatePlanViewModel(_AdminSubscriptionViewModel):
    """后台编辑套餐元数据（名称 / 标语 / 价格 / 特性 / 额度 / 排序 / 高亮），落库。仅管理员。"""

    audit_action = AuditActionEnum.UPDATE
    audit_resource = "plan"
    audit_enabled = True

    def __init__(
        self, request: Request, db: AsyncSession, code: PlanEnum, form: PlanUpdateForm, checker: PermissionChecker
    ) -> None:
        super().__init__(request=request)
        self.code = code
        self.form = form
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        if not self._require_admin():
            return
        plan = await self.db.scalar(select(Plan).where(Plan.code == self.code).with_for_update())
        if plan is None:
            self.not_found("套餐不存在")
            return
        form = self.form
        if self.code == PlanEnum.FREE and (form.priceMonthly or form.priceYearlyPerMonth):
            self.illegal_parameters("免费套餐价格必须为零")
            return
        plan.name = form.name
        plan.tagline = form.tagline
        plan.price_monthly = form.priceMonthly
        plan.price_yearly_per_month = form.priceYearlyPerMonth
        plan.highlight = form.highlight
        plan.features = list(form.features)
        plan.limit_bots = form.limitBots
        plan.limit_strategies = form.limitStrategies
        plan.limit_ai_analysis = form.limitAiAnalysis
        plan.limit_backtests = form.limitBacktests
        plan.sort_order = form.sortOrder
        await self.db.commit()
        await self.db.refresh(plan)
        self.set_audit_resource_id(str(plan.code))
        self.operating_successfully(_build_plan_response(plan))


class SyncPlanToStripeViewModel(_AdminSubscriptionViewModel):
    """后台「同步到 Stripe」：创建 / 更新 Product + 月付 / 年付 Price，回填价格 ID 到 plans 表。仅管理员。"""

    audit_action = AuditActionEnum.UPDATE
    audit_resource = "plan"
    audit_enabled = True

    def __init__(self, request: Request, db: AsyncSession, code: PlanEnum, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.code = code
        self.checker = checker
        self.db = db

    async def before(self) -> None:
        await super().before()
        if not self._require_admin():
            return
        if not billing.stripe_api_enabled():
            self.system_error("支付服务未配置（缺少 STRIPE_SECRET_KEY）")
            return
        plan = await self.db.scalar(select(Plan).where(Plan.code == self.code).with_for_update())
        if plan is None:
            self.not_found("套餐不存在")
            return
        if float(plan.price_monthly) <= 0 and float(plan.price_yearly_per_month) <= 0:
            self.illegal_parameters("免费套餐无需同步到 Stripe")
            return

        result = await asyncio.to_thread(
            billing.sync_plan_to_stripe,
            code=str(plan.code),
            name=f"StratArk {str(plan.code).upper()}",
            price_monthly=float(plan.price_monthly),
            price_yearly_per_month=float(plan.price_yearly_per_month),
            product_id=plan.stripe_product_id,
            price_monthly_id=plan.stripe_price_monthly_id,
            price_yearly_id=plan.stripe_price_yearly_id,
        )
        plan.stripe_product_id = result["product_id"]
        plan.stripe_price_monthly_id = result["price_monthly_id"]
        plan.stripe_price_yearly_id = result["price_yearly_id"]
        await self.db.commit()
        await self.db.refresh(plan)
        self.set_audit_resource_id(str(plan.code))
        self.set_audit_metadata("stripeProductId", str(plan.stripe_product_id))
        self.operating_successfully(_build_plan_response(plan))
