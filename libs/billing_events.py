"""先验签入站，持久化事件标识，再按 Stripe 当前状态对账。"""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from configs import get_settings
from libs.integrations import billing
from models.account import PlanEnum
from models.billing import CheckoutAttempt, StripeReceipt
from models.subscription import BillingCycleEnum, Invoice, InvoiceStatusEnum, Plan, Subscription, SubscriptionStatusEnum
from models.user import User

type Payload = dict[str, Any]
_INVOICES = {"invoice.paid", "invoice.payment_succeeded"}
_CHECKOUT = {"checkout.session.completed", "checkout.session.async_payment_succeeded"}
_CHANGES = {"customer.subscription.updated", "customer.subscription.deleted", "customer.subscription.created"}


def _time(stamp: int) -> datetime:
    return datetime.fromtimestamp(stamp, UTC).replace(tzinfo=None)


async def accept_event(db: AsyncSession, event: Payload) -> None:
    live = event["livemode"]
    if type(live) is not bool or live != ("_live_" in (get_settings().STRIPE_SECRET_KEY or "")):
        raise ValueError("事件与支付环境不匹配")
    if event["type"] not in _INVOICES | _CHECKOUT | _CHANGES:
        return
    # 项目仅配置一个平台 Webhook，未启用 Connect 代收。
    if event.get("account") or event.get("context"):
        raise ValueError("不支持的商户范围")
    scope = {"event_id": event["id"], "account": "platform", "livemode": live}
    stmt = select(StripeReceipt).filter_by(**scope).with_for_update()
    receipt = await db.scalar(stmt)
    if not receipt:
        db.add(StripeReceipt(**scope, event_type=event["type"]))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
        receipt = (await db.scalars(stmt)).one()
    if receipt.status == "processed":
        return
    try:
        await _reconcile(db, event)
        receipt.status = "processed"
        receipt.attempts += 1
        receipt.error_type = None
        await db.commit()
    except Exception as exc:
        await db.rollback()
        receipt = (await db.scalars(stmt)).one()
        if receipt.status != "processed":
            receipt.status = "failed"
            receipt.attempts += 1
            receipt.error_type = type(exc).__name__[:80]
            await db.commit()
        raise


def _sub_id(kind: str, obj: Payload) -> str | None:
    if kind in _CHANGES:
        return obj["id"]
    parent = obj.get("parent") or {}
    details = parent.get("subscription_details") or {}
    return obj.get("subscription") or details.get("subscription")


async def _reconcile(db: AsyncSession, event: Payload) -> None:
    kind = event["type"]
    obj = event["data"]["object"]
    sub_id = _sub_id(kind, obj)
    if not sub_id or not obj.get("customer"):
        return
    stmt = select(User).where(User.stripe_customer_id == obj["customer"]).with_for_update()
    user = (await db.scalars(stmt)).one_or_none()
    if not user:
        return
    # 持锁后再读 Stripe，乱序的旧事件不能恢复已取消的权益。
    current = await asyncio.to_thread(billing.retrieve_subscription, sub_id)
    if (
        current["id"] != sub_id
        or current["customer"] != user.stripe_customer_id
        or current["livemode"] is not event["livemode"]
    ):
        raise ValueError("订阅归属不一致")
    local = (await db.scalars(select(Subscription).where(Subscription.stripe_subscription_id == sub_id))).one_or_none()
    if local and local.user_id != user.id:
        raise ValueError("本地订阅归属不一致")
    await _confirm_attempt(db, user, current, obj if kind in _CHECKOUT else None)
    if current["status"] in {"canceled", "unpaid", "incomplete_expired", "paused"}:
        if local and local.status == SubscriptionStatusEnum.ACTIVE:
            local.status = SubscriptionStatusEnum.CANCELED
            local.canceled_at = _time(current.get("canceled_at") or event["created"])
            other = await db.scalar(
                select(Subscription.id).where(
                    Subscription.user_id == user.id,
                    Subscription.id != local.id,
                    Subscription.status == SubscriptionStatusEnum.ACTIVE,
                    Subscription.plan_code != PlanEnum.FREE,
                )
            )
            if not other and user.plan == local.plan_code:
                user.plan = PlanEnum.FREE
    elif current["status"] == "active":
        latest = current.get("latest_invoice") or {}
        if latest.get("status") == "paid":
            local = await _activate(db, user, current, local)
            await _invoice(db, user, local, latest)
    if kind in _INVOICES and local:
        await _invoice(db, user, local, obj)


