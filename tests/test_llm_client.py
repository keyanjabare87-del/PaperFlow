"""Ollama 客户端的重复循环防护测试。

背景：qwen3:4b 在 temperature=0 的结构化输出任务上会稳定复现"输出陷入重复循环"，
Ollama 直接以 HTTP 500 中止（``prediction aborted, token repeat limit reached``）。
实测：对一篇多模态综述做分类时必然触发，把 ``repeat_penalty`` 提到 1.3 后立刻正常。

这类问题属于**服务端采样**，不该让分类/抽取/意图解析各自处理，
因此在客户端做一次自动重试。
"""

from __future__ import annotations

import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

from app.llm import client as client_module
from app.llm.client import REPEAT_RETRY_PENALTY, OllamaClient, OllamaError


class _Response:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or str(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


def _ok(text: str = "{}") -> _Response:
    return _Response(200, {"response": text, "model": "qwen3:4b", "done_reason": "stop"})


def _repeat_error() -> _Response:
    return _Response(
        500,
        {},
        '{"error":"prediction aborted, token repeat limit reached"}',
    )


class TestRepeatLoopGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.client = OllamaClient()

    def test_retries_with_higher_penalty_on_repeat_loop(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_post(url: str, json: dict[str, Any], timeout: Any) -> _Response:
            calls.append(json)
            return _repeat_error() if len(calls) == 1 else _ok('{"ok": true}')

        with patch.object(self.client._session, "post", side_effect=fake_post):
            response = self.client.generate_detail("prompt", format="json", think=False)

        self.assertEqual(response.text, '{"ok": true}')
        self.assertEqual(len(calls), 2)
        self.assertNotIn("repeat_penalty", calls[0]["options"])
        self.assertEqual(calls[1]["options"]["repeat_penalty"], REPEAT_RETRY_PENALTY)

    def test_no_retry_when_disabled(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_post(url: str, json: dict[str, Any], timeout: Any) -> _Response:
            calls.append(json)
            return _repeat_error()

        with patch.object(self.client._session, "post", side_effect=fake_post):
            with self.assertRaises(OllamaError):
                self.client.generate_detail("prompt", retry_on_repeat=False)

        self.assertEqual(len(calls), 1)

    def test_other_500_is_not_retried(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_post(url: str, json: dict[str, Any], timeout: Any) -> _Response:
            calls.append(json)
            return _Response(500, {}, "model crashed")

        with patch.object(self.client._session, "post", side_effect=fake_post):
            with self.assertRaises(OllamaError):
                self.client.generate_detail("prompt")

        self.assertEqual(len(calls), 1)

    def test_explicit_penalty_disables_auto_retry(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_post(url: str, json: dict[str, Any], timeout: Any) -> _Response:
            calls.append(json)
            return _repeat_error()

        with patch.object(self.client._session, "post", side_effect=fake_post):
            with self.assertRaises(OllamaError):
                self.client.generate_detail("prompt", repeat_penalty=1.5)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["options"]["repeat_penalty"], 1.5)

    def test_generate_forwards_penalty(self) -> None:
        seen: list[dict[str, Any]] = []

        def fake_post(url: str, json: dict[str, Any], timeout: Any) -> _Response:
            seen.append(json)
            return _ok("hello")

        with patch.object(self.client._session, "post", side_effect=fake_post):
            text = self.client.generate("prompt", repeat_penalty=1.25)

        self.assertEqual(text, "hello")
        self.assertEqual(seen[0]["options"]["repeat_penalty"], 1.25)




class TestLocalConcurrencyGate(unittest.TestCase):
    """6GB 显存保护：本地生成默认串行，超出排队而不是并发 OOM。"""

    def test_queue_timeout_returns_clear_error(self) -> None:
        semaphore = threading.BoundedSemaphore(1)
        semaphore.acquire()  # 模拟另一个任务正在推理
        try:
            with patch.object(client_module, "_LOCAL_SEMAPHORE", semaphore), patch.object(
                client_module, "_QUEUE_TIMEOUT", 0.2
            ):
                client = OllamaClient()
                with self.assertRaises(OllamaError) as ctx:
                    client.generate("x")
            self.assertEqual(ctx.exception.code, "RATE_LIMITED")
            self.assertFalse(ctx.exception.retryable)
        finally:
            semaphore.release()

    def test_two_calls_never_overlap(self) -> None:
        semaphore = threading.BoundedSemaphore(1)
        state = {"active": 0, "max": 0}
        lock = threading.Lock()

        def fake_post(url: str, json: dict[str, Any], timeout: Any) -> _Response:
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.08)
            with lock:
                state["active"] -= 1
            return _ok("done")

        client = OllamaClient()
        with patch.object(client_module, "_LOCAL_SEMAPHORE", semaphore), patch.object(
            client_module, "_QUEUE_TIMEOUT", 5.0
        ), patch.object(client._session, "post", side_effect=fake_post):
            threads = [threading.Thread(target=client.generate, args=("p",)) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(state["max"], 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
