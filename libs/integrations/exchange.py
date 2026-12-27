"""交易所连接、密钥权限及余额估值。任一资产缺失报价时拒绝整次同步。"""

import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from libs.integrations.exchange_http import ExchangeCredentialsError, credentials, get_data
from libs.logger import logger

__all__ = (
    "ExchangeBalanceResult",
    "ExchangeConnectionResult",
    "ExchangeCredentialsError",
    "ExchangePermissionResult",
    "ExchangeRequestError",
    "fetch_balance",
    "fetch_permissions",
    "test_connection",
)


class ExchangeRequestError(RuntimeError):
    """交易所请求失败（网络 / 签名 / 限流）；message 面向用户展示。"""


@dataclass(slots=True)
class ExchangeConnectionResult:
    """连接测试结果。"""

    ok: bool
    latency_ms: int
    message: str
    permission_safe: bool
    permissions: "ExchangePermissionResult | None" = None


@dataclass(slots=True)
class ExchangeBalanceResult:
    """余额同步结果（折合 USDT）。"""

    total_usdt: float
    available_usdt: float
    synced_at: datetime
    breakdown: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class ExchangePermissionResult:
    """API Key 权限明细。"""

    can_read: bool
    can_trade: bool
    can_withdraw: bool
    ip_whitelisted: bool
    ip_whitelist: list[str] = field(default_factory=list)

    spot: bool = False
    futures: bool = False


