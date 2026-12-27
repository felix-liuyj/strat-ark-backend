"""交易所账户 view models。

增删改查 + 连接测试 + 同步余额 + 查看权限 + 设为默认。API Key/Secret 经 Fernet
可逆加密存储（libs/crypto），不明文回显；已保存账户的真实请求在本层解密后调
libs.integrations.exchange。历史占位密文（enc::N）解密失败时提示重新录入，不回退演示数据。
"""

import asyncio
from datetime import UTC, datetime

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forms.exchange import (
    ExchangeAccountCreateForm,
    ExchangeAccountUpdateForm,
    ExchangeConnectionTestForm,
)
from libs.auth.permissions import PermissionChecker
from libs.crypto import decrypt_text
from libs.equity_history import record_balance, reset_history
from libs.exchange_accounts import apply_permissions, decrypt_credentials, set_credentials
from libs.integrations import exchange as exchange_service
from libs.integrations.exchange import ExchangeCredentialsError, ExchangeRequestError
from libs.integrations.freqtrade import FreqtradeUnavailableError, get_instance
from libs.notification_events import notify
from models.audit_log import ActorTypeEnum, AuditActionEnum, AuditCategoryEnum
from models.bot import Bot, BotStatusEnum
from models.exchange import (
    ExchangeAccount,
    ExchangePermissionEnum,
    ExchangeStatusEnum,
)
from models.user import User
from responses.exchange import (
    ExchangeAccountResponseData,
    ExchangeBalanceResponseData,
    ExchangeConnectionTestResponseData,
    ExchangePermissionResponseData,
    ExchangeSecurityCheckResponseData,
)
from view_models.bots import _instance_ref, _load_orchestrator
from view_models.common.base import BaseViewModel

__all__ = (
    "CreateExchangeAccountViewModel",
    "DeleteExchangeAccountViewModel",
    "GetExchangePermissionViewModel",
    "ListExchangeAccountsViewModel",
    "SetDefaultExchangeAccountViewModel",
    "SyncExchangeBalanceViewModel",
    "TestExchangeConnectionViewModel",
    "TestRawExchangeConnectionViewModel",
    "UpdateExchangeAccountViewModel",
)

_PERMISSION_LABELS: dict[ExchangePermissionEnum, str] = {
    ExchangePermissionEnum.READ_ONLY: "exchanges.permReadOnly",
    ExchangePermissionEnum.READ_TRADE: "exchanges.permReadTrade",
    ExchangePermissionEnum.READ_TRADE_WITHDRAW: "exchanges.permReadTradeWithdraw",
}


_CREDENTIALS_UNAVAILABLE = "凭证不可用（历史版本保存的账户无法解密），请编辑账户重新录入 API Key 与 Secret"


def _format_usdt(amount: float) -> str:
    return f"{amount:,.2f} USDT"


def _build_checks(account: ExchangeAccount) -> list[ExchangeSecurityCheckResponseData]:
    return [
        ExchangeSecurityCheckResponseData(
            key="withdraw",
            label="exchanges.checkNoWithdraw" if account.withdraw_disabled else "exchanges.checkWithdrawOn",
            passed=account.withdraw_disabled,
        ),
        ExchangeSecurityCheckResponseData(
            key="ipWhitelist",
            label="exchanges.checkIpOn" if account.ip_whitelist_enabled else "exchanges.checkIpSuggest",
            passed=account.ip_whitelist_enabled,
        ),
        ExchangeSecurityCheckResponseData(
            key="tradeOnly",
            label=(
                "exchanges.permReadOnly"
                if account.permission == ExchangePermissionEnum.READ_ONLY
                else "exchanges.checkTradeOnly"
                if account.trade_only
                else "exchanges.checkTooWide"
            ),
            passed=account.trade_only or account.permission == ExchangePermissionEnum.READ_ONLY,
        ),
    ]


def _build_account_data(account: ExchangeAccount) -> ExchangeAccountResponseData:
    synced = account.last_synced_at if "T" in (account.last_synced_at or "") else None
    return ExchangeAccountResponseData(
        id=account.id,
        name=account.name,
        provider=account.provider,
        status=account.status,
        permission=account.permission,
        permissionLabel=_PERMISSION_LABELS.get(account.permission, "exchanges.permReadTrade"),
        apiKeyMask=account.api_key_mask,
        ipWhitelist=account.ip_whitelist,
        isDefault=account.is_default,
        balanceUsdt=account.balance_usdt if synced else 0,
        balanceLabel=_format_usdt(account.balance_usdt) if synced else "—",
        lastSyncedAt=synced,
        checks=_build_checks(account),
    )


