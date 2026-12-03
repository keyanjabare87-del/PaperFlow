"""PDF 文件有效性校验与哈希计算。

设计原则
--------
1. **零依赖可用**：结构性校验（魔数、EOF、xref、页对象）只用标准库完成，
   保证在未安装 PyMuPDF 的环境中仍能识别「下载到的是 HTML 错误页 / 截断文件」。
2. **有依赖则深检**：检测到 PyMuPDF（``fitz``）时，额外做权威校验
   （能否打开、页数、是否加密）。深检失败一律视为无效，不做「尽量宽容」处理——
   一个打不开的 PDF 进库只会让下游解析与向量化在一周后才暴露问题。
3. **只判定不修复**：不尝试修补 PDF，不重命名，不移动文件。校验器是纯函数式的只读者。

注意：扫描版 PDF（无文本层）是**有效 PDF**，不属于损坏。
``has_text`` 仅作为下游解析的提示（可能需要 OCR），不影响 ``valid`` 判定。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

#: 小于该字节数不可能是正常论文 PDF（用于拦截空响应与错误页）
MIN_BYTES = 200

#: 扫描页对象时的最大读取量（超过后放弃页数估算，不影响有效性判定）
MAX_SCAN_BYTES = 8 * 1024 * 1024

#: 尾部 EOF 标记的检查窗口
TAIL_WINDOW = 4096

_PDF_MAGIC = b"%PDF-"
_PAGE_OBJECT_RE = re.compile(rb"/Type\s*/Page(?![s\w])")

#: PyMuPDF 探测缓存："unset" 表示未探测；None 表示不可用；否则为模块对象
_FITZ: object = "unset"


def _get_fitz():
    """惰性探测 PyMuPDF，避免模块导入时强制依赖。"""
    global _FITZ
    if _FITZ == "unset":
        try:
            import fitz  # type: ignore

            _FITZ = fitz
        except ImportError:
            try:
                import pymupdf as fitz  # type: ignore

                _FITZ = fitz
            except ImportError:
                _FITZ = None
    return _FITZ


@dataclass
class PdfCheck:
    """校验结果。"""

    #: 是否为可用的 PDF
    valid: bool
    #: 无效原因（valid=True 时为空串）
    reason: str = ""
    #: 页数；无法确定时为 None
    pages: int | None = None
    #: 是否加密（需要密码才能读取）
    encrypted: bool = False
    #: 文件字节数
    size_bytes: int = 0
    #: 是否执行了 PyMuPDF 深检
    deep_checked: bool = False
    #: 首页文本字符数；仅深检时可得，None 表示未知
    text_chars: int | None = None

    @property
    def has_text(self) -> bool | None:
        """是否含文本层。None 表示未做深检、无法判断。"""
        if self.text_chars is None:
            return None
        return self.text_chars > 0


def compute_sha256(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    """计算文件 SHA256（分块读取，避免大文件占内存）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk_size), b""):
            digest.update(block)
    return digest.hexdigest()


def _structural_check(path: Path) -> PdfCheck:
    """不依赖第三方库的结构性校验。"""
    size = path.stat().st_size
    if size < MIN_BYTES:
        return PdfCheck(valid=False, reason=f"文件过小（{size} 字节），不是有效 PDF", size_bytes=size)

    with open(path, "rb") as handle:
        head = handle.read(2048)

    if not head.startswith(_PDF_MAGIC):
        # 常见情形：下载到了登录页 / 摘要页 / Cloudflare 拦截页
        stripped = head.lstrip()[:1]
        if stripped in (b"<", b"{"):
            hint = "返回的是 HTML/JSON 页面而非 PDF"
        else:
            hint = f"缺少 PDF 魔数（首字节 {head[:8]!r}）"
        return PdfCheck(valid=False, reason=hint, size_bytes=size)

    with open(path, "rb") as handle:
        handle.seek(max(0, size - TAIL_WINDOW))
        tail = handle.read(TAIL_WINDOW)

    if b"%%EOF" not in tail:
        return PdfCheck(valid=False, reason="缺少 %%EOF 结束标记，文件可能被截断", size_bytes=size)
    if b"startxref" not in tail:
        return PdfCheck(valid=False, reason="缺少 startxref，交叉引用表损坏", size_bytes=size)

    pages = _estimate_pages(path, size)

    return PdfCheck(valid=True, pages=pages, size_bytes=size)


def _estimate_pages(path: Path, size: int) -> int | None:
    """通过页对象计数估算页数（仅供初筛，深检时以 PyMuPDF 为准）。"""
    if size > MAX_SCAN_BYTES:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    count = len(_PAGE_OBJECT_RE.findall(data))
    return count or None


def _deep_check(path: Path, base: PdfCheck) -> PdfCheck:
    """PyMuPDF 深检：能否打开、页数、是否加密、首页文本量。"""
    module = _get_fitz()
    if module is None:
        return base

    document = None
    try:
        document = module.open(str(path))
        page_count = int(getattr(document, "page_count", 0) or 0)

        needs_pass = bool(getattr(document, "needs_pass", False)) or bool(
            getattr(document, "is_encrypted", False)
        )
        if needs_pass:
            return PdfCheck(
                valid=False,
                reason="PDF 已加密，需要密码才能读取",
                pages=page_count or None,
                encrypted=True,
                size_bytes=base.size_bytes,
                deep_checked=True,
            )

        if page_count <= 0:
            return PdfCheck(
                valid=False,
                reason="PDF 页数为 0",
                pages=0,
                size_bytes=base.size_bytes,
                deep_checked=True,
            )

        text_chars: int | None = None
        try:
            first_page = document.load_page(0)
            text_chars = len((first_page.get_text("text") or "").strip())
        except Exception:
            text_chars = None

        return PdfCheck(
            valid=True,
            pages=page_count,
            size_bytes=base.size_bytes,
            deep_checked=True,
            text_chars=text_chars,
        )
    except Exception as exc:
        return PdfCheck(
            valid=False,
            reason=f"PyMuPDF 无法打开：{type(exc).__name__}: {exc}"[:300],
            size_bytes=base.size_bytes,
            deep_checked=True,
        )
    finally:
        if document is not None:
            try:
                document.close()
            except Exception:
                pass


def validate_pdf(path: str | Path, deep: bool | None = None) -> PdfCheck:
    """校验 PDF 文件。

    Args:
        path: 待校验文件路径。
        deep: 是否执行 PyMuPDF 深检。None 表示「有 PyMuPDF 就深检」。

    Returns:
        :class:`PdfCheck`。``valid=True`` 不代表含文本层（扫描件也是有效 PDF）。
    """
    target = Path(path)

    if not target.exists():
        return PdfCheck(valid=False, reason="文件不存在")
    if not target.is_file():
        return PdfCheck(valid=False, reason="路径不是文件")

    base = _structural_check(target)
    if not base.valid:
        return base

    want_deep = (deep is None and _get_fitz() is not None) or bool(deep)
    if not want_deep:
        return base

    return _deep_check(target, base)


def is_pdf_magic(data: bytes) -> bool:
    """判断字节串是否以 PDF 魔数开头（流式下载时的早期拦截用）。"""
    return data[:5] == _PDF_MAGIC
