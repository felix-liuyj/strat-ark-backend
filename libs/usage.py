"""按现有资源和当月业务记录计量，展示与写入准入共用同一口径。"""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from libs.handler.exceptions import AppServiceException
from models.ai import AgentReport
from models.backtests import BacktestTask
from models.bot import Bot
from models.strategy import Strategy
from models.subscription import Plan, UsageMetricEnum
from models.user import User

_RESOURCES = {
    UsageMetricEnum.BOTS: (Bot, "机器人"),
    UsageMetricEnum.STRATEGIES: (Strategy, "策略"),
    UsageMetricEnum.AI_ANALYSIS: (AgentReport, "本月 AI 分析"),
    UsageMetricEnum.BACKTESTS: (BacktestTask, "本月回测"),
}


def metric_limit(plan: Plan, metric: UsageMetricEnum) -> int:
    return {
        UsageMetricEnum.BOTS: plan.limit_bots,
        UsageMetricEnum.STRATEGIES: plan.limit_strategies,
        UsageMetricEnum.AI_ANALYSIS: plan.limit_ai_analysis,
        UsageMetricEnum.BACKTESTS: plan.limit_backtests,
    }[metric]


async def actual_usage(db: AsyncSession, user_id: int, metric: UsageMetricEnum) -> int:
    model, _ = _RESOURCES[metric]
    stmt = select(func.count()).select_from(model).where(model.user_id == user_id)
    if metric in (UsageMetricEnum.AI_ANALYSIS, UsageMetricEnum.BACKTESTS):
        start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
        end = start.replace(year=start.year + start.month // 12, month=start.month % 12 + 1)
        stmt = stmt.where(model.created_at >= start, model.created_at < end)
    return int(await db.scalar(stmt) or 0)


async def require_capacity(db: AsyncSession, user_id: int, metric: UsageMetricEnum) -> None:
    """与创建记录使用同一事务。AI 网络等待仅串行化本人的 AI 调用。"""
    account = select(User.plan).where(User.id == user_id, User.is_active.is_(True))
    if metric == UsageMetricEnum.AI_ANALYSIS and db.get_bind().dialect.name == "postgresql":
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(0x53414149, user_id))):
            raise AppServiceException("已有分析正在进行，请稍后查看报告再重试")
    else:
        account = account.with_for_update()
    code = await db.scalar(account)
    plan = (
        await db.scalar(select(Plan).where(Plan.code == code).execution_options(populate_existing=True))
        if code
        else None
    )
    if plan is None:
        raise AppServiceException("无法核对当前套餐，请刷新账户后重试")
    limit = metric_limit(plan, metric)
    if limit != -1 and (limit <= 0 or await actual_usage(db, user_id, metric) >= limit):
        raise AppServiceException(f"{_RESOURCES[metric][1]}额度已用完，请查看套餐与用量")
