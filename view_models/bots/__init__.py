"""交易机器人 view models。

列表 / 详情 / 创建（向导）/ 更新参数 / 设置 / 删除 / start / stop / restart /
live-enable（强确认语义）/ trades / positions / logs / AI 摘要 / 风控状态。
运行模式默认 dry_run。

编排模式：start 经 freqtrade orchestrator 为该 bot 拉起独立实例容器（配置与凭证经
``FREQTRADE__*`` 环境变量注入，交易所明文凭证仅 live 时解密传递、不落盘）；
trades / positions / logs 走实例自身 REST。编排器未配置或调用失败返回业务错误，
无演示数据回退。跨模块名称（交易所账户 / 策略）用 select 查询拼接，不使用 ORM relationship。
"""

import asyncio
import json
import re
import secrets
from typing import Any

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from forms.bot import BotActionForm, BotCreateForm, BotSettingsUpdateForm, BotUpdateForm
from libs.auth.permissions import PermissionChecker
from libs.crypto import decrypt_text, encrypt_text
from libs.exchange_accounts import decrypt_credentials, live_permissions_verified
from libs.integrations import freqtrade as freqtrade_service
from libs.integrations.freqtrade import FreqtradeUnavailableError
from libs.notification_events import notify
from libs.totp import consume_code
from libs.usage import require_capacity
from models.account import PlanEnum
from models.ai import AgentReport, AgentReportTypeEnum
from models.audit_log import ActorTypeEnum, AuditActionEnum, AuditCategoryEnum, AuditLog, AuditStatusEnum
from models.backtests import BacktestStatusEnum, BacktestTask
from models.bot import Bot, BotRunModeEnum, BotStatusEnum, BotTradeModeEnum
from models.engine import EngineKindEnum, get_engine_connection_config
from models.exchange import ExchangeAccount, ExchangePermissionEnum, ExchangeStatusEnum
from models.risk import RiskEvent, RiskEventLevelEnum
from models.settings import SystemConfig, SystemConfigGroupEnum
from models.signals import Signal, SignalStatusEnum
from models.strategy import Strategy
from models.subscription import UsageMetricEnum
from models.user import User
from responses.bot import (
    BotAiSummaryResponseData,
    BotDetailResponseData,
    BotLifecycleResponseData,
    BotListItemResponseData,
    BotLiveEnableResponseData,
    BotLogEntryResponseData,
    BotPositionResponseData,
    BotRiskRowResponseData,
    BotRiskStatusResponseData,
    BotSignalAlignmentResponseData,
    BotTradeResponseData,
)
from view_models.bots.cleanup import check_dependencies, detach_history
from view_models.common.base import BaseViewModel

__all__ = (
    "CreateBotViewModel",
    "DeleteBotViewModel",
    "EnableBotLiveViewModel",
    "GetBotAiSummaryViewModel",
    "GetBotDetailViewModel",
    "GetBotLogsViewModel",
    "GetBotPositionsViewModel",
    "GetBotRiskStatusViewModel",
    "GetBotTradesViewModel",
    "ListBotsViewModel",
    "RestartBotViewModel",
    "StartBotViewModel",
    "StopBotViewModel",
    "UpdateBotSettingsViewModel",
    "UpdateBotViewModel",
)

_DEFAULT_RISK_CONFIG: dict[str, bool] = {
    "cooldown": True,
    "newsFilter": True,
    "volatilityFilter": True,
    "autoStop": True,
}


def _format_pnl(pct: float | None) -> str:
    if pct is None:
        return "—"
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:g}%"


_CREDENTIALS_UNAVAILABLE = "交易所凭证不可用，请在交易所账户页重新录入 API Key 与 Secret"
_INSTANCE_CREDENTIALS_BROKEN = "实例访问凭证不可用，请重新启动机器人"


async def _load_orchestrator(db: AsyncSession) -> freqtrade_service.OrchestratorConfig:
    """读取引擎管理页落库的 freqtrade 编排器配置（单一事实源）。"""
    return freqtrade_service.resolve_orchestrator_config(
        await get_engine_connection_config(db, EngineKindEnum.FREQTRADE)
    )


def _instance_ref(bot: Bot) -> str:
    return f"stratark-bot-{bot.id}"


def _instance_credentials(bot: Bot) -> freqtrade_service.InstanceCredentials | None:
    """还原 bot 实例 REST 访问信息；凭证缺失 / 解密失败返回 None。"""
    if not bot.api_url or not bot.api_username:
        return None
    password = decrypt_text(bot.api_password_cipher)
    if not password:
        return None
    return freqtrade_service.InstanceCredentials(
        api_url=bot.api_url, username=bot.api_username, password=password
    )


def _parse_pct(value: str) -> float | None:
    """把 "-6%" / "1.5%" 形式解析为小数比例（-0.06 / 0.015）；不可解析返回 None。"""
    raw = (value or "").strip().rstrip("%").strip()
    if not raw:
        return None
    try:
        return float(raw) / 100
    except ValueError:
        return None


