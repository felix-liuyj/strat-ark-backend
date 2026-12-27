"""自选交易对作用域和行情源回归。"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Request
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from forms.market import WatchlistAddForm
from libs.auth.permissions import PermissionChecker
from libs.ctrl.db.sqlalchemy import Base
from libs.integrations import market_data
from models.market import MarketWatchlistItem
from models.user import User
from view_models.market import AddWatchlistViewModel, RemoveWatchlistViewModel, WatchlistSymbolsViewModel

PAIR = "BTC/USDT"
ROW = {
    "symbol": "BTCUSDT",
    "lastPrice": "12",
    "highPrice": "15",
    "lowPrice": "9",
    "quoteVolume": "1213",
    "priceChangePercent": "2",
}


class MarketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://", execution_options={"schema_translate_map": {Base.metadata.schema: None}})
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        session = self.session = Session(engine, expire_on_commit=False)
        self.addCleanup(session.close)
        self.db = MagicMock(spec=AsyncSession)
        self.db.add = session.add
        for name in ("scalar", "scalars", "get", "flush", "execute", "commit"):
            setattr(self.db, name, AsyncMock(side_effect=getattr(session, name)))
        self.request = MagicMock(spec=Request)
        self.checker = MagicMock(spec=PermissionChecker)
        self.checker.user_id = 1
        session.add(User(id=1, email="one@example.invalid", hashed_password=""))
        session.commit()
        self.fetch = self.enterContext(patch.object(market_data, "_get_json", return_value=ROW))

    async def add(self, market: str) -> None:
        form = WatchlistAddForm(symbol=PAIR, marketType=market)
        await AddWatchlistViewModel(self.request, self.db, form, self.checker).before()

    async def test_independent_and_idempotent(self) -> None:
        self.session.add(MarketWatchlistItem(user_id=2, symbol=PAIR, market_type="spot"))
        self.session.commit()
        for market in ["spot", "futures", "spot", "futures"]:
            await self.add(market)
        self.fetch.reset_mock()
        vm = WatchlistSymbolsViewModel(self.request, self.db, self.checker)
        await vm.before()
        self.assertEqual([(row.symbol, row.marketType) for row in vm.data], [(PAIR, "spot"), (PAIR, "futures")])
        self.fetch.assert_not_awaited()
        for _ in range(2):
            await RemoveWatchlistViewModel(self.request, self.db, PAIR, self.checker, market_type="spot").before()
        rows = self.session.scalars(select(MarketWatchlistItem))
        self.assertEqual({(row.user_id, row.market_type) for row in rows}, {(1, "futures"), (2, "spot")})

    async def test_legacy_futures(self) -> None:
        self.session.add(MarketWatchlistItem(user_id=1, symbol=PAIR, market_type="futures"))
        self.session.commit()
        await self.add("spot")
        await self.add("futures")
        self.assertEqual(set(self.session.scalars(select(MarketWatchlistItem.symbol))), {PAIR, PAIR + ":USDT"})

    async def test_quote_sources(self) -> None:
        for market, path in (("spot", "/api/v3/"), ("futures", "/fapi/v1/")):
            ticker = await market_data.get_ticker(PAIR, market_type=market)
            self.assertEqual((ticker.high_24h, ticker.low_24h), (15, 9))
            self.assertEqual(ticker.market_type, market)
            self.assertTrue(self.fetch.call_args.args[0].endswith(path + "ticker/24hr"))
            await market_data.get_order_book(PAIR, market_type=market)
            self.assertEqual(self.fetch.call_args.args[1]["limit"], 10)
            await market_data.build_candles(PAIR, interval="4h", market_type=market)
            self.assertTrue(self.fetch.call_args.args[0].endswith(path + "klines"))
            self.assertEqual(self.fetch.call_args.args[1]["interval"], "4h")
