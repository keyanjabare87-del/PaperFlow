"""Embedding 配置与向量集合守卫。

为什么需要
----------
Chroma 集合 `paperflow_papers` 实测 `metadata=None`：没有记录 embedding 模型名与维度。
一旦有人把 `nomic-embed-text` 换成别的模型（或维度不同的同名模型），
新旧向量会混在同一个集合里——检索结果看似正常，实际是跨空间的余弦相似度，**不可解释**。

本模块做三件事（**都不删除数据**）：

1. **补齐集合元数据**：把 `{embedding_model, embedding_dim, schema}` 写入集合；
   已有向量时从向量本身读维度，不调用模型。
2. **写入守卫**：模型名或维度与集合记录不一致时，直接拒绝写入并提示重建索引。
3. **只读诊断**：给 API/CLI 返回集合现状与是否需要重建，不自动清库。

切换 embedding 的正确流程是显式的：
停止写入 → 用新模型重建索引（`POST /papers/{id}/reindex`）→ 元数据随首次写入更新。
本模块**不会**替用户做这个决定。
"""

from __future__ import annotations

import os
import threading
from typing import Any

DEFAULT_EMBED_MODEL = "nomic-embed-text"
DEFAULT_COLLECTION = "paperflow_papers"

SCHEMA_VERSION = 1

_init_lock = threading.Lock()
_init_done = False


class EmbeddingMismatch(RuntimeError):
    """当前 embedding 配置与向量集合记录不一致（需要重建索引）。"""

    def __init__(self, message: str, *, expected: dict[str, Any], actual: dict[str, Any]) -> None:
        super().__init__(message)
        self.message = message
        self.expected = expected
        self.actual = actual

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": "EMBEDDING_MISMATCH",
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
        }


def model_name() -> str:
    """当前 embedding 模型名（环境变量可覆盖，Chat 模型切换不影响它）。"""
    return (os.environ.get("PAPERFLOW_EMBED_MODEL") or DEFAULT_EMBED_MODEL).strip()


def expected_dim() -> int | None:
    raw = (os.environ.get("PAPERFLOW_EMBED_DIM") or "").strip()
    return int(raw) if raw.isdigit() else None


def _collection(store: Any = None):  # noqa: ANN202
    if store is None:
        from app.rag.vector_store import get_vector_store

        # 只读访问：不让"查看状态"触发元数据补齐（补齐是显式的写操作）
        store = get_vector_store(ensure_metadata=False)
    collection = getattr(store, "_collection", None)
    if collection is None:
        raise RuntimeError("无法访问 Chroma collection（langchain_chroma 版本不兼容）")
    return collection


def _meta_dict(collection: Any) -> dict[str, Any]:
    metadata = getattr(collection, "metadata", None) or {}
    return dict(metadata)


def _detect_dim(collection: Any) -> int | None:
    """从已存在的向量读取维度（不调用 embedding 模型）。"""
    try:
        payload = collection.get(limit=1, include=["embeddings"])
    except Exception:
        return None
    embeddings = payload.get("embeddings")
    if embeddings is None or len(embeddings) == 0:
        return None
    first = embeddings[0]
    try:
        return len(first)
    except TypeError:
        return None


def describe(store: Any = None) -> dict[str, Any]:
    """只读诊断：当前配置 vs 集合记录。"""
    collection = _collection(store)
    meta = _meta_dict(collection)
    count = collection.count()
    recorded_model = str(meta.get("embedding_model") or "") or None
    recorded_dim = meta.get("embedding_dim")
    try:
        recorded_dim = int(recorded_dim) if recorded_dim is not None else None
    except (TypeError, ValueError):
        recorded_dim = None
    detected_dim = _detect_dim(collection)
    current_model = model_name()
    current_dim = expected_dim() or detected_dim

    reasons: list[str] = []
    if recorded_model and recorded_model != current_model:
        reasons.append(f"集合由 {recorded_model} 建立，当前配置为 {current_model}")
    if recorded_dim and current_dim and recorded_dim != current_dim:
        reasons.append(f"集合维度 {recorded_dim}，当前维度 {current_dim}")
    if recorded_model is None:
        reasons.append("集合缺少 embedding 模型记录（可安全补齐）")

    return {
        "collection": getattr(collection, "name", DEFAULT_COLLECTION),
        "vectors": count,
        "current_model": current_model,
        "current_dim": current_dim,
        "recorded_model": recorded_model,
        "recorded_dim": recorded_dim,
        "detected_dim": detected_dim,
        "metadata_complete": bool(recorded_model and recorded_dim),
        "needs_reindex": bool(recorded_model and recorded_model != current_model)
        or bool(recorded_dim and current_dim and recorded_dim != current_dim),
        "reasons": reasons,
    }


def ensure_metadata(store: Any = None) -> dict[str, Any]:
    """补齐集合元数据（幂等、非破坏）。

    - 只在缺失时写入；已有记录不覆盖（避免把真实来源改成当前配置）。
    - 维度优先从已有向量读取；没有向量时用环境变量或留空。
    """
    collection = _collection(store)
    meta = _meta_dict(collection)
    changed = False

    if not meta.get("embedding_model"):
        meta["embedding_model"] = model_name()
        changed = True
    if meta.get("embedding_dim") is None:
        dim = _detect_dim(collection) or expected_dim()
        if dim:
            meta["embedding_dim"] = int(dim)
            changed = True
    if meta.get("schema") is None:
        meta["schema"] = SCHEMA_VERSION
        changed = True

    if changed:
        collection.modify(metadata=meta)
    return meta


def ensure_once(store: Any = None) -> None:
    """进程内只补齐一次（供 ``get_vector_store`` 调用），失败不阻塞业务。"""
    global _init_done
    if _init_done:
        return
    with _init_lock:
        if _init_done:
            return
        try:
            ensure_metadata(store)
        except Exception:
            return
        _init_done = True


def guard_write(store: Any = None) -> None:
    """写入前守卫：模型或维度不一致时拒绝写入（**不清库**）。"""
    info = describe(store)
    if info["recorded_model"] and info["recorded_model"] != info["current_model"]:
        raise EmbeddingMismatch(
            "向量集合由其他 embedding 模型建立，拒绝写入以避免混维。"
            "请用当前模型重建索引（POST /api/v1/papers/{paper_id}/reindex）。",
            expected={"model": info["current_model"], "dim": info["current_dim"]},
            actual={"model": info["recorded_model"], "dim": info["recorded_dim"]},
        )
    if (
        info["recorded_dim"]
        and info["current_dim"]
        and info["recorded_dim"] != info["current_dim"]
    ):
        raise EmbeddingMismatch(
            "当前 embedding 维度与集合记录不一致，拒绝写入。",
            expected={"model": info["current_model"], "dim": info["current_dim"]},
            actual={"model": info["recorded_model"], "dim": info["recorded_dim"]},
        )


def reset_cache() -> None:
    """测试用：允许再次执行一次元数据补齐。"""
    global _init_done
    _init_done = False


__all__ = [
    "DEFAULT_EMBED_MODEL",
    "EmbeddingMismatch",
    "describe",
    "ensure_metadata",
    "ensure_once",
    "expected_dim",
    "guard_write",
    "model_name",
    "reset_cache",
]