def _parse_percent_value(value: str, default: float) -> float:
    parsed = _parse_pct(value)
    return abs(parsed * 100) if parsed is not None else default


def _parse_number_value(value: str, default: float) -> float:
    raw = (value or "").strip().rstrip("x").rstrip("%").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _risk_row(label: str, current: float, limit: float, unit: str) -> BotRiskRowResponseData:
    safe = current <= limit if limit > 0 else current == 0
    pct = round(min(max(current / limit * 100 if limit > 0 else 0.0, 0.0), 100.0), 2)
    return BotRiskRowResponseData(
        label=label,
        valuePct=pct,
        valueLabel=f"{current:g}{unit} / {limit:g}{unit}",
        safe=safe,
    )


def _loss_streak(trades: list[freqtrade_service.TradeRecord]) -> int:
    count = 0
    for trade in trades:
        if trade.pnl_pct >= 0:
            break
        count += 1
    return count


def _risk_overall(rows: list[BotRiskRowResponseData]) -> str:
    if any(not row.safe for row in rows):
        return "Critical"
    if any(row.valuePct >= 80 for row in rows):
        return "Warning"
    return "Normal"


async def _two_factor_state(db: AsyncSession, user_id: int) -> dict:
    """读取用户 2FA 设置（system_configs general/twoFactor，与 user_center 同源）。"""
    row = await db.scalar(
        select(SystemConfig).where(
            SystemConfig.user_id == user_id,
            SystemConfig.group == SystemConfigGroupEnum.GENERAL,
            SystemConfig.key == "twoFactor",
        )
    )
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def _build_instance_env(
    bot: Bot,
    account: ExchangeAccount,
    *,
    exchange_key: str | None,
    exchange_secret: str | None,
    exchange_password: str | None = None,
    api_username: str,
    api_password: str,
) -> dict[str, str]:
    """组装实例容器环境变量（freqtrade 原生 FREQTRADE__ 覆盖机制）。

    交易所明文凭证仅 live 注入；api_server 凭证随实例生成，backend 持有加密副本。
    """
    is_live = bot.run_mode == BotRunModeEnum.LIVE
    pairs = list(bot.pairs or [])
    if bot.trade_mode == BotTradeModeEnum.FUTURES:
        pairs = [pair if ":" in pair else f"{pair}:{bot.stake_currency}" for pair in pairs]
    env: dict[str, str] = {
        "FREQTRADE__BOT_NAME": bot.name or _instance_ref(bot),
        "FREQTRADE__DRY_RUN": "false" if is_live else "true",
        "FREQTRADE__TRADING_MODE": "futures" if bot.trade_mode == BotTradeModeEnum.FUTURES else "spot",
        "FREQTRADE__EXCHANGE__NAME": str(account.provider),
        "FREQTRADE__EXCHANGE__PAIR_WHITELIST": json.dumps(pairs),
        "FREQTRADE__STAKE_CURRENCY": bot.stake_currency,
        "FREQTRADE__STAKE_AMOUNT": str(bot.stake_amount),
        "FREQTRADE__MAX_OPEN_TRADES": str(bot.max_open_trades),
        "FREQTRADE__TIMEFRAME": bot.timeframe,
        "FREQTRADE__API_SERVER__ENABLED": "true",
        "FREQTRADE__API_SERVER__LISTEN_IP_ADDRESS": "0.0.0.0",
        "FREQTRADE__API_SERVER__LISTEN_PORT": "8080",
        "FREQTRADE__API_SERVER__USERNAME": api_username,
        "FREQTRADE__API_SERVER__PASSWORD": api_password,
        "FREQTRADE__API_SERVER__JWT_SECRET_KEY": secrets.token_hex(32),
    }
    if bot.trade_mode == BotTradeModeEnum.FUTURES:
        env["FREQTRADE__MARGIN_MODE"] = "isolated"
    stoploss = _parse_pct(bot.stoploss)
    if stoploss is not None:
        env["FREQTRADE__STOPLOSS"] = str(-abs(stoploss))
    trailing = _parse_pct(bot.trailing_stop)
    if trailing is not None and trailing > 0:
        env["FREQTRADE__TRAILING_STOP"] = "true"
        env["FREQTRADE__TRAILING_STOP_POSITIVE"] = str(trailing)
    if is_live and exchange_key and exchange_secret:
        env["FREQTRADE__EXCHANGE__KEY"] = exchange_key
        env["FREQTRADE__EXCHANGE__SECRET"] = exchange_secret
        if exchange_password and account.provider == "okx":
            env["FREQTRADE__EXCHANGE__PASSWORD"] = exchange_password
    return env


async def _resolve_names(db: AsyncSession, bot: Bot) -> tuple[str, str]:
    """查询交易所账户名与策略名（跨模块仅用 select，不用 relationship）。"""
    exchange = await db.get(ExchangeAccount, bot.exchange_account_id)
    strategy = await db.get(Strategy, bot.strategy_id)
    exchange_name = exchange.name if exchange is not None else ""
    strategy_name = strategy.name if strategy is not None else ""
    return exchange_name, strategy_name


def _build_list_item(
    bot: Bot,
    exchange_name: str,
    strategy_name: str,
    *,
    today_pnl: float | None = None,
    positions: int | None = None,
) -> BotListItemResponseData:
    # 列表页运行时指标只采用实例 REST 实际返回；不可达时返回空值，前端显示缺省。
    return BotListItemResponseData(
        id=bot.id,
        name=bot.name,
        subtitle=f"{bot.timeframe} · Max {bot.max_open_trades} trades",
        tradeMode=bot.trade_mode,
        runMode=bot.run_mode,
        runModeLabel="Dry-run" if bot.run_mode == BotRunModeEnum.DRY_RUN else "Live",
        status=bot.status,
        strategyName=strategy_name,
        exchangeName=exchange_name,
        todayPnlPct=today_pnl,
        todayPnlLabel=_format_pnl(today_pnl),
        pnlPositive=today_pnl is not None and today_pnl > 0,
        positions=positions,
        pairs=bot.pairs,
    )


def _build_detail(bot: Bot, exchange_name: str, strategy_name: str) -> BotDetailResponseData:
    base = _build_list_item(bot, exchange_name, strategy_name).model_dump()
    return BotDetailResponseData(
        **base,
        exchangeAccountId=bot.exchange_account_id,
        strategyId=bot.strategy_id,
        stakeCurrency=bot.stake_currency,
        stakeAmount=bot.stake_amount,
        maxOpenTrades=bot.max_open_trades,
        timeframe=bot.timeframe,
        stoploss=bot.stoploss,
        trailingStop=bot.trailing_stop,
        dailyLossLimit=bot.daily_loss_limit,
        maxDrawdownLimit=bot.max_drawdown_limit,
        maxPosition=bot.max_position,
        maxLeverage=bot.max_leverage,
        riskConfig=bot.risk_config or _DEFAULT_RISK_CONFIG,
        telegramNotify=bot.telegram_notify,
        autoStopOnError=bot.auto_stop_on_error,
        aiSignalFilter=bot.ai_signal_filter,
        liveEnabled=bot.live_enabled,
        containerRef=bot.container_ref,
    )


class _AuthedBotViewModel(BaseViewModel):
    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def _load_owned_bot(self, bot_id: int) -> Bot | None:
        bot = await self.db.get(Bot, bot_id, with_for_update=self.request.method != "GET")
        if bot is None or bot.user_id != int(self.checker.user_id):
            return None
        return bot


class ListBotsViewModel(_AuthedBotViewModel):
    """机器人列表（仅本人）。运行中 bot 并发拉实例当日收益 / 持仓数填充，实例不可达返回空值。"""

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bots = (
            await self.db.scalars(
                select(Bot).where(Bot.user_id == int(self.checker.user_id)).order_by(Bot.id.asc())
            )
        ).all()
        metrics = await self._collect_metrics(bots)
        items: list[BotListItemResponseData] = []
        for bot in bots:
            exchange_name, strategy_name = await _resolve_names(self.db, bot)
            pnl, positions = metrics.get(bot.id, (None, None))
            items.append(
                _build_list_item(bot, exchange_name, strategy_name, today_pnl=pnl, positions=positions)
            )
        self.operating_successfully(items)

    @staticmethod
    async def _collect_metrics(bots: list[Bot]) -> dict[int, tuple[float, int]]:
        """并发拉取运行中 bot 的实例当日收益与持仓数；单实例失败则不返回该指标。"""
        targets = [
            (bot, creds)
            for bot in bots
            if bot.status == BotStatusEnum.RUNNING and (creds := _instance_credentials(bot)) is not None
        ]
        if not targets:
            return {}

        async def _one(creds: freqtrade_service.InstanceCredentials) -> tuple[float, int]:
            pnl, positions = await asyncio.gather(
                freqtrade_service.fetch_daily_profit_pct(creds),
                freqtrade_service.fetch_positions(creds),
            )
            return pnl, len(positions)

        results = await asyncio.gather(*(_one(c) for _, c in targets), return_exceptions=True)
        metrics: dict[int, tuple[float, int]] = {}
        for (bot, _), result in zip(targets, results, strict=True):
            if not isinstance(result, BaseException):
                metrics[bot.id] = result
        return metrics


