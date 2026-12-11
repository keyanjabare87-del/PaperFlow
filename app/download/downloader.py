"""PDF 流式下载器（严格合法获取）。

**合规边界（硬性约束，不提供开关）**
------------------------------------
1. 只允许 ``http`` / ``https``；拒绝 ``file:``、``ftp:``、``data:`` 等协议。
2. 拒绝已知侵权镜像站点（sci-hub / libgen / z-library 等），**不实现任何绕过付费墙、
   登录校验或访问控制的手段**；遇到 401/403/451 一律判定为 ``unavailable``，不重试、不变通。
3. 拒绝私网/环回地址，避免把第三方元数据里的 URL 当成内网探测入口（SSRF 防护）。
4. 遵守站点节奏：对 arXiv 等有明确间隔要求的域名自动限速。

**流式写入**：边下边写，不在内存里堆整个 PDF；同时用 ``Content-Length`` 与字节上限
双重约束，避免异常响应打爆磁盘；首块数据即校验 ``%PDF-`` 魔数，HTML 错误页立刻中止。
"""

from __future__ import annotations

import ipaddress
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from .pdf_validator import is_pdf_magic

try:  # pragma: no cover - 取决于运行环境
    import requests

    HAS_REQUESTS = True
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]
    HAS_REQUESTS = False

#: 已知侵权镜像站点关键字（命中即拒绝）。仅用于合规拦截，不代表穷举。
BLOCKED_HOST_KEYWORDS: tuple[str, ...] = (
    "sci-hub",
    "scihub",
    "libgen",
    "z-lib",
    "zlibrary",
    "bookfi",
    "booksc",
    "b-ok",
    "avaxhome",
)

#: 默认的域名级最小请求间隔（秒）。arXiv 明确要求请求间隔。
DEFAULT_HOST_INTERVALS: dict[str, float] = {
    "arxiv.org": 3.0,
    "export.arxiv.org": 3.0,
}

#: 分块大小
CHUNK_SIZE = 64 * 1024

#: 值得重试的错误类型
_RETRYABLE_KINDS = {"failed"}


class DownloadError(Exception):
    """下载失败。

    Attributes:
        kind: 语义分类——
            ``unavailable``：不该/不能下载（非 OA、链接失效、被访问控制拒绝、侵权站点）
            ``invalid_pdf``：拿到的不是可用 PDF（HTML 页面、损坏）
            ``failed``：临时性失败（5xx、超时、连接中断），可重试
        retryable: 是否值得重试（由 ``kind`` 与状态码推导）
        status: HTTP 状态码（若有）
        retry_after: 服务端要求的等待秒数（``Retry-After``），无则为 None
    """

    def __init__(
        self,
        kind: str,
        message: str,
        status: int | None = None,
        retryable: bool | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"[{kind}] {message}")
        self.kind = kind
        self.message = message
        self.status = status
        self.retryable = (kind in _RETRYABLE_KINDS) if retryable is None else retryable
        self.retry_after = retry_after


@dataclass
class DownloadOutcome:
    """一次成功下载的结果。"""

    url: str
    final_url: str
    path: Path
    bytes_written: int
    content_type: str | None
    status_code: int
    attempts: int
    elapsed_seconds: float

    def to_dict(self) -> dict[str, object]:
        return {
            "url": self.url,
            "final_url": self.final_url,
            "path": str(self.path),
            "bytes": self.bytes_written,
            "content_type": self.content_type,
            "status_code": self.status_code,
            "attempts": self.attempts,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


# --------------------------------------------------------------------------- #
# URL 合规检查与限速
# --------------------------------------------------------------------------- #

_HOST_LAST_CALL: dict[str, float] = {}
_HOST_LOCK = threading.Lock()


def _is_private_host(host: str) -> bool:
    """判断主机是否属于私网/环回/链路本地（SSRF 防护）。"""
    lowered = host.lower()
    if lowered in {"localhost", "localhost.localdomain", "ip6-localhost"}:
        return True
    if lowered.endswith(".local") or lowered.endswith(".internal"):
        return True

    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        return False  # 域名无法在字符串层面判定，交由 DNS/网络层

    return (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
    )


def _resolves_to_private(host: str) -> bool:
    """把域名解析成 IP 后再判一次私网（防"指向内网的域名"绕过）。

    :func:`_is_private_host` 只能判**字面量** IP 与 localhost/.local/.internal，
    对普通域名一律返回 False——攻击者用一个解析到 127.0.0.1 的域名即可绕过。

    解析失败时**放行**：离线或受限 DNS 环境下不能让所有下载直接失败，
    真正的连接失败由下载流程自己报。
    """
    import socket

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
        ):
            return True
    return False


