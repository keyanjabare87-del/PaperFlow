"""分析相关接口：POST /papers/{paper_id}/analyze、POST /compare（异步任务）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header

from app.api.dependencies import get_state, require_api_key
from app.api.schemas import CompareRequest
from app.api.services.api_service import PaperFlowApi

router = APIRouter(prefix="/api/v1", tags=["analysis"], dependencies=[Depends(require_api_key)])


@router.post("/papers/{paper_id}/analyze")
def analyze_paper(
    paper_id: str,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """提交单篇论文的结构化分析任务（异步）。

    流程 = PDF 解析 → Qwen 结构化抽取（10 字段）→ 证据页码核验 → 落库。
    实测耗时 52–102s/篇；已有缓存结果时秒级返回（任务 result 带 `from_cache=true`）。
    """
    task = api.submit_analyze(paper_id, idempotency_key=idempotency_key)
    return {
        "success": True,
        "data": {"task_id": task["task_id"], "status": task["status"], "kind": task["kind"],
                 "duplicate": bool(task.get("duplicate"))},
        "message": ("重复请求已合并到既有任务" if task.get("duplicate")
                    else f"分析任务已提交：{paper_id}"),
    }


@router.post("/compare")
def compare_papers(
    request: CompareRequest,
    api: PaperFlowApi = Depends(get_state),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    """提交多论文比较任务（异步，2–10 篇）。

    复用既有 Comparer：先做结构化对照（研究问题/方法/数据集/指标/贡献/局限），
    再由本地模型归纳差异（`use_llm=false` 时只出对照表，秒级完成）。
    结果 `result.markdown` 为可直接展示的比较报告。
    """
    task = api.submit_compare(
        request.paper_ids,
        use_llm=request.use_llm,
        model_config_id=request.model_config_id,
        idempotency_key=idempotency_key,
    )
    return {
        "success": True,
        "data": {"task_id": task["task_id"], "status": task["status"], "kind": task["kind"],
                 "duplicate": bool(task.get("duplicate"))},
        "message": ("重复请求已合并到既有任务" if task.get("duplicate")
                    else "比较任务已提交，用 GET /tasks/{task_id} 查询"),
    }