class GetBotDetailViewModel(_AuthedBotViewModel):
    """机器人详情。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker, bot_id: int) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return
        exchange_name, strategy_name = await _resolve_names(self.db, bot)
        self.operating_successfully(_build_detail(bot, exchange_name, strategy_name))


class CreateBotViewModel(_AuthedBotViewModel):
    """创建机器人（向导）。运行模式默认 dry_run；选 live 也需后续强确认才真正开启。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: BotCreateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        user_id = int(self.checker.user_id)

        name = self.form.name.strip()
        if not name:
            self.illegal_parameters("Bot 名称不能为空")
            return
        if not self.form.acknowledged:
            self.illegal_parameters("需确认风险声明后才能创建机器人")
            return
        if self.form.runMode != BotRunModeEnum.DRY_RUN:
            self.illegal_parameters("请先创建模拟盘，验证运行结果后再开启实盘")
            return
        pairs = list(dict.fromkeys(pair.strip().upper() for pair in self.form.pairs))
        if self.form.stakeCurrency != "USDT" or not pairs or any(
            not re.fullmatch(r"[A-Z0-9]{1,30}/USDT", pair) for pair in pairs
        ):
            self.illegal_parameters("请填写有效的 USDT 交易对，例如 BTC/USDT")
            return

        # 归属校验：交易所账户与策略必须属于当前用户（策略允许内置）。
        await require_capacity(self.db, user_id, UsageMetricEnum.BOTS)
        exchange = await self.db.get(ExchangeAccount, self.form.exchangeAccountId, with_for_update=True)
        if exchange is None or exchange.user_id != user_id:
            self.illegal_parameters("交易所账户无效")
            return
        strategy = await self.db.get(Strategy, self.form.strategyId)
        if strategy is None or (not strategy.is_builtin and strategy.user_id != user_id):
            self.illegal_parameters("策略无效")
            return

        if not strategy.freqtrade_class:
            self.illegal_parameters("请选择有引擎实现的策略")
            return

        # 创建即落库；运行模式默认 dry_run，live 仍需经 live-enable 强确认链路。
        bot = Bot(
            user_id=user_id,
            exchange_account_id=self.form.exchangeAccountId,
            strategy_id=self.form.strategyId,
            name=name,
            trade_mode=self.form.tradeMode,
            run_mode=self.form.runMode,
            status=BotStatusEnum.STOPPED,
            pairs=pairs,
            stake_currency=self.form.stakeCurrency,
            stake_amount=self.form.stakeAmount,
            max_open_trades=self.form.maxOpenTrades,
            timeframe=self.form.timeframe,
            stoploss=self.form.stoploss,
            trailing_stop=self.form.trailingStop,
            daily_loss_limit=self.form.dailyLossLimit,
            max_drawdown_limit=self.form.maxDrawdownLimit,
            max_position=self.form.maxPosition,
            max_leverage=self.form.maxLeverage,
            risk_config=self.form.riskConfig or dict(_DEFAULT_RISK_CONFIG),
            live_enabled=False,
        )
        self.db.add(bot)
        await self.db.commit()
        await self.db.refresh(bot)
        self.operating_successfully(_build_detail(bot, exchange.name, strategy.name))


class UpdateBotViewModel(_AuthedBotViewModel):
    """编辑策略参数（需二次确认由前端控制，后端落库）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: BotUpdateForm,
        checker: PermissionChecker,
        bot_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        if bot.status != BotStatusEnum.STOPPED:
            self.illegal_parameters("请先停止机器人再修改运行参数")
            return
        changes: dict[str, Any] = {}
        if self.form.stakeAmount is not None:
            bot.stake_amount = self.form.stakeAmount
            changes["stakeAmount"] = self.form.stakeAmount
        if self.form.maxOpenTrades is not None:
            bot.max_open_trades = self.form.maxOpenTrades
            changes["maxOpenTrades"] = self.form.maxOpenTrades
        if self.form.stoploss is not None:
            bot.stoploss = self.form.stoploss
            changes["stoploss"] = self.form.stoploss
        if self.form.trailingStop is not None:
            bot.trailing_stop = self.form.trailingStop
            changes["trailingStop"] = self.form.trailingStop
        if self.form.timeframe is not None:
            bot.timeframe = self.form.timeframe
            changes["timeframe"] = self.form.timeframe
        if self.form.tradeMode is not None:
            bot.trade_mode = self.form.tradeMode
            changes["tradeMode"] = self.form.tradeMode.value

        if not changes:
            self.nothing_changed()
            return

        await self.db.commit()
        await self.db.refresh(bot)
        exchange_name, strategy_name = await _resolve_names(self.db, bot)
        self.operating_successfully(_build_detail(bot, exchange_name, strategy_name))


class UpdateBotSettingsViewModel(_AuthedBotViewModel):
    """更新 Bot 设置开关。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: BotSettingsUpdateForm,
        checker: PermissionChecker,
        bot_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        if self.form.telegramNotify is not None:
            bot.telegram_notify = self.form.telegramNotify
        if self.form.autoStopOnError is not None:
            bot.auto_stop_on_error = self.form.autoStopOnError
        if self.form.aiSignalFilter is not None:
            bot.ai_signal_filter = self.form.aiSignalFilter

        await self.db.commit()
        await self.db.refresh(bot)
        exchange_name, strategy_name = await _resolve_names(self.db, bot)
        self.operating_successfully(_build_detail(bot, exchange_name, strategy_name))


