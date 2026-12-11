"""GAP-31：schema 版本记录与增量迁移测试。

钉住 3 条契约：
1. 迁移按版本号升序执行，已应用的不会重复执行；
2. 迁移失败时版本号**不前进**（下次启动可安全重试）；
3. ``TaskStore`` 打开老库/新库都记录到当前版本，且不破坏既有数据。
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.api.task_store import TASK_SCHEMA_VERSION, TaskStore
from app.core.schema_version import apply_migrations, current_version


class TestSchemaVersion(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")

    def tearDown(self) -> None:
        self.conn.close()

    def test_new_database_starts_at_zero(self) -> None:
        self.assertEqual(current_version(self.conn, "demo"), 0)

    def test_migrations_run_in_order_and_only_once(self) -> None:
        calls: list[int] = []
        migrations = {
            1: lambda conn: calls.append(1),
            2: lambda conn: calls.append(2),
        }

        self.assertEqual(apply_migrations(self.conn, "demo", migrations), 2)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(current_version(self.conn, "demo"), 2)

        # 再次打开：一条都不应重复执行
        self.assertEqual(apply_migrations(self.conn, "demo", migrations), 2)
        self.assertEqual(calls, [1, 2])

    def test_only_pending_migrations_are_applied(self) -> None:
        apply_migrations(self.conn, "demo", {1: lambda conn: None})

        calls: list[int] = []
        apply_migrations(
            self.conn,
            "demo",
            {1: lambda conn: calls.append(1), 2: lambda conn: calls.append(2)},
        )
        self.assertEqual(calls, [2])

    def test_failed_migration_does_not_advance_version(self) -> None:
        def boom(conn):  # noqa: ANN001, ANN202
            raise RuntimeError("迁移失败")

        with self.assertRaises(RuntimeError):
            apply_migrations(self.conn, "demo", {1: boom})

        self.assertEqual(current_version(self.conn, "demo"), 0)

    def test_rejects_invalid_version_numbers(self) -> None:
        with self.assertRaises(ValueError):
            apply_migrations(self.conn, "demo", {0: lambda conn: None})

    def test_components_are_independent(self) -> None:
        apply_migrations(self.conn, "a", {1: lambda conn: None})
        self.assertEqual(current_version(self.conn, "a"), 1)
        self.assertEqual(current_version(self.conn, "b"), 0)


class TestTaskStoreMigration(unittest.TestCase):
    def test_new_task_store_records_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tasks.sqlite"
            store = TaskStore(db_path)
            store.create("t-1", "analyze", {"paper_id": "P-1"})

            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(current_version(conn, "api_tasks"), TASK_SCHEMA_VERSION)
                columns = {row[1] for row in conn.execute("PRAGMA table_info(api_tasks)")}
            finally:
                conn.close()

            # v1 迁移的目标列都在
            self.assertTrue({"started_at", "completed_at", "result_summary", "progress_seq"} <= columns)
            self.assertEqual(store.get("t-1")["kind"], "analyze")

    def test_reopening_old_database_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tasks.sqlite"
            TaskStore(db_path).create("t-1", "analyze", {"paper_id": "P-1"})

            # 模拟"老库"：删掉版本记录，再打开一次——迁移必须幂等且不丢数据
            conn = sqlite3.connect(db_path)
            conn.execute("DELETE FROM schema_meta")
            conn.commit()
            conn.close()

            reopened = TaskStore(db_path)
            self.assertEqual(reopened.get("t-1")["kind"], "analyze")
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(current_version(conn, "api_tasks"), TASK_SCHEMA_VERSION)
            finally:
                conn.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
