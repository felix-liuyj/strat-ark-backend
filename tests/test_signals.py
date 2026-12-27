"""人工登记与信号复核状态一致性。"""

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Request
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from forms.ai import SignalReviewForm
from forms.signals import SignalCreateForm, SignalExecutionForm
from libs.auth.permissions import PermissionChecker
from libs.ctrl.db.sqlalchemy import Base
from libs.integrations.trading_agents import SignalReviewResult
from models.signals import Signal
from models.subscription import Plan
from models.user import User
from view_models.ai import ReviewSignalViewModel
from view_models.signals import (
    ApproveSignalViewModel,
    CreateSignalViewModel,
    ExecuteSignalViewModel,
    ListSignalsViewModel,
    RejectSignalViewModel,
)


class SignalTests(unittest.IsolatedAsyncioTestCase):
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
        self.signal = Signal(user_id=1, symbol="BTC/USDT", direction="long", confidence=0.7, entry_price=12)
        session.add(User(id=1, email="signal@example.invalid", hashed_password=""))
        session.add(Plan(code="free", limit_ai_analysis=1))
        session.add(self.signal)
        session.commit()
        self.args = self.request, self.db, self.signal.id, self.checker

    async def test_only_owner_can_confirm_approved_signal(self) -> None:
        confirm = SignalExecutionForm(manualConfirmation=True)
        execute = ExecuteSignalViewModel(*self.args, confirm)
        await execute.before()
        self.checker.user_id = 2
        await ApproveSignalViewModel(*self.args).before()
        self.db.commit.assert_not_awaited()
        self.checker.user_id = 1
        await ApproveSignalViewModel(*self.args).before()
        await ExecuteSignalViewModel(*self.args, SignalExecutionForm(manualConfirmation=False)).before()
        self.assertEqual(self.signal.status, "approved")
        await execute.before()
        await execute.before()
        await RejectSignalViewModel(*self.args).before()
        self.assertEqual(self.signal.status, "executed")
        self.assertEqual(self.db.commit.await_count, 2)

    async def test_review_is_atomic_and_idempotent(self) -> None:
        form = SignalReviewForm(signalId=self.signal.id)
        review = ReviewSignalViewModel(self.request, self.db, form, self.checker)
        result = SignalReviewResult("review", 0.6, "medium", "核对价位", [], datetime.now(UTC))
        with (
            patch("view_models.ai._load_gateway", return_value=None),
            patch("view_models.ai.trading_agents.review_signal", return_value=result) as gateway,
        ):
            await review.before()
            await review.before()
            gateway.assert_awaited_once()
            self.assertEqual(gateway.await_args.kwargs["prices"], (12, None, None))
        listing = ListSignalsViewModel(self.request, self.db, self.checker)
        await listing.before()
        self.assertEqual(listing.data[0].reviewSummary, "核对价位")
        self.assertEqual(listing.data[0].status, "reviewed")
        self.checker.user_id = 2
        await listing.before()
        self.assertFalse(listing.data)

    async def test_invalid_levels_never_saved(self) -> None:
        form = SignalCreateForm(symbol="BTC/USDT", direction="short", entryPrice=20, stopLoss=18)
        await CreateSignalViewModel(self.request, self.db, form, self.checker).before()
        self.db.commit.assert_not_awaited()
