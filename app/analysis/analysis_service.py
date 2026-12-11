"""分析编排：解析 → 结构化抽取 → 证据核验 → 落库。

为什么要单独一层
----------------
`pdf_parser` 只解析，`paper_analyzer` 只管「让模型输出合法 JSON」，
本模块负责把两者串起来，并补上两件**必须由编排层做**的事：

1. **证据核验**：模型给出的 ``quote`` 是否真的在 PDF 对应页出现过。
   这是"不允许把推测当事实"的**可机器验证**手段——提示词只能请求模型别编，
   核验才能发现它编了。核验失败的证据不会被静默删除，而是标记并计数。
2. **状态与持久化**：解析产物落 JSON 文件，结构化结果落 ``paper_analysis`` 表，
   并把 ``needs_ocr`` / 模型不可用 / JSON 非法等情形记成明确状态，便于批量重试。

与既有系统的边界
----------------
- 论文元数据仍由 ``PaperRegistry`` 管理，本模块只读不写那套表。
- 不修改 ``papers.index_status``（语义是向量索引状态，与本模块无关）。
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

from app.llm.client import OllamaError

from .paper_analyzer import PaperAnalyzer, StructuredAnalysisError
from .pdf_parser import load_page_texts, parse_pdf
from .schemas import (
    FIELD_LABELS,
    AnalysisField,
    EvidenceCheck,
    PaperAnalysis,
    ParsedPaper,
)
from .store import (
    ANALYSIS_FAILED,
    ANALYSIS_OK,
    ANALYSIS_SKIPPED,
    PARSE_FAILED,
    PARSE_NEEDS_OCR,
    PARSE_PARSED,
    AnalysisStore,
)

#: 证据片段最短长度：太短的引文（如 "the model"）在任何论文里都能匹配上，核验没有意义
MIN_QUOTE_CHARS = 15

ProgressCallback = Callable[["AnalysisOutcome"], None]


@dataclass
class AnalysisOutcome:
    """单篇论文的分析结果摘要。"""

    paper_id: str
    title: str
    parse_status: str = ""
    analysis_status: str = ""
    pages: int = 0
    sections: int = 0
    filled_fields: int = 0
    #: 证据核验：总条数 / 通过条数
    evidence_total: int = 0
    evidence_passed: int = 0
    evidence_valid: bool | None = None
    #: 逐条核验明细（失败项会写入告警）
    checks: list[EvidenceCheck] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error_message: str = ""
    #: 是否直接返回了缓存结果（未调用模型）
    from_cache: bool = False
    elapsed_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.analysis_status == ANALYSIS_OK

    def to_dict(self) -> dict[str, object]:
        return {
            "paper_id": self.paper_id,
            "title": self.title,
            "parse_status": self.parse_status,
            "analysis_status": self.analysis_status,
            "pages": self.pages,
            "sections": self.sections,
            "filled_fields": self.filled_fields,
            "evidence_total": self.evidence_total,
            "evidence_passed": self.evidence_passed,
            "evidence_valid": self.evidence_valid,
            "warnings": list(self.warnings),
            "error_message": self.error_message,
            "from_cache": self.from_cache,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


# --------------------------------------------------------------------------- #
# 证据核验
# --------------------------------------------------------------------------- #


def _compact(text: str) -> str:
    """构造"只有字母数字"的紧凑形式，用于证据核验。

    为什么要去掉全部标点与空白：
        PDF 抽取的文本与模型抄写的原文，差异几乎总是格式性的——
        行尾连字符（``position-\\nwise``）、多余换行、``N = 6`` 与 ``N=6``、
        全角/半角符号、甚至 ``2014`` 被写成 ``2.014``。
        保留标点会让这些**格式差异**被误判成**内容改写**，从而把真证据判成假。

    为什么先做 NFKC：
        PDF 里 ``first`` 常以连字 ``ﬁrst``（U+FB01）出现。NFKC 会把连字
        归一为普通字母，否则这类词永远匹配不上（实测正是它导致整条引文失败）。

    代价（已在文档说明）：无法区分"标点级抄写错误"与"PDF 排版差异"，
    因此核验通过只代表"这段文字确实出现在论文中"，不代表逐字符无误。
    """
    normalized = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", normalized.lower())


#: 版式噪声行：孤立页码、图表标题。跨页拼接时它们会插进句子中间，
#: 导致"句子本连续、拼接后不连续"（实测：第 2 页末尾页码 `2` + 第 3 页开头
#: `Figure 1: ...` 把 `position` 与 `wise` 隔开）。
_FURNITURE_LINE_RE = re.compile(
    r"^(?:\d{1,4}|(?:figure|table|algorithm|listing|eq\.?)\s*\d+[:.].*)$",
    re.IGNORECASE,
)


def _strip_furniture(text: str) -> str:
    """去掉孤立页码行与图表标题行，仅用于跨页匹配。"""
    kept = [
        line
        for line in (text or "").splitlines()
        if not _FURNITURE_LINE_RE.match(line.strip())
    ]
    return "\n".join(kept)


#: 对外别名：阶段 7 的引用校验要复用同一套归一化规则，
#: 两处各写一份必然漂移（PDF 连字、跨页断词、页眉页脚的处理细节很多）
normalize_for_match = _compact
strip_page_furniture = _strip_furniture


def verify_evidence(
    analysis: PaperAnalysis,
    page_texts: dict[int, str],
    min_quote_chars: int = MIN_QUOTE_CHARS,
) -> tuple[list[EvidenceCheck], bool | None]:
    """逐条核验证据引文是否出现在 PDF 文本中。

    判定顺序：
        1. 引文过短 → 不通过（没有可核验性）；
        2. 在模型标注的页码里精确匹配（标点/空白归一后）；
        3. 在其余单页中匹配（命中则注明页码偏差）；
        4. 在**跨页拼接文本**中匹配——先原文拼接，再剥离页码/图注后拼接；
        5. 都不中 → 不通过（典型原因是模型改写了原文）。

    Returns:
        ``(逐条核验结果, 整体是否有效)``。整体为 None 表示没有任何可核验证据。
    """
    if not page_texts:
        return [], None

    ordered_pages = sorted(page_texts)
    compact_pages = {page: _compact(text) for page, text in page_texts.items()}

    def build_index(strip_furniture: bool) -> tuple[str, list[tuple[int, int, int]]]:
        """拼接全篇文本并记录每页在拼接串中的偏移。"""
        parts: list[str] = []
        offsets: list[tuple[int, int, int]] = []
        cursor = 0
        for page in ordered_pages:
            source = _strip_furniture(page_texts[page]) if strip_furniture else page_texts[page]
            piece = _compact(source)
            offsets.append((cursor, page, len(piece)))
            parts.append(piece)
            cursor += len(piece)
        return "".join(parts), offsets

    global_raw, offsets_raw = build_index(False)
    global_clean, offsets_clean = build_index(True)

    def page_at(index: int, offsets: list[tuple[int, int, int]]) -> int | None:
        for start, page, length in offsets:
            if start <= index < start + length:
                return page
        return None

    def locate(quote: str, preferred: int | None) -> tuple[int | None, str]:
        """返回 ``(命中页码, 说明)``。"""
        compact_quote = _compact(quote)
        if not compact_quote:
            return None, "引文归一化后为空"

        # 1) 优先在标注页查找
        if preferred is not None and preferred in compact_pages:
            if compact_quote in compact_pages[preferred]:
                return preferred, ""

        # 2) 其余单页
        for page in ordered_pages:
            if page == preferred:
                continue
            if compact_quote in compact_pages[page]:
                note = (
                    f"引文实际位于第 {page} 页（模型标注第 {preferred} 页）"
                    if preferred
                    else f"引文实际位于第 {page} 页"
                )
                return page, note

        # 3) 跨页匹配：原文拼接 → 剥离噪声后拼接
        for global_text, offsets, suffix in (
            (global_raw, offsets_raw, ""),
            (global_clean, offsets_clean, "（已忽略页码/图注行）"),
        ):
            index = global_text.find(compact_quote)
            if index == -1:
                continue
            start_page = page_at(index, offsets)
            end_page = page_at(index + len(compact_quote) - 1, offsets)
            if start_page is None:
                continue
            if end_page and end_page != start_page:
                return start_page, f"引文跨页（p{start_page}–p{end_page}）{suffix}"
            if preferred and start_page != preferred:
                return start_page, f"引文实际位于第 {start_page} 页（模型标注第 {preferred} 页）{suffix}"
            return start_page, suffix or ""

        return None, "引文未在 PDF 原文中找到（可能被改写、翻译或拼接了不相邻段落）"

    checks: list[EvidenceCheck] = []
    #: 字段名 -> 核验后确认的页码（用于回写 field.pages）
    located_pages: dict[str, set[int]] = {}

    for name, analysis_field in analysis.iter_fields():
        # 证据自身没标页码时，用字段级 pages 的首个页码作为"优先查找页"，
        # 这样仍能验证页码偏差（模型常把 page 写在字段上而不是每条 evidence 上）
        field_page = analysis_field.pages[0] if analysis_field.pages else None

        # 首次核验时固化模型原始标注，供审计与回溯。
        # None 是"尚未核验"的哨兵：reverify 不会覆盖，否则纠正后的页码
        # 会被当成"模型标注"，审计字段就失去意义。
        if analysis_field.model_cited_pages is None:
            analysis_field.model_cited_pages = list(analysis_field.pages)

        for evidence in analysis_field.evidence:
            quote = (evidence.quote or "").strip()
            preferred = evidence.page or field_page

            if len(quote) < min_quote_chars:
                evidence.verified = False
                checks.append(
                    EvidenceCheck(
                        field_name=name,
                        quote=quote,
                        cited_page=preferred,
                        valid=False,
                        note="证据过短，无法核验",
                    )
                )
                continue

            matched_page, note = locate(quote, preferred)
            evidence.verified = matched_page is not None
            if matched_page is not None:
                # 页码以**实际命中**为准：模型标注只作为"优先查找页"，不是事实。
                # 不回写会让 verified=True 与错误页码一起落库并传播到下游
                # （详情页、深度阅读、多论文比较）。
                evidence.page = matched_page
                located_pages.setdefault(name, set()).add(matched_page)
            checks.append(
                EvidenceCheck(
                    field_name=name,
                    quote=quote[:300],
                    cited_page=preferred,
                    matched_page=matched_page,
                    valid=matched_page is not None,
                    note=note,
                )
            )

    # 回填每个字段的 verified 标记（无证据的字段保持 None，表示"不可核验"而非"错误"）
    by_field: dict[str, list[bool]] = {}
    for check in checks:
        by_field.setdefault(check.field_name, []).append(check.valid)
    for name, analysis_field in analysis.iter_fields():
        results = by_field.get(name)
        if results:
            analysis_field.verified = all(results)
        # 字段级页码改为"核验确认过的页码"。实测 Qwen3:4B 普遍把页码标成 p1，
        # 而 verify_evidence 已经算出了真实页码——只回填 verified 而不回填 pages，
        # 等于让"已核验"为错误页码背书。原始标注保留在 model_cited_pages。
        confirmed = located_pages.get(name)
        if confirmed:
            analysis_field.pages = sorted(confirmed)

    if not checks:
        return checks, None

    return checks, all(check.valid for check in checks)


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #


def _count_evidence_passed(analysis: PaperAnalysis) -> int:
    """统计通过原文比对的证据条数。

    优先用逐条标记（``Evidence.verified``）。旧记录（该字段引入之前落库）没有
    逐条标记，退回字段级推断：``field.verified is True`` 表示该字段的证据全部通过。

    为什么需要它：``_outcome_from_analysis`` 此前只填 ``evidence_total``，
    缓存命中路径直接返回该结果，导致 ``evidence_passed`` 恒为 0——
    前端与任务日志显示"证据 0/N 通过"，看起来像全部核验失败，实际可能全部通过。
    """
    passed = 0
    flagged = False
    for _, analysis_field in analysis.iter_fields():
        for evidence in analysis_field.evidence:
            if evidence.verified is None:
                continue
            flagged = True
            if evidence.verified is True:
                passed += 1
    if flagged:
        return passed
    return sum(
        len(analysis_field.evidence)
        for _, analysis_field in analysis.iter_fields()
        if analysis_field.verified is True
    )


class AnalysisService:
    """论文解析 + 结构化分析的编排入口。"""

    def __init__(
        self,
        registry: object | None = None,
        store: AnalysisStore | None = None,
        analyzer: PaperAnalyzer | None = None,
        parser: Callable[..., ParsedPaper] | None = None,
    ) -> None:
        if registry is None:
            from data.database.paper_registry import PaperRegistry

            registry = PaperRegistry()
        self.registry = registry

        self.store = store or AnalysisStore()
        self.analyzer = analyzer or PaperAnalyzer()
        self._parse = parser or parse_pdf

    # ---------------------------- 解析 ---------------------------- #

    def parse_only(self, paper_id: str, force: bool = False) -> ParsedPaper:
        """只做 PDF 解析，不调用模型（用于先验证解析质量）。"""
        record = self._require_paper(paper_id)
        file_path = Path(record["file_path"])

        if not force:
            cached = self.store.load_parsed(paper_id)
            if cached is not None:
                return cached

        parsed = self._parse(file_path, paper_id)
        self._persist_parse(parsed, record)
        return parsed

    def _persist_parse(self, parsed: ParsedPaper, record: dict) -> Path:
        path = self.store.save_parsed(parsed)
        self.store.mark_parse(
            paper_id=parsed.paper_id,
            parse_status=PARSE_NEEDS_OCR if parsed.needs_ocr else PARSE_PARSED,
            parsed_path=str(path),
            page_count=parsed.page_count,
            error_message="；".join(parsed.warnings) if parsed.needs_ocr else None,
            title=parsed.title or (record.get("title") or ""),
        )
        return path

    # ---------------------------- 分析 ---------------------------- #

    def analyze(
        self,
        paper_id: str,
        force: bool = False,
        max_retries: int = 1,
    ) -> AnalysisOutcome:
        """对单篇论文执行「解析 + 结构化抽取 + 证据核验 + 落库」。

        任何失败都返回带状态的结果，不抛异常（批量时单篇失败不该中断整批）。
        """
        started = time.monotonic()

        try:
            record = self._require_paper(paper_id)
        except (KeyError, FileNotFoundError, ValueError) as exc:
            return AnalysisOutcome(
                paper_id=paper_id,
                title="",
                analysis_status=ANALYSIS_FAILED,
                error_message=str(exc),
                elapsed_seconds=time.monotonic() - started,
            )

        title = record.get("title") or ""
        file_path = Path(record.get("file_path") or "")
        from app.llm.usage import current_caller

        caller_token = current_caller.set("analysis")
        try:
            return self._analyze_inner(paper_id, record, title, file_path, force=force, max_retries=max_retries, started=started)
        finally:
            current_caller.reset(caller_token)

    def _analyze_inner(
        self,
        paper_id: str,
        record: dict,
        title: str,
        file_path: Path,
        *,
        force: bool,
        max_retries: int,
        started: float,
    ) -> AnalysisOutcome:
        # ---- 已有结果（带签名校验，Phase 5 O-C1）----
        # 签名要素：解析产物文件 hash + prompt 版本 + 模型名 + 上下文预算。
        # 任一变化都会让缓存失效并重算，避免"模型/Prompt 升级后还在读旧结果"。
        if not force:
            existing = self.store.load_analysis(paper_id)
            if existing is not None and self._analysis_cache_valid(paper_id, title):
                self.store.ensure(paper_id, title)
                return self._outcome_from_analysis(existing, started, from_cache=True)

        # ---- 解析 ----
        try:
            parsed = self._parse(file_path, paper_id)
        except Exception as exc:
            message = f"PDF 解析失败：{type(exc).__name__}: {exc}"
            self.store.mark_parse(paper_id, PARSE_FAILED, error_message=message, title=title)
            self.store.mark_analysis_failed(paper_id, ANALYSIS_FAILED, message)
            return AnalysisOutcome(
                paper_id=paper_id,
                title=title,
                parse_status=PARSE_FAILED,
                analysis_status=ANALYSIS_FAILED,
                error_message=message,
                elapsed_seconds=time.monotonic() - started,
            )

        parsed_path = self._persist_parse(parsed, record)

        # ---- 扫描版：不调模型 ----
        if parsed.needs_ocr:
            message = "；".join(parsed.warnings) or "PDF 无文本层，需要 OCR"
            self.store.mark_analysis_failed(paper_id, ANALYSIS_SKIPPED, message)
            return AnalysisOutcome(
                paper_id=paper_id,
                title=parsed.title or title,
                parse_status=PARSE_NEEDS_OCR,
                analysis_status=ANALYSIS_SKIPPED,
                pages=parsed.page_count,
                sections=len(parsed.sections),
                warnings=list(parsed.warnings),
                error_message=message,
                elapsed_seconds=time.monotonic() - started,
            )

        if not parsed.sections:
            message = "解析未得到任何章节正文，无法分析"
            self.store.mark_analysis_failed(paper_id, ANALYSIS_FAILED, message)
            return AnalysisOutcome(
                paper_id=paper_id,
                title=parsed.title or title,
                parse_status=PARSE_PARSED,
                analysis_status=ANALYSIS_FAILED,
                pages=parsed.page_count,
                error_message=message,
                elapsed_seconds=time.monotonic() - started,
            )

        # ---- 结构化抽取 ----
        try:
            analysis = self.analyzer.analyze_structured(parsed, max_retries=max_retries)
        except StructuredAnalysisError as exc:
            self.store.mark_analysis_failed(
                paper_id, ANALYSIS_FAILED, f"结构化抽取失败：{exc.message}"
            )
            return AnalysisOutcome(
                paper_id=paper_id,
                title=parsed.title or title,
                parse_status=PARSE_PARSED,
                analysis_status=ANALYSIS_FAILED,
                pages=parsed.page_count,
                sections=len(parsed.sections),
                error_message=str(exc.message),
                elapsed_seconds=time.monotonic() - started,
            )
        except OllamaError as exc:
            self.store.mark_analysis_failed(
                paper_id, ANALYSIS_FAILED, f"模型服务不可用：{exc.message}"
            )
            return AnalysisOutcome(
                paper_id=paper_id,
                title=parsed.title or title,
                parse_status=PARSE_PARSED,
                analysis_status=ANALYSIS_FAILED,
                pages=parsed.page_count,
                sections=len(parsed.sections),
                error_message=f"模型服务不可用：{exc.message}",
                elapsed_seconds=time.monotonic() - started,
            )

        # ---- 证据核验 ----
        checks, evidence_valid = self._apply_verification(
            analysis, file_path, parsed.page_count, page_texts=parsed.page_texts
        )

        self.store.save_analysis(analysis, parsed_path=str(parsed_path), page_count=parsed.page_count)
        self._write_analysis_signature(paper_id)

        outcome = self._outcome_from_analysis(analysis, started)
        outcome.parse_status = PARSE_PARSED
        outcome.pages = parsed.page_count
        outcome.sections = len(parsed.sections)
        outcome.checks = checks
        outcome.evidence_total = len(checks)
        outcome.evidence_passed = sum(1 for check in checks if check.valid)
        return outcome

    def reverify(self, paper_id: str) -> AnalysisOutcome:
        """对**已保存**的分析结果重跑证据核验，不调用模型。

        为什么需要它：核验规则会随 PDF 排版问题（连字、跨页、页眉页脚）不断改进，
        但 ``verified`` 标记是在分析时写死的。没有这个入口，改进核验就得
        重跑一次大模型（每篇 1~3 分钟），代价过高，结果是没人愿意改。
        """
        started = time.monotonic()

        analysis = self.store.load_analysis(paper_id)
        if analysis is None:
            return AnalysisOutcome(
                paper_id=paper_id,
                title="",
                analysis_status=ANALYSIS_FAILED,
                error_message="没有可核验的分析结果，请先执行分析",
                elapsed_seconds=time.monotonic() - started,
            )

        try:
            record = self._require_paper(paper_id)
        except (KeyError, FileNotFoundError, ValueError) as exc:
            return AnalysisOutcome(
                paper_id=paper_id,
                title=analysis.title,
                analysis_status=ANALYSIS_FAILED,
                error_message=str(exc),
                elapsed_seconds=time.monotonic() - started,
            )

        parsed = self.store.load_parsed(paper_id)
        page_count = parsed.page_count if parsed else int((self.store.get(paper_id) or {}).get("page_count") or 0)

        checks, _ = self._apply_verification(
            analysis,
            Path(record["file_path"]),
            page_count,
            page_texts=parsed.page_texts if parsed else None,
        )
        self.store.save_analysis(analysis, page_count=page_count)
        self._write_analysis_signature(paper_id)

        outcome = self._outcome_from_analysis(analysis, started)
        outcome.pages = page_count
        outcome.sections = len(parsed.sections) if parsed else 0
        outcome.checks = checks
        outcome.evidence_total = len(checks)
        outcome.evidence_passed = sum(1 for check in checks if check.valid)
        return outcome

    def _analysis_signature(self, paper_id: str) -> tuple[str, Path]:
        from app.analysis.paper_analyzer import PROMPT_VERSION, default_context_chars
        from app.core.cache_keys import content_signature, file_sha256

        parsed_path = self.store.parsed_path_of(paper_id) if hasattr(self.store, "parsed_path_of") else None
        if parsed_path is None:
            parsed_path = Path(self.store.parsed_dir) / f"{paper_id}.json"
        parsed_file = Path(parsed_path)
        signature = content_signature(
            {
                "parsed_sha256": file_sha256(parsed_file) if parsed_file.exists() else "missing",
                "prompt_version": PROMPT_VERSION,
                "provider": getattr(self.analyzer, "provider", "ollama"),
                "config_id": getattr(self.analyzer, "config_id", None) or "",
                "model": getattr(self.analyzer, "model", ""),
                "context_chars": default_context_chars(),
            }
        )
        return signature, parsed_file.parent / f"{paper_id}.sig.json"

    def _analysis_cache_valid(self, paper_id: str, title: str) -> bool:
        from app.core.cache_keys import signature_matches

        try:
            signature, sidecar = self._analysis_signature(paper_id)
            valid = signature_matches(sidecar, signature)
        except Exception:
            valid = False
        return valid

    def _write_analysis_signature(self, paper_id: str) -> None:
        from app.core.cache_keys import write_signature

        try:
            signature, sidecar = self._analysis_signature(paper_id)
            write_signature(
                sidecar,
                signature,
                meta={"model": getattr(self.analyzer, "model", ""), "prompt": True},
            )
        except Exception:
            pass  # 签名写失败 → 下次重算，安全方向

    def _page_texts_for(self, file_path: Path) -> dict[int, str]:
        """读取逐页文本（兜底路径）：解析产物未携带 page_texts 的旧缓存才走这里。"""
        return load_page_texts(file_path)

    def _apply_verification(
        self,
        analysis: PaperAnalysis,
        file_path: Path,
        page_count: int,
        page_texts: dict[int, str] | None = None,
    ) -> tuple[list[EvidenceCheck], bool | None]:
        """核验证据并把结论写回 ``analysis``（幂等：先清除上次的核验告警）。

        Phase 4（O-07）：调用方传入 ``page_texts`` 时直接复用（解析产物已含逐页
        文本），避免为核验再打开一次 PDF；旧行为（重新读取）作为兜底保留。
        """
        analysis.warnings = [
            warning
            for warning in analysis.warnings
            if "条证据未能在原文中定位" not in warning and "个引用页码超出" not in warning
        ]

        try:
            page_texts = page_texts or self._page_texts_for(file_path)
            checks, evidence_valid = verify_evidence(analysis, page_texts)
        except Exception as exc:  # 核验失败不应丢掉已获得的分析结果
            checks, evidence_valid = [], None
            analysis.warnings.append(f"证据核验未能执行：{type(exc).__name__}: {exc}")

        analysis.evidence_valid = evidence_valid

        invalid = [check for check in checks if not check.valid]
        if invalid:  # noqa: SIM108 - 保持原结构，便于对照
            fields = "、".join(
                sorted({FIELD_LABELS.get(check.field_name, check.field_name) for check in invalid})
            )
            analysis.warnings.append(
                f"{len(invalid)}/{len(checks)} 条证据未能在原文中定位（涉及字段：{fields}）"
            )

        out_of_range = [
            (name, page)
            for name, analysis_field in analysis.iter_fields()
            for page in analysis_field.pages
            if page_count and not (1 <= page <= page_count)
        ]
        if out_of_range:
            analysis.warnings.append(
                f"{len(out_of_range)} 个引用页码超出 PDF 范围（1~{page_count}）"
            )

        return checks, evidence_valid

    # ---------------------------- 批量 ---------------------------- #

    def analyze_pending(
        self,
        limit: int | None = None,
        force: bool = False,
        max_retries: int = 1,
        progress: ProgressCallback | None = None,
    ) -> list[AnalysisOutcome]:
        """分析文献库中尚未分析的论文。

        判定依据：``paper_analysis`` 里没有 ``ok``/``skipped`` 记录，
        或显式 ``force=True``。
        """
        papers = list(self.registry.list_papers())
        done = set() if force else self.store.analyzed_paper_ids()
        pending = [paper for paper in papers if paper["paper_id"] not in done]

        if limit is not None:
            pending = pending[: int(limit)]

        outcomes: list[AnalysisOutcome] = []
        for paper in pending:
            outcome = self.analyze(paper["paper_id"], force=force, max_retries=max_retries)
            outcomes.append(outcome)
            if progress is not None:
                progress(outcome)
        return outcomes

    # ---------------------------- 查询 ---------------------------- #

    def status(self, paper_id: str | None = None) -> dict[str, object]:
        if paper_id:
            record = self.store.get(paper_id)
            return {"found": record is not None, "record": record}
        return {
            "registry_total": len(self.registry.list_papers()),
            "analyzed": len(self.store.analyzed_paper_ids()),
            "stats": self.store.stats(),
            "parsed_dir": str(self.store.parsed_dir),
            "database": str(self.store.db_path),
        }

    def load_analysis(self, paper_id: str) -> PaperAnalysis | None:
        return self.store.load_analysis(paper_id)

    # ---------------------------- 内部 ---------------------------- #

    def _require_paper(self, paper_id: str) -> dict:
        record = self.registry.get_paper(paper_id)
        if not record:
            raise KeyError(f"文献库中不存在论文 {paper_id}")
        file_path = record.get("file_path")
        if not file_path:
            raise FileNotFoundError(f"论文 {paper_id} 没有关联的 PDF 路径")
        if not Path(file_path).exists():
            raise FileNotFoundError(f"PDF 文件不存在：{file_path}")
        return record

    def _outcome_from_analysis(
        self,
        analysis: PaperAnalysis,
        started: float,
        from_cache: bool = False,
    ) -> AnalysisOutcome:
        checks_count = sum(len(analysis_field.evidence) for _, analysis_field in analysis.iter_fields())
        return AnalysisOutcome(
            paper_id=analysis.paper_id,
            title=analysis.title,
            parse_status=PARSE_PARSED,
            analysis_status=ANALYSIS_OK,
            filled_fields=analysis.filled_field_count(),
            evidence_total=checks_count,
            evidence_passed=_count_evidence_passed(analysis),
            evidence_valid=analysis.evidence_valid,
            warnings=list(analysis.warnings),
            from_cache=from_cache,
            elapsed_seconds=time.monotonic() - started,
        )


def summarize_fields(analysis: PaperAnalysis) -> str:
    """把 10 个字段渲染成可读报告（CLI 使用）。"""
    lines: list[str] = []
    for name, analysis_field in analysis.iter_fields():
        label = FIELD_LABELS.get(name, name)
        if analysis_field.is_empty:
            lines.append(f"  {label:<10}: ——")
            continue
        pages = f"  [p{','.join(str(page) for page in analysis_field.pages)}]" if analysis_field.pages else ""
        if analysis_field.summary:
            lines.append(f"  {label:<10}: {analysis_field.summary}{pages}")
        if analysis_field.items:
            for item in analysis_field.items:
                lines.append(f"  {'':<10}  · {item}")
        flag = ""
        if analysis_field.verified is True:
            flag = "  (证据已核验)"
        elif analysis_field.verified is False:
            flag = "  (证据未通过核验)"
        if flag:
            lines.append(f"  {'':<10}{flag}")
    return "\n".join(lines)