class DeleteBotViewModel(_AuthedBotViewModel):
    """删除机器人（只移除已停止的实例和配置）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker, bot_id: int) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        user_id = int(self.checker.user_id)
        bot = await self.db.scalar(select(Bot).where(Bot.id == self.bot_id, Bot.user_id == user_id).with_for_update())
        if bot is None:
            self.not_found("机器人不存在")
            return

        await check_dependencies(self.db, user_id, [bot], [])
        try:
            await detach_history(self.db, user_id, [bot.id], [])
            await self.db.delete(bot)
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            self.operating_failed("机器人仍被引用，请核对关联记录后重试")
            return
        if bot.container_ref:
            orchestrator = await _load_orchestrator(self.db)
            try:
                instance = await freqtrade_service.get_instance(orchestrator, bot.container_ref)
                if instance is not None:
                    if instance.status not in {"exited", "created"}:
                        await self.db.rollback()
                        self.operating_failed("实例尚未停止，请先停止机器人")
                        return
                    await freqtrade_service.remove_instance(orchestrator, bot.container_ref)
                    if await freqtrade_service.get_instance(orchestrator, bot.container_ref) is not None:
                        raise FreqtradeUnavailableError("实例仍然存在")
            except FreqtradeUnavailableError:
                await self.db.rollback()
                # 实例可能仍在运行：编排器不可达时拒绝删除，避免泄漏脱管的运行实例。
                self.operating_failed("无法确认实例已移除，请检查编排器连接后重试")
                return
        await self.db.commit()
        self.operating_successfully()


class _BotLifecycleViewModel(_AuthedBotViewModel):
    """start / stop / restart 共享基类（经编排器操作实例容器）。"""

    audit_enabled = True
    audit_resource = "bot"

    def __init__(
        self, request: Request, db: AsyncSession, checker: PermissionChecker, bot_id: int,
        form: BotActionForm | None = None,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id
        self.form = form or BotActionForm()

    async def _load_owned_bot(self, bot_id: int) -> Bot | None:
        bot = await super()._load_owned_bot(bot_id)
        if self._audit_context:
            self._audit_context.actor_id = self.checker.user_id
            self._audit_context.actor_type = ActorTypeEnum.USER
            self._audit_context.category = AuditCategoryEnum.BOT
            self.set_audit_resource_id(str(bot_id))
        return bot

    def _respond(self, bot: Bot, runtime_status: str, message: str) -> None:
        self.operating_successfully(
            BotLifecycleResponseData(
                id=bot.id,
                status=bot.status,
                runtimeStatus=runtime_status,
                containerRef=bot.container_ref,
                message=message,
            )
        )

    async def _check_live_gates(self, bot: Bot, account: ExchangeAccount, *, enabling: bool = False) -> bool:
        """live 启动硬门槛：实盘确认 / 套餐 / 2FA / API Key 权限。失败时已写响应。"""
        if not self.form.confirmedLive:
            self.illegal_parameters("请明确确认本次实盘操作")
            return False
        if not enabling and not bot.live_enabled:
            self.illegal_parameters("请先在 Bot 详情完成实盘开启确认")
            return False
        user = await self.db.get(User, int(self.checker.user_id))
        if user is None or not user.is_active or user.plan not in {PlanEnum.PRO, PlanEnum.TEAM}:
            self.forbidden("免费套餐不支持实盘交易，请升级订阅")
            return False
        if account.status != ExchangeStatusEnum.CONNECTED or account.permission != ExchangePermissionEnum.READ_TRADE:
            self.forbidden("实盘需要已连接且仅允许读取和交易的账户")
            return False
        if not account.withdraw_disabled:
            self.forbidden("请先关闭交易所密钥的提现权限")
            return False
        if not await self._live_checks(bot):
            return False
        if not await live_permissions_verified(account, bot.trade_mode):
            self.forbidden("未能确认本次交易权限，请检查交易类型、密钥及提现权限")
            return False
        two_factor = await _two_factor_state(self.db, user.id)
        if two_factor.get("requireForLiveActions", True):
            secret = decrypt_text(two_factor.get("secretCipher"))
            if not two_factor.get("totpEnabled") or not secret:
                self.operating_failed("请先在账号安全中开启两步验证")
                return False
            if not await consume_code(user.id, secret, self.form.totpCode or ""):
                self.illegal_parameters("请使用身份验证器中最新的验证码")
                return False
        return True

    async def _live_checks(self, bot: Bot) -> bool:
        verified = await self.db.scalar(select(AuditLog.id).where(
            AuditLog.actor_id == str(bot.user_id), AuditLog.actor_type == ActorTypeEnum.USER,
            AuditLog.resource == "bot", AuditLog.resource_id == str(bot.id),
            AuditLog.status == AuditStatusEnum.SUCCESS, AuditLog.action == AuditActionEnum.START,
            AuditLog.details["runMode"].as_string() == BotRunModeEnum.DRY_RUN,
        ).limit(1))
        if not bot.container_ref or not verified:
            self.illegal_parameters("请先完成模拟盘运行并停止机器人")
            return False
        results = await self.db.scalars(select(BacktestTask.result_series).where(
            BacktestTask.user_id == bot.user_id, BacktestTask.strategy_id == bot.strategy_id,
            BacktestTask.status == BacktestStatusEnum.COMPLETED, BacktestTask.timeframe == bot.timeframe,
            BacktestTask.symbol.in_(bot.pairs),
        ))
        strategy = await self.db.get(Strategy, bot.strategy_id)
        if not strategy or not strategy.freqtrade_class or not any(
            (row or {}).get("strategyClass") == strategy.freqtrade_class for row in results
        ):
            self.illegal_parameters("请先用当前策略、周期和交易对完成回测")
            return False
        if await self.db.scalar(select(RiskEvent.id).where(
            RiskEvent.user_id == bot.user_id, RiskEvent.resolved.is_(False),
            RiskEvent.level == RiskEventLevelEnum.DANGER,
        ).limit(1)):
            self.forbidden("请先处理风控中心的高风险告警")
            return False
        return True

    async def _start(self, bot: Bot, *, restart: bool = False) -> None:
        if restart and (not bot.container_ref or bot.status != BotStatusEnum.RUNNING):
            self.illegal_parameters("请直接启动已停止的机器人")
            return
        if not restart and bot.status != BotStatusEnum.STOPPED:
            self.illegal_parameters("机器人已在运行，请刷新状态")
            return
        orchestrator = await _load_orchestrator(self.db)
        strategy = await self.db.get(Strategy, bot.strategy_id)
        if strategy is None or strategy.user_id not in (None, bot.user_id) or not strategy.freqtrade_class:
            self.illegal_parameters("该策略暂无可执行实现，无法启动实例")
            return
        account = await self.db.get(ExchangeAccount, bot.exchange_account_id, with_for_update=True)
        if account is None or account.user_id != bot.user_id:
            self.illegal_parameters("绑定的交易所账户不存在")
            return

        exchange_key: str | None = None
        exchange_secret: str | None = None
        exchange_password: str | None = None
        if bot.run_mode == BotRunModeEnum.LIVE:
            if not await self._check_live_gates(bot, account):
                return
            auth = decrypt_credentials(account)
            if not auth:
                self.operating_failed(_CREDENTIALS_UNAVAILABLE)
                return
            exchange_key, exchange_secret, exchange_password = auth

        # 实例 api_server 凭证随启动重新生成，密码仅以密文留存。
        api_username = f"bot{bot.id}"
        api_password = secrets.token_urlsafe(24)
        env = _build_instance_env(
            bot,
            account,
            exchange_key=exchange_key,
            exchange_secret=exchange_secret,
            exchange_password=exchange_password,
            api_username=api_username,
            api_password=api_password,
        )
        cipher = encrypt_text(api_password)
        ref = _instance_ref(bot)
        try:
            if bot.container_ref and bot.container_ref != ref:
                self.operating_failed("实例标识不一致，请联系管理员核对")
                return
            if restart and not await self._halt(orchestrator, ref):
                self.operating_failed("未确认旧实例已停止，请检查实例状态")
                return
            info = await freqtrade_service.create_instance(
                orchestrator, ref=ref, strategy=strategy.freqtrade_class, env=env
            )
            if info.ref != ref or info.status != "running" or not info.persistent:
                raise FreqtradeUnavailableError("实例未就绪或编排器需要升级")
            bot.api_url = f"http://{ref}:8080"
            bot.api_username = api_username
            bot.api_password_cipher = cipher
            creds = freqtrade_service.InstanceCredentials(bot.api_url, api_username, api_password)
            await freqtrade_service.start_trading(
                creds, dry_run=bot.run_mode == BotRunModeEnum.DRY_RUN, strategy=strategy.freqtrade_class
            )
        except FreqtradeUnavailableError:
            await self._recover_start(bot, orchestrator, ref)
            return

        bot.container_ref = ref
        bot.status = BotStatusEnum.RUNNING
        try:
            await self.db.commit()
        except Exception:
            # 交易进程已启动但会话写入失败，尽力停机，禁止重复启动。
            await self._halt(orchestrator, ref)
            raise
        self.set_audit_metadata("runMode", str(bot.run_mode))
        notify(self.request, bot.user_id, "bot_lifecycle", "bot", bot.id, f"{bot.name} 已启动")
        self._respond(bot, info.status, f"实例已启动 · {bot.run_mode}")

    @staticmethod
    async def _halt(orchestrator: freqtrade_service.OrchestratorConfig, ref: str) -> bool:
        instance = await freqtrade_service.get_instance(orchestrator, ref)
        if instance and instance.ref != ref:
            return False
        if instance and instance.status not in {"exited", "created"}:
            await freqtrade_service.stop_instance(orchestrator, ref)
            instance = await freqtrade_service.get_instance(orchestrator, ref)
        return instance is None or (instance.ref == ref and instance.status in {"exited", "created"})

    async def _recover_start(
        self, bot: Bot, orchestrator: freqtrade_service.OrchestratorConfig, ref: str
    ) -> None:
        if not orchestrator.ready:
            self.operating_failed("请先配置交易引擎连接")
            return
        try:
            stopped = await self._halt(orchestrator, ref)
        except FreqtradeUnavailableError:
            stopped = False
        bot.container_ref = ref
        bot.status = BotStatusEnum.STOPPED if stopped else BotStatusEnum.UNKNOWN
        await self.db.commit()
        if stopped:
            self.operating_failed("启动未完成，已确认实例停止。请检查引擎配置和策略。")
        else:
            self.operating_failed("暂时无法确认是否运行，请立即核对实例并尝试停止")

    async def _stop(self, bot: Bot) -> None:
        orchestrator = await _load_orchestrator(self.db)
        ref = _instance_ref(bot)
        try:
            stopped = bot.container_ref in (None, ref) and await self._halt(orchestrator, ref)
        except FreqtradeUnavailableError:
            stopped = False
        if not stopped:
            bot.status = BotStatusEnum.UNKNOWN
            await self.db.commit()
            self.operating_failed("暂时无法确认停止结果，请立即核对实例和交易所状态")
            return
        bot.status = BotStatusEnum.STOPPED
        await self.db.commit()
        notify(self.request, bot.user_id, "bot_lifecycle", "bot", bot.id, f"{bot.name} 已停止")
        self._respond(bot, "stopped", "实例已停止")


class StartBotViewModel(_BotLifecycleViewModel):
    """启动机器人（编排器拉起独立实例；live 需通过全部硬门槛）。"""

    audit_action = AuditActionEnum.START

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return
        await self._start(bot)


class StopBotViewModel(_BotLifecycleViewModel):
    """停止机器人（停实例容器，保留以便快速恢复）。"""

    audit_action = AuditActionEnum.STOP

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return
        await self._stop(bot)


class RestartBotViewModel(_BotLifecycleViewModel):
    """重启机器人实例。"""

    audit_action = AuditActionEnum.RESTART

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return
        await self._start(bot, restart=True)


class EnableBotLiveViewModel(_BotLifecycleViewModel):
    """切换停止状态下的运行模式。"""

    audit_action = AuditActionEnum.UPDATE

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        if bot.status != BotStatusEnum.STOPPED:
            self.illegal_parameters("请先停止机器人再切换模式")
            return
        if bot.container_ref:
            try:
                info = await freqtrade_service.get_instance(await _load_orchestrator(self.db), bot.container_ref)
            except FreqtradeUnavailableError:
                self.operating_failed("无法确认停机，请稍后再试")
                return
            if info and (info.ref != _instance_ref(bot) or info.status not in {"exited", "created"}):
                self.illegal_parameters("请先停止机器人再切换模式")
                return
        if self.form.enabled:
            account = await self.db.get(ExchangeAccount, bot.exchange_account_id, with_for_update=True)
            if account is None or account.user_id != bot.user_id:
                self.illegal_parameters("绑定的交易所账户不存在")
                return
            if not await self._check_live_gates(bot, account, enabling=True):
                return
        bot.live_enabled = self.form.enabled
        bot.run_mode = BotRunModeEnum.LIVE if self.form.enabled else BotRunModeEnum.DRY_RUN
        await self.db.commit()
        await self.db.refresh(bot)
        self.operating_successfully(
            BotLiveEnableResponseData(
                id=bot.id,
                liveEnabled=bot.live_enabled,
                runMode=bot.run_mode,
                message="实盘已授权，机器人尚未启动" if bot.live_enabled else "已切换到模拟盘",
            )
        )


class GetBotTradesViewModel(_AuthedBotViewModel):
    """交易记录（运行中实例走真实 Freqtrade REST）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker, bot_id: int) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        # 停机实例无运行数据：返回空列表（非伪造）；运行中实例走真实 REST。
        creds = _instance_credentials(bot)
        if bot.status != BotStatusEnum.RUNNING or creds is None:
            self.operating_successfully([])
            return
        try:
            trades = await freqtrade_service.fetch_trades(creds)
        except FreqtradeUnavailableError as exc:
            self.operating_failed(str(exc))
            return
        self.operating_successfully(
            [
                BotTradeResponseData(
                    pair=trade.pair,
                    side=trade.side,
                    openPrice=trade.open_price,
                    closePrice=trade.close_price,
                    amount=trade.amount,
                    pnlAmount=trade.pnl_amount,
                    pnlPct=trade.pnl_pct,
                    openedAt=trade.opened_at.strftime("%m-%d %H:%M"),
                    closedAt=trade.closed_at.strftime("%m-%d %H:%M"),
                    duration=trade.duration,
                )
                for trade in trades
            ]
        )


