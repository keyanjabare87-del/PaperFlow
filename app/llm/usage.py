"""统一资源成本统计（Phase 5）。

设计：
- :class:`UsageTracker` 进程级单例；:func:`OllamaClient._post` 每次真实推理后自动记账。
- ``task_id`` 用 :class:`contextvars.ContextVar` 传播：后台任务由 TaskManager 设置，
  HTTP 请求由 FastAPI 中间件设置；本地 CLI 默认 ``"-"``。
- 本地模型**不伪造货币成本**：``estimated_cost`` 恒为 None，
  成本以 input/output tokens、调用次数、推理秒数与资源采样表达。
- 落盘：``data/api/usage.jsonl``（一行一次调用，滚动无上限，供离线分析）。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.discovery.config import PROJECT_ROOT, load_env_file

load_env_file()

#: 当前任务上下文（TaskManager / API 中间件设置；CLI 为 "-"）
current_task_id: ContextVar[str] = ContextVar("paperflow_task_id", default="-")
#: 当前调用方标签（analysis / classification / qa / intent / comparison / deep_reading …）
current_caller: ContextVar[str] = ContextVar("paperflow_caller", default="-")

_USAGE_DIR = PROJECT_ROOT / "data" / "api"
_USAGE_FILE = _USAGE_DIR / "usage.jsonl"
_RING_MAX = 2000


def new_request_id() -> str:
    return f"req-{uuid.uuid4().hex[:8]}"


class UsageTracker:
    """线程安全的推理用量账本。"""

    def __init__(self, path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._path = Path(path) if path else _USAGE_FILE
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        *,
        model: str,
        prompt_tokens: int | None,
        output_tokens: int | None,
        duration_s: float,
        task_id: str | None = None,
        caller: str | None = None,
        cache_hit: bool = False,
        resources: dict[str, Any] | None = None,
        provider: str = "",
        config_id: str | None = None,
        task_type: str | None = None,
    ) -> None:
        task_id = task_id if task_id is not None else current_task_id.get()
        caller = caller if caller is not None else current_caller.get()
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "task_id": task_id,
            "caller": caller,
            "task_type": task_type or caller,
            "provider": provider,
            "config_id": config_id,
            "model": model,
            "input_tokens": prompt_tokens,
            "output_tokens": output_tokens,
            "duration_s": round(duration_s, 3),
            "cache_hit": cache_hit,
            "estimated_cost": None,  # 本地模型不伪造货币成本
            "resources": resources or {},
        }
        with self._lock:
            self._records.append(record)
            if len(self._records) > _RING_MAX:
                self._records = self._records[-_RING_MAX:]
            try:
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            except OSError:
                pass  # 统计失败不影响业务

    # ---------------------------- 查询 ---------------------------- #

    def task_usage(self, task_id: str) -> dict[str, Any]:
        """聚合单个任务的用量（供任务结果 / API 返回）。"""
        with self._lock:
            rows = [r for r in self._records if r.get("task_id") == task_id]
        return self._aggregate(rows)

    def summary(self, limit: int = 20) -> dict[str, Any]:
        with self._lock:
            rows = list(self._records)
        by_task: dict[str, int] = {}
        for row in rows[-limit:]:
            by_task[row["task_id"]] = by_task.get(row["task_id"], 0) + 1
        return {"totals": self._aggregate(rows), "recent_tasks": by_task}

    def config_usage(self, config_id: str, limit: int = 200) -> dict[str, Any]:
        """单个模型配置的调用聚合 + 最近调用明细（**不含提示词/论文内容**）。"""
        with self._lock:
            rows = [r for r in self._records if r.get("config_id") == config_id]
        recent = [
            {
                "ts": row.get("ts"),
                "task_id": row.get("task_id"),
                "task_type": row.get("task_type"),
                "model": row.get("model"),
                "provider": row.get("provider"),
                "input_tokens": row.get("input_tokens"),
                "output_tokens": row.get("output_tokens"),
                "duration_s": row.get("duration_s"),
                "cache_hit": row.get("cache_hit"),
                "error": bool((row.get("resources") or {}).get("error")),
            }
            for row in rows[-limit:]
        ]
        return {"totals": self._aggregate(rows), "recent": recent}

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = list(self._records[-limit:])
        return [
            {
                "ts": row.get("ts"),
                "task_id": row.get("task_id"),
                "task_type": row.get("task_type"),
                "provider": row.get("provider"),
                "config_id": row.get("config_id"),
                "model": row.get("model"),
                "input_tokens": row.get("input_tokens"),
                "output_tokens": row.get("output_tokens"),
                "duration_s": row.get("duration_s"),
                "cache_hit": row.get("cache_hit"),
                "error": bool((row.get("resources") or {}).get("error")),
            }
            for row in rows
        ]

    @staticmethod
    def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
        input_tokens = sum(r["input_tokens"] or 0 for r in rows)
        output_tokens = sum(r["output_tokens"] or 0 for r in rows)
        llm_seconds = round(sum(r["duration_s"] or 0 for r in rows), 3)
        cache_hits = sum(1 for r in rows if r.get("cache_hit"))
        by_model: dict[str, dict[str, Any]] = {}
        by_provider: dict[str, dict[str, Any]] = {}
        by_config: dict[str, dict[str, Any]] = {}
        by_task_type: dict[str, int] = {}
        for row in rows:
            bucket = by_model.setdefault(
                row["model"], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "seconds": 0.0}
            )
            bucket["calls"] += 1
            bucket["input_tokens"] += row["input_tokens"] or 0
            bucket["output_tokens"] += row["output_tokens"] or 0
            bucket["seconds"] = round(bucket["seconds"] + (row["duration_s"] or 0), 3)

            provider = row.get("provider") or "unknown"
            provider_bucket = by_provider.setdefault(
                provider, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "seconds": 0.0}
            )
            provider_bucket["calls"] += 1
            provider_bucket["input_tokens"] += row["input_tokens"] or 0
            provider_bucket["output_tokens"] += row["output_tokens"] or 0
            provider_bucket["seconds"] = round(
                provider_bucket["seconds"] + (row["duration_s"] or 0), 3
            )

            config_id = row.get("config_id") or "-"
            config_bucket = by_config.setdefault(
                config_id, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "seconds": 0.0}
            )
            config_bucket["calls"] += 1
            config_bucket["input_tokens"] += row["input_tokens"] or 0
            config_bucket["output_tokens"] += row["output_tokens"] or 0
            config_bucket["seconds"] = round(
                config_bucket["seconds"] + (row["duration_s"] or 0), 3
            )

            task_type = row.get("task_type") or row.get("caller") or "-"
            by_task_type[task_type] = by_task_type.get(task_type, 0) + 1
        return {
            "model_call_count": len(rows),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "llm_seconds": llm_seconds,
            "cache_hit_count": cache_hits,
            "estimated_cost": None,
            "by_model": by_model,
            "by_provider": by_provider,
            "by_config": by_config,
            "by_task_type": by_task_type,
        }


tracker = UsageTracker()


def reset_task_id(token: Any) -> None:
    """恢复上下文（配合 ``current_task_id.set`` 的 token 使用）。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class _Timer:
    """简易计时上下文（供调用点测量 duration）。"""

    def __init__(self) -> None:
        self.started = time.perf_counter()

    def elapsed(self) -> float:
        return time.perf_counter() - self.started


__all__ = [
    "UsageTracker",
    "tracker",
    "current_task_id",
    "current_caller",
    "new_request_id",
    "now_iso",
    "_Timer",
    "time",
]
