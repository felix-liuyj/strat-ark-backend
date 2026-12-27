"""Freqtrade 编排与实例运行时集成（真实 REST）。

两层客户端：
- **编排器**（orchestrator，engines/freqtrade-orchestrator）：per-bot 实例容器的
  生命周期（创建 / 启停 / 重启 / 销毁 / 状态），Bearer token 鉴权；配置来自引擎
  管理页 freqtrade ``connection_config``（orchestratorUrl / orchestratorToken /
  instanceImage），经 ``resolve_orchestrator_config`` 合成。
- **实例 REST**：freqtrade 原生 api_server（``POST /api/v1/token/login`` Basic 换
  JWT），拉取交易 / 持仓 / 日志 / 当日收益；实例凭证由 bot 启动时随机生成、
  加密存于 Bot 行。

无回退：编排器未配置或任何调用失败抛 ``FreqtradeUnavailableError``（message 面向
用户展示），由 ViewModel 转为业务错误。
"""

from __future__ import annotations

import asyncio
import math
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx

from libs.logger import logger

__all__ = (
    "FreqtradeUnavailableError",
    "InstanceCredentials",
    "InstanceInfo",
    "LogEntry",
    "OpenOrder",
    "OrchestratorConfig",
    "PositionSnapshot",
    "TradeRecord",
    "cancel_trade_orders",
    "check_mode",
    "create_instance",
    "fetch_daily_profit_pct",
    "fetch_logs",
    "fetch_positions",
    "fetch_status",
    "fetch_trades",
    "get_instance",
    "remove_instance",
    "resolve_orchestrator_config",
    "restart_instance",
    "start_trading",
    "stop_instance",
)

_HTTP_TIMEOUT = 15.0

_ORCHESTRATOR_NOT_CONFIGURED = "Freqtrade 编排器未配置，请管理员在引擎管理页填写编排器地址与令牌"
_ORCHESTRATOR_CALL_FAILED = "Freqtrade 编排器调用失败，请检查编排服务是否在线"
_INSTANCE_CALL_FAILED = "Bot 实例接口调用失败，实例可能未运行或正在启动"


class FreqtradeUnavailableError(RuntimeError):
    """编排器 / 实例不可用（未配置或调用失败）；message 直接面向用户展示。"""


@dataclass(slots=True)
class OrchestratorConfig:
    """编排器控制面配置快照（引擎管理页落库）。"""

    url: str | None
    token: str | None
    instance_image: str
    timeout: float

    @property
    def ready(self) -> bool:
        return bool(self.url and self.token)


def resolve_orchestrator_config(connection_config: dict[str, Any] | None) -> OrchestratorConfig:
    """从引擎管理页落库的 freqtrade connection_config 合成编排器配置（单一事实源）。"""
    cc = connection_config or {}
    return OrchestratorConfig(
        url=str(cc.get("orchestratorUrl") or "").strip().rstrip("/") or None,
        token=str(cc.get("orchestratorToken") or "").strip() or None,
        instance_image=str(cc.get("instanceImage") or "").strip(),
        timeout=float(cc.get("timeout") or 30),
    )


@dataclass(slots=True)
class InstanceCredentials:
    """单个 bot 实例的 REST 访问信息（api_server 凭证随实例生成）。"""

    api_url: str
    username: str
    password: str


@dataclass(slots=True)
class InstanceInfo:
    """实例容器状态（编排器视角）。"""

    ref: str
    status: str
    health: str
    started_at: str | None = None
    persistent: bool = False


@dataclass(slots=True)
class TradeRecord:
    """单笔已平仓交易。"""

    pair: str
    side: str
    open_price: float
    close_price: float
    amount: float
    pnl_amount: float
    pnl_pct: float
    opened_at: datetime
    closed_at: datetime
    duration: str
    trade_id: int


@dataclass(slots=True)
class PositionSnapshot:
    """单个未平仓持仓。"""

    pair: str
    side: str
    open_price: float
    current_price: float
    amount: float
    value_usdt: float
    unrealized_pnl_amount: float
    unrealized_pnl_pct: float
    stop_loss_price: float
    opened_at: datetime
    trade_id: int
    leverage: float | None


@dataclass(slots=True)
class OpenOrder:
    trade_id: int
    order_id: str
    pair: str
    direction: str
    side: str
    kind: str
    price: float
    amount: float
    filled: float
    created_at: datetime | None
    cancelable: bool


@dataclass(slots=True)
class LogEntry:
    """单条实例日志。"""

    timestamp: datetime
    level: str
    message: str
    metadata: dict[str, str] = field(default_factory=dict)


# ============================ 编排器客户端 ============================