class GetBotPositionsViewModel(_AuthedBotViewModel):
    """当前持仓（运行中实例走真实 Freqtrade REST）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker, bot_id: int) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        creds = _instance_credentials(bot)
        if bot.status != BotStatusEnum.RUNNING or creds is None:
            self.operating_successfully([])
            return
        try:
            positions = await freqtrade_service.fetch_positions(creds)
        except FreqtradeUnavailableError as exc:
            self.operating_failed(str(exc))
            return
        self.operating_successfully(
            [
                BotPositionResponseData(
                    pair=position.pair,
                    side=position.side,
                    openPrice=position.open_price,
                    currentPrice=position.current_price,
                    amount=position.amount,
                    valueUsdt=position.value_usdt,
                    unrealizedPnlAmount=position.unrealized_pnl_amount,
                    unrealizedPnlPct=position.unrealized_pnl_pct,
                    stopLossPrice=position.stop_loss_price,
                )
                for position in positions
            ]
        )


class GetBotLogsViewModel(_AuthedBotViewModel):
    """Freqtrade 原始日志（运行中实例走真实 Freqtrade REST）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        bot_id: int,
        level: str | None,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id
        self.level = level

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        creds = _instance_credentials(bot)
        if bot.status != BotStatusEnum.RUNNING or creds is None:
            self.operating_successfully([])
            return
        try:
            entries = await freqtrade_service.fetch_logs(creds, level=self.level)
        except FreqtradeUnavailableError as exc:
            self.operating_failed(str(exc))
            return
        self.operating_successfully(
            [
                BotLogEntryResponseData(
                    timestamp=entry.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                    level=entry.level,
                    message=entry.message,
                )
                for entry in entries
            ]
        )


