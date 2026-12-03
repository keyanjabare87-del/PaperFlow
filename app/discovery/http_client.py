"""统一 HTTP 客户端：超时、限流、429/5xx 指数退避、异常归一化。

设计要点
--------
1. **单一出口**：四个数据源只通过本模块发请求，重试与限流策略集中一处，
   避免各客户端各写一套（现有项目的教训：三套 PDF 解析、三套向量写入）。
2. **双后端**：优先使用 ``requests``（项目既有依赖，见 ``app/llm/client.py``）；
   若运行环境未安装 ``requests``，自动回退到标准库 ``urllib``，
   保证模块在最小环境下仍可自检与运行。行为（含异常语义）保持一致。
3. **不吞错误**：网络/限流失败统一抛 :class:`ApiError`，携带来源、状态码、
   是否可重试；由上层决定「跳过该源」还是「整体失败」。
4. **礼貌访问**：每实例一个最小请求间隔（按源配置），并遵守 ``Retry-After``。

不记录任何 API Key。
"""

from __future__ import annotations

import json
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Mapping

try:  # pragma: no cover - 取决于运行环境
    import requests

    HAS_REQUESTS = True
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]
    HAS_REQUESTS = False


class ApiError(RuntimeError):
    """数据源调用失败。

    Attributes:
        source: 来源名（semantic_scholar / openalex / arxiv / crossref）。
        status: HTTP 状态码；网络层错误为 None。
        retryable: 是否属于「重试可能成功」的错误（429/5xx/超时/连接失败）。
        url: 出错的请求地址（已剔除 query 中的敏感信息，本模块 query 不含密钥）。
    """

    def __init__(
        self,
        source: str,
        message: str,
        status: int | None = None,
        retryable: bool = False,
        url: str | None = None,
    ) -> None:
        super().__init__(f"[{source}] {message}")
        self.source = source
        self.message = message
        self.status = status
        self.retryable = retryable
        self.url = url

    @property
    def error_type(self) -> str:
        if self.status is not None:
            return f"HTTP{self.status}"
        return "NetworkError"


class _TransportError(Exception):
    """内部使用：连接/超时/解析等传输层错误。"""


@dataclass
class RequestStats:
    """客户端请求统计（用于结果报告中的可观测性）。"""

    requests_made: int = 0
    retries: int = 0
    rate_limit_hits: int = 0
    total_sleep_seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "requests_made": self.requests_made,
            "retries": self.retries,
            "rate_limit_hits": self.rate_limit_hits,
            "total_sleep_seconds": round(self.total_sleep_seconds, 2),
        }


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, str]:
    """剔除值为 None 的参数，并把其余值转成字符串（列表用逗号连接）。"""
    if not params:
        return {}
    cleaned: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            # 多数 API 用 "true"/"false" 而非 Python 的 True/False
            cleaned[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            joined = ",".join(str(item) for item in value if item is not None)
            if joined:
                cleaned[key] = joined
        else:
            text = str(value).strip()
            if text:
                cleaned[key] = text
    return cleaned


def _parse_retry_after(value: str | None) -> float | None:
    """解析 ``Retry-After``：支持秒数与 HTTP 日期两种格式。"""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        target = parsedate_to_datetime(value)
        if target is None:
            return None
        return max(0.0, target.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


@dataclass
class HttpClient:
    """带限流与退避的 JSON/文本 GET 客户端。

    每个数据源应持有**独立实例**，因为它们的最小请求间隔不同；
    共享实例会导致限流策略互相干扰。
    """

    #: 来源名，用于错误信息与统计
    source: str
    #: 单请求超时（秒）
    timeout: float = 20.0
    #: 最大重试次数（不含首次请求），用于 429/5xx
    max_retries: int = 3
    #: 网络层错误（超时/连接失败）的最大重试次数。
    #: 独立于 ``max_retries``：超时重试代价高（每次等满 timeout），
    #: 且通常意味着网络或服务不可达，多试几次收益很低。
    transport_retry_limit: int = 1
    #: 指数退避基数
    backoff_base: float = 1.6
    #: 单次退避上限（秒）
    backoff_cap: float = 30.0
    #: 两次请求之间的最小间隔（秒）
    min_interval: float = 1.0
    #: 回答体大小上限（字节）
    max_response_bytes: int = 12 * 1024 * 1024

    #: 固定请求头（由各源客户端补充 UA / Accept / 鉴权头）
    default_headers: dict[str, str] = field(default_factory=dict)

    stats: RequestStats = field(default_factory=RequestStats, init=False)
    _last_request_at: float = field(default=0.0, init=False, repr=False)
    _session: Any = field(default=None, init=False, repr=False)

    # ---------------------------- 公开方法 ---------------------------- #

    def get_json(self, url: str, params: Mapping[str, Any] | None = None) -> Any:
        """GET 并解析 JSON。解析失败抛 :class:`ApiError`（不可重试）。"""
        status, headers, text = self._get(url, params)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            snippet = text[:200].replace("\n", " ")
            raise ApiError(
                self.source,
                f"响应不是合法 JSON（{exc.msg}）；前 200 字符：{snippet!r}",
                status=status,
                retryable=False,
                url=url,
            ) from exc

    def get_text(self, url: str, params: Mapping[str, Any] | None = None) -> str:
        """GET 并返回原始文本（arXiv 使用 Atom XML）。"""
        _, _, text = self._get(url, params)
        return text

    # ---------------------------- 内部实现 ---------------------------- #

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            **self.default_headers,
        }
        if extra:
            headers.update({k: v for k, v in extra.items() if v})
        return headers

    def _throttle(self) -> None:
        """保证两次请求之间至少间隔 ``min_interval`` 秒。"""
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        remaining = self.min_interval - elapsed
        if self._last_request_at and remaining > 0:
            time.sleep(remaining)
            self.stats.total_sleep_seconds += remaining

    def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        time.sleep(seconds)
        self.stats.total_sleep_seconds += seconds

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        """计算第 ``attempt`` 次重试的等待时间：``max(Retry-After, 指数退避)`` + 抖动。"""
        exponential = self.backoff_base ** attempt
        base = min(exponential, self.backoff_cap)
        wait = max(base, retry_after or 0.0)
        wait = min(wait, self.backoff_cap)
        return wait + random.uniform(0, 0.3)

    def _get(
        self,
        url: str,
        params: Mapping[str, Any] | None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        """执行 GET，含重试循环。返回 ``(status, headers, text)``。"""
        clean = _clean_params(params)

        last_error: ApiError | None = None

        for attempt in range(self.max_retries + 1):
            self._throttle()
            self._last_request_at = time.monotonic()
            self.stats.requests_made += 1

            try:
                status, headers, text = self._send(url, clean, extra_headers)
            except _TransportError as exc:
                last_error = ApiError(
                    self.source,
                    f"网络错误：{exc}",
                    status=None,
                    retryable=True,
                    url=url,
                )
                if attempt >= self.max_retries or attempt >= self.transport_retry_limit:
                    raise last_error from exc
                wait = self._backoff(attempt + 1, None)
                self.stats.retries += 1
                self._sleep(wait)
                continue

            if 200 <= status < 300:
                return status, headers, text

            retry_after = _parse_retry_after(headers.get("Retry-After"))

            if status == 429:
                self.stats.rate_limit_hits += 1
                last_error = ApiError(
                    self.source,
                    "触发限流（HTTP 429）。"
                    + (
                        "已配置 API Key 时请确认额度；未配置时公共池极易限流。"
                        if self.source == "semantic_scholar"
                        else "请降低请求频率或稍后重试。"
                    ),
                    status=status,
                    retryable=True,
                    url=url,
                )
                if attempt >= self.max_retries:
                    raise last_error
                self.stats.retries += 1
                self._sleep(self._backoff(attempt + 1, retry_after))
                continue

            if 500 <= status < 600:
                last_error = ApiError(
                    self.source,
                    f"服务端错误（HTTP {status}）：{text[:160]!r}",
                    status=status,
                    retryable=True,
                    url=url,
                )
                if attempt >= self.max_retries:
                    raise last_error
                self.stats.retries += 1
                self._sleep(self._backoff(attempt + 1, retry_after))
                continue

            # 4xx（除 429）通常重试无意义：参数错、Key 失效、资源不存在
            hint = {
                400: "请求参数被拒绝，请检查检索条件是否符合该 API 语法",
                401: "鉴权失败，请检查 API Key 是否有效",
                403: "无权访问，可能是 Key 权限不足或被封禁",
                404: "资源不存在或接口路径变更",
            }.get(status, "")
            raise ApiError(
                self.source,
                f"HTTP {status} {hint}：{text[:200]!r}",
                status=status,
                retryable=False,
                url=url,
            )

        raise last_error or ApiError(self.source, "未知错误", retryable=False, url=url)

    def _send(
        self,
        url: str,
        params: dict[str, str],
        extra_headers: Mapping[str, str] | None,
    ) -> tuple[int, dict[str, str], str]:
        """实际发送请求；两种后端返回结构保持一致。"""
        headers = self._headers(extra_headers)
        if HAS_REQUESTS:
            return self._send_with_requests(url, params, headers)
        return self._send_with_urllib(url, params, headers)

    def _send_with_requests(
        self,
        url: str,
        params: dict[str, str],
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], str]:
        assert requests is not None

        if self._session is None:
            self._session = requests.Session()

        try:
            response = self._session.get(
                url,
                params=params or None,
                headers=headers,
                timeout=(min(10.0, self.timeout), self.timeout),
            )
        except requests.exceptions.Timeout as exc:
            raise _TransportError(f"请求超时（{self.timeout}s）") from exc
        except requests.exceptions.RequestException as exc:
            raise _TransportError(str(exc)) from exc

        raw = response.content or b""
        if len(raw) > self.max_response_bytes:
            raise ApiError(
                self.source,
                f"响应过大（>{self.max_response_bytes} 字节），已中止",
                status=response.status_code,
                retryable=False,
                url=url,
            )

        encoding = response.encoding or "utf-8"
        try:
            text = raw.decode(encoding, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")

        return response.status_code, {k: v for k, v in response.headers.items()}, text

    def _send_with_urllib(
        self,
        url: str,
        params: dict[str, str],
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], str]:
        full_url = url
        if params:
            separator = "&" if urllib.parse.urlparse(url).query else "?"
            full_url = f"{url}{separator}{urllib.parse.urlencode(params)}"

        request = urllib.request.Request(full_url, headers=headers, method="GET")

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read(self.max_response_bytes + 1)
                if len(raw) > self.max_response_bytes:
                    raise ApiError(
                        self.source,
                        f"响应过大（>{self.max_response_bytes} 字节），已中止",
                        status=response.status,
                        retryable=False,
                        url=url,
                    )
                return response.status, dict(response.headers), raw.decode(
                    "utf-8", errors="replace"
                )
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read(self.max_response_bytes)
            except OSError:
                pass
            return exc.code, dict(exc.headers or {}), raw.decode("utf-8", errors="replace")
        except (socket.timeout, TimeoutError) as exc:
            raise _TransportError(f"请求超时（{self.timeout}s）") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise _TransportError(f"请求超时（{self.timeout}s）") from exc
            raise _TransportError(str(reason)) from exc
        except OSError as exc:
            raise _TransportError(str(exc)) from exc

    # ---------------------------- 调试辅助 ---------------------------- #

    def describe(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "backend": "requests" if HAS_REQUESTS else "urllib",
            "min_interval": self.min_interval,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            **self.stats.as_dict(),
        }
