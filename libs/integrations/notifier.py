"""通知渠道发送集成。

Webhook、Telegram、飞书、Slack、Discord 走真实 HTTP 投递；邮件复用项目 SMTP，短信与推送没有网关时返回明确失败。
ViewModel 只调用 ``send_test`` / ``dispatch``，绝不在业务层写死渠道协议细节。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import re
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from time import perf_counter, time
from urllib.parse import urlencode

import httpx

from configs import get_settings
from libs.email import EmailController
from libs.logger import logger

__all__ = (
    "EVENT_DEFAULTS",
    "ChannelSendResult",
    "dispatch",
    "send_test",
    "validate_config",
)


@dataclass(slots=True)
class ChannelSendResult:
    """单次渠道发送结果（test 或正式投递通用）。"""

    ok: bool
    channel_type: str
    message: str
    latency_ms: int
    sent_at: datetime

    @classmethod
    def accepted(cls, kind: str, message: str) -> ChannelSendResult:
        return cls(True, kind, message, 0, datetime.now(UTC))


EVENT_DEFAULTS = {
    "bot_lifecycle": {"web", "email", "telegram"},
    "new_signal": {"web", "telegram"},
    "order_filled": {"web", "email", "telegram"},
    "stop_loss": {"web", "email", "telegram"},
    "daily_loss": {"web", "email"},
    "api_key": {"web", "email"},
    "backtest_done": {"web"},
}


# 各渠道类型必须具备的关键配置字段（缺失即判为配置不完整）。
_REQUIRED_CONFIG_FIELDS: dict[str, tuple[str, ...]] = {
    "web": (),
    "email": ("inbox",),
    "telegram": ("botToken", "chatId"),
    "lark": ("webhookUrl",),
    "slack": ("webhookUrl",),
    "discord": ("webhookUrl",),
    "webhook": ("url",),
    "sms": ("phone",),
    "apppush": ("deviceToken",),
}

_HTTP_TIMEOUT = 8.0


def validate_config(channel_type: str, config: dict[str, object]) -> str | None:
    """校验渠道配置完整性，返回缺失字段提示；完整则返回 None。"""
    if channel_type in ("sms", "apppush") or channel_type not in _REQUIRED_CONFIG_FIELDS:
        return "尚未连接发送服务，请选择其他渠道"
    if channel_type == "email":
        frequency = config.get("frequency", "realtime")
        if frequency not in ("realtime", "daily", "weekly"):
            return "请选择发送频率"
        scheduled = str(config.get("digestTime", "09:00"))
        if frequency != "realtime" and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", scheduled):
            return "请选择有效的摘要时间"
    if channel_type == "web":
        if config.get("retention", "forever") not in ("30d", "90d", "forever"):
            return "请选择通知显示时长"
        if any(type(config.get(key, False)) is not bool for key in ("desktop", "sound")):
            return "请重新选择通知方式"
    for field in _REQUIRED_CONFIG_FIELDS[channel_type]:
        value = config.get(field)
        if not isinstance(value, str) or value.strip() in ("", "***"):
            return "请先补全渠道的接收地址和必要凭据"
        if field in {"webhookUrl", "url"}:
            try:
                target = httpx.URL(value.strip())
            except httpx.InvalidURL:
                return "请检查接收地址"
            if target.scheme != "https" or not target.host or target.userinfo or target.fragment:
                return "请使用有效的 HTTPS 接收地址"
    if channel_type == "webhook" and (
        config.get("method", "POST") not in ("POST", "PUT")
        or config.get("contentType", "application/json")
        not in ("application/json", "application/x-www-form-urlencoded")
    ):
        return "请检查请求方法和内容格式"
    return None


def _result(channel_type: str, ok: bool, message: str, started: float | None = None) -> ChannelSendResult:
    elapsed = int((perf_counter() - started) * 1000) if started is not None else 0
    return ChannelSendResult(
        ok=ok,
        channel_type=channel_type,
        message=message,
        latency_ms=elapsed,
        sent_at=datetime.now(UTC),
    )


def _destination(raw: str) -> tuple[httpx.URL, str]:
    url = httpx.URL(raw)
    host = url.raw_host.decode("ascii")
    addresses = socket.getaddrinfo(host, url.port or 443, type=socket.SOCK_STREAM)
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("请使用公网接收地址")
    return url.copy_with(host=str(addresses[0][4][0])), host


def _post(
    channel: str,
    raw: str,
    payload: dict[str, object],
    config: dict[str, object] | None = None,
) -> tuple[bool, str]:
    config = config or {}
    url, hostname = _destination(raw)
    original = httpx.URL(raw)
    content_type = str(config.get("contentType", "application/json"))
    headers = {"Host": original.netloc.decode("ascii"), "Content-Type": content_type}
    request = httpx.Request(
        str(config.get("method", "POST")),
        url,
        headers=headers,
        extensions={"sni_hostname": hostname},
        json=payload if content_type == "application/json" else None,
        content=urlencode(payload).encode() if content_type != "application/json" else None,
    )
    if config.get("secret"):
        signature = hmac.new(str(config["secret"]).encode(), request.content, hashlib.sha256).hexdigest()
        request.headers["X-StratArk-Signature"] = f"sha256={signature}"
    with httpx.Client(timeout=_HTTP_TIMEOUT, trust_env=False, follow_redirects=False) as client:
        response = client.send(request)
    success = response.is_success
    if success and channel in {"lark", "telegram"}:
        data = response.json()
        success = data.get("ok") is True if channel == "telegram" else data.get("code", data.get("StatusCode")) == 0
    if success and channel == "slack":
        success = response.text.strip() == "ok"
    return (True, "通知服务已受理") if success else (False, "渠道未接受通知，请检查配置")


def _send(channel_type: str, config: dict[str, object], title: str, body: str) -> tuple[bool, str]:
    text = f"{title}\n{body}"
    if channel_type == "webhook":
        return _post(
            channel_type, str(config["url"]).strip(), {"title": title, "body": body, "source": "strat-ark"}, config
        )
    if channel_type == "telegram":
        url = f"https://api.telegram.org/bot{str(config['botToken']).strip()}/sendMessage"
        return _post(channel_type, url, {"chat_id": str(config["chatId"]).strip(), "text": text})
    url = str(config["webhookUrl"]).strip()
    if channel_type == "lark":
        payload: dict[str, object] = {"msg_type": "text", "content": {"text": text}}
        if config.get("secret"):
            timestamp = str(int(time()))
            key = f"{timestamp}\n{config['secret']}".encode()
            sign = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
            payload |= {"timestamp": timestamp, "sign": sign}
        return _post(channel_type, url, payload)
    if channel_type == "discord":
        return _post(channel_type, url, {"content": text, "allowed_mentions": {"parse": []}})
    return _post(channel_type, url, {"text": text})


async def _email(inbox: str, verified: str | None, title: str, body: str) -> tuple[bool, str]:
    if not verified or inbox.strip().casefold() != verified.casefold():
        return False, "请使用本账号已验证的邮箱"
    settings = get_settings()
    if not settings.SMTP_HOST or not settings.SMTP_USERNAME or not settings.SMTP_PASSWORD:
        return False, "未配置邮件服务，请联系管理员"
    client = EmailController(
        settings.SMTP_SENDER or settings.SMTP_USERNAME, verified, title, escape(body), use_tls=settings.SMTP_USE_SSL
    )
    accepted = await asyncio.wait_for(client.send_email_with_ssl(), timeout=_HTTP_TIMEOUT)
    return (True, "邮件服务已受理") if accepted else (False, "邮件服务未接受通知")


async def send_test(
    channel_type: str,
    config: dict[str, object],
    verified_email: str | None = None,
) -> ChannelSendResult:
    return await dispatch(channel_type, config, "StratArk 测试通知", "这是一条渠道连通性测试。", verified_email)


async def dispatch(
    channel_type: str,
    config: dict[str, object],
    title: str,
    body: str,
    verified_email: str | None = None,
) -> ChannelSendResult:
    error = validate_config(channel_type, config)
    if error:
        return _result(channel_type, False, error)
    started = perf_counter()
    try:
        if channel_type == "email":
            ok, message = await _email(str(config["inbox"]), verified_email, title, body)
        elif channel_type == "web":
            ok, message = False, "站内通知需写入收件箱"
        else:
            ok, message = await asyncio.to_thread(_send, channel_type, config, title, body)
        return _result(channel_type, ok, message, started)
    except Exception as exc:
        logger.warning("通知结果未确认 channel=%s error=%s", channel_type, type(exc).__name__)
        return _result(channel_type, False, "通知结果未确认，请核对接收端和渠道配置", started)
