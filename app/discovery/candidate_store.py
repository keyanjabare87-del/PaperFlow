"""候选论文的本地持久化。

**候选（candidate）≠ 已保存论文（library）**，这是本模块的核心约束：

============================  ==============================  ==============================
维度                          候选（本模块）                   已保存论文（现有管线）
============================  ==============================  ==============================
存储位置                      ``data/candidates/*.json``      ``data/database/paper_registry_v2.sqlite``
PDF                          无（本阶段不下载）               ``data/papers/*.pdf``
向量                         无                              ``data/chroma/``
ID 前缀                      ``C-``                          ``P-``
写入方                        Discovery（只写自身目录）         Ingestion / RAG 管线
============================  ==============================  ==============================

因此本模块**只写** ``data/candidates/``，绝不触碰 `papers` 表、Chroma 与 `data/papers/`。
下游若要「把候选转成已保存论文」，必须显式走下载 + 解析 + 入库流程（后续阶段实现）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import DEFAULT_CANDIDATES_DIR
from .schemas import PaperMetadata, SearchResult

#: 候选文件格式版本（结构变更时递增，便于旧文件识别）
SCHEMA_VERSION = 1

#: 文件类型标识，防止与「已保存论文」混淆
KIND = "candidate_search_result"

STORAGE_NOTE = (
    "候选论文记录：未下载 PDF、未写入本地文献库（papers 表）与向量库（Chroma）。"
    "如需入库，必须显式执行下载与解析流程。"
)


class CandidateStore:
    """候选结果的读写（一运行一个 JSON 文件）。"""

    def __init__(self, directory: Path | str | None = None) -> None:
        self.directory = Path(directory) if directory else DEFAULT_CANDIDATES_DIR

    # ---------------------------- 写入 ---------------------------- #

    def save(self, result: SearchResult) -> Path:
        """保存一次检索结果，返回文件路径。

        已存在同名文件时自动追加序号，不覆盖历史（检索可重复、结果需留痕）。
        """
        self.directory.mkdir(parents=True, exist_ok=True)

        payload = {
            "schema_version": SCHEMA_VERSION,
            "kind": KIND,
            "storage_note": STORAGE_NOTE,
            "run_id": result.run_id,
            "summary": result.summary(),
            "merges": [merge.to_dict() for merge in result.merges],
            "drops": [drop.to_dict() for drop in result.drops],
            "papers": [paper.to_dict() for paper in result.papers],
        }

        path = self._unique_path(result.run_id)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    def _unique_path(self, run_id: str) -> Path:
        candidate = self.directory / f"{run_id}.json"
        if not candidate.exists():
            return candidate
        index = 2
        while True:
            candidate = self.directory / f"{run_id}-{index}.json"
            if not candidate.exists():
                return candidate
            index += 1

    # ---------------------------- 读取 ---------------------------- #

    def load(self, run_id: str) -> dict[str, Any] | None:
        """按 run_id 读取；不存在返回 None。"""
        path = self.directory / f"{run_id}.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def load_papers(self, run_id: str) -> list[PaperMetadata]:
        """按 run_id 还原为 ``PaperMetadata`` 列表。"""
        payload = self.load(run_id)
        if not payload:
            return []
        return [PaperMetadata.from_dict(item) for item in payload.get("papers", [])]

    def latest(self) -> dict[str, Any] | None:
        """最近一次检索结果。"""
        runs = self.list_runs()
        return self.load(runs[0]["run_id"]) if runs else None

    def list_runs(self) -> list[dict[str, Any]]:
        """列出全部候选运行（按时间倒序），只返回摘要字段。"""
        if not self.directory.exists():
            return []

        runs: list[dict[str, Any]] = []
        for path in sorted(self.directory.glob("*.json"), reverse=True):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if payload.get("kind") != KIND:
                continue
            summary = payload.get("summary") or {}
            runs.append(
                {
                    "run_id": payload.get("run_id") or path.stem,
                    "file": path.name,
                    "created_at": summary.get("created_at"),
                    "topic": (summary.get("query") or {}).get("topic"),
                    "returned_count": summary.get("returned_count", 0),
                    "raw_count": summary.get("raw_count", 0),
                }
            )
        return runs