def check_url_allowed(url: str) -> tuple[str, str]:
    """校验 URL 是否允许下载，返回 ``(scheme, host)``；不允许则抛 ``DownloadError``。"""
    if not url or not url.strip():
        raise DownloadError("unavailable", "PDF URL 为空")

    parsed = urllib.parse.urlparse(url.strip())

    if parsed.scheme not in {"http", "https"}:
        raise DownloadError(
            "unavailable", f"不支持的协议 {parsed.scheme!r}（只允许 http/https）"
        )

    host = (parsed.hostname or "").lower()
    if not host:
        raise DownloadError("unavailable", "URL 缺少主机名")

    for keyword in BLOCKED_HOST_KEYWORDS:
        if keyword in host:
            raise DownloadError(
                "unavailable", f"拒绝从非官方渠道获取：{host}（疑似侵权镜像站点）"
            )

    if _is_private_host(host):
        raise DownloadError("unavailable", f"拒绝访问私网/环回地址：{host}")

    if _resolves_to_private(host):
        raise DownloadError(
            "unavailable", f"拒绝访问解析到私网/环回地址的域名：{host}"
        )

    return parsed.scheme, host


def _throttle_host(host: str, interval: float) -> None:
    """同域名请求间隔控制（跨线程共享状态）。"""
    if interval <= 0:
        return

    with _HOST_LOCK:
        last = _HOST_LAST_CALL.get(host, 0.0)

    now = time.monotonic()
    wait = interval - (now - last)
    if last and wait > 0:
        time.sleep(wait)

    with _HOST_LOCK:
        _HOST_LAST_CALL[host] = time.monotonic()


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# 下载器
# --------------------------------------------------------------------------- #