async def _can_rotate(db: AsyncSession, account: ExchangeAccount) -> bool:
    bots = await db.scalars(select(Bot).where(Bot.exchange_account_id == account.id))
    for bot in bots:
        if bot.user_id != account.user_id or bot.status != BotStatusEnum.STOPPED:
            return False
        if bot.container_ref:
            if bot.container_ref != _instance_ref(bot):
                return False
            try:
                info = await get_instance(await _load_orchestrator(db), bot.container_ref)
            except FreqtradeUnavailableError:
                return False
            if info and (info.ref != bot.container_ref or info.status not in {"exited", "created"}):
                return False
    return True


class _AuthedExchangeViewModel(BaseViewModel):
    """登录态 + 归属校验的交易所基类。"""

    def __init__(self, request: Request, db: AsyncSession, checker: PermissionChecker) -> None:
        super().__init__(request=request)
        self.db = db
        self.checker = checker

    async def before(self) -> None:
        await super().before()
        if self._audit_context:
            self._audit_context.actor_id = self.checker.user_id
            self._audit_context.actor_type = ActorTypeEnum.USER
            self._audit_context.category = AuditCategoryEnum.EXCHANGE

    async def _duplicate_key(self, account: ExchangeAccount, key: str) -> bool:
        statement = select(ExchangeAccount.api_key_cipher).where(
            ExchangeAccount.user_id == account.user_id,
            ExchangeAccount.provider == account.provider,
            ExchangeAccount.id != account.id,
        )
        return any(decrypt_text(value) == key.strip() for value in await self.db.scalars(statement))

    async def _load_owned_account(self, account_id: int) -> ExchangeAccount | None:
        """加载当前用户名下的交易所账户，越权或不存在返回 None。"""
        writing = self.request.method != "GET"
        if writing:
            await self.db.scalar(select(User.id).where(User.id == int(self.checker.user_id)).with_for_update())
        statement = select(ExchangeAccount).where(
            ExchangeAccount.id == account_id,
            ExchangeAccount.user_id == int(self.checker.user_id),
        )
        account = await self.db.scalar(statement.with_for_update() if writing else statement)
        if account is None or account.user_id != int(self.checker.user_id):
            return None
        self.set_audit_resource_id(str(account.id))
        return account


class ListExchangeAccountsViewModel(_AuthedExchangeViewModel):
    """交易所账户列表（仅本人）。"""

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        statement = (
            select(ExchangeAccount)
            .where(ExchangeAccount.user_id == int(self.checker.user_id))
            .order_by(ExchangeAccount.is_default.desc(), ExchangeAccount.id.asc())
        )
        accounts = (await self.db.scalars(statement)).all()
        self.operating_successfully([_build_account_data(account) for account in accounts])


class CreateExchangeAccountViewModel(_AuthedExchangeViewModel):
    """添加交易所账户（API Key 加密存储 + 连接测试回填安全检查）。"""

    audit_enabled = True
    audit_resource = "exchange"
    audit_action = AuditActionEnum.CREATE

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: ExchangeAccountCreateForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()

        name = self.form.name.strip()
        if not name:
            self.illegal_parameters("账户名称不能为空")
            return
        if not self.form.apiKey.strip() or not self.form.apiSecret.strip():
            self.illegal_parameters("API Key 与 Secret 不能为空")
            return

        user_id = int(self.checker.user_id)
        account = ExchangeAccount(
            user_id=user_id,
            name=name,
            provider=self.form.provider,
            ip_whitelist=(self.form.ipWhitelist or "").strip(),
        )
        try:
            await set_credentials(account, self.form.apiKey, self.form.apiSecret, self.form.passphrase)
        except (ExchangeCredentialsError, ExchangeRequestError) as exc:
            self.illegal_parameters(str(exc))
            return
        await self.db.scalar(select(User.id).where(User.id == user_id).with_for_update())
        if await self._duplicate_key(account, self.form.apiKey):
            self.illegal_parameters("该密钥已绑定，请刷新列表并编辑原账户")
            return
        existing = await self.db.scalar(select(ExchangeAccount.id).where(ExchangeAccount.user_id == user_id).limit(1))
        account.is_default = existing is None
        await reset_history(self.db, user_id)
        self.db.add(account)
        await self.db.flush()
        self.set_audit_resource_id(str(account.id))
        await self.db.commit()
        await self.db.refresh(account)
        self.operating_successfully(_build_account_data(account))


