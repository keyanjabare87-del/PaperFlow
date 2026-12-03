"""API 服务门面（``app/api/services/api_service.py``）。

职责边界（Phase 2 硬性要求）：

- **不实现业务逻辑**：检索/下载/分析/分类/问答全部调用既有 Service；
- **单例持有重资源**：registry / 向量检索 / QA 客户端 / download 服务在进程内
  只构建一次（Phase 1 实测：反复构造 PaperManagementService 每次 129ms，
  冷启动 import 4–5.5s）；
- **长任务**：pipeline / download / analyze 交给 TaskManager，在后台线程跑
  既有 LangGraph 工作流（``build_services`` + ``build_workflow_graph``），
  不重写任何节点。
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from pathlib import Path
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, Callable

from app.api.config import ApiSettings
from app.api.errors import ApiError, ErrorCode, map_ollama_error
from app.api.task_manager import TaskContext, TaskManager
from app.api.task_store import TaskStore

#: pipeline 事件行的中文前缀 → 阶段名（对齐 workflow/state.py 的 STAGE_* 与
#: search_service 的 [n/6] 子步骤。Phase 6：阶段由真实 emit 更新，无虚假百分比）
_STAGE_MARKERS: tuple[tuple[str, str], ...] = (
    ("理解需求", "parse_query"),
    ("缓存", "search_papers"),
    ("检索", "search_papers"),
    ("[1/6]", "search_papers"),
    ("[2/6]", "search_papers"),
    ("[3/6]", "deduplicating"),
    ("[4/6]", "filtering"),
    ("[5/6]", "filtering"),
    ("[6/6]", "search_papers"),
    ("确认", "review_candidates"),
    ("下载", "download_papers"),
    ("解析", "analyzing"),  # workflow 的解析/结构化抽取在同一节点
    ("分类", "classify_papers"),
    ("入库", "save_to_library"),
    ("总结", "generate_summary"),
)

#: 阶段 → Dify 展示标签（双语）
STAGE_LABELS_EN: dict[str, str] = {
    "parse_query": "Understanding",
    "search_papers": "Searching",
    "deduplicating": "Deduplicating",
    "filtering": "Filtering",
    "review_candidates": "Review",
    "download_papers": "Downloading",
    "analyzing": "Analyzing",
    "parsing": "Parsing",
    "classify_papers": "Classifying",
    "save_to_library": "Saving",
    "generate_summary": "Completed (Summary)",
    "compare": "Comparing",
}

_EVENT_PREFIX = re.compile(r"^\[([^\]]+)\]")


def _stage_of(message: str) -> str:
    head_match = _EVENT_PREFIX.match(message or "")
    if not head_match:
        # 兼容无前缀行：按 [n/6] 子步骤正则
        m = re.search(r"\[(\d)/6\]", message or "")
        if m:
            step = m.group(1)
            return {"1": "search_papers", "2": "search_papers", "3": "deduplicating",
                    "4": "filtering", "5": "filtering", "6": "search_papers"}.get(step, "")
        return ""
    head = head_match.group(1)
    for marker, stage in _STAGE_MARKERS:
        if head.startswith(marker):
            return stage
    # search_service 的 [n/6] 子步骤：3=去重、4/5=筛选，其余归检索
    m = re.match(r"(\d)/6", head)
    if m:
        step = m.group(1)
        return {
            "1": "search_papers",
            "2": "search_papers",
            "3": "deduplicating",
            "4": "filtering",
            "5": "filtering",
            "6": "search_papers",
        }.get(step, "")
    return ""


def _new_task_id() -> str:
    return f"task-{uuid.uuid4().hex[:12]}"


class PaperFlowApi:
    """进程级单例：持有全部 Service 与 TaskManager。"""

    def __init__(self, settings: ApiSettings) -> None:
        self.settings = settings
        self._sync_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="paperflow-sync")
        self._build_lock = threading.Lock()
        self._built = False
        self._dashboard_lock = threading.Lock()
        self._dashboard_cache: tuple[float, dict[str, Any]] | None = None

        # ---- 单例（延迟到 initialize()， lifespan 中调用） ---- #
        self.registry: Any = None
        self.library: Any = None
        self.search_service: Any = None
        self.download: Any = None
        self.analysis: Any = None
        self.classification: Any = None
        self.qa_service: Any = None
        self.task_manager: TaskManager | None = None
        #: 多模型配置服务（独立 SQLite，不触碰论文库）
        self.model_configs: Any = None

    # ---------------------------- 生命周期 ---------------------------- #

    def initialize(self) -> None:
        """进程启动时构建全部重资源（一次）。"""
        with self._build_lock:
            if self._built:
                return

            from data.database.paper_registry import PaperRegistry

            from app.analysis.analysis_service import AnalysisService
            from app.assist.qa import QAService
            from app.classification.classification_service import ClassificationService
            from app.discovery.search_service import SearchService
            from app.download.download_service import DownloadService
            from app.library.library_service import LibraryService
            from app.llm.model_router import get_model_router
            from app.models.service import ModelConfigService

            self.registry = PaperRegistry()
            self.library = LibraryService()
            self.search_service = SearchService()
            self.download = DownloadService()
            self.analysis = AnalysisService()
            self.classification = ClassificationService()
            self.model_configs = ModelConfigService()
            # QA 客户端超时按 API 预算收紧（默认 300s 对 HTTP 交互太长）
            self.qa_service = QAService(
                client=get_model_router().client_for("qa", timeout=self.settings.qa_timeout)
            )

            store = TaskStore(self.settings.task_db)
            self.task_manager = TaskManager(
                store,
                max_workers=self.settings.task_workers,
                queue_max=self.settings.task_queue_max,
            )
            self.task_manager.recover_interrupted()
            self._built = True

    def shutdown(self) -> None:
        if self.task_manager is not None:
            self.task_manager.shutdown()
        self._sync_executor.shutdown(wait=False)

    # ---------------------------- 同步执行辅助 ---------------------------- #

    def _run_with_timeout(self, fn: Callable[[], Any], timeout: float, error_code: str, message: str) -> Any:
        future = self._sync_executor.submit(fn)
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError as exc:
            # 任务线程无法安全终止，只能放弃等待；结果丢弃
            future.cancel()
            raise ApiError(error_code, f"{message}（>{timeout:.0f}s）") from exc

    # ---------------------------- 搜索 ---------------------------- #

    def search(
        self,
        query: str,
        *,
        year_start: int | None = None,
        year_end: int | None = None,
        authors: list[str] | None = None,
        venue: str | None = None,
        limit: int = 8,
        sources: list[str] | None = None,
    ) -> dict[str, Any]:
        from app.discovery.schemas import SearchQuery

        search_query = SearchQuery(
            topic=query,
            year_from=year_start,
            year_to=year_end,
            authors=list(authors or []),
            venue=venue,
            limit=limit,
            sources=list(sources) if sources else None,
        )
        try:
            result = self._run_with_timeout(
                lambda: self.search_service.search(search_query, save=True),
                self.settings.search_timeout,
                ErrorCode.SEARCH_TIMEOUT,
                "检索超时",
            )
        except ValueError as exc:
            raise ApiError(ErrorCode.INVALID_PARAM, f"检索参数不合法：{exc}") from exc

        papers = [paper.to_dict() for paper in result.papers]
        if not papers and result.errors:
            raise ApiError(
                ErrorCode.SEARCH_SOURCE_FAILED,
                "所有检索源均失败",
                details={
                    "errors": [
                        {"source": e.source, "type": e.error_type, "message": e.message[:200]}
                        for e in result.errors
                    ]
                },
            )

        warnings = [
            {"source": e.source, "type": e.error_type, "retryable": e.retryable}
            for e in result.errors
        ]
        return {
            "results": papers,
            "total": len(papers),
            "search_id": result.run_id,
            "stats": {
                "raw_count": result.raw_count,
                "deduped_count": result.deduped_count,
                "merge_groups": len(result.merges),
                "elapsed_sources": [
                    {"source": s.source, "requests": s.requests_made, "seconds": s.elapsed_seconds}
                    for s in result.source_stats
                ],
            },
            "warnings": warnings,
        }

    # ---------------------------- 候选解析 ---------------------------- #

    def _resolve_candidates(self, search_id: str | None, paper_ids: list[str]) -> tuple[list[Any], list[str]]:
        """把候选 ID 解析成 PaperMetadata（供 DownloadService 使用）。"""
        wanted = [str(item) for item in paper_ids]
        found: dict[str, Any] = {}
        checked_runs: list[str] = []

        def scan(run_id: str) -> None:
            if run_id in checked_runs:
                return
            checked_runs.append(run_id)
            for paper in self.search_service.store.load_papers(run_id):
                if paper.paper_id in wanted and paper.paper_id not in found:
                    found[paper.paper_id] = paper

        if search_id:
            try:
                scan(search_id)
            except FileNotFoundError:
                raise ApiError(ErrorCode.INVALID_PARAM, f"search_id 不存在：{search_id}") from None
        else:
            for run in self.search_service.store.list_runs():
                scan(str(run.get("run_id") or ""))
                if len(found) == len(wanted):
                    break

        missing = [pid for pid in wanted if pid not in found]
        if not found:
            raise ApiError(
                ErrorCode.INVALID_PARAM,
                "未找到任何候选论文（请先调用 /search，并传入其返回的 paper_id）",
                details={"missing": missing, "checked_runs": checked_runs[:10]},
            )
        ordered = [found[pid] for pid in wanted if pid in found]
        return ordered, missing

    # ---------------------------- 任务提交 ---------------------------- #

    def submit_download(self, paper_ids: list[str], search_id: str | None, *, idempotency_key: str | None = None) -> dict[str, Any]:
        candidates, missing = self._resolve_candidates(search_id, paper_ids)
        params = {
            "search_id": search_id,
            "paper_ids": [p.paper_id for p in candidates],
            "missing_ids": missing,
        }
        return self.task_manager.submit(
            kind="download",
            idempotency_key=idempotency_key,
            params=params,
            runner=self._run_download,
        )

    def submit_pipeline(
        self,
        query: str,
        *,
        year_start: int | None,
        year_end: int | None,
        limit: int,
        auto_download: bool,
        auto_analyze: bool,
        auto_classify: bool,
        sources: list[str] | None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        from app.workflow.config import MODE_DOWNLOAD, MODE_FULL, MODE_SEARCH

        if auto_analyze and not auto_classify:
            raise ApiError(
                ErrorCode.INVALID_PARAM,
                "当前工作流不支持『分析但不分类』：分析完成后分类阶段必然执行。"
                "请将 auto_classify 设为 true，或把 auto_analyze 设为 false。",
            )
        if not auto_download and (auto_analyze or auto_classify):
            raise ApiError(
                ErrorCode.INVALID_PARAM,
                "auto_download=false 时不会产出 PDF，无法分析/分类；"
                "如需只检索请将 auto_analyze 与 auto_classify 也设为 false。",
            )
        if auto_download and not auto_analyze:
            mode = MODE_DOWNLOAD
        elif auto_download:
            mode = MODE_FULL
        else:
            mode = MODE_SEARCH

        params = {
            "query": query,
            "year_start": year_start,
            "year_end": year_end,
            "limit": limit,
            "mode": mode,
            "sources": sources or [],
            "auto_download": auto_download,
            "auto_analyze": auto_analyze,
            "auto_classify": auto_classify,
        }
        return self.task_manager.submit(
            kind="pipeline",
            idempotency_key=idempotency_key,
            params=params,
            runner=self._run_pipeline,
        )

    def submit_analyze(self, paper_id: str, *, idempotency_key: str | None = None) -> dict[str, Any]:
        if not self.registry.get_paper(paper_id):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        return self.task_manager.submit(
            kind="analyze",
            idempotency_key=idempotency_key,
            params={"paper_id": paper_id},
            runner=self._run_analyze,
        )

    def submit_reparse(self, paper_id: str, *, idempotency_key: str | None = None) -> dict[str, Any]:
        """重新解析（PDF → 页文本 → 结构化抽取），复用 LibraryService.reparse。"""
        if not self.registry.get_paper(paper_id):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        return self.task_manager.submit(
            kind="reparse",
            idempotency_key=idempotency_key,
            params={"paper_id": paper_id},
            runner=self._run_reparse,
        )

    def submit_reindex(self, paper_id: str, *, idempotency_key: str | None = None) -> dict[str, Any]:
        """重建向量索引（先清旧向量再写入；与自动索引的 ensure_indexed 不同）。"""
        if not self.registry.get_paper(paper_id):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        return self.task_manager.submit(
            kind="reindex",
            idempotency_key=idempotency_key,
            params={"paper_id": paper_id},
            runner=self._run_reindex,
        )

    def submit_reclassify(self, paper_id: str, *, idempotency_key: str | None = None) -> dict[str, Any]:
        """重新分类（跳过缓存强制重跑），复用 ClassificationService.classify。"""
        if not self.registry.get_paper(paper_id):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        return self.task_manager.submit(
            kind="reclassify",
            idempotency_key=idempotency_key,
            params={"paper_id": paper_id},
            runner=self._run_reclassify,
        )

    def submit_compare(
        self,
        paper_ids: list[str],
        *,
        use_llm: bool = True,
        model_config_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """多论文比较（异步任务）：复用 Comparer.collect/analyze + render_comparison。"""
        missing = [pid for pid in paper_ids if not self.registry.get_paper(pid)]
        if missing:
            raise ApiError(
                ErrorCode.PAPER_NOT_FOUND,
                f"以下论文不在库中：{', '.join(missing[:5])}",
                details={"missing": missing},
            )
        # 提前解析模型（显式 ID 非法时立即报错，而不是任务跑到一半才失败）
        if model_config_id:
            from app.llm.model_router import get_model_router

            get_model_router().resolve_config("comparison", config_id=model_config_id)
        return self.task_manager.submit(
            kind="compare",
            idempotency_key=idempotency_key,
            params={
                "paper_ids": list(paper_ids),
                "use_llm": bool(use_llm),
                "model_config_id": model_config_id,
            },
            runner=self._run_compare,
        )

    # ---------------------------- 任务查询 / 取消 / 恢复 ---------------------------- #

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self.task_manager.get(task_id)

    def list_tasks(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.task_manager.list(status=status, limit=limit)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        return self.task_manager.cancel(task_id)

    def resume_task(self, task_id: str) -> dict[str, Any]:
        return self.task_manager.resume(task_id, runner_factory=lambda row: self._run_pipeline)

    # ---------------------------- 任务执行体 ---------------------------- #

    def _run_pipeline(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：跑既有 LangGraph 工作流（不重写任何节点）。"""
        from langgraph.checkpoint.sqlite import SqliteSaver

        from app.llm.model_router import get_model_router
        from app.workflow.config import WorkflowConfig, WorkflowOptions
        from app.workflow.graph import build_workflow_graph
        from app.workflow.services import build_services
        from app.workflow.state import initial_state

        params = ctx.params
        config = WorkflowConfig.from_env()
        services = build_services(config)
        options = WorkflowOptions(
            mode=params["mode"],
            require_review=False,  # API 场景自动通过；人工确认走 Dify 的任务进度展示
            max_candidates=int(params.get("limit") or 3),
            sources=list(params.get("sources") or []) or None,
        )

        def on_event(message: str) -> None:
            ctx.emit(message, stage=_stage_of(message))

        # thread_id = task_id：崩溃后可凭它从 checkpoint 恢复
        from app.workflow.state import WorkflowCancelled

        with SqliteSaver.from_conn_string(str(config.checkpoint_db)) as checkpointer:
            graph = build_workflow_graph(
                services,
                checkpointer=checkpointer,
                intent_client=get_model_router().client_for("intent"),
                on_event=on_event,
                should_cancel=ctx.cancel_requested,
            )
            try:
                state = graph.invoke(
                    initial_state(str(params.get("query") or ""), options.to_dict()),
                    {"configurable": {"thread_id": ctx.task_id}},
                )
            except WorkflowCancelled as exc:
                # 工作流层不依赖 API 层；在这里把取消语义翻译成任务语义
                from app.api.task_manager import TaskCancelled

                raise TaskCancelled("任务已取消（阶段边界停止，可 resume 继续）") from exc

        summary = dict(state.get("execution_summary") or {})
        summary["thread_id"] = ctx.task_id
        summary["stage_status"] = state.get("stage_status") or {}
        summary["task_query"] = {
            "year_start": params.get("year_start"),
            "year_end": params.get("year_end"),
            "sources": params.get("sources") or [],
        }
        return summary

    def _run_download(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：逐篇下载（论文间隙检查取消标志）。"""
        from app.discovery.schemas import PaperMetadata  # noqa: F401  (类型标注用)

        candidates, _ = self._resolve_candidates(
            ctx.params.get("search_id"), list(ctx.params.get("paper_ids") or [])
        )
        results: list[dict[str, Any]] = []
        ok_count = 0
        for index, paper in enumerate(candidates, start=1):
            if ctx.cancel_requested():
                ctx.emit(f"取消：剩余 {len(candidates) - index + 1} 篇未处理")
                break
            ctx.emit(f"({index}/{len(candidates)}) 开始下载：{paper.title[:80]}")
            outcome = self.download.download(paper)
            results.append(outcome.to_dict())
            if outcome.ok:
                ok_count += 1
            ctx.emit(
                f"({index}/{len(candidates)}) {outcome.status}：{outcome.title[:80]}"
                + (f"（{outcome.error_message[:120]}）" if outcome.error_message else "")
            )

        summary = {
            "requested": len(candidates),
            "ok": ok_count,
            "failed": len(results) - ok_count,
            "results": results,
            "cancelled_before_start": len(candidates) - len(results),
        }
        if ok_count == 0 and results:
            raise ApiError(
                ErrorCode.DOWNLOAD_FAILED,
                "全部候选下载失败",
                details={"summary": {k: v for k, v in summary.items() if k != "results"}},
            )
        return summary

    def _run_analyze(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：解析 + LLM 结构化抽取 + 证据核验。"""
        paper_id = str(ctx.params.get("paper_id") or "")
        ctx.emit(f"开始分析：{paper_id}（解析 + 结构化抽取 + 证据核验）", stage="analyze_papers")
        outcome = self.analysis.analyze(paper_id)
        result = outcome.to_dict()
        ctx.emit(
            f"分析结束：{paper_id} 状态={result['analysis_status']} "
            f"字段={result['filled_fields']} 证据={result['evidence_passed']}/{result['evidence_total']} "
            f"用时={result['elapsed_seconds']}s"
        )
        if outcome.ok:
            return result
        if outcome.parse_status not in ("parsed", ""):
            raise ApiError(
                ErrorCode.PDF_PARSE_FAILED,
                result.get("error_message") or "PDF 解析失败",
                details=result,
            )
        raise ApiError(
            ErrorCode.ANALYSIS_FAILED,
            result.get("error_message") or "结构化分析失败",
            details=result,
        )

    def _run_reparse(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：重新解析（PDF → 解析 → 结构化抽取），复用 LibraryService。"""
        paper_id = str(ctx.params.get("paper_id") or "")
        ctx.emit(f"重新解析：{paper_id}", stage="analyze_papers")
        result = self.library.reparse(paper_id, analyze=True, force=True)
        if result.get("success"):
            ctx.emit(f"重解析完成：{paper_id}（{result.get('mode')}，用时 {result.get('elapsed_seconds')}s）")
            return result
        raise ApiError(
            ErrorCode.PDF_PARSE_FAILED if result.get("mode") else ErrorCode.INTERNAL_ERROR,
            result.get("error_message") or "重新解析失败",
            details=result,
        )

    def _run_compare(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：多论文对照 + （可选）LLM 差异归纳，输出 Markdown 报告。"""
        from app.assist.comparison import Comparer
        from app.assist.render import render_comparison

        paper_ids = list(ctx.params.get("paper_ids") or [])
        use_llm = bool(ctx.params.get("use_llm", True))
        model_config_id = ctx.params.get("model_config_id")
        ctx.emit(f"开始比较 {len(paper_ids)} 篇论文（LLM 归纳={'开' if use_llm else '关'}）", stage="compare")
        client = None
        if model_config_id:
            from app.llm.model_router import get_model_router

            client = get_model_router().client_for("comparison", config_id=model_config_id)
        comparer = Comparer(client=client)
        comparison = comparer.collect(paper_ids)
        if use_llm:
            comparison = comparer.analyze(comparison, use_llm=True)
        markdown = render_comparison(comparison)
        ctx.emit(f"比较完成：{len(comparison.paper_ids)} 篇，维度 {len(comparison.dimensions)}", stage="compare")
        return {
            "paper_ids": list(comparison.paper_ids),
            "dimensions": len(comparison.dimensions),
            "markdown": markdown,
            "warnings": list(comparison.warnings),
            "comparison": comparison.to_dict(),
        }

    def _run_reindex(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：重建单篇论文的向量索引（删除旧向量 → 重新切块 → 写入）。"""
        paper_id = str(ctx.params.get("paper_id") or "")
        ctx.emit(f"重建索引：{paper_id}", stage="index_papers")
        result = self.library.reindex(paper_id)
        if result.get("success"):
            ctx.emit(
                f"索引完成：{paper_id} 新增 {result.get('vectors_added', 0)} 块"
                f"（复用 {result.get('skipped', 0)}，页数 {result.get('pages', 0)}）",
                stage="index_papers",
            )
            return result
        raise ApiError(
            ErrorCode.INDEX_FAILED,
            result.get("error") or "重建索引失败",
            details=result,
        )

    def _run_reclassify(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：重新分类（强制重跑），复用 ClassificationService。"""
        paper_id = str(ctx.params.get("paper_id") or "")
        ctx.emit(f"重新分类：{paper_id}", stage="classify_papers")
        outcome = self.classification.classify(paper_id, force=True)
        result = outcome.to_dict()
        ctx.emit(
            f"重分类结束：{paper_id} → {result.get('path') or '（未分类）'}"
            f"（置信度 {result.get('confidence')}，待确认 {result.get('needs_review')}）"
        )
        if outcome.ok:
            return result
        raise ApiError(
            ErrorCode.MODEL_INFERENCE_FAILED if not result.get("skipped") else ErrorCode.INVALID_PARAM,
            result.get("error_message") or "重新分类失败",
            details=result,
        )

    # ---------------------------- Dashboard ---------------------------- #

    def dashboard(self, *, recent_limit: int = 8) -> dict[str, Any]:
        """真实数据聚合（不做假数据、不做前端模拟状态）。

        3 秒进程内缓存：避免 Dashboard 轮询频繁触发 Ollama 探测与多次 SQL。
        所有字段都来自 Registry / TaskStore / UsageTracker / 模型路由。
        """
        now = time.monotonic()
        with self._dashboard_lock:
            cached = self._dashboard_cache
            if cached and now - cached[0] < 3.0:
                return cached[1]

        stats = self.registry.stats()
        index_status = stats.get("by_index_status") or {}
        recent_papers = [
            self._redact_paths(row) for row in self.registry.recent(recent_limit)
        ]
        counts = self.task_manager.counts() if self.task_manager else {}
        recent_tasks = []
        if self.task_manager:
            for row in self.task_manager.list(limit=recent_limit):
                started, completed = row.get("started_at"), row.get("completed_at")
                duration = None
                if started and completed:
                    try:
                        duration = round(
                            (
                                datetime.fromisoformat(str(completed))
                                - datetime.fromisoformat(str(started))
                            ).total_seconds(),
                            2,
                        )
                    except ValueError:
                        duration = None
                recent_tasks.append(
                    {
                        "task_id": row.get("task_id"),
                        "kind": row.get("kind"),
                        "status": row.get("status"),
                        "current_stage": row.get("current_stage"),
                        "created_at": row.get("created_at"),
                        "started_at": started,
                        "completed_at": completed,
                        "duration_s": duration,
                        "error_message": (row.get("error_message") or "")[:300],
                    }
                )

        from app.llm.client import OllamaClient
        from app.llm.model_router import get_model_router
        from app.llm.usage import tracker

        ollama_ok = OllamaClient().is_available(timeout=2.0)
        model_view = get_model_router().describe()
        default = model_view.get("default") or {}
        usage = tracker.summary()["totals"]

        data = {
            "papers": {
                "total": stats.get("total", 0),
                "indexed": int(index_status.get("indexed", 0)),
                "pending_index": int(index_status.get("pending", 0)),
                "failed_index": int(index_status.get("failed", 0)),
                "by_category": stats.get("by_category") or {},
            },
            "recent_papers": recent_papers,
            "tasks": {
                "counts": counts,
                "running": int(counts.get("running", 0)),
                "failed": int(counts.get("failed", 0)),
                "pending": int(counts.get("pending", 0)),
                "recent": recent_tasks,
            },
            "models": {
                "local_first": True,
                "cloud_auto_switch": False,
                "default": {
                    "config_id": default.get("id"),
                    "provider": default.get("provider"),
                    "model": default.get("model_name"),
                },
                "usage": usage,
            },
            "ollama": "up" if ollama_ok else "down",
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }

        with self._dashboard_lock:
            self._dashboard_cache = (now, data)
        return data

    # ---------------------------- 文献库 ---------------------------- #

    def list_papers(
        self,
        *,
        keyword: str = "",
        category: str = "",
        year: int | None = None,
        author: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        rows = self.registry.list_papers(
            keyword=keyword, category=category, year=year, author=author
        )
        total = len(rows)
        start = (page - 1) * page_size
        # 安全（Phase 8）：列表不返回服务器绝对路径，只给文件名
        items = [self._redact_paths(row) for row in rows[start : start + page_size]]
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def paper_detail(self, paper_id: str) -> dict[str, Any]:
        detail = self.library.detail(paper_id)
        if not detail.get("success"):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, detail.get("error") or f"未找到论文：{paper_id}")
        # analysis_json 可能几十 KB，列表/详情接口不透传（需要完整结构用 /analysis 端点）
        analysis = detail.get("analysis")
        if isinstance(analysis, dict) and "analysis_json" in analysis:
            analysis = {**analysis, "analysis_json": None, "analysis_json_omitted": True}
        detail["analysis"] = analysis
        if isinstance(detail.get("paper"), dict):
            detail["paper"] = self._redact_paths(detail["paper"])
        return detail

    @staticmethod
    def _redact_paths(row: dict[str, Any]) -> dict[str, Any]:
        """把 file_path 换成 file_name（安全要求：不向调用方泄漏服务器目录结构）。"""
        item = dict(row)
        path = item.pop("file_path", None)
        if path:
            item["file_name"] = Path(str(path)).name
        return item

    # ---------------------------- RAG 问答 ---------------------------- #

    def qa(
        self,
        question: str,
        paper_id: str | None,
        top_k: int,
        model_config_id: str | None = None,
    ) -> dict[str, Any]:
        service = self.qa_service
        if model_config_id:
            # 请求级模型选择：复用同一 retriever，仅替换生成客户端，
            # 不改动全局单例（避免并发请求互相串模型）。
            from app.assist.qa import QAService
            from app.llm.model_router import get_model_router

            client = get_model_router().client_for(
                "qa", config_id=model_config_id, timeout=self.settings.qa_timeout
            )
            service = QAService(retriever=self.qa_service.retriever, client=client)

        scope = [paper_id] if paper_id else None
        answer = service.ask(question, paper_ids=scope, k=top_k)

        if answer.error:
            # 模型层失败是系统错误，不是"拒答"这种业务结果
            from app.llm.client import OllamaError

            raise map_ollama_error(OllamaError(answer.error))

        citations: list[dict[str, Any]] = []
        for statement in answer.facts:
            for citation in statement.citations:
                citations.append(
                    {
                        "fact": statement.text,
                        "paper_id": citation.paper_id,
                        "title": citation.title,
                        "page": citation.page,
                        "quote": citation.quote,
                        "verified": citation.verified,
                        "exact": citation.exact,
                    }
                )
        evidence = [
            {
                "evidence_id": item.evidence_id,
                "paper_id": item.paper_id,
                "title": item.title,
                "page": item.page,
                "score": round(float(item.score or 0.0), 4),
                "excerpt": " ".join((item.content or "").split())[:400],
            }
            for item in answer.evidence
        ]
        answer_text = "；".join(statement.text for statement in answer.facts)
        return {
            "answer": answer_text or (answer.reason or "论文中未找到依据"),
            "answerable": answer.answerable,
            "reason": answer.reason,
            "citations": citations,
            "evidence": evidence,
            "inference_count": len(answer.inferences),
            "rejected_count": len(answer.rejected),
            "elapsed_seconds": round(answer.elapsed_seconds, 2),
        }
