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

import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from functools import lru_cache
from typing import Any, Callable

from app.api.config import ApiSettings
from app.api.errors import ApiError, ErrorCode, map_llm_error, map_ollama_error
from app.api.task_manager import TaskContext, TaskManager
from app.api.task_store import TaskStore

logger = logging.getLogger(__name__)


@lru_cache(maxsize=512)
def _infer_venue_from_parsed(parsed_path: str, mtime_ns: int) -> str:
    """从解析产物的首页文本推断期刊名；按 (路径, mtime) 缓存避免重复读盘。

    ``mtime_ns`` 只作为缓存键参与比较，正文仍从文件读取；解析文件更新后
    缓存键变化，结论会自动刷新。
    """
    del mtime_ns  # 仅用于缓存键
    try:
        import json

        from app.discovery.sci import infer_venue_from_text

        payload = json.loads(Path(parsed_path).read_text(encoding="utf-8"))
        pages = payload.get("page_texts") or {}
        first = pages.get("1") or pages.get("0") or next(iter(pages.values()), "")
        return infer_venue_from_text(str(first))
    except Exception:  # noqa: BLE001 - 推断是附加能力，失败时保持 UNKNOWN
        return ""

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

#: 阶段 → 前端展示标签（双语）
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
        self.reports: Any = None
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
            # 启动恢复：把上次进程崩溃遗留的半完成入库记录（index_status='processing'
            # 且已超时）标记为 failed，否则它们会一直挂着、既不可用也不提示（而非 POT-03）。
            try:
                recovered = self.registry.recover_interrupted_ingestions()
                if recovered:
                    logger.warning(
                        "发现 %d 条中断的入库记录，已标记为 failed（可 reindex）：%s",
                        len(recovered),
                        ", ".join(recovered[:10]),
                    )
            except Exception as exc:  # noqa: BLE001 - 恢复失败不应阻止启动
                logger.warning("恢复中断的入库记录失败：%s: %s", type(exc).__name__, exc)
            self.library = LibraryService()
            self.search_service = SearchService()
            self.download = DownloadService()
            self.analysis = AnalysisService()
            self.classification = ClassificationService()
            from app.reports.service import ReportService

            self.reports = ReportService()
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
                progress_limit=self.settings.progress_max_lines,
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

        def _on_done(done: Future) -> None:
            # 超时后线程**无法强制终止**，会继续跑完。这里记录它何时结束，
            # 便于排查"超时返回了 504，但后台还在写文件"这类现象。
            if done.cancelled():
                logger.info("超时任务已取消（尚未开始执行）：%s", message)
                return
            exc = done.exception()
            if exc is not None:
                logger.warning(
                    "超时后继续执行的任务以异常结束：%s: %s", type(exc).__name__, exc
                )
            else:
                logger.info("超时后继续执行的任务已完成：%s", message)

        future.add_done_callback(_on_done)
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
        ccf_only: bool = False,
        ccf_rank: str = "A",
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
        # 截止时刻传给 worker：超时后线程无法强制终止，会继续跑完；
        # 传 deadline 让它**不再写 data/candidates/**，避免用户重试产生重复候选文件。
        deadline = time.monotonic() + float(self.settings.search_timeout)
        try:
            result = self._run_with_timeout(
                lambda: self.search_service.search(
                    search_query, save=True, deadline=deadline
                ),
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

        # LLM 期刊抽取（可选、附加）：只从候选已有文本里抽，必须有原文证据，
        # 且抽取结果要通过 CCF/SCI 目录验证。失败/关闭时保持原样。
        extracted = self._extract_venues(papers)
        if extracted:
            for paper in papers:
                guess = extracted.get(str(paper.get("paper_id") or ""))
                if guess is None:
                    continue
                paper["publication"] = guess.venue
                paper["venue_source"] = "llm_extracted"
                paper["venue_evidence"] = guess.evidence
                paper["venue_evidence_field"] = guess.evidence_field
            warnings.append(
                {
                    "source": "venue_extractor",
                    "type": "llm_venue_extracted",
                    "retryable": False,
                    "count": len(extracted),
                }
            )

        # CCF 判定：每条候选都附带可追溯的判定结果（等级/目录版本/证据）。
        papers = [self._attach_ccf(paper) for paper in papers]
        papers = [self._attach_sci(paper) for paper in papers]

        ccf_stats: dict[str, Any] = {
            "enabled": bool(ccf_only),
            "required_rank": ccf_rank if ccf_only else None,
            "evaluated": len(papers),
            "passed": len(papers),
            "excluded": {},
            "catalog_versions": [],
        }
        if ccf_only:
            papers, ccf_stats = self._filter_by_ccf(papers, ccf_rank)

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
            "ccf": ccf_stats,
            "warnings": warnings,
        }

    @staticmethod
    def _filter_by_ccf(
        papers: list[dict[str, Any]], ccf_rank: str = "A"
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Fail-Closed 过滤：只保留状态为 ``CCF-{rank}`` 的候选。

        未知（UNKNOWN）、歧义（AMBIGUOUS）、非收录（NOT_LISTED）、B/C 类
        一律排除，并在统计里给出每种状态的排除数量。
        """
        required = f"CCF-{ccf_rank}"
        kept: list[dict[str, Any]] = []
        excluded: dict[str, int] = {}
        versions: list[str] = []
        rejected: list[dict[str, Any]] = []
        for paper in papers:
            from app.discovery.ccf import evaluate_strict_paper

            verdict = evaluate_strict_paper(paper)
            paper["ccf"] = verdict
            status = str(verdict.get("status") or "UNKNOWN")
            version = str(verdict.get("catalog_version") or "")
            if version and version not in versions:
                versions.append(version)
            if verdict.get("strict_eligible") and status == required:
                kept.append(paper)
            else:
                reason_code = status if status != required else "STRICT_EVIDENCE_INSUFFICIENT"
                excluded[reason_code] = excluded.get(reason_code, 0) + 1
                rejected.append({
                    "paper_id": paper.get("paper_id"),
                    "title": paper.get("title"),
                    "status": status,
                    "reason": verdict.get("strict_rejection_reason") or verdict.get("match_note"),
                    "catalog_version": version,
                })
        stats = {
            "enabled": True,
            "required_rank": ccf_rank,
            "evaluated": len(papers),
            "passed": len(kept),
            "excluded": excluded,
            "excluded_total": len(papers) - len(kept),
            "catalog_versions": versions,
            "rejected": rejected,
        }
        return kept, stats

    @staticmethod
    def _attach_ccf(paper: dict[str, Any]) -> dict[str, Any]:
        """给候选论文附加 CCF 判定结果（失败不影响检索本身）。"""
        from app.discovery.ccf import evaluate_paper

        try:
            verdict = evaluate_paper(paper)
        except Exception as exc:  # noqa: BLE001 - 判定异常必须 Fail-Closed
            verdict = {
                "status": "UNKNOWN",
                "rank": None,
                "match_note": f"判定失败：{type(exc).__name__}",
                "checked_at": "",
                "catalog_version": "",
            }
        return {**paper, "ccf": verdict}

    @staticmethod
    def _extract_venues(papers: list[dict[str, Any]]) -> dict[str, Any]:
        """调 LLM 从候选原文抽取期刊；异常时返回空（检索本身不受影响）。"""
        try:
            from app.discovery.venue_extractor import extract_venues

            return extract_venues(papers)
        except Exception:  # noqa: BLE001 - 附加能力必须 Fail-Open
            return {}

    @staticmethod
    def _attach_sci(paper: dict[str, Any]) -> dict[str, Any]:
        """给候选论文附加 JCR / 中科院分区（用途与 _attach_ccf 对称）。"""
        from app.discovery.sci import evaluate_paper

        try:
            verdict = evaluate_paper(paper)
            jcr = verdict.get("jcr") or {}
            cas = verdict.get("cas") or {}
            sci = {
                "status": jcr.get("status"),
                "quartile": jcr.get("quartile"),
                "catalog_version": verdict.get("catalog_version"),
                "year_basis": verdict.get("year_basis"),
                "cas_quartile": cas.get("quartile"),
                "cas_status": cas.get("status"),
            }
        except Exception:  # noqa: BLE001 - 附加能力，失败保持 UNKNOWN
            sci = {"status": "UNKNOWN", "quartile": None}
        return {**paper, "sci": sci}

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

    def submit_download(
        self,
        paper_ids: list[str],
        search_id: str | None,
        *,
        idempotency_key: str | None = None,
        ccf_only: bool = False,
    ) -> dict[str, Any]:
        """提交下载任务。

        ``ccf_only=True`` 时执行 **Fail-Closed** 过滤：候选必须**当场**判定为
        CCF-A 才能进入下载队列；未知 / B / C / 非收录 / 歧义一律拒绝，
        并把拒绝原因保留在任务参数里（可在任务中心复查）。
        """
        candidates, missing = self._resolve_candidates(search_id, paper_ids)
        ccf_rejected: list[dict[str, Any]] = []
        ccf_accepted: list[dict[str, Any]] = []
        if ccf_only:
            for paper in candidates:
                verdict = self._evaluate_candidate(paper, strict=True)
                if verdict.get("strict_eligible") and verdict.get("status") == "CCF-A":
                    ccf_accepted.append(verdict)
                else:
                    ccf_rejected.append(
                        {
                            "paper_id": paper.paper_id,
                            "title": paper.title,
                            "status": verdict.get("status"),
                            "reason": verdict.get("strict_rejection_reason") or verdict.get("match_note") or "未通过 CCF-A 校验",
                            "strict_rejection_reason": verdict.get("strict_rejection_reason"),
                            "venue_raw": verdict.get("venue_raw"),
                            "catalog_version": verdict.get("catalog_version"),
                        }
                    )
            if not ccf_accepted:
                raise ApiError(
                    ErrorCode.CCF_FILTER_REJECTED,
                    "严格模式（CCF-A Only）下没有候选通过校验，未创建下载任务",
                    details={"rejected": ccf_rejected, "policy": "fail-closed"},
                )
            candidates = [
                paper
                for paper in candidates
                if paper.paper_id
                not in {item["paper_id"] for item in ccf_rejected}
            ]
        params = {
            "search_id": search_id,
            "paper_ids": [p.paper_id for p in candidates],
            "missing_ids": missing,
            "ccf_only": bool(ccf_only),
            "ccf_rejected": ccf_rejected,
        }
        return self.task_manager.submit(
            kind="download",
            idempotency_key=idempotency_key,
            params=params,
            runner=self._run_download,
        )

    @staticmethod
    def _evaluate_candidate(paper: Any, *, strict: bool = False) -> dict[str, Any]:
        """对候选论文做 CCF 判定（异常时 Fail-Closed）。"""
        from app.discovery.ccf import evaluate_paper, evaluate_strict_paper

        payload = paper.to_dict() if hasattr(paper, "to_dict") else dict(paper)
        try:
            return evaluate_strict_paper(payload) if strict else evaluate_paper(payload)
        except Exception as exc:  # noqa: BLE001 - 判定失败一律视为未知
            return {
                "status": "UNKNOWN",
                "rank": None,
                "venue_raw": "",
                "catalog_version": "",
                "match_note": f"判定失败（Fail-Closed）：{type(exc).__name__}",
            }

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

    def submit_report(
        self,
        paper_id: str,
        *,
        report_type: str = "chinese_summary",
        user_instruction: str = "",
        focus_sections: list[str] | None = None,
        depth: str = "standard",
        template_id: str = "",
        force: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """提交报告生成任务（异步）；force=True 时不合并重复请求。"""
        if not self.registry.get_paper(paper_id):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        params = {
            "paper_id": paper_id,
            "report_type": report_type,
            "user_instruction": user_instruction,
            "focus_sections": list(focus_sections or []),
            "depth": depth,
            "template_id": template_id,
            "force": bool(force),
        }
        # 重新生成必须产生新版本：禁用幂等合并
        effective_key = None if force else idempotency_key
        return self.task_manager.submit(
            kind="report",
            idempotency_key=effective_key,
            params=params,
            runner=self._run_report,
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

    # ---------------------------- 本地导入 ---------------------------- #

    def scan_folder(
        self,
        folder: str,
        *,
        recursive: bool = True,
        limit: int = 500,
    ) -> dict[str, Any]:
        """只读扫描本地文件夹，生成导入预览（不写入任何数据）。"""
        from app.library.folder_import import library_hashes, scan_folder

        result = scan_folder(
            folder,
            recursive=recursive,
            limit=limit,
            known_hashes=library_hashes(self.registry),
        )
        if not result.get("success"):
            raise ApiError(ErrorCode.INVALID_PARAM, result.get("error") or "扫描失败")
        return result

    def submit_import(
        self,
        folder: str,
        *,
        files: list[str] | None = None,
        analyze: bool = True,
        classify: bool = True,
        generate_reports: bool = True,
        category: str = "",
        skip_existing: bool = True,
        recursive: bool = True,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """提交本地文件夹导入任务（异步）；默认同时生成中文总结与技术报告。"""
        paths = list(files or [])
        if not paths:
            scan = self.scan_folder(folder, recursive=recursive)
            paths = [
                item["path"]
                for item in scan.get("items", [])
                if item.get("status") in ("ok", "needs_ocr")
            ]
        if not paths:
            raise ApiError(
                ErrorCode.INVALID_PARAM,
                "没有可导入的 PDF（扫描结果为空，或全部为重复/损坏文件）",
            )
        params = {
            "folder": folder,
            "paths": paths,
            "analyze": bool(analyze),
            "classify": bool(classify),
            "generate_reports": bool(generate_reports),
            "category": category,
            "skip_existing": bool(skip_existing),
        }
        return self.task_manager.submit(
            kind="import",
            idempotency_key=idempotency_key,
            params=params,
            runner=self._run_import,
        )

    def _run_import(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：批量导入本地 PDF（解析 → 入库 → 摘要 → 分类 → 建索引）。"""
        from app.library.folder_import import import_files

        paths = list(ctx.params.get("paths") or [])
        if not paths:
            raise ApiError(ErrorCode.INVALID_PARAM, "没有待导入的文件")

        library = self.library
        report = import_files(
            paths,
            ingestion=library.ingestion,
            analysis_service=library.analysis_service if ctx.params.get("analyze") else None,
            classification_service=(
                library.classification_service if ctx.params.get("classify") else None
            ),
            report_service=(
                self.reports if ctx.params.get("generate_reports", True) else None
            ),
            generate_reports=bool(ctx.params.get("generate_reports", True)),
            category=str(ctx.params.get("category") or ""),
            skip_existing=bool(ctx.params.get("skip_existing", True)),
            on_event=lambda message: ctx.emit(message, stage="import"),
        )
        ctx.emit(
            f"导入完成：成功 {report['imported']} / 跳过 {report['skipped']} / "
            f"失败 {report['failed']} / 报告成功 {report.get('reports_ok', 0)} / "
            f"报告失败 {report.get('reports_failed', 0)}",
            stage="import",
        )
        return report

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
            require_review=False,  # API 场景自动通过；人工确认由前端任务视图承载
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
        ccf_only = bool(ctx.params.get("ccf_only"))
        results: list[dict[str, Any]] = []
        ok_count = 0
        ccf_rejected: list[dict[str, Any]] = list(ctx.params.get("ccf_rejected") or [])
        for index, paper in enumerate(candidates, start=1):
            if ctx.cancel_requested():
                ctx.emit(f"取消：剩余 {len(candidates) - index + 1} 篇未处理")
                break
            verdict: dict[str, Any] = {}
            if ccf_only:
                # 下载前再次校验（Fail-Closed）：状态不是 CCF-A 一律跳过
                verdict = self._evaluate_candidate(paper, strict=True)
                if not verdict.get("strict_eligible") or verdict.get("status") != "CCF-A":
                    reason = {
                        "paper_id": paper.paper_id,
                        "title": paper.title,
                        "status": verdict.get("status"),
                        "reason": verdict.get("strict_rejection_reason") or verdict.get("match_note") or "下载前复核未通过 CCF-A 校验",
                        "strict_rejection_reason": verdict.get("strict_rejection_reason"),
                        "venue_raw": verdict.get("venue_raw"),
                        "catalog_version": verdict.get("catalog_version"),
                    }
                    ccf_rejected.append(reason)
                    ctx.emit(f"({index}/{len(candidates)}) 跳过（CCF 校验未通过）：{paper.title[:60]}")
                    results.append({"status": "rejected", "title": paper.title, **reason})
                    continue
            ctx.emit(f"({index}/{len(candidates)}) 开始下载：{paper.title[:80]}")
            outcome = self.download.download(paper)
            results.append(outcome.to_dict())
            if outcome.ok:
                ok_count += 1
                # 下载成功后保存 CCF 认证证据，供事后复核
                try:
                    evidence = verdict or self._evaluate_candidate(paper)
                    self.download.manager.save_ccf_evidence(
                        str(outcome.paper_id or paper.paper_id),
                        str(paper.paper_id),
                        evidence,
                    )
                except Exception as exc:  # noqa: BLE001 - 证据落库失败不影响下载
                    ctx.emit(f"CCF 证据保存失败（不影响下载）：{type(exc).__name__}")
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
            "ccf_only": ccf_only,
            "ccf_rejected": ccf_rejected,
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

    def _run_report(self, ctx: TaskContext) -> dict[str, Any]:
        """后台线程：分阶段报告生成（失败写入 failed 版本，不覆盖成功版本）。"""
        params = ctx.params
        paper_id = str(params.get("paper_id") or "")
        report_type = str(params.get("report_type") or "chinese_summary")
        ctx.emit(f"开始生成报告：{paper_id} / {report_type}", stage="report")
        outcome = self.reports.generate(
            paper_id,
            report_type=report_type,
            user_instruction=str(params.get("user_instruction") or ""),
            focus_sections=list(params.get("focus_sections") or []),
            depth=str(params.get("depth") or "standard"),
            template_id=str(params.get("template_id") or ""),
            force=bool(params.get("force", False)),
            cancel_check=ctx.cancel_requested,
            on_progress=lambda message: ctx.emit(message, stage="report"),
        )
        result = outcome.model_dump()
        if outcome.ok:
            return result
        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            outcome.error or "报告生成失败",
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
        """后台线程：重新分类（强制重跑），复用 ClassificationService。

        没有结构化分析结果时**先补一次分析**再分类：分类依赖分析产物，
        否则"重新分类"对新导入的论文只会返回"缺少结构化分析"。
        """
        paper_id = str(ctx.params.get("paper_id") or "")
        ctx.emit(f"重新分类：{paper_id}", stage="classify_papers")
        outcome = self.classification.classify(paper_id, force=True)
        if outcome.skipped and "结构化分析" in str(
            getattr(outcome, "error_message", "") or ""
        ):
            ctx.emit(f"缺少结构化分析，先执行分析：{paper_id}", stage="analyze_papers")
            try:
                self.library.analysis_service.analyze(paper_id)
            except Exception as exc:  # noqa: BLE001 - 分析失败则分类按原样失败
                ctx.emit(f"分析失败：{type(exc).__name__}")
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
                        # TaskStore 的失败原因在 message 字段（历史上这里读的是
                        # 不存在的 error_message，导致概览里的"失败任务"原因为空）
                        "error_message": (
                            (row.get("message") or "")[:300]
                            if row.get("status") == "failed"
                            else ""
                        ),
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
        index_status: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        # 计数与分页都在 SQL 层完成：不再"取全表 → 切片"，论文多了也不会拖慢。
        total = self.registry.count_papers(
            keyword=keyword,
            category=category,
            year=year,
            author=author,
            index_status=index_status,
        )
        offset = max(0, (page - 1) * page_size)
        rows = self.registry.list_papers(
            keyword=keyword,
            category=category,
            year=year,
            author=author,
            index_status=index_status,
            limit=page_size,
            offset=offset,
        )
        # 安全（Phase 8）：列表不返回服务器绝对路径，只给文件名
        items = [self._redact_paths(row) for row in rows]
        # 分区徽标在列表里直接可见：目录匹配是纯内存查表，20 篇的开销可忽略。
        for item in items:
            item["ranking"] = self._paper_ranking(item["paper_id"], item)
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def paper_facets(self) -> dict[str, Any]:
        """筛选维度清单（分类/年份/索引状态），供文献库筛选器使用。"""
        return self.registry.facets()

    def update_paper(self, paper_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """编辑论文元数据。

        只允许 `LibraryService.EDITABLE_FIELDS` 内的字段；标题变更会同步到
        分析/分类/下载三张卫星表（由 LibraryService 负责，不在 API 层重写）。
        """
        if not self.registry.get_paper(paper_id):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        payload = dict(fields)
        if not payload:
            raise ApiError(ErrorCode.INVALID_PARAM, "没有可更新的字段")
        result = self.library.update_metadata(paper_id, payload)
        if not result.get("success"):
            raise ApiError(
                ErrorCode.INVALID_PARAM,
                result.get("error") or "元数据更新失败",
                details={"ignored": result.get("ignored") or []},
            )
        # 更新后回读一次，前端不用二次请求（也保证展示的是库里的真实值）
        result["paper"] = self._redact_paths(self.registry.get_paper(paper_id) or {})
        return result

    def delete_paper(self, paper_id: str, *, delete_file: bool = False) -> dict[str, Any]:
        """从文献库删除论文（向量 → 数据库行 → 可选文件）。

        默认保留 PDF 与解析产物：删除是不可逆操作，默认值必须最保守。
        """
        if not self.registry.get_paper(paper_id):
            raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
        result = self.library.delete(paper_id, delete_file=delete_file)
        if not result.get("success"):
            raise ApiError(
                ErrorCode.VECTOR_STORE_ERROR
                if result.get("stage") == "vectors"
                else ErrorCode.INDEX_FAILED,
                result.get("error") or "删除失败",
                details={"stage": result.get("stage")},
            )
        return result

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
        # 详情里的 file.path / download.pdf_path 也是服务器绝对路径，
        # `_redact_paths` 只处理 papers 行；这里逐个收敛成文件名。
        file_state = detail.get("file")
        if isinstance(file_state, dict) and file_state.get("path"):
            file_state = {**file_state, "name": Path(str(file_state["path"])).name}
            file_state.pop("path", None)
            detail["file"] = file_state
        download = detail.get("download")
        if isinstance(download, dict) and download.get("pdf_path"):
            download = {**download, "pdf_name": Path(str(download["pdf_path"])).name}
            download.pop("pdf_path", None)
            detail["download"] = download

        # CCF + SCI 分区：目录事实，实时计算而非入库缓存——
        # 目录更新（新年度 JCR/CCF 发布）后结论会自动刷新，不会留下过期判定。
        # 判定失败不影响详情本身（例如目录文件缺失时只显示 UNKNOWN）。
        detail["ranking"] = self._paper_ranking(paper_id)
        return detail

    def _paper_ranking(self, paper_id: str, paper: dict[str, Any] | None = None) -> dict[str, Any]:
        """构造论文的双体系分区摘要（CCF 等级 + JCR/中科院分区）。"""
        if paper is None:
            paper = self.registry.get_paper(paper_id) or {}
        inferred = False
        publication = paper.get("publication") or paper.get("venue") or ""
        if not publication and self.library is not None:
            # 本地导入的 PDF 没有检索元数据：尝试从解析产物首页识别期刊名。
            # 只接受目录里原样出现的短语，识别不到就保持 UNKNOWN。
            try:
                parsed_path = self.library.parsed_path_of(paper_id)
                if parsed_path.exists():
                    guessed = _infer_venue_from_parsed(str(parsed_path), parsed_path.stat().st_mtime_ns)
                    if guessed:
                        publication = guessed
                        inferred = True
            except Exception:  # noqa: BLE001 - 附加能力，失败不影响详情
                pass
        payload = {
            "title": paper.get("title") or "",
            "year": paper.get("year"),
            "publication": publication,
            "issn": paper.get("issn") or "",
            "eissn": paper.get("eissn") or "",
        }
        try:
            from app.discovery.ccf import evaluate_paper as evaluate_ccf
            from app.discovery.sci import evaluate_paper as evaluate_sci

            ccf = evaluate_ccf(payload)
            sci = evaluate_sci(payload)
        except Exception:  # noqa: BLE001 - 分区是附加信息，不能拖垮详情接口
            return {"available": False, "ccf": None, "sci": None}

        jcr = sci.get("jcr") or {}
        cas = sci.get("cas") or {}
        return {
            "available": True,
            "venue_inferred": inferred,
            "inferred_venue": publication if inferred else "",
            "ccf": {
                "status": ccf.get("status"),
                "rank": ccf.get("rank"),
                "venue_raw": ccf.get("venue_raw"),
                "venue_canonical": ccf.get("venue_canonical"),
                "venue_type": ccf.get("venue_type"),
                "venue_category": ccf.get("venue_category"),
                "matched_entry": ccf.get("matched_entry"),
                "match_mode": ccf.get("match_mode"),
                "candidates": ccf.get("candidates") or [],
                "catalog_version": ccf.get("catalog_version"),
                "catalog_policy": ccf.get("catalog_policy"),
                "year_basis": ccf.get("year_basis"),
                "match_note": ccf.get("match_note"),
                "catalog_source": ccf.get("catalog_source"),
                "catalog_source_sha256": ccf.get("catalog_source_sha256"),
                "checked_at": ccf.get("checked_at"),
            },
            "sci": {
                "catalog_version": sci.get("catalog_version"),
                "year_basis": sci.get("year_basis"),
                "year_note": sci.get("year_note"),
                "jcr": {
                    "status": jcr.get("status"),
                    "quartile": jcr.get("quartile"),
                    "journal": jcr.get("journal"),
                    "categories": (
                        ((jcr.get("evidence") or {}).get("entry") or {}).get("jcr_categories")
                        or []
                    ),
                    "match_mode": jcr.get("match_mode"),
                    "match_note": jcr.get("match_note"),
                },
                "cas": {
                    "status": cas.get("status"),
                    "quartile": cas.get("quartile"),
                    "major": cas.get("major"),
                    "top": cas.get("top"),
                    "journal": cas.get("journal"),
                    "match_mode": cas.get("match_mode"),
                    "match_note": cas.get("match_note"),
                },
            },
        }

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
            # 模型层失败是系统错误，不是"拒答"这种业务结果。
            # 必须区分两类，否则会把格式问题误报成服务故障：
            # - parse：模型输出不是合法 JSON → 502「输出格式异常」，并带上已检索到的证据
            # - model：模型调用失败 → 按 LLMError.code 映射（超时/认证/限流/模型不存在…）
            # 此前一律 map_ollama_error(OllamaError(answer.error))，而 OllamaError 的
            # status=None 会退化成 503「无法连接 Ollama」，用户被误导去查 Ollama 服务。
            if answer.error_kind == "parse":
                raise ApiError(
                    ErrorCode.MODEL_INFERENCE_FAILED,
                    f"模型输出格式异常（不是合法 JSON）：{answer.error}",
                    details={"evidence_count": len(answer.evidence)},
                )

            from app.llm.base import LLMError

            raise map_llm_error(
                LLMError(answer.error, code=answer.error_code or "UPSTREAM_ERROR")
            )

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
                        # 重定位等情形的说明（如"引文实际来自 E-3"）此前不透传，
                        # 前端只看到 verified=true，无法判断引用是否被重定位过
                        "note": citation.note,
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
