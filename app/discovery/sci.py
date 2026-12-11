"""SCI 分区判定引擎（JCR + 中科院；确定性匹配、可追溯、Fail-Closed）。

设计原则（与 ``app/discovery/ccf.py`` 一致）
--------------------------------------------
1. **不靠模型判断分区**：分区来自本地目录条目 + ISSN/期刊名匹配，猜不出来就
   返回 UNKNOWN/NOT_LISTED，绝不默认 Q1。
2. **两套体系分开报**：JCR 按 WoS 类别给 Q1~Q4；中科院分区表给大类 1~4 与
   小类 1~4、Top 标记。二者口径不同，不能混成一个数字。
3. **证据可复核**：返回命中的 ISSN/期刊名、匹配方式、目录版本、源文件 SHA256、
   检查时间、年份依据。
4. **结论可降级**：论文年份早于目录年份时使用最新目录，但显式标注
   ``year_basis='latest-available'``；年份晚于目录年份则 UNKNOWN（没有更新的目录）。

数据来源
--------
``resources/sci/jcr_2025.csv``、``resources/sci/cas_2025.csv``，由
``tools/build_sci_catalog.py`` 从用户提供的原始 CSV 入库并生成元数据。
``data/sci/`` 作为本地覆盖目录（可选，优先级更高）。
"""

from __future__ import annotations

import csv
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.discovery.ccf import extract_venue_candidates, normalize_venue

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "resources" / "sci"
LOCAL_OVERRIDE_DIR = PROJECT_ROOT / "data" / "sci"

STATUS_UNKNOWN = "UNKNOWN"
STATUS_NOT_LISTED = "NOT_LISTED"
STATUS_AMBIGUOUS = "AMBIGUOUS"
STATUS_NA = "N/A"

#: 会议论文标识：这类论文不适用期刊分区，直接 NOT_LISTED（而不是 UNKNOWN）
_CONFERENCE_RE = re.compile(
    r"\b(conference|proceedings|symposium|workshop|congress|meeting| NeurIPS|ICML|CVPR|ICLR|ACL|AAAI)\b",
    re.IGNORECASE,
)
_ISSN_RE = re.compile(r"\b\d{4}-\d{3}[\dXx]\b")
_QUARTILE_RE = re.compile(r"^[1-4]")
_YEAR_RE = re.compile(r"^(19|20)\d{2}$")

#: 论文元数据里可能承载 ISSN 的字段
ISSN_FIELDS = ("issn", "eissn", "issn_l", "journal_issn", "print_issn", "online_issn")

#: JCR/分区表的发布相对论文年份有滞后（2025 版通常在 2026 年可用）。
#: 允许论文年份比目录年份新最多 2 年，但必须显式标注"非当年分区"；
#: 再新的年份没有可用目录，Fail-Closed 返回 UNKNOWN。
MAX_YEAR_LAG = 2


def normalize_issn(value: Any) -> str:
    """ISSN 归一化：去空格/连字符、大写，便于精确比对。"""
    text = str(value or "").strip().upper()
    return re.sub(r"[^0-9X]", "", text)


def extract_issn_candidates(paper: dict[str, Any]) -> list[str]:
    """从论文元数据抽 ISSN/EISSN（字段优先，其次从 journal 字段里正则找）。"""
    found: list[str] = []
    for name in ISSN_FIELDS:
        raw = paper.get(name)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                found.extend(_ISSN_RE.findall(str(item)))
        elif raw:
            found.extend(_ISSN_RE.findall(str(raw)))
    for name in ("publication", "journal", "venue", "container_title", "source"):
        raw = paper.get(name)
        if isinstance(raw, str):
            found.extend(_ISSN_RE.findall(raw))
    # 保序去重
    seen: set[str] = set()
    result: list[str] = []
    for value in found:
        normalized = normalize_issn(value)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


