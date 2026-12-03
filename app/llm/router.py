"""模型路由（兼容层）。

历史
----
Phase 5 只有三层级路由（simple/medium/complex），``client_for`` 恒返回
``OllamaClient``，非 ollama 供应商直接抛 ``NotImplementedError``。

现在
----
真正的任务级路由在 :mod:`app.llm.model_router`（配置驱动，支持多供应商）。
本模块保留两个职责：

1. :meth:`ModelRouter.resolve` 仍按**环境变量**给出本地模型名——
   ``OllamaClient()`` 的默认模型来自这里，保证"本地客户端永远指向本地模型"，
   不会因为用户把云端设为默认而拿云端模型名去请求 Ollama。
2. :meth:`ModelRouter.client_for` 作为兼容入口，委托给任务级路由；
   新代码应直接调用 ``app.llm.model_router.get_model_router().client_for(task)``。

环境变量 ``PAPERFLOW_PROVIDER_COMPLEX`` 已弃用：供应商切换改由
``/api/v1/models`` 配置 + 设为默认/绑定任务完成，避免"改一个环境变量
就把所有流量切到云端"的隐式行为。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

from app.llm.base import LLMError

TierName = Literal["simple", "medium", "complex"]

#: tier → 任务类型的兼容映射（仅用于 client_for 的旧调用方）
_TIER_TO_TASK: dict[str, str | None] = {
    "simple": None,  # simple 是规则层，不应构造客户端
    "medium": "analysis",
    "complex": "qa",
}


@dataclass(frozen=True)
class ModelRoute:
    """一个任务层级的解析结果（本地模型名，不含云端配置）。"""

    tier: TierName
    provider: str = "ollama"
    model: str = "qwen3:4b"
    temperature: float = 0.2
    num_predict: int = 2560
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_local(self) -> bool:
        return self.provider == "ollama"


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


class ModelRouter:
    """层级 → 本地模型名；客户端构造委托给 :mod:`app.llm.model_router`。"""

    def __init__(self) -> None:
        medium_model = _env("PAPERFLOW_MODEL_MEDIUM", "qwen3:4b")
        complex_model = _env("PAPERFLOW_MODEL_COMPLEX", medium_model)
        self._routes: dict[TierName, ModelRoute] = {
            "simple": ModelRoute(
                tier="simple",
                provider="python-rules",
                model="",
                temperature=0.0,
                num_predict=0,
                notes=("规则实现，无模型调用",),
            ),
            "medium": ModelRoute(tier="medium", provider="ollama", model=medium_model),
            "complex": ModelRoute(tier="complex", provider="ollama", model=complex_model),
        }

    def client_for(self, tier: TierName, timeout: float = 300.0):
        """兼容入口：返回该层级对应任务的统一 Provider。

        - ``simple``：规则层不构造客户端，调用即报错（避免误以为有模型调用）。
        - ``medium`` / ``complex``：分别映射到 analysis / qa 任务配置；
          未绑定任务时使用全局默认模型（默认本地 qwen3:4b）。
        """
        if tier == "simple":
            raise LLMError(
                "simple 层由 Python 规则实现，不构造模型客户端", code="CONFIG_ERROR"
            )
        from app.llm.model_router import get_model_router

        return get_model_router().client_for(_TIER_TO_TASK.get(tier), timeout=timeout)

    def resolve(self, tier: TierName) -> ModelRoute:
        """返回本地模型名（供 ``OllamaClient`` 默认值使用）。"""
        route = self._routes[tier]
        if route.provider not in ("ollama", "python-rules"):
            # 理论上不会发生：本类已不再从 env 读取 provider。
            raise LLMError(
                f"供应商 {route.provider!r} 不能用于本地客户端", code="CONFIG_ERROR"
            )
        return route

    def describe(self) -> dict[str, dict[str, object]]:
        view: dict[str, dict[str, object]] = {
            tier: {"provider": r.provider, "model": r.model or "(python-rules)"}
            for tier, r in self._routes.items()
        }
        try:
            from app.llm.model_router import get_model_router

            effective = get_model_router().describe()
            default = effective.get("default") or {}
            view["effective"] = {
                "provider": default.get("provider", ""),
                "model": default.get("model_name", ""),
                "config_id": default.get("id", ""),
            }
        except Exception:
            view["effective"] = {"provider": "", "model": "", "config_id": ""}
        return view


@lru_cache(maxsize=1)
def get_router() -> ModelRouter:
    return ModelRouter()


__all__ = ["ModelRoute", "ModelRouter", "TierName", "get_router"]
