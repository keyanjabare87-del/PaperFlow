"""工作流节点：只做编排，不做业务。

每个节点都遵守同三条约定：

1. **不抛异常给图**：单篇/单阶段失败一律转成 ``failed_papers`` 与
   ``stage_status.status = failed``，让后续节点仍有机会收尾并产出总结。
   一篇论文解析不了，不该让整次任务没有报告。
2. **返回部分状态**：只写自己产出的键，其余键由 LangGraph 合并。
3. **不重复实现**：检索、去重、筛选、下载、解析、抽取、分类全部调用
   四阶段既有服务；本模块只负责串联、截断、记录与判定。

关于"为什么不拆成 11 个节点"：
``SearchService.search()`` 内部已经把「多源召回 → 去重 → 筛选 → 排序」
做成一次原子调用，并把 ``merges``/``drops`` 明细带回来；``AnalysisService
.analyze()`` 内部已经把「解析 → 结构化抽取 → 证据核验 → 落库」串好，且
解析结果会被复用。把它们拆成独立节点只会有两种结果：要么重复解析 PDF，
要么得到一个空转节点。因此这里按**真实可独立失败的边界**切 8 个节点。
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable, Sequence

from langchain_core.runnables import RunnableConfig

from ..discovery.schemas import PaperMetadata, SearchQuery
from .config import MODE_FULL, MODE_LABELS, MODE_SEARCH, WorkflowOptions
from .intent import parse_intent
from .state import (
    STAGE_ANALYZE,
    STAGE_CLASSIFY,
    STAGE_DOWNLOAD,
    STAGE_PARSE_QUERY,
    STAGE_REVIEW,
    STAGE_SAVE,
    STAGE_SEARCH,
    STAGE_SUMMARY,
    STAGE_LABELS,
    StageTimer,
    failure,
    now_iso,
)

#: 下载状态中表示"文件已在本地可用"的两种值
_STATUS_DOWNLOADED = "downloaded"
_STATUS_DUPLICATE = "duplicate"

UNSET = object()

#: 兼容旧引用
_UNSET = UNSET


# --------------------------------------------------------------------------- #
# 偏好前置
# --------------------------------------------------------------------------- #


def apply_focus_preference(
    papers: Sequence[PaperMetadata],
    focus_terms: Sequence[str],
) -> tuple[list[PaperMetadata], dict[str, int]]:
    """把命中「优先关注」词的论文前置。

    实现方式是**稳定分组**，不是重新打分：

    - 计算每篇论文命中的偏好词个数；
    - 按 (命中数降序, 原顺序) 重排，因此命中数相同的论文保持检索原有顺序。

    这样做的理由：「优先关注对齐和融合」是用户偏好，不是相关性模型的一部分。
    重新打分需要一套新的评分函数，会与 ``SearchService._rank`` 形成两套口径；
    而稳定分组可解释、可回滚，也不会把原本排在后面的弱相关论文抬到强相关论文前面。

    Returns:
        ``(重排后的论文, {paper_id: 命中数})``
    """
    keys = [term.strip().lower() for term in focus_terms if term and term.strip()]
    if not keys or not papers:
        return list(papers), {}

    hits: dict[str, int] = {}
    for paper in papers:
        haystack = " ".join(
            [
                paper.title or "",
                paper.abstract or "",
                " ".join(paper.keywords or []),
                paper.publication or "",
            ]
        ).lower()
        hits[paper.paper_id] = sum(1 for key in keys if key in haystack)

    order = sorted(range(len(papers)), key=lambda index: (-hits[papers[index].paper_id], index))
    return [papers[index] for index in order], hits


# --------------------------------------------------------------------------- #
# 节点工厂
# --------------------------------------------------------------------------- #


def build_nodes(
    services: Any,
    *,
    intent_client: Any = UNSET,
    on_event: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Callable[..., dict[str, Any]]]:
    """构造节点函数表。

    Args:
        services: :class:`ServiceBundle`（或其测试替身，鸭子类型）。
        intent_client: 意图解析用的模型客户端。
            - 不传（默认）→ 首次用到时构造默认 ``OllamaClient``；
            - 传 ``None`` → 禁用模型，走规则解析；
            - 传实例 → 使用该实例。
        on_event: 可读进度回调（CLI 用来实时打印，测试传 None）。
        should_cancel: 协作式取消检查；在每个节点入口调用，命中即抛
            :class:`~app.workflow.state.WorkflowCancelled`。取消只发生在
            节点边界（一次 LLM 调用不会被中途打断），语义明确、可 resume。
    """

    def emit(message: str) -> None:
        if on_event is not None:
            try:
                on_event(message)
            except Exception:  # 回调自身出错不该影响流程
                pass

    def resolve_intent_client() -> Any | None:
        if intent_client is not UNSET:
            return intent_client
        from app.llm.model_router import get_model_router

        return get_model_router().client_for("intent")

    # ---------------------------- 1. 理解需求 ---------------------------- #

    def parse_query(state: dict[str, Any]) -> dict[str, Any]:
        stage = StageTimer(STAGE_PARSE_QUERY)
        raw_query = str(state.get("user_query") or "").strip()
        if not raw_query:
            return {
                **stage.failed("user_query 为空"),
                "search_parameters": {},
            }

        options = WorkflowOptions.from_dict(state.get("options"))

        try:
            intent = parse_intent(
                raw_query,
                client=resolve_intent_client(),
                max_candidates=options.max_candidates,
            )
        except Exception as exc:
            return {
                **stage.failed(f"意图解析失败：{type(exc).__name__}: {exc}"),
                "search_parameters": {},
            }

        try:
            query = intent.to_search_query(limit=options.max_candidates)
            if options.sources:
                # replace 会重新走 __post_init__，因此仍会做数据源合法性校验
                query = replace(query, sources=list(options.sources))
            query.validate()
        except Exception as exc:
            return {
                **stage.failed(f"检索参数非法：{exc}"),
                "search_parameters": intent.describe(),
            }

        parameters = query.describe()
        parameters.update(
            {
                "topic_original": intent.topic_original,
                "focus_terms": list(intent.focus_terms),
                "parsed_by": intent.parsed_by,
                "intent_notes": list(intent.notes),
                "mode": options.mode,
            }
        )

        emit(
            f"[理解] 主题={parameters['topic']!r}｜年份={_year_label(parameters)}"
            f"｜上限={parameters['limit']}｜解析方式={intent.parsed_by}"
        )
        for note in intent.notes:
            emit(f"[理解] 提示：{note}")

        return {
            **stage.ok(
                topic=parameters["topic"],
                years=[parameters.get("year_from"), parameters.get("year_to")],
                parsed_by=intent.parsed_by,
                degraded=intent.parsed_by != "llm",
            ),
            "options": options.to_dict(),
            "search_parameters": parameters,
            "intent_notes": list(intent.notes),
        }

    # ---------------------------- 2. 检索与筛选 ---------------------------- #

    def search_papers(state: dict[str, Any]) -> dict[str, Any]:
        stage = StageTimer(STAGE_SEARCH)
        options = WorkflowOptions.from_dict(state.get("options"))
        parameters = state.get("search_parameters") or {}

        if not parameters.get("topic"):
            return {
                **stage.skipped("缺少检索参数，跳过检索"),
                "candidate_papers": [],
                "search_results": {"skipped": True},
            }

        try:
            query = _query_from_parameters(parameters, options)
        except Exception as exc:
            return {
                **stage.failed(f"检索参数非法：{exc}"),
                "candidate_papers": [],
                "search_results": {"error": str(exc)},
            }

        emit(f"[检索] 开始：{query.topic}｜来源 {', '.join(query.effective_sources)}")
        try:
            result = services.search.search(query, save=True, progress=emit)
        except Exception as exc:
            return {
                **stage.failed(f"检索失败：{type(exc).__name__}: {exc}"),
                "candidate_papers": [],
                "search_results": {"error": f"{type(exc).__name__}: {exc}"},
            }

        papers = list(result.papers)
        hits: dict[str, int] = {}
        promoted = 0
        if options.apply_focus_preference and parameters.get("focus_terms"):
            papers, hits = apply_focus_preference(papers, parameters["focus_terms"])
            promoted = sum(1 for paper in papers if hits.get(paper.paper_id, 0) > 0)

        papers = papers[: options.max_candidates]

        # focus_hits 是工作流附加的标注，不属于 PaperMetadata 契约，
        # 因此在 to_dict() 之后补写（from_dict 会忽略它，不影响下载阶段还原）
        candidates = []
        for paper in papers:
            payload = paper.to_dict()
            if hits:
                payload["focus_hits"] = hits.get(paper.paper_id, 0)
            candidates.append(payload)
        results_summary = {
            "run_id": result.run_id,
            "topic": query.topic,
            "raw_count": result.raw_count,
            "deduped_count": result.deduped_count,
            "merge_count": len(result.merges),
            "drop_count": len(result.drops),
            "returned": len(candidates),
            "by_source": [asdict(stat) for stat in result.source_stats],
            "errors": [asdict(error) for error in result.errors],
            "notes": list(result.notes),
            "focus_terms": list(parameters.get("focus_terms") or []),
            "focus_promoted": promoted,
            "query": parameters,
        }

        emit(
            f"[检索] 召回 {result.raw_count} → 去重 {result.deduped_count}"
            f" → 筛除 {len(result.drops)} → 返回 {len(candidates)}"
        )
        if promoted:
            emit(f"[检索] 按偏好词前置 {promoted} 篇（{', '.join(parameters['focus_terms'])}）")
        for error in result.errors:
            emit(f"[检索] 数据源 {error.source} 失败：{error.message[:100]}")

        detail = {
            "run_id": result.run_id,
            "raw": result.raw_count,
            "deduped": result.deduped_count,
            "returned": len(candidates),
            "failed_sources": [error.source for error in result.errors],
            "focus_promoted": promoted,
        }
        if not candidates:
            return {
                **stage.failed("检索未返回任何候选论文", **detail),
                "candidate_papers": [],
                "search_results": results_summary,
            }
        return {
            **stage.ok(**detail),
            "candidate_papers": candidates,
            "search_results": results_summary,
        }

    # ---------------------------- 3. 人工确认 ---------------------------- #

    def review_candidates(state: dict[str, Any]) -> dict[str, Any]:
        from langgraph.types import interrupt

        stage = StageTimer(STAGE_REVIEW)
        candidates = list(state.get("candidate_papers") or [])
        if not candidates:
            return {**stage.skipped("没有候选论文，无需确认"), "review_decision": {"decision": "reject"}}

        search_results = state.get("search_results") or {}
        focus_terms = list(search_results.get("focus_terms") or [])

        payload = {
            "stage": STAGE_REVIEW,
            "question": "以下候选论文是否进入下载？",
            "count": len(candidates),
            "focus_terms": focus_terms,
            "candidates": [
                _compact_candidate(index + 1, paper) for index, paper in enumerate(candidates)
            ],
            "options": ["approve", "reject", "select"],
            "hint": "select 时通过 selected 传入 paper_id 列表",
        }

        decision = interrupt(payload)
        data = decision if isinstance(decision, dict) else {"decision": str(decision or "")}
        kind = str(data.get("decision") or data.get("action") or "").strip().lower()
        note = str(data.get("note") or "")
        selected = [str(item) for item in (data.get("selected") or []) if item]

        if kind == "select":
            wanted = set(selected)
            chosen = [paper for paper in candidates if paper.get("paper_id") in wanted]
            if not chosen:
                kind = "reject"
                note = note or "select 未匹配到任何候选，按驳回处理"
            else:
                kind = "approve"
        elif kind == "approve":
            chosen = candidates
        else:
            chosen = []
            if kind not in {"reject"}:
                note = note or f"未识别的决定 {kind!r}，按驳回处理"
            kind = "reject"

        emit(f"[确认] 决定={kind}｜进入下游 {len(chosen)} 篇")
        return {
            **stage.ok(decision=kind, passed=len(chosen), of=len(candidates)),
            "review_decision": {
                "decision": kind,
                "note": note,
                "selected": [paper.get("paper_id", "") for paper in chosen],
            },
            "candidate_papers": chosen,
        }

    # ---------------------------- 4. 下载 ---------------------------- #

    def download_papers(state: dict[str, Any]) -> dict[str, Any]:
        stage = StageTimer(STAGE_DOWNLOAD)
        options = WorkflowOptions.from_dict(state.get("options"))
        raw = list(state.get("candidate_papers") or [])
        if not raw:
            return {**stage.skipped("没有候选论文，跳过下载"), "downloaded_papers": []}

        papers = [PaperMetadata.from_dict(item) for item in raw]
        if options.download_limit:
            papers = papers[: options.download_limit]

        emit(f"[下载] 开始，共 {len(papers)} 篇")

        def on_one(result: Any) -> None:
            if result.ok:
                emit(f"[下载] {result.status:<10} {result.title[:50]}")
            else:
                emit(f"[下载] {result.status:<10} {result.title[:40]}｜{result.error_message[:60]}")

        try:
            results = services.download.download_many(
                papers,
                workers=options.workers,
                progress=on_one,
            )
        except Exception as exc:
            # 批量接口理论上不抛异常，这里兜住"连线程池都起不来"这类极端情况
            return {
                **stage.failed(f"下载失败：{type(exc).__name__}: {exc}"),
                "downloaded_papers": [],
            }

        downloaded: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for result in results:
            item = result.to_dict()
            if result.status == _STATUS_DOWNLOADED:
                downloaded.append(item)
            elif result.status == _STATUS_DUPLICATE:
                item["note"] = "内容与已入库论文相同，不重复解析"
                downloaded.append(item)
            else:
                failed.append(
                    failure(
                        STAGE_DOWNLOAD,
                        result.paper_id or result.candidate_id,
                        result.title,
                        result.error_message or result.status,
                    )
                )

        usable = sum(1 for item in downloaded if item.get("status") == _STATUS_DOWNLOADED)
        detail = {
            "requested": len(papers),
            "downloaded": usable,
            "duplicate": len(downloaded) - usable,
            "failed": len(failed),
        }
        if not downloaded:
            return {
                **stage.failed("没有成功下载任何论文", **detail),
                "downloaded_papers": [],
                "failed_papers": failed,
            }
        return {
            **stage.ok(**detail),
            "downloaded_papers": downloaded,
            "failed_papers": failed,
        }

    # ---------------------------- 5. 解析与结构化 ---------------------------- #

    def analyze_papers(state: dict[str, Any]) -> dict[str, Any]:
        stage = StageTimer(STAGE_ANALYZE)
        options = WorkflowOptions.from_dict(state.get("options"))
        downloaded = list(state.get("downloaded_papers") or [])

        targets = [
            item
            for item in downloaded
            if item.get("status") == _STATUS_DOWNLOADED and item.get("paper_id")
        ]
        if options.analysis_limit:
            targets = targets[: options.analysis_limit]
        if not targets:
            return {
                **stage.skipped("没有可解析的论文（下载失败或内容重复）"),
                "analyzed_papers": [],
            }

        analyzed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        emit(f"[解析] 开始，共 {len(targets)} 篇（每篇需调用本地模型，耗时较长）")

        for index, item in enumerate(targets, start=1):
            paper_id = str(item["paper_id"])
            title = str(item.get("title") or "")
            began = time.monotonic()
            emit(f"[解析] ({index}/{len(targets)}) {title[:50]}")
            try:
                outcome = services.analysis.analyze(paper_id)
            except Exception as exc:
                failed.append(
                    failure(STAGE_ANALYZE, paper_id, title, f"{type(exc).__name__}: {exc}")
                )
                emit(f"[解析] 失败 {title[:40]}｜{type(exc).__name__}")
                continue

            record = outcome.to_dict()
            record["pdf_path"] = item.get("pdf_path")
            record["focus_hits"] = item.get("focus_hits", 0)
            if outcome.ok:
                analyzed.append(record)
                emit(
                    f"[解析] 完成 {paper_id}｜{record.get('pages')} 页"
                    f"｜字段 {record.get('filled_fields')}"
                    f"｜证据 {record.get('evidence_passed')}/{record.get('evidence_total')}"
                    f"｜{round(time.monotonic() - began, 1)}s"
                )
            else:
                failed.append(
                    failure(
                        STAGE_ANALYZE,
                        paper_id,
                        title,
                        outcome.error_message or outcome.analysis_status or "分析未通过",
                    )
                )

        detail = {"requested": len(targets), "analyzed": len(analyzed), "failed": len(failed)}
        if not analyzed:
            return {
                **stage.failed("没有任何论文完成结构化分析", **detail),
                "analyzed_papers": [],
                "failed_papers": failed,
            }
        return {**stage.ok(**detail), "analyzed_papers": analyzed, "failed_papers": failed}

    # ---------------------------- 6. 分类打标 ---------------------------- #

    def classify_papers(state: dict[str, Any]) -> dict[str, Any]:
        stage = StageTimer(STAGE_CLASSIFY)
        analyzed = list(state.get("analyzed_papers") or [])
        if not analyzed:
            return {**stage.skipped("没有已分析的论文，跳过分类"), "classified_papers": []}

        classified: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        emit(f"[分类] 开始，共 {len(analyzed)} 篇")

        for index, item in enumerate(analyzed, start=1):
            paper_id = str(item.get("paper_id") or "")
            title = str(item.get("title") or "")
            emit(f"[分类] ({index}/{len(analyzed)}) {title[:50]}")
            try:
                outcome = services.classification.classify(paper_id)
            except Exception as exc:
                failed.append(
                    failure(STAGE_CLASSIFY, paper_id, title, f"{type(exc).__name__}: {exc}")
                )
                continue

            record = outcome.to_dict()
            record["pdf_path"] = item.get("pdf_path")
            record["evidence_passed"] = item.get("evidence_passed")
            record["evidence_total"] = item.get("evidence_total")
            record["evidence_valid"] = item.get("evidence_valid")
            if outcome.ok:
                classified.append(record)
                emit(
                    f"[分类] {paper_id}｜{record.get('path') or '未分类'}"
                    f"｜置信度 {record.get('confidence')}"
                    + ("｜待人工确认" if outcome.needs_review else "")
                )
            else:
                failed.append(
                    failure(
                        STAGE_CLASSIFY,
                        paper_id,
                        title,
                        outcome.error_message or ("缺少分析结果" if outcome.skipped else "分类失败"),
                    )
                )

        detail = {"requested": len(analyzed), "classified": len(classified), "failed": len(failed)}
        if not classified:
            return {
                **stage.failed("没有任何论文完成分类", **detail),
                "classified_papers": [],
                "failed_papers": failed,
            }
        return {
            **stage.ok(**detail, needs_review=sum(1 for item in classified if item.get("needs_review"))),
            "classified_papers": classified,
            "failed_papers": failed,
        }

    # ---------------------------- 7. 入库校验 ---------------------------- #

    def save_to_library(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
        """核对「元数据 / PDF 文件 / 分析记录 / 分类记录」四者是否齐全，并写入库索引。

        说明：论文登记、分析结果、分类结果在各自阶段已经落库，本节点**不重复写库**；
        它做的是入库前的一致性校验与索引落盘。缺文件或缺分析的论文会进
        ``failed_papers``，而不是静默算作"已入库"。
        """
        stage = StageTimer(STAGE_SAVE)
        classified = list(state.get("classified_papers") or [])
        if not classified:
            return {**stage.skipped("没有已分类论文，无需入库"), "library_entries": []}

        entries: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        index_failed: list[dict[str, Any]] = []
        stamped = now_iso()

        for item in classified:
            paper_id = str(item.get("paper_id") or "")
            title = str(item.get("title") or "")
            try:
                registry_row = services.registry.get_paper(paper_id) or {}
            except Exception:
                registry_row = {}

            if not registry_row:
                failed.append(failure(STAGE_SAVE, paper_id, title, "论文登记记录缺失"))
                continue

            pdf_path = item.get("pdf_path") or registry_row.get("file_path") or ""
            registry_path = registry_row.get("file_path") or ""
            # 下载记录与登记表必须指向同一个文件。两者不一致说明有一次修复/搬迁
            # 只改了一边，此时按"已入库"处理会掩盖真实问题（下游按登记表读文件）。
            mismatch = bool(
                item.get("pdf_path")
                and registry_path
                and Path(str(item["pdf_path"])).resolve() != Path(str(registry_path)).resolve()
            )
            pdf_exists = bool(pdf_path) and Path(str(pdf_path)).exists()

            try:
                analysis_row = services.analysis_store.get(paper_id) or {}
            except Exception:
                analysis_row = {}
            try:
                classification_row = services.classification_store.get(paper_id) or {}
            except Exception:
                classification_row = {}

            entry = {
                "paper_id": paper_id,
                "title": title or registry_row.get("title", ""),
                "year": registry_row.get("year") or item.get("year"),
                "pdf_path": str(pdf_path),
                "pdf_exists": pdf_exists,
                "file_hash": registry_row.get("file_hash") or "",
                "analysis_status": analysis_row.get("analysis_status", ""),
                "analysis_ok": bool(analysis_row.get("analysis_json")),
                "evidence_valid": item.get("evidence_valid"),
                "evidence_passed": item.get("evidence_passed"),
                "evidence_total": item.get("evidence_total"),
                "category": item.get("path") or _join_category(classification_row),
                "confidence": item.get("confidence"),
                "needs_review": bool(item.get("needs_review")),
                "tag_count": int(item.get("keywords") or 0)
                + int(item.get("methods") or 0)
                + int(item.get("applications") or 0),
                "filed_at": stamped,
            }

            if not pdf_exists:
                failed.append(
                    failure(STAGE_SAVE, paper_id, entry["title"], f"PDF 文件不存在：{pdf_path}")
                )
                continue
            if mismatch:
                failed.append(
                    failure(
                        STAGE_SAVE,
                        paper_id,
                        entry["title"],
                        f"下载记录与登记表路径不一致：{item.get('pdf_path')} ≠ {registry_path}",
                    )
                )
                continue
            if not entry["analysis_ok"]:
                failed.append(failure(STAGE_SAVE, paper_id, entry["title"], "分析结果缺失"))
                continue

            # 自动向量索引（阶段 6 / B-03）：入库后立即建索引，失败不影响入库。
            # ensure_indexed 是非破坏的：已有分块就跳过，不会重复写入。
            if _auto_index_enabled():
                try:
                    index_result = services.library.ensure_indexed(paper_id)
                except Exception as exc:  # noqa: BLE001 - 索引失败不该中断入库
                    index_result = {
                        "success": False,
                        "stage": "index",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                entry["index"] = index_result
                if index_result.get("success"):
                    emit(
                        f"[索引] {paper_id} "
                        + ("已存在，跳过" if index_result.get("skipped") else
                           f"新增 {index_result.get('vectors_added', 0)} 块")
                    )
                else:
                    index_failed.append(
                        {
                            "paper_id": paper_id,
                            "title": entry["title"],
                            "error": index_result.get("error") or "未知错误",
                        }
                    )
                    emit(f"[索引] {paper_id} 失败：{index_result.get('error')}")

            entries.append(entry)

        written: Path | None = None
        if entries:
            try:
                written = _update_library_index(services.library_dir, entries)
            except Exception as exc:
                # 索引文件写失败不算致命：SQLite 才是事实来源
                failed.append(failure(STAGE_SAVE, "", "库索引", f"写入索引失败：{exc}"))

        emit(f"[入库] 校验通过 {len(entries)} 篇，异常 {len(failed)} 篇")
        if written is not None:
            emit(f"[入库] 索引已更新：{written}")

        detail = {
            "verified": len(entries),
            "rejected": len(failed),
            "index": str(written) if written else "",
            "index_failed": len(index_failed),
        }
        if not entries:
            return {
                **stage.failed("没有任何论文通过入库校验", **detail),
                "library_entries": [],
                "failed_papers": failed,
                "index_failures": index_failed,
            }
        return {
            **stage.ok(**detail),
            "library_entries": entries,
            "failed_papers": failed,
            "index_failures": index_failed,
        }

    # ---------------------------- 8. 总结 ---------------------------- #

    def generate_summary(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
        stage = StageTimer(STAGE_SUMMARY)
        summary = _build_summary(state)
        thread_id = _thread_id(config)
        summary["thread_id"] = thread_id

        report_path: Path | None = None
        try:
            report_path = Path(services.report_dir) / f"{thread_id}.md"
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(_render_report(state, summary), encoding="utf-8")
            summary["report_path"] = str(report_path)
        except Exception as exc:
            summary["report_error"] = f"{type(exc).__name__}: {exc}"

        _update_run_record(services.config.runs_dir, thread_id, state, summary, report_path)

        emit(f"[总结] {summary['headline']}")
        if report_path is not None:
            emit(f"[总结] 报告：{report_path}")

        return {
            **stage.ok(headline=summary["headline"], report=str(report_path or "")),
            "execution_summary": summary,
        }

    nodes: dict[str, Callable[..., dict[str, Any]]] = {
        STAGE_PARSE_QUERY: parse_query,
        STAGE_SEARCH: search_papers,
        STAGE_REVIEW: review_candidates,
        STAGE_DOWNLOAD: download_papers,
        STAGE_ANALYZE: analyze_papers,
        STAGE_CLASSIFY: classify_papers,
        STAGE_SAVE: save_to_library,
        STAGE_SUMMARY: generate_summary,
    }

    if should_cancel is not None:
        from .state import WorkflowCancelled

        def _guarded(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
            # config 必须标注 RunnableConfig：LangGraph 按签名注入运行配置，
            # 标注成 Any 会被当成普通 state 字段（实测报 missing positional argument）。
            def _inner(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
                if should_cancel():
                    raise WorkflowCancelled("任务已在节点边界取消")
                return fn(state, config)

            _inner.__name__ = getattr(fn, "__name__", "node")
            _inner.__doc__ = getattr(fn, "__doc__", None)
            return _inner

        nodes = {name: _guarded(fn) for name, fn in nodes.items()}

    return nodes


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


def _auto_index_enabled() -> bool:
    """入库后是否自动建向量索引（默认开；PAPERFLOW_AUTO_INDEX=0 可关闭）。"""
    import os

    value = (os.environ.get("PAPERFLOW_AUTO_INDEX") or "1").strip().lower()
    return value not in ("0", "false", "no", "off")


def _query_from_parameters(parameters: dict[str, Any], options: WorkflowOptions) -> SearchQuery:
    """从状态里的参数还原检索查询（并再次校验）。"""
    query = SearchQuery(
        topic=str(parameters.get("topic") or ""),
        year_from=parameters.get("year_from"),
        year_to=parameters.get("year_to"),
        authors=list(parameters.get("authors") or []),
        venue=parameters.get("venue"),
        paper_type=parameters.get("paper_type"),
        limit=int(parameters.get("limit") or options.max_candidates),
        sources=list(parameters.get("sources") or []) or None,
        open_access_only=bool(parameters.get("open_access_only")),
        min_citation_count=parameters.get("min_citation_count"),
        sort_by=str(parameters.get("sort_by") or "relevance"),
    )
    query.validate()
    return query


def _year_label(parameters: dict[str, Any]) -> str:
    start = parameters.get("year_from")
    end = parameters.get("year_to")
    if start and end:
        return f"{start}–{end}"
    if start:
        return f"{start}–"
    if end:
        return f"–{end}"
    return "不限"


def _compact_candidate(rank: int, paper: dict[str, Any]) -> dict[str, Any]:
    """人工确认时展示的候选摘要（不含摘要全文，保持一屏可读）。"""
    return {
        "rank": rank,
        "paper_id": paper.get("paper_id", ""),
        "title": (paper.get("title") or "")[:160],
        "year": paper.get("year"),
        "venue": paper.get("publication") or "",
        "citations": paper.get("citation_count"),
        "open_access": bool(paper.get("is_open_access")),
        "has_pdf": bool(paper.get("pdf_url") or paper.get("arxiv_id")),
        "sources": paper.get("sources") or ([paper["source"]] if paper.get("source") else []),
        "focus_hits": paper.get("focus_hits", 0),
    }


def _join_category(record: dict[str, Any]) -> str:
    names = record.get("path_names") or []
    if isinstance(names, str):
        return names
    return " / ".join(str(name) for name in names)


def _update_library_index(directory: Path, entries: Sequence[dict[str, Any]]) -> Path:
    """把本次入库的论文合并进库索引（以 paper_id 去重，后者覆盖前者）。

    为什么在 SQLite 之外再存一份 JSON：
        SQLite 是事实来源，但"这个库里有哪些论文、分类是什么、什么时候入库的"
        需要一个**人能直接读**的视图，也方便下游（RAG/导出）不写 SQL 就能遍历。
        两者冲突时以 SQLite 为准——本函数只做投影，不参与判定。
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    index_path = directory / "index.json"

    existing: dict[str, Any] = {}
    if index_path.exists():
        try:
            payload = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("papers"), dict):
                existing = payload["papers"]
        except (json.JSONDecodeError, OSError):
            existing = {}

    for entry in entries:
        key = str(entry.get("paper_id") or "")
        if key:
            existing[key] = dict(entry)

    payload = {
        "updated_at": now_iso(),
        "count": len(existing),
        "papers": existing,
    }
    # 原子写：先写临时文件再替换，避免中断时留下半截 JSON
    temp_path = index_path.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(index_path)
    return index_path


