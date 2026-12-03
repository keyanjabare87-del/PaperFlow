"""工作流统一状态。

字段与需求的 9 项一一对应，另外加了 3 类**编排必需**的伴随信息：

``options``
    运行选项。路由函数要靠它决定「检索完就结束」还是「继续下载」，
    所以它必须进状态，不能只放在闭包里——否则同一张图无法跑不同模式。
``stage_status``
    每个阶段的执行状态（ok / failed / skipped / paused + 起止时间 + 明细）。
    这是「记录每个阶段执行状态」的落点，也是断点续跑时判断
    "上次走到哪、为什么停"的唯一依据。
``failed_papers``
    跨阶段累积的失败明细（带 stage 字段）。用 ``operator.add`` 做 reducer，
    因为多个节点都会往里追加，普通 list 会被后写的节点覆盖。

**为什么不把逐篇结果拆成多个 list**：``downloaded/analyzed/classified``
三份列表的语义是"该阶段成功产出的论文"，它们之间是递进关系而非并行分支，
拆开只会让调用方自己再 join 一遍。篇级对应关系靠 ``paper_id`` 保留。
"""

from __future__ import annotations

import operator
import time
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict

# --------------------------------------------------------------------------- #
# 阶段名（同时是图节点名，避免两套命名互相映射）
# --------------------------------------------------------------------------- #

STAGE_PARSE_QUERY = "parse_query"
STAGE_SEARCH = "search_papers"
STAGE_REVIEW = "review_candidates"
STAGE_DOWNLOAD = "download_papers"
STAGE_ANALYZE = "analyze_papers"
STAGE_CLASSIFY = "classify_papers"
STAGE_SAVE = "save_to_library"
STAGE_SUMMARY = "generate_summary"

STAGES: tuple[str, ...] = (
    STAGE_PARSE_QUERY,
    STAGE_SEARCH,
    STAGE_REVIEW,
    STAGE_DOWNLOAD,
    STAGE_ANALYZE,
    STAGE_CLASSIFY,
    STAGE_SAVE,
    STAGE_SUMMARY,
)

STAGE_LABELS: dict[str, str] = {
    STAGE_PARSE_QUERY: "理解需求",
    STAGE_SEARCH: "检索与筛选",
    STAGE_REVIEW: "人工确认",
    STAGE_DOWNLOAD: "下载 PDF",
    STAGE_ANALYZE: "解析与结构化",
    STAGE_CLASSIFY: "分类打标",
    STAGE_SAVE: "入库校验",
    STAGE_SUMMARY: "生成总结",
}

# 阶段状态取值
STATUS_RUNNING = "running"
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_PAUSED = "paused"


# --------------------------------------------------------------------------- #
# Reducer
# --------------------------------------------------------------------------- #


def merge_dict(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    """浅合并：后写覆盖同键，其余保留。

    阶段状态必须合并而不是覆盖，否则 ``generate_summary`` 只能看到最后一个
    阶段的记录，前面 7 个阶段"执行过没有"就无从查起。
    """
    return {**(left or {}), **(right or {})}


class WorkflowState(TypedDict, total=False):
    """工作流状态。所有键都允许缺席，节点返回部分更新即可。"""

    # ---------------------------- 输入 ---------------------------- #
    #: 用户原始输入（自然语言）
    user_query: str
    #: 运行选项快照（WorkflowOptions.to_dict()）
    options: dict[str, Any]

    # ---------------------------- 阶段 1：理解 ---------------------------- #
    #: 结构化检索参数（SearchQuery.describe() + 意图附加信息）
    search_parameters: dict[str, Any]
    #: 意图解析的说明与降级提示（如"未翻译为英文"）
    intent_notes: list[str]

    # ---------------------------- 阶段 2：检索 ---------------------------- #
    #: 检索统计（各源条数、去重/筛选计数、错误）
    search_results: dict[str, Any]
    #: 候选论文（PaperMetadata.to_dict() 列表）
    candidate_papers: list[dict[str, Any]]

    # ---------------------------- 阶段 2.5：人工确认 ---------------------------- #
    #: 人工确认结果 {decision, note, selected}
    review_decision: dict[str, Any]

    # ---------------------------- 阶段 3：下载 ---------------------------- #
    downloaded_papers: list[dict[str, Any]]

    # ---------------------------- 阶段 4：分析 ---------------------------- #
    analyzed_papers: list[dict[str, Any]]

    # ---------------------------- 阶段 5：分类 ---------------------------- #
    classified_papers: list[dict[str, Any]]

    # ---------------------------- 失败明细（跨阶段累积） ---------------------------- #
    failed_papers: Annotated[list[dict[str, Any]], operator.add]

    # ---------------------------- 阶段 6：入库 ---------------------------- #
    library_entries: list[dict[str, Any]]
    #: 向量索引失败明细（索引失败不等于入库失败，元数据仍然保留）
    index_failures: list[dict[str, Any]]

    # ---------------------------- 收尾 ---------------------------- #
    execution_summary: dict[str, Any]
    #: 阶段状态，按阶段名累积
    stage_status: Annotated[dict[str, Any], merge_dict]
    #: 最后执行的阶段（便于 --status 一眼看出停在哪）
    current_stage: str
    started_at: str


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def initial_state(user_query: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
    """构造完整初始状态。

    必须把每个键都显式写出来：带 reducer 的键若缺席，LangGraph 会把它当作
    "没有输入"，某些版本下会退化成覆盖语义，导致阶段状态只剩最后一条。
    """
    return {
        "user_query": user_query,
        "options": dict(options or {}),
        "search_parameters": {},
        "intent_notes": [],
        "search_results": {},
        "candidate_papers": [],
        "review_decision": {},
        "downloaded_papers": [],
        "analyzed_papers": [],
        "classified_papers": [],
        "failed_papers": [],
        "library_entries": [],
        "index_failures": [],
        "execution_summary": {},
        "stage_status": {},
        "current_stage": "",
        "started_at": now_iso(),
    }


class WorkflowCancelled(RuntimeError):
    """协作式取消：在节点边界主动中止（由 API 层映射为任务 cancelled）。"""


class StageTimer:
    """记录单个阶段的耗时与状态，返回可直接并入状态的字典。"""

    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.started_at = now_iso()
        self._clock = time.monotonic()

    @property
    def elapsed(self) -> float:
        return round(time.monotonic() - self._clock, 2)

    def _entry(self, status: str, **detail: Any) -> dict[str, Any]:
        return {
            "status": status,
            "label": STAGE_LABELS.get(self.stage, self.stage),
            "started_at": self.started_at,
            "finished_at": now_iso(),
            "seconds": self.elapsed,
            "detail": detail,
        }

    def ok(self, **detail: Any) -> dict[str, Any]:
        return {
            "stage_status": {self.stage: self._entry(STATUS_OK, **detail)},
            "current_stage": self.stage,
        }

    def failed(self, error: str, **detail: Any) -> dict[str, Any]:
        return {
            "stage_status": {self.stage: self._entry(STATUS_FAILED, error=error, **detail)},
            "current_stage": self.stage,
        }

    def skipped(self, reason: str, **detail: Any) -> dict[str, Any]:
        return {
            "stage_status": {self.stage: self._entry(STATUS_SKIPPED, reason=reason, **detail)},
            "current_stage": self.stage,
        }

    def paused(self, **detail: Any) -> dict[str, Any]:
        return {
            "stage_status": {self.stage: self._entry(STATUS_PAUSED, **detail)},
            "current_stage": self.stage,
        }


def failure(stage: str, paper_id: str | None, title: str, reason: str) -> dict[str, Any]:
    """构造一条失败明细（统一结构，便于汇总时按阶段分组）。"""
    return {
        "stage": stage,
        "stage_label": STAGE_LABELS.get(stage, stage),
        "paper_id": paper_id or "",
        "title": title or "",
        "reason": (reason or "").strip()[:500],
    }
