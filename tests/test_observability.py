"""Phase 6 可观测性/任务体验目标测试。"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.api.observability import log_event, summarize_result
from app.api.services.api_service import _stage_of, STAGE_LABELS_EN
from app.api.task_manager import TaskCancelled, TaskManager
from app.api.task_store import TaskStore, _stable_params


class TestTaskStoreLifecycle(unittest.TestCase):
    def _store(self) -> tuple[TaskStore, Path]:
        tmp = Path(tempfile.mkdtemp())
        return TaskStore(tmp / "api_tasks.sqlite"), tmp

    def test_lifecycle_columns(self) -> None:
        store, _ = self._store()
        store.create("t1", "analyze", {"paper_id": "P-1"})
        self.assertIsNone(store.get("t1")["started_at"])
        store.mark_started("t1")
        row = store.get("t1")
        self.assertEqual(row["status"], "running")
        self.assertIsNotNone(row["started_at"])
        store.mark_finished(
            "t1",
            status="completed",
            message="ok",
            result={"filled_fields": 9},
            result_summary=summarize_result("analyze", {"paper_id": "P-1", "analysis_status": "ok", "filled_fields": 9}),
        )
        row = store.get("t1")
        self.assertEqual(row["status"], "completed")
        self.assertIsNotNone(row["completed_at"])
        self.assertIsNotNone(row["result_summary"])
        self.assertEqual(row["result_summary"]["success_count"], 1)

    def test_migration_preserves_old_rows(self) -> None:
        store, tmp = self._store()
        store.create("old-1", "pipeline", {"query": "x"})
        # 重开实例：迁移应幂等，不丢数据
        store2 = TaskStore(tmp / "api_tasks.sqlite")
        row = store2.get("old-1")
        self.assertEqual(row["kind"], "pipeline")
        self.assertIsNone(row["started_at"])

    def test_idempotency_key_returns_same_task(self) -> None:
        store, _ = self._store()
        store.idem_put("key-1", "task-a")
        self.assertEqual(store.idem_get("key-1"), "task-a")
        self.assertIsNone(store.idem_get("key-2"))

    def test_duplicate_window_detection(self) -> None:
        store, _ = self._store()
        params = {"query": "multimodal alignment", "limit": 3}
        store.create("dup-1", "pipeline", params)
        store.mark_started("dup-1")
        key = _stable_params(params)
        self.assertEqual(store.find_recent_duplicate("pipeline", key, 60), "dup-1")
        self.assertIsNone(store.find_recent_duplicate("pipeline", _stable_params({**params, "limit": 9}), 60))

    def test_stable_params_ignores_resume(self) -> None:
        self.assertEqual(
            _stable_params({"query": "x", "resume_of": "task-1"}),
            _stable_params({"query": "x"}),
        )


class TestStageMapping(unittest.TestCase):
    def test_real_emit_lines_map_to_spec_stages(self) -> None:
        cases = {
            "[检索] 开始：multimodal alignment": "search_papers",
            "[1/6] 检索主题：x": "search_papers",
            "[3/6] 去重后 30 条（合并 0 组）": "deduplicating",
            "[4/6] 条件筛选后 30 条（筛除 0 条）": "filtering",
            "[5/6] 排序完成，返回前 2 条": "filtering",
            "[6/6] 候选已保存：data/candidates/x.json": "search_papers",
            "[缓存] 命中本轮检索缓存（未发起外部请求）": "search_papers",
            "[下载] 开始，共 1 篇": "download_papers",
            "[解析] 开始，共 1 篇（每篇需调用本地模型，耗时较长）": "analyzing",
            "[分类] 开始，共 1 篇": "classify_papers",
            "[入库] 校验通过 1 篇，异常 0 篇": "save_to_library",
            "[总结] 完成": "generate_summary",
        }
        for line, expected in cases.items():
            self.assertEqual(_stage_of(line), expected, line)

    def test_spec_stages_have_english_labels(self) -> None:
        for stage in ("search_papers", "deduplicating", "filtering", "download_papers",
                      "analyzing", "classify_papers", "save_to_library"):
            self.assertIn(stage, STAGE_LABELS_EN)


class TestSummarizeResult(unittest.TestCase):
    def test_pipeline_counts(self) -> None:
        summary = summarize_result(
            "pipeline",
            {"counts": {"candidates": 4, "downloaded": 1, "analyzed": 1, "classified": 1,
                        "saved": 1, "failed": 2}, "needs_review": [{"paper_id": "P-1"}]},
        )
        self.assertEqual(summary["success_count"], 1)
        self.assertEqual(summary["failure_count"], 2)
        self.assertEqual(summary["needs_review"], 1)

    def test_download_counts(self) -> None:
        summary = summarize_result("download", {"requested": 2, "ok": 1, "failed": 1, "results": []})
        self.assertEqual(summary["success_count"], 1)
        self.assertEqual(summary["failure_count"], 1)

    def test_no_long_text_in_summary(self) -> None:
        summary = summarize_result("analyze", {"paper_id": "P-1", "analysis_status": "ok"})
        self.assertTrue(all(len(str(v)) < 200 for v in summary.values()))


class TestLogEvent(unittest.TestCase):
    def test_event_written_without_sensitive_values(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            # log_event 写到固定路径 data/api/logs/events.jsonl —— 只验证 stdout 侧内容
            import io

            from unittest.mock import patch

            stream = io.StringIO()
            handler_records: list[str] = []

            import logging as _logging

            logger = _logging.getLogger("paperflow.events")
            captured = _logging.Handler()
            captured.emit = lambda record: handler_records.append(record.getMessage())  # type: ignore
            logger.addHandler(captured)
            try:
                log_event(
                    "task.started",
                    task_id="t-1",
                    task_type="pipeline",
                    module="TaskManager",
                    operation="run",
                    params_keys=["query", "limit"],
                )
            finally:
                logger.removeHandler(captured)
            self.assertTrue(handler_records)
            payload = json.loads(handler_records[0])
            self.assertEqual(payload["event"], "task.started")
            self.assertEqual(payload["task_id"], "t-1")
            self.assertEqual(payload["params_keys"], ["query", "limit"])
            # 红线：事件里只有键名，不能出现参数值
            self.assertNotIn("multimodal", json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
