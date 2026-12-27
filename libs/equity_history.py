"""按用户保存余额同步观测值。绑定账户集合或密钥变化后从新序列开始。"""

import math
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.exchange import ExchangeAccount
from models.settings import SystemConfig, SystemConfigGroupEnum

_KEY = "exchange_equity_v1"
_DAY = 86400
type Points = list[tuple[int, float]]


async def _row(db: AsyncSession, user_id: int) -> SystemConfig | None:
    return await db.scalar(
        select(SystemConfig).where(
            SystemConfig.user_id == user_id,
            SystemConfig.group == SystemConfigGroupEnum.DATA,
            SystemConfig.key == _KEY,
        )
    )


async def reset_history(db: AsyncSession, user_id: int) -> None:
    if row := await _row(db, user_id):
        row.value = {}


def _points(row: SystemConfig | None, ids: list[int], now: int) -> Points:
    if not row or not isinstance(row.value, dict) or row.value.get("accounts") != ids:
        return []
    # 近两天每五分钟保留最后一次观测，近一个月逐小时，更早逐日。
    buckets = {}
    for stamp, amount in row.value.get("points", []):
        age = now - stamp
        if not 0 <= age <= 366 * _DAY or not math.isfinite(amount):
            continue
        width = 300 if age < 2 * _DAY else 3600 if age < 31 * _DAY else _DAY
        buckets[width, stamp // width] = (stamp, amount)
    return sorted(buckets.values())


async def balances(db: AsyncSession, user_id: int) -> tuple[list[int], float | None]:
    accounts = (
        await db.scalars(select(ExchangeAccount).where(ExchangeAccount.user_id == user_id).order_by(ExchangeAccount.id))
    ).all()
    if not accounts or any("T" not in (a.last_synced_at or "") for a in accounts):
        return [], None
    return [a.id for a in accounts], round(math.fsum(a.balance_usdt for a in accounts), 2)


async def record_balance(db: AsyncSession, user_id: int, synced: datetime) -> None:
    """调用方已持有用户行锁，同一事务写入账户余额和观测值。"""
    await db.flush()
    ids, total = await balances(db, user_id)
    if total is None:
        return
    row = await _row(db, user_id)
    if row is None:
        row = SystemConfig(user_id=user_id, group=SystemConfigGroupEnum.DATA, key=_KEY)
        db.add(row)
    now = int(synced.timestamp())
    points = _points(row, ids, now)
    if points and points[-1][0] == now:
        points.pop()
    row.value = {"accounts": ids, "points": [*points, (now, total)]}


async def read_history(db: AsyncSession, user_id: int) -> tuple[float | None, Points]:
    ids, total = await balances(db, user_id)
    if total is None:
        return None, []
    row = await _row(db, user_id)
    return total, _points(row, ids, int(datetime.now(UTC).timestamp()))
