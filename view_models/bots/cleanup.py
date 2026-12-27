"""机器人配置移除。仅解除历史引用，保留交易记录与回测快照。"""

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from libs.handler.exceptions import AppServiceException
from models.backtests import BacktestStatusEnum, BacktestTask
from models.bot import Bot, BotStatusEnum
from models.risk import RiskEvent, RiskRule
from models.signals import Signal
from models.strategy import Strategy
from models.trade import Order, OrderStatusEnum, Position, Trade, TradeStatusEnum


async def check_dependencies(db: AsyncSession, user_id: int, bots: list[Bot], strategy_ids: list[int]) -> None:
    if any(bot.status != BotStatusEnum.STOPPED for bot in bots):
        raise AppServiceException("请先停止运行中的机器人")
    ids = [bot.id for bot in bots]
    if await db.scalar(select(RiskRule.id).where(
        RiskRule.user_id == user_id, or_(RiskRule.bot_id.in_(ids), RiskRule.strategy_id.in_(strategy_ids))
    ).limit(1)):
        raise AppServiceException("请先解除关联的风控规则")
    if strategy_ids and await db.scalar(select(BacktestTask.id).where(
        BacktestTask.user_id == user_id, BacktestTask.strategy_id.in_(strategy_ids),
        BacktestTask.status.not_in([BacktestStatusEnum.COMPLETED, BacktestStatusEnum.FAILED]),
    ).limit(1)):
        raise AppServiceException("请等待关联回测结束后重试")
    if ids:
        await _check_exposure(db, user_id, ids)


async def _check_exposure(db: AsyncSession, user_id: int, ids: list[int]) -> None:
    queries = (
        select(Position.id).where(Position.user_id == user_id, Position.bot_id.in_(ids)),
        select(Trade.id).where(Trade.user_id == user_id, Trade.bot_id.in_(ids), Trade.status != TradeStatusEnum.CLOSED),
        select(Order.id).where(
            Order.user_id == user_id, Order.bot_id.in_(ids),
            Order.status.not_in([OrderStatusEnum.CANCELED, OrderStatusEnum.FILLED]),
        ),
    )
    for query in queries:
        if await db.scalar(query.limit(1).with_for_update()):
            raise AppServiceException("机器人仍有关联持仓或未完成订单，请处理后重试")


async def detach_history(db: AsyncSession, user_id: int, ids: list[int], strategy_ids: list[int]) -> None:
    if ids:
        for model in (Order, Trade, RiskEvent):
            await db.execute(update(model).where(model.user_id == user_id, model.bot_id.in_(ids)).values(bot_id=None))
    if strategy_ids:
        for model in (BacktestTask, Signal):
            await db.execute(update(model).where(
                model.user_id == user_id, model.strategy_id.in_(strategy_ids)
            ).values(strategy_id=None))


async def clear_configurations(db: AsyncSession, user_id: int) -> int:
    bots = list(await db.scalars(select(Bot).where(Bot.user_id == user_id).order_by(Bot.id).with_for_update()))
    if any(bot.container_ref for bot in bots):
        raise AppServiceException("请先在机器人详情中逐个停止并删除已创建实例的机器人")
    owned = select(Strategy.id).where(Strategy.user_id == user_id, Strategy.is_builtin.is_(False))
    strategy_ids = list(await db.scalars(owned.order_by(Strategy.id).with_for_update()))
    await check_dependencies(db, user_id, bots, strategy_ids)
    ids = [bot.id for bot in bots]
    await detach_history(db, user_id, ids, strategy_ids)
    if ids:
        await db.execute(delete(Bot).where(Bot.user_id == user_id, Bot.id.in_(ids)))
    if strategy_ids:
        # 策略版本由外键 ON DELETE CASCADE 同步清理。
        await db.execute(delete(Strategy).where(Strategy.user_id == user_id, Strategy.id.in_(strategy_ids)))
    await db.commit()
    return len(ids) + len(strategy_ids)
