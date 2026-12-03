"""科研辅助模块（阶段 7）。

四个能力共用一条底线：**事实必须能回到原文，推断与建议必须显式标注**。

- :mod:`app.assist.retrieval`   —— 证据收集（支持限定到单篇论文）
- :mod:`app.assist.citation`    —— 引用校验（复用 RAG 的校验器 + 阶段 3 的归一化）
- :mod:`app.assist.qa`          —— 基于证据的问答
- :mod:`app.assist.deep_reading`—— 单篇深度阅读
- :mod:`app.assist.comparison`  —— 多论文比较
- :mod:`app.assist.research`    —— 方向梳理 / 相关工作 / 研究空白 / 阅读报告
"""

from .citation import CitationError, build_evidence_map, validate_claims
from .retrieval import EvidenceRetriever
from .schemas import (
    LABEL_FACT,
    LABEL_INFERENCE,
    LABEL_LABELS,
    LABEL_SUGGESTION,
    Citation,
    Evidence,
    ReadingResult,
    SectionReading,
    Statement,
)

__all__ = [
    "Citation",
    "CitationError",
    "Evidence",
    "EvidenceRetriever",
    "LABEL_FACT",
    "LABEL_INFERENCE",
    "LABEL_LABELS",
    "LABEL_SUGGESTION",
    "ReadingResult",
    "SectionReading",
    "Statement",
    "build_evidence_map",
    "validate_claims",
]