def _thread_id(config: dict[str, Any] | None) -> str:
    if isinstance(config, dict):
        configurable = config.get("configurable") or {}
        thread = configurable.get("thread_id")
        if thread:
            return str(thread)
    return "workflow"


def _count_by_status(failures: Sequence[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in failures:
        stage = str(item.get("stage") or "")
        counts[stage] = counts.get(stage, 0) + 1
    return counts


def _build_summary(state: dict[str, Any]) -> dict[str, Any]:
    parameters = state.get("search_parameters") or {}
    search = state.get("search_results") or {}
    candidates = state.get("candidate_papers") or []
    downloaded = state.get("downloaded_papers") or []
    analyzed = state.get("analyzed_papers") or []
    classified = state.get("classified_papers") or []
    entries = state.get("library_entries") or []
    failures = list(state.get("failed_papers") or [])
    index_failures = list(state.get("index_failures") or [])
    stage_status = state.get("stage_status") or {}
    options = WorkflowOptions.from_dict(state.get("options"))

    usable_downloads = [item for item in downloaded if item.get("status") == _STATUS_DOWNLOADED]
    duplicates = len(downloaded) - len(usable_downloads)
    failed_by_stage = _count_by_status(failures)

    total_seconds = sum(
        float(entry.get("seconds") or 0)
        for entry in stage_status.values()
        if isinstance(entry, dict)
    )

    summary = {
        "mode": options.mode,
        "user_query": state.get("user_query", ""),
        "topic": parameters.get("topic", ""),
        "topic_original": parameters.get("topic_original", ""),
        "years": _year_label(parameters),
        "focus_terms": list(parameters.get("focus_terms") or []),
        "parsed_by": parameters.get("parsed_by", ""),
        "counts": {
            "raw": search.get("raw_count", 0),
            "deduped": search.get("deduped_count", 0),
            "candidates": len(candidates),
            "downloaded": len(usable_downloads),
            "duplicate": duplicates,
            "analyzed": len(analyzed),
            "classified": len(classified),
            "saved": len(entries),
            "indexed": sum(
                1 for item in entries if (item.get("index") or {}).get("success")
            ),
            "index_failed": len(index_failures),
            "failed": len(failures),
        },
        "index_failures": index_failures,
        "failed_by_stage": failed_by_stage,
        "failures": failures,
        "needs_review": [
            {
                "paper_id": item.get("paper_id"),
                "title": item.get("title"),
                "category": item.get("path"),
                "confidence": item.get("confidence"),
                "reasons": item.get("review_reasons") or [],
            }
            for item in classified
            if item.get("needs_review")
        ],
        "stages": {
            name: {
                "label": data.get("label", STAGE_LABELS.get(name, name)),
                "status": data.get("status"),
                "seconds": data.get("seconds"),
                "detail": data.get("detail") or {},
            }
            for name, data in stage_status.items()
            if isinstance(data, dict)
        },
        "total_seconds": round(total_seconds, 1),
        "started_at": state.get("started_at", ""),
        "finished_at": now_iso(),
    }

    summary["headline"] = _headline(summary)
    return summary


def _headline(summary: dict[str, Any]) -> str:
    counts = summary["counts"]
    parts = [f"候选 {counts['candidates']}"]
    if summary["mode"] != MODE_SEARCH:
        parts.append(f"下载 {counts['downloaded']}")
    if summary["mode"] == "full":
        parts.append(f"分析 {counts['analyzed']}")
        parts.append(f"入库 {counts['saved']}")
    if counts["failed"]:
        parts.append(f"失败 {counts['failed']}")
    return "｜".join(parts)


_CN_ORDINALS = "一二三四五六七八九十"


def _render_report(state: dict[str, Any], summary: dict[str, Any]) -> str:
    """生成人类可读的 Markdown 报告。

    小节编号在最后统一生成：条件小节（待确认/失败/入库/候选）会缺省，
    若在写每节时硬编码"三、四、五"，缺省时就会出现"一、二、六"这种断号。
    """
    counts = summary["counts"]
    mode_label = MODE_LABELS.get(summary["mode"], summary["mode"])
    sections: list[tuple[str, list[str]]] = []

    # ---- 各阶段状态 ---- #
    stage_lines = [
        "| 阶段 | 状态 | 耗时(s) | 明细 |",
        "| --- | --- | --- | --- |",
    ]
    for name in (
        STAGE_PARSE_QUERY,
        STAGE_SEARCH,
        STAGE_REVIEW,
        STAGE_DOWNLOAD,
        STAGE_ANALYZE,
        STAGE_CLASSIFY,
        STAGE_SAVE,
    ):
        data = summary["stages"].get(name)
        if not data:
            stage_lines.append(f"| {STAGE_LABELS.get(name, name)} | 未执行 | - | - |")
            continue
        detail = data.get("detail") or {}
        detail_text = "，".join(f"{key}={value}" for key, value in detail.items() if value != "")
        stage_lines.append(
            f"| {data.get('label', name)} | {data.get('status')} | "
            f"{data.get('seconds', '-')} | {detail_text or '-'} |"
        )
    sections.append(("各阶段执行状态", stage_lines))

    # ---- 数量概览 ---- #
    overview = [
        f"- 原始召回：{counts['raw']} 条，去重后 {counts['deduped']} 条",
        f"- 候选论文：{counts['candidates']} 篇",
        f"- 成功下载：{counts['downloaded']} 篇（重复跳过 {counts['duplicate']} 篇）",
        f"- 完成分析：{counts['analyzed']} 篇",
        f"- 完成分类：{counts['classified']} 篇",
        f"- 已入库：{counts['saved']} 篇",
    ]
    if summary["mode"] == MODE_SEARCH:
        overview += ["", "> 本次为「只检索」模式，未下载任何 PDF。"]
    sections.append(("数量概览", overview))

    # ---- 待确认 ---- #
    if summary["needs_review"]:
        body = []
        for item in summary["needs_review"]:
            reasons = "；".join(item["reasons"]) or "置信度低于阈值"
            body.append(
                f"- `{item['paper_id']}` {item['title'][:60]} → "
                f"{item['category'] or '未分类'}（confidence={item['confidence']}）：{reasons}"
            )
        sections.append(("待人工确认的分类", body))

    # ---- 失败明细 ---- #
    if summary["failures"]:
        body = ["| 阶段 | 论文 | 原因 |", "| --- | --- | --- |"]
        for item in summary["failures"]:
            title = (item.get("title") or item.get("paper_id") or "-")[:50]
            reason = (item.get("reason") or "").replace("|", "/")[:120]
            body.append(f"| {item.get('stage_label', item.get('stage'))} | {title} | {reason} |")
        sections.append(("失败明细", body))

    # ---- 入库清单 ---- #
    entries = state.get("library_entries") or []
    if entries:
        body = [
            "| paper_id | 年份 | 分类 | 置信度 | 证据 | 标签数 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for entry in entries:
            evidence = (
                f"{entry.get('evidence_passed')}/{entry.get('evidence_total')}"
                if entry.get("evidence_total")
                else "-"
            )
            body.append(
                f"| `{entry.get('paper_id')}` | {entry.get('year') or '-'} | "
                f"{entry.get('category') or '-'} | {entry.get('confidence') or '-'} | "
                f"{evidence} | {entry.get('tag_count', 0)} |"
            )
        sections.append(("入库清单", body))

    # ---- 候选列表（非全流程时才有意义）---- #
    candidates = state.get("candidate_papers") or []
    if candidates and summary["mode"] != MODE_FULL:
        body = [
            "| # | 标题 | 年份 | 来源 | 被引 | OA |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for index, paper in enumerate(candidates, start=1):
            title = (paper.get("title") or "").replace("|", "/")[:70]
            sources = ",".join(paper.get("sources") or [])
            body.append(
                f"| {index} | {title} | {paper.get('year') or '-'} | {sources} | "
                f"{paper.get('citation_count') or 0} | {'是' if paper.get('is_open_access') else '否'} |"
            )
        sections.append(("候选论文", body))

    lines: list[str] = [
        "# PaperFlow 任务报告",
        "",
        f"- 任务：{summary['user_query']}",
        f"- 主题：{summary['topic']}（{summary['topic_original']}）",
        f"- 年份：{summary['years']}",
        f"- 偏好：{'、'.join(summary['focus_terms']) or '无'}",
        f"- 模式：{mode_label}",
        f"- 开始：{summary['started_at']}　结束：{summary['finished_at']}　耗时：{summary['total_seconds']}s",
    ]

    for index, (title, body) in enumerate(sections):
        ordinal = _CN_ORDINALS[index] if index < len(_CN_ORDINALS) else str(index + 1)
        lines += ["", f"## {ordinal}、{title}", "", *body]

    lines.append("")
    return "\n".join(lines)


def _update_run_record(
    runs_dir: Path,
    thread_id: str,
    state: dict[str, Any],
    summary: dict[str, Any],
    report_path: Path | None,
) -> None:
    """把本次运行的最终状态落到 ``data/library/runs/<thread>.json``。

    检查点库里也有同样的状态，但那是 LangGraph 的内部格式（msgpack + 版本相关），
    不适合人读或跨版本迁移。这里单独存一份与框架无关的快照。
    """
    try:
        runs_dir = Path(runs_dir)
        runs_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "thread_id": thread_id,
            "user_query": state.get("user_query", ""),
            "options": state.get("options", {}),
            "search_parameters": state.get("search_parameters", {}),
            "search_results": {
                key: value
                for key, value in (state.get("search_results") or {}).items()
                if key != "query"
            },
            "candidates": [
                {
                    "paper_id": paper.get("paper_id"),
                    "title": paper.get("title"),
                    "year": paper.get("year"),
                    "sources": paper.get("sources"),
                    "focus_hits": paper.get("focus_hits", 0),
                }
                for paper in state.get("candidate_papers") or []
            ],
            "downloaded": [
                {
                    "paper_id": item.get("paper_id"),
                    "title": item.get("title"),
                    "status": item.get("status"),
                    "pdf_path": item.get("pdf_path"),
                    "download_source": item.get("download_source"),
                }
                for item in state.get("downloaded_papers") or []
            ],
            "analyzed": [
                {
                    "paper_id": item.get("paper_id"),
                    "parse_status": item.get("parse_status"),
                    "filled_fields": item.get("filled_fields"),
                    "evidence_passed": item.get("evidence_passed"),
                    "evidence_total": item.get("evidence_total"),
                }
                for item in state.get("analyzed_papers") or []
            ],
            "classified": [
                {
                    "paper_id": item.get("paper_id"),
                    "path": item.get("path"),
                    "confidence": item.get("confidence"),
                    "needs_review": item.get("needs_review"),
                }
                for item in state.get("classified_papers") or []
            ],
            "library_entries": state.get("library_entries") or [],
            "failed_papers": state.get("failed_papers") or [],
            "stage_status": state.get("stage_status") or {},
            "summary": summary,
            "report": str(report_path) if report_path else "",
        }
        target = runs_dir / f"{thread_id}.json"
        temp = target.with_suffix(".json.tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(target)
    except Exception:
        # 快照失败不影响任务结果（报告与数据库仍然有效）
        return
