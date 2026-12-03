"""服务装配：把四个阶段的实现组装成一份可注入的依赖包。

节点函数不直接 ``import`` 具体服务，而是从 :class:`ServiceBundle` 取。
好处有两个：

1. 节点可以被离线测试（测试里塞入桩服务即可，不联网、不碰生产库）；
2. 「四个阶段共用同一个 SQLite」这件事只在这里写一次，不会因为
   某个节点的构造参数漏传而分裂成两套库。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import WorkflowConfig


@dataclass
class ServiceBundle:
    """工作流依赖包（全部由 :func:`build_services` 构造）。"""

    config: WorkflowConfig
    #: 检索（app.discovery.SearchService）
    search: Any
    #: 下载（app.download.DownloadService）
    download: Any
    #: 解析 + 结构化抽取（app.analysis.AnalysisService）
    analysis: Any
    #: 分类打标（app.classification.ClassificationService）
    classification: Any
    #: 论文登记表（data.database.PaperRegistry）
    registry: Any
    #: 分析结果存储（app.analysis.AnalysisStore）
    analysis_store: Any
    #: 分类结果存储（app.classification.ClassificationStore）
    classification_store: Any
    #: 分类体系（app.classification.Taxonomy）
    taxonomy: Any = None
    #: 装配过程中的降级说明（例如某个源初始化失败）
    notes: list[str] = field(default_factory=list)
    #: 文献库服务（惰性构造：只有入库/索引阶段才需要）
    _library: Any = None

    # ---- 便捷属性：节点与 CLI 都要用 ---- #
    @property
    def db_path(self) -> Path:
        return Path(self.config.db_path)

    @property
    def library(self) -> Any:
        """文献库服务（复用同一 registry / analysis_store / classification_store）。"""
        if self._library is None:
            from app.library.library_service import LibraryService

            self._library = LibraryService(
                registry=self.registry,
                analysis_store=self.analysis_store,
                classification_store=self.classification_store,
                analysis_service=self.analysis,
                classification_service=self.classification,
            )
        return self._library

    @property
    def report_dir(self) -> Path:
        return Path(self.config.report_dir)

    @property
    def library_dir(self) -> Path:
        return Path(self.config.library_dir)

    def describe(self) -> dict[str, object]:
        return {
            **self.config.describe(),
            "notes": list(self.notes),
        }


def build_services(
    config: WorkflowConfig | None = None,
    *,
    analysis_client: Any | None = None,
    taxonomy: Any | None = None,
) -> ServiceBundle:
    """构造全部服务。

    Args:
        config: 工作流配置；None 表示按环境变量构造（生产默认路径）。
        analysis_client: 结构化抽取用的模型客户端；None 表示用默认。
        taxonomy: 已加载的分类体系；None 表示从 ``config.taxonomy_path`` 加载。
    """
    from data.database.paper_registry import PaperRegistry

    from ..analysis.analysis_service import AnalysisService
    from ..analysis.paper_analyzer import PaperAnalyzer
    from ..analysis.store import AnalysisStore
    from ..classification.category_schema import load_taxonomy
    from ..classification.classification_service import ClassificationService
    from ..classification.store import ClassificationStore
    from ..discovery.search_service import SearchService
    from ..download.download_manager import DownloadManager
    from ..download.download_service import DownloadService

    config = config or WorkflowConfig.from_env()
    config.ensure_dirs()

    notes: list[str] = []

    search = SearchService(config.discovery)
    notes.extend(search.notes)

    registry = PaperRegistry(config.db_path)
    registry.initialize()

    manager = DownloadManager(config.download.database_path)
    manager.initialize()

    download = DownloadService(
        config=config.download,
        manager=manager,
        registry=registry,
    )

    analysis_store = AnalysisStore(db_path=config.db_path, parsed_dir=config.parsed_dir)
    analysis_store.initialize()

    analyzer = PaperAnalyzer(client=analysis_client) if analysis_client is not None else PaperAnalyzer()
    analysis = AnalysisService(registry=registry, store=analysis_store, analyzer=analyzer)

    classification_store = ClassificationStore(config.db_path)
    classification_store.initialize()

    loaded_taxonomy = taxonomy if taxonomy is not None else load_taxonomy(config.taxonomy_path)
    classification = ClassificationService(
        taxonomy=loaded_taxonomy,
        store=classification_store,
        analysis_store=analysis_store,
        registry=registry,
    )

    return ServiceBundle(
        config=config,
        search=search,
        download=download,
        analysis=analysis,
        classification=classification,
        registry=registry,
        analysis_store=analysis_store,
        classification_store=classification_store,
        taxonomy=loaded_taxonomy,
        notes=notes,
    )
