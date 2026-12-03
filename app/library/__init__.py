"""个人文献库（阶段 6）。

分层：

- :mod:`app.library.query`          —— SQLite 元数据检索（纯 SQL 构造，无副作用）
- :mod:`app.library.vector_index`   —— Chroma 一致性封装（删除/重建/元数据回填）
- :mod:`app.library.library_service`—— 组合两者，提供"查/看/改/删/重解析/重分类/体检"
- :mod:`app.library.run_library`    —— 命令行

**不新建数据库、不新建向量库**：SQLite 仍用 ``paper_registry_v2.sqlite``
（与 papers / paper_downloads / paper_analysis / paper_classification 同库），
向量仍用 ``data/chroma`` 下的 ``paperflow_papers`` 集合。
"""

from .library_service import LibraryService
from .query import LibraryQuery
from .vector_index import ChunkHit, ChromaVectorIndex, VectorIndexError

__all__ = [
    "ChunkHit",
    "ChromaVectorIndex",
    "LibraryQuery",
    "LibraryService",
    "VectorIndexError",
]
