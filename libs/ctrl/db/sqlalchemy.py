"""SQLAlchemy engine, session, declarative base and mixins."""

from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, DateTime, MetaData, func, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.schema import CreateSchema
from sqlalchemy.sql import Executable

from configs import get_settings

__all__ = (
    "AsyncSession",
    "Base",
    "TimestampMixin",
    "engine",
    "get_db",
    "init_db",
    "scalars_all",
    "scalars_first",
)
POSTGRESQL_DRIVER_PREFIX = "postgresql+psycopg://"


def _get_database_url() -> str:
    url = get_settings().DATABASE_URL.strip()
    if not url.startswith(POSTGRESQL_DRIVER_PREFIX):
        raise RuntimeError(f"DATABASE_URL must use {POSTGRESQL_DRIVER_PREFIX}")
    return url


def _make_engine() -> AsyncEngine:
    # pool_pre_ping: 借用连接前发 SELECT 1,检测到 PG AdminShutdown/IdleTimeout
    # 等已断开情况时,自动丢弃并重建,避免 psycopg.errors.AdminShutdown 抛到业务层
    # pool_recycle: 连接最长存活 30 分钟,早于常见的 idle_in_transaction_session_timeout
    return create_async_engine(
        _get_database_url(),
        pool_pre_ping=True,
        pool_recycle=1800,
    )


def _get_default_schema() -> str | None:
    schema = (get_settings().DATABASE_SCHEMA or "").strip()
    return schema or None


engine = _make_engine()

_SessionLocal = async_sessionmaker(autocommit=False, autoflush=False, bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    metadata = MetaData(schema=_get_default_schema())


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


async def get_db() -> AsyncGenerator[AsyncSession]:
    async with _SessionLocal() as db:
        yield db


def new_async_session() -> AsyncSession:
    """在请求生命周期之外新开一个独立 AsyncSession。

    供 FastAPI BackgroundTasks 等脱离请求依赖注入的后台逻辑使用 —— 请求级 ``get_db``
    会话在响应返回后即关闭,后台任务必须持有自己的会话并显式 ``commit``。
    用法: ``async with new_async_session() as db: ...``。
    """
    return _SessionLocal()


# 并发启动时，schema 和空库建表共用一把事务锁，提交或回滚都会自动释放。
_INIT_DB_ADVISORY_LOCK_KEY = 4781921


def _initialize_tables(connection: Connection) -> None:
    existing = set(inspect(connection).get_table_names(schema=Base.metadata.schema))
    if not existing:
        Base.metadata.create_all(connection)
        return
    required = {table.name for table in Base.metadata.tables.values()}
    if required - existing:
        raise RuntimeError("当前数据库缺少应用所需的表，请核对目标库并先执行 Alembic 迁移")


async def init_db() -> None:
    """仅空库初始化表结构，存量库由部署流程负责迁移。"""
    import models  # noqa: F401 — 触发 models 包内所有子模块的 SQLAlchemy 表注册

    async with engine.begin() as connection:
        await connection.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _INIT_DB_ADVISORY_LOCK_KEY})
        schema = Base.metadata.schema
        if schema and schema != "public":
            await connection.execute(CreateSchema(schema, if_not_exists=True))
        await connection.run_sync(_initialize_tables)


async def scalars_all(db: AsyncSession, statement: Executable) -> list[Any]:
    return list((await db.scalars(statement)).all())


async def scalars_first(db: AsyncSession, statement: Executable) -> Any | None:
    return (await db.scalars(statement)).first()