async def _confirm_attempt(db: AsyncSession, user: User, current: Payload, session: Payload | None) -> None:
    metadata = current.get("metadata") or {}
    if metadata.get("userId") and str(user.id) != metadata["userId"]:
        raise ValueError("结账用户不匹配")
    if not (request_id := metadata.get("requestId")):
        return  # 兼容在途的旧版 Checkout。
    row = await db.scalar(select(CheckoutAttempt).where(CheckoutAttempt.request_id == request_id).with_for_update())
    if not row or row.user_id != user.id or row.customer_id != user.stripe_customer_id:
        raise ValueError("结账记录归属不匹配")
    if session:
        if row.session_id not in (None, session["id"]) or session.get("mode") != "subscription":
            raise ValueError("结账会话不匹配")
        row.session_id = session["id"]
    if current["status"] in {"active", "canceled", "incomplete_expired"}:
        row.status = "closed"


async def _activate(db: AsyncSession, user: User, current: Payload, local: Subscription | None) -> Subscription:
    (item,) = current["items"]["data"]
    price = item["price"]
    plan = (
        await db.scalars(
            select(Plan).where(
                or_(
                    Plan.stripe_price_monthly_id == price["id"],
                    Plan.stripe_price_yearly_id == price["id"],
                )
            )
        )
    ).one_or_none()
    if not plan and local and local.status == SubscriptionStatusEnum.ACTIVE:
        # 调价后老订阅可继续续原价，只接受相同产品、周期、历史单价。
        plan = await db.scalar(select(Plan).where(Plan.code == local.plan_code))
        yearly = local.billing_cycle == BillingCycleEnum.YEARLY
        unit = Decimal(str(local.unit_price))
    elif plan:
        yearly = plan.stripe_price_yearly_id == price["id"]
        unit = Decimal(str(plan.price_yearly_per_month if yearly else plan.price_monthly))
    else:
        raise ValueError("订阅价格尚未核对")
    if not plan or plan.code == PlanEnum.FREE or price["product"] != plan.stripe_product_id:
        raise ValueError("订阅产品不一致")
    cycle = BillingCycleEnum.YEARLY if yearly else BillingCycleEnum.MONTHLY
    if (
        price["currency"] != "usd"
        or price["unit_amount"] != unit * (1200 if yearly else 100)
        or price["recurring"]["interval"] != ("year" if yearly else "month")
        or price["recurring"]["interval_count"] != 1
        or item["quantity"] != 1
        or unit <= 0
    ):
        raise ValueError("订阅金额或周期不一致")
    if not local:
        local = Subscription(
            user_id=user.id, stripe_subscription_id=current["id"], started_at=_time(current["start_date"])
        )
        db.add(local)
    active = await db.scalars(
        select(Subscription).where(
            Subscription.user_id == user.id,
            Subscription.status == SubscriptionStatusEnum.ACTIVE,
            Subscription.id != local.id,
        )
    )
    for previous in active:
        if previous.stripe_subscription_id:
            raise ValueError("存在另一笔有效订阅，请核对")
        previous.status = SubscriptionStatusEnum.CANCELED
        previous.canceled_at = datetime.now(UTC).replace(tzinfo=None)
    local.plan_code = user.plan = plan.code
    local.status = SubscriptionStatusEnum.ACTIVE
    local.canceled_at = None
    local.billing_cycle = cycle
    local.unit_price = unit
    local.current_period_end = _time(item.get("current_period_end") or current["current_period_end"])
    await db.flush()
    return local


async def _invoice(db: AsyncSession, user: User, sub: Subscription, inv: Payload) -> None:
    amount = inv["amount_paid"]
    if (
        inv["customer"] != user.stripe_customer_id
        or inv["status"] != "paid"
        or inv["currency"] != "usd"
        or type(amount) is not int
        or amount < 0
        or _sub_id("invoice.paid", inv) != sub.stripe_subscription_id
    ):
        raise ValueError("发票归属、金额或状态不一致")
    number = inv.get("number") or inv["id"]
    previous = await db.scalar(select(Invoice).where(Invoice.invoice_no == number))
    if previous:
        if previous.user_id != user.id or previous.subscription_id not in (None, sub.id):
            raise ValueError("发票记录冲突")
        previous.subscription_id = sub.id
        return
    paid = (inv.get("status_transitions") or {}).get("paid_at") or inv["created"]
    url = billing.stripe_hosted_url(inv.get("invoice_pdf")) or billing.stripe_hosted_url(inv.get("hosted_invoice_url"))
    db.add(
        Invoice(
            user_id=user.id,
            subscription_id=sub.id,
            invoice_no=number,
            plan_code=sub.plan_code,
            item="subscription.invoice.subscription",
            amount=Decimal(amount) / 100,
            currency="USD",
            status=InvoiceStatusEnum.PAID,
            issued_at=_time(paid),
            external_url=url,
        )
    )
    await db.flush()
