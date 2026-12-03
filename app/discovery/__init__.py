"""PaperFlow 论文发现（Discovery）模块。

职责边界（本阶段）：
    搜索 → 元数据提取 → 格式统一 → 去重 → 排序 → 筛选 → 保存「候选论文」

明确不做：
    下载 PDF、解析全文、LLM 分析、写入本地文献库主表（`papers`）或向量库（Chroma）。

因此本模块产出的 :class:`~app.discovery.schemas.PaperMetadata` 是**候选**，
与本地已保存论文（`data/database/paper_registry_v2.sqlite` 的 `papers` 表、
`data/chroma/` 的向量）严格区分，通过 ``in_library`` 字段做只读比对标记。
"""

from __future__ import annotations

__all__ = [
    "schemas",
    "http_client",
    "deduplicator",
    "search_service",
]
