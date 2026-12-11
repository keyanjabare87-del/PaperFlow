"""统一 Tool Registry：包装现有 17 个工具，补齐执行元数据。

不重新实现工具，只声明元数据：
- name / description / input_schema / handler → 来自现有 StructuredTool
- permission / side_effect / idempotency_policy → 来自 research 层白名单语义
- timeout / retry_policy → 声明式默认值

Agent 只能选择注册表中的工具；注册表是 ALLOWED_TOOLS 的唯一来源。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.research.planning import ALLOWED_TOOLS, HIGH_COST_TOOLS, SIDE_EFFECT_TOOLS

DEFAULT_TIMEOUT_S = 60.0
NETWORK_TIMEOUT_S = 90.0


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Any
    timeout: float
    retry_policy: str
    permission: str
    side_effect: bool
    idempotency_policy: str
    tags: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description[:400],
            "input_schema": self.input_schema,
            "timeout": self.timeout,
            "retry_policy": self.retry_policy,
            "permission": self.permission,
            "side_effect": self.side_effect,
            "idempotency_policy": self.idempotency_policy,
            "tags": list(self.tags),
        }


_NETWORK_TOOLS = {"search_papers_online", "download_selected_papers", "import_local_folder_confirmed"}
_READ_TOOLS = {
    "list_papers", "get_paper_details", "rag_paper_qa", "summarize_paper", "classify_paper",
    "check_ccf_rank", "check_sci_quartile", "list_ccf_catalog", "get_task_status",
}


def _metadata(name: str) -> tuple[float, str, str, bool, str, tuple[str, ...]]:
    side_effect = name in SIDE_EFFECT_TOOLS
    high_cost = name in HIGH_COST_TOOLS
    timeout = NETWORK_TIMEOUT_S if name in _NETWORK_TOOLS else DEFAULT_TIMEOUT_S
    permission = "confirm" if side_effect or high_cost else "read"
    retry = "bounded:2" if name in _NETWORK_TOOLS else "none"
    idempotency = "safe" if name in _READ_TOOLS else ("confirm_required" if side_effect else "best_effort")
    tags = ()
    if side_effect:
        tags = ("side_effect",)
    elif high_cost:
        tags = ("high_cost",)
    return timeout, retry, permission, side_effect, idempotency, tags


class ToolRegistry:
    def __init__(self, tools: dict[str, Any] | None = None) -> None:
        if tools is None:
            from app.tools.paper_tools import TOOLS

            tools = {tool.name: tool for tool in TOOLS}
        self._tools = tools
        self._specs: dict[str, ToolSpec] = {}
        for name in sorted(ALLOWED_TOOLS):
            tool = tools.get(name)
            if tool is None:
                continue
            timeout, retry, permission, side_effect, idempotency, tags = _metadata(name)
            self._specs[name] = ToolSpec(
                name=name,
                description=str(getattr(tool, "description", "") or ""),
                input_schema=dict(getattr(tool, "args", {}) or {}),
                handler=tool,
                timeout=timeout,
                retry_policy=retry,
                permission=permission,
                side_effect=side_effect,
                idempotency_policy=idempotency,
                tags=tags,
            )

    def names(self) -> list[str]:
        return sorted(self._specs)

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def describe(self) -> list[dict[str, Any]]:
        return [spec.to_dict() for spec in self._specs.values()]


__all__ = ["ToolRegistry", "ToolSpec"]
