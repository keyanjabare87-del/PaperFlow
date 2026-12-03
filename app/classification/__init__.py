"""论文自动分类与标签管理（阶段 4）。

职责：
    基于阶段 3 的结构化分析 → 受控体系内分类 → 生成标签 → 落库 → 支持人工修改

边界：
    ✅ 分类、打标签、人工确认/修改、按分类与标签检索
    ❌ 不做问答、不做向量化、不重建论文登记表

核心约束：
    **分类只能来自 config/taxonomy.yaml**。模型自创的分类会被标记待人工确认，
    而不是直接写入库——这是"不完全依赖模型自由生成"的落地点。
"""

from __future__ import annotations

__all__ = [
    "category_schema",
    "classifier",
    "tag_generator",
    "classification_service",
    "store",
]