@dataclass(frozen=True)
class JournalEntry:
    """归一化后的单条期刊记录（两套体系共用结构，字段按有无填充）。"""

    journal: str
    issn: str = ""
    eissn: str = ""
    wos: str = ""
    # JCR
    jcr_if: float | None = None
    jcr_categories: tuple[tuple[str, str, str], ...] = field(default_factory=tuple)
    # 中科院分区
    cas_year: int | None = None
    cas_major: str = ""
    cas_major_quartile: int | None = None
    cas_major_rank: str = ""
    cas_top: bool = False
    cas_minors: tuple[tuple[str, int | None, str], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "journal": self.journal,
            "issn": self.issn,
            "eissn": self.eissn,
            "wos": self.wos,
            "jcr_if": self.jcr_if,
            "jcr_categories": [
                {"name": name, "quartile": q, "rank": rank}
                for name, q, rank in self.jcr_categories
            ],
            "cas_year": self.cas_year,
            "cas_major": self.cas_major,
            "cas_major_quartile": self.cas_major_quartile,
            "cas_major_rank": self.cas_major_rank,
            "cas_top": self.cas_top,
            "cas_minors": [
                {"name": name, "quartile": q, "rank": rank}
                for name, q, rank in self.cas_minors
            ],
        }


def _float_or_none(value: Any) -> float | None:
    try:
        text = str(value or "").strip()
        return float(text) if text else None
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    match = _QUARTILE_RE.match(str(value or "").strip())
    return int(match.group()) if match else None


def _rank_or_empty(value: Any) -> str:
    text = str(value or "").strip()
    match = re.search(r"\[([^\]]+)\]", text)
    return match.group(1).strip() if match else ""


