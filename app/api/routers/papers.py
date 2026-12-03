"""文献库接口：列表 / 详情 / 下载任务 / pipeline 任务。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query

from app.api.dependencies import get_state, require_api_key
from app.api.errors import ApiError, ErrorCode
from app.api.schemas import DownloadRequest, PipelineRequest
from app.api.services.api_service import PaperFlowApi

router = APIRouter(prefix="/api/v1", tags=["papers"], dependencies=[Depends(require_api_key)])


@router.get("/papers")
def list_papers(
    keyword: str = Query(default="", max_length=200, description="标题/摘要/关键词模糊匹配"),
    category: str = Query(default="", max_length=100, description="领域分类（模糊匹配）"),
    year: int | None = Query(default=None, ge=1900, le=2100),
    author: str = Query(default="", max_length=200, description="作者模糊匹配"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """分页列出文献库论文（数据来自 PaperRegistry，权威来源）。"""
    data = api.list_papers(
        keyword=keyword, category=category, year=year, author=author,
        page=page, page_size=page_size,
    )
    return {"success": True, "data": data, "message": ""}


@router.get("/papers/{paper_id}")
def paper_detail(paper_id: str, api: PaperFlowApi = Depends(get_state)) -> dict:
    """论文详情：元数据 + 分析状态 + 分类/标签 + 下载记录 + 文件/向量状态。"""
    data = api.paper_detail(paper_id)
    return {"success": True, "data": data, "message": ""}


@router.post("/download")
def download_papers(
    request: DownloadRequest,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """提交批量下载任务（异步）。

    `paper_ids` 必须是 `POST /search` 返回的候选 ID（`C-` 前缀）；
    传入 `search_id` 可把查找范围限定在该轮检索内（推荐）。
    已下载过/内容重复的候选会被下载状态机自动跳过。
    """
    # 安全（Phase 8）：批量（>1 篇）下载必须显式确认，防止误触/循环调用
    if len(request.paper_ids) > 1 and not request.confirm:
        raise ApiError(
            ErrorCode.CONFIRM_REQUIRED,
            "批量下载需要显式确认：请将 confirm 设为 true（单篇无需确认）",
            details={"paper_ids": request.paper_ids, "hint": "confirm=true"},
        )
    task = api.submit_download(request.paper_ids, request.search_id, idempotency_key=idempotency_key)
    return {
        "success": True,
        "data": {"task_id": task["task_id"], "status": task["status"], "kind": task["kind"]},
        "message": f"已提交下载任务（{len(request.paper_ids)} 篇），用 GET /tasks/{{task_id}} 查询进度",
    }


@router.post("/pipeline")
def run_pipeline(
    request: PipelineRequest,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """提交自动化处理流水线（异步）：检索 → 下载 → 解析分析 → 分类 → 入库。

    三段开关映射到既有 LangGraph 工作流的三种模式：

    - `auto_download=false`                    → 只检索（search）
    - `auto_download=true, auto_analyze=false` → 检索+下载（download）
    - 全部 true                                → 全流程（full）

    注意：`auto_analyze=true, auto_classify=false` 不受现有工作流支持（分析后必然分类），
    提交会返回 422。任务使用 LangGraph checkpoint，失败/中断后可 `POST /tasks/{id}/resume`。
    """
    task = api.submit_pipeline(
        request.query,
        year_start=request.year_start,
        year_end=request.year_end,
        limit=request.limit,
        auto_download=request.auto_download,
        auto_analyze=request.auto_analyze,
        auto_classify=request.auto_classify,
        sources=request.sources or None,
        idempotency_key=idempotency_key,
    )
    return {
        "success": True,
        "data": {"task_id": task["task_id"], "status": task["status"], "kind": task["kind"],
                 "duplicate": bool(task.get("duplicate"))},
        "message": ("重复请求已合并到既有任务" if task.get("duplicate")
                    else "流水线已提交，用 GET /tasks/{task_id} 查询进度"),
    }


@router.post("/papers/{paper_id}/reparse")
def reparse_paper(
    paper_id: str,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """重新解析论文（PDF → 页文本 → 结构化抽取，异步任务）。"""
    task = api.submit_reparse(paper_id, idempotency_key=idempotency_key)
    return {
        "success": True,
        "data": {"task_id": task["task_id"], "status": task["status"], "kind": task["kind"],
                 "duplicate": bool(task.get("duplicate"))},
        "message": ("重复请求已合并到既有任务" if task.get("duplicate")
                    else f"重解析任务已提交：{paper_id}"),
    }


@router.post("/papers/{paper_id}/reclassify")
def reclassify_paper(
    paper_id: str,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """重新分类论文（强制重跑自动分类与标签生成，异步任务）。"""
    task = api.submit_reclassify(paper_id, idempotency_key=idempotency_key)
    return {
        "success": True,
        "data": {"task_id": task["task_id"], "status": task["status"], "kind": task["kind"],
                 "duplicate": bool(task.get("duplicate"))},
        "message": ("重复请求已合并到既有任务" if task.get("duplicate")
                    else f"重分类任务已提交：{paper_id}"),
    }


@router.post("/papers/{paper_id}/reindex")
def reindex_paper(
    paper_id: str,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """重建论文向量索引（先删除该论文的旧分块，再按当前 embedding 重新写入）。

    用于：切换 embedding 模型、修复"Registry 有但 Chroma 缺"、清理重复分块。
    默认只针对单篇论文，不影响其他论文。
    """
    task = api.submit_reindex(paper_id, idempotency_key=idempotency_key)
    return {
        "success": True,
        "data": {"task_id": task["task_id"], "status": task["status"], "kind": task["kind"],
                 "duplicate": bool(task.get("duplicate"))},
        "message": ("重复请求已合并到既有任务" if task.get("duplicate")
                    else f"重建索引任务已提交：{paper_id}"),
    }
