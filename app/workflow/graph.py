"""工作流图：把 8 个节点连成一条带条件分支的流水线。

图结构（方括号内为路由判定）：::

    START
      └─ parse_query                     理解需求（Qwen + 规则兜底）
           └─ search_papers              召回 → 去重 → 筛选 → 排序（一次调用完成）
                ├─[无候选 / 只检索]────────────────────────┐
                ├─[需人工确认]─ review_candidates ─┤        │
                │                    ├─[驳回]──────────────┤
                │                    └─[通过]─┐            │
                └─[免确认]───────────────────┴─ download_papers
                                                     ├─[只下载 / 无可下]──┐
                                                     └─[有可用文件]─ analyze_papers
                                                                  ├─[全失败]──┤
                                                                  └─[有结果]─ classify_papers
                                                                                └─ save_to_library
                                                                                      └─ generate_summary → END

三条"提前收尾"的边都指向 ``generate_summary`` 而不是 END：任何一次运行都必须
留下可读的结论（为什么没继续、失败在哪一步），否则中断后无法复盘。
"""

from __future__ import annotations

from typing import Any, Callable

from langgraph.graph import END, START, StateGraph

from .config import MODE_DOWNLOAD, MODE_SEARCH, WorkflowOptions
from .nodes import UNSET, build_nodes
from .state import (
    STAGE_ANALYZE,
    STAGE_CLASSIFY,
    STAGE_DOWNLOAD,
    STAGE_PARSE_QUERY,
    STAGE_REVIEW,
    STAGE_SAVE,
    STAGE_SEARCH,
    STAGE_SUMMARY,
    WorkflowState,
)

#: 下载结果中表示"本地已有可用 PDF"的状态
_USABLE_DOWNLOAD_STATUS = "downloaded"


# --------------------------------------------------------------------------- #
# 路由
# --------------------------------------------------------------------------- #


def route_after_search(state: WorkflowState) -> str:
    """检索之后：直接收尾、进入人工确认，还是直接下载。"""
    options = WorkflowOptions.from_dict(state.get("options"))
    if not state.get("candidate_papers"):
        return STAGE_SUMMARY
    if options.mode == MODE_SEARCH:
        # 只检索模式没有下游动作，此时让人工确认没有意义
        return STAGE_SUMMARY
    if options.require_review:
        return STAGE_REVIEW
    return STAGE_DOWNLOAD


def route_after_review(state: WorkflowState) -> str:
    decision = (state.get("review_decision") or {}).get("decision")
    if decision == "approve" and state.get("candidate_papers"):
        return STAGE_DOWNLOAD
    return STAGE_SUMMARY


def route_after_download(state: WorkflowState) -> str:
    options = WorkflowOptions.from_dict(state.get("options"))
    if options.mode == MODE_DOWNLOAD:
        return STAGE_SUMMARY
    usable = [
        item
        for item in state.get("downloaded_papers") or []
        if item.get("status") == _USABLE_DOWNLOAD_STATUS
    ]
    return STAGE_ANALYZE if usable else STAGE_SUMMARY


def route_after_analyze(state: WorkflowState) -> str:
    return STAGE_CLASSIFY if state.get("analyzed_papers") else STAGE_SUMMARY


def route_after_classify(state: WorkflowState) -> str:
    return STAGE_SAVE if state.get("classified_papers") else STAGE_SUMMARY


# --------------------------------------------------------------------------- #
# 构图
# --------------------------------------------------------------------------- #


def build_workflow_graph(
    services: Any,
    *,
    checkpointer: Any = None,
    intent_client: Any = UNSET,
    on_event: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> Any:
    """编译工作流图。

    Args:
        services: :class:`~app.workflow.services.ServiceBundle`。
        checkpointer: LangGraph 检查点后端。**需要人工确认或断点续跑时必须提供**
            （``SqliteSaver`` / ``InMemorySaver``）。为 None 时图仍可运行，
            但 ``interrupt`` 无法暂停（LangGraph 会直接报错），因此调用方
            在启用 ``require_review`` 时应确保传入。
        intent_client: 意图解析用的模型客户端，语义同 :func:`build_nodes`。
        on_event: 进度回调。
        should_cancel: 协作式取消检查（节点边界生效）。
    """
    nodes = build_nodes(
        services,
        intent_client=intent_client,
        on_event=on_event,
        should_cancel=should_cancel,
    )

    builder = StateGraph(WorkflowState)
    for name, node in nodes.items():
        builder.add_node(name, node)

    builder.add_edge(START, STAGE_PARSE_QUERY)
    builder.add_edge(STAGE_PARSE_QUERY, STAGE_SEARCH)

    builder.add_conditional_edges(
        STAGE_SEARCH,
        route_after_search,
        {
            STAGE_REVIEW: STAGE_REVIEW,
            STAGE_DOWNLOAD: STAGE_DOWNLOAD,
            STAGE_SUMMARY: STAGE_SUMMARY,
        },
    )

    builder.add_conditional_edges(
        STAGE_REVIEW,
        route_after_review,
        {
            STAGE_DOWNLOAD: STAGE_DOWNLOAD,
            STAGE_SUMMARY: STAGE_SUMMARY,
        },
    )

    builder.add_conditional_edges(
        STAGE_DOWNLOAD,
        route_after_download,
        {
            STAGE_ANALYZE: STAGE_ANALYZE,
            STAGE_SUMMARY: STAGE_SUMMARY,
        },
    )

    builder.add_conditional_edges(
        STAGE_ANALYZE,
        route_after_analyze,
        {
            STAGE_CLASSIFY: STAGE_CLASSIFY,
            STAGE_SUMMARY: STAGE_SUMMARY,
        },
    )

    builder.add_conditional_edges(
        STAGE_CLASSIFY,
        route_after_classify,
        {
            STAGE_SAVE: STAGE_SAVE,
            STAGE_SUMMARY: STAGE_SUMMARY,
        },
    )

    builder.add_edge(STAGE_SAVE, STAGE_SUMMARY)
    builder.add_edge(STAGE_SUMMARY, END)

    return builder.compile(checkpointer=checkpointer)


def graph_overview() -> list[dict[str, str]]:
    """返回节点清单（供 CLI ``--graph`` 展示，避免用户去读源码）。"""
    from .state import STAGE_LABELS

    return [
        {"node": name, "label": STAGE_LABELS.get(name, name)}
        for name in (
            STAGE_PARSE_QUERY,
            STAGE_SEARCH,
            STAGE_REVIEW,
            STAGE_DOWNLOAD,
            STAGE_ANALYZE,
            STAGE_CLASSIFY,
            STAGE_SAVE,
            STAGE_SUMMARY,
        )
    ]
