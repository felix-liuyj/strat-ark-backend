"""业务写入确认后投递订阅通知，不复用请求会话，不重发结果未知的消息。"""

import asyncio

from fastapi import BackgroundTasks, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from libs.ctrl.db.sqlalchemy import new_async_session
from libs.integrations import notifier
from libs.logger import logger
from libs.notification_digest import enqueue_email
from libs.secure_config import NOTIFICATION_SENSITIVE_CONFIG_KEYS, decrypt_sensitive_config
from models.notification import (
    ChannelKindEnum,
    Notification,
    NotificationChannel,
    NotificationSubscription,
    NotificationTypeEnum,
)
from models.user import User

__all__ = ("bind_delivery", "notify")

_EVENTS = {
    "new_signal": (NotificationTypeEnum.TRADE, "新信号待审核"),
    "bot_lifecycle": (NotificationTypeEnum.BOT, "机器人运行状态更新"),
    "backtest_done": (NotificationTypeEnum.AI, "分析任务已完成"),
    "api_key": (NotificationTypeEnum.ALERT, "交易账户连接异常"),
    "daily_loss": (NotificationTypeEnum.RISK, "每日亏损告警"),
    "stop_loss": (NotificationTypeEnum.RISK, "止损已触发"),
    "order_filled": (NotificationTypeEnum.TRADE, "订单已成交"),
}


async def bind_delivery(request: Request, background: BackgroundTasks) -> None:
    request.state.notification_tasks = background


def notify(request: Request, user_id: int, event: str, resource: str, resource_id: int, message: str) -> None:
    tasks = getattr(request.state, "notification_tasks", None)
    if isinstance(tasks, BackgroundTasks):
        tasks.add_task(_deliver, user_id, event, resource, resource_id, message)


async def _targets(db: AsyncSession, user_id: int, event: str) -> tuple[bool, list[NotificationChannel]]:
    enabled = set(notifier.EVENT_DEFAULTS[event])
    overrides = await db.scalars(
        select(NotificationSubscription).where(
            NotificationSubscription.user_id == user_id,
            NotificationSubscription.event_key == event,
        )
    )
    for item in overrides.all():
        if item.is_enabled:
            enabled.add(item.channel_kind)
        else:
            enabled.discard(item.channel_kind)
    channels = await db.scalars(
        select(NotificationChannel).where(NotificationChannel.user_id == user_id).order_by(NotificationChannel.id)
        .with_for_update()
    )
    web = "web" in enabled
    external = []
    for channel in channels.all():
        if channel.channel_kind == ChannelKindEnum.WEB:
            web = web and channel.is_enabled
        elif channel.is_enabled and channel.channel_kind in enabled:
            external.append(channel)
    return web, external


async def _send(channel: NotificationChannel, title: str, email: str | None) -> bool:
    config = decrypt_sensitive_config(channel.config, NOTIFICATION_SENSITIVE_CONFIG_KEYS)
    if channel.channel_kind == ChannelKindEnum.EMAIL and config.get("frequency", "realtime") != "realtime":
        return False
    result = await notifier.dispatch(channel.channel_kind, config, title, "请登录 Strat Ark 查看详情。", email)
    return result.ok


async def _deliver(user_id: int, event: str, resource: str, resource_id: int, message: str) -> None:
    try:
        async with new_async_session() as db:
            await _publish(db, user_id, event, resource, resource_id, message)
    except Exception as exc:
        logger.warning("订阅投递未完成 event=%s resource=%s error=%s", event, resource_id, type(exc).__name__)


async def _publish(db: AsyncSession, user_id: int, event: str, resource: str, resource_id: int, message: str) -> None:
    user = await db.get(User, user_id)
    if not user or not user.is_active:
        return
    kind, title = _EVENTS[event]
    web, external = await _targets(db, user_id, event)
    email = user.email if user.is_verified else None
    if web:
        db.add(
            Notification(
                user_id=user_id,
                notif_type=kind,
                title=title,
                description=message[:1024],
                resource=resource,
                resource_id=str(resource_id),
            )
        )
    external = [item for item in external if not await enqueue_email(db, item, event)]
    await db.commit()
    results = await asyncio.gather(*(_send(item, title, email) for item in external), return_exceptions=True)
    failures = [str(item.channel_kind) for item, ok in zip(external, results, strict=True) if ok is not True]
    if failures:
        logger.warning("外部通知未确认 event=%s channels=%s", event, ",".join(failures))
        if web:
            db.add(
                Notification(
                    user_id=user_id,
                    notif_type=NotificationTypeEnum.ALERT,
                    title="部分通知未确认",
                    description=f"{title} · 请检查通知渠道设置（{'、'.join(failures)}）",
                    resource=resource,
                    resource_id=str(resource_id),
                )
            )
            await db.commit()
