"""分类编排：读分析结果 → 模型分类 → 对齐体系 → 入库 → 人工修改。

为什么分类要依赖阶段 3 的结果
------------------------------
只给标题和摘要，模型只能猜方向；给了研究问题、方法、实验内容，
才能区分 "Transformer"（架构）与 "机器翻译"（任务）。
因此默认要求论文已有结构化分析；确实需要时可用 ``allow_title_only``
显式降级，并在记录里留下标记（这类结果一律进人工确认队列）。

人工修改的处理
--------------
修改走 :meth:`ClassificationStore.apply_manual`，保留 ``auto_*`` 快照，
状态改为 ``edited``（或 ``reviewed``）。这样"机器判了什么、人改成了什么"
同时可查，才能评估分类器的实际准确率。
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Callable, Sequence

from app.analysis.store import AnalysisStore

from .category_schema import CategoryNode, Taxonomy, load_taxonomy
from .classifier import (
    Classification,
    ClassificationError,
    ClassificationInput,
    PaperClassifier,
    build_classification_input,
)
from .store import STATUS_AUTO, STATUS_EDITED, STATUS_REVIEWED, ClassificationStore
from .tag_generator import (
    TAG_APPLICATION,
    TAG_KEYWORD,
    TAG_METHOD,
    Tag,
    TagGenerator,
    TagSet,
)

#: 分类结果状态：因缺少分析而跳过
SKIP_NO_ANALYSIS = "no_analysis"

ProgressCallback = Callable[["ClassificationOutcome"], None]


@dataclass
class ClassificationOutcome:
    """单篇分类的结果摘要。"""

    paper_id: str
    title: str
    status: str = STATUS_AUTO
    path_display: str = ""
    confidence: float = 0.0
    needs_review: bool = False
    review_reasons: list[str] = field(default_factory=list)
    keyword_count: int = 0
    method_count: int = 0
    application_count: int = 0
    error_message: str = ""
    from_cache: bool = False
    elapsed_seconds: float = 0.0
    #: 是否因缺分析而跳过
    skipped: bool = False

    @property
    def ok(self) -> bool:
        return not self.error_message and not self.skipped

    def to_dict(self) -> dict[str, object]:
        return {
            "paper_id": self.paper_id,
            "title": self.title,
            "status": self.status,
            "path": self.path_display,
            "confidence": round(self.confidence, 3),
            "needs_review": self.needs_review,
            "review_reasons": list(self.review_reasons),
            "keywords": self.keyword_count,
            "methods": self.method_count,
            "applications": self.application_count,
            "error_message": self.error_message,
            "skipped": self.skipped,
            "from_cache": self.from_cache,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


class ClassificationService:
    """自动分类与标签管理的编排入口。"""

    def __init__(
        self,
        taxonomy: Taxonomy | None = None,
        classifier: PaperClassifier | None = None,
        store: ClassificationStore | None = None,
        analysis_store: AnalysisStore | None = None,
        registry: object | None = None,
    ) -> None:
        self.taxonomy = taxonomy or load_taxonomy()
        self.classifier = classifier or PaperClassifier(taxonomy=self.taxonomy)
        # 无解析目录可写时的签名内存兜底（测试替身场景）
        self._mem_signatures: dict[str, str] = {}
        self.store = store or ClassificationStore()
        self.analysis_store = analysis_store or AnalysisStore()

        if registry is None:
            from data.database.paper_registry import PaperRegistry

            registry = PaperRegistry()
        self.registry = registry

        self.tagger = TagGenerator(self.taxonomy)

    # ---------------------------- 单篇 ---------------------------- #

    def classify(
        self,
        paper_id: str,
        force: bool = False,
        max_retries: int = 1,
        allow_title_only: bool = False,
    ) -> ClassificationOutcome:
        """对单篇论文分类。失败返回带 error 的结果，不抛异常。"""
        started = time.monotonic()

        record = self.registry.get_paper(paper_id)
        title = (record or {}).get("title") or ""
        from app.llm.usage import current_caller

        caller_token = current_caller.set("classification")
        try:
            return self._classify_inner(paper_id, title, force=force, max_retries=max_retries, allow_title_only=allow_title_only, started=started)
        finally:
            current_caller.reset(caller_token)

    def _classify_inner(
        self,
        paper_id: str,
        title: str,
        *,
        force: bool,
        max_retries: int,
        allow_title_only: bool,
        started: float,
    ) -> ClassificationOutcome:
        if not force:
            existing = self.store.get(paper_id)
            if existing is not None and existing["status"] in (STATUS_EDITED, STATUS_REVIEWED):
                # 人工确认/修改过的结果不覆盖，避免把人的判断冲掉
                return self._outcome_from_record(existing, started, from_cache=True)
            if existing is not None:
                # Phase 5（O-C2）：签名校验——分析内容/体系/提示词/模型任一变化即重算，
                # 防止"升级提示词后仍在读旧分类"。签名文件缺失视为过期。
                if self._classification_cache_valid(paper_id):
                    return self._outcome_from_record(existing, started, from_cache=True)

        inputs, error = self._build_inputs(paper_id, title, allow_title_only)
        if inputs is None:
            return ClassificationOutcome(
                paper_id=paper_id,
                title=title,
                status=SKIP_NO_ANALYSIS,
                error_message=error or "缺少结构化分析结果",
                skipped=True,
                elapsed_seconds=time.monotonic() - started,
            )

        try:
            classification = self.classifier.classify(inputs, max_retries=max_retries)
        except ClassificationError as exc:
            return ClassificationOutcome(
                paper_id=paper_id,
                title=title,
                error_message=f"分类失败：{exc.message}",
                elapsed_seconds=time.monotonic() - started,
            )
        except Exception as exc:  # 模型不可用等
            return ClassificationOutcome(
                paper_id=paper_id,
                title=title,
                error_message=f"{type(exc).__name__}: {exc}",
                elapsed_seconds=time.monotonic() - started,
            )

        if allow_title_only:
            classification.review_reasons.append("仅用标题/摘要分类（缺少结构化分析），需人工确认")
            classification.needs_review = True

        self.store.save(classification)
        saved = self.store.get(paper_id) or {}
        self._write_classification_signature(paper_id)
        outcome = self._outcome_from_record(saved, started, from_cache=False)
        outcome.keyword_count = len(classification.keywords)
        outcome.method_count = len(classification.methods)
        outcome.application_count = len(classification.applications)
        return outcome

    # ---------------------------- 批量 ---------------------------- #

    def classify_pending(
        self,
        limit: int | None = None,
        force: bool = False,
        max_retries: int = 1,
        allow_title_only: bool = False,
        progress: ProgressCallback | None = None,
    ) -> list[ClassificationOutcome]:
        """对尚未分类的论文批量分类。

        跳过条件：已有分类记录且非 force；缺少分析结果且不允许降级。
        """
        papers = list(self.registry.list_papers())
        done = set() if force else self.store.classified_paper_ids()
        pending = [paper for paper in papers if paper["paper_id"] not in done]

        if limit is not None:
            pending = pending[: int(limit)]

        outcomes: list[ClassificationOutcome] = []
        for paper in pending:
            outcome = self.classify(
                paper["paper_id"],
                force=force,
                max_retries=max_retries,
                allow_title_only=allow_title_only,
            )
            outcomes.append(outcome)
            if progress is not None:
                progress(outcome)
        return outcomes

    # ---------------------------- 人工修改 ---------------------------- #

    def edit(
        self,
        paper_id: str,
        *,
        l1: str | None = None,
        l2: str | None = None,
        l3: str | None = None,
        keywords: Sequence[str] | None = None,
        methods: Sequence[str] | None = None,
        applications: Sequence[str] | None = None,
        add_keywords: Sequence[str] | None = None,
        add_methods: Sequence[str] | None = None,
        add_applications: Sequence[str] | None = None,
        remove_tags: Sequence[str] | None = None,
        note: str = "",
        mark_reviewed: bool = False,
    ) -> dict[str, object]:
        """人工修改分类与标签。

        语义：
            ``keywords`` / ``methods`` / ``applications`` —— **整体替换**该类型（全部标记 user）；
            ``add_*`` —— 在现有基础上追加；
            ``remove_tags`` —— 从三种类型中一并删除；
            ``mark_reviewed`` —— 仅标记"已人工确认"，不改内容。

        Returns:
            ``{"success": bool, "message": str, "record": dict|None}``
        """
        existing = self.store.get(paper_id)
        if existing is None:
            return {"success": False, "message": f"{paper_id} 尚未分类，无法修改", "record": None}

        has_changes = any(
            [
                l1,
                l2,
                l3,
                keywords is not None,
                methods is not None,
                applications is not None,
                add_keywords,
                add_methods,
                add_applications,
                remove_tags,
                mark_reviewed,
            ]
        )
        if not has_changes:
            return {"success": False, "message": "没有指定任何要修改的内容", "record": existing}

        # ---------- 分类路径 ----------
        path_ids = list(existing["path_ids"])
        path_names = list(existing["path_names"])

        if l1 or l2 or l3:
            resolved, error = self._resolve_edit_path(l1, l2, l3, existing)
            if error:
                return {"success": False, "message": error, "record": existing}
            path_ids, path_names = resolved

        # ---------- 标签 ----------
        current = self._current_tag_set(paper_id)
        tags_changed = False

        for tag_type, replacement, additions in (
            (TAG_KEYWORD, keywords, add_keywords),
            (TAG_METHOD, methods, add_methods),
            (TAG_APPLICATION, applications, add_applications),
        ):
            if replacement is not None:
                replaced = self.tagger.replace_tags(tag_type, replacement)
                self._set_bucket(current, tag_type, replaced.by_type(tag_type))
                tags_changed = True
            if additions:
                current = self.tagger.merge_user_tags(current, tag_type, add=list(additions))
                tags_changed = True

        if remove_tags:
            for tag_type in (TAG_KEYWORD, TAG_METHOD, TAG_APPLICATION):
                current = self.tagger.merge_user_tags(current, tag_type, remove=list(remove_tags))
            tags_changed = True

        tag_updates: dict[str, Sequence[Tag]] | None = None
        if tags_changed:
            tag_updates = {
                TAG_KEYWORD: current.keywords,
                TAG_METHOD: current.methods,
                TAG_APPLICATION: current.applications,
            }

        only_marking = mark_reviewed and not (l1 or l2 or l3 or tags_changed)

        success = self.store.apply_manual(
            paper_id,
            path_ids=path_ids,
            path_names=path_names,
            tags=tag_updates,
            note=note,
            mark_reviewed_only=only_marking,
        )
        if not success:
            return {"success": False, "message": "保存失败", "record": existing}

        record = self.store.get(paper_id)
        message = "已标记为人工确认" if only_marking else "已保存人工修改"
        return {"success": True, "message": message, "record": record}

    @staticmethod
    def _set_bucket(tag_set: TagSet, tag_type: str, tags: list[Tag]) -> None:
        if tag_type == TAG_KEYWORD:
            tag_set.keywords = tags
        elif tag_type == TAG_METHOD:
            tag_set.methods = tags
        else:
            tag_set.applications = tags

    def _current_tag_set(self, paper_id: str) -> TagSet:
        """从库中还原当前标签集合。"""
        record = self.store.get(paper_id) or {}
        tag_set = TagSet()
        for tag in record.get("tags", []):
            item = Tag(text=tag["tag"], tag_type=tag["tag_type"], source=tag["source"])
            if item.tag_type == TAG_KEYWORD:
                tag_set.keywords.append(item)
            elif item.tag_type == TAG_METHOD:
                tag_set.methods.append(item)
            else:
                tag_set.applications.append(item)
        return tag_set

    def _resolve_edit_path(
        self,
        l1: str | None,
        l2: str | None,
        l3: str | None,
        existing: dict,
    ) -> tuple[tuple[list[str], list[str]], str | None]:
        """把人工输入的分类名/ID 解析成路径。"""
        names: list[str] = []
        ids: list[str] = []

        first = l1 or (existing["path_names"][0] if existing["path_names"] else None)
        if not first:
            return ([], []), "必须指定一级分类"

        node = self.taxonomy.resolve(first)
        if node is None:
            return ([], []), f"一级分类不在体系内：{first}"
        if node.parent_id is not None:
            return ([], []), f"{first} 不是一级分类，请改用 {node.l1}"

        names.append(node.name)
        ids.append(node.id)

        for depth, raw in ((1, l2), (2, l3)):
            if not raw:
                break
            current_id = ids[-1]
            child = self._child_by_label(current_id, raw)
            if child is None:
                return ([], []), f"「{raw}」不是「{names[-1]}」下的分类"
            names.append(child.name)
            ids.append(child.id)

        return (ids, names), None

    def _child_by_label(self, parent_id: str, label: str) -> CategoryNode | None:
        node = self.taxonomy.resolve(label)
        if node is not None and node.parent_id == parent_id:
            return node
        for child in self.taxonomy.children(parent_id):
            normalized = label.strip().lower()
            if child.id == label or child.name.lower() == normalized:
                return child
            if any(alias.lower() == normalized for alias in child.aliases):
                return child
        return None

    # ---------------------------- 查询 ---------------------------- #

    def review_queue(self, limit: int = 50) -> list[dict]:
        """待人工确认队列（按置信度升序，最不确定的排前面）。"""
        records = self.store.list_records(needs_review=True, limit=limit)
        return sorted(records, key=lambda item: float(item.get("confidence") or 0.0))

    def status(self, paper_id: str | None = None) -> dict[str, object]:
        if paper_id:
            record = self.store.get(paper_id)
            return {"found": record is not None, "record": record}
        return {
            "registry_total": len(self.registry.list_papers()),
            "classified": len(self.store.classified_paper_ids()),
            "taxonomy": {
                "version": self.taxonomy.version,
                "name": self.taxonomy.name,
                "source": str(self.taxonomy.source_path) if self.taxonomy.source_path else "",
                **self.taxonomy.statistics(),
            },
            "stats": self.store.stats(),
            "database": str(self.store.db_path),
        }

    def list_by_category(self, l1: str, limit: int = 50) -> list[dict]:
        return self.store.list_records(l1=l1, limit=limit)

    def list_by_tag(self, tag: str, limit: int = 50) -> list[dict]:
        return self.store.list_by_tag(tag, limit=limit)

    # ---------------------------- 内部 ---------------------------- #

    def _build_inputs(
        self,
        paper_id: str,
        title: str,
        allow_title_only: bool,
    ) -> tuple[ClassificationInput | None, str | None]:
        """组装分类输入：优先用阶段 3 的结构化分析。"""
        analysis = self.analysis_store.load_analysis(paper_id)
        parsed = self.analysis_store.load_parsed(paper_id)
        abstract = parsed.abstract if parsed else ""
        final_title = (analysis.title if analysis else "") or title or (parsed.title if parsed else "")

        if analysis is not None:
            inputs = build_classification_input(analysis, abstract=abstract)
            inputs.title = final_title or inputs.title
            return inputs, None

        if not allow_title_only:
            return None, "缺少结构化分析结果，请先运行阶段 3（或使用 --title-only 降级分类）"

        if not final_title and not abstract:
            return None, "既没有分析结果，也没有标题/摘要，无法分类"

        return (
            ClassificationInput(
                paper_id=paper_id,
                title=final_title,
                abstract=abstract,
            ),
            None,
        )

    def _classification_signature(self, paper_id: str) -> tuple[str, str | Path]:
        """缓存签名：分析内容 + 分类提示词 + 分类体系大纲 + 模型名（O-C2）。

        签名载体优先用解析目录的 sidecar 文件；analysis_store 为测试替身
        （无 parsed_path）时回退到实例内存字典——语义一致，只是不跨进程。
        """
        from app.core.cache_keys import content_signature

        row = None
        get = getattr(self.analysis_store, "get", None)
        if callable(get):
            row = get(paper_id)
        else:
            load_analysis = getattr(self.analysis_store, "load_analysis", None)
            row = load_analysis(paper_id) if callable(load_analysis) else None
        if isinstance(row, dict):
            analysis_text = str(row.get("analysis_json") or "")
        elif row is not None:
            try:
                analysis_text = row.model_dump_json()
            except Exception:
                analysis_text = str(row)
        else:
            analysis_text = ""
        prompt_text = str(getattr(self.classifier, "prompt_template", ""))
        taxonomy_text = str(self.taxonomy.to_prompt_outline())
        signature = content_signature(
            {
                "analysis_sha1": hashlib.sha1(analysis_text.encode("utf-8")).hexdigest()[:16]
                if analysis_text
                else "missing",
                "prompt_sha1": hashlib.sha1(prompt_text.encode("utf-8")).hexdigest()[:16],
                "taxonomy_sha1": hashlib.sha1(taxonomy_text.encode("utf-8")).hexdigest()[:16],
                "provider": getattr(self.classifier, "provider", "ollama"),
                "config_id": getattr(self.classifier, "config_id", None) or "",
                "model": getattr(self.classifier, "model", ""),
            }
        )
        parsed_path_fn = getattr(self.analysis_store, "parsed_path", None)
        if callable(parsed_path_fn):
            sidecar: str | Path = parsed_path_fn(paper_id).parent / f"{paper_id}.cls.sig.json"
        else:
            sidecar = f"memory::{paper_id}"
        return signature, sidecar

    def _classification_cache_valid(self, paper_id: str) -> bool:
        from app.core.cache_keys import signature_matches

        signature, sidecar = self._classification_signature(paper_id)
        if isinstance(sidecar, str) and sidecar.startswith("memory::"):
            return self._mem_signatures.get(paper_id) == signature
        try:
            return signature_matches(Path(sidecar), signature)
        except Exception:
            return False

    def _write_classification_signature(self, paper_id: str) -> None:
        from app.core.cache_keys import write_signature

        signature, sidecar = self._classification_signature(paper_id)
        if isinstance(sidecar, str) and sidecar.startswith("memory::"):
            self._mem_signatures[paper_id] = signature
            return
        try:
            write_signature(Path(sidecar), signature, meta={"model": getattr(self.classifier, "model", "")})
        except Exception:
            pass  # 写失败 → 下次重算，安全方向

    def _outcome_from_record(
        self,
        record: dict,
        started: float,
        from_cache: bool,
    ) -> ClassificationOutcome:
        tags = record.get("tags") or []
        return ClassificationOutcome(
            paper_id=record["paper_id"],
            title=record.get("title") or "",
            status=record.get("status") or STATUS_AUTO,
            path_display=" / ".join(record.get("path_names") or []) or "（未分类）",
            confidence=float(record.get("confidence") or 0.0),
            needs_review=bool(record.get("needs_review")),
            review_reasons=list(record.get("review_reasons") or []),
            keyword_count=sum(1 for tag in tags if tag["tag_type"] == TAG_KEYWORD),
            method_count=sum(1 for tag in tags if tag["tag_type"] == TAG_METHOD),
            application_count=sum(1 for tag in tags if tag["tag_type"] == TAG_APPLICATION),
            from_cache=from_cache,
            elapsed_seconds=time.monotonic() - started,
        )
