"""分阶段章节报告生成器（Phase 1 核心）。

流程（每一步都可单独复用/重试）::

    解析 PDF（复用 pdf_parser）
      → 识别论文类型（规则层，确定性）
      → 选择章节（按重点章节 / 分析深度有界截断）
      → 章节级 LLM 分析（逐章节，结构化 JSON）
      → 关键内容抽取（章节结果中的 technical_notes / evidence）
      → 跨章节整合（LLM 生成中文总结或技术报告）
      → 证据核验（复用 analysis_service 的归一化规则）
      → 完整性检查（确定性，不靠另一次 LLM 判断）
      → 返回内容 + 证据 + 统计

与"一次性把全文塞给模型"的区别
------------------------------
每章独立调用，中间结果落盘可复用；模型只在"值得深挖"时影响章节选择。
调用次数、输出 token、墙钟时间与取消均由 :class:`GenerationBudget` 事前约束。

诚实性约束
----------
- 模型输出缺字段 → 用"未说明"补齐并记 warning，不编造；
- 引文核验不通过 → 标记 ``verified=False`` 并记 warning，**不静默删除**；
- 预算耗尽 / 模型失败 → 抛出明确异常，由 service 层写 failed 版本。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.llm.base import LLMError, ModelResponse, parse_json_object

from .schemas import (
    ANALYSIS_DEPTHS,
    PAPER_TYPE_FOCUS,
    REPORT_CHINESE_SUMMARY,
    REPORT_TECHNICAL,
    SUMMARY_DIMENSIONS,
    TECHNICAL_CONDITIONAL_DIMENSIONS,
    TECHNICAL_CORE_DIMENSIONS,
    ChineseSummary,
    ReportEvidence,
    SectionAnalysis,
    SummarySection,
    TechnicalReport,
    TechnicalSection,
)
from .store import ReportStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_DIR = PROJECT_ROOT / "prompts"

PROMPT_VERSION = "report-v1"
SECTION_PROMPT_PATH = PROMPTS_DIR / "report_section_analysis.txt"
SUMMARY_PROMPT_PATH = PROMPTS_DIR / "report_chinese_summary.txt"
TECHNICAL_PROMPT_PATH = PROMPTS_DIR / "report_technical.txt"

CONTEXT_PLACEHOLDER = "<<PAPER_CONTEXT>>"
INSTRUCTION_PLACEHOLDER = "<<USER_INSTRUCTION>>"

#: 各分析深度的章节上限与输出预算
#: 真机实测（Qwen3:4B，中文 8 条要点 + 8 条技术细节 + 6 条英文引文）：
#: 1024 token 会把 JSON 截断；提高到 2048 并配合一次修复重试后稳定。
DEPTH_LIMITS: dict[str, dict[str, int]] = {
    "quick": {"sections": 3, "section_tokens": 2048, "final_tokens": 3072},
    "standard": {"sections": 6, "section_tokens": 2048, "final_tokens": 4096},
    "deep": {"sections": 10, "section_tokens": 2560, "final_tokens": 5120},
}

#: 章节优先级（与既有 build_llm_context 保持一致）
SECTION_PRIORITY: tuple[str, ...] = (
    "abstract", "introduction", "method", "approach", "model", "algorithm",
    "formula", "experiment", "result", "evaluation", "ablation",
    "discussion", "conclusion", "limitation", "reproduction",
)

MIN_QUOTE_CHARS = 15


class ReportGenerationError(RuntimeError):
    """报告生成失败（含预算、校验、模型错误）。"""

    def __init__(self, message: str, *, code: str = "GENERATION_FAILED") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class ReportBudgetExceeded(ReportGenerationError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="BUDGET_EXCEEDED")


class ReportGenerationCancelled(ReportGenerationError):
    def __init__(self) -> None:
        super().__init__("任务已取消", code="CANCELLED")


@dataclass
class GenerationBudget:
    """事前约束：调用次数 / 输出 token / 墙钟时间 / 取消。

    token 统计使用模型响应中的**真实值**；无法取得时记 0，不做估算。
    """

    max_llm_calls: int = 12
    max_output_tokens: int = 16000
    timeout_s: float = 900.0
    cancel_check: Callable[[], bool] | None = None
    started: float = field(default_factory=time.monotonic)
    calls: int = 0
    output_tokens: int = 0

    def before_call(self, label: str = "") -> None:
        if self.cancel_check is not None and self.cancel_check():
            raise ReportGenerationCancelled()
        elapsed = time.monotonic() - self.started
        if elapsed > self.timeout_s:
            raise ReportBudgetExceeded(
                f"超出任务超时 {self.timeout_s:.0f}s（已用 {elapsed:.0f}s）"
            )
        if self.calls >= self.max_llm_calls:
            raise ReportBudgetExceeded(
                f"超出最大 LLM 调用次数 {self.max_llm_calls}（阶段：{label or '未命名'}）"
            )

    def after_call(self, response: ModelResponse | None) -> None:
        self.calls += 1
        if response is not None and response.output_tokens is not None:
            self.output_tokens += int(response.output_tokens)
            if self.output_tokens > self.max_output_tokens:
                raise ReportBudgetExceeded(
                    f"超出任务输出 Token 预算 {self.max_output_tokens}"
                    f"（已用 {self.output_tokens}，真实统计）"
                )


@dataclass
class GenerationResult:
    """生成器返回值（尚未写入版本库）。"""

    content: dict[str, Any]
    evidence: list[ReportEvidence]
    paper_type: str
    sections_analyzed: int
    warnings: list[str] = field(default_factory=list)
    llm_calls: int = 0


# --------------------------------------------------------------------------- #
# 确定性工具
# --------------------------------------------------------------------------- #


def detect_paper_type(parsed: Any) -> tuple[str, str]:
    """规则层判定论文类型；不调用模型，理由可解释。"""
    head = " ".join(
        [parsed.title or ""]
        + [section.heading for section in parsed.sections[:12]]
        + [(parsed.abstract or "")[:1200]]
    ).lower()

    def has(*keywords: str) -> bool:
        return any(keyword in head for keyword in keywords)

    if has("theorem", "proof", "lemma", "理论", "证明"):
        return "theory", "标题/章节/摘要命中理论关键词（theorem/proof/lemma）"
    if has("multimodal", "multi-modal", "vision-language", "cross-modal", "多模态"):
        return "multimodal", "命中多模态/跨模态关键词"
    if has("algorithm", "complexity", "optimization", "收敛", "算法", "梯度"):
        return "algorithm", "命中算法/复杂度/优化关键词"
    if has("dataset", "benchmark", "ablation", "evaluation", "实验", "数据集"):
        return "experimental", "命中数据集/基准/消融实验关键词"
    return "general", "未命中明确类型关键词，按通用论文处理"


def select_sections(
    parsed: Any,
    *,
    depth: str = "standard",
    focus_sections: list[str] | None = None,
    max_sections: int | None = None,
) -> list[Any]:
    """按优先级与用户指定章节有界选择，避免上下文膨胀。"""
    depth = depth if depth in ANALYSIS_DEPTHS else "standard"
    limit = max_sections or DEPTH_LIMITS[depth]["sections"]

    sections = list(parsed.sections or [])
    if not sections:
        return []

    focus = [str(item).strip().lower() for item in (focus_sections or []) if str(item).strip()]
    if focus:
        matched = [
            section for section in sections
            if any(key in (section.heading or "").lower() for key in focus)
        ]
        # 用户指定优先，但仍按 depth 限额；未匹配的章节不强行塞入
        if matched:
            return matched[:limit]

    def priority(section: Any) -> int:
        heading = (section.heading or "").lower()
        for index, keyword in enumerate(SECTION_PRIORITY):
            if keyword in heading:
                return index
        return len(SECTION_PRIORITY)

    ordered = sorted(sections, key=priority)
    return ordered[:limit]


def report_signature(
    *,
    parsed_file_hash: str,
    report_type: str,
    user_instruction: str,
    focus_sections: list[str],
    template_id: str,
    depth: str,
    model: str,
    config_id: str,
    provider: str,
) -> str:
    """去重签名：任一影响结果的要素变化都会重算。"""
    from app.core.cache_keys import content_signature

    return content_signature(
        {
            "parsed_sha256": parsed_file_hash,
            "report_type": report_type,
            "prompt_version": PROMPT_VERSION,
            "user_instruction_sha256": hashlib.sha256(
                (user_instruction or "").encode("utf-8")
            ).hexdigest()[:16],
            "focus_sections": sorted(str(item) for item in focus_sections),
            "template_id": template_id or "default",
            "depth": depth,
            "provider": provider or "ollama",
            "config_id": config_id or "",
            "model": model or "",
        }
    )


def section_signature(parsed_file_hash: str, depth: str, focus_sections: list[str]) -> str:
    """章节级中间结果签名（与最终报告签名分离，便于复用）。"""
    from app.core.cache_keys import content_signature

    return content_signature(
        {
            "parsed_sha256": parsed_file_hash,
            "prompt_version": PROMPT_VERSION,
            "depth": depth,
            "focus_sections": sorted(str(item) for item in focus_sections),
        }
    )


def verify_report_evidence(
    items: list[ReportEvidence],
    page_texts: dict[int, str],
) -> tuple[list[ReportEvidence], int, list[str]]:
    """逐条核验证据是否出现在 PDF 原文。

    复用 ``analysis_service`` 的归一化规则（NFKC、去标点、跨页、剥离页眉页脚），
    避免两处规则漂移。核验失败**标记而不删除**。
    """
    from app.analysis.analysis_service import normalize_for_match, strip_page_furniture

    if not items:
        return items, 0, []

    compact_pages: dict[int, str] = {
        page: normalize_for_match(strip_page_furniture(text))
        for page, text in (page_texts or {}).items()
    }
    ordered = sorted(compact_pages)
    joined = {page: compact_pages[page] for page in ordered}

    warnings: list[str] = []
    passed = 0
    for item in items:
        quote = normalize_for_match(item.quote or "")
        if len(quote) < MIN_QUOTE_CHARS:
            item.verified = False
            item.note = "引文过短，无法核验"
            continue

        hit_page: int | None = None
        if item.page in compact_pages and quote in compact_pages[item.page]:
            hit_page = item.page
        else:
            for page in ordered:
                if quote in joined[page]:
                    hit_page = page
                    break
            if hit_page is None:
                all_text = "".join(joined[page] for page in ordered)
                index = all_text.find(quote)
                if index != -1:
                    cursor = 0
                    for page in ordered:
                        length = len(joined[page])
                        if cursor <= index < cursor + length:
                            hit_page = page
                            break
                        cursor += length

        if hit_page is not None:
            item.verified = True
            item.note = "" if hit_page == item.page else f"实际位于第 {hit_page} 页"
            item.page = hit_page
            passed += 1
        else:
            item.verified = False
            item.note = "引文未在 PDF 原文中找到（可能被改写、翻译或拼接）"

    if passed < len(items):
        warnings.append(f"{len(items) - passed}/{len(items)} 条证据未能在原文中定位")
    return items, passed, warnings


def _normalize_rows(raw: Any) -> list[dict[str, Any]]:
    """把模型输出的维度列表归一化为数组。

    真机发现：Qwen3:4B 在 15 个维度下会把 ``sections`` 输出成
    ``{"tech_route": {...}, "architecture": {...}}`` 对象，而不是数组。
    Ollama 的 ``format=json`` 只约束"是合法 JSON"，不约束 Schema；
    这里做确定性兜底，不要求模型必须一次写对。
    """
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        rows: list[dict[str, Any]] = []
        for key, value in raw.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("key", str(key))
                rows.append(item)
        return rows
    return []


def _rows_with_fallback(payload: dict[str, Any], container: str, known_keys: set[str]) -> list[dict[str, Any]]:
    """依次兼容：数组 → 以 key 为键的对象 → 维度直接位于顶层。

    真机第三形态：Qwen3:4B 有时连 ``sections``/``dimensions`` 包装都不写，
    直接输出 ``{"tech_route": {...}, "architecture": {...}}``。
    """
    rows = _normalize_rows(payload.get(container))
    if rows:
        return rows
    candidate = _normalize_rows(payload)
    if any(item.get("key") in known_keys for item in candidate):
        return candidate
    return []


def _coerce_evidence(raw: Any) -> list[ReportEvidence]:
    """把模型输出的 evidence 数组清洗为强类型；不合法条目丢弃并降级为无证据。"""
    if not isinstance(raw, list):
        return []
    result: list[ReportEvidence] = []
    for item in raw[:8]:
        if isinstance(item, str):
            result.append(ReportEvidence(quote=item))
        elif isinstance(item, dict):
            try:
                result.append(ReportEvidence.model_validate(item))
            except Exception:
                continue
    return result


# --------------------------------------------------------------------------- #
# 生成器
# --------------------------------------------------------------------------- #


class ReportGenerator:
    """分阶段报告生成器。

    Args:
        client: 可注入的 LLM Provider（测试用 Mock）；None 时从统一 Router 解析。
        store: 报告版本库；用于复用章节中间结果。
        analysis_store: 复用既有解析产物；None 时按默认路径构造。
    """

    def __init__(
        self,
        client: Any = None,
        store: ReportStore | None = None,
        analysis_store: Any = None,
        prompts_dir: str | Path | None = None,
    ) -> None:
        self._client = client
        self.store = store or ReportStore()
        self.prompts_dir = Path(prompts_dir or PROMPTS_DIR)
        if analysis_store is None:
            from app.analysis.store import AnalysisStore

            analysis_store = AnalysisStore()
        self.analysis_store = analysis_store

    # ---------------------------- 模型 ---------------------------- #

    @property
    def client(self) -> Any:
        if self._client is None:
            from app.llm.model_router import get_model_router

            self._client = get_model_router().client_for("report")
        return self._client

    @property
    def model_name(self) -> str:
        return str(getattr(self.client, "model", "") or "")

    @property
    def config_id(self) -> str | None:
        return getattr(self.client, "config_id", None)

    @property
    def provider(self) -> str:
        return str(getattr(self.client, "provider", "ollama") or "ollama")

    def _prompt(self, name: str) -> str:
        path = self.prompts_dir / name
        return path.read_text(encoding="utf-8")

    @staticmethod
    def _repair_prompt(original: str, previous_output: str, error: str) -> str:
        """有限重试用的修复提示：给出错误与上次输出末尾，要求补全括号。"""
        return (
            "你上一次的输出没有通过 JSON 校验。请**只输出一个完整合法的 JSON 对象**，"
            "不要解释、不要 Markdown 代码块，并确保所有括号闭合。\n"
            f"校验错误：{error[:300]}\n"
            f"上次输出末尾片段：\n{(previous_output or '')[-900:]}\n\n"
            "原始任务如下，请重新完整作答：\n"
            f"{original}"
        )

    @staticmethod
    def _validate_summary_payload(payload: dict[str, Any]) -> list[str]:
        """确定性内容校验：防止"合法 JSON 但全是未说明"被当成成功。"""
        rows = _rows_with_fallback(
            payload, "dimensions", {key for key, _ in SUMMARY_DIMENSIONS}
        )
        filled = sum(
            1 for item in rows
            if str(item.get("content") or "").strip()
            and not item.get("missing")
        )
        if filled < 5:
            return [f"只有 {filled}/10 个维度有实质内容（要求至少 5）"]
        return []

    @staticmethod
    def _validate_technical_payload(payload: dict[str, Any]) -> list[str]:
        known = {key for key, _ in TECHNICAL_CORE_DIMENSIONS + TECHNICAL_CONDITIONAL_DIMENSIONS}
        rows = _rows_with_fallback(payload, "sections", known)
        applicable = sum(
            1 for item in rows
            if item.get("applicable") is True
            and str(item.get("content") or "").strip()
            and str(item.get("content") or "").strip() != "未说明"
        )
        # 理论/综述论文多数实验类维度确实不适用，强制 8 个核心维度不现实；
        # 但至少要有 2 个维度有实质内容，否则视为空报告。
        if applicable < 2:
            return [f"只有 {applicable} 个维度有实质内容（要求至少 2）"]
        return []

    def _call(
        self,
        prompt: str,
        *,
        budget: GenerationBudget,
        num_predict: int,
        label: str,
        retries: int = 1,
        validator: Callable[[dict[str, Any]], list[str]] | None = None,
    ) -> dict[str, Any]:
        """调用模型并解析 JSON；解析失败或内容校验失败最多修复重试 ``retries`` 次。"""
        last_error = ""
        last_raw = ""
        for attempt in range(max(0, retries) + 1):
            current_prompt = (
                prompt if attempt == 0
                else self._repair_prompt(prompt, last_raw, last_error)
            )
            # 重试时放大输出预算：4B 中文输出在 1024 token 下极易截断
            current_tokens = num_predict + attempt * 1024
            budget.before_call(f"{label}（第 {attempt + 1} 次）")
            try:
                response: ModelResponse = self.client.generate_detail(
                    current_prompt,
                    format="json",
                    think=False,
                    num_predict=current_tokens,
                    temperature=0.0,
                )
            except LLMError as exc:
                raise ReportGenerationError(f"模型调用失败（{label}）：{exc.message}") from exc
            except Exception as exc:  # noqa: BLE001 - 归一化所有供应商异常
                raise ReportGenerationError(
                    f"模型调用失败（{label}）：{type(exc).__name__}: {str(exc)[:200]}"
                ) from exc
            budget.after_call(response)
            last_raw = response.text or ""
            try:
                payload = parse_json_object(last_raw)
            except LLMError as exc:
                last_error = exc.message
                if attempt < retries:
                    continue
                break

            if validator is not None:
                issues = validator(payload)
                if issues:
                    last_error = "内容完整性检查未通过：" + "；".join(issues[:3])
                    if attempt < retries:
                        continue
                    raise ReportGenerationError(f"{label}：{last_error}")

            return payload

        raise ReportGenerationError(
            f"模型输出不是合法 JSON（{label}，已重试 {retries} 次）：{last_error}；"
            f"原始片段：{last_raw[-300:]}"
        )

    # ---------------------------- 主入口 ---------------------------- #

    def generate(
        self,
        paper_id: str,
        *,
        report_type: str,
        user_instruction: str = "",
        focus_sections: list[str] | None = None,
        depth: str = "standard",
        template_id: str = "",
        signature: str = "",
        cancel_check: Callable[[], bool] | None = None,
        max_llm_calls: int = 12,
        timeout_s: float = 900.0,
        max_output_tokens: int = 16000,
    ) -> GenerationResult:
        if report_type not in (REPORT_CHINESE_SUMMARY, REPORT_TECHNICAL):
            raise ReportGenerationError(f"未知报告类型：{report_type}")
        if depth not in ANALYSIS_DEPTHS:
            raise ReportGenerationError(f"未知分析深度：{depth}")

        budget = GenerationBudget(
            max_llm_calls=max_llm_calls,
            max_output_tokens=max_output_tokens,
            timeout_s=timeout_s,
            cancel_check=cancel_check,
        )
        warnings: list[str] = []

        # 1) 解析产物（复用既有缓存，不重复解析）
        from app.analysis.pdf_parser import parse_pdf

        from data.database.paper_registry import PaperRegistry

        record = PaperRegistry().get_paper(paper_id)
        if not record:
            raise ReportGenerationError(f"文献库中不存在论文 {paper_id}")

        parsed = self.analysis_store.load_parsed(paper_id)
        if parsed is None:
            file_path = Path(record.get("file_path") or "")
            if not file_path.exists():
                raise ReportGenerationError(f"PDF 文件不存在：{file_path}")
            parsed = parse_pdf(file_path, paper_id)
            self.analysis_store.save_parsed(parsed)
        if parsed.needs_ocr:
            raise ReportGenerationError("PDF 无文本层，需要 OCR；未调用模型")
        if not parsed.sections:
            raise ReportGenerationError("PDF 解析未得到任何章节，无法生成报告")

        page_texts = parsed.page_texts or {}

        # 2) 论文类型（规则层）
        paper_type, type_reason = detect_paper_type(parsed)

        # 3) 章节选择
        selected = select_sections(
            parsed, depth=depth, focus_sections=focus_sections
        )
        if not selected:
            raise ReportGenerationError("没有可分析的章节")

        # 4) 章节级分析（中间结果可复用）
        parsed_file = self.analysis_store.parsed_path(paper_id)
        parsed_hash = hashlib.sha256(
            parsed_file.read_bytes() if parsed_file.exists() else b""
        ).hexdigest()[:16]
        sec_sig = section_signature(parsed_hash, depth, focus_sections or [])
        cached = self.store.load_sections(paper_id, sec_sig)
        section_analyses: list[SectionAnalysis] = []
        if cached:
            for item in cached:
                try:
                    section_analyses.append(SectionAnalysis.model_validate(item))
                except Exception:
                    continue

        if len(section_analyses) != len(selected):
            section_analyses = []
            section_prompt = self._prompt("report_section_analysis.txt")
            section_tokens = DEPTH_LIMITS[depth]["section_tokens"]
            for index, section in enumerate(selected, start=1):
                budget.before_call(f"章节 {index}/{len(selected)}")
                context = (
                    f"章节标题：{section.heading}\n"
                    f"页码：{section.page_start}–{section.page_end or section.page_start}\n"
                    f"正文：\n{section.text[:12000]}"
                )
                payload = self._call(
                    section_prompt.replace(CONTEXT_PLACEHOLDER, context),
                    budget=budget,
                    num_predict=section_tokens,
                    label=f"章节 {index}",
                )
                evidence = _coerce_evidence(payload.get("evidence"))
                analyze_result, _, note_warnings = verify_report_evidence(evidence, page_texts)
                analysis = SectionAnalysis(
                    heading=section.heading,
                    page_start=section.page_start,
                    page_end=section.page_end,
                    key_points=[
                        str(item).strip() for item in (payload.get("key_points") or [])
                        if str(item).strip()
                    ][:8],
                    technical_notes=[
                        str(item).strip() for item in (payload.get("technical_notes") or [])
                        if str(item).strip()
                    ][:8],
                    evidence=analyze_result[:6],
                    worth_deeper=bool(payload.get("worth_deeper", False)),
                    deeper_reason=str(payload.get("deeper_reason") or "")[:300],
                    warnings=note_warnings,
                )
                section_analyses.append(analysis)
            self.store.save_sections(
                paper_id, sec_sig, [item.model_dump() for item in section_analyses]
            )

        # 5) 跨章节整合
        context = self._render_section_context(section_analyses)
        instruction = (user_instruction or "").strip()
        if report_type == REPORT_CHINESE_SUMMARY:
            template = self._prompt("report_chinese_summary.txt")
            final_tokens = DEPTH_LIMITS[depth]["final_tokens"]
        else:
            template = self._prompt("report_technical.txt")
            final_tokens = DEPTH_LIMITS[depth]["final_tokens"]
        final_prompt = (
            template.replace(INSTRUCTION_PLACEHOLDER, instruction or "（无）")
            .replace(CONTEXT_PLACEHOLDER, context)
        )
        validator = (
            self._validate_summary_payload
            if report_type == REPORT_CHINESE_SUMMARY
            else self._validate_technical_payload
        )
        payload = self._call(
            final_prompt,
            budget=budget,
            num_predict=final_tokens,
            label="报告整合",
            validator=validator,
        )

        # 6) 构造内容 + 证据核验 + 完整性检查
        if report_type == REPORT_CHINESE_SUMMARY:
            content, evidence, content_warnings = self._build_summary(
                payload, paper_type, type_reason, page_texts
            )
        else:
            content, evidence, content_warnings = self._build_technical(
                payload, paper_type, type_reason, page_texts
            )
        warnings.extend(content_warnings)
        if budget.output_tokens > 0:
            warnings.append(
                f"本次真实输出 token：{budget.output_tokens}（调用 {budget.calls} 次）"
            )

        return GenerationResult(
            content=content,
            evidence=evidence,
            paper_type=paper_type,
            sections_analyzed=len(section_analyses),
            warnings=warnings,
            llm_calls=budget.calls,
        )

    # ---------------------------- 内部：整合 ---------------------------- #

    @staticmethod
    def _render_section_context(sections: list[SectionAnalysis]) -> str:
        blocks: list[str] = []
        for index, section in enumerate(sections, start=1):
            lines = [
                f"### 章节 {index}：{section.heading} "
                f"[p{section.page_start or '?'}]"
            ]
            for point in section.key_points:
                lines.append(f"- 要点：{point}")
            for note in section.technical_notes:
                lines.append(f"- 技术细节：{note}")
            for item in section.evidence:
                lines.append(f"- 原文（第 {item.page or '?'} 页）：{item.quote}")
            if section.worth_deeper and section.deeper_reason:
                lines.append(f"- 建议深挖：{section.deeper_reason}")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks) if blocks else "（无可用章节要点）"

    def _build_summary(
        self,
        payload: dict[str, Any],
        paper_type: str,
        type_reason: str,
        page_texts: dict[int, str],
    ) -> tuple[dict[str, Any], list[ReportEvidence], list[str]]:
        raw_dimensions = _rows_with_fallback(
            payload, "dimensions", {key for key, _ in SUMMARY_DIMENSIONS}
        )
        by_key: dict[str, Any] = {}
        for item in raw_dimensions:
            if str(item.get("key") or "") in dict(SUMMARY_DIMENSIONS):
                by_key[str(item["key"])] = item

        dimensions: list[SummarySection] = []
        all_evidence: list[ReportEvidence] = []
        warnings: list[str] = []
        for key, label in SUMMARY_DIMENSIONS:
            raw = by_key.get(key, {})
            content = str(raw.get("content") or "").strip()
            missing = bool(raw.get("missing", False)) or not content
            if not content:
                content = "未说明"
            evidence = _coerce_evidence(raw.get("evidence"))
            evidence, passed, notes = verify_report_evidence(evidence, page_texts)
            if not missing and not evidence:
                warnings.append(f"「{label}」没有可定位的原文证据")
            warnings.extend(f"「{label}」{note}" for note in notes)
            dimensions.append(
                SummarySection(
                    key=key, label=label, content=content[:2000],
                    evidence=evidence[:2], missing=missing,
                )
            )
            all_evidence.extend(evidence[:2])

        model_type = str(payload.get("paper_type") or paper_type).strip().lower()
        if model_type not in PAPER_TYPE_FOCUS:
            model_type = paper_type
        model_warnings = payload.get("warnings")
        if isinstance(model_warnings, list):
            warnings.extend(str(item)[:200] for item in model_warnings[:8])

        summary = ChineseSummary(
            dimensions=dimensions,
            overview=str(payload.get("overview") or "").strip()[:500],
            paper_type=model_type,
            warnings=warnings[:30],
        )
        # 类型判定理由放在 warnings 中，避免新增字段破坏既有读取方
        if type_reason:
            summary.warnings.append(f"论文类型依据：{type_reason}")
        return summary.model_dump(), all_evidence[:24], warnings[:30]

    def _build_technical(
        self,
        payload: dict[str, Any],
        paper_type: str,
        type_reason: str,
        page_texts: dict[int, str],
    ) -> tuple[dict[str, Any], list[ReportEvidence], list[str]]:
        all_keys = dict(TECHNICAL_CORE_DIMENSIONS + TECHNICAL_CONDITIONAL_DIMENSIONS)
        raw_sections = _rows_with_fallback(payload, "sections", set(all_keys))
        by_key: dict[str, Any] = {}
        for item in raw_sections:
            if str(item.get("key") or "") in all_keys:
                by_key[str(item["key"])] = item

        model_type = str(payload.get("paper_type") or paper_type).strip().lower()
        if model_type not in PAPER_TYPE_FOCUS:
            model_type = paper_type

        sections: list[TechnicalSection] = []
        all_evidence: list[ReportEvidence] = []
        warnings: list[str] = []
        for key, label in TECHNICAL_CORE_DIMENSIONS + TECHNICAL_CONDITIONAL_DIMENSIONS:
            raw = by_key.get(key, {})
            content = str(raw.get("content") or "").strip()
            applicable = bool(raw.get("applicable", True)) if raw else False
            if not content:
                content = "未说明"
                applicable = False
            evidence = _coerce_evidence(raw.get("evidence"))
            evidence, passed, notes = verify_report_evidence(evidence, page_texts)
            skip_reason = str(raw.get("skip_reason") or "").strip()
            if not applicable and not skip_reason:
                skip_reason = "论文原文未提供该方面信息"
            if applicable and not evidence:
                warnings.append(f"「{label}」没有可定位的原文证据")
            warnings.extend(f"「{label}」{note}" for note in notes)
            sections.append(
                TechnicalSection(
                    key=key, label=label, content=content[:3000],
                    evidence=evidence[:2], applicable=applicable,
                    skip_reason=skip_reason[:300],
                )
            )
            all_evidence.extend(evidence[:2])

        model_warnings = payload.get("warnings")
        if isinstance(model_warnings, list):
            warnings.extend(str(item)[:200] for item in model_warnings[:8])
        applicable_count = sum(1 for item in sections if item.applicable)
        if applicable_count < 4:
            warnings.append(
                f"仅 {applicable_count}/8 个核心维度有实质内容；"
                "该论文可能为理论或综述类，实验类维度不适用"
            )

        report = TechnicalReport(
            sections=sections,
            paper_type=model_type,
            type_reason=str(payload.get("type_reason") or type_reason)[:400],
            overview=str(payload.get("overview") or "").strip()[:500],
            warnings=warnings[:30],
        )
        return report.model_dump(), all_evidence[:24], warnings[:30]


__all__ = [
    "PROMPT_VERSION", "GenerationBudget", "GenerationResult",
    "ReportGenerator", "ReportGenerationError", "ReportBudgetExceeded",
    "ReportGenerationCancelled", "detect_paper_type", "select_sections",
    "report_signature", "section_signature", "verify_report_evidence",
]
