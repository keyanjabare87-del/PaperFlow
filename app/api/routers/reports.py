"""报告接口：中文总结 / 技术报告的版本化生成与管理。

生成走 TaskManager（异步），返回 ``task_id``；查询/编辑/恢复/对比为同步。
所有写入均为**追加式版本**，不会覆盖历史报告。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field

from app.api.dependencies import get_state, require_api_key
from app.api.errors import ApiError, ErrorCode
from app.api.services.api_service import PaperFlowApi
from app.reports.schemas import (
    ANALYSIS_DEPTHS,
    REPORT_CHINESE_SUMMARY,
    REPORT_TYPES,
)

router = APIRouter(
    prefix="/api/v1", tags=["reports"], dependencies=[Depends(require_api_key)]
)


class ReportGenerateRequest(BaseModel):
    report_type: str = Field(default=REPORT_CHINESE_SUMMARY, description="报告类型")
    user_instruction: str = Field(default="", max_length=2000, description="用户定制分析要求")
    focus_sections: list[str] = Field(default_factory=list, max_length=20, description="重点章节关键词")
    depth: str = Field(default="standard", description="quick / standard / deep")
    template_id: str = Field(default="", max_length=64, description="报告模板标识")
    force: bool = Field(default=False, description="重新生成（保留历史版本）")


class ReportPendingRequest(BaseModel):
    report_type: str = Field(default=REPORT_CHINESE_SUMMARY)
    limit: int | None = Field(default=None, ge=1, le=200)


class ReportEditRequest(BaseModel):
    content: dict[str, Any] = Field(description="用户修改后的完整报告内容")


@router.post("/papers/{paper_id}/reports")
def generate_report(
    paper_id: str,
    request: ReportGenerateRequest,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """提交报告生成任务（异步）。

    生成前按内容签名去重：论文与配置未变化时直接复用既有版本；
    ``force=true`` 强制生成新版本，历史版本保留。
    """
    if request.report_type not in REPORT_TYPES:
        raise ApiError(ErrorCode.INVALID_PARAM, f"未知报告类型：{request.report_type}")
    if request.depth not in ANALYSIS_DEPTHS:
        raise ApiError(ErrorCode.INVALID_PARAM, f"未知分析深度：{request.depth}")
    task = api.submit_report(
        paper_id,
        report_type=request.report_type,
        user_instruction=request.user_instruction,
        focus_sections=request.focus_sections,
        depth=request.depth,
        template_id=request.template_id,
        force=request.force,
        idempotency_key=idempotency_key,
    )
    return {
        "success": True,
        "data": {
            "task_id": task["task_id"],
            "status": task["status"],
            "kind": task["kind"],
            "duplicate": bool(task.get("duplicate")),
        },
        "message": "报告生成任务已提交",
    }


@router.get("/papers/{paper_id}/reports")
def list_reports(
    paper_id: str,
    report_type: str | None = None,
    limit: int = 50,
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """列出论文的报告版本（含失败记录，按版本倒序）。"""
    if report_type is not None and report_type not in REPORT_TYPES:
        raise ApiError(ErrorCode.INVALID_PARAM, f"未知报告类型：{report_type}")
    versions = api.reports.list_versions(
        paper_id, report_type, limit=max(1, min(int(limit), 100))
    )
    return {
        "success": True,
        "data": {
            "items": [item.model_dump(mode="json") for item in versions],
            "total": len(versions),
        },
        "message": "",
    }


@router.post("/reports/generate-pending")
def generate_pending_reports(
    request: ReportPendingRequest,
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """同步批量生成尚无报告的论文（用于补跑，建议小批量调用）。"""
    if request.report_type not in REPORT_TYPES:
        raise ApiError(ErrorCode.INVALID_PARAM, f"未知报告类型：{request.report_type}")
    outcomes = api.reports.generate_pending(
        request.report_type, limit=request.limit
    )
    return {
        "success": True,
        "data": {
            "items": [item.model_dump(mode="json") for item in outcomes],
            "total": len(outcomes),
        },
        "message": "批量生成完成",
    }


@router.get("/reports/{report_id}")
def get_report(report_id: str, api: PaperFlowApi = Depends(get_state)) -> dict:
    """读取单个报告版本（含内容与证据定位）。"""
    version = api.reports.get(report_id)
    if version is None:
        raise ApiError(ErrorCode.NOT_FOUND, f"报告版本不存在：{report_id}")
    return {"success": True, "data": version.model_dump(mode="json"), "message": ""}


@router.put("/reports/{report_id}")
def edit_report(
    report_id: str,
    request: ReportEditRequest,
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """保存用户编辑为新版本（source=user_edit），模型原始版本保留。"""
    saved = api.reports.edit(report_id, content=request.content)
    if saved is None:
        raise ApiError(ErrorCode.NOT_FOUND, f"报告版本不存在或不可编辑：{report_id}")
    return {"success": True, "data": saved.model_dump(mode="json"), "message": "已保存为用户编辑版本"}


@router.post("/reports/{report_id}/restore")
def restore_report(
    report_id: str, api: PaperFlowApi = Depends(get_state)
) -> dict:
    """把历史版本恢复为当前版本（以新版本追加，不回滚覆盖）。"""
    saved = api.reports.restore(report_id)
    if saved is None:
        raise ApiError(ErrorCode.NOT_FOUND, f"报告版本不存在或无法恢复：{report_id}")
    return {"success": True, "data": saved.model_dump(mode="json"), "message": "已恢复为新版本"}


@router.get("/reports/{report_id}/diff")
def diff_reports(
    report_id: str,
    other_report_id: str,
    api: PaperFlowApi = Depends(get_state),
) -> dict:
    """比较两个版本的维度内容差异。"""
    result = api.reports.diff(report_id, other_report_id, store=api.reports.store)
    if result is None:
        raise ApiError(ErrorCode.INVALID_PARAM, "版本不存在或不属于同一论文的同类报告")
    return {"success": True, "data": result, "message": ""}