class SCICatalog:
    """单个版本的 SCI 目录（JCR + 中科院两套数据）。"""

    def __init__(self, meta: dict[str, Any], data_dir: Path = DATA_DIR) -> None:
        self.version = str(meta.get("catalog_version", "unknown"))
        self.title = str(meta.get("title", ""))
        self.applicable_from = meta.get("applicable_from")
        self.applicable_to = meta.get("applicable_to")
        self.notes: list[str] = list(meta.get("notes") or [])
        self.systems: dict[str, dict[str, Any]] = dict(meta.get("systems") or {})
        self.data_dir = Path(data_dir)
        self.jcr_entries: list[JournalEntry] = []
        self.cas_entries: list[JournalEntry] = []
        self._jcr_issn: dict[str, list[JournalEntry]] = {}
        self._jcr_name: dict[str, list[JournalEntry]] = {}
        self._cas_issn: dict[str, list[JournalEntry]] = {}
        self._cas_name: dict[str, list[JournalEntry]] = {}
        self._load()

    def _csv_path(self, system: str) -> Path:
        info = self.systems.get(system) or {}
        filename = info.get("source_file") or f"{system}_{self.applicable_from}.csv"
        local = LOCAL_OVERRIDE_DIR / filename
        return local if local.exists() else self.data_dir / filename

    def _load(self) -> None:
        self.jcr_entries = self._load_jcr(self._csv_path("jcr"))
        self.cas_entries = self._load_cas(self._csv_path("cas"))
        self._jcr_issn = self._index_issn(self.jcr_entries)
        self._jcr_name = self._index_name(self.jcr_entries)
        self._cas_issn = self._index_issn(self.cas_entries)
        self._cas_name = self._index_name(self.cas_entries)

    @staticmethod
    def _load_jcr(path: Path) -> list[JournalEntry]:
        if not path.exists():
            return []
        result: list[JournalEntry] = []
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                categories: list[tuple[str, str, str]] = []
                for index in range(1, 7):
                    name = (row.get(f"Category_{index}") or "").strip()
                    quartile = (row.get(f"IF Quartile(2025)_{index}") or "").strip().upper()
                    if not name or quartile not in ("Q1", "Q2", "Q3", "Q4"):
                        continue
                    rank = (row.get(f"IF Rank(2025)_{index}") or "").strip()
                    categories.append((name, quartile, rank))
                result.append(
                    JournalEntry(
                        journal=(row.get("Journal") or "").strip(),
                        issn=normalize_issn(row.get("ISSN")),
                        eissn=normalize_issn(row.get("EISSN")),
                        wos=(row.get("Web of Science") or "").strip(),
                        jcr_if=_float_or_none(row.get("IF(2025)")),
                        jcr_categories=tuple(categories),
                    )
                )
        return result

    @staticmethod
    def _load_cas(path: Path) -> list[JournalEntry]:
        if not path.exists():
            return []
        result: list[JournalEntry] = []
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                paired = (row.get("ISSN/EISSN") or "").strip().split("/")
                minors: list[tuple[str, int | None, str]] = []
                for index in range(1, 7):
                    name = (row.get(f"小类{index}") or "").strip()
                    if not name:
                        continue
                    minors.append(
                        (
                            name,
                            _int_or_none(row.get(f"小类{index}分区")),
                            _rank_or_empty(row.get(f"小类{index}分区")),
                        )
                    )
                year_raw = (row.get("年份") or "").strip()
                year = int(year_raw) if _YEAR_RE.match(year_raw) else None
                result.append(
                    JournalEntry(
                        journal=(row.get("Journal") or "").strip(),
                        issn=normalize_issn(paired[0]) if paired else "",
                        eissn=normalize_issn(paired[1]) if len(paired) > 1 else "",
                        wos=(row.get("Web of Science") or "").strip(),
                        cas_year=year,
                        cas_major=(row.get("大类") or "").strip(),
                        cas_major_quartile=_int_or_none(row.get("大类分区")),
                        cas_major_rank=_rank_or_empty(row.get("大类分区")),
                        cas_top=(row.get("Top") or "").strip() in ("是", "Yes", "yes", "Y"),
                        cas_minors=tuple(minors),
                    )
                )
        return result

    @staticmethod
    def _index_issn(entries: Iterable[JournalEntry]) -> dict[str, list[JournalEntry]]:
        index: dict[str, list[JournalEntry]] = {}
        for entry in entries:
            for issn in {entry.issn, entry.eissn} - {""}:
                index.setdefault(issn, []).append(entry)
        return index

    @staticmethod
    def _index_name(entries: Iterable[JournalEntry]) -> dict[str, list[JournalEntry]]:
        index: dict[str, list[JournalEntry]] = {}
        for entry in entries:
            key = normalize_venue(entry.journal)
            if key:
                index.setdefault(key, []).append(entry)
        return index

    def covers_year(self, year: int | None) -> tuple[bool, str]:
        """返回 (可用, 年份依据)。

        - 论文年份 == 目录年份：``exact``；
        - 论文年份 < 目录年份：用最新目录，标注 ``latest-available``；
        - 论文年份比目录新 1~2 年（目录发布滞后）：用最新目录，标注
          ``latest-available-lag``，并在结果里说明"非发表当年分区"；
        - 更晚的年份：没有适用目录 → (False, ``no-catalog``)；
        - 年份缺失：用最新目录，标注 ``unknown-year``。
        """
        catalog_year = self.applicable_from
        if year is None:
            return True, "unknown-year"
        if not isinstance(catalog_year, int):
            return True, "catalog-year-unknown"
        if year > catalog_year + MAX_YEAR_LAG:
            return False, "no-catalog"
        if year > catalog_year:
            return True, "latest-available-lag"
        return True, "exact" if year == catalog_year else "latest-available"

    def describe(self) -> dict[str, Any]:
        return {
            "catalog_version": self.version,
            "title": self.title,
            "applicable_from": self.applicable_from,
            "applicable_to": self.applicable_to,
            "systems": self.systems,
            "entry_counts": {
                "jcr": len(self.jcr_entries),
                "cas": len(self.cas_entries),
            },
            "notes": self.notes,
        }


_REGISTRY: SCICatalog | None = None
_REGISTRY_LOCK = threading.Lock()


def _load_meta(data_dir: Path = DATA_DIR) -> dict[str, Any] | None:
    local = LOCAL_OVERRIDE_DIR / "sci_catalog_2025.json"
    for path in (local, *sorted(data_dir.glob("sci_catalog_*.json"), reverse=True)):
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
    return None


def get_registry() -> SCICatalog | None:
    global _REGISTRY
    with _REGISTRY_LOCK:
        if _REGISTRY is None:
            meta = _load_meta()
            if meta is None:
                return None
            _REGISTRY = SCICatalog(meta)
        return _REGISTRY


def reload_registry() -> SCICatalog | None:
    global _REGISTRY
    with _REGISTRY_LOCK:
        meta = _load_meta()
        _REGISTRY = SCICatalog(meta) if meta else None
        return _REGISTRY


def describe_registry() -> dict[str, Any]:
    catalog = get_registry()
    if catalog is None:
        return {"available": False, "reason": "未找到 resources/sci/sci_catalog_*.json"}
    return {"available": True, **catalog.describe()}


