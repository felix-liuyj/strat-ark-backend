"""交易所只读请求。私有签名仅发送到对应平台，公共行情不附带凭据。"""

import base64
import hmac
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from configs import get_settings


class ExchangeCredentialsError(RuntimeError):
    """不支持的交易所或无效凭据。"""


def credentials(provider: str, key: str, secret: str, passphrase: str | None = None) -> tuple[str, str, str]:
    values = (key.strip(), secret.strip(), (passphrase or "").strip())
    if provider not in {"binance", "bybit", "okx"}:
        raise ExchangeCredentialsError("请选择支持的交易所")
    if not all(values[:2]) or (provider == "okx") != bool(values[2]):
        raise ExchangeCredentialsError("请填写完整的交易所凭证，OKX 还需填写 API 密码")
    if any(not v.isascii() or (v and not v.isprintable()) or len(v) > 512 for v in values):
        raise ExchangeCredentialsError("请核对交易所凭证格式")
    return values


def _origin(provider: str) -> str:
    if provider == "binance":
        base = get_settings().EXCHANGE_API_BASE.rstrip("/")
        if not base.startswith("https://"):
            raise ExchangeCredentialsError("请检查 Binance 服务地址")
        return base
    return {"bybit": "https://api.bybit.com", "okx": "https://www.okx.com"}[provider]


def _signed(provider: str, path: str, auth: tuple[str, str, str]) -> tuple[str, dict[str, str]]:
    key, secret, password = auth
    stamp = str(time.time_ns() // 1_000_000)
    if provider == "binance":
        query = f"timestamp={stamp}&recvWindow=5000"
        signature = hmac.digest(secret.encode(), query.encode(), "sha256").hex()
        return f"{path}?{query}&signature={signature}", {"X-MBX-APIKEY": key}
    if provider == "bybit":
        data = stamp + key + "5000" + path.partition("?")[2]
        return path, {
            "X-BAPI-API-KEY": key,
            "X-BAPI-TIMESTAMP": stamp,
            "X-BAPI-RECV-WINDOW": "5000",
            "X-BAPI-SIGN": hmac.digest(secret.encode(), data.encode(), "sha256").hex(),
        }
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    mac = hmac.digest(secret.encode(), (stamp + "GET" + path).encode(), "sha256")
    return path, {
        "OK-ACCESS-KEY": key,
        "OK-ACCESS-PASSPHRASE": password,
        "OK-ACCESS-TIMESTAMP": stamp,
        "OK-ACCESS-SIGN": base64.b64encode(mac).decode(),
    }


def get_data(provider: str, path: str, auth: tuple[str, str, str] | None = None) -> Any:
    origin = _origin(provider)
    path, headers = _signed(provider, path, auth) if auth else (path, {})
    with httpx.Client(timeout=8.0, follow_redirects=False, trust_env=False) as client:
        response = client.get(origin + path, headers=headers)
        response.raise_for_status()
        data = response.json()
    if provider == "bybit":
        if data["retCode"] != 0:
            raise ValueError
        return data["result"]
    if provider == "okx":
        if data["code"] != "0":
            raise ValueError
        return data["data"]
    return data