@dataclass
class PdfDownloader:
    """把 PDF 下载到指定临时路径。

    调用方负责：目标目录、最终命名、校验、哈希与入库。
    本类只负责「把字节安全地取下来」。
    """

    #: 连接超时（秒）
    connect_timeout: float = 15.0
    #: 读取超时（秒）；大文件单次读取的等待上限
    read_timeout: float = 90.0
    #: 单文件最大字节数
    max_bytes: int = 200 * 1024 * 1024
    #: 最大重试次数（仅针对可重试错误）
    max_retries: int = 2
    #: 退避基数与上限
    backoff_base: float = 1.8
    backoff_cap: float = 30.0
    #: User-Agent（各站点要求可识别的 UA）
    user_agent: str = "PaperFlow/0.1 (paper-download)"
    #: 额外请求头
    headers: Mapping[str, str] = field(default_factory=dict)
    #: 域名级最小请求间隔
    host_intervals: Mapping[str, float] = field(
        default_factory=lambda: dict(DEFAULT_HOST_INTERVALS)
    )

    # ---------------------------- 公开接口 ---------------------------- #

    def download(self, url: str, dest_path: str | Path) -> DownloadOutcome:
        """下载到 ``dest_path``；失败时清理残留文件并抛 :class:`DownloadError`。"""
        _, host = check_url_allowed(url)

        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        interval = self.host_intervals.get(host, 0.0)
        last_error: DownloadError | None = None
        started = time.monotonic()

        for attempt in range(self.max_retries + 1):
            _throttle_host(host, interval)
            try:
                outcome = self._attempt(url, target, attempt + 1)
                outcome.elapsed_seconds = time.monotonic() - started
                return outcome
            except DownloadError as exc:
                last_error = exc
                self._cleanup(target)
                if not exc.retryable or attempt >= self.max_retries:
                    raise
                self._sleep(self._backoff(attempt + 1, exc.retry_after))
            except Exception as exc:  # 未预期异常：包装为可重试失败
                last_error = DownloadError("failed", f"{type(exc).__name__}: {exc}")
                self._cleanup(target)
                if attempt >= self.max_retries:
                    raise last_error from exc
                self._sleep(self._backoff(attempt + 1, None))

        raise last_error or DownloadError("failed", "未知错误")

    # ---------------------------- 内部实现 ---------------------------- #

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        base = min(self.backoff_base ** attempt, self.backoff_cap)
        return min(max(base, retry_after or 0.0), self.backoff_cap) + random.uniform(0, 0.3)

    @staticmethod
    def _sleep(seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)

    @staticmethod
    def _cleanup(path: Path) -> None:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass

    def _attempt(self, url: str, target: Path, attempt: int) -> DownloadOutcome:
        if HAS_REQUESTS:
            return self._attempt_requests(url, target, attempt)
        return self._attempt_urllib(url, target, attempt)

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/pdf,*/*;q=0.8",
            "Accept-Encoding": "identity",
        }
        headers.update({k: v for k, v in self.headers.items() if v})
        return headers

    def _attempt_requests(self, url: str, target: Path, attempt: int) -> DownloadOutcome:
        assert requests is not None

        try:
            response = requests.get(
                url,
                headers=self._request_headers(),
                timeout=(self.connect_timeout, self.read_timeout),
                stream=True,
                allow_redirects=True,
            )
        except requests.exceptions.Timeout as exc:
            raise DownloadError(
                "failed", f"请求超时（{self.read_timeout}s）", retryable=True
            ) from exc
        except requests.exceptions.SSLError as exc:
            # 证书校验失败通常是环境/中间人拦截，重试不会自愈
            raise DownloadError(
                "failed",
                f"TLS 证书校验失败：{exc}（网络拦截或缺少 CA 证书，重试无益）",
                retryable=False,
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise DownloadError("failed", f"连接失败：{exc}", retryable=True) from exc

        try:
            self._raise_for_status(response.status_code, dict(response.headers))

            declared = self._declared_length(response.headers.get("Content-Length"))
            content_type = response.headers.get("Content-Type")

            written = 0
            first_chunk = True
            with open(target, "wb") as handle:
                for chunk in response.iter_content(CHUNK_SIZE):
                    if not chunk:
                        continue
                    if first_chunk:
                        self._check_magic(chunk, target)
                        first_chunk = False
                    written = self._write_chunk(handle, chunk, written)

            self._verify_length(declared, written)

            return DownloadOutcome(
                url=url,
                final_url=str(response.url),
                path=target,
                bytes_written=written,
                content_type=content_type,
                status_code=response.status_code,
                attempts=attempt,
                elapsed_seconds=0.0,
            )
        finally:
            try:
                response.close()
            except Exception:
                pass

    def _attempt_urllib(self, url: str, target: Path, attempt: int) -> DownloadOutcome:
        request = urllib.request.Request(url, headers=self._request_headers(), method="GET")

        try:
            response = urllib.request.urlopen(request, timeout=self.read_timeout)
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read(512)
            except OSError:
                pass
            self._raise_for_status(exc.code, dict(exc.headers or {}), body)
            raise  # 不可达，仅供类型收敛
        except (socket.timeout, TimeoutError) as exc:
            raise DownloadError(
                "failed", f"请求超时（{self.read_timeout}s）", retryable=True
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise DownloadError(
                    "failed", f"请求超时（{self.read_timeout}s）", retryable=True
                ) from exc
            text = str(reason)
            if isinstance(reason, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in text:
                # 证书问题重试无意义（中间人拦截 / 环境缺少 CA 证书）
                raise DownloadError(
                    "failed",
                    f"TLS 证书校验失败：{text}（网络拦截或缺少 CA 证书，重试无益）",
                    retryable=False,
                ) from exc
            raise DownloadError("failed", f"连接失败：{reason}", retryable=True) from exc

        try:
            headers = dict(response.headers or {})
            declared = self._declared_length(headers.get("Content-Length"))
            content_type = headers.get("Content-Type")

            written = 0
            first_chunk = True
            with open(target, "wb") as handle:
                while True:
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    if first_chunk:
                        self._check_magic(chunk, target)
                        first_chunk = False
                    written = self._write_chunk(handle, chunk, written)

            self._verify_length(declared, written)

            final_url = response.geturl() if hasattr(response, "geturl") else url
            return DownloadOutcome(
                url=url,
                final_url=str(final_url),
                path=target,
                bytes_written=written,
                content_type=content_type,
                status_code=getattr(response, "status", 200) or 200,
                attempts=attempt,
                elapsed_seconds=0.0,
            )
        finally:
            try:
                response.close()
            except Exception:
                pass

    @staticmethod
    def _check_magic(chunk: bytes, target: Path) -> None:
        """首块数据必须是 PDF 魔数，否则立即中止（典型情形：拿到登录页/摘要页）。"""
        if not is_pdf_magic(chunk):
            hint = "HTML/JSON 页面" if chunk.lstrip()[:1] in (b"<", b"{") else "非 PDF 内容"
            raise DownloadError(
                "invalid_pdf",
                f"响应不是 PDF（首个数据块为{hint}）：{target.name}",
                retryable=False,
            )

    def _write_chunk(self, handle, chunk: bytes, written: int) -> int:
        total = written + len(chunk)
        if total > self.max_bytes:
            raise DownloadError(
                "failed",
                f"文件超过大小上限（{self.max_bytes} 字节），已中止",
                retryable=False,
            )
        handle.write(chunk)
        return total

    def _declared_length(self, raw: str | None) -> int | None:
        if not raw:
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        if value > self.max_bytes:
            raise DownloadError(
                "failed",
                f"声明大小 {value} 字节超过上限 {self.max_bytes}",
                retryable=False,
            )
        return value

    @staticmethod
    def _verify_length(declared: int | None, written: int) -> None:
        if written == 0:
            raise DownloadError("failed", "响应体为空", retryable=True)
        if declared is not None and written != declared:
            raise DownloadError(
                "failed",
                f"下载不完整：声明 {declared} 字节，实收 {written} 字节",
                retryable=True,
            )

    @staticmethod
    def _raise_for_status(
        status: int,
        headers: Mapping[str, str],
        body: bytes = b"",
    ) -> None:
        """把 HTTP 状态映射为语义化错误。

        合规要点：401/403/451 属「访问控制/法务限制」，判定为 ``unavailable`` 且**不重试**。
        """
        if 200 <= status < 300:
            return

        snippet = f"：{body[:120]!r}" if body else ""

        if status in (401, 403):
            raise DownloadError(
                "unavailable",
                f"访问被拒绝（HTTP {status}），可能需登录或订阅；不尝试绕过{snippet}",
                status=status,
                retryable=False,
            )
        if status == 451:
            raise DownloadError(
                "unavailable",
                f"因法律原因不可获取（HTTP 451）{snippet}",
                status=status,
                retryable=False,
            )
        if status in (404, 410):
            raise DownloadError(
                "unavailable",
                f"链接已失效（HTTP {status}）{snippet}",
                status=status,
                retryable=False,
            )
        if status == 429:
            raise DownloadError(
                "failed",
                "触发限流（HTTP 429），稍后重试",
                status=status,
                retryable=True,
                retry_after=_parse_retry_after(headers.get("Retry-After")),
            )
        if 500 <= status < 600:
            raise DownloadError(
                "failed",
                f"服务端错误（HTTP {status}）{snippet}",
                status=status,
                retryable=True,
            )
        raise DownloadError("failed", f"HTTP {status}{snippet}", status=status, retryable=False)