def _require_orchestrator(cfg: OrchestratorConfig) -> tuple[str, dict[str, str]]:
    if not cfg.ready:
        raise FreqtradeUnavailableError(_ORCHESTRATOR_NOT_CONFIGURED)
    return str(cfg.url), {"Authorization": f"Bearer {cfg.token}"}


async def _orchestrator_request(cfg: OrchestratorConfig, method: str, path: str, json_body: dict | None = None) -> Any:
    base, headers = _require_orchestrator(cfg)
    try:
        async with httpx.AsyncClient(timeout=cfg.timeout or _HTTP_TIMEOUT) as client:
            response = await client.request(method, f"{base}{path}", headers=headers, json=json_body)
            response.raise_for_status()
            return response.json()
    except FreqtradeUnavailableError:
        raise
    except Exception as exc:
        logger.warning(f"freqtrade orchestrator {method} {path} 失败: {exc}")
        raise FreqtradeUnavailableError(_ORCHESTRATOR_CALL_FAILED) from exc


def _instance_from_payload(payload: dict) -> InstanceInfo:
    return InstanceInfo(
        ref=str(payload.get("ref", "")),
        status=str(payload.get("status", "unknown")),
        health=str(payload.get("health", "none")),
        started_at=payload.get("startedAt"),
        persistent=payload.get("persistent") is True,
    )


async def create_instance(cfg: OrchestratorConfig, *, ref: str, strategy: str, env: dict[str, str]) -> InstanceInfo:
    """创建并启动 bot 实例容器（仅替换已停止的同名实例，携带最新配置与凭证）。"""
    payload = await _orchestrator_request(
        cfg,
        "POST",
        "/instances",
        {"ref": ref, "strategy": strategy, "image": cfg.instance_image, "env": env},
    )
    return _instance_from_payload(payload)


async def stop_instance(cfg: OrchestratorConfig, ref: str) -> InstanceInfo:
    return _instance_from_payload(await _orchestrator_request(cfg, "POST", f"/instances/{ref}/stop"))


async def restart_instance(cfg: OrchestratorConfig, ref: str) -> InstanceInfo:
    return _instance_from_payload(await _orchestrator_request(cfg, "POST", f"/instances/{ref}/restart"))


async def remove_instance(cfg: OrchestratorConfig, ref: str) -> None:
    await _orchestrator_request(cfg, "DELETE", f"/instances/{ref}")


async def get_instance(cfg: OrchestratorConfig, ref: str) -> InstanceInfo | None:
    """查询实例状态；实例不存在返回 None（其余失败仍抛错）。"""
    base, headers = _require_orchestrator(cfg)
    try:
        async with httpx.AsyncClient(timeout=cfg.timeout or _HTTP_TIMEOUT) as client:
            response = await client.get(f"{base}/instances/{ref}", headers=headers)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return _instance_from_payload(response.json())
    except Exception as exc:
        logger.warning(f"freqtrade orchestrator get_instance({ref}) 失败: {exc}")
        raise FreqtradeUnavailableError(_ORCHESTRATOR_CALL_FAILED) from exc


# ============================ 实例 REST 客户端 ============================


async def _instance_get(creds: InstanceCredentials, path: str, params: dict | None = None) -> Any:
    return await _instance_request(creds, "GET", path, params)


async def _instance_request(creds: InstanceCredentials, method: str, path: str, params: dict | None = None) -> Any:
    """带 JWT 的实例 REST 请求：先 Basic 登录换 access_token，再请求目标端点。"""
    base = creds.api_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            login = await client.post(f"{base}/api/v1/token/login", auth=(creds.username, creds.password))
            login.raise_for_status()
            token = str(login.json().get("access_token", ""))
            response = await client.request(
                method, f"{base}{path}", params=params, headers={"Authorization": f"Bearer {token}"}
            )
            response.raise_for_status()
            return response.json()
    except Exception as exc:
        logger.warning("实例请求 %s %s 失败 %s", method, path, type(exc).__name__)
        raise FreqtradeUnavailableError(_INSTANCE_CALL_FAILED) from exc


async def _wait_for_state(creds: InstanceCredentials, dry_run: bool, strategy: str, state: str) -> None:
    while True:
        try:
            config = await _instance_get(creds, "/api/v1/show_config")
        except FreqtradeUnavailableError:
            await asyncio.sleep(0.5)
            continue
        if not isinstance(config, dict) or config.get("dry_run") is not dry_run or config.get("strategy") != strategy:
            raise FreqtradeUnavailableError("实例模式或策略与配置不一致，请核对后再启动")
        if str(config.get("state", "")).lower() == state:
            return
        await asyncio.sleep(0.5)


