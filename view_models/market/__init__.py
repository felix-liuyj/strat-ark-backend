"""行情视图模型。

行情数据来自 libs/integrations/market_data（Binance 公共 REST 真实取数，外呼失败
返回空结果或不可用状态）；只读端点不强制登录，自选交易对读写数据库且需登录。
"""

import asyncio
import re

from fastapi import Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from forms.market import WatchlistAddForm
from libs.auth.permissions import PermissionChecker
from libs.integrations import market_data
from libs.integrations.market_data import MarketTicker
from models.market import MarketWatchlistItem
from models.user import User
from responses.market import (
    CandleResponseData,
    HeatmapCellResponseData,
    MarketDetailResponseData,
    MarketOverviewResponseData,
    MarketTickerResponseData,
    OrderBookLevelResponseData,
    OrderBookResponseData,
    TopMoversResponseData,
    TradeTickResponseData,
    WatchlistSymbolData,
)
from view_models.common.base import BaseViewModel

__all__ = (
    "AddWatchlistViewModel",
    "GetMarketDetailViewModel",
    "ListHeatmapViewModel",
    "ListTickersViewModel",
    "ListWatchlistViewModel",
    "MarketOverviewViewModel",
    "RemoveWatchlistViewModel",
    "TopMoversViewModel",
    "WatchlistSymbolsViewModel",
)


def _ticker_to_response(ticker: MarketTicker) -> MarketTickerResponseData:
    return MarketTickerResponseData(
        symbol=ticker.symbol,
        base=ticker.base,
        quote=ticker.quote,
        price=ticker.price,
        high24h=ticker.high_24h,
        low24h=ticker.low_24h,
        changePct=ticker.change_pct,
        volume=ticker.volume,
        signal=ticker.signal,
        signalTone=ticker.signal_tone,
        marketType=ticker.market_type,
        spark=ticker.spark,
    )


class MarketOverviewViewModel(BaseViewModel):
    """市场总览 KPI（总市值 / 成交额 / 占比 / 情绪）。只读，不强制登录。"""

    def __init__(self, request: Request) -> None:
        super().__init__(request=request)

    async def before(self) -> None:
        await super().before()
        overview = await market_data.get_market_overview()
        data = MarketOverviewResponseData(
            totalMarketCap=overview.total_market_cap,
            totalMarketCapChangePct=overview.total_market_cap_change_pct,
            volume24h=overview.volume_24h,
            volume24hChangePct=overview.volume_24h_change_pct,
            btcDominance=overview.btc_dominance,
            btcDominanceChangePct=overview.btc_dominance_change_pct,
            fearGreed=overview.fear_greed,
            fearGreedLabel=overview.fear_greed_label,
        )
        self.operating_successfully(data)


class ListTickersViewModel(BaseViewModel):
    """行情列表（自选行情底表，可按现货 / 合约过滤）。只读，不强制登录。"""

    def __init__(self, request: Request, market_type: str | None) -> None:
        super().__init__(request=request)
        self.market_type = market_type

    async def before(self) -> None:
        await super().before()
        markets = ["spot", "futures"] if self.market_type == "all" else [self.market_type or "spot"]
        if not set(markets) <= {"spot", "futures"}:
            self.illegal_parameters("请选择现货或合约")
            return
        groups = await asyncio.gather(*(market_data.list_tickers(True, market) for market in markets))
        if not all(groups):
            self.operating_failed("行情暂不可用，请稍后刷新")
            return
        self.operating_successfully([_ticker_to_response(t) for group in groups for t in group])


class TopMoversViewModel(BaseViewModel):
    """涨跌榜（涨幅榜 + 跌幅榜）。只读，不强制登录。"""

    def __init__(self, request: Request, limit: int) -> None:
        super().__init__(request=request)
        self.limit = max(1, min(limit, 10))

    async def before(self) -> None:
        await super().before()
        gainers, losers = await market_data.get_top_movers(self.limit)
        data = TopMoversResponseData(
            gainers=[_ticker_to_response(t) for t in gainers],
            losers=[_ticker_to_response(t) for t in losers],
        )
        self.operating_successfully(data)


class ListHeatmapViewModel(BaseViewModel):
    """市场热力图（币种 + 24h 涨跌幅）。只读，不强制登录。"""

    def __init__(self, request: Request) -> None:
        super().__init__(request=request)

    async def before(self) -> None:
        await super().before()
        # 热力图为「币种 -> 涨跌幅」的轻量映射，直接返回字典列表。
        data = [HeatmapCellResponseData(symbol=sym, changePct=pct) for sym, pct in await market_data.get_heatmap()]
        self.operating_successfully(data)