# --------------------------------------------------------------------------- #
# 匹配与判定
# --------------------------------------------------------------------------- #


def _locate(
    paper: dict[str, Any],
    by_issn: dict[str, list[JournalEntry]],
    by_name: dict[str, list[JournalEntry]],
) -> tuple[JournalEntry | None, str, str, list[JournalEntry]]:
    """返回 (最佳条目, 匹配方式, 命中串, 所有并列条目)。"""
    # 1) ISSN：最强证据，唯一命中
    for issn in extract_issn_candidates(paper):
        hits = by_issn.get(issn, [])
        if hits:
            return hits[0], "issn", issn, hits

    # 2) 期刊名精确匹配（归一化后完全相等）
    candidates = extract_venue_candidates(paper)
    for candidate in candidates:
        key = normalize_venue(candidate)
        hits = by_name.get(key, [])
        if hits:
            return hits[0], "name_exact", candidate, hits

    # 3) 名称包含匹配：目录名必须是候选串的子集，且候选串不能是会议论文标题
    for candidate in candidates:
        key = normalize_venue(candidate)
        if not key or _CONFERENCE_RE.search(candidate):
            continue
        candidate_tokens = set(key.split())
        if len(candidate_tokens) > 12:
            continue
        matches: list[JournalEntry] = []
        for name_key, entries in by_name.items():
            name_tokens = set(name_key.split())
            if not name_tokens or not name_tokens <= candidate_tokens:
                continue
            if len(name_tokens) < 2 and len(name_key) < 4:
                continue
            # 精度门槛：目录名必须覆盖候选串的多数关键词。
            # 否则会议全名里的 "Information Systems" 会误命中同名期刊
            # （"Advances in Neural Information Processing Systems" → 期刊 INFORMATION SYSTEMS）。
            if len(name_tokens) / len(candidate_tokens) < 0.6:
                continue
            matches.extend(entries)
        if matches:
            return matches[0], "name_contains", candidate, matches
    return None, "", "", []


def _ambiguous(entries: list[JournalEntry], system: str) -> bool:
    """并列命中是否给出不同分区（同一期刊的多个类别**不算**歧义）。

    例如 2D Materials 在 JCR 中有 Q2/Q3/Q2 三个类别，这是同一本期刊的正常
    多类别记录，应报"最优 Q2 + 完整类别"，而不是 AMBIGUOUS。
    只有**不同目录条目**给出不同的最优分区才算歧义。
    """
    values: set[Any] = set()
    for entry in entries[:20]:
        if system == "jcr":
            quartiles = [q for _name, q, _rank in entry.jcr_categories]
            values.add(min(quartiles, key=lambda q: int(q[1])) if quartiles else None)
        else:
            values.add(entry.cas_major_quartile)
    return len(values) > 1


def _base_result(
    paper: dict[str, Any],
    catalog: SCICatalog | None,
    year: int | None,
    year_ok: bool,
    year_basis: str,
    candidates: list[str],
) -> dict[str, Any]:
    return {
        "title": paper.get("title") or "",
        "year": year,
        "catalog_version": catalog.version if catalog else "",
        "catalog_year": catalog.applicable_from if catalog else None,
        "year_basis": year_basis,
        "year_note": {
            "latest-available": "论文年份早于目录年份，按最新可用目录判定（历史分区仅供参考）",
            "latest-available-lag": (
                f"论文年份 {year} 晚于目录年份 {catalog.applicable_from}，"
                "按最新可用目录判定，并非发表当年的分区"
            ),
            "no-catalog": "论文年份晚于可用目录，不套用旧目录",
        }.get(year_basis, ""),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "venue_candidates": candidates[:6],
        "issn_candidates": extract_issn_candidates(paper)[:4],
        "year_covered": year_ok,
    }


def _empty_system_result(status: str, note: str, source_sha256: str = "") -> dict[str, Any]:
    return {
        "status": status,
        "quartile": None,
        "journal": None,
        "issn": None,
        "match_mode": None,
        "match_note": note,
        "source_file_sha256": source_sha256,
        "evidence": None,
    }


