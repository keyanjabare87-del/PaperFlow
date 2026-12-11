"""TBD-01：pipeline 断点恢复的**运行时**契约验证。

审计遗留项
----------
TBD-01 当时只做了静态审查（"resume 检查 kind='pipeline' + thread_id，与 submit
时 resumable=(kind=='pipeline') 一致"），没有运行验证，理由是"构造中断任务会写
生产库"。本文件用**临时 SQLite** 构造真实的失败任务，验证：

1. pipeline 失败后 `status=failed`、`resumable=True`、`thread_id == task_id`；
2. `resume()` 创建**新任务**，沿用同一个 `thread_id`（LangGraph 靠它找回
   checkpoint），并记录 `resume_of`；
3. runner_factory 拿到的是**原任务行**（API 层靠它重建 services）；
4. 非 pipeline、非 failed/cancelled 的任务不能 resume。

边界（诚实说明）
----------------
本文件验证的是**任务管理层的恢复契约**，不是 LangGraph 的 checkpoint 回放本身。
checkpoint 能否真正从中断节点继续，取决于 ``SqliteSaver`` 与 graph 的编译方式，
需要真实的 LLM 才能端到端跑通——那部分仍属于"未做端到端验证"。
"""

from __future__ import annotations

import tempfile
import time
import unittest
import sqlite3
import threading
from pathlib import Path

from app.api.errors import ApiError
from app.api.task_manager import TaskManager
from app.api.task_store import TaskStore


