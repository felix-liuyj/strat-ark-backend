"""交易记录视图模型。

只汇总本人运行实例，单一模式的统计、持仓、挂单和成交使用同一次查询结果。
遇到缺失凭据或不完整历史时拒绝给出错误统计和导出。
"""

import asyncio
import csv
import hashlib
import io
from collections.abc import Awaitable, Callable

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forms.trade import CancelOrderForm
from libs.auth.permissions import PermissionChecker
from libs.crypto import decrypt_text
from libs.exchange_accounts import live_permissions_verified
from libs.handler.exceptions import AppServiceException
from libs.integrations import freqtrade as ft
from libs.logger import logger
from libs.totp import consume_code
from models.audit_log import ActorTypeEnum, AuditActionEnum, AuditCategoryEnum
from models.bot import Bot, BotRunModeEnum, BotStatusEnum
from models.exchange import ExchangeAccount, ExchangePermissionEnum, ExchangeStatusEnum
from models.trade import OrderStatusEnum, OrderTypeEnum, TradeSideEnum, TradeStatusEnum
from responses.trade import (
    OpenOrderResponseData,
    PositionResponseData,
    TradeExportResponseData,
    TradeOverviewResponseData,
    TradeResponseData,
    TradeStatsResponseData,
)
from view_models.common.base import BaseViewModel
from view_models.settings import _csv_value
from view_models.user_center import _load_two_factor

__all__ = (
    "CancelOrderViewModel",
    "ExportTradesViewModel",
    "ListOpenOrdersViewModel",
    "ListPositionsViewModel",
    "ListTradesViewModel",
    "TradeOverviewViewModel",
    "TradeStatsViewModel",
)

_FILTER_ALL = "all"
_FILTER_OPEN = "open"
_FILTER_CLOSED = "closed"
_FILTER_PROFIT = "profit"
_FILTER_LOSS = "loss"
_VALID_FILTERS = {_FILTER_ALL, _FILTER_OPEN, _FILTER_CLOSED, _FILTER_PROFIT, _FILTER_LOSS}


def _side_enum(side: str) -> TradeSideEnum:
    return TradeSideEnum.SHORT if side.lower() == "short" else TradeSideEnum.LONG


def _instance_credentials(bot: Bot) -> ft.InstanceCredentials | None:
    if not bot.api_url or not bot.api_username:
        return None
    password = decrypt_text(bot.api_password_cipher)
    if not password:
        return None
    return ft.InstanceCredentials(api_url=bot.api_url, username=bot.api_username, password=password)


_INCOMPLETE = "部分机器人状态无法确认，请检查运行状态后刷新。"


async def _running_instances(
    db: AsyncSession, user_id: int, mode: BotRunModeEnum | None = None
) -> list[tuple[Bot, ft.InstanceCredentials]]:
    query = select(Bot).where(Bot.user_id == user_id, Bot.status != BotStatusEnum.STOPPED)
    if mode:
        query = query.where(Bot.run_mode == mode)
    pairs: list[tuple[Bot, ft.InstanceCredentials]] = []
    for bot in (await db.scalars(query.order_by(Bot.id))).all():
        creds = _instance_credentials(bot)
        if creds is None or bot.status != BotStatusEnum.RUNNING:
            raise AppServiceException(_INCOMPLETE)
        pairs.append((bot, creds))
    return pairs


