"""Bot 实例守护后台任务：状态对账 + 日亏熔断。

lifespan 启动一个常驻协程，按固定间隔：
1. **状态对账**：对每个标记 RUNNING 的 bot 查询编排器实际容器状态，实例丢失 / 退出
   时把 Bot 纠偏为 STOPPED 并记 RiskEvent（前端风控页可见）。
2. **日亏熔断**：经实例 REST 读当日收益，跌破 ``daily_loss_limit`` 时强制停机
   （编排器 stop 后回读）+ RiskEvent（DANGER，action_taken 记录处置）。

编排器未配置时本轮静默跳过（平台尚未启用编排）；自持会话（new_async_session），
不复用请求级会话。
"""

import asyncio
import math
from contextlib import suppress
from datetime import UTC, datetime

from sqlalchemy import select

from libs.crypto import decrypt_text
from libs.ctrl.db.sqlalchemy import new_async_session
from libs.integrations import freqtrade as freqtrade_service
from libs.integrations.freqtrade import FreqtradeUnavailableError
from libs.logger import logger
from libs.notification_digest import run_digests
from libs.notification_events import _deliver
from models.bot import Bot, BotRunModeEnum, BotStatusEnum
from models.engine import EngineKindEnum, get_engine_connection_config
from models.risk import RiskEvent, RiskEventLevelEnum, RiskRuleScopeEnum, RiskRuleTypeEnum

__all__ = ("start_guardian", "stop_guardian")

_GUARD_INTERVAL_SECONDS = 60

_task: asyncio.Task | None = None


def _parse_pct(value: str) -> float | None:
    raw = (value or "").strip().rstrip("%").strip()
    if not raw:
        return None
    try:
        value_pct = float(raw)
        return value_pct if math.isfinite(value_pct) and 0 < value_pct <= 100 else None
    except ValueError:
        return None


def _instance_credentials(bot: Bot) -> freqtrade_service.InstanceCredentials | None:
    if not bot.api_url or not bot.api_username:
        return None
    password = decrypt_text(bot.api_password_cipher)
    if not password:
        return None
    return freqtrade_service.InstanceCredentials(
        api_url=bot.api_url, username=bot.api_username, password=password
    )


def _risk_event(
    bot: Bot, *, level: RiskEventLevelEnum, title: str, description: str, action: str | None
) -> RiskEvent:
    return RiskEvent(
        user_id=bot.user_id,
        level=level,
        scope=RiskRuleScopeEnum.BOT,
        rule_type=RiskRuleTypeEnum.DAILY_LOSS_LIMIT if action else None,
        title=title,
        description=description[:255],
        bot_id=bot.id,
        action_taken=action,
        occurred_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M"),
    )


async def _stop_confirmed(orchestrator: freqtrade_service.OrchestratorConfig, ref: str) -> bool:
    # 停机请求超时仍可能已执行，只回读，不重复发出请求。
    with suppress(FreqtradeUnavailableError):
        await freqtrade_service.stop_instance(orchestrator, ref)
    try:
        state = await freqtrade_service.get_instance(orchestrator, ref)
    except FreqtradeUnavailableError:
        return False
    return state is None or (state.ref == ref and state.status in {"created", "exited"})


async def _check_daily_loss(orchestrator: freqtrade_service.OrchestratorConfig, bot: Bot) -> RiskEvent | None:
    limit = _parse_pct(bot.daily_loss_limit)
    creds = _instance_credentials(bot)
    if limit is None or creds is None or not bot.container_ref:
        logger.warning("日亏检查缺少有效配置 bot=%s", bot.id)
        return None
    await freqtrade_service.check_mode(creds, bot.run_mode == BotRunModeEnum.DRY_RUN)
    pnl_pct = await freqtrade_service.fetch_daily_profit_pct(creds)
    if pnl_pct > -limit:
        return None
    confirmed = await _stop_confirmed(orchestrator, bot.container_ref)
    bot.status = BotStatusEnum.STOPPED if confirmed else BotStatusEnum.UNKNOWN
    return _risk_event(
        bot,
        level=RiskEventLevelEnum.DANGER,
        title="已达到日亏限制，已停机" if confirmed else "已达到日亏限制，停机未确认",
        description=f"当日已平仓收益率 {pnl_pct:.4f}%，限制 -{limit:g}%",
        action="强制停止实例" if confirmed else "请立即核对实例并确认停机",
    )


async def _inspect_bot(orchestrator: freqtrade_service.OrchestratorConfig, bot: Bot) -> RiskEvent | None:
    ref = f"stratark-bot-{bot.id}"
    if bot.container_ref != ref:
        raise FreqtradeUnavailableError("实例归属未确认")
    instance = await freqtrade_service.get_instance(orchestrator, ref)
    if instance and instance.ref != ref:
        raise FreqtradeUnavailableError("实例归属未确认")
    if instance is None or instance.status in {"exited", "created"}:
        bot.status = BotStatusEnum.STOPPED
        return _risk_event(
            bot, level=RiskEventLevelEnum.WARN, title="机器人已停止",
            description="实例已退出或不存在，请检查运行记录。", action=None,
        )
    if instance.status != "running":
        raise FreqtradeUnavailableError("实例状态未确认")
    return await _check_daily_loss(orchestrator, bot)


async def _reconcile_bot(orchestrator: freqtrade_service.OrchestratorConfig, bot_id: int) -> RiskEvent | None:
    async with new_async_session() as db:
        bot = await db.scalar(
            select(Bot).where(Bot.id == bot_id, Bot.status == BotStatusEnum.RUNNING).with_for_update(skip_locked=True)
        )
        if bot is None:
            return None
        event = await _inspect_bot(orchestrator, bot)
        if event:
            db.add(event)
            await db.commit()
        return event


async def _reconcile_once() -> None:
    async with new_async_session() as db:
        orchestrator = freqtrade_service.resolve_orchestrator_config(
            await get_engine_connection_config(db, EngineKindEnum.FREQTRADE)
        )
        if not orchestrator.ready:
            return
        ids = (await db.scalars(select(Bot.id).where(Bot.status == BotStatusEnum.RUNNING))).all()
    events = []
    for bot_id in ids:
        try:
            if event := await _reconcile_bot(orchestrator, bot_id):
                events.append(event)
        except Exception as exc:
            logger.warning("机器人对账未完成 bot=%s error=%s", bot_id, type(exc).__name__)
    for event in events:
        key = "daily_loss" if event.rule_type == RiskRuleTypeEnum.DAILY_LOSS_LIMIT else "bot_lifecycle"
        await _deliver(event.user_id, key, "risk", event.id, event.title)


async def _loop() -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_guard_bots())
        tasks.create_task(run_digests())


async def _guard_bots() -> None:
    while True:
        try:
            await _reconcile_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("guardian 轮询异常 error=%s", type(exc).__name__)
        await asyncio.sleep(_GUARD_INTERVAL_SECONDS)


def start_guardian() -> None:
    """在 lifespan 启动守护任务（幂等）。"""
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_loop())


async def stop_guardian() -> None:
    """在 lifespan 关闭时取消守护任务。"""
    global _task
    if _task is not None:
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
        _task = None
