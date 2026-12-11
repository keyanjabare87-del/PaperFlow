"""报告数据契约（Pydantic v2）。

两类报告刻意使用**不同的结构**，以满足不同目的：
- :class:`ChineseSummary`：面向快速阅读，固定 10 个中文维度，缺失显式标记。
- :class:`TechnicalReport`：面向技术复现，按论文类型动态选择维度，
  支持公式、算法流程、消融实验、复现难点等技术细节。

所有结论必须携带可回查的证据（引文 + 页码 + 章节）；没有证据的内容
会被标记为 ``supported=False``，不得伪装成原文事实。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterator

from pydantic import BaseModel, ConfigDict, Field, field_validator

# --------------------------------------------------------------------------- #
# 常量：报告类型与维度
# --------------------------------------------------------------------------- #

REPORT_CHINESE_SUMMARY = "chinese_summary"
REPORT_TECHNICAL = "technical_report"
REPORT_TYPES: tuple[str, ...] = (REPORT_CHINESE_SUMMARY, REPORT_TECHNICAL)

REPORT_TYPE_LABELS: dict[str, str] = {
    REPORT_CHINESE_SUMMARY: "中文总结",
    REPORT_TECHNICAL: "技术分析报告",
}

#: 中文总结的 10 个维度（顺序即展示顺序）
SUMMARY_DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("background", "研究背景"),
    ("problem", "研究问题"),
    ("objective", "研究目标"),
    ("method", "核心方法"),
    ("innovation", "主要创新点"),
    ("dataset", "数据集"),
    ("experiments", "实验结果"),
    ("conclusion", "研究结论"),
    ("limitations", "局限性"),
    ("applications", "适用场景"),
)

#: 技术报告核心维度（所有论文都应尝试覆盖）
TECHNICAL_CORE_DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("tech_route", "论文技术路线"),
    ("architecture", "方法整体架构"),
    ("modules", "核心模块"),
    ("dataset_preprocess", "数据集与预处理"),
    ("experiment_setup", "实验设置"),
    ("metrics", "评价指标"),
    ("advantages", "方法优势"),
    ("limitations", "方法局限"),
)

#: 技术报告条件维度（由 Agent 根据论文类型选择，不强制所有论文同构）
TECHNICAL_CONDITIONAL_DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("formulas", "数学公式与变量解释"),
    ("algorithm", "算法流程"),
    ("baselines", "对比方法"),
    ("ablation", "消融实验"),
    ("key_findings", "核心实验结论"),
    ("reproduction", "复现难点"),
    ("reusable_design", "可借鉴的技术设计"),
)

#: 论文类型 → 建议深挖的条件维度（规则层，模型可增删但需说明理由）
PAPER_TYPE_FOCUS: dict[str, tuple[str, ...]] = {
    "algorithm": ("formulas", "algorithm", "baselines", "ablation", "reproduction"),
    "multimodal": ("architecture", "modules", "dataset_preprocess", "baselines", "key_findings"),
    "theory": ("formulas", "modules", "key_findings", "limitations"),
    "experimental": ("dataset_preprocess", "experiment_setup", "baselines", "ablation", "key_findings"),
    "general": ("key_findings", "reproduction", "reusable_design"),
}

ANALYSIS_DEPTHS: tuple[str, ...] = ("quick", "standard", "deep")

SOURCE_MODEL = "model"
SOURCE_USER_EDIT = "user_edit"
SOURCE_RESTORED = "restored"
REPORT_SOURCES: tuple[str, ...] = (SOURCE_MODEL, SOURCE_USER_EDIT, SOURCE_RESTORED)

STATUS_PENDING = "pending"
STATUS_OK = "ok"
STATUS_FAILED = "failed"
REPORT_STATUSES: tuple[str, ...] = (STATUS_PENDING, STATUS_OK, STATUS_FAILED)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


# --------------------------------------------------------------------------- #
# 证据
# --------------------------------------------------------------------------- #


class ReportEvidence(BaseModel):
    """一条可回查的证据。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    quote: str = ""
    page: int | None = None
    section: str = ""
    #: None=未核验；True=原文命中；False=未命中（不得静默删除）
    verified: bool | None = None
    note: str = ""

    @field_validator("quote", mode="before")
    @classmethod
    def _clean_quote(cls, value: Any) -> str:
        return _clean_text(value)

    @property
    def locator(self) -> str:
        parts: list[str] = []
        if self.section:
            parts.append(self.section)
        if self.page:
            parts.append(f"第 {self.page} 页")
        return " · ".join(parts) if parts else "页码未说明"


# --------------------------------------------------------------------------- #
# 章节级中间结果（分阶段分析产物）
# --------------------------------------------------------------------------- #


class SectionAnalysis(BaseModel):
    """单个章节的分析结果（中间产物，落盘后可复用）。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    heading: str = ""
    page_start: int | None = None
    page_end: int | None = None
    #: 该章节的关键信息（中文）
    key_points: list[str] = Field(default_factory=list)
    #: 方法/公式/实验等技术细节（中文）
    technical_notes: list[str] = Field(default_factory=list)
    evidence: list[ReportEvidence] = Field(default_factory=list)
    #: 模型判断是否值得进一步深挖（供编排器决定下一步）
    worth_deeper: bool = False
    deeper_reason: str = ""
    warnings: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 中文总结
# --------------------------------------------------------------------------- #


class SummarySection(BaseModel):
    """中文总结的一个维度。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    key: str
    label: str
    content: str = ""
    evidence: list[ReportEvidence] = Field(default_factory=list)
    #: True 表示论文没有提供该信息，内容应为"未说明"而非编造
    missing: bool = False

    @property
    def supported(self) -> bool:
        """是否有至少一条通过核验的证据。"""
        return any(item.verified is True for item in self.evidence)


