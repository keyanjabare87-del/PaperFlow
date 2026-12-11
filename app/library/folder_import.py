"""本地文件夹导入：扫描预览 → 批量解析/摘要/分类/建索引 → 导入报告。

设计约束
--------
1. **原始文件绝不被修改**：导入只读取源文件，另存副本到 ``data/papers``，
   不移动、不重命名、不删除用户目录里的任何东西。
2. **先预览再执行**：``scan_folder`` 只读（算 hash + 打开 PDF 校验），
   返回"找到多少 / 有效多少 / 重复多少 / 损坏多少 / 需要 OCR 多少"，
   用户确认后才真正导入。
3. **可增量、可重试**：已入库的论文按文件 hash 跳过；失败项带错误原因返回，
   下次可只重试失败项。
4. **扫描版 PDF 明确报告**：本项目没有 OCR 能力，遇到无文本层的 PDF 标记
   ``needs_ocr`` 并说明原因，绝不假装解析成功。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

#: 单次扫描最多处理的文件数（避免一次点开几万个文件）
MAX_SCAN_FILES = 500

#: DOI 正则
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b")


def import_roots() -> list[Path]:
    """导入根目录白名单（环境变量 ``PAPERFLOW_IMPORT_ROOTS``，``;`` 或 ``,`` 分隔）。

    **默认为空 = 不限制**（保持既有行为，不影响本机单用户使用）。
    配置后，非白名单内的目录一律拒绝扫描——避免 API 绑定到非回环地址且未设
    API Key 时，外部可以扫描/导入服务器上任意可读目录的 PDF（信息泄漏 + 资源消耗）。
    """
    raw = os.environ.get("PAPERFLOW_IMPORT_ROOTS", "").strip()
    if not raw:
        return []
    return [
        Path(item.strip()).expanduser().resolve()
        for item in re.split(r"[;,]", raw)
        if item.strip()
    ]


def check_import_root(root: Path) -> str | None:
    """校验目录是否在白名单内；返回错误信息，``None`` 表示允许。"""
    allowed = import_roots()
    if not allowed:
        return None
    resolved = root.resolve()
    for base in allowed:
        try:
            resolved.relative_to(base)
            return None
        except ValueError:
            continue
    return (
        f"目录不在导入白名单内：{resolved}。"
        f"允许的根目录：{'、'.join(str(item) for item in allowed)}"
        "（由环境变量 PAPERFLOW_IMPORT_ROOTS 配置）"
    )


@dataclass
class ScannedFile:
    """扫描结果中的单个文件。"""

    path: str
    filename: str
    size_bytes: int = 0
    sha256: str = ""
    pages: int | None = None
    text_chars: int = 0
    status: str = "ok"  # ok | duplicate | already_in_library | corrupted | needs_ocr | unreadable
    title_guess: str = ""
    authors_guess: str = ""
    year: int | None = None
    doi: str | None = None
    venue_guess: str | None = None
    ccf_status: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _first_page_text(path: Path) -> tuple[str, dict[str, Any]]:
    """读取首页文本与 PDF 元信息；失败时返回空串（不抛异常）。"""
    try:
        import fitz
    except Exception:  # noqa: BLE001 - 没有 PyMuPDF 时视为无法解析
        return "", {}
    try:
        with fitz.open(path) as doc:
            metadata = dict(doc.metadata or {})
            if doc.page_count == 0:
                return "", metadata
            page = doc.load_page(0)
            return page.get_text() or "", metadata
    except Exception:  # noqa: BLE001 - 损坏文件在调用方统一标记
        return "", {}


#: 像"会议/期刊名"的候选：含会议/期刊类关键词，或是 2–16 位大写缩写
_VENUE_KEYWORDS = re.compile(
    r"\b(conference|journal|proceedings|symposium|workshop|congress|transactions|"
    r"letters|annual|meeting|advances in|international)\b",
    re.IGNORECASE,
)
_VENUE_ACRONYM = re.compile(r"^[A-Z][A-Za-z0-9&\-]{1,15}$")


def _looks_like_venue(candidate: str) -> bool:
    """过滤掉首页里的噪声片段（如 "e.g., image, text, audio"）。"""
    value = (candidate or "").strip()
    if not value or len(value) > 120:
        return False
    if _VENUE_KEYWORDS.search(value):
        return True
    return bool(_VENUE_ACRONYM.match(value))


def _guess_venue(text: str, year: int | None = None) -> tuple[str | None, str]:
    """从首页文本猜 venue，并给出 CCF 判定。

    复用检索链路同一套候选抽取与判定引擎（``extract_venue_candidates`` +
    ``evaluate_paper``），避免"导入路径"与"检索路径"给出不同结论。
    返回 ``(venue 文本, CCF 状态)``；判不出来时 venue 为 None。
    """
    from app.discovery.ccf import evaluate_paper, extract_venue_candidates

    head = (text or "")[:4000]
    if not head:
        return None, ""
    candidates = [
        candidate
        for candidate in extract_venue_candidates({"publication": head})
        if _looks_like_venue(candidate)
    ]
    for candidate in candidates:
        verdict = evaluate_paper({"title": "", "year": year, "publication": candidate})
        status = str(verdict.get("status") or "")
        if status in ("CCF-A", "CCF-B", "CCF-C"):
            return candidate, status
    return None, ""


def scan_folder(
    folder: str | Path,
    *,
    recursive: bool = True,
    limit: int = MAX_SCAN_FILES,
    known_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """只读扫描文件夹，生成导入预览（不写入任何数据）。

    ``known_hashes``: ``{sha256: paper_id}``，用于识别"库里已有"的重复文件。
    """
    root = Path(folder).expanduser()
    if not root.exists():
        return {"success": False, "error": f"目录不存在：{root}", "items": [], "summary": {}}
    if not root.is_dir():
        return {"success": False, "error": f"不是目录：{root}", "items": [], "summary": {}}

    denied = check_import_root(root)
    if denied:
        return {"success": False, "error": denied, "items": [], "summary": {}}

    pattern = "**/*.pdf" if recursive else "*.pdf"
    files = sorted(p for p in root.glob(pattern) if p.is_file())
    truncated = len(files) > limit
    files = files[:limit]

    known = dict(known_hashes or {})
    seen_hashes: dict[str, str] = {}
    items: list[ScannedFile] = []

    for path in files:
        item = ScannedFile(path=str(path), filename=path.name)
        try:
            item.size_bytes = path.stat().st_size
        except OSError as exc:
            item.status = "unreadable"
            item.error = f"无法读取文件属性：{exc}"
            items.append(item)
            continue

        try:
            item.sha256 = _sha256(path)
        except OSError as exc:
            item.status = "unreadable"
            item.error = f"无法计算 hash：{exc}"
            items.append(item)
            continue

        if item.sha256 in seen_hashes:
            item.status = "duplicate"
            item.error = f"与 {seen_hashes[item.sha256]} 内容相同"
            items.append(item)
            continue
        seen_hashes[item.sha256] = item.filename

        if item.sha256 in known:
            item.status = "already_in_library"
            item.error = f"文献库已有该文件（{known[item.sha256]}）"
            items.append(item)
            continue

        head, metadata = _first_page_text(path)
        item.text_chars = len(head.strip())
        title = (metadata.get("title") or "").strip()
        item.title_guess = title
        item.authors_guess = (metadata.get("author") or "").strip()

        if not head and not metadata:
            item.status = "corrupted"
            item.error = "无法打开 PDF（文件可能损坏或不是 PDF）"
            items.append(item)
            continue

        try:
            import fitz

            with fitz.open(path) as doc:
                item.pages = doc.page_count
        except Exception as exc:  # noqa: BLE001
            item.status = "corrupted"
            item.error = f"PDF 解析失败：{type(exc).__name__}"
            items.append(item)
            continue

        if item.text_chars == 0:
            item.status = "needs_ocr"
            item.error = "未提取到文本层（扫描版 PDF），本项目没有 OCR 能力，需人工处理"
            items.append(item)
            continue

        doi_match = DOI_RE.search(head)
        if doi_match:
            item.doi = doi_match.group(0).rstrip(".,;)")
        try:
            from app.services.paper_ingestion_service import infer_publication_year

            item.year = infer_publication_year(metadata, head)
        except Exception:  # noqa: BLE001 - 年份推断失败留空即可
            item.year = None

        try:
            item.venue_guess, item.ccf_status = _guess_venue(head, item.year)
        except Exception:  # noqa: BLE001 - venue 猜测失败不影响导入
            item.venue_guess, item.ccf_status = None, ""

        items.append(item)

    summary = {
        "found": len(items),
        "valid": sum(1 for item in items if item.status == "ok"),
        "duplicate_in_folder": sum(1 for item in items if item.status == "duplicate"),
        "already_in_library": sum(1 for item in items if item.status == "already_in_library"),
        "corrupted": sum(1 for item in items if item.status == "corrupted"),
        "needs_ocr": sum(1 for item in items if item.status == "needs_ocr"),
        "unreadable": sum(1 for item in items if item.status == "unreadable"),
        "truncated": truncated,
        "root": str(root),
    }
    return {"success": True, "summary": summary, "items": [item.to_dict() for item in items]}


def library_hashes(registry: Any) -> dict[str, str]:
    """取文献库已有文件的 hash → paper_id（用于预览时识别重复）。"""
    result: dict[str, str] = {}
    try:
        rows = registry.list_papers()
    except Exception:  # noqa: BLE001
        return result
    for row in rows:
        file_hash = str(row.get("file_hash") or "")
        if file_hash:
            result[file_hash] = str(row.get("paper_id") or "")
    return result


def default_library_dir() -> Path:
    """导入副本的存放目录（与下载论文同根，单独子目录便于区分来源）。"""
    try:
        from app.download.config import DownloadConfig

        return Path(DownloadConfig.from_env().papers_dir) / "imported"
    except Exception:  # noqa: BLE001 - 配置不可用时退回默认路径
        return Path(__file__).resolve().parents[2] / "data" / "papers" / "imported"


def _slug(text: str) -> str:
    value = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "-", (text or "")).strip("-").lower()
    return value[:60] or "paper"


def import_files(
    paths: Iterable[str | Path],
    *,
    ingestion: Any,
    analysis_service: Any = None,
    classification_service: Any = None,
    report_service: Any = None,
    category: str = "",
    skip_existing: bool = True,
    analyze: bool = True,
    classify: bool = True,
    generate_reports: bool = True,
    library_dir: str | Path | None = None,
    on_event: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """批量导入 PDF：解析 → 元数据 → 登记 → 向量索引 →（可选）摘要/分类/报告。

    只读取源文件；副本写入文献库目录（由 ingestion 服务负责）。
    ``report_service`` 为 None 时不生成报告（保持既有调用方行为不变）。
    """
    emit = on_event or (lambda _message: None)
    results: list[dict[str, Any]] = []
    ok_count = 0
    skipped = 0
    failed = 0
    analyzed = 0
    classified = 0

    file_list = [Path(p) for p in paths]
    total = len(file_list)
    for index, path in enumerate(file_list, start=1):
        emit(f"({index}/{total}) 处理：{path.name}")
        entry: dict[str, Any] = {
            "path": str(path),
            "source_path": str(path),
            "filename": path.name,
            "status": "failed",
            "paper_id": None,
            "error": "",
        }
        # 复制副本入库：原始文件保持不变（不移动/不重命名/不删除）
        source_path = path
        try:
            target_dir = Path(library_dir) if library_dir else default_library_dir()
            target_dir.mkdir(parents=True, exist_ok=True)
            digest = _sha256(path)
            copy_path = target_dir / f"{_slug(path.stem)}_{digest[:10]}.pdf"
            if not copy_path.exists():
                shutil.copy2(path, copy_path)
            source_path = copy_path
        except Exception as exc:  # noqa: BLE001 - 复制失败则直接失败
            entry["error"] = f"复制到文献库失败：{type(exc).__name__}: {exc}"
            failed += 1
            results.append(entry)
            emit(f"({index}/{total}) 失败：{path.name}｜复制失败")
            continue

        try:
            outcome = ingestion.ingest_pdf(source_path, category=category)
        except Exception as exc:  # noqa: BLE001 - 单篇失败不影响整批
            entry["error"] = f"{type(exc).__name__}: {exc}"
            failed += 1
            results.append(entry)
            emit(f"({index}/{total}) 失败：{path.name}｜{entry['error'][:100]}")
            continue

        if not outcome.get("success"):
            reason = str(outcome.get("reason") or outcome.get("error") or "未知原因")
            if reason == "duplicate" and skip_existing:
                entry["status"] = "skipped"
                entry["error"] = str(outcome.get("message") or "已存在，跳过")
                entry["paper_id"] = outcome.get("paper_id")
                skipped += 1
            else:
                entry["error"] = reason
                failed += 1
            results.append(entry)
            emit(f"({index}/{total}) {entry['status']}：{path.name}｜{reason[:80]}")
            continue

        paper_id = str(outcome.get("paper_id") or "")
        entry["status"] = "imported"
        entry["paper_id"] = paper_id
        entry["library_path"] = str(source_path)
        entry["title"] = outcome.get("title")
        entry["vector_chunks"] = outcome.get("chunks")
        ok_count += 1

        if analyze and analysis_service is not None and paper_id:
            try:
                analysis_outcome = analysis_service.analyze(paper_id)
                entry["analysis_ok"] = bool(getattr(analysis_outcome, "ok", False))
                if entry["analysis_ok"]:
                    analyzed += 1
                else:
                    # 修正：AnalysisOutcome 的字段是 error_message，不是 error。
                    # 此前取错字段导致导入失败原因恒为空字符串。
                    entry["analysis_error"] = str(
                        getattr(analysis_outcome, "error_message", "") or ""
                    )
            except Exception as exc:  # noqa: BLE001
                entry["analysis_ok"] = False
                entry["analysis_error"] = f"{type(exc).__name__}: {exc}"

        # 报告自动生成：仅在调用方显式传入 report_service 时执行。
        # 生成失败不影响入库结果，原因写入条目供任务结果展示。
        if generate_reports and report_service is not None and paper_id:
            from app.reports.schemas import REPORT_TYPES

            entry["reports"] = {}
            for report_type in REPORT_TYPES:
                try:
                    report_outcome = report_service.generate(
                        paper_id, report_type=report_type, on_progress=emit
                    )
                    entry["reports"][report_type] = {
                        "ok": bool(report_outcome.ok),
                        "report_id": report_outcome.report_id,
                        "version": report_outcome.generation_version,
                        "from_cache": report_outcome.from_cache,
                        "error": report_outcome.error,
                    }
                    emit(
                        f"({index}/{total}) 报告 {report_type}："
                        f"{'已生成' if report_outcome.ok else '失败'}"
                        + (f"（{report_outcome.error[:80]}）" if report_outcome.error else "")
                    )
                except Exception as exc:  # noqa: BLE001 - 报告失败不影响入库
                    entry["reports"][report_type] = {
                        "ok": False, "error": f"{type(exc).__name__}: {exc}"
                    }

        if classify and classification_service is not None and paper_id:
            try:
                class_outcome = classification_service.classify(paper_id, force=True)
                entry["classification_ok"] = bool(getattr(class_outcome, "ok", False))
                if entry["classification_ok"]:
                    classified += 1
                else:
                    entry["classification_error"] = str(
                        getattr(class_outcome, "error", "") or ""
                    )
            except Exception as exc:  # noqa: BLE001
                entry["classification_ok"] = False
                entry["classification_error"] = f"{type(exc).__name__}: {exc}"

        results.append(entry)
        emit(
            f"({index}/{total}) 已入库：{str(outcome.get('title') or path.name)[:60]}"
            f"（{'已摘要' if entry.get('analysis_ok') else '未摘要'}，"
            f"{'已分类' if entry.get('classification_ok') else '未分类'}）"
        )

    return {
        "total": total,
        "imported": ok_count,
        "skipped": skipped,
        "failed": failed,
        "analyzed": analyzed,
        "classified": classified,
        "reports_ok": sum(
            1 for entry in results
            for item in (entry.get("reports") or {}).values()
            if isinstance(item, dict) and item.get("ok")
        ),
        "reports_failed": sum(
            1 for entry in results
            for item in (entry.get("reports") or {}).values()
            if isinstance(item, dict) and not item.get("ok")
        ),
        "results": results,
    }


__all__ = ["ScannedFile", "scan_folder", "import_files", "library_hashes", "MAX_SCAN_FILES"]
