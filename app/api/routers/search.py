"""POST /api/v1/search —— 论文检索（同步，预算 90s）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api.dependencies import get_state, require_api_key
from app.api.schemas import SearchRequest
from app.api.services.api_service import PaperFlowApi

router = APIRouter(prefix="/api/v1", tags=["search"], dependencies=[Depends(require_api_key)])


@router.post("/search")
def search(request: SearchRequest, api: PaperFlowApi = Depends(get_state)) -> dict:
    """检索学术论文（不下载）。

    返回候选列表（`paper_id` 为 `C-` 前缀的候选 ID，可直接用于 `POST /download`）、
    `search_id`（本轮检索快照 ID，下载时可作为范围限定）与各源统计/告警。
    部分源失败不报错，会体现在 `warnings` 中。
    """
    data = api.search(
        request.query,
        year_start=request.year_start,
        year_end=request.year_end,
        authors=request.authors,
        venue=request.venue,
        limit=request.limit,
        sources=request.sources or None,
    )
    return {"success": True, "data": data, "message": ""}
