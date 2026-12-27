"""机器人运行模式校验与不确定结果恢复，不调用交易所。"""

import secrets
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from forms.bot import BotActionForm
from libs.auth.permissions import PermissionChecker
from libs.integrations.freqtrade import (
    FreqtradeUnavailableError,
    InstanceCredentials,
    InstanceInfo,
    OrchestratorConfig,
    start_trading,
)
from libs.response import ResponseStatusCodeEnum
from models.bot import Bot, BotStatusEnum
from models.exchange import ExchangeAccount
from models.strategy import Strategy
from view_models.bots import (
    EnableBotLiveViewModel,
    RestartBotViewModel,
    StopBotViewModel,
    _build_instance_env,
)


class BotLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
        self.checker = PermissionChecker()
        self.checker.user_id = "1"
        self.checker.is_authenticated = True
        self.db = MagicMock(spec=AsyncSession)
        self.bot = Bot(
            id=7, user_id=1, name="example", strategy_id=1, exchange_account_id=1, status="running",
            container_ref="stratark-bot-7", run_mode="live", live_enabled=True, trade_mode="futures",
            stake_amount=10, stake_currency="USDT", pairs=["BTC/USDT"], max_open_trades=1, timeframe="15m",
        )
        self.account = ExchangeAccount(id=1, user_id=1, provider="binance", permission="read_trade")
        self.config = OrchestratorConfig("https://example.invalid", secrets.token_urlsafe(), "", 2)
        self.creds = InstanceCredentials("https://example.invalid", "example", secrets.token_urlsafe())

    async def test_mismatched_engine_mode_never_starts(self) -> None:
        state = {"dry_run": False, "strategy": "Trend", "state": "stopped"}
        with patch("libs.integrations.freqtrade._instance_request", return_value=state) as call:
            with self.assertRaises(FreqtradeUnavailableError):
                await start_trading(self.creds, dry_run=True, strategy="Trend")
            call.assert_awaited_once_with(self.creds, "GET", "/api/v1/show_config", None)

    async def test_timeout_after_acceptance_reads_back_without_repeating(self) -> None:
        state = {"dry_run": True, "strategy": "Trend", "state": "stopped"}
        results = [state, FreqtradeUnavailableError("断连"), state | {"state": "running"}]
        with patch("libs.integrations.freqtrade._instance_request", side_effect=results) as call:
            await start_trading(self.creds, dry_run=True, strategy="Trend")
            self.assertEqual([c.args[1] for c in call.await_args_list], ["GET", "POST", "GET"])

    async def test_stop_requires_remote_confirmation(self) -> None:
        running = InstanceInfo("stratark-bot-7", "running", "none")
        self.db.get.return_value = self.bot
        with (
            patch("view_models.bots._load_orchestrator", return_value=self.config),
            patch("view_models.bots.freqtrade_service.get_instance", return_value=running),
            patch("view_models.bots.freqtrade_service.stop_instance", AsyncMock()),
        ):
            vm = StopBotViewModel(self.request, self.db, self.checker, 7)
            await vm.before()
            self.assertEqual(vm.status_code, ResponseStatusCodeEnum.OPERATING_FAILED)
            self.assertEqual(self.bot.status, BotStatusEnum.UNKNOWN)

    async def test_restart_checks_live_confirmation_before_stopping(self) -> None:
        self.db.get.side_effect = [self.bot, Strategy(user_id=None, freqtrade_class="Trend"), self.account]
        with (
            patch("view_models.bots._load_orchestrator", return_value=self.config),
            patch("view_models.bots.freqtrade_service.stop_instance") as stop,
            patch("view_models.bots.freqtrade_service.create_instance") as start,
        ):
            vm = RestartBotViewModel(self.request, self.db, self.checker, 7)
            await vm.before()
            self.assertEqual(vm.status_code, ResponseStatusCodeEnum.ILLEGAL_PARAMETERS)
            stop.assert_not_awaited()
            start.assert_not_awaited()

    async def test_running_bot_cannot_change_mode(self) -> None:
        self.db.get.return_value = self.bot
        vm = EnableBotLiveViewModel(self.request, self.db, self.checker, 7, BotActionForm(enabled=False))
        await vm.before()
        self.assertTrue(self.bot.live_enabled)
        self.db.commit.assert_not_awaited()

    def test_simulation_uses_no_exchange_credentials(self) -> None:
        self.bot.run_mode = "dry_run"
        env = _build_instance_env(
            self.bot, self.account, exchange_key=secrets.token_urlsafe(), exchange_secret=secrets.token_urlsafe(),
            api_username="example", api_password=secrets.token_urlsafe(),
        )
        self.assertNotIn("FREQTRADE__EXCHANGE__KEY", env)
        self.assertNotIn("FREQTRADE__EXCHANGE__SECRET", env)
        self.assertEqual(env["FREQTRADE__DRY_RUN"], "true")
        self.assertEqual(env["FREQTRADE__EXCHANGE__PAIR_WHITELIST"], '["BTC/USDT:USDT"]')