class ChineseSummary(BaseModel):
    """中文总结：10 个固定维度，适合快速判断论文是否值得读。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    dimensions: list[SummarySection] = Field(default_factory=list)
    overview: str = ""
    paper_type: str = "general"
    warnings: list[str] = Field(default_factory=list)

    @classmethod
    def empty(cls, *, paper_type: str = "general", reason: str = "") -> "ChineseSummary":
        return cls(
            dimensions=[
                SummarySection(key=key, label=label, content="未说明", missing=True)
                for key, label in SUMMARY_DIMENSIONS
            ],
            overview=reason or "未生成内容。",
            paper_type=paper_type,
            warnings=[reason] if reason else [],
        )

    def dimension(self, key: str) -> SummarySection | None:
        return next((item for item in self.dimensions if item.key == key), None)


# --------------------------------------------------------------------------- #
# 技术报告
# --------------------------------------------------------------------------- #


class TechnicalSection(BaseModel):
    """技术报告的一个维度（按论文类型动态选择）。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    key: str
    label: str
    content: str = ""
    evidence: list[ReportEvidence] = Field(default_factory=list)
    #: 该维度是否适用于本文（不适用时说明原因）
    applicable: bool = True
    skip_reason: str = ""

    @property
    def supported(self) -> bool:
        return any(item.verified is True for item in self.evidence)


class TechnicalReport(BaseModel):
    """技术分析报告：结构随论文类型变化，不强制所有论文同构。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    sections: list[TechnicalSection] = Field(default_factory=list)
    paper_type: str = "general"
    type_reason: str = ""
    overview: str = ""
    warnings: list[str] = Field(default_factory=list)

    @classmethod
    def empty(cls, *, paper_type: str = "general", reason: str = "") -> "TechnicalReport":
        return cls(
            sections=[
                TechnicalSection(key=key, label=label, content="未说明", applicable=False,
                                 skip_reason=reason or "未生成内容")
                for key, label in (TECHNICAL_CORE_DIMENSIONS + TECHNICAL_CONDITIONAL_DIMENSIONS)
            ],
            paper_type=paper_type,
            type_reason=reason,
            overview=reason or "未生成内容。",
            warnings=[reason] if reason else [],
        )

    def section(self, key: str) -> TechnicalSection | None:
        return next((item for item in self.sections if item.key == key), None)


# --------------------------------------------------------------------------- #
# 版本记录
# --------------------------------------------------------------------------- #


class ReportVersion(BaseModel):
    """一个报告版本（不可变记录；恢复/编辑均以新版本追加）。"""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    report_id: str
    paper_id: str
    report_type: str
    generation_version: int
    source: str = SOURCE_MODEL
    status: str = STATUS_PENDING

    #: 中文总结或技术报告的 JSON 序列化
    content: dict[str, Any] = Field(default_factory=dict)
    #: 汇总后的证据列表（便于版本对比与前端展示）
    evidence: list[ReportEvidence] = Field(default_factory=list)

    model_name: str = ""
    prompt_version: str = ""
    user_instruction: str = ""
    focus_sections: list[str] = Field(default_factory=list)
    template_id: str = ""
    depth: str = "standard"
    #: 去重签名（含内容、报告类型、模型、Prompt、用户指令等）
    signature: str = ""
    error: str = ""
    created_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)

    def content_model(self) -> ChineseSummary | TechnicalReport | None:
        """按 report_type 还原为强类型对象。"""
        try:
            if self.report_type == REPORT_CHINESE_SUMMARY:
                return ChineseSummary.model_validate(self.content)
            if self.report_type == REPORT_TECHNICAL:
                return TechnicalReport.model_validate(self.content)
        except Exception:
            return None
        return None

    def iter_evidence(self) -> Iterator[ReportEvidence]:
        yield from self.evidence


class ReportOutcome(BaseModel):
    """一次生成操作的结果摘要（供任务结果/API 返回）。"""

    model_config = ConfigDict(extra="ignore")

    paper_id: str = ""
    report_type: str = ""
    report_id: str = ""
    generation_version: int = 0
    status: str = STATUS_FAILED
    from_cache: bool = False
    llm_calls: int = 0
    sections_analyzed: int = 0
    evidence_total: int = 0
    evidence_verified: int = 0
    elapsed_seconds: float = 0.0
    error: str = ""
    warnings: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK and bool(self.report_id)


__all__ = [
    "REPORT_TYPES", "REPORT_TYPE_LABELS", "SUMMARY_DIMENSIONS",
    "TECHNICAL_CORE_DIMENSIONS", "TECHNICAL_CONDITIONAL_DIMENSIONS",
    "PAPER_TYPE_FOCUS", "ANALYSIS_DEPTHS", "REPORT_SOURCES", "REPORT_STATUSES",
    "SOURCE_MODEL", "SOURCE_USER_EDIT", "SOURCE_RESTORED",
    "STATUS_PENDING", "STATUS_OK", "STATUS_FAILED",
    "ReportEvidence", "SectionAnalysis", "SummarySection", "ChineseSummary",
    "TechnicalSection", "TechnicalReport", "ReportVersion", "ReportOutcome",
]