def _looks_like_journal_name(phrase: str) -> bool:
    """大小写启发式：期刊名在正文里通常是 Title Case 或全大写。

    这一步专门防止把摘要里的普通词组当成期刊：
    "cognitive science"、"machine translation tasks" 都是小写，
    而《Cognitive Science》《Machine Translation》的刊名会大写。
    """
    tokens = [word for word in re.findall(r"[A-Za-z0-9]+", phrase)]
    if len(tokens) < 2:
        return False
    substantive = [word for word in tokens if len(word) > 3]
    if not substantive:
        return False
    initials_upper = sum(1 for word in substantive if word[0].isupper())
    return initials_upper == len(substantive) or all(word.isupper() for word in substantive)


def infer_venue_from_text(text: str) -> str:
    """从论文首页文本里推断**目录里存在**的期刊名（只接受高置信度匹配）。

    本地导入的 PDF 往往没有检索元数据，但首页常印着期刊全名。这里用
    2~6 词的连续短语与两套目录的期刊名做**精确短语**匹配（不是词集合匹配，
    避免正文里偶然出现 "Nature" 之类单词就误判），并要求原文大小写像刊名。

    找不到就返回空串；返回的名称仍要经过 ``evaluate_paper`` 的正常判定流程。
    """
    catalog = get_registry()
    if catalog is None or not text:
        return ""
    excerpt = text[:6000]
    words = excerpt.split()
    if len(words) < 2:
        return ""
    grams: set[str] = set()
    # 长刊名（如 IEEE Transactions on Pattern Analysis and Machine Intelligence）
    # 归一化后有 8 个词，n-gram 上限要覆盖到 10。
    for size in (10, 9, 8, 7, 6, 5, 4, 3, 2):
        for start in range(len(words) - size + 1):
            phrase = " ".join(words[start : start + size])
            phrase = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", phrase)
            if not _looks_like_journal_name(phrase):
                continue
            normalized_gram = normalize_venue(phrase)
            # normalize_venue 会删年份/虚词，2 词短语可能退化成 1 词
            # （"Analysis, 2025" → "analysis"），那会误命中单刊名 ANALYSIS。
            if len(normalized_gram.split()) < 2:
                continue
            grams.add(normalized_gram)

    best_key = ""
    best_score = (0, 0)
    for index in (catalog._jcr_name, catalog._cas_name):
        for key in index:
            if key not in grams:
                continue
            # 单词缩写太容易偶然命中，要求 >=2 词或 >=5 字符
            if len(key.split()) < 2 and len(key) < 5:
                continue
            score = (len(key.split()), len(key))
            if score > best_score:
                best_score = score
                best_key = key
    if not best_key:
        return ""
    # 返回目录里的规范期刊名（取 jcr/cas 任一命中条目的原始写法）
    for index in (catalog._jcr_name, catalog._cas_name):
        entries = index.get(best_key)
        if entries:
            return entries[0].journal
    return ""


