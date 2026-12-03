"""多模型层单元测试（阶段 1/3）。

覆盖范围：
- 配置存储 CRUD、默认唯一、任务绑定、删除/禁用保护
- 凭证加密（DPAPI 实际路径 + Fernet 兜底路径）、掩码、明文不落库
- 任务级路由优先级：显式 > 绑定 > 默认；不自动切云端
- OpenAI 兼容 / Anthropic / Gemini 的请求构造、用量解析、错误归一化
- 结构化输出解析、SSE 流式解析

所有测试使用临时 SQLite 与 httpx MockTransport，**不访问外网、不调用真实模型**。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app.llm.base import LLMError, parse_json_object
from app.llm.model_router import ModelRouter
from app.llm.providers import PROVIDER_SPECS, build_provider, spec_for
from app.llm.providers.anthropic_provider import AnthropicProvider
from app.llm.providers.gemini_provider import GeminiProvider
from app.llm.providers.openai_compatible import OpenAICompatibleProvider
from app.models import crypto
from app.models.service import ModelConfigError, ModelConfigService, validate_base_url
from app.models.store import KIND_CHAT, ModelConfigStore


class _TempStoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ModelConfigStore(Path(self._tmp.name) / "models.sqlite")
        self.service = ModelConfigService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestCrypto(unittest.TestCase):
    def test_roundtrip_current_backend(self) -> None:
        secret = "sk-test-1234567890abcdef"
        blob = crypto.encrypt(secret)
        self.assertTrue(crypto.is_encrypted(blob))
        self.assertNotIn(secret, blob)
        self.assertEqual(crypto.decrypt(blob), secret)

    def test_fernet_fallback_roundtrip(self) -> None:
        from cryptography.fernet import Fernet

        key = Fernet.generate_key().decode()
        with patch.object(crypto, "_try_dpapi", return_value=None), patch.dict(
            os.environ, {"PAPERFLOW_MASTER_KEY": key}
        ):
            blob = crypto.encrypt("sk-fernet-secret-value")
            self.assertTrue(blob.startswith(crypto.FERNET_PREFIX))
            self.assertEqual(crypto.decrypt(blob), "sk-fernet-secret-value")

    def test_mask_never_returns_full_key(self) -> None:
        secret = "sk-abcdefghijklmnop"
        masked = crypto.mask(secret)
        self.assertNotEqual(masked, secret)
        self.assertNotIn(secret, masked)
        self.assertTrue(masked.startswith("sk-a"))
        self.assertEqual(crypto.mask("short"), "****")
        self.assertEqual(crypto.mask(""), "")

    def test_unknown_ciphertext_is_rejected(self) -> None:
        with self.assertRaises(crypto.CryptoError):
            crypto.decrypt("plain-text-without-prefix")


class TestStore(_TempStoreCase):
    def test_seed_defaults_are_local_and_idempotent(self) -> None:
        configs = self.store.list()
        self.assertEqual(len(configs), 2)
        chat = self.store.get_default(KIND_CHAT)
        self.assertIsNotNone(chat)
        self.assertEqual(chat.provider, "ollama")
        self.assertEqual(chat.model_name, "qwen3:4b")
        # 重复初始化不应重复插入
        self.store.initialize()
        self.assertEqual(len(self.store.list()), 2)

    def test_default_is_unique_per_kind(self) -> None:
        created = self.store.create(
            provider="deepseek",
            model_name="deepseek-chat",
            api_key="sk-test-key-123456",
            make_default=True,
        )
        self.assertTrue(self.store.get(created.id).is_default)
        old = self.store.get("cfg-local-qwen3")
        self.assertFalse(old.is_default)

    def test_secret_is_encrypted_at_rest_and_never_in_public_view(self) -> None:
        secret = "sk-super-secret-value-123"
        created = self.store.create(
            provider="deepseek", model_name="deepseek-chat", api_key=secret
        )
        self.assertEqual(self.store.get_secret(created.id), secret)
        self.assertNotIn(secret, json.dumps(created.public_dict(), ensure_ascii=False))
        self.assertNotIn(secret, Path(self.store.db_path).read_bytes().decode("latin-1"))
        self.assertTrue(created.has_key)
        self.assertIn("…", created.key_hint)

    def test_delete_clears_binding(self) -> None:
        created = self.store.create(
            provider="deepseek", model_name="deepseek-chat", api_key="sk-123456789012"
        )
        self.store.bind("qa", created.id)
        self.assertEqual(self.store.bindings()["qa"], created.id)
        self.store.delete(created.id)
        self.assertIsNone(self.store.bindings()["qa"])


class TestServiceValidation(_TempStoreCase):
    def test_cloud_provider_requires_key(self) -> None:
        with self.assertRaises(ModelConfigError):
            self.service.create({"provider": "deepseek", "model_name": "deepseek-chat"})

    def test_ollama_does_not_require_key(self) -> None:
        data = self.service.create(
            {"provider": "ollama", "model_name": "qwen3:8b", "base_url": "http://localhost:11434"}
        )
        self.assertFalse(data["has_key"])

    def test_cloud_base_url_rejects_loopback(self) -> None:
        with self.assertRaises(ModelConfigError):
            validate_base_url("http://127.0.0.1:8080/v1", "openai")
        with self.assertRaises(ModelConfigError):
            validate_base_url("http://192.168.1.10/v1", "openai")
        with self.assertRaises(ModelConfigError):
            validate_base_url("ftp://api.example.com", "openai")

    def test_local_ollama_allows_loopback(self) -> None:
        self.assertEqual(
            validate_base_url("http://127.0.0.1:11434", "ollama"),
            "http://127.0.0.1:11434",
        )

    def test_cannot_delete_or_disable_default(self) -> None:
        with self.assertRaises(ModelConfigError):
            self.service.delete("cfg-local-qwen3")
        with self.assertRaises(ModelConfigError):
            self.service.set_enabled("cfg-local-qwen3", False)

    def test_update_keeps_key_when_omitted_and_clears_on_empty(self) -> None:
        created = self.service.create(
            {"provider": "deepseek", "model_name": "deepseek-chat", "api_key": "sk-keep-1234567890"}
        )
        cid = created["id"]
        self.service.update(cid, {"temperature": 0.5})
        self.assertEqual(self.store.get_secret(cid), "sk-keep-1234567890")
        self.service.update(cid, {"api_key": ""})
        self.assertEqual(self.store.get_secret(cid), "")
        self.assertFalse(self.store.get(cid).has_key)

    def test_bind_task_rejects_embedding_and_unknown_task(self) -> None:
        with self.assertRaises(ModelConfigError):
            self.service.bind_task("qa", "cfg-embed-nomic")
        with self.assertRaises(ModelConfigError):
            self.service.bind_task("not-a-task", "cfg-local-qwen3")

    def test_effective_view_never_contains_secret(self) -> None:
        self.service.create(
            {"provider": "deepseek", "model_name": "deepseek-chat", "api_key": "sk-view-1234567890"}
        )
        view = json.dumps(self.service.effective(), ensure_ascii=False)
        self.assertNotIn("sk-view-1234567890", view)


class TestRouterPriority(_TempStoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.router = ModelRouter(store=self.store)
        self.router._service = self.service
        self.cloud = self.store.create(
            provider="deepseek",
            model_name="deepseek-chat",
            api_key="sk-router-test-123456",
        )
        self.other = self.store.create(
            provider="openai", model_name="gpt-test", api_key="sk-router-test-abcdef"
        )

    def test_default_is_local(self) -> None:
        config = self.router.resolve_config("qa")
        self.assertEqual(config.provider, "ollama")
        self.assertEqual(config.model_name, "qwen3:4b")

    def test_binding_overrides_default(self) -> None:
        self.store.bind("qa", self.cloud.id)
        self.assertEqual(self.router.resolve_config("qa").id, self.cloud.id)
        # 其他任务仍走默认
        self.assertEqual(self.router.resolve_config("analysis").provider, "ollama")

    def test_explicit_config_overrides_binding(self) -> None:
        self.store.bind("qa", self.cloud.id)
        self.assertEqual(self.router.resolve_config("qa", config_id=self.other.id).id, self.other.id)

    def test_cloud_is_not_used_without_explicit_choice(self) -> None:
        provider = self.router.client_for("classification")
        self.assertEqual(provider.provider, "ollama")

    def test_explicit_disabled_config_raises(self) -> None:
        self.store.set_enabled(self.cloud.id, False)
        with self.assertRaises(LLMError) as ctx:
            self.router.client_for("qa", config_id=self.cloud.id)
        self.assertEqual(ctx.exception.code, "CONFIG_ERROR")

    def test_explicit_embedding_config_rejected_for_chat(self) -> None:
        with self.assertRaises(LLMError) as ctx:
            self.router.resolve_config("qa", config_id="cfg-embed-nomic")
        self.assertIn("embedding", str(ctx.exception))


def _mock_provider(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


class TestOpenAICompatible(unittest.TestCase):
    def _provider(self, handler) -> OpenAICompatibleProvider:
        provider = OpenAICompatibleProvider(
            model="gpt-test",
            base_url="https://api.example.com/v1",
            api_key="sk-test-secret",
            provider_name="openai",
        )
        provider._client.close()
        provider._client = _mock_provider(handler)
        return provider

    def test_request_shape_and_usage(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["auth"] = request.headers.get("authorization")
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "model": "gpt-test-0613",
                    "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7},
                },
            )

        provider = self._provider(handler)
        response = provider.generate_detail("hi", num_predict=32, temperature=0.1)
        self.assertEqual(response.text, "hello")
        self.assertEqual(response.prompt_tokens, 11)
        self.assertEqual(response.output_tokens, 7)
        self.assertEqual(captured["url"], "https://api.example.com/v1/chat/completions")
        self.assertEqual(captured["auth"], "Bearer sk-test-secret")
        self.assertEqual(captured["body"]["max_tokens"], 32)
        self.assertEqual(captured["body"]["temperature"], 0.1)

    def test_json_mode_sets_response_format(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

        provider = self._provider(handler)
        provider.generate_detail("return json", format="json")
        self.assertEqual(captured["body"]["response_format"], {"type": "json_object"})

    def test_auth_error_mapping(self) -> None:
        provider = self._provider(lambda request: httpx.Response(401, text="bad key"))
        with self.assertRaises(LLMError) as ctx:
            provider.generate("hi")
        self.assertEqual(ctx.exception.code, "AUTH_FAILED")
        self.assertFalse(ctx.exception.retryable)

    def test_rate_limit_is_retryable(self) -> None:
        provider = self._provider(lambda request: httpx.Response(429, text="slow down"))
        with self.assertRaises(LLMError) as ctx:
            provider.generate("hi")
        self.assertEqual(ctx.exception.code, "RATE_LIMITED")
        self.assertTrue(ctx.exception.retryable)

    def test_upstream_500_is_retryable(self) -> None:
        provider = self._provider(lambda request: httpx.Response(500, text="boom"))
        with self.assertRaises(LLMError) as ctx:
            provider.generate("hi")
        self.assertEqual(ctx.exception.code, "UPSTREAM_ERROR")
        self.assertTrue(ctx.exception.retryable)

    def test_streaming_parses_sse(self) -> None:
        body = (
            b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
            b"data: [DONE]\n\n"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, content=body, headers={"content-type": "text/event-stream"}
            )

        provider = self._provider(handler)
        chunks = list(provider.stream("hi"))
        self.assertEqual("".join(chunks), "Hello")

    def test_health_check_uses_models_endpoint(self) -> None:
        provider = self._provider(lambda request: httpx.Response(200, json={"data": []}))
        self.assertTrue(provider.health_check())


class TestAnthropic(unittest.TestCase):
    def _provider(self, handler) -> AnthropicProvider:
        provider = AnthropicProvider(model="claude-test", api_key="sk-ant-secret")
        provider._client.close()
        provider._client = _mock_provider(handler)
        return provider

    def test_system_message_is_extracted_and_max_tokens_required(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content)
            captured["version"] = request.headers.get("anthropic-version")
            return httpx.Response(
                200,
                json={
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            )

        provider = self._provider(handler)
        response = provider.chat_detail(
            [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]
        )
        self.assertEqual(response.text, "ok")
        self.assertEqual(response.prompt_tokens, 5)
        self.assertEqual(captured["body"]["system"], "be brief")
        self.assertEqual(captured["body"]["max_tokens"], 2560)
        self.assertEqual(captured["version"], "2023-06-01")
        self.assertNotIn("system", [m["role"] for m in captured["body"]["messages"]])

    def test_streaming_text_delta(self) -> None:
        body = (
            b'data: {"type":"content_block_delta","delta":{"text":"A"}}\n\n'
            b'data: {"type":"content_block_delta","delta":{"text":"B"}}\n\n'
        )
        provider = self._provider(
            lambda request: httpx.Response(
                200, content=body, headers={"content-type": "text/event-stream"}
            )
        )
        self.assertEqual("".join(provider.stream("hi")), "AB")


class TestGemini(unittest.TestCase):
    def _provider(self, handler) -> GeminiProvider:
        provider = GeminiProvider(model="gemini-test", api_key="gm-secret")
        provider._client.close()
        provider._client = _mock_provider(handler)
        return provider

    def test_request_shape_and_json_mime(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["key_header"] = request.headers.get("x-goog-api-key")
            captured["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"parts": [{"text": "gemini-ok"}]}, "finishReason": "STOP"}
                    ],
                    "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4},
                },
            )

        provider = self._provider(handler)
        response = provider.generate_detail("hello", format="json")
        self.assertEqual(response.text, "gemini-ok")
        self.assertEqual(response.output_tokens, 4)
        self.assertIn(":generateContent", captured["url"])
        self.assertEqual(captured["key_header"], "gm-secret")
        self.assertNotIn("key=", captured["url"])
        self.assertEqual(
            captured["body"]["generationConfig"]["responseMimeType"], "application/json"
        )


class TestProviderFactory(unittest.TestCase):
    def test_all_declared_providers_build(self) -> None:
        for name, spec in PROVIDER_SPECS.items():
            provider = build_provider(
                provider=name,
                model="test-model",
                base_url=spec.default_base_url or "https://example.com/v1",
                api_key="sk-x",
            )
            self.assertEqual(provider.provider, name)
            self.assertEqual(provider.model, "test-model")
            provider.close()

    def test_unknown_provider_rejected(self) -> None:
        with self.assertRaises(LLMError):
            spec_for("not-exist")

    def test_ollama_is_declared_local_and_cloud_not_local(self) -> None:
        self.assertTrue(PROVIDER_SPECS["ollama"].local)
        for name in ("openai", "deepseek", "qwen", "zhipu", "moonshot", "doubao", "anthropic", "gemini"):
            self.assertFalse(PROVIDER_SPECS[name].local, name)


class TestBusinessInjection(_TempStoreCase):
    """业务模块是否真的按任务取到绑定的模型（防"只写了路由没人用"）。"""

    def setUp(self) -> None:
        super().setUp()
        self.router = ModelRouter(store=self.store)
        self.router._service = self.service

    def test_analyzer_uses_analysis_binding(self) -> None:
        from app.analysis.paper_analyzer import PaperAnalyzer
        from app.llm import model_router as module

        bound = self.store.create(
            provider="deepseek", model_name="deepseek-analysis", api_key="sk-bind-1234567890"
        )
        self.store.bind("analysis", bound.id)
        with patch.object(module, "get_model_router", return_value=self.router):
            analyzer = PaperAnalyzer()
        self.assertEqual(analyzer.model, "deepseek-analysis")
        self.assertEqual(analyzer.provider, "deepseek")
        self.assertEqual(analyzer.config_id, bound.id)

    def test_classifier_uses_classification_binding(self) -> None:
        from app.classification.classifier import PaperClassifier
        from app.llm import model_router as module

        bound = self.store.create(
            provider="openai", model_name="gpt-cls", api_key="sk-bind-1234567890"
        )
        self.store.bind("classification", bound.id)
        with patch.object(module, "get_model_router", return_value=self.router):
            classifier = PaperClassifier()
        self.assertEqual(classifier.model, "gpt-cls")
        self.assertEqual(classifier.provider, "openai")

    def test_qa_service_uses_qa_binding(self) -> None:
        from app.assist.qa import QAService
        from app.llm import model_router as module

        bound = self.store.create(
            provider="deepseek", model_name="deepseek-qa", api_key="sk-bind-1234567890"
        )
        self.store.bind("qa", bound.id)
        with patch.object(module, "get_model_router", return_value=self.router):
            service = QAService(retriever=object())
            # 属性是惰性求值，必须在 patch 生效期间读取
            self.assertEqual(service.client.model, "deepseek-qa")

    def test_unbound_task_falls_back_to_local(self) -> None:
        from app.analysis.paper_analyzer import PaperAnalyzer
        from app.llm import model_router as module

        with patch.object(module, "get_model_router", return_value=self.router):
            analyzer = PaperAnalyzer()
        self.assertEqual(analyzer.provider, "ollama")
        self.assertEqual(analyzer.model, "qwen3:4b")


class TestStructuredOutput(unittest.TestCase):
    def test_parse_json_object_strips_fences(self) -> None:
        payload = parse_json_object('```json\n{"a": 1}\n```')
        self.assertEqual(payload, {"a": 1})

    def test_parse_json_object_rejects_non_object(self) -> None:
        with self.assertRaises(LLMError):
            parse_json_object("[1,2,3]")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
