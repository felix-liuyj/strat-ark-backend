"""策略回测契约、结果对账、账户隔离和异常恢复。"""

import unittest
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from forms.backtests import BacktestCreateForm
from forms.strategy import StrategyUpdateForm
from libs.ctrl.db.sqlalchemy import Base
from libs.handler.exceptions import AppServiceException
from libs.integrations import backtest_engine as engine
from libs.integrations.strategy_templates import PARAMS, template_source
from models.backtests import BacktestTask
from models.strategy import Strategy
from models.subscription import Plan
from models.user import User
from view_models.backtests import _build_task_summary, _dates, execute_backtest
from view_models.strategies import _build_list_item, _curve, _latest

START = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp()) * 1000
DAY = 86400000
REPORT = {
    "strategy_name": "TrendEmaRsiV1",
    "timeframe": "1h",
    "starting_balance": 10000,
    "final_balance": 10050,
    "total_trades": 2,
    "profit_factor": 2,
    "sharpe": 1.1,
    "max_drawdown_account": 0.005,
    "cagr": 0.05,
    "backtest_start_ts": START,
    "backtest_end_ts": START + 2 * DAY - 3600000,
    "trades": [
        {"pair": "BTC/USDT", "profit_abs": 100, "close_timestamp": START + 3600000, "trade_duration": 60},
        {"pair": "BTC/USDT", "profit_abs": -50, "close_timestamp": START + DAY, "trade_duration": 120},
    ],
}


def form(**extra: object) -> BacktestCreateForm:
    return BacktestCreateForm.model_validate(
        {
            "strategyId": 7,
            "strategyName": "ignored",
            "symbol": "btc/usdt",
            "startDate": "2025-01-01",
            "endDate": "2025-01-02",
        }
        | extra
    )


def summarize(**extra: object) -> engine.BacktestRunResult:
    report = engine._Report.model_validate(REPORT | extra)
    return engine._summarize(report, "BTC/USDT", date(2025, 1, 1), date(2025, 1, 2))


class ReportTests(unittest.TestCase):
    def test_summary(self) -> None:
        result = summarize()
        self.assertEqual([p.value for p in result.equity_curve], [10000, 10100, 10050])
        self.assertEqual(result.win_rate, 50)
        self.assertEqual(result.avg_duration_hours, 1.5)
        self.assertEqual(result.total_return, 0.5)
        self.assertEqual(result.max_drawdown, -0.5)
        self.assertEqual(result.daily_returns[1].value, -0.495)

    def test_no_fills(self) -> None:
        result = summarize(trades=[], total_trades=0, final_balance=10000)
        self.assertEqual(result.trades, 0)
        self.assertEqual(result.pair_returns, [])
        self.assertEqual(result.win_rate, 0)

    def test_incomplete_or_inconsistent(self) -> None:
        for extra in (
            {"backtest_start_ts": START + 3600000},
            {"backtest_end_ts": START + DAY},
            {"final_balance": 9999},
            {"trades": [REPORT["trades"][0] | {"pair": "ETH/USDT"}]},
        ):
            with self.subTest(extra=extra), self.assertRaises(engine.BacktestDataUnavailableError):
                summarize(**extra)

    def test_input(self) -> None:
        for data in ({"initialBalance": 0}, {"feeRate": float("nan")}, {"slippageRate": -1}):
            with self.assertRaises(ValidationError):
                form(**data)
        with self.assertRaises(ValidationError):
            StrategyUpdateForm(params=[["key"]])
        for data in (
            {"feeRate": 0.7, "slippageRate": 0.3},
            {"endDate": "2020-01-01"},
            {"endDate": "invalid"},
            {"endDate": datetime.now(UTC).date().isoformat()},
        ):
            with self.assertRaises(AppServiceException):
                _dates(form(**data))

    def test_templates(self) -> None:
        for name in PARAMS:
            self.assertIn(f"class {name}(IStrategy)", template_source(name))
        self.assertEqual(template_source("Custom"), "")


class BacktestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        store = create_engine("sqlite://", execution_options={"schema_translate_map": {Base.metadata.schema: None}})
        self.addCleanup(store.dispose)
        Base.metadata.create_all(store)
        session = self.session = Session(store, expire_on_commit=False)
        self.addCleanup(session.close)
        self.db = MagicMock(spec=AsyncSession)
        self.db.add = session.add
        for name in ("scalar", "scalars", "get", "refresh", "commit"):
            setattr(self.db, name, AsyncMock(side_effect=getattr(session, name)))
        session.add(Plan(code="free", limit_backtests=10, limit_ai_analysis=20))
        session.add(User(id=1, email="one@example.invalid", hashed_password=""))
        session.add(
            Strategy(
                id=7,
                name="Test",
                strategy_type="trend",
                is_builtin=True,
                freqtrade_class="TrendEmaRsiV1",
                backtest_return="99%",
            )
        )
        session.add(Strategy(id=8, name="Private", strategy_type="trend", user_id=2))
        session.commit()
        self.enterContext(
            patch(
                "view_models.backtests.get_engine_connection_config",
                return_value={"orchestratorUrl": "https://engine.invalid", "orchestratorToken": "test"},
            )
        )
        self.post = self.enterContext(
            patch.object(
                httpx.AsyncClient,
                "post",
                return_value=httpx.Response(
                    200, json=REPORT, request=httpx.Request("POST", "https://engine.invalid/backtests")
                ),
            )
        )

    async def test_no_engine_call_when_monthly_quota_is_exhausted(self) -> None:
        self.session.scalar(select(Plan)).limit_backtests = 0
        self.session.commit()
        with self.assertRaisesRegex(AppServiceException, "额度"):
            await execute_backtest(self.db, 1, form())
        self.post.assert_not_awaited()

    async def test_persist_and_isolate(self) -> None:
        row = await execute_backtest(self.db, 1, form())
        self.assertEqual(row.status, "completed")
        payload = self.post.call_args.kwargs["json"]
        self.assertEqual(payload["start"], "2025-01-01")
        self.assertEqual(payload["strategy"], REPORT["strategy_name"])
        self.assertAlmostEqual(payload["cost"], 0.0009)
        self.session.expire_all()
        self.assertEqual(_build_task_summary(row).engine, "freqtrade")
        old = BacktestTask(user_id=1, strategy_id=7, status="completed", total_return=100)
        self.session.add(old)
        self.session.commit()
        self.assertEqual(_build_task_summary(old).engine, "baseline")
        latest = await _latest(self.db, 1, [7])
        self.assertEqual(latest[7].id, row.id)
        self.assertTrue(_curve(latest[7]).startswith("M0.00"))
        strategy = self.session.get(Strategy, 7)
        self.assertEqual(_build_list_item(strategy, row).backtestReturn, "+0.50%")
        self.assertEqual(_build_list_item(strategy).backtestReturn, "—")
        self.assertEqual(await _latest(self.db, 2, [7]), {})

    async def test_ownership(self) -> None:
        with self.assertRaises(AppServiceException):
            await execute_backtest(self.db, 1, form(strategyId=8))
        self.post.assert_not_awaited()

    async def test_duplicate_and_recovery(self) -> None:
        task = BacktestTask(
            user_id=1,
            strategy_id=7,
            symbol="BTC/USDT",
            timeframe="1h",
            status="running",
            start_date="2025-01-01",
            end_date="2025-01-02",
            fee_rate=0.0004,
            slippage_rate=0.0005,
        )
        self.session.add(task)
        self.session.commit()
        with self.assertRaises(AppServiceException):
            await execute_backtest(self.db, 1, form())
        self.post.assert_not_awaited()
        task.created_at -= timedelta(hours=1)
        self.session.commit()
        await execute_backtest(self.db, 1, form())
        self.assertEqual(task.status, "failed")

    async def test_invalid_report(self) -> None:
        self.post.return_value = httpx.Response(
            200, json={}, request=httpx.Request("POST", "https://engine.invalid/backtests")
        )
        with self.assertRaises(AppServiceException):
            await execute_backtest(self.db, 1, form())
        task = self.session.scalar(select(BacktestTask))
        self.assertEqual(task.status, "failed")
        self.assertIsNone(task.total_return)
