"""研究 Agent 增强能力测试。

全部使用临时 SQLite + 模拟工具；不读写生产文献库/任务库/向量库/生产 research.sqlite。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.research.command import interpret_command
from app.research.executor import ResearchExecutor, ToolOutcome, validate_params
from app.research.planning import detect_intent
from app.research.service import ResearchService
from app.research.store import ResearchStore
from app.research.strategy import ResearchStrategy, build_strategy, strategy_steps
from app.research.synthesis import build_comparison, detect_conflicts


class _SearchParams(BaseModel):
    query: str


class _Tool:
    def __init__(self, name: str, schema: Any = None, handler: Any = None) -> None:
        self.name = name
        self.args_schema = schema
        self._handler = handler

    def invoke(self, params: dict[str, Any]) -> Any:
        if self._handler is not None:
            return self._handler(params)
        return json.dumps({"papers": [{"paper_id": "P-abc123", "title": "Test", "abstract": "evidence"}]})


@pytest.fixture(autouse=True)
def _clear_sse_buffer():
    from app.api.routers import research as router

    router._SERVICE = None
    yield
    router._SERVICE = None


def _service(tmp: Path, tools: dict[str, _Tool]) -> ResearchService:
    return ResearchService(ResearchStore(tmp / "research.sqlite"), ResearchExecutor(tools))


def _search_tool(handler: Any) -> dict[str, _Tool]:
    return {"search_papers_online": _Tool("search_papers_online", _SearchParams, handler)}


class TestDecomposition:
    def test_broad_goal_is_decomposed(self) -> None:
        goal = "查找近三年多模态学习综述，并比较主流方法的实验设置"
        strategy, source = build_strategy(goal, detect_intent(goal).intent)
        assert source == "rules"
        assert len(strategy.subquestions) >= 2
        assert all(sub.query and sub.source for sub in strategy.subquestions)
        assert any(sub.year_from > 0 for sub in strategy.subquestions)
        steps = strategy_steps(strategy)
        assert len(steps) >= 2
        assert all(step["tool"] == "search_papers_online" for step in steps)
        assert any("subquestion_id" in step["params"] for step in steps)

    def test_synonyms_exclusions_and_source_rationale(self) -> None:
        goal = "查找近三年多模态学习与视觉语言对齐综述"
        strategy, _ = build_strategy(goal, "find_papers")
        sub = strategy.subquestions[0]
        assert sub.synonyms
        assert sub.exclusions
        assert "覆盖广" in sub.rationale or "更新快" in sub.rationale

    def test_trace_paper_states_citation_boundary(self) -> None:
        strategy, _ = build_strategy("追踪这篇论文的引用关系", "trace_paper")
        assert any("引用" in note for note in strategy.scope_notes)
        assert all("cite" not in sub.relation if hasattr(sub, "relation") else True
                   for sub in strategy.subquestions)

    def test_invalid_model_strategy_falls_back(self) -> None:
        class BadClient:
            def generate(self, *args, **kwargs):  # noqa: ANN002, ANN003
                return '{"subquestions":[{"question":"x","query":"arXiv:2401.12345","source":"fake"}]}'

        strategy, source = build_strategy("查找论文", "find_papers", client=BadClient())
        assert source == "rules" and strategy.subquestions

    def test_model_strategy_validated(self) -> None:
        class GoodClient:
            def generate(self, *args, **kwargs):  # noqa: ANN002, ANN003
                return json.dumps({
                    "subquestions": [{
                        "question": "方法对比", "concepts": ["Mamba"], "synonyms": ["状态空间模型"],
                        "exclusions": ["排除非同行评审"], "query": "Mamba state space",
                        "source": "arxiv", "rationale": "预印本较新", "year_from": 2024,
                    }]
                })

        strategy, source = build_strategy("比较方法", "compare", client=GoodClient())
        assert source == "model"
        assert strategy.subquestions[0].source == "arxiv"
        assert ResearchStrategy.from_dict(strategy.to_dict()) is not None


class TestAdaptiveExecution:
    def test_empty_result_inserts_broadened_step(self, tmp_path: Path) -> None:
        calls: list[dict[str, Any]] = []

        def empty(params: dict[str, Any]) -> str:
            calls.append(params)
            return "检索到 0 篇候选（search_id=S-1）："

        service = _service(tmp_path, _search_tool(empty))
        session = service.create_session("查找近三年多模态学习综述")
        sid = session["session_id"]
        service.approve_plan(sid)
        events: list[str] = []
        result = service.run(sid, progress=lambda e: events.append(e["event"]))

        assert "plan_adapted" in events
        assert len(calls) >= 2
        # 参数经工具 schema 校验后只保留声明字段，broadened/year_from 不会透传给工具
        assert calls[-1]["query"] != "近三年多模态学习 recent survey"
        adapted = [d for d in result["decisions"] if d["kind"] == "plan_adapted"]
        assert adapted
        assert adapted[0]["detail"]["params"]["year_from"] == 0
        assert adapted[0]["detail"]["reason"]

    def test_adaptation_is_bounded(self, tmp_path: Path) -> None:
        calls: list[dict[str, Any]] = []

        def empty(params: dict[str, Any]) -> str:
            calls.append(params)
            return "检索到 0 篇候选："

        service = _service(tmp_path, _search_tool(empty))
        session = service.create_session("查找论文")
        sid = session["session_id"]
        service.approve_plan(sid)
        service.run(sid)
        assert len(calls) <= 4  # 两个原始步骤 + 每会话最多两次调整

    def test_timeout_retry_does_not_touch_side_effects(self, tmp_path: Path) -> None:
        attempts: list[int] = []

        def flaky(params: dict[str, Any]) -> str:
            attempts.append(1)
            if len(attempts) == 1:
                raise TimeoutError("HTTP 429 rate limit")
            return "检索到 2 篇候选：\n- C-aaaa 文献一"

        tools = _search_tool(flaky)
        tools["download_selected_papers"] = _Tool("download_selected_papers")
        service = _service(tmp_path, tools)
        session = service.create_session("查找论文")
        sid = session["session_id"]
        service.approve_plan(sid)
        result = service.run(sid)
        assert len(attempts) >= 2  # 至少发生一次改词重试
        assert all(step["tool"] != "download_selected_papers" for step in result["steps"])

    def test_tool_param_validation(self) -> None:
        tool = _Tool("search_papers_online", _SearchParams)
        assert validate_params(tool, {"query": "x", "extra": 1}) == {"query": "x"}
        with pytest.raises(ValueError):
            validate_params(tool, {"limit": "abc"})


class TestEvidence:
    def test_high_cost_tool_requires_confirmation(self) -> None:
        outcome = ResearchExecutor(
            {"summarize_paper": _Tool("summarize_paper")}
        ).execute("summarize_paper", {"paper_id": "P-abc123"})
        assert not outcome.ok and outcome.needs_confirmation
        assert "耗时" in outcome.error

    def test_candidate_and_rag_evidence_extraction(self) -> None:
        def search(_params: dict[str, Any]) -> str:
            return "检索到 1 篇候选（search_id=S-1）：\n- C-abc123 [A] 2025 A Paper"

        def rag(_params: dict[str, Any]) -> str:
            return (
                "结论：方法有效\n引用：A Paper，第 4 页\n原文：we propose method X\n"
                "引用校验：通过\n"
            )

        tools = {
            "search_papers_online": _Tool("search_papers_online", handler=search),
            "rag_paper_qa": _Tool("rag_paper_qa", handler=rag),
        }
        executor = ResearchExecutor(tools)
        search_outcome = executor.execute("search_papers_online", {"query": "x"})
        assert search_outcome.metrics["hit_count"] == 1
        assert search_outcome.evidence[0]["coverage"] == "candidate"
        assert search_outcome.evidence[0]["candidate_id"] == "C-abc123"

        rag_outcome = executor.execute("rag_paper_qa", {"question": "x"})
        assert rag_outcome.evidence[0]["coverage"] == "full_text"
        assert rag_outcome.evidence[0]["page"] == 4
        assert rag_outcome.evidence[0]["verified"] is True

    def test_summarize_dimensions(self) -> None:
        text = (
            "结构化摘要：\n- methodology: 提出方法 X\n    · 使用模块 A\n    页码：[3, 4]\n"
            "- limitations: 仅在一个数据集验证\n    页码：[8]\n"
            "（证据核验：通过 2/2，填充字段 2）"
        )
        outcome = ResearchExecutor(
            {"summarize_paper": _Tool("summarize_paper", handler=lambda _: text)}
        ).execute("summarize_paper", {"paper_id": "P-abc123"}, confirmed=True)
        dims = {item["dimension"] for item in outcome.evidence}
        assert {"methodology", "limitations"} <= dims
        assert all(item["paper_id"] == "P-abc123" for item in outcome.evidence)

    def test_no_fabricated_evidence_from_unstructured_text(self) -> None:
        outcome = ResearchExecutor(
            {"search_papers_online": _Tool("search_papers_online", handler=lambda _: "服务暂时不可用")}
        ).execute("search_papers_online", {"query": "x"})
        assert outcome.ok and outcome.evidence == [] and outcome.metrics["hit_count"] == 0

    def test_relation_edges_only_from_explicit_source(self) -> None:
        def with_edges(_params: dict[str, Any]) -> str:
            return json.dumps({
                "relations": [
                    {"from_paper": "P-abc123", "to_paper": "P-def456", "relation": "cites"}
                ]
            })

        executor = ResearchExecutor({"search_papers_online": _Tool("search_papers_online", handler=with_edges)})
        explicit = executor.execute("search_papers_online", {"query": "x"})
        assert explicit.metrics and explicit.relations[0]["relation"] == "cites"

        plain = ResearchExecutor(
            {"search_papers_online": _Tool("search_papers_online", handler=lambda _: "检索到 0 篇候选：")}
        ).execute("search_papers_online", {"query": "x", "paper_id": "P-abc123"})
        assert plain.relations == []


class TestSynthesis:
    def test_metadata_only_evidence(self, tmp_path: Path) -> None:
        def search(_params: dict[str, Any]) -> str:
            return json.dumps({"papers": [{"paper_id": "P-x", "title": "Paper X", "abstract": "摘要片段"}]})

        service = _service(tmp_path, _search_tool(search))
        session = service.create_session("查找论文")
        service.approve_plan(session["session_id"])
        service.run(session["session_id"])
        result = service.synthesize(session["session_id"])
        assert result["facts"]
        assert all(fact["coverage"] == "metadata" for fact in result["facts"])
        assert any("仅基于摘要" in item["statement"] for item in result["inferences"])

    def test_gap_has_reasoning_and_counter_papers(self, tmp_path: Path) -> None:
        def rag(_params: dict[str, Any]) -> str:
            return (
                "结论：局限明确\n引用：Paper A，第 7 页\n原文：This work has limitations in generalization\n"
                "结论：相反结论\n引用：Paper B，第 3 页\n原文：The method generalizes well\n"
                "引用校验：未完全通过"
            )

        tools = {"rag_paper_qa": _Tool("rag_paper_qa", handler=rag)}
        service = _service(tmp_path, tools)
        session = service.create_session("我库里有什么研究空白")
        service.approve_plan(session["session_id"])
        service.run(session["session_id"])
        result = service.synthesize(session["session_id"])
        assert result["suggestions"]
        gap = result["suggestions"][0]
        assert gap["reasoning_chain"] and gap["uncertainty"] in ("low", "medium", "high")
        assert gap["supporting_evidence"][0].startswith("EV-")
        assert result["comparison"]["rows"] or result["conflicts"]

    def test_conflict_and_comparison_helpers(self) -> None:
        facts = [
            {"evidence_id": "EV-1", "paper_id": "P-1", "statement": "方法有效", "coverage": "full_text",
             "title": "", "source_tool": "summarize_paper", "page": 3},
            {"evidence_id": "EV-2", "paper_id": "P-2", "statement": "方法无效", "coverage": "metadata",
             "title": "", "source_tool": "search_papers_online", "page": None},
        ]
        conflicts = detect_conflicts(facts)
        assert any(item["kind"] == "conflict" for item in conflicts)
        table = build_comparison([
            {"evidence_id": "EV-1", "paper_id": "P-1", "title": "", "quote": "方法有效",
             "coverage": "full_text", "dimension": "methodology", "page": 3, "verified": True}
        ])
        assert table["rows"][0]["dimension"] == "methodology"
        assert table["rows"][0]["cells"][0]["evidence_id"] == "EV-1"


class TestControlAndMemory:
    def test_pause_resume_and_side_effect_guard(self, tmp_path: Path) -> None:
        tools = {
            "list_papers": _Tool("list_papers"),
            "download_selected_papers": _Tool("download_selected_papers"),
        }
        service = _service(tmp_path, tools)
        session = service.create_session("我库里有哪些论文")
        sid = session["session_id"]
        service.approve_plan(sid)
        paused = service.pause(sid)
        assert paused["status"] == "paused"
        resumed = service.resume_session(sid)
        assert resumed["status"] == "approved"

        # 模拟恢复时发现半完成的副作用步骤
        side = _Tool("download_selected_papers")
        service.store.add_steps("RP-test", sid, [{
            "step_id": "R-side", "objective": "下载", "rationale": "", "tool": "download_selected_papers",
            "params": {}, "status": "running", "ordinal": 99,
        }])
        from datetime import datetime, timezone

        service.store.update_step(
            "R-side", started_at=datetime.now(timezone.utc).isoformat(), ended_at=None
        )
        service.resume_session(sid)
        blocked = service.store.get_step("R-side")
        assert blocked["status"] == "blocked"
        assert "副作用" in blocked["adjust_reason"]

    def test_memory_tiers_separated(self, tmp_path: Path) -> None:
        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        session = service.create_session("整理文献")
        sid = session["session_id"]
        service.save_preference(sid, "pref", "只看 2025 年以后的论文")
        snapshot = service.memory_snapshot(sid)
        assert snapshot["preferences"][0]["content"] == "只看 2025 年以后的论文"
        assert snapshot["task_state"]
        assert snapshot["evidence_facts"] == []

    def test_natural_language_commands(self, tmp_path: Path) -> None:
        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        session = service.create_session("查找论文")
        sid = session["session_id"]
        first = session["steps"][0]["step_id"]

        preview = service.apply_command(sid, f"跳过 {first}")
        assert preview["applied"] is False and preview["command"]["needs_confirm"]
        applied = service.apply_command(sid, f"跳过 {first}", confirmed=True)
        assert applied["applied"] is True
        assert service.store.get_step(first)["status"] == "skipped"

        service.apply_command(sid, "继续")
        assert service.get_session(sid)["status"] == "approved"

        changed = service.apply_command(
            sid, "把第 2 步的查询词改成 multimodal alignment", confirmed=True
        )
        assert changed["applied"] is True
        second = service.get_session(sid)["steps"][1]
        assert second["params"]["query"] == "multimodal alignment"

        unknown = interpret_command("我想喝咖啡", service.get_session(sid))
        assert unknown.action == "ask_user"


class TestMigration:
    def test_v1_database_upgrades_to_v2(self, tmp_path: Path) -> None:
        """用旧版 schema 建库，再以新 Store 打开，确认增量列存在且数据不丢。"""
        db = tmp_path / "old.sqlite"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE research_sessions(session_id TEXT PRIMARY KEY, goal TEXT NOT NULL,"
            " intent TEXT NOT NULL DEFAULT 'explore', status TEXT NOT NULL DEFAULT 'planning',"
            " scope TEXT NOT NULL DEFAULT '{}', current_step INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE research_steps(step_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,"
            " plan_id TEXT NOT NULL, ordinal INTEGER NOT NULL, objective TEXT NOT NULL,"
            " rationale TEXT NOT NULL DEFAULT '', tool TEXT NOT NULL DEFAULT '',"
            " params_digest TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending',"
            " result_summary TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',"
            " retryable INTEGER NOT NULL DEFAULT 0, adjust_reason TEXT NOT NULL DEFAULT '',"
            " tool_call_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,"
            " started_at TEXT, ended_at TEXT)"
        )
        conn.execute(
            "INSERT INTO research_sessions(session_id,goal,intent,scope,created_at,updated_at)"
            " VALUES('RS-old','旧会话','explore','{}','2026-01-01','2026-01-01')"
        )
        conn.execute("CREATE TABLE schema_meta(component TEXT PRIMARY KEY, version INTEGER NOT NULL, updated_at TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_meta VALUES('research',1,'2026-01-01')")
        conn.commit()
        conn.close()

        store = ResearchStore(db)
        session = store.get_session("RS-old")
        assert session["goal"] == "旧会话"
        columns = {row[1] for row in sqlite3.connect(db).execute("PRAGMA table_info(research_steps)")}
        assert {"result_metrics", "trace_id", "checkpoint_id"} <= columns
        assert store.list_memory("RS-old") == []


class TestAPIAdvanced:
    def test_new_endpoints_and_async_task(self, tmp_path: Path) -> None:
        from app.api import dependencies
        from app.api.main import create_app
        from app.api.routers import research as router
        from app.api.task_manager import TaskManager
        from app.api.task_store import TaskStore

        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        session = service.create_session("我库里有哪些论文")
        sid = session["session_id"]
        service.approve_plan(sid)
        fake_state = type("FakeState", (), {
            "task_manager": TaskManager(TaskStore(tmp_path / "tasks.sqlite"))
        })()

        with (
            TestClient(create_app()) as client,
            patch.object(router, "_SERVICE", service),
            patch.object(dependencies, "_api", fake_state),
        ):
                assert client.get(f"/api/v1/research/sessions/{sid}/strategy").status_code == 200
                assert client.get(f"/api/v1/research/sessions/{sid}/memory").status_code == 200
                assert client.get(f"/api/v1/research/sessions/{sid}/relations").status_code == 200
                pref = client.post(f"/api/v1/research/sessions/{sid}/preferences", json={"key": "p", "value": "v"})
                assert pref.json()["data"]["preferences"]

                task = client.post(f"/api/v1/research/sessions/{sid}/run_async", json={})
                assert task.status_code == 200
                task_id = task.json()["data"]["task_id"]
                deadline = time.time() + 10
                status = ""
                while time.time() < deadline:
                    row = fake_state.task_manager.store.get(task_id)
                    status = row["status"] if row else ""
                    if status in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.05)
                assert status == "completed", status
                assert client.get(f"/api/v1/research/sessions/{sid}").json()["data"]["status"] == "completed"

    def test_cancelled_and_unknown_session_errors(self, tmp_path: Path) -> None:
        from app.api.main import create_app
        from app.api.routers import research as router

        service = _service(tmp_path, {"list_papers": _Tool("list_papers")})
        with patch.object(router, "_SERVICE", service):
            with TestClient(create_app()) as client:
                assert client.post("/api/v1/research/sessions/RS-nope/pause", json={}).status_code == 404
                assert client.post(
                    "/api/v1/research/sessions/RS-nope/command", json={"text": "取消"}
                ).status_code == 404


class TestAutoRecovery:
    """进程重启后 running 会话降级 paused；含副作用的会话不被自动续跑。"""

    def test_running_marked_paused(self, tmp_path) -> None:
        from app.research.store import ResearchStore

        store = ResearchStore(tmp_path / "r.sqlite")
        store.create_session("RS-1", "goal", "explore", {})
        store.update_session("RS-1", status="running")
        assert store.recover_running_to_paused() == 1
        assert store.get_session("RS-1")["status"] == "paused"

    def test_auto_resume_blocks_side_effect(self, tmp_path) -> None:
        from app.research.executor import ResearchExecutor
        from app.research.service import ResearchService
        from app.research.store import ResearchStore

        service = ResearchService(ResearchStore(tmp_path / "r.sqlite"), ResearchExecutor({}))
        session = service.create_session("下载并整理这些论文")
        sid = session["session_id"]
        # 强制放入一个副作用步骤并置为 pending
        steps = service.store.list_steps(sid)
        if steps:
            service.store.update_step(steps[0]["step_id"], tool="download_selected_papers", status="pending")
        service.store.update_session(sid, status="running")

        result = service.recover_interrupted(auto_resume=True)
        assert result["paused"] == 1
        assert any(item["session_id"] == sid for item in result["blocked"])


class TestTimePhraseExtraction:
    """中文时间表达必须从检索词剥离并转成 year_from。"""

    def test_typo_variant_recognized(self) -> None:
        from app.research.strategy import _year_hint

        assert _year_hint("查找进三年的多模态对齐综述") > 0
        assert _year_hint("查找近三年的多模态对齐综述") > 0
        assert _year_hint("多模态对齐") == 0

    def test_time_phrase_not_in_query(self) -> None:
        from app.research.strategy import build_strategy

        strategy, _ = build_strategy("查找进三年的多模态对齐综述", "find_papers")
        for sub in strategy.subquestions:
            assert "进三年" not in sub.query
            assert "多模态对齐" in sub.query
            assert sub.year_from > 0


class TestTimePhraseExtraction:
    """中文时间表达必须从检索词剥离并转成 year_from。"""

    def test_typo_variant_recognized(self) -> None:
        from app.research.strategy import _year_hint

        assert _year_hint("查找进三年的多模态对齐综述") > 0
        assert _year_hint("查找近三年的多模态对齐综述") > 0
        assert _year_hint("多模态对齐") == 0

    def test_time_phrase_not_in_query(self) -> None:
        from app.research.strategy import build_strategy

        strategy, _ = build_strategy("查找进三年的多模态对齐综述", "find_papers")
        for sub in strategy.subquestions:
            assert "进三年" not in sub.query
            assert "多模态对齐" in sub.query
            assert sub.year_from > 0
