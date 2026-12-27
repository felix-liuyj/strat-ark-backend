"""在进程内验证空库与已有库的启动边界。"""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import Column, Integer, MetaData, Table, create_engine, inspect

from libs.ctrl.db.sqlalchemy import Base, _initialize_tables, init_db


class BootstrapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        metadata = MetaData()
        Table("records", metadata, Column("id", Integer, primary_key=True))
        self.enterContext(patch.object(Base, "metadata", metadata))
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.connection = self.enterContext(engine.begin())

    def test_empty_then_complete_schema(self) -> None:
        _initialize_tables(self.connection)
        self.assertEqual(inspect(self.connection).get_table_names(), ["records"])
        with patch.object(Base.metadata, "create_all") as create:
            _initialize_tables(self.connection)
            create.assert_not_called()

    def test_existing_schema_requires_explicit_upgrade(self) -> None:
        self.connection.exec_driver_sql("CREATE TABLE legacy (id integer)")
        with self.assertRaisesRegex(RuntimeError, "Alembic"):
            _initialize_tables(self.connection)
        self.assertEqual(inspect(self.connection).get_table_names(), ["legacy"])

    async def test_transaction_lock_precedes_ddl_on_same_connection(self) -> None:
        db = MagicMock()
        db.execute = AsyncMock()
        db.run_sync = AsyncMock()
        with patch("libs.ctrl.db.sqlalchemy.engine") as engine:
            engine.begin.return_value.__aenter__.return_value = db
            await init_db()
        self.assertIn("pg_advisory_xact_lock", str(db.execute.await_args.args[0]))
        db.run_sync.assert_awaited_once_with(_initialize_tables)
        self.assertEqual([item[0] for item in db.mock_calls], ["execute", "run_sync"])
