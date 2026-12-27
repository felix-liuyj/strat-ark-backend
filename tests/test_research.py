"""AI 报告只接受当前周期行情和完整的网关结果。"""

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.ext.asyncio import AsyncSession

from libs.integrations import market_data
from libs.integrations import trading_agents as ai
from models.backtests import BacktestTask
from view_models.ai import _build_report, save_backtest_review


def opinions() -> list[dict[str, str]]:
    return [{"role": role.value, "summary": "根据当前数据", "stance": "观察"} for role in ai.AgentRoleEnum]


def candles() -> list[market_data.Candle]:
    return [market_data.Candle(i * 14400, 5, 9, 2, 6, 8) for i in range(24)]


class ResearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.gateway = ai.GatewayConfig("openai", "https://research.invalid/v1", "test", "test")
        self.llm = self.enterContext(patch.object(ai, "_llm_json", return_value={}))
        self.data = self.enterContext(patch.object(market_data, "build_candles", return_value=candles()))

    async def test_interval_and_model_risk(self) -> None:
        self.llm.return_value = {
            "agents": opinions(),
            "summary": "研报",
            "signal": "watch",
            "confidence": 0.87,
            "bullScore": 40,
            "bearScore": 60,
            "riskLevel": "high",
            "marketState": "range",
        }
        result = await ai.run_market_analysis("btc/usdt", "4h", gateway=self.gateway)
        self.data.assert_awaited_once_with("BTC/USDT", count=24, interval="4h")
        self.assertEqual(result.risk_level, "high")
        self.assertEqual(result.confidence, 0.87)
        self.assertEqual(len(result.agents), 8)
        self.assertIn("OHLCV", self.llm.call_args.args[0])
        self.assertEqual(
            ai._endpoint("https://research.invalid/v1", "messages"), "https://research.invalid/v1/messages"
        )

    async def test_incomplete_history_does_not_invoke_gateway(self) -> None:
        for history in ([], candles()[:-1], list(reversed(candles()))):
            self.data.return_value = history
            with self.assertRaises(ai.GatewayUnavailableError):
                await ai.run_market_analysis("BTC/USDT", "4h", gateway=self.gateway)
        self.llm.assert_not_awaited()

    async def test_no_generated_decisions(self) -> None:
        with self.assertRaises(ai.GatewayUnavailableError):
            await ai.run_market_analysis("BTC/USDT", "4h", gateway=self.gateway)
        with self.assertRaises(ai.GatewayUnavailableError):
            await ai.review_backtest("test", "BTC/USDT", 30, -1, 4, gateway=self.gateway)
        with self.assertRaises(ai.GatewayUnavailableError):
            await ai.review_signal("BTC/USDT", "long", 0.95, "low", gateway=self.gateway)

    async def test_duplicates_empty_text_and_invalid_numbers(self) -> None:
        good = {
            "recommendation": "review",
            "confidence": 0.5,
            "summary": "研报",
            "riskLevel": "low",
            "agents": opinions(),
        }
        for bad in ({"summary": " "}, {"confidence": 3}, {"confidence": float("nan")}, {"agents": [opinions()[0]] * 8}):
            self.llm.return_value = good | bad
            with self.assertRaises(ai.GatewayUnavailableError):
                await ai.review_signal("BTC/USDT", "long", 0.85, "low", gateway=self.gateway)

    async def test_review_written_to_both_views(self) -> None:
        self.llm.return_value = {
            "verdict": "回测结论" * 20,
            "strength": "优势",
            "weakness": "不足",
            "suggestion": "改进",
            "summary": "摘要",
            "agents": opinions(),
        }
        review = await ai.review_backtest("test", "BTC/USDT", 3, -1, 1, gateway=self.gateway)
        db = MagicMock(spec=AsyncSession)
        db.commit = AsyncMock()
        task = BacktestTask(id=8, user_id=2, symbol="BTC/USDT", timeframe="4h")
        report = await save_backtest_review(db, task, review)
        db.commit.assert_awaited_once()
        self.assertEqual(report.user_id, task.user_id)
        self.assertEqual(report.backtest_task_id, task.id)
        self.assertEqual(task.ai_review["agents"], report.agents)
        self.assertIsNone(report.signal)
        report.id, report.confidence, report.created_at = 10, 0, datetime.now(UTC)
        self.assertEqual(_build_report(report).signal, review.verdict)
