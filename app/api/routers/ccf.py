"""CCF 等级查询接口（目录版本、批量判定、单篇证据）。

只做查询与判定，不触发任何下载/入库动作。判定完全基于本地目录数据，
不调用大模型。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.dependencies import get_state, require_api_key
from app.api.errors import ApiError, ErrorCode
from app.api.services.api_service import PaperFlowApi
from app.discovery.ccf import describe_registry, evaluate_paper

router = APIRouter(prefix="/api/v1/ccf", tags=["ccf"], dependencies=[Depends(require_api_key)])


class CCFCheckItem(BaseModel):
    venue: str = Field(min_length=1, max_length=300, description="期刊/会议名称或缩写")
    year: int | None = Field(default=None, ge=1900, le=2100, description="发表年份（决定目录版本）")
    title: str | None = Field(default=None, max_length=500)


class CCFCheckRequest(BaseModel):
    items: list[CCFCheckItem] = Field(min_length=1, max_length=200)


@router.get("/catalog")
def ccf_catalog() -> dict:
    """目录版本清单（版本、适用年份、条目数、源文件哈希、官方发布页）。"""
    return {"success": True, "data": describe_registry(), "message": ""}


@router.post("/check")
def ccf_check(request: CCFCheckRequest) -> dict:
    """批量判定 venue 的 CCF 等级（返回每条的完整判定与证据）。"""
    results: list[dict[str, Any]] = []
    for item in request.items:
        payload = {
            "title": item.title or "",
            "year": item.year,
            "publication": item.venue,
        }
        results.append(evaluate_paper(payload))
    passed = sum(1 for row in results if row.get("status") == "CCF-A")
    return {
        "success": True,
        "data": {
            "results": results,
            "total": len(results),
            "ccf_a": passed,
            "not_ccf_a": len(results) - passed,
        },
        "message": "",
    }


@router.get("/paper/{paper_id}")
def paper_ccf(
    paper_id: str,
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """单篇论文的 CCF 判定 + 下载时留档的认证证据。"""
    paper = api.registry.get_paper(paper_id)
    if not paper:
        raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")
    verdict = evaluate_paper(
        {
            "title": paper.get("title") or "",
            "year": paper.get("year"),
            "publication": paper.get("publication") or paper.get("venue") or "",
        }
    )
    evidence = None
    try:
        evidence = api.download.manager.get_ccf_evidence(paper_id)
    except Exception:  # noqa: BLE001 - 证据缺失不影响判定
        evidence = None
    return {
        "success": True,
        "data": {"verdict": verdict, "evidence": evidence},
        "message": "",
    }
