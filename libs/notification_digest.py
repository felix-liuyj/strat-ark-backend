"""邮件摘要独立于站内消息，按协调世界时分批，外发前持久化领取状态。"""

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from configs import get_settings
from libs.ctrl.db.sqlalchemy import new_async_session
from libs.integrations import notifier
from libs.logger import logger
from models.notification import (
    ChannelKindEnum,
    Notification,
    NotificationChannel,
    NotificationDigest,
    NotificationSubscription,
)
from models.user import User


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _next_due(now: datetime, frequency: str, clock: str) -> datetime:
    hour, minute = map(int, clock.split(":"))
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if frequency == "weekly":
        due += timedelta(days=(-now.weekday()) % 7)
    if due <= now:
        due += timedelta(days=7 if frequency == "weekly" else 1)
    return due


async def enqueue_email(db: AsyncSession, channel: NotificationChannel, event: str) -> bool:
    if channel.channel_kind != ChannelKindEnum.EMAIL:
        return False
    config = channel.config or {}
    frequency = config.get("frequency", "realtime")
    if frequency == "realtime" or notifier.validate_config("email", config):
        return False
    # 调用方已锁定该用户的渠道，写入同一批次时不会丢失计数。
    due = _next_due(_now(), frequency, config.get("digestTime", "09:00"))
    batch = await db.scalar(
        select(NotificationDigest).where(
            NotificationDigest.channel_id == channel.id, NotificationDigest.due_at == due,
        ).with_for_update()
    )
    if batch is None:
        batch = NotificationDigest(channel_id=channel.id, due_at=due, counts={})
        db.add(batch)
    batch.counts = batch.counts | {event: batch.counts.get(event, 0) + 1}
    return True


async def _subscribed(db: AsyncSession, owner: int, counts: dict[str, int]) -> dict[str, int]:
    rows = await db.scalars(
        select(NotificationSubscription).where(
            NotificationSubscription.user_id == owner,
            NotificationSubscription.channel_kind == ChannelKindEnum.EMAIL,
        )
    )
    enabled = {key for key, kinds in notifier.EVENT_DEFAULTS.items() if "email" in kinds}
    for row in rows.all():
        if row.is_enabled:
            enabled.add(row.event_key)
        else:
            enabled.discard(row.event_key)
    return {key: n for key, n in counts.items() if key in enabled}


async def _deliver(db: AsyncSession, batch: NotificationDigest) -> None:
    from libs.notification_events import _EVENTS

    channel = await db.get(NotificationChannel, batch.channel_id)
    if not channel or not channel.is_enabled or channel.channel_kind != ChannelKindEnum.EMAIL:
        return
    config = channel.config or {}
    if config.get("frequency") not in ("daily", "weekly") or notifier.validate_config("email", config):
        return
    user = await db.get(User, channel.user_id)
    if not user or not user.is_active or not user.is_verified:
        return
    if str(config["inbox"]).strip().casefold() != user.email.casefold():
        return
    counts = await _subscribed(db, user.id, batch.counts)
    lines = [f"{_EVENTS[key][1]} {n} 条" for key, n in counts.items() if key in _EVENTS]
    if not lines:
        return
    title = "每日通知摘要" if config["frequency"] == "daily" else "每周通知摘要"
    address = user.email
    owner = user.id
    # SMTP 无幂等键。崩溃、超时或断连后留作未确认，不能当作未投递再发一遍。
    batch.state = "unconfirmed"
    await db.commit()
    result = await notifier.dispatch("email", config, title, "，".join(lines), address)
    if result.ok:
        batch.state = "accepted"
    else:
        logger.warning("邮件摘要未确认 batch=%s", batch.id)
        db.add(Notification(user_id=owner, title="邮件摘要未确认", description="请检查邮件渠道和收件箱。"))


async def process_due(db: AsyncSession, now: datetime) -> bool:
    batch = await db.scalar(
        select(NotificationDigest)
        .where(NotificationDigest.state == "pending", NotificationDigest.due_at <= now)
        .order_by(NotificationDigest.due_at, NotificationDigest.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if batch is None:
        return False
    batch.state = "skipped"
    await _deliver(db, batch)
    await db.commit()
    return True


async def run_digests() -> None:
    """邮件服务不可用时保留待发批次，下一轮重新检查。"""
    settings = get_settings()
    while True:
        try:
            if settings.SMTP_HOST and settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
                async with new_async_session() as db:
                    if await process_due(db, _now()):
                        continue
        except Exception as exc:
            logger.warning("邮件摘要处理中断 error=%s", type(exc).__name__)
        await asyncio.sleep(60)
