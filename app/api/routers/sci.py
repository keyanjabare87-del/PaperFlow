"""SCI 分区查询接口（JCR + 中科院；目录事实，不调用大模型）。

与 CCF 接口对称：目录概览 / 批量判定 / 单篇论文判定。
所有结果都带目录版本、源文件 SHA256、匹配方式与年份依据。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.api.dependencies import get_state, require_api_key
from app.api.errors import ApiError, ErrorCode
from app.api.services.api_service import PaperFlowApi
from app.discovery.ccf import evaluate_paper as evaluate_ccf
from app.discovery.sci import describe_registry, evaluate_paper as evaluate_sci

router = APIRouter(prefix="/api/v1/sci", tags=["sci"], dependencies=[Depends(require_api_key)])


class SCICheckItem(BaseModel):
    venue: str = Field(default="", max_length=300, description="期刊名或缩写")
    issn: str | None = Field(default=None, max_length=40, description="ISSN / EISSN（优先匹配）")
    year: int | None = Field(default=None, ge=1900, le=2100, description="发表年份")
    title: str | None = Field(default=None, max_length=500)


class SCICheckRequest(BaseModel):
    items: list[SCICheckItem] = Field(min_length=1, max_length=200)


@router.get("/catalog")
def sci_catalog() -> dict:
    """分区目录概览（JCR / 中科院两套：版本、年份、条目数、源文件哈希）。"""
    return {"success": True, "data": describe_registry(), "message": ""}


@router.post("/check")
def sci_check(request: SCICheckRequest) -> dict:
    """批量判定期刊的 JCR 与中科院分区。"""
    results: list[dict[str, Any]] = []
    for item in request.items:
        payload: dict[str, Any] = {
            "title": item.title or "",
            "year": item.year,
            "publication": item.venue,
        }
        if item.issn:
            payload["issn"] = item.issn
        results.append(evaluate_sci(payload))

    jcr_q1 = sum(1 for row in results if row["jcr"].get("quartile") == "Q1")
    cas_q1 = sum(1 for row in results if row["cas"].get("quartile") == 1)
    return {
        "success": True,
        "data": {
            "results": results,
            "total": len(results),
            "jcr_q1": jcr_q1,
            "cas_q1": cas_q1,
        },
        "message": "",
    }


@router.get("/paper/{paper_id}")
def paper_sci(
    paper_id: str,
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """单篇论文的 **CCF + SCI 双体系** 判定与证据。

    CCF 与 SCI 是不同维度：前者评会议/期刊，后者只评期刊。
    两条结论各自独立返回，不做合并打分。
    """
    paper = api.registry.get_paper(paper_id)
    if not paper:
        raise ApiError(ErrorCode.PAPER_NOT_FOUND, f"未找到论文：{paper_id}")

    payload = {
        "title": paper.get("title") or "",
        "year": paper.get("year"),
        "publication": paper.get("publication") or paper.get("venue") or "",
        "journal": paper.get("journal") or "",
        "issn": paper.get("issn") or "",
        "eissn": paper.get("eissn") or "",
    }
    return {
        "success": True,
        "data": {
            "paper_id": paper_id,
            "ccf": evaluate_ccf(payload),
            "sci": evaluate_sci(payload),
        },
        "message": "",
    }
