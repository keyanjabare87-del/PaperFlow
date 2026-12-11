"""POT-02 回归：并发首次初始化同一个库不能失败。

背景
----
``build_services`` 每个 pipeline 任务都会构造 4 个 store，并在同一个库上执行
``CREATE TABLE IF NOT EXISTS``。首次运行（库还是空的）时，多个线程会同时进入
DDL；``PRAGMA journal_mode=WAL`` 需要短暂排他锁，并发下 SQLite 直接返回
``attempt to write a readonly database``。

实测（``tools/stress_concurrency.py``，8 线程 × 3 轮）修复前必现 1 次失败；
修复后为 0。本文件把该场景固化成回归测试。
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from app.analysis.store import AnalysisStore
from app.classification.store import ClassificationStore
from app.core import schema_guard
from app.download.download_manager import DownloadManager
from data.database.paper_registry import PaperRegistry


class TestConcurrentSchemaInit(unittest.TestCase):
    def setUp(self) -> None:
        schema_guard.reset()

    def tearDown(self) -> None:
        schema_guard.reset()

    def test_concurrent_first_init_has_no_errors(self) -> None:
        threads_count = 8
        iterations = 3
        errors: list[str] = []
        lock = threading.Lock()
        # 让所有线程尽量同时冲进 initialize
        barrier = threading.Barrier(threads_count)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "fresh.sqlite"
            parsed_dir = Path(tmp) / "parsed"

            def worker(index: int) -> None:
                barrier.wait()
                for _ in range(iterations):
                    try:
                        PaperRegistry(db_path).initialize()
                        AnalysisStore(db_path=db_path, parsed_dir=parsed_dir).initialize()
                        ClassificationStore(db_path).initialize()
                        DownloadManager(db_path).initialize()
                    except Exception as exc:  # noqa: BLE001 - 失败要完整收集
                        with lock:
                            errors.append(f"worker {index}: {type(exc).__name__}: {exc}")

            threads = [
                threading.Thread(target=worker, args=(i,), name=f"init-{i}", daemon=True)
                for i in range(threads_count)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            # 收尾：表齐全且能正常写入一条记录
            dummy = Path(tmp) / "dummy.pdf"
            dummy.write_bytes(b"%PDF-1.7 test")
            registry = PaperRegistry(db_path)
            registry.register_paper(
                title="并发初始化验证",
                file_path=str(dummy),
                year=2026,
            )

        self.assertEqual(errors, [], f"并发初始化出现错误：{errors}")

    def test_second_init_is_skipped_by_guard(self) -> None:
        """第二次 initialize 应命中进程级守卫（不重复 DDL）。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "once.sqlite"
            store = AnalysisStore(db_path=db_path, parsed_dir=Path(tmp) / "parsed")
            store.initialize()
            self.assertTrue(schema_guard.already_initialized(db_path, "paper_analysis"))
            store.initialize()  # 不应抛错


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