def evaluate_paper(paper: dict[str, Any]) -> dict[str, Any]:
    """判定单篇论文的 SCI 分区（JCR + 中科院两套）。

    只返回目录事实，不做主观评级；无法确认时返回 UNKNOWN/NOT_LISTED。
    """
    catalog = get_registry()
    raw_year = paper.get("year")
    try:
        year = int(raw_year) if raw_year not in (None, "") else None
    except (TypeError, ValueError):
        year = None

    if catalog is None:
        result = {
            **_base_result(paper, None, year, False, "no-catalog", extract_venue_candidates(paper)),
            "jcr": _empty_system_result(STATUS_UNKNOWN, "SCI 目录不可用"),
            "cas": _empty_system_result(STATUS_UNKNOWN, "SCI 目录不可用"),
        }
        return result

    year_ok, year_basis = catalog.covers_year(year)
    candidates = extract_venue_candidates(paper)
    result = _base_result(paper, catalog, year, year_ok, year_basis, candidates)

    if not year_ok:
        note = (
            f"发表年份 {year} 晚于目录年份 {catalog.applicable_from}，"
            "没有适用的分区目录，不套用旧目录"
        )
        result["jcr"] = _empty_system_result(STATUS_UNKNOWN, note)
        result["cas"] = _empty_system_result(STATUS_UNKNOWN, note)
        return result

    jcr_sha = str((catalog.systems.get("jcr") or {}).get("source_file_sha256", ""))
    cas_sha = str((catalog.systems.get("cas") or {}).get("source_file_sha256", ""))

    # ---------- JCR ----------
    jcr_entry, jcr_mode, jcr_raw, jcr_all = _locate(paper, catalog._jcr_issn, catalog._jcr_name)
    if jcr_entry is None:
        note = (
            "会议/无期刊出处，不适用期刊分区"
            if any(_CONFERENCE_RE.search(item) for item in candidates)
            else ("期刊名/ISSN 已识别但不在 JCR 目录中" if candidates or extract_issn_candidates(paper)
                  else "缺少期刊名或 ISSN，无法判定")
        )
        status = STATUS_NOT_LISTED if (candidates or extract_issn_candidates(paper)) else STATUS_UNKNOWN
        result["jcr"] = _empty_system_result(status, note, jcr_sha)
    elif _ambiguous(jcr_all, "jcr"):
        result["jcr"] = _empty_system_result(STATUS_AMBIGUOUS, "同一期刊匹配到不同 JCR 分区", jcr_sha)
    else:
        categories = list(jcr_entry.jcr_categories)
        quartiles = [q for _name, q, _rank in categories]
        best = min(quartiles, key=lambda q: int(q[1])) if quartiles else None
        result["jcr"] = {
            "status": best or STATUS_NA,
            "quartile": best,
            "journal": jcr_entry.journal,
            "issn": jcr_entry.issn or jcr_entry.eissn or None,
            "match_mode": jcr_mode,
            "match_note": (
                "JCR 按 WoS 类别给出分区；quartile 为最优类别，完整类别见 evidence"
                if len(categories) > 1
                else "JCR 类别分区"
            ),
            "source_file_sha256": jcr_sha,
            "evidence": {
                "matched_text": jcr_raw,
                "entry": jcr_entry.to_dict(),
                "year_basis": year_basis,
            },
        }

    # ---------- 中科院 ----------
    cas_entry, cas_mode, cas_raw, cas_all = _locate(paper, catalog._cas_issn, catalog._cas_name)
    if cas_entry is None:
        note = (
            "会议/无期刊出处，不适用期刊分区"
            if any(_CONFERENCE_RE.search(item) for item in candidates)
            else ("期刊名/ISSN 已识别但不在中科院分区表中" if candidates or extract_issn_candidates(paper)
                  else "缺少期刊名或 ISSN，无法判定")
        )
        status = STATUS_NOT_LISTED if (candidates or extract_issn_candidates(paper)) else STATUS_UNKNOWN
        result["cas"] = _empty_system_result(status, note, cas_sha)
    elif _ambiguous(cas_all, "cas"):
        result["cas"] = _empty_system_result(STATUS_AMBIGUOUS, "同一期刊匹配到不同中科院分区", cas_sha)
    else:
        q = cas_entry.cas_major_quartile
        result["cas"] = {
            "status": f"{q}区" if q else STATUS_NA,
            "quartile": q,
            "major": cas_entry.cas_major,
            "top": cas_entry.cas_top,
            "journal": cas_entry.journal,
            "issn": cas_entry.issn or cas_entry.eissn or None,
            "match_mode": cas_mode,
            "match_note": (
                f"中科院大类分区（{cas_entry.cas_year} 年表）"
                + ("，Top 期刊" if cas_entry.cas_top else "")
            ),
            "source_file_sha256": cas_sha,
            "evidence": {
                "matched_text": cas_raw,
                "entry": cas_entry.to_dict(),
                "year_basis": year_basis,
            },
        }

    return result


def is_sci_q1(verdict: dict[str, Any], system: str = "jcr") -> bool:
    """严格判定：只有明确 Q1（或中科院 1 区）才为 True。"""
    item = verdict.get(system) or {}
    if system == "jcr":
        return item.get("quartile") == "Q1"
    return item.get("quartile") == 1


__all__ = [
    "STATUS_UNKNOWN",
    "STATUS_NOT_LISTED",
    "STATUS_AMBIGUOUS",
    "SCICatalog",
    "JournalEntry",
    "evaluate_paper",
    "describe_registry",
    "get_registry",
    "reload_registry",
    "normalize_issn",
    "extract_issn_candidates",
    "infer_venue_from_text",
    "is_sci_q1",
]
