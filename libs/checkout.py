"""单账户只能有一笔待确认结账。重试复用原请求，付费账户通过客户门户变更。"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from configs import get_settings
from libs.handler.exceptions import AppServiceException
from libs.integrations import billing
from models.account import PlanEnum
from models.billing import CheckoutAttempt
from models.subscription import BillingCycleEnum, Plan, Subscription, SubscriptionStatusEnum
from models.user import User


async def _existing(db: AsyncSession, user: User, price_id: str) -> tuple[CheckoutAttempt | None, str | None]:
    attempt = await db.scalar(
        select(CheckoutAttempt)
        .where(CheckoutAttempt.user_id == user.id, CheckoutAttempt.status == "pending")
        .order_by(CheckoutAttempt.id.desc())
        .with_for_update()
    )
    if not attempt:
        return None, None
    if attempt.customer_id != user.stripe_customer_id:
        raise AppServiceException("客户信息已变更，请先核对订阅记录")
    if not attempt.session_id:
        if attempt.created_at < datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=23):
            raise AppServiceException("原结账状态未确认，请联系管理员核对")
        if attempt.price_id != price_id:
            raise AppServiceException("上一笔结账尚未确认，请先重试原套餐")
        return attempt, None
    session = await asyncio.to_thread(billing.retrieve_checkout, attempt.session_id)
    if session["customer"] != user.stripe_customer_id or session["id"] != attempt.session_id:
        raise ValueError
    if session["status"] == "expired":
        attempt.status = "expired"
        return None, None
    if session["status"] != "open":
        raise AppServiceException("结账结果正在核对，请稍后刷新套餐与用量")
    if attempt.price_id != price_id:
        # 只结束本人尚未支付的旧结账页面。若期间已完成，Stripe 将拒绝过期请求。
        await asyncio.to_thread(billing.expire_checkout, attempt.session_id)
        attempt.status = "expired"
        return None, None
    url = billing.stripe_hosted_url(session["url"])
    if not url:
        raise ValueError
    return attempt, url


async def checkout(db: AsyncSession, user: User, plan: Plan, cycle: BillingCycleEnum) -> str:
    active = await db.scalar(
        select(Subscription.id).where(
            Subscription.user_id == user.id,
            Subscription.status == SubscriptionStatusEnum.ACTIVE,
            Subscription.plan_code != PlanEnum.FREE,
        )
    )
    if user.plan != PlanEnum.FREE or active:
        raise AppServiceException("已有订阅，请通过客户门户切换套餐")
    yearly = cycle == BillingCycleEnum.YEARLY
    price = plan.stripe_price_yearly_id if yearly else plan.stripe_price_monthly_id
    amount = Decimal(str(plan.price_yearly_per_month if yearly else plan.price_monthly)) * (1200 if yearly else 100)
    if not price or not plan.stripe_product_id or amount <= 0:
        raise AppServiceException("该套餐暂不可结账，请选择其他计费周期")
    await asyncio.to_thread(
        billing.verify_price, price, plan.stripe_product_id, int(amount), "year" if yearly else "month"
    )
    attempt, url = await _existing(db, user, price)
    if url:
        return url
    if not attempt:
        customer = await asyncio.to_thread(
            billing.ensure_customer,
            customer_id=user.stripe_customer_id,
            email=user.email,
            name=user.display_name,
            user_id=str(user.id),
        )
        user.stripe_customer_id = customer
        attempt = CheckoutAttempt(user_id=user.id, customer_id=customer, price_id=price, request_id=uuid4().hex)
        db.add(attempt)
        await db.commit()
    base = get_settings().frontend_base_url
    metadata = {"userId": str(user.id), "plan": str(plan.code), "cycle": str(cycle), "requestId": attempt.request_id}
    session_id, url = await asyncio.to_thread(
        billing.create_checkout_session,
        customer_id=attempt.customer_id,
        price_id=price,
        success_url=f"{base}/user?tab=plan&billing=success",
        cancel_url=f"{base}/pricing?billing=cancel",
        metadata=metadata,
        request_id=attempt.request_id,
    )
    attempt.session_id = session_id
    await db.commit()
    return url
