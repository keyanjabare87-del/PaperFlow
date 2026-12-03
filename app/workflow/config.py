"""工作流配置与运行选项。

这里只做「收拢」和「校验」，不新造业务参数：检索参数来自
``DiscoveryConfig``，下载参数来自 ``DownloadConfig``，本类负责保证
**四个阶段共用同一个 SQLite 库**——这是最容易被忽略、也最容易出错的地方。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_PARSED_DIR = PROJECT_ROOT / "data" / "parsed"
DEFAULT_REPORT_DIR = PROJECT_ROOT / "data" / "reports"
DEFAULT_LIBRARY_DIR = PROJECT_ROOT / "data" / "library"
DEFAULT_CHECKPOINT_DB = PROJECT_ROOT / "data" / "database" / "paperflow_checkpoints.sqlite"
DEFAULT_TAXONOMY = PROJECT_ROOT / "config" / "taxonomy.yaml"

#: 只检索：生成候选后即结束，不下载
MODE_SEARCH = "search"
#: 检索 + 下载：不解析，用于先攒 PDF 再离线处理
MODE_DOWNLOAD = "download"
#: 全流程：检索 → 下载 → 解析分析 → 分类 → 入库
MODE_FULL = "full"

ALL_MODES: tuple[str, ...] = (MODE_SEARCH, MODE_DOWNLOAD, MODE_FULL)

#: 模式的中文名（报告与 CLI 共用，避免两处各写一份翻译）
MODE_LABELS: dict[str, str] = {
    MODE_SEARCH: "只检索",
    MODE_DOWNLOAD: "检索+下载",
    MODE_FULL: "全流程",
}

#: 单次候选上限的硬顶。再高既拖慢检索，也让人工确认失去意义。
MAX_CANDIDATES_LIMIT = 100


@dataclass
class WorkflowOptions:
    """一次工作流的运行选项（**控制行为**，不含检索条件）。

    检索条件（主题/年份/作者/会议…）由意图解析产出，不放在这里——
    两者混在一起会导致"用户改了一句自然语言，却要改运行参数"的混乱。
    """

    #: 执行范围，见 ``ALL_MODES``
    mode: str = MODE_FULL
    #: 是否需要人工确认候选论文（False 则检索后直接进入下载）
    require_review: bool = True
    #: 候选论文上限（检索结果截断到此数）
    max_candidates: int = 20
    #: 下载篇数上限；None 表示不额外限制
    download_limit: int | None = None
    #: 解析分析篇数上限；None 表示不额外限制
    analysis_limit: int | None = None
    #: 覆盖意图解析出的数据源；None 表示采用意图结果
    sources: list[str] | None = None
    #: 是否按「优先关注」词做偏好前置（稳定分组，不改写检索排序模型）
    apply_focus_preference: bool = True
    #: 下载并发数；None 采用 DownloadConfig 默认值
    workers: int | None = None

    def __post_init__(self) -> None:
        if self.mode not in ALL_MODES:
            raise ValueError(f"未知 mode={self.mode!r}，可选：{', '.join(ALL_MODES)}")

        self.max_candidates = max(1, min(int(self.max_candidates), MAX_CANDIDATES_LIMIT))
        for name in ("download_limit", "analysis_limit"):
            value = getattr(self, name)
            if value is not None and int(value) <= 0:
                setattr(self, name, None)
        if self.workers is not None:
            self.workers = max(1, int(self.workers))
        if self.sources is not None:
            # 去重保序；非法源名交给 SearchQuery 校验时统一报错
            seen: list[str] = []
            for source in self.sources:
                text = str(source).strip()
                if text and text not in seen:
                    seen.append(text)
            self.sources = seen or None

    def to_dict(self) -> dict[str, Any]:
        return {item.name: getattr(self, item.name) for item in fields(self)}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "WorkflowOptions":
        """从状态里还原（节点路由需要读选项，状态里存的是 dict）。"""
        payload = dict(data or {})
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in payload.items() if key in known})

    def describe(self) -> dict[str, object]:
        mode_label = {
            MODE_SEARCH: "只检索",
            MODE_DOWNLOAD: "检索+下载",
            MODE_FULL: "全流程",
        }[self.mode]
        return {
            "mode": self.mode,
            "mode_label": mode_label,
            "require_review": self.require_review,
            "max_candidates": self.max_candidates,
            "download_limit": self.download_limit,
            "analysis_limit": self.analysis_limit,
            "sources": list(self.sources) if self.sources else "自动",
            "workers": self.workers,
        }


@dataclass
class WorkflowConfig:
    """四个阶段的运行配置集合。

    所有路径都在这里定死并显式传递，避免"搜索写 A 目录、下载读 B 目录"
    这类只会在联调时才暴露的错位。
    """

    discovery: Any  # DiscoveryConfig
    download: Any  # DownloadConfig
    #: 四阶段共用的 SQLite 库（论文登记 + 下载记录 + 分析 + 分类）
    db_path: Path
    parsed_dir: Path = DEFAULT_PARSED_DIR
    report_dir: Path = DEFAULT_REPORT_DIR
    library_dir: Path = DEFAULT_LIBRARY_DIR
    checkpoint_db: Path = DEFAULT_CHECKPOINT_DB
    taxonomy_path: Path = DEFAULT_TAXONOMY
    #: 工作流运行记录目录（每个 thread 一个 JSON，含逐步状态）。
    #: None 表示跟随 ``library_dir/runs``——**必须延迟计算**：
    #: 写成 ``DEFAULT_LIBRARY_DIR / "runs"`` 时，即使传入自定义 library_dir，
    #: 运行记录仍会写进项目默认目录（实测踩过：`--library-dir` 指到临时目录，
    #: 快照却落到了 data/library/runs）。
    runs_dir: Path | None = None

    def __post_init__(self) -> None:
        for name in (
            "db_path",
            "parsed_dir",
            "report_dir",
            "library_dir",
            "checkpoint_db",
            "taxonomy_path",
        ):
            setattr(self, name, Path(getattr(self, name)))
        self.runs_dir = Path(self.runs_dir) if self.runs_dir else self.library_dir / "runs"

    # ---------------------------- 构造 ---------------------------- #

    @classmethod
    def from_env(
        cls,
        *,
        db: str | Path | None = None,
        papers_dir: str | Path | None = None,
        candidates_dir: str | Path | None = None,
        parsed_dir: str | Path | None = None,
        report_dir: str | Path | None = None,
        library_dir: str | Path | None = None,
        checkpoint_db: str | Path | None = None,
        taxonomy_path: str | Path | None = None,
    ) -> "WorkflowConfig":
        """按「显式参数 > 环境变量 > 默认值」构造。"""
        from app.discovery.config import DiscoveryConfig
        from app.download.config import DownloadConfig

        discovery = DiscoveryConfig.from_env()
        download = DownloadConfig.from_env()

        if candidates_dir is not None:
            discovery = replace(discovery, candidates_dir=Path(candidates_dir))

        if papers_dir is not None:
            download = replace(
                download,
                papers_dir=Path(papers_dir),
                temp_dir=Path(papers_dir) / ".tmp",
            )

        # 关键：让下载记录与论文登记落在同一个库；分析/分类也写到这个库。
        resolved_db = Path(db) if db else Path(download.database_path)
        if Path(download.database_path) != resolved_db:
            download = replace(download, db_path=resolved_db)

        return cls(
            discovery=discovery,
            download=download,
            db_path=resolved_db,
            parsed_dir=Path(parsed_dir) if parsed_dir else DEFAULT_PARSED_DIR,
            report_dir=Path(report_dir) if report_dir else DEFAULT_REPORT_DIR,
            library_dir=Path(library_dir) if library_dir else DEFAULT_LIBRARY_DIR,
            checkpoint_db=Path(checkpoint_db) if checkpoint_db else DEFAULT_CHECKPOINT_DB,
            taxonomy_path=Path(taxonomy_path) if taxonomy_path else DEFAULT_TAXONOMY,
        )

    # ---------------------------- 查询 ---------------------------- #

    @property
    def candidates_dir(self) -> Path:
        return Path(self.discovery.candidates_dir)

    @property
    def papers_dir(self) -> Path:
        return Path(self.download.papers_dir)

    def ensure_dirs(self) -> None:
        """创建本工作流自己会写的目录（不动既有数据目录结构）。"""
        for path in (
            self.parsed_dir,
            self.report_dir,
            self.library_dir,
            self.runs_dir,
            self.checkpoint_db.parent,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def describe(self) -> dict[str, object]:
        return {
            "database": str(self.db_path),
            "papers_dir": str(self.papers_dir),
            "candidates_dir": str(self.candidates_dir),
            "parsed_dir": str(self.parsed_dir),
            "report_dir": str(self.report_dir),
            "library_dir": str(self.library_dir),
            "runs_dir": str(self.runs_dir),
            "checkpoint_db": str(self.checkpoint_db),
            "taxonomy": str(self.taxonomy_path),
        }
