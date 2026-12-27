"""账户规则、告警归属及处置回归。"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Request
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from forms.risk import RiskEventResolveForm, RiskRuleCreateForm, RiskRulesBulkUpdateForm, RiskRuleUpdateForm
from libs.auth.permissions import PermissionChecker
from libs.ctrl.db.sqlalchemy import Base
from models.risk import RiskEvent, RiskRule
from models.user import User
from view_models.risk import (
    CreateRiskRuleViewModel,
    ListRiskRulesViewModel,
    ResolveRiskEventViewModel,
    UpdateRiskRulesBulkViewModel,
    UpdateRiskRuleViewModel,
)

VALUES = {
    "dailyLossLimit": 4.5,
    "maxDrawdown": 15,
    "maxPositionSize": 7,
    "maxLeverage": 2,
    "cooldownCount": 4,
    "cooldownHours": 8.5,
    "newsFilter": False,
}


class RiskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", execution_options={"schema_translate_map": {Base.metadata.schema: None}})
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = self.session = Session(engine, expire_on_commit=False, autoflush=False)
        self.addCleanup(session.close)
        self.db = MagicMock(spec=AsyncSession)
        self.db.add = session.add
        for name in ("scalar", "scalars", "get", "refresh", "commit"):
            setattr(self.db, name, AsyncMock(side_effect=getattr(session, name)))
        self.request = MagicMock(spec=Request)
        self.checker = MagicMock(spec=PermissionChecker)
        self.checker.user_id = 1
        session.add(User(id=1, email="one@example.invalid", hashed_password=""))
        session.commit()

    async def test_persistent_identity_and_distinct_cooldowns(self) -> None:
        listing = ListRiskRulesViewModel(self.request, self.db, self.checker)
        await listing.before()
        self.assertEqual(len(listing.data), 9)
        self.assertIsNone(self.session.scalar(select(RiskRule)))
        toggle = UpdateRiskRuleViewModel(self.request, self.db, -6, RiskRuleUpdateForm(enabled=False), self.checker)
        await toggle.before()
        first = toggle.data.id
        await toggle.before()
        self.assertEqual(toggle.data.id, first)
        await listing.before()
        self.assertEqual(len(listing.data), 9)
        custom = RiskRule(user_id=1, label="独立规则", scope="strategy", rule_type="cooldown", limit_value=99)
        event = RiskEvent(user_id=1, level="danger", rule_id=first)
        self.session.add_all([custom, event])
        self.session.commit()
        bulk = UpdateRiskRulesBulkViewModel(self.request, self.db, RiskRulesBulkUpdateForm(**VALUES), self.checker)
        await bulk.before()
        ids = [row.id for row in bulk.data]
        await bulk.before()
        self.assertEqual(ids, [row.id for row in bulk.data])
        self.assertEqual(len(ids), 10)
        self.session.expire_all()
        self.assertEqual(custom.limit_value, 99)
        self.assertFalse(self.session.get(RiskRule, event.rule_id).enabled)
        limits = {r.label: r.limitValue for r in bulk.data}
        self.assertEqual((limits["risk.ruleCooldown"], limits["risk.ruleCooldownHours"]), (4, 8.5))

    async def test_validate_and_reject_unowned_binding(self) -> None:
        for key, invalid in (("dailyLossLimit", 101), ("maxLeverage", float("inf")), ("cooldownCount", 0.5)):
            with self.assertRaises(ValidationError):
                RiskRulesBulkUpdateForm(**(VALUES | {key: invalid}))
        form = RiskRuleCreateForm(scope="bot", ruleType="cooldown", label="限制", botId=44)
        await CreateRiskRuleViewModel(self.request, self.db, form, self.checker).before()
        self.db.commit.assert_not_awaited()

    async def test_resolution_owner_verification_and_repeat(self) -> None:
        event = RiskEvent(user_id=2, level="danger", action_taken="已暂停")
        self.session.add(event)
        self.session.commit()
        form = RiskEventResolveForm(actionTaken="已复核", totpCode="123456")
        resolve = ResolveRiskEventViewModel(self.request, self.db, event.id, form, self.checker)
        await resolve.before()
        self.checker.user_id = 2
        await resolve.before()
        self.db.commit.assert_not_awaited()
        self.assertFalse(event.resolved)
        state = {"totpEnabled": True}
        with (
            patch("view_models.risk._load_two_factor", return_value=state),
            patch("view_models.risk.decrypt_text", return_value="example"),
            patch("view_models.risk.consume_code", side_effect=[False, True]) as verify,
        ):
            await resolve.before()
            self.assertFalse(event.resolved)
            await resolve.before()
            await resolve.before()
            self.assertTrue(resolve.data.resolved)
            self.assertEqual(resolve.data.actionTaken, "已暂停 / 已复核")
            self.assertEqual(verify.await_count, 2)
            self.db.commit.assert_awaited_once()

    async def test_rejected_toggle_is_not_written(self) -> None:
        toggle = UpdateRiskRuleViewModel(self.request, self.db, -6, RiskRuleUpdateForm(enabled=False), self.checker)
        with patch("view_models.risk._load_two_factor", return_value={"totpEnabled": True}):
            await toggle.before()
        self.db.commit.assert_not_awaited()
        self.assertFalse(self.session.new)
