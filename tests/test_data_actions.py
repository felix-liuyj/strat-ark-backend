"""使用进程内 SQL 验证配置删除范围与导出结果，不依赖共享服务。"""

import base64
import csv
import io
import unittest
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from libs.ctrl.db.sqlalchemy import Base
from libs.handler.exceptions import AppServiceException
from models.backtests import BacktestTask
from models.bot import Bot
from models.exchange import ExchangeAccount
from models.risk import RiskRule
from models.strategy import Strategy, StrategyVersion
from models.trade import Order, Trade
from models.user import User
from view_models.bots.cleanup import clear_configurations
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
        for name in ("scalar", "scalars", "execute", "commit"):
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