class GetBotAiSummaryViewModel(_AuthedBotViewModel):
    """只读最近同交易对、同周期的本人研报，不隐式调用模型。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker, bot_id: int) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        if not bot.pairs:
            self.illegal_parameters("机器人未配置交易对，无法生成 AI 摘要")
            return
        symbol = str(bot.pairs[0])
        summary = await self.db.scalar(select(AgentReport).where(
            AgentReport.user_id == bot.user_id, AgentReport.symbol == symbol,
            AgentReport.timeframe == bot.timeframe, AgentReport.report_type == AgentReportTypeEnum.MARKET_ANALYSIS,
        ).order_by(AgentReport.id.desc()).limit(1))
        if summary is None:
            self.not_found("暂无该交易对和周期的研报，请先运行市场分析")
            return
        signal = await self.db.scalar(select(Signal.direction).where(
            Signal.user_id == bot.user_id, Signal.symbol == symbol, Signal.strategy_id == bot.strategy_id,
            Signal.status.in_((SignalStatusEnum.GENERATED, SignalStatusEnum.REVIEWED, SignalStatusEnum.APPROVED)),
        ).order_by(Signal.id.desc()).limit(1))
        side = await self._side(bot, symbol)
        headline = summary.summary.split("。", 1)[0].strip() or summary.summary[:80]
        self.operating_successfully(
            BotAiSummaryResponseData(
                reportId=summary.id, generatedAt=summary.created_at,
                trend=summary.market_state or "",
                headline=headline,
                narrative=summary.summary,
                alignment=BotSignalAlignmentResponseData(
                    aiRecommendation=summary.signal or "",
                    aiConfidence=summary.confidence,
                    strategySignal=signal or "",
                    botDirection=side,
                    aligned=bool(side and side == signal == summary.signal),
                    riskLevel=summary.risk_level or "",
                    suggestedAction="",
                ),
            )
        )

    async def _side(self, bot: Bot, symbol: str) -> str:
        creds = _instance_credentials(bot)
        if bot.status != BotStatusEnum.RUNNING or creds is None:
            return ""
        try:
            positions = await freqtrade_service.fetch_positions(creds)
        except FreqtradeUnavailableError:
            return ""
        return next((str(p.side).lower() for p in positions if p.pair == symbol), "")


class GetBotRiskStatusViewModel(_AuthedBotViewModel):
    """机器人风控状态（阈值来自 Bot 配置，运行数据来自 Freqtrade 实例）。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker, bot_id: int) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.bot_id = bot_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        bot = await self._load_owned_bot(self.bot_id)
        if bot is None:
            self.not_found("机器人不存在")
            return

        daily_profit = 0.0
        positions: list[freqtrade_service.PositionSnapshot] = []
        trades: list[freqtrade_service.TradeRecord] = []
        creds = _instance_credentials(bot)
        if bot.status == BotStatusEnum.RUNNING and creds is not None:
            try:
                daily_profit = await freqtrade_service.fetch_daily_profit_pct(creds)
                positions = await freqtrade_service.fetch_positions(creds)
                trades = await freqtrade_service.fetch_trades(creds)
            except FreqtradeUnavailableError as exc:
                self.operating_failed(str(exc))
                return

        loss = max(-daily_profit, 0.0)
        daily_limit = _parse_percent_value(bot.daily_loss_limit, 3.0)
        drawdown_limit = _parse_percent_value(bot.max_drawdown_limit, 10.0)
        position_limit = _parse_percent_value(bot.max_position, 5.0)
        leverage_limit = _parse_number_value(bot.max_leverage, 3.0)
        capacity = max(bot.stake_amount, 1.0)
        exposure = max((p.value_usdt / capacity * 100 for p in positions), default=0.0)
        streak = float(_loss_streak(trades))
        rows = [
            _risk_row("botDetail.dailyLoss", loss, daily_limit, "%"),
            _risk_row("botDetail.maxDrawdown", 0.0, drawdown_limit, "%"),
            _risk_row("botDetail.singleExposure", round(exposure, 4), position_limit, "%"),
            _risk_row("botDetail.losingStreak", streak, 3.0, ""),
            _risk_row("botDetail.leverage", 0.0, leverage_limit, "x"),
        ]
        self.operating_successfully(BotRiskStatusResponseData(overall=_risk_overall(rows), rows=rows))