class UpdateExchangeAccountViewModel(_AuthedExchangeViewModel):
    """更新交易所账户（重置凭证则重新掩码加密）。"""

    audit_enabled = True
    audit_resource = "exchange"
    audit_action = AuditActionEnum.UPDATE

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: ExchangeAccountUpdateForm,
        checker: PermissionChecker,
        account_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form
        self.account_id = account_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        account = await self._load_owned_account(self.account_id)
        if account is None:
            self.not_found("交易所账户不存在")
            return

        if self.form.name is not None:
            name = self.form.name.strip()
            if not name:
                self.illegal_parameters("账户名称不能为空")
                return
            account.name = name
        if any((self.form.apiKey, self.form.apiSecret, self.form.passphrase)):
            if await self._duplicate_key(account, self.form.apiKey or ""):
                self.illegal_parameters("该密钥已绑定，请检查其他账户")
                return
            if not await _can_rotate(self.db, account):
                self.illegal_parameters("请先停止并确认所有绑定机器人的实例已关闭，再更换密钥")
                return
            try:
                await set_credentials(account, self.form.apiKey or "", self.form.apiSecret or "", self.form.passphrase)
            except (ExchangeCredentialsError, ExchangeRequestError) as exc:
                self.illegal_parameters(str(exc))
                return
            await reset_history(self.db, account.user_id)
        if self.form.ipWhitelist is not None:
            account.ip_whitelist = self.form.ipWhitelist.strip()

        await self.db.commit()
        await self.db.refresh(account)
        self.operating_successfully(_build_account_data(account))


class DeleteExchangeAccountViewModel(_AuthedExchangeViewModel):
    """删除交易所账户（连带加密凭证）。"""

    audit_enabled = True
    audit_resource = "exchange"
    audit_action = AuditActionEnum.DELETE

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        account_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.account_id = account_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        account = await self._load_owned_account(self.account_id)
        if account is None:
            self.not_found("交易所账户不存在")
            return

        # 被 Bot 引用的账户不允许删除（外键 RESTRICT 兜底）：先返回业务错误而非数据库 500。
        bound_bots = (
            await self.db.scalars(select(Bot.id).where(Bot.exchange_account_id == account.id).limit(1))
        ).first()
        if bound_bots is not None:
            self.illegal_parameters("该账户仍被交易机器人绑定，请先删除或改绑相关机器人")
            return

        await reset_history(self.db, account.user_id)
        was_default = account.is_default
        await self.db.delete(account)
        await self.db.flush()

        # 删除默认账户后，将剩余最早的账户提升为默认。
        if was_default:
            fallback = await self.db.scalar(
                select(ExchangeAccount)
                .where(ExchangeAccount.user_id == int(self.checker.user_id))
                .order_by(ExchangeAccount.id.asc())
                .limit(1)
            )
            if fallback is not None:
                fallback.is_default = True

        await self.db.commit()
        self.operating_successfully()


class TestExchangeConnectionViewModel(_AuthedExchangeViewModel):
    """连接测试（不改库，仅返回 service 结果）。"""

    audit_enabled = True
    audit_resource = "exchange"
    audit_action = AuditActionEnum.UPDATE

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        account_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.account_id = account_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        account = await self._load_owned_account(self.account_id)
        if account is None:
            self.not_found("交易所账户不存在")
            return

        credentials = decrypt_credentials(account)
        if credentials is None:
            self.operating_failed(_CREDENTIALS_UNAVAILABLE)
            return
        result = await asyncio.to_thread(exchange_service.test_connection, str(account.provider), *credentials)
        if result.permissions:
            apply_permissions(account, result.permissions)
        account.status = ExchangeStatusEnum.CONNECTED if result.ok else ExchangeStatusEnum.ERROR
        await self.db.commit()
        if not result.ok:
            notify(self.request, account.user_id, "api_key", "exchange", account.id, "请检查交易账户连接和密钥权限")
        self.operating_successfully(_build_connection_response(result, account))


