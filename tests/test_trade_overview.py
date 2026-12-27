"""实例交易分页、归属与撤单回执回归。"""

import csv
import io
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from forms.trade import CancelOrderForm
from libs.auth.permissions import PermissionChecker
from libs.handler.exceptions import AppServiceException
from libs.integrations import freqtrade as ft
from models.bot import Bot, BotRunModeEnum
from view_models.trades import (
    CancelOrderViewModel,
    ExportTradesViewModel,
    _gather,
    _order_ref,
    _stats,
)

CLOSED = {
    "trade_id": 1,
    "pair": "DOT/USDT",
    "is_short": False,
    "is_open": False,
    "open_timestamp": 1700000000000,
    "close_timestamp": 1700003000000,
    "open_rate": 5,
    "close_rate": 6,
    "amount": 0.001,
    "close_profit_abs": 0.001,
    "close_profit": 0.2,
}
ORDER = {
    "order_id": "aa",
    "pair": "DOT/USDT",
    "is_open": True,
    "status": "open",
    "ft_order_side": "buy",
    "order_type": "limit",
    "safe_price": 4.5,
    "amount": 1,
    "filled": 0,
}
STATUS = {
    "trade_id": 9,
    "pair": "DOT/USDT",
    "is_short": False,
    "is_open": True,
    "has_open_orders": True,
    "amount": 1.0,
    "orders": [ORDER],
}


class TradeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.creds = MagicMock(spec=ft.InstanceCredentials)
        self.bot = Bot(id=8, name="=1+1", run_mode=BotRunModeEnum.DRY_RUN, user_id=1)
        self.get = self.enterContext(patch.object(ft, "_instance_get", new_callable=AsyncMock))
        self.request = self.enterContext(patch.object(ft, "_instance_request", new_callable=AsyncMock))

    async def test_complete_csv_and_no_artificial_wins(self) -> None:
        rows = [CLOSED | {"trade_id": i + 1} for i in range(501)]
        rows[-1]["close_profit_abs"] = 0
        self.get.side_effect = [
            {"trades": rows[:500], "total_trades": 501, "offset": 0, "trades_count": 500},
            {"trades": rows[500:], "total_trades": 501, "offset": 500, "trades_count": 1},
        ]
        trades = await ft.fetch_trades(self.creds)
        stats = _stats(trades)
        self.assertEqual((stats.totalTrades, stats.winCount, stats.netPnl), (501, 500, 0.5))
        self.assertIsNone(stats.profitFactor)
        data = ExportTradesViewModel._build_csv([(self.bot, row) for row in trades])
        records = list(csv.reader(io.StringIO(data)))
        self.assertEqual(len(records), 502)
        self.assertEqual(records[1][1], "dry_run")
        self.assertEqual(records[1][4], "'=1+1")

    async def test_duplicate_or_partial_pages_fail(self) -> None:
        page = {"trades": [CLOSED], "offset": 0, "total_trades": 2, "trades_count": 1}
        for next_page in [page | {"offset": 1}, page | {"offset": 1, "trades": [], "trades_count": 0}]:
            self.get.side_effect = [page, next_page]
            with self.assertRaises(ft.FreqtradeUnavailableError):
                await ft.fetch_trades(self.creds)
        self.get.side_effect = [{"dry_run": True}, {"dry_run": False}]
        with self.assertRaises(AppServiceException):
            await _gather([(self.bot, self.creds)] * 2, AsyncMock(return_value=[]))

    async def test_pending_entry_is_not_a_position(self) -> None:
        self.get.return_value = [STATUS]
        positions, orders = await ft.fetch_status(self.creds)
        self.assertFalse(positions)
        self.assertTrue(orders[0].cancelable)
        self.assertNotEqual(_order_ref(self.bot, orders[0]), _order_ref(Bot(id=8, run_mode="live"), orders[0]))
        for items in [[ORDER, ORDER | {"order_id": "bb"}], [ORDER | {"ft_order_side": "stoploss"}]]:
            self.get.return_value = [STATUS | {"orders": items}]
            _, orders = await ft.fetch_status(self.creds)
            self.assertFalse(await ft.cancel_trade_orders(self.creds, orders[0]))
        self.request.assert_not_awaited()

    async def test_cancel_reads_exact_order_after_timeout(self) -> None:
        self.get.return_value = [STATUS]
        _, orders = await ft.fetch_status(self.creds)
        self.request.side_effect = ft.FreqtradeUnavailableError("timeout")
        for status, confirmed in [("closed", False), ("canceled", True)]:
            result = ORDER | {"is_open": False, "status": status}
            self.get.return_value = STATUS | {"orders": [result]}
            self.assertEqual(await ft.cancel_trade_orders(self.creds, orders[0]), confirmed)
            self.request.assert_awaited_once_with(self.creds, "DELETE", "/api/v1/trades/9/open-order")
            self.request.reset_mock()

    async def test_unowned_changed_and_unverified_orders_never_send(self) -> None:
        checker = MagicMock(spec=PermissionChecker)
        checker.user_id = 1
        db = MagicMock(spec=AsyncSession)
        self.get.return_value = [STATUS]
        _, orders = await ft.fetch_status(self.creds)
        ref = _order_ref(self.bot, orders[0])
        form = CancelOrderForm(confirmed=True)
        vm = CancelOrderViewModel(MagicMock(spec=Request), db, checker, ref, form)
        db.scalar.return_value = None
        await vm.before()
        db.scalar.return_value = self.bot
        self.get.side_effect = [{"dry_run": True}, [STATUS | {"orders": [ORDER | {"filled": 0.5}]}]]
        with patch("view_models.trades._instance_credentials", return_value=self.creds):
            await vm.before()
            self.bot.run_mode = BotRunModeEnum.LIVE
            await vm.before()
        self.request.assert_not_awaited()
