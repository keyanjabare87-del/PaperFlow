"""论文解析与结构化分析的数据契约（Pydantic v2）。

两类模型
--------
1. **解析产物** :class:`ParsedPaper`：PyMuPDF 提取后的标题/作者/摘要/章节/参考文献/页码。
2. **分析产物** :class:`PaperAnalysis`：Qwen 从正文中抽取的 10 个结构化字段。

设计要点
--------
- **统一的字段形状**：10 个字段共用 :class:`AnalysisField`（``summary`` + ``items`` +
  ``pages`` + ``evidence``）。形状统一带来三个好处：JSON 稳定、校验简单、
  "每项信息的来源页码与原文证据"有固定位置可放。
- **缺失即空**：找不到信息时 ``summary=None``、``items=[]``、``pages=[]``，
  **不允许**用"可能""推测"类表述填充。
- **页码可核验**：``pages`` 由模型标注，但最终是否可信由
  :func:`app.analysis.analysis_service.verify_evidence` 逐条比对原文后决定。
- **容忍多余键**：模型偶尔会加 ``confidence`` 之类的键，``extra="ignore"``
  避免因无关键触发无谓重试；但"缺字段"仍可被 :meth:`PaperAnalysis.missing_fields` 发现。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterator

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: 10 个结构化分析字段（顺序即报告与提示词中的顺序）
ANALYSIS_FIELDS: tuple[str, ...] = (
    "research_problem",
    "research_motivation",
    "methodology",
    "model_architecture",
    "dataset",
    "evaluation_metrics",
    "experimental_results",
    "contributions",
    "limitations",
    "research_field",
)

#: 各字段的中文名（用于提示词、报告与告警文案）
FIELD_LABELS: dict[str, str] = {
    "research_problem": "研究问题",
    "research_motivation": "研究动机",
    "methodology": "研究方法",
    "model_architecture": "模型/算法结构",
    "dataset": "数据集",
    "evaluation_metrics": "评价指标",
    "experimental_results": "实验结果",
    "contributions": "主要贡献",
    "limitations": "研究局限",
    "research_field": "所属研究领域",
}

#: 多值型字段（更适合用 items 表达）；其余以 summary 为主
MULTI_VALUE_FIELDS: frozenset[str] = frozenset(
    {"dataset", "evaluation_metrics", "contributions", "limitations"}
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_str(value: Any) -> Any:
    """把空白字符串归一为 None（模型常返回 "" 或 "N/A"）。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.lower() in {"", "null", "none", "n/a", "na", "unknown", "未说明", "未提及"}:
        return None
    return text


