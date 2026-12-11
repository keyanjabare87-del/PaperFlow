"""本地文件夹导入接口：预览扫描 + 异步批量导入。

导入只读取用户目录里的原始文件（副本入库存档），**不会移动/重命名/删除**原件。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field

from app.api.dependencies import get_state, require_api_key
from app.api.services.api_service import PaperFlowApi

router = APIRouter(prefix="/api/v1/import", tags=["import"], dependencies=[Depends(require_api_key)])


class ImportScanRequest(BaseModel):
    folder: str = Field(min_length=1, max_length=1000, description="本地文件夹绝对路径")
    recursive: bool = Field(default=True, description="是否递归子文件夹")
    limit: int = Field(default=500, ge=1, le=2000, description="单次最多扫描的文件数")


class ImportStartRequest(BaseModel):
    folder: str = Field(min_length=1, max_length=1000, description="本地文件夹绝对路径")
    files: list[str] | None = Field(
        default=None,
        max_length=500,
        description="指定要导入的文件路径（留空则按扫描结果自动选取）",
    )
    recursive: bool = Field(default=True)
    analyze: bool = Field(default=True, description="是否调用本地模型生成结构化摘要")
    classify: bool = Field(default=True, description="是否自动分类打标")
    generate_reports: bool = Field(
        default=True, description="是否自动生成中文总结与技术报告（追加式版本）"
    )
    category: str = Field(default="", max_length=100, description="强制分类（留空则自动判定）")
    skip_existing: bool = Field(default=True, description="跳过库中已有（按文件 hash）")


@router.post("/scan")
def scan_import(request: ImportScanRequest, api: PaperFlowApi = Depends(get_state)) -> dict:
    """扫描文件夹并返回导入预览（只读，不写任何数据）。

    预览包含：找到多少文件、有效 PDF、重复（文件夹内/库中已有）、损坏、
    需要 OCR 的数量，以及每个文件的 hash、页数、元数据猜测与 CCF 判定线索。
    """
    data = api.scan_folder(request.folder, recursive=request.recursive, limit=request.limit)
    return {"success": True, "data": data, "message": ""}


@router.post("/start")
def start_import(
    request: ImportStartRequest,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """提交批量导入任务（异步）。

    任务类型为 ``import``，进度与结果在任务中心查看；结果里包含每篇论文的
    入库状态、摘要与分类结果、以及失败原因。
    """
    task = api.submit_import(
        request.folder,
        files=request.files,
        analyze=request.analyze,
        classify=request.classify,
        generate_reports=request.generate_reports,
        category=request.category,
        skip_existing=request.skip_existing,
        recursive=request.recursive,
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
        "message": "导入任务已提交，用 GET /api/v1/tasks/{task_id} 查询进度",
    }
