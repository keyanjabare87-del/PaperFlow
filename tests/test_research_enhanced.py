"""长文综述生成与跨语言语义冲突测试。

所有模型调用均为模拟客户端；不读写生产文献库/向量库/生产 research.sqlite。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.research.enhanced import render_long_narrative
from app.research.executor import ResearchExecutor
from app.research.service import ResearchService
from app.research.store import ResearchStore


class _Tool:
    def __init__(self, handler: Any) -> None:
        self.name = "search_papers_online"
        self.args_schema = None
        self._handler = handler

    def invoke(self, params: dict[str, Any]) -> Any:
        return self._handler(params)


class _Client:
    def __init__(self, payload: str | dict[str, Any]) -> None:
        self.raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self.calls = 0

    def generate(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        return self.raw


@pytest.fixture(autouse=True)
def _clear_sse_buffer():
    from app.api.routers import research as router

    router._SERVICE = None
    yield
    router._SERVICE = None


def _service(tmp: Path, handler: Any, narrative_client: Any, conflict_client: Any) -> ResearchService:
    tools = {
        "search_papers_online": _Tool(handler),
        "rag_paper_qa": _Tool(handler),
    }
    return ResearchService(
        ResearchStore(tmp / "research.sqlite"),
        ResearchExecutor(tools),
        narrative_client=narrative_client,
        conflict_client=conflict_client,
    )


def _json_search(_params: dict[str, Any]) -> str:
    return json.dumps({
        "papers": [
            {"paper_id": "P-abc123", "title": "Paper A", "abstract": "方法有效，dataset A"},
            {"paper_id": "P-def456", "title": "Paper B", "abstract": "方法无效，dataset B"},
        ]
    })


def _rag_pairs(_params: dict[str, Any]) -> str:
    return (
        "结论：方法有效\n引用：Paper A，第 3 页\n原文：方法有效\n"
        "结论：方法无效\n引用：Paper B，第 4 页\n原文：方法无效\n"
        "结论：The method generalizes well\n引用：Paper C，第 2 页\n原文：The method generalizes well\n"
        "结论：该方法泛化能力不足\n引用：Paper D，第 5 页\n原文：该方法泛化能力不足\n"
        "引用校验：未完全通过"
    )


def _started(tmp: Path, narrative_client: Any, conflict_client: Any, handler: Any = _json_search) -> tuple[ResearchService, str]:
    service = _service(tmp, handler, narrative_client, conflict_client)
    session = service.create_session("比较两篇论文的方法与数据集")
    sid = session["session_id"]
    service.approve_plan(sid)
    service.run(sid)
    return service, sid


class TestLongNarrative:
    def test_model_narrative_validates_every_citation(self, tmp_path: Path) -> None:
        def facts_of(service: ResearchService, sid: str) -> list[str]:
            return [item["evidence_id"] for item in service.synthesize(sid)["facts"]]

        # 先真实执行拿到本会话的 evidence_id，再构造带引用的模型输出
        service, sid = _started(tmp_path, None, None)
        ids = facts_of(service, sid)
        assert len(ids) >= 2
        a, b = ids[0], ids[1]

        client = _Client({
            "sections": [
                {"key": "findings", "heading": "关键发现", "text": f"证据显示方法存在差异 [{a}]。", "evidence_ids": [a]},
                {"key": "gaps", "heading": "研究空白", "text": f"推断：需要更多验证 [{b}]。", "evidence_ids": [b]},
                {"key": "methods", "heading": "方法", "text": f"编造的论文 P-999999 支持该结论 [{a}]。", "evidence_ids": [a]},
                {"key": "conflicts", "heading": "冲突", "text": "不存在的证据 [EV-deadbeef00]。", "evidence_ids": ["EV-deadbeef00"]},
            ]
        })
        service._narrative_client = client
        result = service.generate_long_narrative(sid)

        assert result["source"] == "model"
        assert result["reused"] is False
        assert {section["key"] for section in result["content"]["sections"]} == {"findings", "gaps"}
        assert all(section["evidence_ids"][0] in ids for section in result["content"]["sections"])
        assert "P-999999" not in result["text"]
        assert len(result["content"]["dropped_sections"]) == 2

        rendered = render_long_narrative(result["content"])
        assert "## 关键发现" in rendered and a in rendered

        # 持久化复用：不重复调用模型
        again = service.generate_long_narrative(sid)
        assert again["reused"] is True and client.calls == 1

    def test_invalid_model_output_falls_back(self, tmp_path: Path) -> None:
        service, sid = _started(tmp_path, None, None)
        service._narrative_client = _Client("not json at all")
        result = service.generate_long_narrative(sid)
        assert result["source"] == "template"
        assert result["fallback_reason"]
        assert "未调用模型" in result["content"]["disclaimer"] or "模型" in result["text"]

    def test_no_client_uses_template(self, tmp_path: Path) -> None:
        service, sid = _started(tmp_path, None, None)
        result = service.generate_long_narrative(sid)
        assert result["source"] == "template"
        assert "证据摘要" in result["text"]

    def test_empty_evidence_does_not_call_model(self, tmp_path: Path) -> None:
        client = _Client({"sections": []})
        service = ResearchService(
            ResearchStore(tmp_path / "research.sqlite"), ResearchExecutor({}),
            narrative_client=client,
        )
        service.create_session("查找论文")
        result = service.generate_long_narrative(service.list_sessions()[0]["session_id"])
        assert result["source"] == "template" and client.calls == 0
        assert "证据账本为空" in result["fallback_reason"]


class TestSemanticConflicts:
    def test_cross_lingual_and_validation(self, tmp_path: Path) -> None:
        service, sid = _started(tmp_path, None, None, _rag_pairs)
        facts = service.synthesize(sid)["facts"]
        by_text: dict[str, dict[str, Any]] = {
            str(fact["statement"]): fact for fact in facts
        }
        assert "方法有效" in by_text and "方法无效" in by_text
        assert "The method generalizes well" in by_text
        zh, en = by_text["该方法泛化能力不足"], by_text["The method generalizes well"]
        a, b = by_text["方法有效"]["evidence_id"], by_text["方法无效"]["evidence_id"]

        client = _Client({
            "items": [
                {
                    "a": a, "b": b, "relation": "contradiction",
                    "reason": "中文结论明确相反", "quote_a": "方法有效", "quote_b": "方法无效",
                },
                {
                    "a": zh["evidence_id"], "b": en["evidence_id"],
                    "relation": "contradiction",
                    "reason": "中英文对泛化能力给出相反判断",
                    "quote_a": "该方法泛化能力不足", "quote_b": "The method generalizes well",
                },
                {
                    "a": a, "b": "EV-deadbeef00", "relation": "contradiction",
                    "reason": "证据不存在", "quote_a": "方法有效", "quote_b": "x",
                },
                {
                    "a": a, "b": b, "relation": "contradiction",
                    "reason": "引文不匹配", "quote_a": "随便写的", "quote_b": "方法无效",
                },
                {
                    "a": zh["evidence_id"], "b": en["evidence_id"],
                    "relation": "contradiction",
                    "reason": "引用 P-999999 作为依据",
                    "quote_a": "该方法泛化能力不足", "quote_b": "The method generalizes well",
                },
            ]
        })
        service._conflict_client = client
        result = service.analyze_semantic_conflicts(sid)

        assert result["reused"] is False
        assert len(result["items"]) == 2
        assert all(item["relation"] == "conflict" for item in result["items"])
        assert len(result["rejected"]) == 2
        assert "P-999999" not in json.dumps(result["items"], ensure_ascii=False)

        stored = service.synthesize(sid)["semantic_conflicts"]
        assert len(stored) == 2
        again = service.analyze_semantic_conflicts(sid)
        assert again["reused"] is True and client.calls == 1

    def test_invalid_json_returns_empty_not_fabricated(self, tmp_path: Path) -> None:
        service, sid = _started(tmp_path, None, None, _rag_pairs)
        service._conflict_client = _Client("{")
        result = service.analyze_semantic_conflicts(sid)
        assert result["items"] == [] and result["fallback_reason"]

    def test_same_paper_pair_is_rejected(self, tmp_path: Path) -> None:
        service, sid = _started(tmp_path, None, None)
        ids = [item["evidence_id"] for item in service.synthesize(sid)["facts"]]
        # 同一 paper_id 的两条证据（搜索摘要）不构成跨论文冲突
        client = _Client({
            "items": [{
                "a": ids[0], "b": ids[1], "relation": "contradiction",
                "reason": "同一论文不同来源", "quote_a": "x", "quote_b": "y",
            }]
        })
        service._conflict_client = client
        result = service.analyze_semantic_conflicts(sid)
        assert result["items"] == []


class TestMigrationV3:
    def test_v2_database_upgrades_to_v3(self, tmp_path: Path) -> None:
        db = tmp_path / "v2.sqlite"
        conn = sqlite3.connect(db)
        conn.executescript("""
        CREATE TABLE research_sessions(session_id TEXT PRIMARY KEY, goal TEXT NOT NULL,
          intent TEXT NOT NULL DEFAULT 'explore', status TEXT NOT NULL DEFAULT 'planning',
          scope TEXT NOT NULL DEFAULT '{}', current_step INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT);
        CREATE TABLE schema_meta(component TEXT PRIMARY KEY, version INTEGER NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO schema_meta VALUES('research',2,'2026-01-01');
        INSERT INTO research_sessions(session_id,goal,created_at,updated_at)
          VALUES('RS-v2','旧会话','2026-01-01','2026-01-01');
        """)
        conn.commit()
        conn.close()

        store = ResearchStore(db)
        assert store.get_session("RS-v2")["goal"] == "旧会话"
        tables = {
            row[0] for row in sqlite3.connect(db).execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {"research_narratives", "research_semantic_conflicts"} <= tables
        assert store.get_narrative("RS-v2") is None
        assert store.list_semantic_conflicts("RS-v2") == []


class TestAPI:
    def test_generation_endpoints(self, tmp_path: Path) -> None:
        from app.api.main import create_app
        from app.api.routers import research as router

        service, sid = _started(tmp_path, None, None)
        ids = [item["evidence_id"] for item in service.synthesize(sid)["facts"]]
        narrative_client = _Client({
            "sections": [
                {
                    "key": "findings", "heading": "关键发现",
                    "text": f"证据显示结论 [{ids[0]}]。", "evidence_ids": [ids[0]],
                },
                {
                    "key": "gaps", "heading": "研究空白",
                    "text": f"推断：仍需更多验证 [{ids[1]}]。", "evidence_ids": [ids[1]],
                },
            ]
        })
        conflict_client = _Client({"items": []})
        service._narrative_client = narrative_client
        service._conflict_client = conflict_client

        with patch.object(router, "_SERVICE", service):
            with TestClient(create_app()) as client:
                narrative = client.post(
                    f"/api/v1/research/sessions/{sid}/narrative", json={"force": False}
                )
                assert narrative.status_code == 200
                assert narrative.json()["data"]["source"] == "model"
                conflicts = client.post(
                    f"/api/v1/research/sessions/{sid}/conflicts/analyze", json={}
                )
                assert conflicts.status_code == 200
                assert conflicts.json()["data"]["items"] == []
                synthesis = client.get(f"/api/v1/research/sessions/{sid}/synthesis")
                assert synthesis.json()["data"]["narrative_source"] == "model"
                assert "semantic_conflicts" in synthesis.json()["data"]

                assert client.post(
                    "/api/v1/research/sessions/RS-nope/narrative", json={}
                ).status_code == 404


class TestConflictPairingRegression:
    """回归：维度分桶曾把跨维度证据永远配不上对。"""

    def test_unknown_dimension_pairs_with_known(self) -> None:
        from app.research.enhanced import _conflict_pairs

        facts = [
            {"evidence_id": "EV-1", "paper_id": "P-A", "statement": "scaling model size improves accuracy"},
            {"evidence_id": "EV-2", "paper_id": "P-B", "statement": "扩大模型规模并不能提升准确率"},
        ]
        pairs, valid = _conflict_pairs(facts)
        assert len(pairs) >= 1
        assert valid == {"EV-1", "EV-2"}

    def test_model_id_with_suffix_is_normalized(self) -> None:
        """模型把 a 写成 'EV-2（P-B）：…' 时应提取出 EV-2 而不是整段丢弃。"""
        class _Client:
            def generate(self, *args, **kwargs):  # noqa: ANN002, ANN003
                return json.dumps({
                    "items": [{
                        "a": "EV-2（P-B）：扩大模型规模并不能提升准确率",
                        "b": "EV-1（P-A）：scaling model size improves accuracy",
                        "relation": "contradiction",
                        "reason": "两条证据结论相反",
                        "quote_a": "EV-2（P-B）：扩大模型规模并不能提升准确率",
                        "quote_b": "EV-1（P-A）：scaling model size improves accuracy",
                    }]
                })

        from app.research.enhanced import detect_semantic_conflicts

        facts = [
            {"evidence_id": "EV-1", "paper_id": "P-A", "statement": "scaling model size improves accuracy"},
            {"evidence_id": "EV-2", "paper_id": "P-B", "statement": "扩大模型规模并不能提升准确率"},
        ]
        result = detect_semantic_conflicts(facts, _Client())
        assert len(result["items"]) == 1
        assert result["items"][0]["relation"] == "conflict"

    def test_empty_items_reports_reason(self) -> None:
        class _Client:
            def generate(self, *args, **kwargs):  # noqa: ANN002, ANN003
                return json.dumps({"items": []})

        from app.research.enhanced import detect_semantic_conflicts

        facts = [
            {"evidence_id": "EV-1", "paper_id": "P-A", "statement": "a"},
            {"evidence_id": "EV-2", "paper_id": "P-B", "statement": "b"},
        ]
        result = detect_semantic_conflicts(facts, _Client())
        assert result["items"] == []
        assert result["fallback_reason"]


class TestCitationGraph:
    """引用图：网络失败必须返回 available=false，不能假装没有引用。"""

    def test_unavailable_on_network_error(self) -> None:
        from app.research.citations import build_citation_graph

        class _Client:
            def get(self, *args, **kwargs):  # noqa: ANN002, ANN003
                raise ConnectionError("network down")

        result = build_citation_graph("W2963403868", client=_Client())
        assert result["available"] is False
        assert "引用数据获取失败" in result["reason"]
        assert result["references"] == [] and result["citations"] == []

    def test_edges_carry_provenance(self) -> None:
        from app.research.citations import build_citation_graph

        class _Resp:
            def __init__(self, payload):  # noqa: ANN001
                self._payload = payload

            def raise_for_status(self):  # noqa: D401
                return None

            def json(self):  # noqa: D401
                return self._payload

        class _Client:
            def get(self, url, params=None, headers=None):  # noqa: ANN001, ANN003
                if url.endswith("W1"):
                    return _Resp({
                        "id": "https://openalex.org/W1", "title": "Root",
                        "referenced_works": ["https://openalex.org/W2"],
                        "cited_by_count": 5, "publication_year": 2020,
                    })
                if params and "filter" in params and str(params["filter"]).startswith("cites:"):
                    return _Resp({"results": [{"id": "https://openalex.org/W3", "title": "Citing", "publication_year": 2021}]})
                return _Resp({"results": [{"id": "https://openalex.org/W2", "title": "Ref", "publication_year": 2019}]})

        result = build_citation_graph("W1", client=_Client())
        assert result["available"] is True
        assert result["references"] and result["citations"]
        for edge in result["references"] + result["citations"]:
            assert edge["source"] == "openalex"
            assert edge["fetched_at"]
            assert edge["direction"] in ("out", "in")


class TestCitationGraph:
    """引用图：网络失败必须返回 available=false，不能假装没有引用。"""

    def test_unavailable_on_network_error(self) -> None:
        from app.research.citations import build_citation_graph

        class _Client:
            def get(self, *args, **kwargs):  # noqa: ANN002, ANN003
                raise ConnectionError("network down")

        result = build_citation_graph("W2963403868", client=_Client())
        assert result["available"] is False
        assert "引用数据获取失败" in result["reason"]
        assert result["references"] == [] and result["citations"] == []

    def test_edges_carry_provenance(self) -> None:
        from app.research.citations import build_citation_graph

        class _Resp:
            def __init__(self, payload):  # noqa: ANN001
                self._payload = payload

            def raise_for_status(self):  # noqa: D401
                return None

            def json(self):  # noqa: D401
                return self._payload

        class _Client:
            def get(self, url, params=None, headers=None):  # noqa: ANN001, ANN003
                if url.endswith("W1"):
                    return _Resp({
                        "id": "https://openalex.org/W1", "title": "Root",
                        "referenced_works": ["https://openalex.org/W2"],
                        "cited_by_count": 5, "publication_year": 2020,
                    })
                if params and "filter" in params and str(params["filter"]).startswith("cites:"):
                    return _Resp({"results": [{"id": "https://openalex.org/W3", "title": "Citing", "publication_year": 2021}]})
                return _Resp({"results": [{"id": "https://openalex.org/W2", "title": "Ref", "publication_year": 2019}]})

        result = build_citation_graph("W1", client=_Client())
        assert result["available"] is True
        assert result["references"] and result["citations"]
        for edge in result["references"] + result["citations"]:
            assert edge["source"] == "openalex"
            assert edge["fetched_at"]
            assert edge["direction"] in ("out", "in")


class TestCrossProcessEvents:
    """SSE 事件落库后，两个独立连接（模拟不同 worker）能读到同一事件流。"""

    def test_events_visible_across_connections(self, tmp_path) -> None:
        from app.research.store import ResearchStore

        db = tmp_path / "r.sqlite"
        writer = ResearchStore(db)
        writer.create_session("RS-x", "goal", "explore", {})
        seq1 = writer.append_event("RS-x", "step_started", {"step_id": "S1"})
        seq2 = writer.append_event("RS-x", "step_finished", {"step_id": "S1", "ok": True})

        reader = ResearchStore(db)  # 新连接，等价于另一个 worker
        events = reader.list_events("RS-x", since=0)
        assert [e["seq"] for e in events] == [seq1, seq2]
        assert events[1]["data"]["ok"] is True

        # 游标续传：只要 seq2 之后的事件
        assert reader.list_events("RS-x", since=seq1) == [
            {"seq": seq2, "event": "step_finished", "data": {"step_id": "S1", "ok": True},
             "created_at": events[1]["created_at"]}
        ]


class TestCrossProcessEvents:
    """SSE 事件落库后，两个独立连接（模拟不同 worker）能读到同一事件流。"""

    def test_events_visible_across_connections(self, tmp_path) -> None:
        from app.research.store import ResearchStore

        db = tmp_path / "r.sqlite"
        writer = ResearchStore(db)
        writer.create_session("RS-x", "goal", "explore", {})
        seq1 = writer.append_event("RS-x", "step_started", {"step_id": "S1"})
        seq2 = writer.append_event("RS-x", "step_finished", {"step_id": "S1", "ok": True})

        reader = ResearchStore(db)  # 新连接，等价于另一个 worker
        events = reader.list_events("RS-x", since=0)
        assert [e["seq"] for e in events] == [seq1, seq2]
        assert events[1]["data"]["ok"] is True

        # 游标续传：只要 seq2 之后的事件
        assert reader.list_events("RS-x", since=seq1) == [
            {"seq": seq2, "event": "step_finished", "data": {"step_id": "S1", "ok": True},
             "created_at": events[1]["created_at"]}
        ]