class Evidence(BaseModel):
    """原文证据片段。

    ``quote`` 必须是原文**连续片段**（不得改写、不得拼接），
    由校验阶段逐条与 PDF 文本比对，比对失败会在结果中标记。
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    #: 原文引文（建议 10~60 词）
    quote: str = ""
    #: 该引文所在页码（1-based）；模型不确定时为 None
    page: int | None = None
    #: 该引文是否通过原文比对；None 表示未校验。
    #: **只能由 verify_evidence 写入**，模型输出会被 from_llm_payload 剥离。
    verified: bool | None = None

    @field_validator("quote", mode="before")
    @classmethod
    def _clean_quote(cls, value: Any) -> Any:
        return _clean_str(value) or ""


class AnalysisField(BaseModel):
    """单个结构化字段。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    #: 一句话概括（缺失为 None）
    summary: str | None = None
    #: 条目化内容（数据集名、指标名、贡献点等；缺失为空列表）
    items: list[str] = Field(default_factory=list)
    #: 该信息出现的页码（1-based，已去重升序）
    pages: list[int] = Field(default_factory=list)
    #: 支撑该字段的原文证据
    evidence: list[Evidence] = Field(default_factory=list)
    #: 证据是否通过原文比对；None 表示未校验（由校验阶段填写，模型不应输出）
    verified: bool | None = None
    #: 模型**原始标注**的页码（核验纠正之前），仅供审计与回溯。
    #: None 表示尚未核验过；一旦核验就固定为首次核验时的模型标注值，
    #: 后续 reverify 不会覆盖（否则纠正后的页码会被当成"模型标注"）。
    model_cited_pages: list[int] | None = None

    @field_validator("summary", mode="before")
    @classmethod
    def _clean_summary(cls, value: Any) -> Any:
        return _clean_str(value)

    @field_validator("items", mode="before")
    @classmethod
    def _clean_items(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value.strip() else []
        if isinstance(value, list):
            cleaned: list[str] = []
            for item in value:
                text = _clean_str(item) if isinstance(item, str) else item
                if isinstance(text, str) and text:
                    cleaned.append(text)
            return cleaned
        return []

    @field_validator("pages", mode="before")
    @classmethod
    def _clean_pages(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, (int, str)):
            value = [value]
        if not isinstance(value, list):
            return []
        pages: list[int] = []
        for item in value:
            try:
                number = int(item)
            except (TypeError, ValueError):
                continue
            if number > 0:
                pages.append(number)
        return sorted(set(pages))

    @field_validator("evidence", mode="before")
    @classmethod
    def _clean_evidence(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list):
            # 兼容模型把 evidence 写成纯字符串列表的情况
            return [{"quote": item} if isinstance(item, str) else item for item in value]
        return []

    @field_validator("model_cited_pages", mode="before")
    @classmethod
    def _clean_model_cited_pages(cls, value: Any) -> Any:
        if value is None:
            return None
        return cls._clean_pages(value)

    @property
    def is_empty(self) -> bool:
        """是否完全没有内容（用于统计"提取到几项"）。"""
        return not self.summary and not self.items

    def as_text(self) -> str:
        """渲染为便于人工阅读的一行/多行文本。"""
        parts: list[str] = []
        if self.summary:
            parts.append(self.summary)
        if self.items:
            parts.append("；".join(self.items))
        return "\n".join(parts) if parts else ""


#: 核验结论只能由 ``verify_evidence`` 写入。这些键即使出现在模型输出里也必须剥离：
#: ``AnalysisField.verified`` 是声明字段，模型若输出 ``verified: true``，
#: 在"字段没有任何证据"（核验阶段 results 为空、不覆盖）时会直接落库，
#: 让用户看到一个从未核验过的字段标着"已核验"。
_VERIFICATION_OWNED_FIELD_KEYS = frozenset({"verified", "model_cited_pages"})
_VERIFICATION_OWNED_EVIDENCE_KEYS = frozenset({"verified"})


def _strip_verification_fields(value: Any) -> Any:
    """剥离模型输出中属于"核验阶段"的键（字段级 + 证据级）。"""
    if not isinstance(value, dict):
        return value
    cleaned = {
        key: item for key, item in value.items() if key not in _VERIFICATION_OWNED_FIELD_KEYS
    }
    evidence = cleaned.get("evidence")
    if isinstance(evidence, list):
        cleaned["evidence"] = [
            {
                key: item
                for key, item in entry.items()
                if key not in _VERIFICATION_OWNED_EVIDENCE_KEYS
            }
            if isinstance(entry, dict)
            else entry
            for entry in evidence
        ]
    return cleaned


class PaperAnalysis(BaseModel):
    """一篇论文的完整结构化分析。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    #: 本地文献库的 paper_id（`P-...`）
    paper_id: str
    #: 论文标题（来自解析结果，不是模型生成）
    title: str = ""

    research_problem: AnalysisField = Field(default_factory=AnalysisField)
    research_motivation: AnalysisField = Field(default_factory=AnalysisField)
    methodology: AnalysisField = Field(default_factory=AnalysisField)
    model_architecture: AnalysisField = Field(default_factory=AnalysisField)
    dataset: AnalysisField = Field(default_factory=AnalysisField)
    evaluation_metrics: AnalysisField = Field(default_factory=AnalysisField)
    experimental_results: AnalysisField = Field(default_factory=AnalysisField)
    contributions: AnalysisField = Field(default_factory=AnalysisField)
    limitations: AnalysisField = Field(default_factory=AnalysisField)
    research_field: AnalysisField = Field(default_factory=AnalysisField)

    #: 生成该分析的模型名
    model: str = ""
    #: 提示词版本（便于结果可比与回溯）
    prompt_version: str = ""
    #: 分析时间（UTC）
    analyzed_at: str = Field(default_factory=_now)
    #: 全量证据是否通过原文比对
    evidence_valid: bool | None = None
    #: 过程告警（字段缺失、证据不匹配、输出截断等），不隐藏问题
    warnings: list[str] = Field(default_factory=list)

    def field(self, name: str) -> AnalysisField:
        """按字段名取 :class:`AnalysisField`。"""
        return getattr(self, name)  # type: ignore[no-any-return]

    def iter_fields(self) -> Iterator[tuple[str, AnalysisField]]:
        """按固定顺序遍历 10 个字段。"""
        for name in ANALYSIS_FIELDS:
            yield name, self.field(name)

    @classmethod
    def from_llm_payload(
        cls,
        payload: dict[str, Any],
        *,
        paper_id: str,
        title: str,
        model: str,
        prompt_version: str,
    ) -> "PaperAnalysis":
        """由模型输出的 JSON dict 构造，并记录缺失字段。

        缺字段不抛错（避免 4B 模型的小疏漏导致整次分析失败），
        但会写入 ``warnings``，让"少提取了什么"可见。
        """
        missing = [name for name in ANALYSIS_FIELDS if name not in payload]
        analysis = cls.model_validate(
            {
                **{
                    key: _strip_verification_fields(value)
                    for key, value in payload.items()
                    if key in ANALYSIS_FIELDS
                },
                "paper_id": paper_id,
                "title": title,
                "model": model,
                "prompt_version": prompt_version,
            }
        )
        if missing:
            labels = "、".join(FIELD_LABELS.get(name, name) for name in missing)
            analysis.warnings.append(f"模型输出缺少字段，已按空值处理：{labels}")
        return analysis

    def filled_field_count(self) -> int:
        """有内容的字段数量（0~10），用于质量统计。"""
        return sum(1 for _, field in self.iter_fields() if not field.is_empty)


class EvidenceCheck(BaseModel):
    """单条证据的原文比对结果。"""

    model_config = ConfigDict(extra="ignore")

    field_name: str
    quote: str
    cited_page: int | None = None
    #: 实际命中的页码；未命中为 None
    matched_page: int | None = None
    valid: bool = False
    #: 判定说明（未命中时给出原因）
    note: str = ""


class Section(BaseModel):
    """解析出的章节。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    #: 章节标题原文（如 "3.2 Multi-Head Attention"）
    heading: str
    #: 层级：1 为一级标题，2 为二级；无法判断时为 1
    level: int = 1
    #: 起始页码（1-based）
    page_start: int | None = None
    #: 结束页码
    page_end: int | None = None
    #: 章节正文（可能被截断，见 ``truncated``）
    text: str = ""
    #: 正文是否被截断（为控制提示词长度，单章节有上限）
    truncated: bool = False

    @property
    def char_count(self) -> int:
        return len(self.text)


class ParsedPaper(BaseModel):
    """一次 PDF 解析的完整产物（会以 JSON 落盘到 data/parsed/）。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    paper_id: str = ""
    title: str = ""
    authors: list[str] = Field(default_factory=list)
    abstract: str = ""
    #: 摘要所在页码
    abstract_pages: list[int] = Field(default_factory=list)
    #: 章节（含 Abstract，若识别到）
    sections: list[Section] = Field(default_factory=list)
    #: 参考文献条目（尽量按条目切分，失败时为空）
    references: list[str] = Field(default_factory=list)
    #: PDF 总页数
    page_count: int = 0
    #: 无文本层的页码（扫描页）
    empty_pages: list[int] = Field(default_factory=list)
    #: 是否需要 OCR（存在无文本页且未提供 OCR 引擎）
    needs_ocr: bool = False
    #: 解析器标识（含版本，便于结果回溯）
    parser: str = "pymupdf"
    parsed_at: str = Field(default_factory=_now)
    warnings: list[str] = Field(default_factory=list)
    #: 逐页原始文本（Phase 4 O-07）：随解析产物持久化，使证据核验、RAG 归属等
    #: 下游步骤**不再二次打开 PDF**。旧缓存 JSON 无此字段时保持 None，
    #: 调用方需回退到 ``load_page_texts(pdf_path)``。
    page_texts: dict[int, str] | None = None

    @property
    def body_char_count(self) -> int:
        return sum(section.char_count for section in self.sections)

    def section_by_keyword(self, *keywords: str) -> Section | None:
        """按标题关键字查找第一个匹配章节（大小写不敏感）。"""
        lowered = [keyword.lower() for keyword in keywords]
        for section in self.sections:
            heading = section.heading.lower()
            if any(keyword in heading for keyword in lowered):
                return section
        return None


class AnalysisRecord(BaseModel):
    """落库/查询用的分析记录摘要（不含完整 JSON，便于列表展示）。"""

    model_config = ConfigDict(extra="ignore")

    paper_id: str
    title: str = ""
    parse_status: str = ""
    analysis_status: str = ""
    model: str = ""
    prompt_version: str = ""
    page_count: int = 0
    filled_fields: int = 0
    evidence_valid: bool | None = None
    parsed_path: str | None = None
    created_at: str = ""
    updated_at: str = ""
    error_message: str = ""
