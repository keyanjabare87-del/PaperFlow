"""输出契约：事实 / 推断 / 建议 三分类。

为什么要给"每一句话"打标签，而不是在报告开头写一句免责声明：

免责声明挡不住读者把推断当结论。唯一可靠的做法是**逐条标注**，
并且在生成阶段就强制约束——没有通过引用校验的内容，不允许进入 `fact` 桶。

三个标签的定义（写进每次提示词，也写进报告图例）：

- ``fact``：论文原文里能找到对应句子。必须带 quote + 页码，且通过校验。
- ``inference``：模型基于已列事实做的解读、归纳、比较。**不允许携带 quote**
  （带了就意味着在暗示这是原文），只能引用事实编号。
- ``suggestion``：面向读者的行动建议、值得追的方向、可能的研究空白。
  本身不可能有原文支持，因此不参与引用校验，但必须能从事实推出。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

LABEL_FACT = "fact"
LABEL_INFERENCE = "inference"
LABEL_SUGGESTION = "suggestion"

LABEL_LABELS: dict[str, str] = {
    LABEL_FACT: "事实",
    LABEL_INFERENCE: "推断",
    LABEL_SUGGESTION: "建议",
}

#: 报告里用的短标记
LABEL_MARKS: dict[str, str] = {
    LABEL_FACT: "[事实]",
    LABEL_INFERENCE: "[推断]",
    LABEL_SUGGESTION: "[建议]",
}


@dataclass
class Evidence:
    """一条检索到的原文证据（一个向量分块）。"""

    evidence_id: str
    paper_id: str
    title: str
    #: 页码（1-based）；无法确定时为 None
    page: int | None
    #: 分块原文（校验用，保持原始换行）
    content: str
    #: 展示用片段（已折叠空白；默认就是 content 的紧凑形式）
    quote: str
    chunk_index: int | None = None
    score: float = 0.0
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "paper_id": self.paper_id,
            "title": self.title,
            "page": self.page,
            "chunk_index": self.chunk_index,
            "score": round(self.score, 4),
            "quote": self.quote,
            "source": self.source,
        }

    def as_rag_item(self) -> dict[str, Any]:
        """转成 ``app.rag`` 期望的证据字典（复用其上下文渲染与校验器）。"""
        return {
            "evidence_id": self.evidence_id,
            "source": self.title or self.source,
            "page": self.page,
            "chunk_index": self.chunk_index,
            "score": self.score,
            "content": self.content,
        }


@dataclass
class Citation:
    """一条通过（或未通过）校验的引用。"""

    evidence_id: str
    paper_id: str
    title: str
    page: int | None
    quote: str
    verified: bool
    #: True=精确子串；False=归一化后命中（PDF 排版差异）
    exact: bool = False
    #: 页码或证据被纠正时记录原因
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "paper_id": self.paper_id,
            "title": self.title,
            "page": self.page,
            "quote": self.quote,
            "verified": self.verified,
            "exact": self.exact,
            "note": self.note,
        }

    def display(self) -> str:
        page = f"第 {self.page} 页" if self.page else "页码未知"
        return f"{self.title or self.paper_id}｜{page}｜“{self.quote}”"


@dataclass
class Statement:
    """一条带标签的陈述。"""

    label: str
    text: str
    citations: list[Citation] = field(default_factory=list)
    #: 补充说明（例如"引用来自同页另一分块"）
    note: str = ""
    #: 推断/建议引用的"事实编号"，如 ["F1", "F3"]
    refs: list[str] = field(default_factory=list)
    #: 事实编号（生成结束后统一分配，仅 fact 有值）
    fact_id: str = ""

    @property
    def is_fact(self) -> bool:
        return self.label == LABEL_FACT

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "label_text": LABEL_LABELS.get(self.label, self.label),
            "text": self.text,
            "citations": [citation.to_dict() for citation in self.citations],
            "refs": list(self.refs),
            "fact_id": self.fact_id,
            "note": self.note,
        }


@dataclass
class SectionReading:
    """一个解读单元（章节 / 公式 / 指标 / 创新点…）。"""

    heading: str
    kind: str
    statements: list[Statement] = field(default_factory=list)
    #: 该单元涉及的页码
    pages: list[int] = field(default_factory=list)
    #: 生成失败时的原因（不影响其他单元）
    error: str = ""

    def facts(self) -> list[Statement]:
        return [item for item in self.statements if item.is_fact]

    def to_dict(self) -> dict[str, Any]:
        return {
            "heading": self.heading,
            "kind": self.kind,
            "pages": list(self.pages),
            "error": self.error,
            "statements": [item.to_dict() for item in self.statements],
        }


@dataclass
class ReadingResult:
    """一篇论文的深度阅读结果。"""

    paper_id: str
    title: str
    sections: list[SectionReading] = field(default_factory=list)
    #: 被引用校验拒绝的条目（保留原因，便于排查模型乱写）
    rejected: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0

    def all_statements(self) -> list[Statement]:
        return [item for section in self.sections for item in section.statements]

    @property
    def fact_count(self) -> int:
        return sum(1 for item in self.all_statements() if item.is_fact)

    @property
    def inference_count(self) -> int:
        return sum(1 for item in self.all_statements() if item.label == LABEL_INFERENCE)

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_id": self.paper_id,
            "title": self.title,
            "sections": [section.to_dict() for section in self.sections],
            "rejected": list(self.rejected),
            "stats": dict(self.stats),
            "warnings": list(self.warnings),
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }
