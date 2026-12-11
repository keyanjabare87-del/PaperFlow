"""Ollama 生成客户端（对 `/api/generate` 的最小封装）。

设计约束
--------
1. **向后兼容**：`generate(prompt)` 的行为与签名保持不变，既有调用方
   （`app/graph/nodes.py`、`app/analysis/paper_analyzer.py`）无需改动。
2. **结构化输出支持**：新增可选的 ``format`` / ``think`` / ``num_predict`` 参数，
   用于让 Qwen3 输出稳定 JSON 并关闭思维链（思维链会污染 JSON 解析）。
3. **失败语义清晰**：HTTP 错误与模型侧错误都抛 :class:`OllamaError`，
   携带是否可重试，由调用方决定重试策略。
4. **不隐藏截断**：``done_reason == "length"`` 说明输出被截断，
   通过 :class:`OllamaResponse.truncated` 暴露，避免把半截 JSON 当成模型乱答。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import os
import threading
import time
from contextlib import contextmanager

import requests

from app.llm import concurrency
from app.llm.base import LLMError


#: Ollama 检测到输出陷入重复循环时主动中止，错误文本固定包含该片段。
#: 实测：qwen3:4b 在 temperature=0 的结构化 JSON 任务上会稳定触发
#: （例如对一篇综述做分类），此时 HTTP 状态为 500。
REPEAT_LIMIT_MARK = "token repeat limit"

#: 打断重复循环所用的重复惩罚。默认值 1.1 实测无法打断该循环。
REPEAT_RETRY_PENALTY = 1.3

#: 估算 prompt token 用的字符/token 比（实测 qwen3:4b 中英混合约 3.4）。
CHARS_PER_TOKEN = 3.4
#: 未显式设置 ``num_ctx`` 时用于守卫的上下文预算（实测 Ollama 服务端默认 ≈8192）。
DEFAULT_CONTEXT_TOKENS = 8192
#: 守卫余量：估算值超过预算的这个比例就拒绝，避免"刚好超一点"被静默截断。
CONTEXT_GUARD_RATIO = 0.95


# --------------------------------------------------------------------------- #
# 本地并发闸门（6GB 显存保护）
# --------------------------------------------------------------------------- #
# 实现已提取到 app.llm.concurrency，让 ChatOllama（Agent / Memory / 旧 RAG 链路）
# 能与 OllamaClient 共享**同一把**信号量——否则两条链路各自推理会并发 OOM。
# 这里保留模块级名字作为薄适配：tests/test_llm_client.py 用 patch.object 覆盖它们。
_LOCAL_SLOTS = concurrency.LOCAL_SLOTS
_QUEUE_TIMEOUT = concurrency.QUEUE_TIMEOUT
_LOCAL_SEMAPHORE = concurrency.SEMAPHORE


@contextmanager
def _local_slot():
    """获取本地生成槽位；超时抛可读错误（不静默失败）。"""
    with concurrency.local_slot(semaphore=_LOCAL_SEMAPHORE, timeout=_QUEUE_TIMEOUT):
        yield


class OllamaError(LLMError):
    """Ollama 调用失败。

    继承统一 :class:`~app.llm.base.LLMError`：既有 ``except OllamaError`` 不受影响，
    新增代码可以按 ``code`` 统一处理。
    """

    def __init__(
        self,
        message: str,
        retryable: bool = True,
        status: int | None = None,
        code: str = "UPSTREAM_ERROR",
    ) -> None:
        super().__init__(
            message,
            code=code,  # type: ignore[arg-type]
            retryable=retryable,
            status=status,
            provider="ollama",
        )


@dataclass
class OllamaResponse:
    """一次生成的完整结果（比裸字符串多一些诊断信息）。"""

    text: str
    model: str
    done_reason: str | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    total_duration_ns: int | None = None

    @property
    def truncated(self) -> bool:
        """输出是否因长度上限被截断。"""
        return (self.done_reason or "").lower() == "length"


class OllamaClient:
    """Ollama 生成客户端（含连接复用与驻留参数）。

    Phase 4 延迟优化（RTX 3060 Laptop 6GB 实测调参）：

    - **keep_alive**：默认 ``60m``。实测模型冷加载 7.3s、卸载后首查 4.3s；
      qwen3:4b(Q4) ≈2.7GB + nomic ≈0.3GB + 8k KV ≈0.8GB，双模型常驻 <4GB，
      6GB 显存可容纳，因此驻留远优于默认 5 分钟后卸载。
      设 ``PAPERFLOW_OLLAMA_KEEP_ALIVE=``（空串）可禁用该参数、回退服务端默认。
    - **num_ctx**：默认**不设置**（交给服务端默认）。实测服务端默认 ≈8192：
      32k 字符输入时 prompt_eval=8743，而 64k 字符时 prompt_eval=8194（**更低**），
      证明超限输入被**静默截断**——模型基于被砍掉一半的提示词作答，输出偏离 schema
      或直接幻觉，而调用方看到的是"模型答错了"。
      因此本类在请求前做**输入长度守卫**：估算超预算就抛 ``BAD_REQUEST``，
      宁可明确报错也不要静默截断。如需更大窗口可设 ``PAPERFLOW_OLLAMA_NUM_CTX``
      （同时改变请求参数与守卫预算），或只调守卫预算用
      ``PAPERFLOW_OLLAMA_CONTEXT_TOKENS``。
    - **连接复用**：每客户端一个 ``requests.Session``，本地回环省去每次 TCP 握手。
    """

    def __init__(
            self,
            model: str | None = None,
            base_url: str = "http://localhost:11434",
            timeout: float = 300.0,
            tier: str = "medium",
            config_id: str | None = None,
        ):
            import os

            from app.llm.router import get_router

            # 模型名单一来源 = ModelRouter（Phase 5）；显式传参仍可覆盖
            self.tier = tier
            self.model = model or get_router().resolve(tier).model
            self.base_url = base_url.rstrip("/")
            self.timeout = timeout
            # 多模型层：标识来源，便于用量账本与缓存签名区分（不含密钥）
            self.provider = "ollama"
            self.config_id = config_id
            # 会话级驻留参数：None 表示不随请求发送（交给服务端默认）
            keep_alive = os.environ.get("PAPERFLOW_OLLAMA_KEEP_ALIVE", "60m").strip()
            self.keep_alive: str | None = keep_alive or None
            num_ctx = os.environ.get("PAPERFLOW_OLLAMA_NUM_CTX", "").strip()
            self.num_ctx: int | None = int(num_ctx) if num_ctx.isdigit() else None
            # 输入长度守卫的预算：显式 num_ctx 优先，其次独立覆盖，最后按服务端默认估算
            budget = os.environ.get("PAPERFLOW_OLLAMA_CONTEXT_TOKENS", "").strip()
            self.context_budget: int = (
                int(budget)
                if budget.isdigit() and int(budget) > 0
                else (self.num_ctx or DEFAULT_CONTEXT_TOKENS)
            )
            # 连接复用：Session 的连接池线程安全性对本项目的低并发足够
            self._session = requests.Session()

    def generate(
        self,
        prompt: str,
        *,
        format: str | None = None,
        think: bool | None = None,
        num_predict: int | None = None,
        temperature: float = 0.2,
        timeout: float | None = None,
        repeat_penalty: float | None = None,
    ) -> str:
        """生成文本。

        Args:
            prompt: 提示词。
            format: 置为 ``"json"`` 时要求模型输出合法 JSON（Ollama 约束解码）。
            think: Qwen3 是否输出思维链；``False`` 可避免 ``...`` 污染 JSON。
                None 表示不传递该字段（兼容不支持该参数的服务端）。
            num_predict: 输出 token 上限；过小会导致 JSON 被截断。
            temperature: 采样温度。
            timeout: 覆盖实例默认超时（秒）。
        """
        return self.generate_detail(
            prompt,
            format=format,
            think=think,
            num_predict=num_predict,
            temperature=temperature,
            timeout=timeout,
            repeat_penalty=repeat_penalty,
        ).text

    def _guard_prompt_length(self, prompt: str) -> None:
        """拒绝可能超出上下文窗口的输入（避免 Ollama 静默截断）。

        Ollama 在输入超 ``num_ctx`` 时**不返回任何标志**：``OllamaResponse`` 只有
        输出侧截断标志（``done_reason=length``）。实测 64k 字符输入时
        ``prompt_eval=8194``，低于 32k 字符时的 8743——证明输入被截断，
        而模型基于残缺提示词作答，输出偏离 schema 或幻觉，调用方无从察觉。

        因此在**请求前**按字符数估算并拒绝：宁可明确报错，也不要静默降级。
        """
        estimated = len(prompt or "") / CHARS_PER_TOKEN
        limit = self.context_budget * CONTEXT_GUARD_RATIO
        if estimated > limit:
            raise OllamaError(
                f"输入超上下文上限：估算 {estimated:.0f} token > {limit:.0f}"
                f"（预算 {self.context_budget} token）。"
                "请缩短输入，或调大 PAPERFLOW_OLLAMA_NUM_CTX / "
                "PAPERFLOW_OLLAMA_CONTEXT_TOKENS",
                retryable=False,
                code="BAD_REQUEST",
            )

    def generate_detail(
        self,
        prompt: str,
        *,
        format: str | None = None,
        think: bool | None = None,
        num_predict: int | None = None,
        temperature: float = 0.2,
        timeout: float | None = None,
        repeat_penalty: float | None = None,
        retry_on_repeat: bool = True,
    ) -> OllamaResponse:
        """同 :meth:`generate`，但返回带诊断信息的结果对象。

        Args:
            repeat_penalty: 采样重复惩罚。None 表示不传，由服务端默认值决定。
            retry_on_repeat: 当服务端因"输出重复循环"中止时，是否自动用更高的
                重复惩罚重试一次。**这是服务端采样问题，不该让每个业务模块
                各自处理**：分类、结构化抽取、意图解析都会遇到。
        """
        url = f"{self.base_url}/api/generate"
        wall_started = time.perf_counter()

        self._guard_prompt_length(prompt)

        def build_payload(penalty: float | None) -> dict[str, Any]:
            options: dict[str, Any] = {"temperature": temperature}
            if num_predict is not None:
                options["num_predict"] = int(num_predict)
            if penalty is not None:
                options["repeat_penalty"] = float(penalty)

            payload: dict[str, Any] = {
                "model": self.model,
                "prompt": prompt,
                "stream": False,
                "options": options,
            }
            if format:
                payload["format"] = format
            if think is not None:
                payload["think"] = bool(think)
            if self.keep_alive:
                # 模型驻留：避免默认 5 分钟空闲后卸载导致的 4–7s 冷加载
                payload["keep_alive"] = self.keep_alive
            if self.num_ctx:
                options["num_ctx"] = self.num_ctx
            return payload

        try:
            response = self._post(url, build_payload(repeat_penalty), timeout)
            self._record_usage(response, wall_started)
            return response
        except OllamaError as exc:
            if (
                retry_on_repeat
                and repeat_penalty is None
                and REPEAT_LIMIT_MARK in (exc.message or "")
            ):
                # 首次尝试因服务端"重复循环"中止：先记失败用量，再重试。
                # 此前重试写在 except 块内且没有自己的异常处理——重试再失败时
                # 末尾的 _record_usage_error 不会执行，失败调用漏记 usage.jsonl。
                self._record_usage_error(wall_started)
                retry_started = time.perf_counter()
                try:
                    response = self._post(url, build_payload(REPEAT_RETRY_PENALTY), timeout)
                except OllamaError:
                    self._record_usage_error(retry_started)
                    raise
                self._record_usage(response, retry_started, cache_hit=False, note="repeat-retry")
                return response
            self._record_usage_error(wall_started)
            raise

    def _record_usage(
        self,
        response: OllamaResponse,
        started: float,
        *,
        cache_hit: bool = False,
        note: str = "",
    ) -> None:
        """Phase 5：把一次真实推理计入统一用量账本（失败不阻塞业务）。"""
        try:
            from app.llm.usage import tracker

            tracker.record(
                model=response.model or self.model,
                prompt_tokens=response.prompt_tokens,
                output_tokens=response.output_tokens,
                duration_s=time.perf_counter() - started,
                cache_hit=cache_hit,
                provider=self.provider,
                config_id=self.config_id,
                resources={"tier": self.tier, **({"note": note} if note else {})},
            )
        except Exception:
            pass

    def _record_usage_error(self, started: float) -> None:
        try:
            from app.llm.usage import tracker

            tracker.record(
                model=self.model,
                prompt_tokens=None,
                output_tokens=None,
                duration_s=time.perf_counter() - started,
                provider=self.provider,
                config_id=self.config_id,
                resources={"tier": self.tier, "error": True},
            )
        except Exception:
            pass

    def _post(
        self,
        url: str,
        payload: dict[str, Any],
        timeout: float | None,
    ) -> OllamaResponse:
        """发送一次生成请求并归一化错误。"""
        result = self._send(url, payload, timeout)
        if "response" not in result:
            raise OllamaError(f"Ollama 响应缺少 response 字段：{str(result)[:200]}")

        return OllamaResponse(
            text=result.get("response") or "",
            model=result.get("model") or self.model,
            done_reason=result.get("done_reason"),
            prompt_tokens=result.get("prompt_eval_count"),
            output_tokens=result.get("eval_count"),
            total_duration_ns=result.get("total_duration"),
        )

    # ---------------------------- 对话形态（多模型层新增） ---------------------------- #

    def chat_detail(
        self,
        messages: list[dict[str, Any]],
        *,
        format: str | None = None,
        think: bool | None = None,
        num_predict: int | None = None,
        temperature: float = 0.2,
        timeout: float | None = None,
    ) -> OllamaResponse:
        """``/api/chat`` 调用（messages 形态）。

        与 :meth:`generate_detail` 共用同一 Session 与错误归一化逻辑；
        不参与 repeat-retry（该防护针对 generate 的 JSON 抽取场景）。
        """
        options: dict[str, Any] = {"temperature": temperature}
        if num_predict is not None:
            options["num_predict"] = int(num_predict)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": options,
        }
        if format:
            payload["format"] = format
        if think is not None:
            payload["think"] = bool(think)
        if self.keep_alive:
            payload["keep_alive"] = self.keep_alive
        if self.num_ctx:
            options["num_ctx"] = self.num_ctx

        wall_started = time.perf_counter()
        try:
            result = self._send(f"{self.base_url}/api/chat", payload, timeout)
        except OllamaError:
            self._record_usage_error(wall_started)
            raise

        message = result.get("message") or {}
        response = OllamaResponse(
            text=message.get("content") or "",
            model=result.get("model") or self.model,
            done_reason=result.get("done_reason"),
            prompt_tokens=result.get("prompt_eval_count"),
            output_tokens=result.get("eval_count"),
            total_duration_ns=result.get("total_duration"),
        )
        self._record_usage(response, wall_started)
        return response

    def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        return self.chat_detail(messages, **kwargs).text

    def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        format: str | None = None,
        think: bool | None = None,
        num_predict: int | None = None,
        temperature: float = 0.2,
        timeout: float | None = None,
    ) -> Any:
        """流式对话：逐块产出文本增量（生成器）。

        错误在首个迭代时抛出；调用方需自行处理 ``OllamaError``。
        """
        options: dict[str, Any] = {"temperature": temperature}
        if num_predict is not None:
            options["num_predict"] = int(num_predict)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "options": options,
        }
        if format:
            payload["format"] = format
        if think is not None:
            payload["think"] = bool(think)
        if self.keep_alive:
            payload["keep_alive"] = self.keep_alive
        if self.num_ctx:
            options["num_ctx"] = self.num_ctx

        def _iter() -> Any:
            import json as _json

            # 流式请求在整个迭代期间占用本地生成槽位（GPU 仍在推理）
            with _local_slot():
                try:
                    response = self._session.post(
                        f"{self.base_url}/api/chat",
                        json=payload,
                        timeout=timeout if timeout is not None else self.timeout,
                        stream=True,
                    )
                except requests.exceptions.Timeout as exc:
                    raise OllamaError(
                        "Ollama 流式请求超时", retryable=True, code="TIMEOUT"
                    ) from exc
                except requests.exceptions.RequestException as exc:
                    raise OllamaError(
                        f"无法连接 Ollama（{self.base_url}）：{exc}",
                        retryable=True,
                        code="NETWORK_ERROR",
                    ) from exc

                if response.status_code != 200:
                    raise OllamaError(
                        f"Ollama 返回 HTTP {response.status_code}：{response.text[:200]}",
                        retryable=response.status_code >= 500,
                        status=response.status_code,
                    )

                try:
                    for line in response.iter_lines():
                        if not line:
                            continue
                        try:
                            chunk = _json.loads(line)
                        except ValueError:
                            continue
                        piece = (chunk.get("message") or {}).get("content") or ""
                        if piece:
                            yield piece
                        if chunk.get("done"):
                            break
                finally:
                    response.close()

        return _iter()

    def _send(
        self,
        url: str,
        payload: dict[str, Any],
        timeout: float | None,
    ) -> dict[str, Any]:
        """发送请求并返回解析后的 JSON dict，统一映射错误码。"""
        try:
            with _local_slot():
                response = self._session.post(
                    url,
                    json=payload,
                    timeout=timeout if timeout is not None else self.timeout,
                )
        except requests.exceptions.Timeout as exc:
            raise OllamaError(
                f"Ollama 请求超时（{timeout or self.timeout}s）",
                retryable=True,
                code="TIMEOUT",
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise OllamaError(
                f"无法连接 Ollama（{self.base_url}）：{exc}",
                retryable=True,
                code="NETWORK_ERROR",
            ) from exc

        if response.status_code != 200:
            status = response.status_code
            if status in (401, 403):
                code, retryable = "AUTH_FAILED", False
            elif status == 404:
                code, retryable = "MODEL_NOT_FOUND", False
            elif status == 429:
                code, retryable = "RATE_LIMITED", True
            elif 400 <= status < 500:
                code, retryable = "BAD_REQUEST", False
            else:
                code, retryable = "UPSTREAM_ERROR", True
            raise OllamaError(
                f"Ollama 返回 HTTP {status}：{response.text[:200]}",
                retryable=retryable,
                status=status,
                code=code,
            )

        try:
            return response.json()
        except ValueError as exc:
            raise OllamaError(f"Ollama 响应不是合法 JSON：{response.text[:200]}") from exc

    def is_available(self, timeout: float = 3.0, model: str | None = None) -> bool:
        """探测服务是否在线（用于批量任务前的前置检查，不消耗模型算力）。

        Args:
            timeout: 探测超时（秒）。
            model: 需要确认已拉取的模型名；None 表示只检查服务在线。
                传入时会核对 ``/api/tags`` 返回的模型列表——
                只查 HTTP 200 的话，Ollama 在线但模型未拉取时 health 仍报 "ok"，
                而所有推理都会失败（用户困惑，且 /llm/preflight 需手动调用）。
        """
        try:
            response = self._session.get(f"{self.base_url}/api/tags", timeout=timeout)
        except requests.exceptions.RequestException:
            return False
        if response.status_code != 200:
            return False
        if not model:
            return True
        try:
            payload = response.json() or {}
        except ValueError:
            return False
        names = {
            str(item.get("name") or "")
            for item in (payload.get("models") or [])
            if isinstance(item, dict)
        }
        return model in names or f"{model}:latest" in names