def _flag(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError
    return value


def _list(value: object) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise ValueError
    return value


def _permissions(exchange: str, auth: tuple[str, str, str]) -> ExchangePermissionResult:
    if exchange == "binance":
        data = get_data(exchange, "/sapi/v1/account/apiRestrictions", auth)
        spot = _flag(data["enableSpotAndMarginTrading"])
        futures = _flag(data["enableFutures"])
        return ExchangePermissionResult(
            _flag(data["enableReading"]),
            spot or futures,
            _flag(data["enableWithdrawals"]),
            _flag(data["ipRestrict"]),
            [],
            spot,
            futures,
        )
    if exchange == "bybit":
        data = get_data(exchange, "/v5/user/query-api", auth)
        if type(data["readOnly"]) is not int or data["readOnly"] not in (0, 1):
            raise ValueError
        perms = data["permissions"]
        writable = not data["readOnly"]
        spot = writable and "SpotTrade" in _list(perms.get("Spot", []))
        futures = writable and "Order" in _list(perms.get("ContractTrade", []))
        withdraw = "Withdraw" in _list(perms["Wallet"])
        ips = _list(data["ips"])
        if "*" in ips:
            ips = []
    else:
        (data,) = get_data(exchange, "/api/v5/account/config", auth)
        perms = set(data["perm"].split(","))
        if "read_only" not in perms:
            raise ValueError
        spot = futures = "trade" in perms
        withdraw = "withdraw" in perms
        ips = list(filter(None, data["ip"].split(",")))
    return ExchangePermissionResult(True, spot or futures, withdraw, bool(ips), ips, spot, futures)


def fetch_permissions(
    exchange: str,
    api_key: str,
    api_secret: str,
    passphrase: str | None = None,
) -> ExchangePermissionResult:
    auth = credentials(exchange, api_key, api_secret, passphrase)
    try:
        return _permissions(exchange, auth)
    except Exception as exc:
        logger.warning(f"交易所权限未确认 {exchange} {type(exc).__name__}")
        raise ExchangeRequestError("无法确认密钥权限，请核对凭证和网络后重试") from None


def test_connection(
    exchange: str,
    api_key: str,
    api_secret: str,
    passphrase: str | None = None,
) -> ExchangeConnectionResult:
    started = time.perf_counter()
    try:
        p = fetch_permissions(exchange, api_key, api_secret, passphrase)
    except ExchangeRequestError as exc:
        return ExchangeConnectionResult(False, int((time.perf_counter() - started) * 1000), str(exc), False)
    latency = max(int((time.perf_counter() - started) * 1000), 1)
    if not p.can_read:
        return ExchangeConnectionResult(False, latency, "请先开启密钥读取权限", False, p)
    message = "检测到提现权限，请在交易所关闭" if p.can_withdraw else "已连接并核对密钥权限"
    return ExchangeConnectionResult(True, latency, message, not p.can_withdraw, p)


def _amount(value: Any) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError
    return amount


def _wallet(exchange: str, auth: tuple[str, str, str]) -> list[tuple[str, Decimal, Decimal]]:
    if exchange == "binance":
        rows = get_data(exchange, "/api/v3/account", auth)["balances"]
        return [(r["asset"], _amount(r["free"]) + _amount(r["locked"]), _amount(r["free"])) for r in rows]
    if exchange == "bybit":
        (account,) = get_data(exchange, "/v5/account/wallet-balance?accountType=UNIFIED", auth)["list"]
        if account["accountType"] != "UNIFIED":
            raise ValueError
        result = []
        for row in account["coin"]:
            total = _amount(row["walletBalance"]) - _amount(row.get("spotBorrow", "0"))
            result.append((row["coin"], total, total - _amount(row["locked"])))
        return result
    (account,) = get_data(exchange, "/api/v5/account/balance", auth)
    return [(r["ccy"], _amount(r["cashBal"]), _amount(r["availBal"])) for r in account["details"]]


def _prices(exchange: str) -> dict[str, Decimal]:
    if exchange == "binance":
        rows = get_data(exchange, "/api/v3/ticker/price")
        return {r["symbol"]: _amount(r["price"]) for r in rows}
    if exchange == "bybit":
        rows = get_data(exchange, "/v5/market/tickers?category=spot")["list"]
        return {r["symbol"]: _amount(r["lastPrice"]) for r in rows if r["lastPrice"]}
    rows = get_data(exchange, "/api/v5/market/tickers?instType=SPOT")
    return {r["instId"].replace("-", ""): _amount(r["last"]) for r in rows if r["last"]}


def _rate(prices: dict[str, Decimal], asset: str, quote: str) -> Decimal:
    if asset == quote:
        return Decimal(1)
    if price := prices.get(asset + quote):
        return price
    if inverse := prices.get(quote + asset):
        return Decimal(1) / inverse
    return Decimal(0)


def _usdt(prices: dict[str, Decimal], asset: str) -> Decimal:
    for quote in ("USDT", "BTC", "ETH", "USDC"):
        if price := _rate(prices, asset, quote) * _rate(prices, quote, "USDT"):
            return price
    raise ValueError


def _rounded(value: Decimal, digits: int) -> float:
    amount = float(round(value, digits))
    if not math.isfinite(amount):
        raise ValueError
    return amount


def fetch_balance(
    exchange: str,
    api_key: str,
    api_secret: str,
    passphrase: str | None = None,
) -> ExchangeBalanceResult:
    auth = credentials(exchange, api_key, api_secret, passphrase)
    try:
        rows = _wallet(exchange, auth)
        prices = _prices(exchange) if any(asset != "USDT" and n for asset, n, _ in rows) else {}
        breakdown: dict[str, float] = {}
        total = available = Decimal(0)
        for asset, amount, free in rows:
            if not asset or not isinstance(asset, str) or asset in breakdown or not 0 <= free <= amount:
                raise ValueError
            if amount:
                price = _usdt(prices, asset)
                total += amount * price
                available += free * price
                breakdown[asset] = _rounded(amount * price, 8)
        return ExchangeBalanceResult(_rounded(total, 2), _rounded(available, 2), datetime.now(UTC), breakdown)
    except Exception as exc:
        logger.warning(f"交易所余额未确认 {exchange} {type(exc).__name__}")
        raise ExchangeRequestError("未能核对所有持币余额和报价，请检查账户权限或稍后重试") from None
