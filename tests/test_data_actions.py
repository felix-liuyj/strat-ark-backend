"""使用进程内 SQL 验证配置删除范围与导出结果，不依赖共享服务。"""

import base64
import csv
import io
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from libs.ctrl.db.sqlalchemy import Base
from libs.equity_history import read_history, record_balance, reset_history
from libs.handler.exceptions import AppServiceException
from libs.usage import actual_usage, require_capacity
from models.ai import AgentReport
from models.backtests import BacktestTask
from models.bot import Bot
from models.exchange import ExchangeAccount
from models.risk import RiskRule
from models.strategy import Strategy, StrategyVersion
from models.subscription import Plan, UsageMetricEnum
from models.trade import Order, Trade
from models.user import User
from view_models.bots.cleanup import clear_configurations
from view_models.dashboard import _build_overview
from view_models.settings import _build_download_url, _export_rows


class DataActionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", execution_options={"schema_translate_map": {Base.metadata.schema: None}})
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            Base.metadata.create_all(conn)
        self.session = Session(engine)
        self.addCleanup(self.session.close)
        self.db = MagicMock(spec=AsyncSession)
        self.db.add = self.session.add
        for name in ("scalar", "scalars", "execute", "commit", "get", "flush"):
            setattr(self.db, name, AsyncMock(side_effect=getattr(self.session, name)))
        for i in (1, 2):
            self.session.add(User(id=i, email=f"{i}@example.invalid", hashed_password=""))
            self.session.flush()
            self.session.add(ExchangeAccount(id=i, user_id=i, provider="binance"))
            self.session.add(Strategy(id=i, user_id=i, strategy_type="trend"))
            self.session.flush()
            self.session.add(StrategyVersion(strategy_id=i))
            self.session.add(Bot(id=i, user_id=i, strategy_id=i, exchange_account_id=i))
            self.session.flush()
            self.session.add(Trade(id=i, user_id=i, bot_id=i, symbol="BTC/USDT", status="closed",
                                   bot_name="=SUM(1,2)", pnl=-5.0))
            self.session.add(Order(id=i, user_id=i, bot_id=i, symbol="BTC/USDT", status="filled"))
            self.session.add(BacktestTask(id=i, user_id=i, strategy_id=i, status="completed"))
        self.session.add(Strategy(id=3, is_builtin=True, strategy_type="trend"))
        self.session.commit()

    async def test_usage_limits_match_owned_rows_and_calendar_month(self) -> None:
        self.session.add(Plan(code="free", limit_bots=1, limit_strategies=-1, limit_ai_analysis=1, limit_backtests=0))
        self.session.add(AgentReport(user_id=1, created_at=datetime(2001, 1, 1)))
        self.session.add(AgentReport(user_id=2))
        self.session.flush()
        self.assertEqual(await actual_usage(self.db, 1, UsageMetricEnum.AI_ANALYSIS), 0)
        await require_capacity(self.db, 1, UsageMetricEnum.AI_ANALYSIS)
        await require_capacity(self.db, 1, UsageMetricEnum.STRATEGIES)
        self.session.add(AgentReport(user_id=1))
        self.session.flush()
        for metric in [UsageMetricEnum.BOTS, UsageMetricEnum.BACKTESTS, UsageMetricEnum.AI_ANALYSIS]:
            with self.subTest(metric=metric), self.assertRaisesRegex(AppServiceException, "额度"):
                await require_capacity(self.db, 1, metric)
        self.db.get_bind.return_value.dialect.name = "postgresql"
        with (
            patch.object(self.db, "scalar", return_value=False),
            self.assertRaisesRegex(AppServiceException, "正在进行"),
        ):
            await require_capacity(self.db, 1, UsageMetricEnum.AI_ANALYSIS)

    async def test_balance_history_requires_all_accounts_and_separates_users(self) -> None:
        now = datetime.now(UTC)
        first = self.session.get(ExchangeAccount, 1)
        first.balance_usdt = 10
        first.last_synced_at = now.isoformat()
        self.session.add(ExchangeAccount(id=3, user_id=1, provider="bybit", balance_usdt=800,
                                         last_synced_at="2026-12-12 12:00"))
        await record_balance(self.db, 1, now)
        self.assertEqual(await read_history(self.db, 1), (None, []))
        second = self.session.get(ExchangeAccount, 3)
        second.balance_usdt = 2
        second.last_synced_at = now.isoformat()
        await record_balance(self.db, 1, now - timedelta(hours=2))
        self.session.commit()
        first.balance_usdt = 0
        await record_balance(self.db, 1, now)
        self.session.commit()
        result = await _build_overview(self.db, 1)
        self.assertEqual(result.metrics[0].sparkline, [12, 2])
        self.assertEqual(result.topbar.mode, "idle")
        self.assertEqual(result.topbar.todayPnlLabel, "—")
        self.assertEqual(await read_history(self.db, 2), (None, []))
        await reset_history(self.db, 1)
        self.session.commit()
        self.assertEqual(await read_history(self.db, 1), (2, []))

    async def test_unavailable_instance_is_not_zero_pnl(self) -> None:
        self.session.get(Bot, 1).status = "unknown"
        self.session.add(AgentReport(user_id=1, report_type="signal_review", summary="信号复核"))
        self.session.add(RiskRule(user_id=1, rule_type="cooldown", scope="strategy", label="risk.ruleCooldownHours"))
        self.session.add(RiskRule(user_id=1, rule_type="daily_loss_limit", scope="account",
                                  label="risk.ruleDailyLoss", enabled=False))
        self.session.flush()
        overview = await _build_overview(self.db, 1)
        self.assertTrue(overview.tradingUnavailable)
        self.assertEqual(overview.topbar.todayPnlLabel, "—")
        self.assertEqual(overview.aiSummary.summary, "")
        self.assertIsNone(overview.bots[0].positionsCount)
        self.assertEqual([r.key for r in overview.risk.limits], ["maxDrawdown", "singleExposure", "losingStreak"])

    async def test_mixed_mode_never_adds_simulated_profit_to_live(self) -> None:
        now = datetime.now(UTC)
        live = self.session.get(Bot, 1)
        live.run_mode, live.status = "live", "running"
        dry = Bot(id=3, user_id=1, strategy_id=1, exchange_account_id=1, run_mode="dry_run", status="running")
        self.session.add(dry)
        self.session.flush()
        pos = SimpleNamespace(pair="ETH/USDT", side="short", open_price=10, current_price=12, amount=1,
                              value_usdt=12, unrealized_pnl_amount=-2, unrealized_pnl_pct=-20)
        results = [
            (live, ([pos] * 11, [], [SimpleNamespace(pnl_amount=-9, closed_at=now),
                                     SimpleNamespace(pnl_amount=1, closed_at=now - timedelta(days=2))])),
            (dry, ([], [], [SimpleNamespace(pnl_amount=100, closed_at=now)])),
        ]
        with patch("view_models.dashboard._running_instances", return_value=[]), patch(
            "view_models.dashboard._gather", return_value=results,
        ):
            overview = await _build_overview(self.db, 1)
        self.assertEqual(overview.topbar.mode, "mixed")
        self.assertEqual(overview.metrics[1].value, -9)
        self.assertEqual(overview.metrics[1].tone, "negative")
        self.assertEqual(overview.metrics[3].value, 50)
        self.assertEqual(len(overview.positions), 11)
        self.assertEqual(overview.bots[0].positionsCount, 11)

    async def test_clear_preserves_history_builtin_and_other_accounts(self) -> None:
        self.assertEqual(await clear_configurations(self.db, 1), 2)
        self.assertEqual(await clear_configurations(self.db, 1), 0)
        self.assertEqual(list(self.session.scalars(select(Bot.id))), [2])
        self.assertEqual(set(self.session.scalars(select(Strategy.id))), {2, 3})
        self.assertEqual(list(self.session.scalars(select(StrategyVersion.strategy_id))), [2])
        for table in (Order, Trade):
            self.assertIsNone(self.session.get(table, 1).bot_id)
            self.assertEqual(self.session.get(table, 2).bot_id, 2)
        self.assertIsNone(self.session.get(BacktestTask, 1).strategy_id)
        self.assertEqual(self.session.get(BacktestTask, 2).strategy_id, 2)

    async def test_clear_refuses_unsettled_or_managed_resources(self) -> None:
        for table, field, value in (
            (Bot, "status", "running"), (Bot, "container_ref", "example"),
            (Trade, "status", "open"), (Order, "status", "partial"), (BacktestTask, "status", "running"),
        ):
            with self.subTest(field=field, value=value):
                setattr(self.session.get(table, 1), field, value)
                with self.assertRaises(AppServiceException):
                    await clear_configurations(self.db, 1)
                self.session.rollback()
        self.session.add(RiskRule(user_id=1, bot_id=1, scope="bot", rule_type="limit"))
        with self.assertRaises(AppServiceException):
            await clear_configurations(self.db, 1)
        self.db.execute.assert_not_awaited()
        self.db.commit.assert_not_awaited()

    async def test_csv_roundtrip(self) -> None:
        rows = await _export_rows(self.db, 1, "all")
        url = _build_download_url(rows, "csv", "all")
        text = base64.b64decode(url.partition(",")[2]).decode()
        trade, backtest = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual(trade["botName"], "'=SUM(1,2)")
        self.assertEqual(float(trade["pnl"]), -5)
        self.assertEqual(backtest["type"], "backtest")
