"""进程级资源采样（Phase 5）：CPU / RAM / GPU（best-effort，不抛异常）。

- CPU/RAM：psutil（环境已装）。
- GPU：优先 pynvml；未装时用 `nvidia-smi --query-gpu`（本机 RTX 3060 Laptop 可用），
  结果缓存 2s 避免频繁起子进程。
- 任何失败都返回 None，不阻塞业务。
"""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any

try:  # psutil 为可选依赖（本环境已装）
    import psutil
except Exception:  # pragma: no cover
    psutil = None  # type: ignore[assignment]

_gpu_cache: dict[str, Any] = {}
_gpu_lock = threading.Lock()
_GPU_TTL = 2.0


def _gpu_via_smi() -> dict[str, Any] | None:
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode != 0:
            return None
        parts = [p.strip() for p in out.stdout.strip().splitlines()[0].split(",")]
        if len(parts) < 4:
            return None
        return {
            "gpu_name": parts[0],
            "gpu_memory_used_mb": float(parts[1]),
            "gpu_memory_total_mb": float(parts[2]),
            "gpu_utilization_pct": float(parts[3]),
        }
    except Exception:
        return None


def snapshot() -> dict[str, Any]:
    """一次资源采样（供任务开始/结束与用量记录使用）。"""
    data: dict[str, Any] = {}
    if psutil is not None:
        try:
            data["cpu_count"] = psutil.cpu_count(logical=True)
            data["cpu_percent"] = psutil.cpu_percent(interval=None)
            mem = psutil.virtual_memory()
            data["ram_used_mb"] = round(mem.used / 1024 / 1024, 1)
            data["ram_percent"] = mem.percent
        except Exception:
            pass
    now = time.monotonic()
    with _gpu_lock:
        cached = dict(_gpu_cache) if _gpu_cache and now - _gpu_cache.get("_ts", 0) < _GPU_TTL else None
        if cached is None:
            fresh = _gpu_via_smi() or {}
            fresh["_ts"] = now
            _gpu_cache.clear()
            _gpu_cache.update(fresh)
            cached = dict(_gpu_cache)
    data.update({k: v for k, v in cached.items() if k != "_ts"})
    return data
