"""POST /api/v1/qa —— 基于证据的 RAG 问答（同步）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api.dependencies import get_state, require_api_key
from app.api.schemas import QaRequest
from app.api.services.api_service import PaperFlowApi

router = APIRouter(prefix="/api/v1", tags=["qa"], dependencies=[Depends(require_api_key)])


@router.post("/qa")
def question_answering(request: QaRequest, api: PaperFlowApi = Depends(get_state)) -> dict:
    """基于文献库证据回答问题。

    - `paper_id` 可选：限定在某篇论文范围内检索证据；
    - 返回 `answer`（事实句拼接）、`citations`（每条事实的原文引用与页码）、
      `evidence`（实际检索到的分块）；
    - 证据不足时 `answerable=false`，`reason` 说明原因（这是业务结果，不是错误）；
    - 中文问题会先翻译成英文做第二路检索（约 +0.5–3s）。
    """
    data = api.qa(request.question, request.paper_id, request.top_k, request.model_config_id)
    return {"success": True, "data": data, "message": ""}
