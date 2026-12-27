"""通知列表、批量已读与各处未读数共享同一可见范围，保留原始记录。"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from models.notification import ChannelKindEnum, Notification, NotificationChannel


@dataclass(frozen=True)
class Inbox:
    user_id: int
    since: datetime | None
    desktop: bool
    sound: bool

    def filters(self) -> list[ColumnElement[bool]]:
        where = [Notification.user_id == self.user_id]
        if self.since is not None:
            where.append(Notification.created_at >= self.since)
        return where

    async def unread(self, db: AsyncSession) -> int:
        stmt = select(func.count()).select_from(Notification).where(*self.filters(), Notification.is_read.is_(False))
        return int(await db.scalar(stmt) or 0)


async def inbox_for(db: AsyncSession, user_id: int) -> Inbox:
    channel = await db.scalar(
        select(NotificationChannel).where(
            NotificationChannel.user_id == user_id, NotificationChannel.channel_kind == ChannelKindEnum.WEB,
        )
    )
    config = (channel.config or {}) if channel else {}
    enabled = bool(channel and channel.is_enabled)
    retention = config.get("retention")
    days = 30 if retention == "30d" else 90 if retention == "90d" else 0
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days) if days else None
    return Inbox(user_id, since, enabled and config.get("desktop") is True, enabled and config.get("sound") is True)