def _wait_terminal(manager: TaskManager, task_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    row = manager.get(task_id)
    while time.time() < deadline:
        row = manager.get(task_id)
        if row and row["status"] in ("completed", "failed", "cancelled"):
            return row
        time.sleep(0.02)
    raise AssertionError(f"任务未在 {timeout}s 内结束：{row}")


class TestPipelineResumeContract(unittest.TestCase):
    def setUp(self) -> None:
        # ignore_cleanup_errors：Windows 下 worker 线程的 SQLite 句柄可能比
        # tearDown 晚几毫秒释放，删除临时目录会偶发 WinError 32。
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = TaskStore(Path(self._tmp.name) / "tasks.sqlite")
        self.manager = TaskManager(self.store, max_workers=1)

    def tearDown(self) -> None:
        self.manager.shutdown()
        self._tmp.cleanup()

    def _fail_pipeline(self) -> str:
        def failing(ctx):  # noqa: ANN001, ANN202
            ctx.emit("开始检索", stage="search")
            raise RuntimeError("模拟节点中断")

        row = self.manager.submit(
            kind="pipeline",
            params={"query": "图神经网络", "max_papers": 3},
            runner=failing,
        )
        finished = _wait_terminal(self.manager, row["task_id"])
        self.assertEqual(finished["status"], "failed")
        return row["task_id"]

    def test_failed_pipeline_is_resumable_with_same_thread(self) -> None:
        task_id = self._fail_pipeline()
        row = self.manager.get(task_id)

        self.assertTrue(row["resumable"])
        self.assertEqual(row["thread_id"], task_id)
        self.assertEqual(row["errors"][0]["code"], "INTERNAL_ERROR")
        self.assertIn("模拟节点中断", row["errors"][0]["message"])

    def test_resume_creates_new_task_sharing_thread_id(self) -> None:
        task_id = self._fail_pipeline()
        captured: dict[str, dict] = {}

        def factory(original_row: dict):
            captured["row"] = original_row

            def runner(ctx):  # noqa: ANN001, ANN202
                ctx.emit("从断点继续", stage="analyze")
                return {"resumed": True}

            return runner

        new_row = self.manager.resume(task_id, factory)
        finished = _wait_terminal(self.manager, new_row["task_id"])

        # 新任务、同一 thread_id、记录来源
        self.assertNotEqual(new_row["task_id"], task_id)
        self.assertEqual(new_row["thread_id"], task_id)
        self.assertEqual(new_row["resume_of"], task_id)
        self.assertEqual(finished["status"], "completed")
        self.assertTrue(finished["result"]["resumed"])
        # runner_factory 拿到原任务行（API 层需要 params/thread_id 重建 services）
        self.assertEqual(captured["row"]["task_id"], task_id)
        self.assertEqual(captured["row"]["params"]["query"], "图神经网络")

    def test_duplicate_resume_reuses_active_recovery_task(self) -> None:
        task_id = self._fail_pipeline()
        gate = threading.Event()
        new_row = self.manager.resume(task_id, lambda original: lambda ctx: (gate.wait(2), {"ok": True})[1])
        duplicate = self.manager.resume(task_id, lambda original: lambda ctx: {"wrong": True})
        self.assertEqual(duplicate["task_id"], new_row["task_id"])
        self.assertTrue(duplicate["duplicate"])
        gate.set()
        self.assertEqual(_wait_terminal(self.manager, new_row["task_id"])["status"], "completed")
        with self.assertRaises(ApiError):
            self.manager.resume(task_id, lambda original: lambda ctx: {})

    def test_resume_rejects_non_pipeline_task(self) -> None:
        row = self.manager.submit(kind="analyze", params={"paper_id": "P-1"}, runner=lambda ctx: {})
        _wait_terminal(self.manager, row["task_id"])

        with self.assertRaises(ApiError) as ctx:
            self.manager.resume(row["task_id"], lambda original: lambda ctx: {})
        self.assertEqual(ctx.exception.code, "TASK_NOT_RESUMABLE")

    def test_resume_rejects_completed_pipeline(self) -> None:
        row = self.manager.submit(kind="pipeline", params={"query": "x"}, runner=lambda ctx: {})
        _wait_terminal(self.manager, row["task_id"])

        with self.assertRaises(ApiError) as ctx:
            self.manager.resume(row["task_id"], lambda original: lambda ctx: {})
        self.assertEqual(ctx.exception.code, "TASK_NOT_RESUMABLE")

    def test_cancelled_pipeline_can_resume(self) -> None:
        def slow(ctx):  # noqa: ANN001, ANN202
            ctx.emit("第一阶段", stage="search")
            for _ in range(200):
                if ctx.cancel_requested():
                    from app.api.task_manager import TaskCancelled

                    raise TaskCancelled("cancelled")
                time.sleep(0.01)
            return {}

        row = self.manager.submit(kind="pipeline", params={"query": "y"}, runner=slow)
        task_id = row["task_id"]
        deadline = time.time() + 3
        while time.time() < deadline and self.manager.get(task_id)["status"] != "running":
            time.sleep(0.01)

        self.manager.cancel(task_id)
        finished = _wait_terminal(self.manager, task_id)
        self.assertEqual(finished["status"], "cancelled")
        self.assertTrue(finished["resumable"])

        new_row = self.manager.resume(task_id, lambda original: lambda ctx: {"ok": True})
        self.assertEqual(new_row["thread_id"], task_id)
        # 等恢复任务结束再退出：否则 tearDown 删除临时库时 worker 仍在写
        self.assertEqual(_wait_terminal(self.manager, new_row["task_id"])["status"], "completed")


class TestStaleTaskRecovery(unittest.TestCase):
    def test_terminal_state_cannot_transition_back(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = TaskStore(Path(tmp) / "tasks.sqlite")
            store.create("state", "analyze", {})
            with self.assertRaises(ValueError):
                store.update("state", status="completed")
            store.mark_started("state")
            store.mark_finished("state", status="completed", message="ok")
            with self.assertRaises(ValueError):
                store.mark_finished("state", status="failed", message="late failure")

    def test_only_stale_tasks_are_failed_and_pipeline_is_resumable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "tasks.sqlite")
            store.create("stale-pipeline", "pipeline", {"query": "x"})
            store.create("stale-download", "download", {"paper_ids": ["p"]})
            store.create("fresh", "pipeline", {"query": "y"})
            old = "2000-01-01T00:00:00+00:00"
            conn = sqlite3.connect(store.db_path)
            try:
                conn.execute("UPDATE api_tasks SET status='running',heartbeat_at=? WHERE task_id != 'fresh'", (old,))
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(store.mark_interrupted_on_startup(stale_seconds=30), 2)
            pipeline = store.get("stale-pipeline")
            download = store.get("stale-download")
            self.assertEqual(pipeline["status"], "failed")
            self.assertTrue(pipeline["resumable"])
            self.assertFalse(download["resumable"])
            self.assertEqual(pipeline["errors"][0]["stage"], "")
            self.assertEqual(store.get("fresh")["status"], "pending")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
