"""通知订阅隔离、回读、渠道版本和真实响应语义。"""

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import Request
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from forms.notification import NotificationChannelTestForm
from libs.auth.permissions import PermissionChecker
from libs.ctrl.db.sqlalchemy import Base
from libs.integrations import notifier
from libs.notification_digest import _next_due, process_due
from libs.notification_events import _publish
from models.notification import Notification, NotificationChannel, NotificationDigest, NotificationSubscription
from models.user import User
from view_models.dashboard import _count_notifications
from view_models.navigation import _build_counts
from view_models.notification import (
    ListNotificationsViewModel,
    MarkAllNotificationsReadViewModel,
    MarkNotificationReadViewModel,
    SendChannelTestViewModel,
    _channel_error,
)


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", execution_options={"schema_translate_map": {Base.metadata.schema: None}})
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = self.session = Session(engine, expire_on_commit=False)
        self.addCleanup(session.close)
        self.db = MagicMock(spec=AsyncSession)
        self.db.add = session.add
        for name in ("scalar", "scalars", "get", "refresh", "commit", "execute"):
            setattr(self.db, name, AsyncMock(side_effect=getattr(session, name)))
        self.request = MagicMock(spec=Request)
        self.checker = MagicMock(spec=PermissionChecker)
        self.checker.user_id = 1
        session.add(User(id=1, email="one@example.invalid", hashed_password=""))
        session.commit()
        self.send = self.enterContext(patch.object(httpx.Client, "send"))
        self.enterContext(patch.object(notifier.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]))

    async def test_inbox_window_aligned_with_badges_and_bulk_read(self) -> None:
        channel = NotificationChannel(
            user_id=1, channel_kind="web", is_enabled=True, config={"retention": "30d", "sound": True, "desktop": True},
        )
        prior = Notification(user_id=1, created_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=40))
        recent = Notification(user_id=1)
        self.session.add_all([channel, prior, recent, Notification(user_id=2)])
        self.session.commit()
        feed = ListNotificationsViewModel(self.request, self.db, self.checker, None, False)
        await feed.before()
        self.assertEqual([item.id for item in feed.data.items], [recent.id])
        counts = await _build_counts(self.db, 1)
        self.assertEqual(counts.latestUnreadId, recent.id)
        self.assertTrue(counts.desktopAlerts and counts.soundAlerts)
        self.assertEqual(counts.notifications, feed.data.unreadCount)
        self.assertEqual(await _count_notifications(self.db, 1), 1)
        await MarkAllNotificationsReadViewModel(self.request, self.db, self.checker).before()
        self.assertFalse(prior.is_read)
        channel.config = {"retention": "90d"}
        self.session.commit()
        await feed.before()
        self.assertEqual(feed.data.unreadCount, 1)
        self.assertEqual(len(feed.data.items), 2)
        self.assertIsNotNone(notifier.validate_config("web", {"desktop": "false"}))
        self.assertIsNotNone(notifier.validate_config("web", {"retention": "invalid"}))

    async def test_repeat_reads_and_updated_count(self) -> None:
        rows = [Notification(user_id=i) for i in [1, 1, 2]]
        self.session.add_all(rows)
        self.session.commit()
        one = MarkNotificationReadViewModel(self.request, self.db, rows[0].id, self.checker)
        await one.before()
        await one.before()
        self.assertTrue(one.data.isRead)
        bulk = MarkAllNotificationsReadViewModel(self.request, self.db, self.checker)
        await bulk.before()
        self.assertEqual(bulk.data.updated, 1)
        self.assertFalse(rows[-1].is_read)
        await bulk.before()
        self.assertEqual(bulk.data.updated, 0)

    async def test_old_destination_version_never_sends(self) -> None:
        channel = NotificationChannel(user_id=1, channel_kind="web")
        self.session.add(channel)
        self.session.commit()
        form = NotificationChannelTestForm(version="stale")
        vm = SendChannelTestViewModel(self.request, self.db, channel.id, form, self.checker)
        await vm.before()
        self.assertIsNone(vm.data)
        form.version = channel.updated_at.isoformat()
        await vm.before()
        self.assertTrue(vm.data.ok)
        self.assertIsNotNone(self.session.scalar(select(Notification)))
        self.send.assert_not_called()

    async def test_channel_errors_and_content_type(self) -> None:
        self.send.return_value = httpx.Response(200, json={"code": 2001})
        result = await notifier.send_test("lark", {"webhookUrl": "https://example.invalid/test"})
        self.assertFalse(result.ok)
        self.send.return_value = httpx.Response(204)
        result = await notifier.send_test(
            "webhook",
            {
                "url": "https://example.invalid/test",
                "method": "PUT",
                "contentType": "application/x-www-form-urlencoded",
            },
        )
        self.assertTrue(result.ok)
        request = self.send.call_args.args[0]
        self.assertEqual(request.method, "PUT")
        self.assertEqual(request.headers["Host"], "example.invalid")
        self.assertEqual(request.extensions["sni_hostname"], "example.invalid")
        self.assertIn(b"source=strat-ark", request.content)
        with patch.object(notifier.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            result = await notifier.send_test("webhook", {"url": "https://example.invalid/test"})
        self.assertFalse(result.ok)
        self.assertEqual(self.send.call_count, 2)

    async def test_scheduled_digest_aggregates_only_subscribed_events_once(self) -> None:
        now = datetime(2026, 12, 27, 10)
        due = datetime(2026, 12, 28, 9)
        self.assertEqual(_next_due(now, "weekly", "09:00"), due)
        self.assertEqual(_next_due(due, "weekly", "09:00"), due + timedelta(days=7))
        self.assertEqual(_next_due(due, "daily", "09:00"), due + timedelta(days=1))
        config = {"frequency": "daily", "digestTime": "09:00", "inbox": "one@example.invalid"}
        self.assertIsNotNone(notifier.validate_config("email", config | {"digestTime": "24:00"}))
        self.session.get(User, 1).is_verified = True
        self.assertIsNone(await _channel_error(self.db, 1, "email", config))
        other = config | {"inbox": "other@example.invalid"}
        self.assertIsNotNone(await _channel_error(self.db, 1, "email", other))
        self.session.add(NotificationChannel(user_id=1, channel_kind="email", is_enabled=True, config=config))
        self.session.commit()
        with patch("libs.notification_digest._now", return_value=now), patch.object(notifier, "dispatch") as send:
            for event in ("bot_lifecycle", "api_key", "api_key"):
                await _publish(self.db, 1, event, "bot", 1, "仅站内可见")
            send.assert_not_called()
            self.assertFalse(await process_due(self.db, now))
            self.session.add(
                NotificationSubscription(user_id=1, channel_kind="email", event_key="bot_lifecycle", is_enabled=False)
            )
            self.session.commit()
            send.return_value = notifier.ChannelSendResult.accepted("email", "已受理")
            self.assertTrue(await process_due(self.db, due))
            self.assertFalse(await process_due(self.db, due))
            send.assert_awaited_once_with("email", config, "每日通知摘要", "交易账户连接异常 2 条", config["inbox"])
        self.assertEqual(self.session.scalar(select(NotificationDigest)).state, "accepted")

    async def test_unconfirmed_digest_does_not_resend(self) -> None:
        config = {"frequency": "weekly", "inbox": "one@example.invalid"}
        self.session.get(User, 1).is_verified = True
        self.session.add(NotificationChannel(user_id=1, channel_kind="email", is_enabled=True, config=config))
        self.session.commit()
        with patch.object(notifier, "dispatch") as send:
            await _publish(self.db, 1, "api_key", "exchange", 1, "检查连接")
            send.return_value.ok = False
            now = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=8)
            self.assertTrue(await process_due(self.db, now))
            self.assertFalse(await process_due(self.db, now))
            send.assert_awaited_once()
        self.assertEqual(self.session.scalar(select(NotificationDigest)).state, "unconfirmed")

    async def test_verified_email_only(self) -> None:
        addr = "one@example.invalid"
        with patch.object(notifier, "get_settings"), patch.object(notifier, "EmailController") as smtp:
            smtp.return_value.send_email_with_ssl = AsyncMock(return_value=True)
            self.assertFalse((await notifier.send_test("email", {"inbox": addr})).ok)
            smtp.assert_not_called()
            self.assertTrue((await notifier.send_test("email", {"inbox": addr}, addr)).ok)
            smtp.return_value.send_email_with_ssl.assert_awaited_once()

    async def test_opt_out_and_partial_failure(self) -> None:
        self.session.add_all(
            [
                NotificationChannel(user_id=1, channel_kind="telegram", is_enabled=True),
                NotificationChannel(user_id=2, channel_kind="telegram", is_enabled=True),
                NotificationSubscription(user_id=1, channel_kind="web", event_key="api_key", is_enabled=False),
            ]
        )
        self.session.commit()
        with patch("libs.notification_events._send", return_value=False) as dispatch:
            await _publish(self.db, 1, "api_key", "exchange", 8, "检查连接")
            self.assertIsNone(self.session.scalar(select(Notification)))
            await _publish(self.db, 1, "new_signal", "signal", 9, "新信号")
            dispatch.assert_awaited_once()
        records = self.session.scalars(select(Notification)).all()
        self.assertEqual([n.user_id for n in records], [1, 1])
        self.assertEqual(records[0].resource_id, "9")
        self.assertIn("未确认", records[1].title)