async def start_trading(creds: InstanceCredentials, *, dry_run: bool, strategy: str) -> None:
    """容器默认停机。先核对实际模式和策略，只发一次启动请求，最终以运行态回读为准。"""
    try:
        async with asyncio.timeout(25):
            await _wait_for_state(creds, dry_run, strategy, "stopped")
            # 请求可能已执行，不重复发送。
            with suppress(FreqtradeUnavailableError):
                await _instance_request(creds, "POST", "/api/v1/start")
            await _wait_for_state(creds, dry_run, strategy, "running")
    except TimeoutError as exc:
        raise FreqtradeUnavailableError("暂时无法确认启动结果，请核对实例状态") from exc


def _parse_dt(value: Any) -> datetime:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.now(UTC)


def _format_duration(opened_at: datetime, closed_at: datetime) -> str:
    total_minutes = max(int((closed_at - opened_at).total_seconds() // 60), 0)
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}h {minutes:02d}m"


async def check_mode(creds: InstanceCredentials, dry_run: bool) -> None:
    config = await _instance_get(creds, "/api/v1/show_config")
    if not isinstance(config, dict) or config.get("dry_run") is not dry_run:
        raise FreqtradeUnavailableError("交易模式不一致，请核对机器人状态")


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise FreqtradeUnavailableError("交易数据缺失，请刷新重试")
    return float(value)


def _time(value: Any) -> datetime:
    try:
        return datetime.fromtimestamp(_number(value) / 1000, UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise FreqtradeUnavailableError("交易时间异常，请刷新重试") from exc


def _trade_id(row: Any) -> int:
    if (
        not isinstance(row, dict)
        or type(row.get("trade_id")) is not int
        or row["trade_id"] <= 0
        or not isinstance(row.get("pair"), str)
        or not row["pair"]
        or not isinstance(row.get("is_short"), bool)
    ):
        raise FreqtradeUnavailableError("交易记录不完整，请刷新重试")
    return row["trade_id"]


def _trade(row: dict) -> TradeRecord:
    trade_id = _trade_id(row)
    opened = _time(row.get("open_timestamp"))
    closed = _time(row.get("close_timestamp"))
    if row.get("is_open") is not False or closed < opened:
        raise FreqtradeUnavailableError("成交状态已变化，请刷新重试")
    return TradeRecord(
        trade_id=trade_id,
        pair=row["pair"],
        side="short" if row["is_short"] else "long",
        open_price=_number(row.get("open_rate")),
        close_price=_number(row.get("close_rate")),
        amount=_number(row.get("amount")),
        pnl_amount=_number(row.get("profit_abs", row.get("close_profit_abs"))),
        pnl_pct=round(_number(row.get("profit_ratio", row.get("close_profit"))) * 100, 4),
        opened_at=opened,
        closed_at=closed,
        duration=_format_duration(opened, closed),
    )


async def fetch_trades(creds: InstanceCredentials, limit: int | None = None) -> list[TradeRecord]:
    """按成交 ID 翻页，拒绝把缺页、重复页或变化中的总数计入统计。"""
    records: dict[int, TradeRecord] = {}
    total: int | None = None
    while total is None or len(records) < total:
        size = min(limit, 500) if limit is not None else 500
        params = {"limit": size, "offset": len(records), "order_by_id": limit is None}
        payload = await _instance_get(creds, "/api/v1/trades", params)
        rows = payload.get("trades") if isinstance(payload, dict) else None
        if (
            not isinstance(rows, list)
            or type(payload.get("total_trades")) is not int
            or payload.get("offset") != len(records)
            or payload.get("trades_count") != len(rows)
            or (total is not None and total != payload["total_trades"])
        ):
            raise FreqtradeUnavailableError("交易历史已变化，请刷新重试")
        total = payload["total_trades"]
        if len(records) + len(rows) > total or (not rows and total > len(records)):
            raise FreqtradeUnavailableError("交易历史不完整，请刷新重试")
        for row in rows:
            trade = _trade(row)
            if trade.trade_id in records:
                raise FreqtradeUnavailableError("成交重复，请刷新重试")
            records[trade.trade_id] = trade
        if limit is not None and len(records) >= limit:
            break
    return sorted(records.values(), key=lambda item: item.closed_at, reverse=True)[:limit]


def _position(row: dict) -> PositionSnapshot:
    return PositionSnapshot(
        trade_id=_trade_id(row),
        opened_at=_time(row.get("open_timestamp")),
        pair=row["pair"],
        side="short" if row["is_short"] else "long",
        open_price=_number(row.get("open_rate")),
        current_price=_number(row.get("current_rate")),
        amount=_number(row.get("amount")),
        value_usdt=_number(row.get("stake_amount")),
        unrealized_pnl_amount=_number(row.get("profit_abs")),
        unrealized_pnl_pct=round(_number(row.get("profit_ratio")) * 100, 4),
        stop_loss_price=_number(row.get("stop_loss_abs") or 0),
        leverage=_number(row["leverage"]) if row.get("leverage") is not None else None,
    )


def _orders(row: dict) -> list[OpenOrder]:
    orders = row.get("orders")
    if not isinstance(orders, list) or any(
        not isinstance(o, dict) or type(o.get("is_open")) is not bool for o in orders
    ):
        raise FreqtradeUnavailableError("订单明细不完整，请刷新重试")
    pending = [o for o in orders if o["is_open"]]
    if row.get("has_open_orders") and not pending:
        raise FreqtradeUnavailableError("挂单状态已变化，请刷新重试")
    result: list[OpenOrder] = []
    for order in pending:
        amount, filled = _number(order.get("amount")), _number(order.get("filled"))
        if (
            not order.get("order_id")
            or amount <= 0
            or not 0 <= filled < amount
            or order.get("pair") != row["pair"]
            or order.get("ft_order_side") not in {"buy", "sell", "stoploss"}
        ):
            raise FreqtradeUnavailableError("挂单明细异常，请刷新重试")
        kind = order.get("order_type")
        result.append(
            OpenOrder(
                trade_id=row["trade_id"],
                order_id=str(order["order_id"]),
                pair=row["pair"],
                direction="short" if row["is_short"] else "long",
                side=order["ft_order_side"],
                kind=kind if kind in {"limit", "market"} and order["ft_order_side"] != "stoploss" else "stop",
                price=_number(order.get("safe_price")),
                amount=amount,
                filled=filled,
                created_at=_time(order["order_timestamp"]) if order.get("order_timestamp") else None,
                cancelable=len(pending) == 1
                and order["ft_order_side"] != "stoploss"
                and kind == "limit"
                and row.get("has_open_orders") is True
                and order.get("status") == "open",
            )
        )
    return result


async def fetch_status(creds: InstanceCredentials) -> tuple[list[PositionSnapshot], list[OpenOrder]]:
    payload = await _instance_get(creds, "/api/v1/status")
    if not isinstance(payload, list):
        raise FreqtradeUnavailableError("持仓状态不可用，请刷新重试")
    positions: list[PositionSnapshot] = []
    orders: list[OpenOrder] = []
    for row in payload:
        _trade_id(row)
        orders.extend(_orders(row))
        if _number(row.get("amount")) > 0:
            if row.get("open_fill_timestamp") is not None:
                positions.append(_position(row))
            elif not row.get("has_open_orders"):
                raise FreqtradeUnavailableError("持仓成交时间缺失，请刷新重试")
    return positions, orders


async def fetch_positions(creds: InstanceCredentials) -> list[PositionSnapshot]:
    positions, _ = await fetch_status(creds)
    return positions


async def cancel_trade_orders(creds: InstanceCredentials, order: OpenOrder) -> bool:
    """引擎操作以交易为单位。仅允许唯一普通挂单，回读原单终态，不重发。"""
    if not order.cancelable:
        return False
    with suppress(FreqtradeUnavailableError):
        await _instance_request(creds, "DELETE", f"/api/v1/trades/{order.trade_id}/open-order")
    detail = await _instance_get(creds, f"/api/v1/trade/{order.trade_id}")
    if not isinstance(detail, dict) or detail.get("trade_id") != order.trade_id or detail.get("pair") != order.pair:
        return False
    if not isinstance(detail.get("orders"), list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("order_id") == order.order_id
        and item.get("is_open") is False
        and item.get("status") in {"canceled", "cancelled"}
        for item in detail.get("orders") or []
    )


async def fetch_logs(creds: InstanceCredentials, level: str | None = None, limit: int = 100) -> list[LogEntry]:
    """实例日志（GET /api/v1/logs；freqtrade 行格式 [date, ts, name, level, message]）。"""
    payload = await _instance_get(creds, "/api/v1/logs", {"limit": limit})
    entries: list[LogEntry] = []
    for row in payload.get("logs", []):
        if not isinstance(row, list) or len(row) < 5:
            continue
        entries.append(
            LogEntry(
                timestamp=_parse_dt(row[0]),
                level=str(row[3]).upper(),
                message=str(row[4]),
            )
        )
    if level and level.upper() != "ALL":
        wanted = level.upper()
        entries = [entry for entry in entries if entry.level == wanted]
    return entries[:limit]


async def fetch_daily_profit_pct(creds: InstanceCredentials) -> float:
    """当日收益百分比（GET /api/v1/daily?timescale=1），守护轮询的日亏检查用。"""
    payload = await _instance_get(creds, "/api/v1/daily", {"timescale": 1})
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise FreqtradeUnavailableError("缺少当日盈亏记录")
    if rows[0].get("date") != datetime.now(UTC).date().isoformat():
        raise FreqtradeUnavailableError("当日盈亏记录尚未更新")
    return float(Decimal(str(_number(rows[0].get("rel_profit")))) * 100)
