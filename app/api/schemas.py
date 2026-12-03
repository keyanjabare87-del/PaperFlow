"""请求/响应模型（Pydantic v2）。

响应统一走 ``errors.ok()`` 信封；这里的 Response 模型只描述 ``data`` 的形状，
供 /docs 展示与 Dify 侧理解，不做强制序列化（业务字段直接透传 Service 结果）。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

SOURCES = ("arxiv", "openalex", "crossref", "semantic_scholar")


# ----------------------------- 搜索 ----------------------------- #


class SearchRequest(BaseModel):
    """POST /api/v1/search"""

    query: str = Field(min_length=1, max_length=500, description="自然语言检索主题")
    year_start: int | None = Field(default=None, ge=1900, le=2100)
    year_end: int | None = Field(default=None, ge=1900, le=2100)
    authors: list[str] = Field(default_factory=list, max_length=10)
    venue: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=8, ge=1, le=50)
    sources: list[Literal["arxiv", "openalex", "crossref", "semantic_scholar"]] = Field(
        default_factory=list, max_length=4
    )

    @field_validator("query")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("query 不能为空")
        return text

    @field_validator("year_end")
    @classmethod
    def _check_year_order(cls, value: int | None, info: Any) -> int | None:
        start = info.data.get("year_start")
        if value is not None and start is not None and value < start:
            raise ValueError("year_end 不能早于 year_start")
        return value


class SearchData(BaseModel):
    results: list[dict[str, Any]]
    total: int
    search_id: str
    stats: dict[str, Any] = Field(default_factory=dict)
    warnings: list[dict[str, Any]] = Field(default_factory=list)


# ----------------------------- 下载 ----------------------------- #


class DownloadRequest(BaseModel):
    """POST /api/v1/download —— paper_ids 为 /search 返回的候选 ID（C- 前缀）。"""

    paper_ids: list[str] = Field(min_length=1, max_length=20)
    search_id: str | None = Field(default=None, max_length=120)
    #: 批量（>1 篇）下载必须显式确认，防止误触/循环调用造成批量下载
    confirm: bool = Field(default=False, description="批量下载确认（>1 篇时必填 true）")


class TaskAccepted(BaseModel):
    task_id: str
    status: str
    kind: str


# ----------------------------- 流水线 ----------------------------- #


class PipelineRequest(BaseModel):
    """POST /api/v1/pipeline"""

    query: str = Field(min_length=1, max_length=500)
    year_start: int | None = Field(default=None, ge=1900, le=2100)
    year_end: int | None = Field(default=None, ge=1900, le=2100)
    limit: int = Field(default=3, ge=1, le=20)
    auto_download: bool = True
    auto_analyze: bool = True
    auto_classify: bool = True
    sources: list[Literal["arxiv", "openalex", "crossref", "semantic_scholar"]] = Field(
        default_factory=list, max_length=4
    )


class CompareRequest(BaseModel):
    """POST /api/v1/compare —— 多论文比较（异步任务，2–10 篇）。"""

    paper_ids: list[str] = Field(min_length=2, max_length=10)
    use_llm: bool = Field(default=True, description="是否用本地模型归纳差异（false 则仅结构化对照）")
    model_config_id: str | None = Field(
        default=None,
        max_length=64,
        description="本次比较使用的模型配置 ID（可选；不传则用任务绑定/全局默认）",
    )


# ----------------------------- 问答 ----------------------------- #


class QaRequest(BaseModel):
    """POST /api/v1/qa"""

    question: str = Field(min_length=1, max_length=1000)
    paper_id: str | None = Field(default=None, max_length=64)
    top_k: int = Field(default=6, ge=1, le=20)
    model_config_id: str | None = Field(
        default=None,
        max_length=64,
        description="本次问答使用的模型配置 ID（可选；不传则用任务绑定/全局默认）",
    )

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("question 不能为空")
        return text


# ----------------------------- 文献库 ----------------------------- #


class PaperListRequest(BaseModel):
    """GET /api/v1/papers 的查询参数（FastAPI Query 直接绑定，模型用于文档）"""

    keyword: str = ""
    category: str = ""
    year: int | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


# ----------------------------- 任务 ----------------------------- #


class TaskData(BaseModel):
    task_id: str
    kind: str
    status: Literal["pending", "running", "completed", "failed", "cancelled"]
    current_stage: str = ""
    message: str = ""
    progress: list[str] = Field(default_factory=list)
    result: dict[str, Any] | None = None
    errors: list[Any] = Field(default_factory=list)
    resumable: bool = False
    thread_id: str | None = None
    created_at: str = ""
    updated_at: str = ""
