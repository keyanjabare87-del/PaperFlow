"""入库服务的单元测试（元数据推断、路径注入）。

这些用例对应阶段 8 修复的两个问题：

1. 年份曾按"正文里第一个年份"提取，把 Attention（2017）记成 2014
   （正文第一处年份是数据集名 "WMT 2014"）。
2. ``PaperIngestionService`` 曾把数据库与向量库目录写死，无法在隔离副本上
   构建评测语料，只能污染生产库。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.services.paper_ingestion_service import (
    CHROMA_DIR,
    PaperIngestionService,
    infer_publication_year,
)


class TestPublicationYear(unittest.TestCase):
    def test_creation_date_wins(self) -> None:
        self.assertEqual(
            infer_publication_year({"creationDate": "D:20240115"}, "NIPS 2017"),
            2024,
        )

    def test_venue_year(self) -> None:
        text = (
            "31st Conference on Neural Information Processing Systems "
            "(NIPS 2017), Long Beach, CA, USA."
        )
        self.assertEqual(infer_publication_year({}, text), 2017)

    def test_arxiv_id(self) -> None:
        self.assertEqual(
            infer_publication_year({}, "arXiv:1706.03762v5 [cs.CL] 6 Dec 2017"),
            2017,
        )

    def test_old_arxiv_id_uses_1900s(self) -> None:
        self.assertEqual(infer_publication_year({}, "arXiv:hep-th/9711200"), 1997)

    def test_dataset_year_is_not_publication_year(self) -> None:
        """正文里的 WMT 2014 不能当成出版年份——宁可返回 None。"""
        self.assertIsNone(
            infer_publication_year({}, "Our model achieves 28.4 BLEU on WMT 2014.")
        )

    def test_copyright_year(self) -> None:
        self.assertEqual(infer_publication_year({}, "© 2023 ACM. All rights reserved."), 2023)


class TestIngestionInjection(unittest.TestCase):
    def test_registry_and_chroma_dir_can_be_injected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "corpus.sqlite"
            chroma = Path(tmp) / "chroma"
            service = PaperIngestionService(db_path=db, chroma_dir=chroma)

            self.assertEqual(Path(service.registry.db_path), db)
            self.assertTrue(db.exists(), "构造 registry 时应初始化表结构")
            self.assertEqual(Path(service.chroma_dir), chroma)

    def test_defaults_unchanged(self) -> None:
        service = PaperIngestionService()
        self.assertEqual(Path(service.chroma_dir), CHROMA_DIR)


class TestRegistryConnections(unittest.TestCase):
    def test_connection_is_closed_after_use(self) -> None:
        """用完必须释放文件句柄，否则 Windows 下库文件删不掉。"""
        from data.database.paper_registry import PaperRegistry

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "registry.sqlite"
            registry = PaperRegistry(db)
            self.assertIsNone(registry.get_paper("P-not-exist"))
            db.unlink()  # 句柄未关闭时这里会抛 PermissionError (WinError 32)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
