"""Agent Runtime 测试：预算、trace、工具注册表、旧 API 兼容。

全部用临时 SQLite + Mock 工具，不访问生产库/网络。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
from unittest.mock import patch

from app.research.executor import ResearchExecutor
from app.research.service import ResearchService
from app.research.store import ResearchStore
from app.runtime import AgentRuntime, RuntimeBudget, TraceManager
from app.runtime.budget import BudgetExhausted
from app.runtime.guard import ExecutionGuard
from app.runtime.tool_registry import ToolRegistry


class _Tool:
    def __init__(self, name: str, handler: Any = None) -> None:
        self.name = name
        self.args_schema = None
        self.description = name
        self._handler = handler

    def invoke(self, params: dict[str, Any]) -> Any:
        if self._handler:
            return self._handler(params)
        return json.dumps({"papers": [{"paper_id": "P-1", "title": "T", "abstract": "a"}]})


def _runtime(tmp: Path, handler: Any = None) -> AgentRuntime:
    tools = {
        "search_papers_online": _Tool("search_papers_online", handler),
        "list_papers": _Tool("list_papers", handler),
    }
    service = ResearchService(ResearchStore(tmp / "r.sqlite"), ResearchExecutor(tools))
    return AgentRuntime(service)


class TestBudget:
    def test_iteration_budget(self) -> None:
        b = RuntimeBudget(max_agent_iterations=1)
        guard = ExecutionGuard(b)
        guard.before_iteration()
        with pytest.raises(BudgetExhausted, match="迭代次数"):
            guard.before_iteration()

    def test_model_call_budget(self) -> None:
        b = RuntimeBudget(max_model_calls=1)
        guard = ExecutionGuard(b)
        guard.before_model_call(); guard.after_model_call(tokens=10)
        with pytest.raises(BudgetExhausted, match="模型调用"):
            guard.before_model_call()

    def test_real_tokens_only(self) -> None:
        b = RuntimeBudget()
        b.on_model_call(tokens=None)
        b.on_model_call(tokens=5)
        assert b.tokens == 5  # 未知不估算

    def test_cancel_check(self) -> None:
        guard = ExecutionGuard(RuntimeBudget(), cancel_check=lambda: True)
        with pytest.raises(BudgetExhausted, match="取消"):
            guard.before_iteration()


class TestToolRegistry:
    def test_registers_existing_tools(self) -> None:
        r = ToolRegistry()
        assert len(r.names()) == 17
        assert "search_papers_online" in r.names()

    def test_side_effect_metadata(self) -> None:
        r = ToolRegistry()
        spec = r.get("download_selected_papers")
        assert spec is not None
        assert spec.side_effect is True
        assert spec.permission == "confirm"
        assert spec.idempotency_policy == "confirm_required"

    def test_read_tool_metadata(self) -> None:
        r = ToolRegistry()
        spec = r.get("list_papers")
        assert spec is not None
        assert spec.permission == "read"
        assert spec.side_effect is False


class TestRuntimeLoop:
    def test_full_loop_and_trace(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        out = runtime.start("查找多模态对齐综述")
        assert out["status"] == "completed"
        assert out["budget"]["tool_calls"] > 0
        assert out["result"]["facts_count"] > 0
        trace = runtime.trace(out["trace_id"])
        kinds = [e["kind"] for e in trace["events"]]
        assert "plan_created" in kinds and "step_started" in kinds and "run_finished" in kinds
        started = [e for e in trace["events"] if e["kind"] == "step_started"]
        assert started and started[0]["payload"]["tool"]
        assert started[0]["payload"]["step_id"]

    def test_budget_exhausted_returns_partial(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        out = runtime.start("查找论文", budget=RuntimeBudget(max_agent_iterations=1))
        assert out["status"] == "budget_exhausted"
        assert "迭代次数" in out["terminate_reason"]
        assert out["result"]["partial"] is True

    def test_tool_call_budget_enforced(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        out = runtime.start("查找论文", budget=RuntimeBudget(max_tool_calls=1))
        assert out["status"] == "budget_exhausted"
        assert "工具调用" in out["terminate_reason"]

    def test_cancelled_state(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        out = runtime.start("查找论文", cancel_check=lambda: True)
        assert out["status"] == "cancelled"
        assert "取消" in out["terminate_reason"]

    def test_trace_sanitizes_secrets(self, tmp_path: Path) -> None:
        store = ResearchStore(tmp_path / "r.sqlite")
        tm = TraceManager(store, "T-1", "RS-1", "RUN-1", "goal")
        tm.tool_call(tool="x", tool_call_id="TC-1", params={"api_key": "secret123"},
                     ok=True, summary="path D:\\secret\\file.txt", elapsed_s=0.1)
        events = store.list_trace_events("T-1")
        raw = json.dumps(events, ensure_ascii=False)
        assert "secret123" not in raw
        assert "<redacted>" in raw or "<path>" in raw

    def test_model_unavailable_falls_back(self, tmp_path: Path) -> None:
        """计划模型失败时回退规则模板，Runtime 不崩。"""
        runtime = _runtime(tmp_path)
        out = runtime.start("比较 Transformer 与 Mamba")
        assert out["status"] == "completed"
        assert out["result"]["facts_count"] >= 0


class TestCompatibility:
    def test_legacy_research_api_unchanged(self, tmp_path: Path) -> None:
        """旧 ResearchService 接口仍可用（Runtime 是门面不是替换）。"""
        service = _runtime(tmp_path).service
        session = service.create_session("查找论文")
        assert session["status"] == "planning"
        service.approve_plan(session["session_id"])
        result = service.run(session["session_id"])
        assert result["status"] == "completed"


class TestRuntimeAPI:
    def test_tools_endpoint(self, tmp_path: Path) -> None:
        from fastapi.testclient import TestClient

        from app.api.main import create_app
        from app.api.routers import runtime as runtime_router

        with patch.object(runtime_router, "_SERVICE", _runtime(tmp_path)):
            with TestClient(create_app()) as client:
                response = client.get("/api/v1/runtime/tools")
                assert response.status_code == 200
                data = response.json()["data"]
                assert len(data) == 17
                assert all("input_schema" in item for item in data)

    def test_run_endpoint_and_trace(self, tmp_path: Path) -> None:
        from fastapi.testclient import TestClient

        from app.api.main import create_app
        from app.api.routers import runtime as runtime_router

        with patch.object(runtime_router, "_SERVICE", _runtime(tmp_path)):
            with TestClient(create_app()) as client:
                result = client.post("/api/v1/runtime/runs", json={"goal": "查找多模态对齐"}).json()["data"]
                assert result["status"] == "completed"
                trace = client.get(f"/api/v1/runtime/traces/{result['trace_id']}").json()["data"]
                assert len(trace["events"]) > 0
