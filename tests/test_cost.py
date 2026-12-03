"""Phase 5 成本/缓存单元测试（目标性测试，非全项目统一测试）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core.cache_keys import (
    content_signature,
    read_signature,
    signature_matches,
    write_signature,
)
from app.llm.router import ModelRouter, get_router
from app.llm.usage import UsageTracker


class TestModelRouter(unittest.TestCase):
    def test_tier_routing_defaults(self) -> None:
        router = ModelRouter()
        simple = router.resolve("simple")
        self.assertEqual(simple.provider, "python-rules")
        self.assertEqual(simple.model, "")
        medium = router.resolve("medium")
        self.assertEqual(medium.provider, "ollama")
        self.assertTrue(medium.model)
        complex_route = router.resolve("complex")
        self.assertTrue(complex_route.model)

    def test_env_override(self) -> None:
        with patch.dict("os.environ", {"PAPERFLOW_MODEL_COMPLEX": "qwen3:14b"}):
            router = ModelRouter()
            self.assertEqual(router.resolve("complex").model, "qwen3:14b")

    def test_env_provider_switch_is_ignored_by_local_client(self) -> None:
        """Phase 9：供应商切换改由 /api/v1/models 配置完成。

        环境变量 ``PAPERFLOW_PROVIDER_COMPLEX`` 不再把本地客户端指向云端
        （旧行为是抛 NotImplementedError；现在是明确忽略，避免"改一个环境变量
        就把所有流量切到云端"的隐式行为）。
        """
        with patch.dict("os.environ", {"PAPERFLOW_PROVIDER_COMPLEX": "openai"}):
            router = ModelRouter()
            route = router.resolve("complex")
            self.assertEqual(route.provider, "ollama")
            self.assertEqual(route.model, router.resolve("medium").model)

    def test_singleton_cached(self) -> None:
        self.assertIs(get_router(), get_router())


class TestCacheKeys(unittest.TestCase):
    def test_signature_stable_and_order_insensitive(self) -> None:
        a = content_signature({"b": 1, "a": "x"})
        b = content_signature({"a": "x", "b": 1})
        self.assertEqual(a, b)

    def test_signature_changes_on_any_input(self) -> None:
        base = {"model": "qwen3:4b", "prompt": "v1", "hash": "h1"}
        self.assertNotEqual(content_signature(base), content_signature({**base, "prompt": "v2"}))
        self.assertNotEqual(content_signature(base), content_signature({**base, "hash": "h2"}))

    def test_sidecar_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / "P-1.sig.json"
            write_signature(sidecar, "sig-123", {"model": "qwen3:4b"})
            self.assertTrue(signature_matches(sidecar, "sig-123"))
            self.assertFalse(signature_matches(sidecar, "sig-other"))
            data = read_signature(sidecar)
            self.assertEqual(data["meta"]["model"], "qwen3:4b")

    def test_missing_sidecar_is_invalid(self) -> None:
        self.assertFalse(signature_matches(Path("Z:/not/exist.sig"), "sig"))


class TestUsageTracker(unittest.TestCase):
    def test_aggregation_math(self) -> None:
        tracker = UsageTracker(path=Path(tempfile.mkdtemp()) / "usage.jsonl")
        tracker.record(model="qwen3:4b", prompt_tokens=100, output_tokens=20, duration_s=1.5)
        tracker.record(model="qwen3:4b", prompt_tokens=50, output_tokens=10, duration_s=0.5)
        tracker.record(model="nomic-embed-text", prompt_tokens=8, output_tokens=0, duration_s=0.02, cache_hit=True)
        usage = tracker.task_usage("-")
        self.assertEqual(usage["model_call_count"], 3)
        self.assertEqual(usage["input_tokens"], 158)
        self.assertEqual(usage["output_tokens"], 30)
        self.assertEqual(usage["llm_seconds"], 2.02)
        self.assertEqual(usage["cache_hit_count"], 1)
        self.assertIsNone(usage["estimated_cost"], "本地模型不得伪造货币成本")
        self.assertEqual(usage["by_model"]["qwen3:4b"]["calls"], 2)

    def test_task_isolation(self) -> None:
        tracker = UsageTracker(path=Path(tempfile.mkdtemp()) / "usage.jsonl")
        tracker.record(model="m", prompt_tokens=1, output_tokens=1, duration_s=0.1, task_id="t1")
        tracker.record(model="m", prompt_tokens=2, output_tokens=2, duration_s=0.2, task_id="t2")
        self.assertEqual(tracker.task_usage("t1")["model_call_count"], 1)
        self.assertEqual(tracker.task_usage("t2")["input_tokens"], 2)
        self.assertEqual(tracker.task_usage("t3")["model_call_count"], 0)

    def test_jsonl_persisted(self) -> None:
        path = Path(tempfile.mkdtemp()) / "usage.jsonl"
        tracker = UsageTracker(path=path)
        tracker.record(model="m", prompt_tokens=1, output_tokens=1, duration_s=0.1)
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["estimated_cost"], None)
        self.assertIn("ts", record)


class TestSearchCache(unittest.TestCase):
    def test_second_identical_search_hits_cache_without_requests(self) -> None:
        from app.discovery.search_service import SearchService
        from app.discovery.schemas import SearchQuery

        calls = {"count": 0}

        class FakeClient:
            def __init__(self) -> None:
                self.http = None

            def search(self, query, limit):
                calls["count"] += 1
                from app.discovery.schemas import PaperMetadata

                return [PaperMetadata(paper_id=f"C-{calls['count']}", title=f"t{calls['count']}")]

        service = SearchService()
        service._clients = {"openalex": FakeClient()}
        query = SearchQuery(topic="test topic", limit=2, sources=["openalex"])

        first = service.search(query, save=False)
        second = service.search(query, save=False)

        self.assertEqual(calls["count"], 1, "第二次相同检索不应发起外部请求")
        self.assertIs(first, second)
        self.assertEqual(len(second.papers), 1)

    def test_different_limit_is_separate_key(self) -> None:
        from app.discovery.search_service import SearchService
        from app.discovery.schemas import SearchQuery

        calls = {"count": 0}

        class FakeClient:
            def __init__(self) -> None:
                self.http = None

            def search(self, query, limit):
                calls["count"] += 1
                from app.discovery.schemas import PaperMetadata

                return []

        service = SearchService()
        service._clients = {"openalex": FakeClient()}
        service.search(SearchQuery(topic="x", limit=2, sources=["openalex"]), save=False)
        service.search(SearchQuery(topic="x", limit=5, sources=["openalex"]), save=False)
        self.assertEqual(calls["count"], 2, "limit 不同 → 不同缓存键")


class TestEmbeddingCache(unittest.TestCase):
    def test_repeat_query_skips_inner(self) -> None:
        from app.rag.vector_store import _CachedEmbeddings

        class Inner:
            def __init__(self) -> None:
                self.calls = 0

            def embed_query(self, text: str):
                self.calls += 1
                return [0.1, 0.2]

            def embed_documents(self, texts):
                self.calls += len(texts)
                return [[0.3] for _ in texts]

        inner = Inner()
        cached = _CachedEmbeddings(inner)
        v1 = cached.embed_query("same text")
        v2 = cached.embed_query("same text")
        self.assertEqual(inner.calls, 1, "同文本第二次应命中缓存")
        self.assertEqual(v1, v2)
        cached.embed_documents(["a", "b", "a"])
        self.assertEqual(inner.calls, 3, "批量：仅未命中项走内层（a,b 两次）")


if __name__ == "__main__":
    unittest.main()
