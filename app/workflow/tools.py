"""把工作流封装成 Tool Calling Agent 可调用的工具。

分层职责（对应需求「Qwen 选工具，Python 跑业务」）：

- **Qwen**：理解用户说了什么、要不要走完整流程、数量上限多少；
- **本模块暴露的工具**：只接收"已经结构化的意图"（自然语言 + 少量枚举参数），
  内部仍然交给 :func:`build_workflow_graph` 执行；
- **业务服务**：四阶段的真实实现，与本模块无耦合。

重要限制（必须知道，否则会踩坑）：

1. Agent 场景没有人在环，工具默认 ``require_review=False``，不产生 interrupt；
2. **本模块不能挂到现有 agent 图上**，因为 ``app/tools/paper_tools.py`` 目前有两个
   已知缺陷（Phase 0 审计记录）：
   - ``list_papers`` 名字被 ``@tool`` 重复绑定，``list_knowledge_papers`` 调用必抛
     ``TypeError``；
   - 导入该模块会初始化 Chroma 连接，直接触碰生产向量库。

   因此这里只提供**工具封装**，接入动作留到修完上述两个问题之后再做。
"""

from __future__ import annotations

import json
from typing import Any

from .config import MODE_FULL, MODE_SEARCH, WorkflowOptions
from .graph import build_workflow_graph
from .nodes import UNSET
from .state import initial_state


def _summarize(result: dict[str, Any], thread_id: str) -> str:
    summary = result.get("execution_summary") or {}
    if not summary:
        return json.dumps(
            {"thread_id": thread_id, "ok": False, "message": "工作流未生成摘要", "stage_status": result.get("stage_status", {})},
            ensure_ascii=False,
        )
    payload = {
        "thread_id": thread_id,
        "ok": bool(summary.get("counts", {}).get("candidates")),
        "headline": summary.get("headline"),
        "topic": summary.get("topic"),
        "mode": summary.get("mode"),
        "counts": summary.get("counts"),
        "report": summary.get("report_path"),
        "candidates": [
            {
                "paper_id": paper.get("paper_id"),
                "title": (paper.get("title") or "")[:120],
                "year": paper.get("year"),
                "sources": paper.get("sources"),
            }
            for paper in (result.get("candidate_papers") or [])[:10]
        ],
        "failures": (summary.get("failures") or [])[:5],
    }
    if summary.get("mode") == MODE_FULL:
        payload["library"] = [
            {
                "paper_id": entry.get("paper_id"),
                "title": (entry.get("title") or "")[:120],
                "category": entry.get("category"),
                "confidence": entry.get("confidence"),
            }
            for entry in (result.get("library_entries") or [])[:10]
        ]
    return json.dumps(payload, ensure_ascii=False)


def build_workflow_tools(
    services: Any,
    *,
    intent_client: Any = UNSET,
    thread_prefix: str = "agent",
) -> list[Any]:
    """构造供 Agent 调用的工具列表。

    Args:
        services: :class:`~app.workflow.services.ServiceBundle`。
        intent_client: 意图解析客户端，语义同 :func:`build_nodes`。
        thread_prefix: 线程 ID 前缀（便于在检查点与运行记录里区分来源）。
    """
    from langchain_core.tools import StructuredTool

    order = {"counter": 0}

    def _thread_id(kind: str) -> str:
        from datetime import datetime

        order["counter"] += 1
        return f"{thread_prefix}-{kind}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{order['counter']}"

    def _run(query: str, mode: str, limit: int, auto_approve: bool) -> str:
        options = WorkflowOptions(
            mode=mode,
            require_review=not auto_approve,
            max_candidates=max(1, int(limit)),
        )
        # 无检查点：工具场景不产生 interrupt（require_review 已按 auto_approve 设定），
        # 传入 None 可以让调用方不必承受 sqlite 文件的额外开销。
        graph = build_workflow_graph(services, checkpointer=None, intent_client=intent_client)
        thread_id = _thread_id(mode)
        config = {"configurable": {"thread_id": thread_id}}
        result = graph.invoke(initial_state(query, options.to_dict()), config)
        return _summarize(result, thread_id)

    def search_only(query: str, limit: int = 10) -> str:
        """检索论文并返回候选列表，不下载、不解析。

        适用于用户只想"看看有哪些论文"的场景。

        Args:
            query: 自然语言检索需求，例如「2024 年多模态对齐的论文」。
            limit: 候选数量上限，1~100。
        """
        return _run(query, MODE_SEARCH, limit, auto_approve=True)

    def full_pipeline(query: str, limit: int = 5) -> str:
        """完整流程：检索 → 下载开放 PDF → 解析分析 → 分类 → 入库。

        耗时较长（每篇论文的结构化分析需要调用本地模型），limit 建议不超过 5。
        若候选需要人工确认，请改用命令行 ``run_workflow``。

        Args:
            query: 自然语言检索需求。
            limit: 处理的论文数量上限，1~20。
        """
        return _run(query, MODE_FULL, limit, auto_approve=True)

    return [
        StructuredTool.from_function(
            func=search_only,
            name="paperflow_search",
            description=(
                "搜索学术论文并返回候选列表（只检索，不下载）。"
                "支持自然语言，例如「2023-2026 年多模态对齐的高质量论文」。"
            ),
        ),
        StructuredTool.from_function(
            func=full_pipeline,
            name="paperflow_ingest",
            description=(
                "在本地文献库中新增论文：检索 → 下载开放获取 PDF → 解析 → 分类 → 入库。"
                "耗时较长，单次建议不超过 5 篇。"
            ),
        ),
    ]
