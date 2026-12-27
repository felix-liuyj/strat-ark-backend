"""历史密钥兼容、账户权限及实盘复核。"""

import asyncio
import json

from libs.crypto import decrypt_text, encrypt_text
from libs.integrations import exchange
from libs.integrations.exchange_http import credentials
from models.bot import BotTradeModeEnum
from models.exchange import ExchangeAccount, ExchangePermissionEnum, ExchangeStatusEnum


def decrypt_credentials(account: ExchangeAccount) -> tuple[str, str, str] | None:
    key = decrypt_text(account.api_key_cipher)
    secret = decrypt_text(account.api_secret_cipher)
    if not key or not secret:
        return None
    try:
        if account.provider != "okx":
            return credentials(account.provider, key, secret)
        data = json.loads(secret)
        return credentials(account.provider, key, data["secret"], data["passphrase"])
    except (TypeError, ValueError, KeyError, AttributeError, exchange.ExchangeCredentialsError):
        return None


def apply_permissions(account: ExchangeAccount, p: exchange.ExchangePermissionResult) -> None:
    account.status = ExchangeStatusEnum.CONNECTED if p.can_read else ExchangeStatusEnum.ERROR
    account.permission = ExchangePermissionEnum.READ_TRADE if p.can_trade else ExchangePermissionEnum.READ_ONLY
    if p.can_withdraw:
        account.permission = ExchangePermissionEnum.READ_TRADE_WITHDRAW
    account.withdraw_disabled = not p.can_withdraw
    account.ip_whitelist_enabled = p.ip_whitelisted
    account.trade_only = p.can_trade and not p.can_withdraw


async def set_credentials(account: ExchangeAccount, key: str, secret: str, password: str | None) -> None:
    auth = credentials(account.provider, key, secret, password)
    permissions = await asyncio.to_thread(exchange.fetch_permissions, account.provider, *auth)
    if not permissions.can_read:
        raise exchange.ExchangeCredentialsError("请先开启密钥读取权限")
    key, secret, phrase = auth
    if phrase:
        secret = json.dumps({"secret": secret, "passphrase": phrase})
    account.api_key_mask = "····" + (key[-4:] if len(key) > 8 else "")
    account.api_key_cipher = encrypt_text(key)
    account.api_secret_cipher = encrypt_text(secret)
    account.balance_usdt = 0
    account.last_synced_at = None
    apply_permissions(account, permissions)


async def live_permissions_verified(account: ExchangeAccount, mode: BotTradeModeEnum) -> bool:
    auth = decrypt_credentials(account)
    if not auth:
        return False
    try:
        p = await asyncio.to_thread(exchange.fetch_permissions, account.provider, *auth)
    except (exchange.ExchangeCredentialsError, exchange.ExchangeRequestError):
        return False
    allowed = p.futures if mode == BotTradeModeEnum.FUTURES else p.spot
    return p.can_read and allowed and not p.can_withdraw
