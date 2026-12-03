"""PDF 解析：把论文拆成「标题 / 作者 / 摘要 / 章节 / 参考文献 / 页码」。

复用而非重造
------------
- **页级文本**：直接调用既有 ``app/rag/pdf_loader.load_pdf``。
  本模块**不实现第四个文本提取器**（项目已有三处同类实现，是审计中的已知债务）。
- **基础元数据**：复用 ``PaperIngestionService._extract_metadata``
  （标题/作者/年份/摘要的既有启发式）。本模块在其之上补「结构、页码锚点、参考文献」。
- 新增能力仅三项：章节切分、参考文献切分、OCR 扩展接口。

页码锚点
--------
所有章节与证据都保留 **PDF 原始页码（1-based）**，不做重排。
供 LLM 引用页码、供校验器回查原文。

OCR 扩展接口
------------
扫描版 PDF 无文本层时，本模块**不内置 OCR**，只定义 :class:`OcrEngine` 协议：
实现该协议并通过 ``ocr_engine=`` 传入即可接入（如 PaddleOCR / Tesseract）。
未提供引擎时，结果标记 ``needs_ocr=True`` 并列出空白页，不静默失败。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol, runtime_checkable

from .schemas import ParsedPaper, Section

#: 解析器标识（写入结果，便于回溯是哪一版逻辑产生的数据）
PARSER_ID = "paperflow.pdf_parser/v1"

#: 单章节正文上限（字符）。超出会截断并标记 ``truncated``，避免落盘文件与提示词无限膨胀
MAX_SECTION_CHARS = 20000

#: 参考文献条目上限与单条长度上限
MAX_REFERENCES = 300
MAX_REFERENCE_CHARS = 500

#: 强标题词（几乎不可能是正文或图注，可独立成为章节标题）
_STRONG_HEADINGS: frozenset[str] = frozenset(
    {
        "abstract",
        "introduction",
        "related work",
        "related works",
        "background",
        "preliminaries",
        "experiments",
        "experimental setup",
        "experiment setup",
        "conclusion",
        "conclusions",
        "conclusion and future work",
        "future work",
        "limitations",
        "acknowledgments",
        "acknowledgements",
        "references",
        "appendix",
        "ablation study",
        "methodology",
    }
)

#: 弱标题词：既是常见章节名，也是正文/图注里的普通词（"Model"、"Results"）。
#: 只有同时满足字号与排版条件时才认定为标题——否则 CVPR 论文里满页的
#: 图注 "Model" 会被切成几十个伪章节。
_WEAK_HEADINGS: frozenset[str] = frozenset(
    {
        "method",
        "methods",
        "approach",
        "proposed method",
        "proposed approach",
        "model",
        "model architecture",
        "evaluation",
        "results",
        "results and discussion",
        "analysis",
        "discussion",
    }
)

_KNOWN_HEADINGS: frozenset[str] = _STRONG_HEADINGS | _WEAK_HEADINGS

#: 出现在标题行即判定为非标题的字符（表格符号、脚注标记、引用编号）
_NON_HEADING_CHARS = ("+", "|", "*", "†", "‡", "§", "=", "%")

#: 章节编号首段的最大值（超过它基本是表格数值，如 "96.5. ConvNeXt [48]"）
MAX_SECTION_NUMBER = 30


#: 编号章节：``1 Introduction`` / ``2.1 Method`` / ``3.2.1 Details``
_NUMBERED_HEADING_RE = re.compile(r"^(?P<num>\d{1,2}(?:\.\d{1,2}){0,2})\.?\s+(?P<title>\S.{1,80})$")

#: 只有编号、没有标题的行（NeurIPS 等版式把编号放在左侧独立行）
_BARE_NUMBER_RE = re.compile(r"^(?P<num>\d{1,2}(?:\.\d{1,2}){0,2})\.?$")

#: 参考文献条目起始：``[1]`` 或 ``1.``
_REF_ENTRY_RE = re.compile(r"(?:^|\n)\s*(?:\[\d{1,3}\]|\d{1,3}\.)\s+")

#: 明显不是标题的行（含这些标记的行直接排除）
_NON_HEADING_MARKERS = ("@", "http://", "https://", "doi:", "arxiv:", "figure", "table", "algorithm")


@runtime_checkable
class OcrEngine(Protocol):
    """OCR 引擎扩展协议（当前阶段不内置实现）。

    实现示例（伪代码）::

        class PaddleOcrEngine:
            name = "paddleocr"
            def available(self) -> bool:
                try:
                    import paddleocr  # noqa
                    return True
                except ImportError:
                    return False
            def extract_page_text(self, pdf_path, page_number, *, dpi=200):
                ...  # 渲染该页为图片后识别，返回纯文本
    """

    #: 引擎名（写入解析结果的 warnings/parser 字段）
    name: str

    def available(self) -> bool:
        """依赖是否就绪。"""

    def extract_page_text(self, pdf_path: Path, page_number: int, *, dpi: int = 200) -> str:
        """识别第 ``page_number`` 页（1-based）并返回文本；失败返回空串。"""


# --------------------------------------------------------------------------- #
# 页级文本（复用既有加载器）
# --------------------------------------------------------------------------- #


def load_page_texts(path: str | Path) -> dict[int, str]:
    """读取 PDF，返回 ``{页码: 文本}``（1-based，仅含有文本的页）。

    直接复用 ``app/rag/pdf_loader.load_pdf``，不重复实现文本提取。
    """
    from app.rag.pdf_loader import load_pdf  # 延迟导入：加载器依赖 pymupdf

    pages = load_pdf(str(path))
    texts: dict[int, str] = {}
    for page in pages:
        metadata = page.get("metadata") or {}
        number = metadata.get("page")
        text = page.get("text") or ""
        if isinstance(number, int) and text.strip():
            texts[number] = text
    return texts


def _page_count(path: Path, page_texts: dict[int, str]) -> int:
    """总页数：优先用 PyMuPDF 精确值，退化时用最大页码。"""
    try:
        import pymupdf

        with pymupdf.open(str(path)) as document:
            return int(document.page_count)
    except Exception:
        return max(page_texts) if page_texts else 0


def _base_metadata(page_texts: dict[int, str], path: Path) -> dict:
    """复用既有元数据启发式（标题/作者/摘要/年份）。

    导入失败（例如缺少 langchain 依赖）时返回空字典，由调用方走纯结构路径，
    保证解析能力不因子系统缺失而整体不可用。
    """
    try:
        from app.services.paper_ingestion_service import PaperIngestionService
    except Exception:
        return {}

    pages = [
        {"page": number, "text": text, "source": path.name, "file_path": str(path)}
        for number, text in sorted(page_texts.items())
    ]
    if not pages:
        return {}

    try:
        return PaperIngestionService._extract_metadata(pages, path)  # noqa: SLF001
    except Exception:
        return {}


# --------------------------------------------------------------------------- #
# 标题与作者
# --------------------------------------------------------------------------- #


def _split_authors(raw: str | None) -> list[str]:
    """把作者字符串拆成列表。

    只按逗号/分号拆分：姓名内部极少出现这两个符号，
    比"按空格拆"安全得多（后者会把 "Ashish Vaswani" 拆成两个人）。
    """
    if not raw:
        return []
    parts = re.split(r"[,;]", raw)
    authors: list[str] = []
    for part in parts:
        name = part.strip().strip("*†‡§¶").strip()
        if not name or len(name) > 80:
            continue
        # 过滤机构/邮箱等噪声
        if "@" in name or name.lower().startswith(("university", "institute", "department")):
            continue
        authors.append(name)
    return authors[:30]


def _authors_from_first_page(page_texts: dict[int, str]) -> list[str]:
    """首行回退：从第 1 页挑出「像作者列表」的行。

    仅在前置元数据为空时使用；宁可为空也不编造。
    """
    first = page_texts.get(1, "")
    candidates: list[str] = []
    for line in first.splitlines()[:25]:
        text = line.strip()
        if not text or len(text) > 120:
            continue
        if any(marker in text.lower() for marker in _NON_HEADING_MARKERS):
            continue
        if re.search(r"\d{3,}", text):  # 含长数字（学号、页码、arXiv 编号）
            continue
        if "," in text and 2 <= len(text.split(",")) <= 12:
            candidates.append(text)
    if not candidates:
        return []
    return _split_authors(candidates[0])


# --------------------------------------------------------------------------- #
# 章节切分
# --------------------------------------------------------------------------- #


def _line_sizes(path: Path) -> dict[str, float]:
    """收集「行文本 → 该行最大字号」，用于字号层面的标题判断。

    这是对 ``load_pdf`` 的**补充**（它只给纯文本，没有排版信息），
    不是重复实现加载器。PyMuPDF 不可用时返回空字典，退化为纯正则判断。
    """
    try:
        import pymupdf
    except ImportError:
        return {}

    sizes: dict[str, float] = {}
    try:
        with pymupdf.open(str(path)) as document:
            for page in document:
                for block in page.get_text("dict").get("blocks", []):
                    for line in block.get("lines", []):
                        text = "".join(span.get("text", "") for span in line.get("spans", []))
                        normalized = re.sub(r"\s+", " ", text).strip().lower()
                        if not normalized or len(normalized) > 120:
                            continue
                        size = max(
                            (float(span.get("size", 0)) for span in line.get("spans", [])),
                            default=0.0,
                        )
                        if size > sizes.get(normalized, 0.0):
                            sizes[normalized] = size
    except Exception:
        return {}
    return sizes


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _flatten_lines(page_texts: dict[int, str]) -> list[tuple[int, str]]:
    """把各页文本摊平成 ``(页码, 行)`` 序列，并合并「编号行 + 标题行」。

    为什么需要合并：NeurIPS 版式把章节编号放在左侧独立行，文本提取后是
    ``"1"`` 与 ``"Introduction"`` 两行。不合并就会得到两个残缺章节
    （标题为 "1" 的空章节 + 被误判为无编号标题的 "Introduction"）。
    合并只在**同一页内**进行，避免把页脚页码与下一页正文拼在一起。
    """
    merged: list[tuple[int, str]] = []

    for page_number in sorted(page_texts):
        lines = page_texts[page_number].splitlines()
        index = 0
        while index < len(lines):
            text = lines[index].strip()
            if not text:
                merged.append((page_number, ""))
                index += 1
                continue

            bare = _BARE_NUMBER_RE.match(text)
            if bare:
                lookahead = index + 1
                while lookahead < len(lines) and not lines[lookahead].strip():
                    lookahead += 1
                if lookahead < len(lines):
                    candidate = lines[lookahead].strip()
                    if (
                        len(candidate) <= 90
                        and not _BARE_NUMBER_RE.match(candidate)
                        and candidate[:1].isalpha()
                    ):
                        merged.append((page_number, f"{bare.group('num')}. {candidate}"))
                        index = lookahead + 1
                        continue

            merged.append((page_number, text))
            index += 1

    return merged


def _looks_like_author_line(text: str) -> bool:
    """判断是否像作者行（含逗号、上标星号、或人名间的数字）。"""
    if "," in text and len(text.split(",")) >= 2:
        return True
    if re.search(r"[A-Za-z]\d", text) or "*" in text or "†" in text:
        return True
    return False


def _is_heading(
    line: str,
    sizes: dict[str, float],
    size_threshold: float,
) -> tuple[bool, str, int]:
    """判断一行是否章节标题，返回 ``(是否标题, 标题文本, 层级)``。

    判定顺序与排除条件（每条都对应一种实测过的误判）：

    1. **含表格/脚注符号**（``+ | * † [12]``）→ 不是标题；
    2. **编号标题**：编号首段 ≤ 30（排除 ``96.5. ConvNeXt`` 这类表格数值），
       标题首词大写且在 12 词以内；单字标题必须是强标题词（避免 ``1. CLIP``）；
    3. **强标题词**直接命中；
    4. **字号显著偏大**：要求含空格、2 词以上、Title Case、无数字，
       且不像作者行——否则图注 "Model"、作者 "Bo Zhou1*, ..." 都会被误判。
    """
    text = line.strip()
    if not text or len(text) > 90:
        return False, "", 1
    lowered = text.lower().strip(" :：.")

    if any(marker in lowered for marker in _NON_HEADING_MARKERS):
        return False, "", 1
    if any(char in text for char in _NON_HEADING_CHARS):
        return False, "", 1
    if re.search(r"\[\d{1,3}\]", text):  # 引用编号：典型表格/参考文献行
        return False, "", 1

    # 1) 编号标题：1 Introduction / 2.1 Method
    numbered = _NUMBERED_HEADING_RE.match(text)
    if numbered:
        num_parts = [int(part) for part in numbered.group("num").split(".")]
        title_part = numbered.group("title").strip()
        words = title_part.split()
        first_token = words[0] if words else ""
        looks_like_title = first_token[:1].isupper() or first_token.lower() in _KNOWN_HEADINGS

        # 不限制"必须是多词"：``5. Training``、``3.2. Attention`` 都是合法单词标题。
        # 伪标题（图注里的 ``1. CLIP``、表格里的 ``96.5. ConvNeXt``）由编号上限
        # 与 :func:`_apply_sequence_filter` 的递增性检查负责剔除。
        if (
            num_parts[0] <= MAX_SECTION_NUMBER
            and looks_like_title
            and len(words) <= 12
            and not title_part.endswith(".")
        ):
            return True, text, len(num_parts)

    # 2) 常见无编号标题（Abstract / References / ...）
    if lowered in _STRONG_HEADINGS and len(text.split()) <= 6:
        return True, text, 1

    # 3) 字号显著大于正文的短行（用于无编号标题）
    if size_threshold > 0 and " " in text and "," not in text:
        if not _looks_like_author_line(text) and not re.search(r"\d", text):
            size = sizes.get(re.sub(r"\s+", " ", text).strip().lower(), 0.0)
            if (
                size
                and size >= size_threshold
                and 2 <= len(text.split()) <= 10
                and not text.endswith(".")
                and _is_title_case(text)
            ):
                return True, text, 1

    return False, "", 1


#: Title Case 判定时允许的小写虚词
_TITLE_CASE_STOPWORDS = frozenset(
    {"a", "an", "the", "of", "for", "and", "or", "in", "on", "to", "with", "via", "from", "is", "at", "by"}
)


def _is_title_case(text: str) -> bool:
    """判断是否为标题式大小写（每个实词首字母大写，或整行全大写）。

    用于过滤 "Pull close"（图注）、"Global Routing" 之外的普通句子片段。
    """
    words = [word for word in re.split(r"\s+", text.strip()) if word]
    if not words:
        return False
    if text.strip().isupper():
        return True
    for word in words:
        stripped = word.strip(".,:;()[]")
        if not stripped:
            continue
        if stripped.lower() in _TITLE_CASE_STOPWORDS:
            continue
        if not stripped[0].isupper():
            return False
    return True


def _apply_sequence_filter(sections: list[Section]) -> tuple[list[Section], int]:
    """按编号递增性剔除伪章节，返回 ``(过滤后章节, 被剔除数量)``。

    论文一级章节编号通常从 1 开始并逐个递增；二级章节的父编号应与最近一次
    一级编号一致。据此剔除「图注里的 1. Expert Grouping」「表格里的 2. CLIP」
    这类编号突兀的行。

    **关键：被剔除章节的正文不会丢弃**，而是并入上一个保留章节。
    伪章节的边界是错的，但它圈住的文字仍是论文正文（往往是表格与图注），
    直接丢掉会造成正文缺失——这是比"章节分层不完美"更严重的问题。
    无编号章节（Abstract / References）不参与判定。
    """
    kept: list[Section] = []
    removed = 0
    previous_top: int | None = None

    def absorb(section: Section) -> None:
        """把被剔除章节的正文并入上一个保留章节。"""
        if not kept or not section.text.strip():
            return
        previous = kept[-1]
        merged = f"{previous.text}\n{section.text}".strip()
        if len(merged) > MAX_SECTION_CHARS:
            merged = merged[:MAX_SECTION_CHARS]
            previous.truncated = True
        previous.text = merged
        if section.page_end:
            previous.page_end = max(previous.page_end or 0, section.page_end)

    for section in sections:
        matched = _NUMBERED_HEADING_RE.match(section.heading)
        if not matched:
            kept.append(section)
            continue

        parts = [int(part) for part in matched.group("num").split(".")]

        if len(parts) == 1:
            number = parts[0]
            if previous_top is None:
                ok = number <= 3
            else:
                ok = 1 <= number - previous_top <= 3
            if not ok:
                removed += 1
                absorb(section)
                continue
            previous_top = number
            kept.append(section)
        else:
            # 二级及以下：父编号必须与当前一级编号一致
            if previous_top is not None and parts[0] != previous_top:
                removed += 1
                absorb(section)
                continue
            kept.append(section)

    return kept, removed


def _clean_sections(sections: list[Section], title: str) -> list[Section]:
    """清理明显错误的章节：空标题、纯编号标题、与论文标题重复的首节。"""
    cleaned: list[Section] = []
    normalized_title = re.sub(r"[^\w\u4e00-\u9fff]+", "", (title or "").lower())

    for index, section in enumerate(sections):
        heading = section.heading.strip()
        if not heading:
            continue
        if _BARE_NUMBER_RE.match(heading):
            continue
        normalized_heading = re.sub(r"[^\w\u4e00-\u9fff]+", "", heading.lower())
        # 首个章节若就是论文标题本身，说明首页标题被当成了章节
        if index == 0 and normalized_heading and normalized_heading == normalized_title:
            continue
        cleaned.append(section)

    return cleaned


def _split_sections(
    page_texts: dict[int, str],
    path: Path,
) -> tuple[list[Section], list[str]]:
    """按页扫描并切分章节，返回 ``(章节列表, 告警)``。"""
    warnings: list[str] = []
    sizes = _line_sizes(path)

    body_sizes = [value for value in sizes.values() if value > 0]
    median_size = _median(body_sizes)
    size_threshold = round(median_size * 1.12, 2) if median_size else 0.0
    if not sizes:
        warnings.append("未取到字号信息，章节识别退化为纯正则匹配")

    sections: list[Section] = []
    current: Section | None = None
    buffer: list[str] = []

    def flush(page_end: int | None) -> None:
        nonlocal current, buffer
        if current is None:
            return
        text = "\n".join(buffer).strip()
        if len(text) > MAX_SECTION_CHARS:
            text = text[:MAX_SECTION_CHARS]
            current.truncated = True
        current.text = text
        current.page_end = page_end or current.page_start
        sections.append(current)
        current = None
        buffer = []

    for page_number, line in _flatten_lines(page_texts):
        is_heading, heading_text, level = _is_heading(line, sizes, size_threshold)
        if is_heading:
            flush(page_number)
            current = Section(
                heading=heading_text,
                level=level,
                page_start=page_number,
                page_end=page_number,
            )
        elif current is not None:
            buffer.append(line)
    flush(max(page_texts) if page_texts else None)

    if not sections:
        warnings.append("未识别到任何章节标题，正文将整体视为一个章节")
        first_page = min(page_texts) if page_texts else None
        last_page = max(page_texts) if page_texts else None
        body = "\n".join(page_texts[number] for number in sorted(page_texts))
        sections = [
            Section(
                heading="(正文)",
                level=1,
                page_start=first_page,
                page_end=last_page,
                text=body[:MAX_SECTION_CHARS],
                truncated=len(body) > MAX_SECTION_CHARS,
            )
        ]

    return sections, warnings


def _extract_references(sections: list[Section]) -> list[str]:
    """从 References 章节切分参考文献条目。

    优先按 ``[1]`` / ``1.`` 编号切；无编号时按空行分段；再不行返回整段（截断）。
    """
    target = next(
        (section for section in sections if section.heading.strip().lower().startswith("reference")),
        None,
    )
    if target is None or not target.text.strip():
        return []

    text = target.text
    starts = [match.start() for match in _REF_ENTRY_RE.finditer(text)]
    entries: list[str] = []

    if len(starts) >= 3:
        for index, start in enumerate(starts):
            end = starts[index + 1] if index + 1 < len(starts) else len(text)
            entry = re.sub(r"\s+", " ", text[start:end]).strip()
            if entry:
                entries.append(entry[:MAX_REFERENCE_CHARS])
    else:
        blocks = re.split(r"\n\s*\n", text)
        entries = [re.sub(r"\s+", " ", block).strip()[:MAX_REFERENCE_CHARS] for block in blocks]
        entries = [entry for entry in entries if len(entry) > 20]

    return entries[:MAX_REFERENCES]


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #


def parse_pdf(
    path: str | Path,
    paper_id: str = "",
    ocr_engine: OcrEngine | None = None,
) -> ParsedPaper:
    """解析 PDF，返回 :class:`ParsedPaper`。

    Args:
        path: PDF 路径。
        paper_id: 本地论文 ID（`P-...`），写入结果便于关联。
        ocr_engine: 可选的 OCR 引擎；仅在存在无文本页时被调用。

    Raises:
        FileNotFoundError: 文件不存在。
        ValueError: 不是 PDF 或完全无法读取。
    """
    pdf_path = Path(path)
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF 不存在：{pdf_path}")
    if pdf_path.suffix.lower() != ".pdf":
        raise ValueError(f"不是 PDF 文件：{pdf_path.name}")

    page_texts = load_page_texts(pdf_path)
    total_pages = _page_count(pdf_path, page_texts)
    empty_pages = [number for number in range(1, total_pages + 1) if number not in page_texts]

    warnings: list[str] = []
    needs_ocr = False

    if not page_texts:
        # 整篇无文本层：典型的扫描件
        needs_ocr = True
        if ocr_engine is None or not ocr_engine.available():
            warnings.append(
                f"全文 {total_pages} 页均无文本层，判定为扫描版 PDF；"
                "未提供可用 OCR 引擎，跳过文本解析"
            )
            return ParsedPaper(
                paper_id=paper_id,
                title=pdf_path.stem,
                page_count=total_pages,
                empty_pages=empty_pages,
                needs_ocr=True,
                parser=PARSER_ID,
                warnings=warnings,
            )

    if ocr_engine is not None and ocr_engine.available() and empty_pages:
        recovered = 0
        for number in empty_pages:
            try:
                text = ocr_engine.extract_page_text(pdf_path, number)
            except Exception as exc:  # OCR 失败不应中断整篇解析
                warnings.append(f"第 {number} 页 OCR 失败：{type(exc).__name__}")
                continue
            if text and text.strip():
                page_texts[number] = text
                recovered += 1
        warnings.append(
            f"已通过 OCR 引擎 {getattr(ocr_engine, 'name', 'unknown')} 恢复 {recovered}/{len(empty_pages)} 页"
        )
        empty_pages = [number for number in empty_pages if number not in page_texts]
        needs_ocr = bool(empty_pages)
    elif empty_pages:
        needs_ocr = True
        warnings.append(
            f"第 {empty_pages[:10]} 页无文本层（共 {len(empty_pages)} 页），可能需要 OCR"
        )

    base = _base_metadata(page_texts, pdf_path)
    sections, section_warnings = _split_sections(page_texts, pdf_path)
    warnings.extend(section_warnings)

    # ---- 标题 ----
    title = (base.get("title") or "").strip()
    if not title or title.lower() == "untitled" or title == pdf_path.stem:
        first_lines = [line.strip() for line in page_texts.get(1, "").splitlines() if line.strip()]
        for line in first_lines[:8]:
            if 10 <= len(line) <= 300 and not any(m in line.lower() for m in _NON_HEADING_MARKERS):
                if line != title:
                    warnings.append("标题取自首页文本（PDF 内嵌元数据缺失或不可靠）")
                title = line
                break
    if not title:
        title = pdf_path.stem
        warnings.append("标题回退为文件名")

    # ---- 作者 ----
    authors = _split_authors(base.get("authors"))
    if not authors:
        authors = _authors_from_first_page(page_texts)
        if authors:
            warnings.append("作者取自首页文本（PDF 内嵌元数据为空）")

    # ---- 摘要 ----
    abstract_section = next(
        (section for section in sections if section.heading.strip().lower().startswith("abstract")),
        None,
    )
    abstract_pages: list[int] = []

    if abstract_section is not None:
        abstract = abstract_section.text.strip()
        # "Abstract" 标题行之后的正文，去掉可能出现的 "ABSTRACT" 重复
        abstract = re.sub(r"^(?:abstract|摘要)\s*[:.\-—]*\s*", "", abstract, flags=re.IGNORECASE)
        if abstract_section.page_start:
            abstract_pages = list(
                range(abstract_section.page_start, (abstract_section.page_end or abstract_section.page_start) + 1)
            )
    else:
        abstract = (base.get("abstract") or "").strip()
        if abstract:
            warnings.append("摘要来自既有元数据启发式（未识别到 Abstract 章节）")

    if not abstract:
        warnings.append("未提取到摘要")

    # 清理误判章节（首页标题、纯编号行等）
    cleaned = _clean_sections(sections, title)
    if cleaned:
        sections = cleaned
    else:
        warnings.append("清理后无有效章节，保留原始切分结果")

    sections, dropped = _apply_sequence_filter(sections)
    if dropped:
        warnings.append(f"按编号递增性过滤掉 {dropped} 个疑似图注/表格伪章节")

    references = _extract_references(sections)
    if not references:
        warnings.append("未提取到参考文献条目")

    return ParsedPaper(
        paper_id=paper_id,
        title=title[:500],
        authors=authors,
        abstract=abstract[:20000],
        abstract_pages=abstract_pages,
        sections=sections,
        references=references,
        page_count=total_pages,
        empty_pages=empty_pages,
        needs_ocr=needs_ocr,
        parser=PARSER_ID,
        warnings=warnings,
        page_texts=dict(page_texts),
    )


def build_llm_context(
    parsed: ParsedPaper,
    max_chars: int = 24000,
    section_priority: tuple[str, ...] = (
        "abstract",
        "introduction",
        "method",
        "approach",
        "model",
        "experiment",
        "result",
        "evaluation",
        "discussion",
        "conclusion",
        "limitation",
    ),
) -> str:
    """把解析结果压成适合 LLM 的上下文（带页码标记、按重要性分配预算）。

    为什么不是"整篇塞进去"：
        4B 模型的长上下文注意力有限，且整篇 12 页约 1 万 token，
        噪声会稀释关键信息。这里按「摘要 → 引言 → 方法 → 实验 → 结论」优先级
        分配字符预算，低优先级章节（如 Related Work、Appendix）先被截断。

    输出中每段前带 ``[[PAGE n]]`` 标记，模型据此标注 ``pages``。
    """
    blocks: list[str] = []
    header = (
        f"论文标题：{parsed.title}\n"
        f"作者：{', '.join(parsed.authors[:12]) or '未提取到'}\n"
        f"总页数：{parsed.page_count}\n"
    )
    if parsed.abstract:
        header += f"摘要（原文）：{parsed.abstract}\n"
    blocks.append(header)

    used = len(header)
    # 按优先级排序章节：命中的关键字越靠前越先分配预算
    def priority_key(section: Section) -> int:
        heading = section.heading.lower()
        for index, keyword in enumerate(section_priority):
            if keyword in heading:
                return index
        return len(section_priority)

    ordered = sorted(parsed.sections, key=priority_key)

    for section in ordered:
        if used >= max_chars:
            break
        remaining = max_chars - used
        page_tag = f"[[PAGE {section.page_start}]]" if section.page_start else ""
        body = section.text.strip()
        if not body:
            continue
        budget = max(400, remaining // 2)
        excerpt = body[:budget]
        truncated = len(body) > len(excerpt)
        block = (
            f"\n{page_tag}[章节] {section.heading}\n{excerpt}"
            + ("\n…（本节因长度限制被截断）" if truncated else "")
        )
        blocks.append(block)
        used += len(block)

    return "\n".join(blocks)
