"""长期记忆管理接口：查看 / 删除。

Agent 的长期记忆此前**完全不可见、不可删**——错误记忆会持续影响对话，
用户既不知道它存在也无法纠正（BUG-35 / GAP-25）。

注意：``embedding`` 列是 JSON 向量，体积大且无展示价值，对外视图里剔除。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.api.dependencies import require_api_key
from app.api.errors import ApiError, ErrorCode

router = APIRouter(
    prefix="/api/v1/memory",
    tags=["memory"],
    dependencies=[Depends(require_api_key)],
)


def _memory_view(row: dict[str, Any]) -> dict[str, Any]:
    """对外视图：剔除 embedding 向量。"""
    return {
        "id": row.get("id"),
        "category": row.get("category"),
        "memory": row.get("memory"),
        "keywords": row.get("keywords"),
        "source": row.get("source"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


@router.get("")
def list_memories() -> dict:
    """列出全部长期记忆（按更新时间倒序）。"""
    from app.memory.store import get_all_memories, init_memory_db

    init_memory_db()
    items = [_memory_view(row) for row in get_all_memories()]
    return {"success": True, "data": {"items": items, "total": len(items)}, "message": ""}


@router.delete("/{memory_id}")
def remove_memory(memory_id: int) -> dict:
    """删除一条长期记忆（不可恢复）。"""
    from app.memory.store import delete_memory, get_all_memories, init_memory_db

    init_memory_db()
    if not any(int(row["id"]) == int(memory_id) for row in get_all_memories()):
        raise ApiError(ErrorCode.NOT_FOUND, f"记忆不存在：{memory_id}")
    delete_memory(int(memory_id))
    return {"success": True, "data": {"id": int(memory_id)}, "message": "已删除"}
