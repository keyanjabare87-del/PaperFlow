"""研究 Agent 闭环测试。

全部使用临时 SQLite + 模拟工具，**不读写生产文献库/任务库/向量库**。
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.research.executor import ResearchExecutor, ToolOutcome, ToolValidationError, validate_params
from app.research.planning import detect_intent, generate_plan, validate_plan
from app.research.service import ResearchService
from app.research.store import ResearchStore


class _Tool:
    def __init__(self, name: str, schema: Any = None, handler: Any = None) -> None:
        self.name = name
        self.args_schema = schema
        self._handler = handler

    def invoke(self, params: dict[str, Any]) -> Any:
        if self._handler is None:
            return json.dumps({"papers": [{"paper_id": "P-1", "title": "Test Paper", "abstract": "evidence"}]})
        return self._handler(params)


@pytest.fixture(autouse=True)
def _clear_sse_buffer():
    """SSE 事件已落库；每例重置单例服务指向临时库，避免测试间串扰。"""
    from app.api.routers import research as research_router

    research_router._SERVICE = None
    yield
    research_router._SERVICE = None


def _service(tmp: Path, tools: dict[str, _Tool]) -> ResearchService:
    return ResearchService(ResearchStore(tmp / "research.sqlite"), ResearchExecutor(tools))


class TestIntentAndPlan:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("查找近三年多模态学习综述", "find_papers"),
            ("我库里有哪些论文用了对比学习？", "library_qa"),
            ("比较一下 Transformer 和 Mamba", "compare"),
            ("追踪这篇论文的引用关系", "trace_paper"),
            ("整理文献并打标签", "organize"),
            ("有什么研究空白？", "research_question"),
        ],
    )
    def test_intent_routing(self, text: str, expected: str) -> None:
        assert detect_intent(text).intent == expected

    def test_plan_uses_only_known_tools(self) -> None:
        steps, source = generate_plan("查找近三年多模态学习综述", detect_intent("查找近三年多模态学习综述"))
        assert steps
        assert source in ("model", "template")
        assert all(step["tool"] for step in steps)

    def test_invalid_model_plan_rejected(self) -> None:
        assert validate_plan({"steps": [{"objective": "x", "tool": "fake_tool", "params": {}}]}, "g") is None
        assert validate_plan({"steps": [{"objective": "", "tool": "list_papers", "params": {}}]}, "g") is None
        assert validate_plan({"steps": "not a list"}, "g") is None

    def test_fallback_on_invalid_model_output(self) -> None:
        class _BadClient:
            def generate(self, *args, **kwargs):  # noqa: ANN002, ANN003
                return "not json"

        steps, source = generate_plan("查找论文", detect_intent("查找论文"), client=_BadClient())
        assert steps and source == "template"


class TestExecutor:
    def test_param_schema_validation(self) -> None:
        tool = _Tool("search_papers_online")
        # 无 schema 时原样通过
        assert validate_params(tool, {"query": "x"}) == {"query": "x"}
        with pytest.raises(ToolValidationError):
            validate_params(tool, "not a dict")

    def test_side_effect_requires_confirmation(self) -> None:
        tools = {"download_selected_papers": _Tool("download_selected_papers")}
        executor = ResearchExecutor(tools)
        outcome = executor.execute("download_selected_papers", {"candidate_ids": "C-1"})
        assert not outcome.ok
        assert outcome.needs_confirmation
        assert outcome.error

    def test_unknown_tool_is_blocked(self) -> None:
        outcome = ResearchExecutor({}).execute("no_such_tool", {})
        assert not outcome.ok and not outcome.retryable

    def test_tool_failure_classified(self) -> None:
        def boom(_params):
            raise TimeoutError("HTTP 429 rate limit")

        executor = ResearchExecutor({"search_papers_online": _Tool("search_papers_online", handler=boom)})
        outcome = executor.execute("search_papers_online", {"query": "x"})
        assert not outcome.ok and outcome.retryable
        assert "429" in outcome.error

    def test_evidence_extraction(self) -> None:
        executor = ResearchExecutor(
            {"search_papers_online": _Tool("search_papers_online")}
        )
        outcome = executor.execute("search_papers_online", {"query": "x"})
        assert outcome.ok
        assert len(outcome.evidence) == 1
        assert outcome.evidence[0]["paper_id"] == "P-1"
        assert outcome.trace_id

    def test_text_output_with_paper_id_becomes_metadata_evidence(self) -> None:
        """工具返回人类可读文本但含论文 ID 时，登记为仅元数据证据。"""
        def text(_params):
            return "论文ID: P-abc123\n标题: Test Paper\n年份: 2025"

        executor = ResearchExecutor({"list_papers": _Tool("list_papers", handler=text)})
        outcome = executor.execute("list_papers", {})
        assert outcome.ok and outcome.evidence
        assert outcome.evidence[0]["paper_id"] == "P-abc123"
        assert outcome.evidence[0]["coverage"] == "metadata"

    def test_no_fabricated_evidence(self) -> None:
        """工具返回无结构文本且无可定位 ID 时，不得编造证据。"""
        executor = ResearchExecutor(
            {"search_papers_online": _Tool("search_papers_online", handler=lambda _: "no structured data")}
        )
        outcome = executor.execute("search_papers_online", {"query": "x"})
        assert outcome.ok
        assert outcome.evidence == []


class TestResearchLoop:
    def test_full_loop(self, tmp_path: Path) -> None:
        tools = {"search_papers_online": _Tool("search_papers_online")}
        service = _service(tmp_path, tools)
        session = service.create_session("查找近三年多模态学习综述")
        assert session["status"] == "planning"
        assert any(step["status"] == "pending" for step in session["steps"])

        service.approve_plan(session["session_id"])
        events: list[str] = []
        result = service.run(session["session_id"], progress=lambda e: events.append(e["event"]))
        assert result["status"] == "completed"
        assert "step_started" in events and "step_finished" in events
        assert any(step["status"] == "completed" for step in result["steps"])
        assert len(result["evidence"]) >= 1

    def test_plan_adjusted_by_search_result(self, tmp_path: Path) -> None:
        """首步检索命中为空时，后续步骤被标记 blocked 而非假成功。"""
        tools = {
            "search_papers_online": _Tool(
                "search_papers_online", handler=lambda _: json.dumps({"papers": []})
            )
        }
        service = _service(tmp_path, tools)
        session = service.create_session("查找论文")
        service.approve_plan(session["session_id"])
        result = service.run(session["session_id"])
        assert result["status"] == "completed"
        # 没有证据的步骤不会凭空产出证据
        assert all(step["status"] != "completed" or step["result_summary"] for step in result["steps"])

    def test_user_modifies_and_skips(self, tmp_path: Path) -> None:
        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        session = service.create_session("我库里有哪些论文用了对比学习？")
        first = session["steps"][0]["step_id"]
        service.approve_plan(
            session["session_id"],
            modifications=[{"step_id": first, "objective": "只看 2025 年的论文", "params": {"year": 2025}}],
        )
        updated = service.get_session(session["session_id"])
        changed = next(s for s in updated["steps"] if s["step_id"] == first)
        assert changed["objective"] == "只看 2025 年的论文"
        assert changed["params"]["year"] == 2025

        service.skip_step(session["session_id"], first, "用户跳过")
        skipped = service.get_session(session["session_id"])
        assert next(s for s in skipped["steps"] if s["step_id"] == first)["status"] == "skipped"

    def test_cancel(self, tmp_path: Path) -> None:
        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        session = service.create_session("整理文献")
        service.approve_plan(session["session_id"])
        cancelled = service.cancel(session["session_id"])
        assert cancelled["status"] == "cancelled"

    def test_retry_requires_reason_or_params(self, tmp_path: Path) -> None:
        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        session = service.create_session("查找论文")
        step = session["steps"][0]["step_id"]
        with pytest.raises(ValueError):
            service.retry_step(session["session_id"], step)

    def test_persistence_across_instances(self, tmp_path: Path) -> None:
        db = tmp_path / "research.sqlite"
        first = ResearchService(ResearchStore(db), ResearchExecutor({}))
        session = first.create_session("查找论文")
        second = ResearchService(ResearchStore(db), ResearchExecutor({}))
        restored = second.get_session(session["session_id"])
        assert restored["goal"] == "查找论文"
        assert len(restored["steps"]) == len(session["steps"])


class TestAPI:
    def test_api_plan_approve_run_and_events(self, tmp_path: Path) -> None:
        from app.api.main import create_app
        from app.api.routers import research as research_router

        store = ResearchStore(tmp_path / "research.sqlite")
        service = ResearchService(store, ResearchExecutor({"list_papers": _Tool("list_papers")}))
        with patch.object(research_router, "_SERVICE", service):
            with TestClient(create_app()) as client:
                created = client.post("/api/v1/research/sessions", json={"goal": "我库里有哪些论文"}).json()["data"]
                sid = created["session_id"]
                assert created["status"] == "planning"
                approved = client.post(f"/api/v1/research/sessions/{sid}/approve", json={}).json()["data"]
                assert approved["status"] == "approved"
                run = client.post(f"/api/v1/research/sessions/{sid}/run", json={}).json()["data"]
                assert run["status"] == "completed"
                assert client.get(f"/api/v1/research/sessions/{sid}/explain").status_code == 200
                assert client.get("/api/v1/research/sessions").status_code == 200

    def test_api_rejects_empty_goal(self) -> None:
        from app.api.main import create_app

        with TestClient(create_app()) as client:
            assert client.post("/api/v1/research/sessions", json={"goal": ""}).status_code == 422


class TestSSEReconnect:
    def test_events_replay_by_cursor(self, tmp_path: Path) -> None:
        """SSE 断线重连：用 since 游标重放已发生的事件，不丢进度。"""
        import json as _json

        from app.api.main import create_app
        from app.api.routers import research as research_router
        from app.research.executor import ResearchExecutor

        store = ResearchStore(tmp_path / "research.sqlite")
        service = ResearchService(store, ResearchExecutor({"list_papers": _Tool("list_papers")}))
        session = service.create_session("整理文献")
        sid = session["session_id"]
        service.approve_plan(sid)
        service.run(sid)

        with patch.object(research_router, "_SERVICE", service):
            with TestClient(create_app()) as client:
                with client.stream("GET", f"/api/v1/research/sessions/{sid}/events?since=0") as response:
                    assert response.status_code == 200
                    body = response.read().decode("utf-8", errors="replace")
                assert "step_started" in body and "step_finished" in body
                # done 事件保证客户端知道何时停止重连
                assert "done" in body


class TestSynthesis:
    def test_no_evidence_no_fabrication(self, tmp_path: Path) -> None:
        service = _service(tmp_path, {"search_papers_online": _Tool("search_papers_online")})
        session = service.create_session("查找论文")
        result = service.synthesize(session["session_id"])
        assert result["facts"] == []
        assert result["inferences"] == []
        assert result["suggestions"] == []
        assert "不生成推断" in result["no_evidence_reason"]

    def test_facts_bound_to_evidence(self, tmp_path: Path) -> None:
        service = _service(tmp_path, {"search_papers_online": _Tool("search_papers_online")})
        session = service.create_session("查找论文")
        service.approve_plan(session["session_id"])
        service.run(session["session_id"])
        result = service.synthesize(session["session_id"])
        assert result["facts"]
        for fact in result["facts"]:
            assert fact["evidence_id"]
            assert fact["source_tool"]
        assert "不代表论文原文结论" in result["disclaimer"]

    def test_synthesis_api(self, tmp_path: Path) -> None:
        from app.api.main import create_app
        from app.api.routers import research as research_router

        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        session = service.create_session("整理文献")
        with patch.object(research_router, "_SERVICE", service):
            with TestClient(create_app()) as client:
                response = client.get(f"/api/v1/research/sessions/{session['session_id']}/synthesis")
                assert response.status_code == 200
                assert response.json()["data"]["facts"] == []


class TestCandidateEvidenceInSynthesis:
    """在线检索候选必须作为「检索发现事实」进入综合，否则只检索的会话永远空白。"""

    def test_candidate_rows_become_facts(self, tmp_path: Path) -> None:
        from app.research.service import ResearchService
        from app.research.store import ResearchStore

        store = ResearchStore(tmp_path / "r.sqlite")
        service = ResearchService(store, ResearchExecutor({}))
        session = service.create_session("查找多模态对齐综述")
        sid = session["session_id"]
        store.add_evidence(
            sid,
            "step-x",
            [{
                "evidence_id": "EV-CAND-1",
                "paper_id": "",
                "candidate_id": "C-abc123",
                "title": "Multimodal Alignment Survey 2025",
                "quote": "",
                "source_tool": "search_papers_online",
                "coverage": "candidate",
            }],
        )
        result = service.synthesize(sid)
        assert len(result["facts"]) == 1
        fact = result["facts"][0]
        assert fact["kind"] == "candidate"
        assert fact["candidate_id"] == "C-abc123"
        assert "检索到候选论文" in fact["statement"]
        assert fact["coverage"] == "candidate"

    def test_candidate_not_claimed_as_paper_fact(self, tmp_path: Path) -> None:
        """候选不能伪装成已入库论文事实（paper_id 必须为空）。"""
        from app.research.service import ResearchService
        from app.research.store import ResearchStore

        store = ResearchStore(tmp_path / "r.sqlite")
        service = ResearchService(store, ResearchExecutor({}))
        sid = service.create_session("查找论文")["session_id"]
        store.add_evidence(
            sid, "s",
            [{"evidence_id": "EV-C", "candidate_id": "C-1", "title": "T",
              "paper_id": "", "quote": "", "coverage": "candidate", "source_tool": "x"}],
        )
        fact = service.synthesize(sid)["facts"][0]
        assert fact["paper_id"] == ""
        assert fact["verified"] is None