class TestRawExchangeConnectionViewModel(_AuthedExchangeViewModel):
    """未保存账户连接测试（不入库、不持久化凭证）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        form: ExchangeConnectionTestForm,
        checker: PermissionChecker,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.form = form

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        if not self.form.apiKey.strip() or not self.form.apiSecret.strip():
            self.illegal_parameters("API Key 与 Secret 不能为空")
            return
        try:
            result = await asyncio.to_thread(
                exchange_service.test_connection,
                self.form.provider.value,
                self.form.apiKey,
                self.form.apiSecret,
                self.form.passphrase,
            )
        except ExchangeCredentialsError as exc:
            self.illegal_parameters(str(exc))
            return
        self.operating_successfully(_build_connection_response(result))


class SyncExchangeBalanceViewModel(_AuthedExchangeViewModel):
    """同步余额（service 拉取后回写缓存）。"""

    audit_enabled = True
    audit_resource = "exchange"
    audit_action = AuditActionEnum.UPDATE

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        account_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.account_id = account_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        account = await self._load_owned_account(self.account_id)
        if account is None:
            self.not_found("交易所账户不存在")
            return

        credentials = decrypt_credentials(account)
        if credentials is None:
            self.operating_failed(_CREDENTIALS_UNAVAILABLE)
            return
        try:
            balance = await asyncio.to_thread(exchange_service.fetch_balance, str(account.provider), *credentials)
        except (ExchangeCredentialsError, ExchangeRequestError) as exc:
            self.operating_failed(str(exc))
            return
        synced_at = balance.synced_at.isoformat(timespec="seconds")
        account.balance_usdt = balance.total_usdt
        account.last_synced_at = synced_at
        await record_balance(self.db, account.user_id, balance.synced_at)
        await self.db.commit()

        self.operating_successfully(
            ExchangeBalanceResponseData(
                balanceUsdt=balance.total_usdt,
                availableUsdt=balance.available_usdt,
                syncedAt=synced_at,
                breakdown=balance.breakdown,
            )
        )


class GetExchangePermissionViewModel(_AuthedExchangeViewModel):
    """查看权限详情（service 探测）。"""

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        account_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.account_id = account_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        account = await self._load_owned_account(self.account_id)
        if account is None:
            self.not_found("交易所账户不存在")
            return

        credentials = decrypt_credentials(account)
        if credentials is None:
            self.operating_failed(_CREDENTIALS_UNAVAILABLE)
            return
        try:
            permissions = await asyncio.to_thread(
                exchange_service.fetch_permissions, str(account.provider), *credentials
            )
        except (ExchangeCredentialsError, ExchangeRequestError) as exc:
            self.operating_failed(str(exc))
            return
        self.operating_successfully(
            ExchangePermissionResponseData(
                canRead=permissions.can_read,
                canTrade=permissions.can_trade,
                canWithdraw=permissions.can_withdraw,
                ipWhitelisted=permissions.ip_whitelisted,
                ipWhitelist=permissions.ip_whitelist,
            )
        )


class SetDefaultExchangeAccountViewModel(_AuthedExchangeViewModel):
    """设为默认交易所（互斥：取消同用户其它默认）。"""

    audit_enabled = True
    audit_resource = "exchange"
    audit_action = AuditActionEnum.UPDATE

    def __init__(
        self,
        request: Request,
        db: AsyncSession,
        checker: PermissionChecker,
        account_id: int,
    ) -> None:
        super().__init__(request=request, db=db, checker=checker)
        self.account_id = account_id

    async def before(self) -> None:
        await super().before()
        self.checker.require_auth()
        account = await self._load_owned_account(self.account_id)
        if account is None:
            self.not_found("交易所账户不存在")
            return

        others = (
            await self.db.scalars(
                select(ExchangeAccount).where(
                    ExchangeAccount.user_id == int(self.checker.user_id),
                    ExchangeAccount.is_default.is_(True),
                )
            )
        ).all()
        for other in others:
            other.is_default = False
        account.is_default = True
        account.updated_at = datetime.now(UTC)
        await self.db.commit()
        await self.db.refresh(account)
        self.operating_successfully(_build_account_data(account))


def _build_connection_response(
    result: exchange_service.ExchangeConnectionResult,
    account: ExchangeAccount | None = None,
) -> ExchangeConnectionTestResponseData:
    return ExchangeConnectionTestResponseData(
        ok=result.ok,
        latencyMs=result.latency_ms,
        message=result.message,
        permissionSafe=result.permission_safe,
        account=_build_account_data(account) if account else None,
    )