class GetMarketDetailViewModel(BaseViewModel):
    """单币种详情（行情 + K 线 + 订单簿 + 成交流）。只读，不强制登录。"""

    def __init__(self, request: Request, symbol: str, timeframe: str = "1h", market_type: str = "spot") -> None:
        super().__init__(request=request)
        self.symbol = symbol
        self.timeframe = timeframe
        self.market_type = market_type

    async def before(self) -> None:
        await super().before()
        if self.timeframe not in market_data.VALID_CANDLE_INTERVALS:
            self.illegal_parameters("K 线周期不支持")
            return
        ticker, candles, order_book, tape = await asyncio.gather(
            market_data.get_ticker(self.symbol, market_type=self.market_type),
            market_data.build_candles(self.symbol, interval=self.timeframe, market_type=self.market_type),
            market_data.get_order_book(self.symbol, market_type=self.market_type),
            market_data.get_trade_tape(self.symbol, market_type=self.market_type),
        )
        if ticker is None:
            self.operating_failed("暂时无法获取该交易对行情，请核对市场和交易对后重试")
            return
        data = MarketDetailResponseData(
            ticker=_ticker_to_response(ticker),
            candles=[
                CandleResponseData(ts=c.ts, open=c.open, high=c.high, low=c.low, close=c.close, volume=c.volume)
                for c in candles
            ],
            orderBook=OrderBookResponseData(
                asks=[
                    OrderBookLevelResponseData(price=a.price, amount=a.amount, total=a.total) for a in order_book.asks
                ],
                bids=[
                    OrderBookLevelResponseData(price=b.price, amount=b.amount, total=b.total) for b in order_book.bids
                ],
                midPrice=order_book.mid_price,
                bidRatio=order_book.bid_ratio,
            ),
            tape=[TradeTickResponseData(price=t.price, amount=t.amount, ts=t.ts, isBuy=t.is_buy) for t in tape],
        )
        self.operating_successfully(data)


def _watch_key(symbol: str, market_type: str) -> str:
    # 旧表唯一键为 (user_id, symbol)，U 本位合约使用带结算币的标准符号。
    return f"{symbol}:USDT" if market_type == "futures" else symbol


def _watch_symbol(item: MarketWatchlistItem) -> str:
    return item.symbol.removesuffix(":USDT") if item.market_type == "futures" else item.symbol


class _WatchlistViewModel(BaseViewModel):
    """用户自选行情（DB 自选 + service 实时行情）。需登录。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker


class ListWatchlistViewModel(_WatchlistViewModel):
    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        items = (
            await self.db.scalars(
                select(MarketWatchlistItem)
                .where(MarketWatchlistItem.user_id == int(self.checker.user_id))
                .order_by(MarketWatchlistItem.id.asc())
            )
        ).all()
        limit = asyncio.Semaphore(4)

        async def fetch(item: MarketWatchlistItem) -> MarketTicker | None:
            async with limit:
                return await market_data.get_ticker(_watch_symbol(item), with_spark=True, market_type=item.market_type)

        rows = await asyncio.gather(*(fetch(item) for item in items))
        self.operating_successfully([_ticker_to_response(ticker) for ticker in rows if ticker is not None])


class WatchlistSymbolsViewModel(_WatchlistViewModel):
    """读取当前用户保存的交易对，不依赖外部行情接口。"""

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        rows = await self.db.scalars(
            select(MarketWatchlistItem)
            .where(MarketWatchlistItem.user_id == int(self.checker.user_id))
            .order_by(MarketWatchlistItem.id)
        )
        self.operating_successfully(
            [WatchlistSymbolData(symbol=_watch_symbol(item), marketType=item.market_type) for item in rows]
        )


class AddWatchlistViewModel(BaseViewModel):
    """新增自选交易对（已存在则视为无变更）。需登录。"""

    def __init__(self, request: Request, db: AsyncSession, form: WatchlistAddForm, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.form = form
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        symbol = self.form.symbol.strip().upper()
        market = self.form.marketType
        if not re.fullmatch(r"[A-Z0-9]{1,24}/[A-Z0-9]{1,7}", symbol) or (
            market == "futures" and not symbol.endswith("/USDT")
        ):
            self.illegal_parameters("请核对市场和交易对")
            return
        if await market_data.get_ticker(symbol, market_type=market) is None:
            self.operating_failed("无法确认当前市场的交易对，请稍后重试")
            return
        user_id = int(self.checker.user_id)
        await self.db.get(User, user_id, with_for_update=True)
        key = _watch_key(symbol, market)
        existing = await self.db.scalar(
            select(MarketWatchlistItem).where(
                MarketWatchlistItem.user_id == user_id,
                MarketWatchlistItem.symbol.in_((symbol, key)),
                MarketWatchlistItem.market_type == market,
            )
        )
        if existing is not None:
            self.nothing_changed()
            return
        if market == "spot":
            legacy = await self.db.scalar(
                select(MarketWatchlistItem).where(
                    MarketWatchlistItem.user_id == user_id,
                    MarketWatchlistItem.symbol == symbol,
                    MarketWatchlistItem.market_type == "futures",
                )
            )
            if legacy:
                legacy.symbol = _watch_key(symbol, "futures")
                await self.db.flush()
        item = MarketWatchlistItem(user_id=user_id, symbol=key, market_type=market)
        self.db.add(item)
        await self.db.commit()
        self.operating_successfully()


class RemoveWatchlistViewModel(BaseViewModel):
    """移除自选交易对。需登录。"""

    def __init__(
        self, request: Request, db: AsyncSession, symbol: str, checker: PermissionChecker, market_type: str = "spot"
    ) -> None:
        super().__init__(request=request)
        self.db = db
        self.symbol = symbol
        self.market_type = market_type
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        normalized = self.symbol.strip().upper()
        user_id = int(self.checker.user_id)
        await self.db.get(User, user_id, with_for_update=True)
        await self.db.execute(
            delete(MarketWatchlistItem).where(
                MarketWatchlistItem.user_id == user_id,
                MarketWatchlistItem.market_type == self.market_type,
                MarketWatchlistItem.symbol.in_((normalized, _watch_key(normalized, self.market_type))),
            )
        )
        await self.db.commit()
        self.operating_successfully()
