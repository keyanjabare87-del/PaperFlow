"""论文解析与结构化分析（阶段 3）。

职责：
    PDF → 结构化文本（章节/页码/参考文献）→ Qwen 抽取 10 个字段 → 证据核验 → 落库

边界：
    ✅ 解析、结构化抽取、证据核验、状态管理
    ❌ 不做论文问答 / 对话 / 向量化（问答属下游 `app/rag/`，不属于本阶段）
"""

from __future__ import annotations

__all__ = [
    "schemas",
    "pdf_parser",
    "paper_analyzer",
    "analysis_service",
    "store",
]