async def _gather[T](
    instances: list[tuple[Bot, ft.InstanceCredentials]],
    fetch: Callable[[ft.InstanceCredentials], Awaitable[T]],
) -> list[tuple[Bot, T]]:
    slots = asyncio.Semaphore(6)

    async def read(bot: Bot, creds: ft.InstanceCredentials) -> T:
        async with slots:
            await ft.check_mode(creds, bot.run_mode == BotRunModeEnum.DRY_RUN)
            return await fetch(creds)

    results = await asyncio.gather(*(read(bot, creds) for bot, creds in instances), return_exceptions=True)
    out: list[tuple[Bot, T]] = []
    for (bot, _), result in zip(instances, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            logger.warning("交易聚合未完成 bot=%s error=%s", bot.id, type(result).__name__)
            raise AppServiceException(_INCOMPLETE) from result
        out.append((bot, result))
    return out


async def _collect_closed_trades(
    db: AsyncSession,
    user_id: int,
    mode: BotRunModeEnum | None = None,
) -> list[tuple[Bot, ft.TradeRecord]]:
    collected = await _gather(await _running_instances(db, user_id, mode), ft.fetch_trades)
    rows = [(bot, trade) for bot, trades in collected for trade in trades]
    rows.sort(key=lambda pair: pair[1].opened_at, reverse=True)
    return rows


async def _collect_positions(db: AsyncSession, user_id: int) -> list[tuple[Bot, ft.PositionSnapshot]]:
    collected = await _gather(await _running_instances(db, user_id), ft.fetch_positions)
    return [(bot, pos) for bot, positions in collected for pos in positions]


def _order_ref(bot: Bot, order: ft.OpenOrder) -> str:
    # 引用绑定到本次实例和已展示挂单，身份与归属仍由实时查询判断。
    target = (
        bot.container_ref,
        bot.run_mode,
        order.trade_id,
        order.order_id,
        order.pair,
        order.amount,
        order.filled,
        order.side,
        order.price,
        order.created_at,
    )
    return f"{bot.id}-{hashlib.sha256(repr(target).encode()).hexdigest()}"


def _order_to_response(bot: Bot, order: ft.OpenOrder) -> OpenOrderResponseData:
    return OpenOrderResponseData(
        orderRef=_order_ref(bot, order),
        runMode=bot.run_mode,
        botName=bot.name,
        side=_side_enum(order.direction),
        symbol=order.pair,
        action=order.side,
        orderType=OrderTypeEnum(order.kind),
        cancelable=order.cancelable,
        status=OrderStatusEnum.PARTIAL if order.filled else OrderStatusEnum.PENDING,
        price=order.price,
        quantity=order.amount,
        filledPct=round(order.filled / order.amount * 100, 4),
        createdAt=order.created_at.isoformat() if order.created_at else "",
    )


def _closed_to_response(bot: Bot, trade: ft.TradeRecord) -> TradeResponseData:
    return TradeResponseData(
        tradeRef=f"{bot.id}-{bot.run_mode}-{trade.trade_id}",
        runMode=bot.run_mode,
        openedAt=trade.opened_at.isoformat(),
        symbol=trade.pair,
        side=_side_enum(trade.side),
        botName=bot.name,
        openPrice=trade.open_price,
        closePrice=trade.close_price,
        quantity=trade.amount,
        pnl=trade.pnl_amount,
        pnlPct=trade.pnl_pct,
        duration=trade.duration,
        status=TradeStatusEnum.CLOSED,
    )


def _position_to_trade_response(bot: Bot, pos: ft.PositionSnapshot) -> TradeResponseData:
    return TradeResponseData(
        tradeRef=f"{bot.id}-{bot.run_mode}-{pos.trade_id}",
        runMode=bot.run_mode,
        openedAt=pos.opened_at.isoformat(),
        symbol=pos.pair,
        side=_side_enum(pos.side),
        botName=bot.name,
        openPrice=pos.open_price,
        closePrice=None,
        quantity=pos.amount,
        pnl=pos.unrealized_pnl_amount,
        pnlPct=pos.unrealized_pnl_pct,
        duration="持仓中",
        status=TradeStatusEnum.OPEN,
    )


class _AuthedTradesViewModel(BaseViewModel):
    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker


class ListTradesViewModel(_AuthedTradesViewModel):
    """交易记录列表（已平仓成交 + 当前持仓行），支持交易对搜索 + 状态筛选 + Bot 多选。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        query: str,
        status_filter: str,
        bots: str | None,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.query = query.strip().lower()
        self.status_filter = status_filter if status_filter in _VALID_FILTERS else _FILTER_ALL
        self.bots = {b.strip() for b in bots.split(",") if b.strip()} if bots else None

    def _matches(self, item: TradeResponseData) -> bool:
        if self.query and self.query not in item.symbol.lower():
            return False
        if self.bots is not None and item.botName not in self.bots:
            return False
        if self.status_filter == _FILTER_OPEN:
            return item.status == TradeStatusEnum.OPEN
        if self.status_filter == _FILTER_CLOSED:
            return item.status == TradeStatusEnum.CLOSED
        if self.status_filter == _FILTER_PROFIT:
            return item.pnl > 0
        if self.status_filter == _FILTER_LOSS:
            return item.pnl < 0
        return True

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        user_id = int(self.checker.user_id)
        items = [_position_to_trade_response(b, p) for b, p in await _collect_positions(self.db, user_id)]
        items += [_closed_to_response(b, t) for b, t in await _collect_closed_trades(self.db, user_id)]
        self.operating_successfully([item for item in items if self._matches(item)])


class ListPositionsViewModel(_AuthedTradesViewModel):
    """当前持仓列表（开仓价 / 现价 / 数量 / 持仓价值 / 未实现盈亏）。"""

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        positions = await _collect_positions(self.db, int(self.checker.user_id))
        self.operating_successfully(
            [
                PositionResponseData(
                    positionRef=f"{bot.id}-{pos.trade_id}",
                    runMode=bot.run_mode,
                    symbol=pos.pair,
                    side=_side_enum(pos.side),
                    botName=bot.name,
                    openPrice=pos.open_price,
                    currentPrice=pos.current_price,
                    quantity=pos.amount,
                    positionValue=pos.value_usdt,
                    unrealizedPnl=pos.unrealized_pnl_amount,
                    unrealizedPnlPct=pos.unrealized_pnl_pct,
                )
                for bot, pos in positions
            ]
        )


class ListOpenOrdersViewModel(_AuthedTradesViewModel):
    """仅展示本人运行中实例的未完成订单。"""

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        instances = await _running_instances(self.db, int(self.checker.user_id))
        statuses = await _gather(instances, ft.fetch_status)
        self.operating_successfully([_order_to_response(bot, o) for bot, (_, orders) in statuses for o in orders])


class TradeStatsViewModel(_AuthedTradesViewModel):
    """交易统计 KPI：按本人全部运行实例的已平仓成交聚合。"""

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        rows = await _collect_closed_trades(self.db, int(self.checker.user_id))
        self.operating_successfully(_stats([trade for _, trade in rows]))


def _stats(trades: list[ft.TradeRecord]) -> TradeStatsResponseData:
    wins = [t.pnl_amount for t in trades if t.pnl_amount > 0]
    losses = [t.pnl_amount for t in trades if t.pnl_amount < 0]
    return TradeStatsResponseData(
        totalTrades=len(trades),
        winCount=len(wins),
        lossCount=len(losses),
        winRate=round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        profitFactor=round(sum(wins) / abs(sum(losses)), 2) if losses else None,
        netPnl=round(sum(t.pnl_amount for t in trades), 8),
        netPnlPct=None,
        window="运行实例成交",
    )


class _ModeViewModel(_AuthedTradesViewModel):
    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        run_mode: BotRunModeEnum | None = None,
    ) -> None:
        super().__init__(request, db, checker)
        self.run_mode = run_mode


async def _snapshot(
    creds: ft.InstanceCredentials,
) -> tuple[list[ft.PositionSnapshot], list[ft.OpenOrder], list[ft.TradeRecord]]:
    positions, orders = await ft.fetch_status(creds)
    trades = await ft.fetch_trades(creds)
    if {p.trade_id for p in [*positions, *orders]} & {t.trade_id for t in trades}:
        raise ft.FreqtradeUnavailableError("持仓已变化，请刷新重试")
    return positions, orders, trades


class TradeOverviewViewModel(_ModeViewModel):
    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        user_id = int(self.checker.user_id)
        instances = await _running_instances(self.db, user_id, self.run_mode)
        results = await _gather(instances, _snapshot)
        positions = [_position_to_trade_response(b, p) for b, (ps, _, _) in results for p in ps]
        orders = [_order_to_response(b, o) for b, (_, os, _) in results for o in os]
        closed = [(b, t) for b, (_, _, ts) in results for t in ts]
        closed.sort(key=lambda item: item[1].opened_at, reverse=True)
        state = await _load_two_factor(self.db, user_id) if self.run_mode == BotRunModeEnum.LIVE else {}
        self.operating_successfully(
            TradeOverviewResponseData(
                trades=[*positions, *(_closed_to_response(b, t) for b, t in closed)],
                orders=orders,
                stats=_stats([t for _, t in closed]),
                requiresTotp=self.run_mode == BotRunModeEnum.LIVE and state.get("requireForLiveActions", True),
            )
        )


class ExportTradesViewModel(_ModeViewModel):
    """导出已平仓交易记录为 CSV 文本（前端负责触发下载）。"""

    @staticmethod
    def _build_csv(rows: list[tuple[Bot, ft.TradeRecord]]) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            ["timeUtc", "mode", "symbol", "side", "bot", "open", "close", "qty", "pnl", "pnlPct", "duration"]
        )
        for bot, t in rows:
            writer.writerow(
                [
                    t.opened_at.strftime("%Y-%m-%d %H:%M"),
                    bot.run_mode,
                    _csv_value(t.pair),
                    t.side,
                    _csv_value(bot.name),
                    t.open_price,
                    "" if t.close_price is None else t.close_price,
                    t.amount,
                    t.pnl_amount,
                    t.pnl_pct,
                    t.duration,
                ]
            )
        return buffer.getvalue()

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        rows = await _collect_closed_trades(self.db, int(self.checker.user_id), self.run_mode)
        self.operating_successfully(
            TradeExportResponseData(filename="stratark-trades.csv", contentType="text/csv", csv=self._build_csv(rows))
        )


class CancelOrderViewModel(_AuthedTradesViewModel):
    """撤单前重新验证归属、模式、唯一未完成订单和用户确认。"""

    audit_enabled = True
    audit_action = AuditActionEnum.CANCEL
    audit_resource = "order"

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        order_id: str,
        form: CancelOrderForm,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.order_id = order_id
        self.form = form

    async def _live_allowed(self, bot: Bot) -> bool:
        account = await self.db.get(ExchangeAccount, bot.exchange_account_id, with_for_update=True)
        if (
            not bot.live_enabled
            or not account
            or account.user_id != bot.user_id
            or account.status != ExchangeStatusEnum.CONNECTED
            or not account.withdraw_disabled
            or account.permission != ExchangePermissionEnum.READ_TRADE
            or not await live_permissions_verified(account, bot.trade_mode)
        ):
            self.forbidden("请核对交易账户权限，并在交易所确认挂单")
            return False
        state = await _load_two_factor(self.db, bot.user_id)
        if not state.get("requireForLiveActions", True):
            return True
        secret = decrypt_text(state.get("secretCipher")) if state.get("totpEnabled") else None
        if not secret or not await consume_code(bot.user_id, secret, self.form.totpCode or ""):
            self.forbidden("请核对两步验证设置及最新验证码")
            return False
        return True

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        prefix = self.order_id.partition("-")[0]
        if not self.form.confirmed or not prefix.isascii() or not prefix.isdigit() or len(prefix) > 10:
            self.illegal_parameters("请核对并确认撤单")
            return
        if self._audit_context:
            self._audit_context.actor_id = str(self.checker.user_id)
            self._audit_context.actor_type = ActorTypeEnum.USER
            self._audit_context.category = AuditCategoryEnum.EXCHANGE
        bot = await self.db.scalar(
            select(Bot)
            .where(
                Bot.id == int(prefix),
                Bot.user_id == int(self.checker.user_id),
                Bot.status == BotStatusEnum.RUNNING,
            )
            .with_for_update()
        )
        if not bot or not (creds := _instance_credentials(bot)):
            self.not_found("挂单不可用，请刷新核对")
            return
        if bot.run_mode == BotRunModeEnum.LIVE and not await self._live_allowed(bot):
            return
        try:
            await ft.check_mode(creds, bot.run_mode == BotRunModeEnum.DRY_RUN)
            _, orders = await ft.fetch_status(creds)
        except ft.FreqtradeUnavailableError:
            self.operating_failed("无法核实订单，未发送撤单请求")
            return
        order = next((o for o in orders if _order_ref(bot, o) == self.order_id and o.cancelable), None)
        if not order:
            self.operating_failed("挂单已变化或不支持单独撤销，请刷新核对")
            return
        self.set_audit_resource_id(self.order_id)
        self.set_audit_metadata("runMode", str(bot.run_mode))
        self.set_audit_metadata("reasonProvided", bool(self.form.reason))
        try:
            confirmed = await ft.cancel_trade_orders(creds, order)
        except ft.FreqtradeUnavailableError:
            confirmed = False
        if not confirmed:
            self.operating_failed("撤单结果未确认，请核对最新订单和成交记录，不要重复提交")
            return
        self.operating_successfully()
