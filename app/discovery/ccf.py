"""CCF 等级判定引擎（可审计、可追溯、Fail-Closed）。

设计原则
--------
1. **不靠模型判断等级**：等级来自"目录条目 + 目录版本"的确定性匹配。
   任何需要"猜测"的场景一律返回 UNKNOWN，绝不默认判为 A。
2. **证据可追溯**：每次判定都返回命中条目、目录版本、源文件哈希、判定时间、
   匹配说明，前端与日志都能复核。
3. **版本与年份绑定**：论文发表年份决定用哪一版目录；年份落在没有目录覆盖的
   区间（例如 2019 年之前）时返回 UNKNOWN，而不是用现行目录硬套。
4. **Fail-Closed**：下载过滤只放行状态为 ``CCF-A`` 的候选；歧义、缺元数据、
   未知等级一律拒绝，并记录拒绝原因。

数据来源
--------
``resources/ccf/ccf_catalog_<year>.json``，由 ``tools/build_ccf_catalog.py`` 从
CCF 官方发布的《推荐国际学术会议和期刊目录》PDF 解析生成（含源文件 SHA256）。
"""

from __future__ import annotations

import json
import os
import re
import threading
from urllib.parse import urlparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

#: 目录数据位置：``resources/ccf/``（**入库**，保证换机器可用）；
#: ``data/ccf/`` 作为本地覆盖目录（可选，优先级更高）。
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "resources" / "ccf"
LOCAL_OVERRIDE_DIR = PROJECT_ROOT / "data" / "ccf"
ALIAS_FILE = DATA_DIR / "ccf_aliases.json"

# ------------------------------ 判定状态 ------------------------------ #

STATUS_A = "CCF-A"
STATUS_B = "CCF-B"
STATUS_C = "CCF-C"
STATUS_NOT_LISTED = "NOT_LISTED"
STATUS_UNKNOWN = "UNKNOWN"
STATUS_AMBIGUOUS = "AMBIGUOUS"

RANK_TO_STATUS = {"A": STATUS_A, "B": STATUS_B, "C": STATUS_C}

#: 归一化时丢弃的词（不影响匹配的噪声）
#: 只丢弃纯虚词。**不能**丢 conference / journal / international / ieee / acm：
#: 它们区分"会议"与"同名期刊"（ICML 会议 vs 期刊《Machine Learning》）。
_STOPWORDS = {
    "the",
    "of",
    "on",
    "and",
    "in",
    "proceedings",
    "proc",
    "papers",
    "paper",
}

_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")

#: 目录选择策略。默认 ``latest``：所有论文都用现行目录（CCF-2026）判定，
#: 并在结果里标注"非发表当年版本"。设置 ``PAPERFLOW_CCF_CATALOG_POLICY=by-year``
#: 可恢复旧的按年份绑定（2019/2022/2026）。
CATALOG_POLICY_ENV = "PAPERFLOW_CCF_CATALOG_POLICY"


def catalog_policy() -> str:
    value = (os.environ.get(CATALOG_POLICY_ENV) or "latest").strip().lower()
    return "by-year" if value in ("by-year", "strict", "year") else "latest"
_PAREN_RE = re.compile(r"[（(]([^）)]{2,60})[）)]")
_AT_RE = re.compile(r"@\s*([^,，;；]+)")


@dataclass(frozen=True)
class CCFEntry:
    """目录条目。"""

    abbr: str
    full_name: str
    type: str  # conference | journal
    category: str
    rank: str  # A | B | C
    publisher: str = ""
    source_url: str = ""
    aliases: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "abbr": self.abbr,
            "full_name": self.full_name,
            "type": self.type,
            "category": self.category,
            "rank": self.rank,
            "publisher": self.publisher,
            "source_url": self.source_url,
            "aliases": list(self.aliases),
        }


def normalize_venue(text: str) -> str:
    """归一化 venue 字符串，便于与目录条目比对。

    - 小写、去掉标点；
    - 去掉年份（2024、'24 之类不影响匹配的噪声暂不处理，避免误伤缩写）；
    - 去掉常见虚词（the/of/proceedings/…）；
    - 折叠空白。
    """
    value = (text or "").lower()
    value = value.replace("＆", " and ")
    value = re.sub(r"[^0-9a-z一-鿿&/+\- ]+", " ", value)
    value = _YEAR_RE.sub(" ", value)
    tokens = [tok for tok in value.split() if tok and tok not in _STOPWORDS]
    return " ".join(tokens).strip()


class CCFCatalog:
    """单个版本的 CCF 目录。"""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.version: str = payload.get("catalog_version", "unknown")
        self.title: str = payload.get("title", "")
        self.publisher: str = payload.get("publisher", "")
        self.source_page: str = payload.get("source_page", "")
        self.source_sha256: str = payload.get("source_file_sha256", "")
        self.applicable_from: int | None = payload.get("applicable_from")
        self.applicable_to: int | None = payload.get("applicable_to")
        self.notes: list[str] = list(payload.get("notes") or [])
        self.entries: list[CCFEntry] = [
            CCFEntry(
                abbr=item.get("abbr", ""),
                full_name=item.get("full_name", ""),
                type=item.get("type", ""),
                category=item.get("category", ""),
                rank=item.get("rank", ""),
                publisher=item.get("publisher", ""),
                source_url=item.get("source_url", ""),
                aliases=tuple(item.get("aliases") or ()),
            )
            for item in payload.get("entries", [])
        ]
        self._index: dict[str, list[CCFEntry]] = {}
        for entry in self.entries:
            for key in self._keys_for(entry):
                self._index.setdefault(key, []).append(entry)

    @staticmethod
    def _keys_for(entry: CCFEntry) -> Iterable[str]:
        keys = {normalize_venue(entry.abbr), normalize_venue(entry.full_name)}
        for alias in entry.aliases:
            keys.add(normalize_venue(alias))
        return {key for key in keys if key}

    def covers_year(self, year: int | None) -> bool:
        if year is None:
            return False
        if self.applicable_from is not None and year < self.applicable_from:
            return False
        if self.applicable_to is not None and year > self.applicable_to:
            return False
        return True

    def lookup(self, text: str) -> list[tuple[CCFEntry, str, float]]:
        """在目录里查找 venue，返回 [(条目, 匹配方式, 精确度)]。

        匹配方式：``exact``（归一化后完全相等）> ``abbr``（缩写整词命中）>
        ``substring``（条目关键词全部出现在候选串里）。

        精确度 = 命中关键词数 / 候选串关键词数，用于在多个命中之间挑"最贴合"的那个
        （例如 "Advances in Neural Information Processing Systems" 命中 NeurIPS(A)
        比命中 ICONIP(C) 更贴合）。
        """
        normalized = normalize_venue(text)
        if not normalized:
            return []
        candidate_tokens = set(normalized.split())
        if not candidate_tokens:
            return []

        hits: list[tuple[CCFEntry, str, float]] = []
        for key, entries in self._index.items():
            key_tokens = set(key.split())
            if not key_tokens:
                continue
            overlap = key_tokens & candidate_tokens
            if len(overlap) != len(key_tokens):
                # 要求条目关键词**全部**出现，避免 "Computer Vision" 命中 ICCV
                continue
            if key == normalized:
                mode = "exact"
            elif len(key_tokens) == 1 and len(key) >= 3:
                mode = "abbr"
            else:
                mode = "substring"
            precision = len(overlap) / len(candidate_tokens)
            if mode == "substring" and precision < 0.6:
                # 长句里的偶然命中（例如 "Advances in Neural Information Processing
                # Systems" 里的 "Information Systems" 期刊）必须拒绝，否则会误判等级。
                continue
            for entry in entries:
                hits.append((entry, mode, precision))
        return hits

    def describe(self) -> dict[str, Any]:
        return {
            "catalog_version": self.version,
            "title": self.title,
            "publisher": self.publisher,
            "source_page": self.source_page,
            "source_sha256": self.source_sha256,
            "applicable_from": self.applicable_from,
            "applicable_to": self.applicable_to,
            "entry_count": len(self.entries),
            "notes": self.notes,
        }


class CCFRegistry:
    """多版本目录注册表：按发表年份选择适用版本。"""

    def __init__(
        self, data_dir: Path = DATA_DIR, local_dir: Path = LOCAL_OVERRIDE_DIR
    ) -> None:
        self.data_dir = Path(data_dir)
        self.local_dir = Path(local_dir)
        self.catalogs: list[CCFCatalog] = []
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        # 本地覆盖目录优先于仓库内的 resources/ccf
        for base in (self.local_dir, self.data_dir):
            if not base.exists():
                continue
            for path in sorted(base.glob("ccf_catalog_*.json")):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                self.catalogs.append(CCFCatalog(payload))
        # 同版本去重（本地覆盖优先）
        unique: dict[str, CCFCatalog] = {}
        for catalog in self.catalogs:
            unique[catalog.version] = catalog
        self.catalogs = sorted(unique.values(), key=lambda item: item.applicable_from or 0)

    @property
    def current(self) -> CCFCatalog | None:
        """现行目录（适用区间没有结束年份的最新版）。"""
        if not self.catalogs:
            return None
        open_ended = [c for c in self.catalogs if c.applicable_to is None]
        return (open_ended or self.catalogs)[-1]

    def catalog_for_year(self, year: int | None) -> CCFCatalog | None:
        """选择判定目录。

        默认 ``latest``：一律用现行目录（CCF-2026），避免"2025 年论文被判成
        CCF-2022 NOT_LISTED / 2026 年判成 CCF-A"这种同一会议跨年结论漂移。
        设置 ``PAPERFLOW_CCF_CATALOG_POLICY=by-year`` 可恢复按年份绑定。
        """
        if catalog_policy() == "latest":
            return self.current
        if year is None:
            return self.current
        for catalog in self.catalogs:
            if catalog.covers_year(year):
                return catalog
        return None

    def versions(self) -> list[dict[str, Any]]:
        return [catalog.describe() for catalog in self.catalogs]

    def aliases(self) -> dict[str, str]:
        for path in (self.local_dir / "ccf_aliases.json", ALIAS_FILE):
            if not path.exists():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            mapping = payload.get("alias_to_canonical")
            if isinstance(mapping, dict):
                return {str(k): str(v) for k, v in mapping.items()}
        return {}



_REGISTRY: CCFRegistry | None = None
_REGISTRY_LOCK = threading.Lock()
_BUNDLED_REGISTRY: CCFRegistry | None = None


def get_registry() -> CCFRegistry:
    global _REGISTRY
    with _REGISTRY_LOCK:
        if _REGISTRY is None:
            _REGISTRY = CCFRegistry()
        return _REGISTRY


def reload_registry() -> CCFRegistry:
    """重新加载目录（目录更新后调用）。"""
    global _REGISTRY, _BUNDLED_REGISTRY
    with _REGISTRY_LOCK:
        _REGISTRY = CCFRegistry()
        _BUNDLED_REGISTRY = None
        return _REGISTRY


def _get_bundled_registry() -> CCFRegistry:
    """Registry sourced only from versioned repository assets, excluding local overrides."""
    global _BUNDLED_REGISTRY
    with _REGISTRY_LOCK:
        if _BUNDLED_REGISTRY is None:
            _BUNDLED_REGISTRY = CCFRegistry(data_dir=DATA_DIR, local_dir=DATA_DIR)
        return _BUNDLED_REGISTRY


# ------------------------------ Venue 抽取 ------------------------------ #

#: 论文元数据里可能承载 venue 的字段（按可信度排序）
#: 承载 venue 的字段（按可信度排序）：正式发表信息优先于"录用线索"
VENUE_FIELDS = (
    "publication",
    "venue",
    "journal",
    "conference",
    "container_title",
    "venue_hint",
    "source",
)


def extract_venue_candidates(paper: dict[str, Any]) -> list[str]:
    """从论文元数据里抽取候选 venue 串（**最具体的最靠前**）。

    实际数据形态：
    - arXiv：``"Navigating the Future: ... @ CVPR, 2025"``（``@`` 之后是期刊/会议）
    - Crossref：``"Proceedings of the 2019 IEEE/CVF Conference ... (CVPR)"``
    - OpenAlex：直接是 venue 名

    顺序很重要：先试 ``@`` 之后的部分与括注里的缩写，再试整串——整串里往往
    混着论文标题，直接整串匹配容易误命中别的 venue。
    """
    specific: list[str] = []
    whole: list[str] = []

    def add(bucket: list[str], value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in bucket:
                bucket.append(text)

    for field_name in VENUE_FIELDS:
        raw = paper.get(field_name)
        if not isinstance(raw, str) or not raw.strip():
            continue
        add(whole, raw)
        at_match = _AT_RE.search(raw)
        if at_match:
            add(specific, at_match.group(1))
        for paren in _PAREN_RE.findall(raw):
            add(specific, paren)
        for part in re.split(r"[,，;；]", raw):
            add(specific, part.strip())
        # "Title @ Venue, 2025" → "Venue"
        if " @ " in raw:
            add(specific, raw.rsplit(" @ ", 1)[1])

    candidates: list[str] = []
    for value in specific + whole:
        cleaned = _strip_venue_prefix(value)
        for item in (cleaned, value):
            if item and item not in candidates:
                candidates.append(item)
    return candidates


#: arXiv comment 常见前缀（"Accepted to CVPR 2025" → "CVPR 2025"）
_VENUE_PREFIX_RE = re.compile(
    r"^(accepted\s+(to|at)\s+|to\s+appear\s+(in|at)\s+|published\s+(at|in)\s+|"
    r"presented\s+at\s+|accepted\s+for\s+|to\s+appear\s+at\s+)",
    re.IGNORECASE,
)


def _strip_venue_prefix(text: str) -> str:
    """去掉"已录用至/发表于"等前缀，保留真正的会议名。"""
    value = (text or "").strip()
    cleaned = _VENUE_PREFIX_RE.sub("", value).strip()
    return cleaned or value


def _judge_with_catalog(
    paper: dict[str, Any],
    catalog: CCFCatalog,
    alias_map: dict[str, str],
) -> dict[str, Any]:
    """在指定目录里匹配 venue。"""
    candidates = extract_venue_candidates(paper)
    matched: list[tuple[CCFEntry, str, str, float]] = []  # (条目, 模式, 命中串, 精确度)

    for candidate in candidates:
        alias_target = alias_map.get(candidate.strip())
        lookup_text = alias_target or candidate
        hits = catalog.lookup(lookup_text)
        if not hits:
            continue
        for entry, mode, precision in hits:
            matched.append((entry, mode, candidate, precision))
        break

    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    base = {
        "checked_at": checked_at,
        "catalog_version": catalog.version,
        "catalog_source": catalog.source_page,
        "catalog_source_sha256": catalog.source_sha256,
        "venue_candidates": candidates[:6],
    }

    if not matched:
        # 有 venue 但目录里没有 → NOT_LISTED（明确不是 A）；没有 venue → UNKNOWN
        status = STATUS_NOT_LISTED if candidates else STATUS_UNKNOWN
        note = (
            "venue 已识别但不在该版本目录中（非 CCF 收录）"
            if candidates
            else "来源信息不足或无法确认 venue"
        )
        return {
            **base,
            "status": status,
            "rank": None,
            "venue_raw": candidates[0] if candidates else "",
            "venue_canonical": None,
            "venue_type": None,
            "venue_category": None,
            "matched_entry": None,
            "match_mode": None,
            "match_note": note,
        }

    def _best(subset: list[tuple[CCFEntry, str, str, float]]) -> list[tuple[CCFEntry, str, str, float]]:
        mode_rank = {"exact": 0, "abbr": 1, "substring": 2}
        best_mode = min(mode_rank.get(item[1], 3) for item in subset)
        subset = [item for item in subset if mode_rank.get(item[1], 3) == best_mode]
        # 类型提示：venue 串里出现 conference/proceedings → 会议条目优先；
        # 出现 journal/transactions → 期刊条目优先。
        hint = " ".join(item[2] for item in subset).lower()
        want_type = ""
        if re.search(r"\b(conference|proceedings|symposium|workshop|congress)\b", hint):
            want_type = "conference"
        elif re.search(r"\b(journal|transactions|letters|magazine)\b", hint):
            want_type = "journal"
        if want_type:
            narrowed = [item for item in subset if item[0].type == want_type]
            if narrowed:
                subset = narrowed
        best_precision = max(item[3] for item in subset)
        subset = [item for item in subset if abs(item[3] - best_precision) < 1e-9]
        return subset

    resolved = _best(matched)
    ranks = {entry.rank for entry, _mode, _raw, _p in resolved}
    entry, mode, raw = resolved[0][0], resolved[0][1], resolved[0][2]
    if len(ranks) > 1:
        return {
            **base,
            "status": STATUS_AMBIGUOUS,
            "rank": None,
            "venue_raw": raw,
            "venue_canonical": None,
            "venue_type": None,
            "venue_category": None,
            "matched_entry": None,
            "match_mode": mode,
            "match_note": "同一 venue 在目录中匹配到多个不同等级条目，判定歧义",
            "candidates": [
                {"abbr": e.abbr, "rank": e.rank, "category": e.category, "type": e.type}
                for e, _m, _r, _p in resolved
            ],
        }

    status = RANK_TO_STATUS.get(entry.rank, STATUS_UNKNOWN)
    return {
        **base,
        "status": status,
        "rank": entry.rank,
        "venue_raw": raw,
        "venue_canonical": entry.full_name,
        "venue_type": entry.type,
        "venue_category": entry.category,
        "matched_entry": entry.to_dict(),
        "match_mode": mode,
        "match_note": {
            "exact": "venue 与目录条目完全一致",
            "abbr": "venue 缩写与目录条目一致",
            "substring": "目录条目全称出现在 venue 字符串中",
        }.get(mode, mode),
    }


def evaluate_paper(
    paper: dict[str, Any], *, registry: CCFRegistry | None = None,
    aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """判定单篇论文的 CCF 等级，返回可追溯的结果。

    返回字段（题目要求的"每篇论文必须返回"）：
    论文标题、出版年份、Venue 全称、Venue 标准名称、CCF 等级、目录版本、
    数据来源、匹配证据、判断时间、判断状态、匹配说明。
    """
    registry = registry or get_registry()
    alias_map = registry.aliases() if aliases is None else aliases
    year = paper.get("year")
    try:
        year_int = int(year) if year not in (None, "") else None
    except (TypeError, ValueError):
        year_int = None

    policy = catalog_policy()
    catalog = registry.catalog_for_year(year_int)
    if catalog is None:
        checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        current = registry.current
        return {
            "title": paper.get("title") or "",
            "year": year_int,
            "venue_raw": "",
            "venue_canonical": None,
            "venue_type": None,
            "venue_category": None,
            "status": STATUS_UNKNOWN,
            "rank": None,
            "catalog_version": current.version if current else "",
            "catalog_source": current.source_page if current else "",
            "catalog_source_sha256": current.source_sha256 if current else "",
            "matched_entry": None,
            "match_mode": None,
            "match_note": f"发表年份 {year_int} 没有可用的目录版本（现有目录起始于 "
            f"{current.applicable_from if current else '—'}），无法确认等级",
            "checked_at": checked_at,
            "venue_candidates": [],
            "catalog_policy": policy,
            "year_basis": "no-catalog",
        }

    result = _judge_with_catalog(paper, catalog, alias_map)
    year_basis = (
        "exact" if year_int == catalog.applicable_from else "latest-available"
    )
    if policy == "latest" and year_basis == "latest-available":
        result["match_note"] = (
            (result.get("match_note") or "")
            + f"（论文年份 {year_int}，按现行目录 {catalog.version} 判定，非发表当年版本）"
        )
    return {
        "title": paper.get("title") or "",
        "year": year_int,
        **result,
        "catalog_policy": policy,
        "year_basis": year_basis,
    }


def is_ccf_a(verdict: dict[str, Any]) -> bool:
    """严格判定：只有明确 CCF-A 才为 True（Fail-Closed）。"""
    return verdict.get("status") == STATUS_A


_STRICT_METADATA_SOURCES = {"crossref", "openalex", "semantic_scholar"}


def evaluate_strict_paper(paper: dict[str, Any]) -> dict[str, Any]:
    """CCF-A admission check for strict search/download paths.

    Strict admission deliberately uses only the structured ``publication`` field
    from a bibliographic source. It ignores ``venue_hint``, PDF guesses and LLM
    extracted venues. A directory match must be exact or abbreviation-level and
    backed by the official CCF source URL plus a SHA256 fingerprint.
    """
    sources = paper.get("sources") or []
    if isinstance(sources, str):
        sources = [sources]
    source = str(paper.get("source") or "")
    trusted = _STRICT_METADATA_SOURCES.intersection({str(s).lower() for s in sources} | {source.lower()})
    publication = str(paper.get("publication") or "").strip()
    if paper.get("venue_source") == "llm_extracted":
        verdict = evaluate_paper({"title": paper.get("title"), "year": paper.get("year")},
                                 registry=_get_bundled_registry(), aliases={})
        verdict.update(strict_eligible=False, strict_rejection_reason="期刊/会议名来自 LLM 抽取，不能作为严格模式依据")
        return verdict
    if not publication or not trusted:
        verdict = evaluate_paper({"title": paper.get("title"), "year": paper.get("year")},
                                 registry=_get_bundled_registry(), aliases={})
        reason = "缺少结构化期刊/会议名" if not publication else "出处来源不是受信任的书目数据源"
        verdict.update(strict_eligible=False, strict_rejection_reason=reason)
        return verdict

    # Never pass venue_hint/source/journal aliases here: only the publication
    # field is eligible evidence for the strict gate.
    strict_registry = _get_bundled_registry()
    verdict = evaluate_paper({"title": paper.get("title"), "year": paper.get("year"),
                              "publication": publication}, registry=strict_registry, aliases={})
    matched = verdict.get("matched_entry") or {}
    host = urlparse(str(verdict.get("catalog_source") or "")).hostname or ""
    official_source = host.lower() == "www.ccf.org.cn" or host.lower() == "ccf.org.cn"
    fingerprint_ok = bool(re.fullmatch(r"[0-9a-fA-F]{64}", str(verdict.get("catalog_source_sha256") or "")))
    normalized_raw = normalize_venue(str(verdict.get("venue_raw") or ""))
    directory_keys = {
        normalize_venue(str(value))
        for value in [matched.get("abbr"), matched.get("full_name"), *(matched.get("aliases") or [])]
        if value
    }
    # An abbreviation embedded in arbitrary prose is a fuzzy hit. For strict
    # admission, the extracted candidate itself must equal an official entry key.
    exact_match = bool(normalized_raw and normalized_raw in directory_keys)
    eligible = bool(
        verdict.get("status") in {STATUS_A, STATUS_B, STATUS_C}
        and verdict.get("rank") == matched.get("rank")
        and exact_match
        and official_source
        and fingerprint_ok
    )
    reason = "" if eligible else (
        "CCF 目录来源或 SHA256 证据缺失/未验证" if not (official_source and fingerprint_ok)
        else "严格模式只接受目录缩写或全名的精确匹配" if verdict.get("status") == STATUS_A and not exact_match
        else verdict.get("match_note") or "目录未确认该出处为 CCF-A"
    )
    verdict.update(strict_eligible=eligible, strict_rejection_reason=reason,
                   strict_metadata_source=sorted(trusted))
    return verdict


def describe_registry() -> dict[str, Any]:
    registry = get_registry()
    return {
        "versions": registry.versions(),
        "current": registry.current.version if registry.current else None,
        "catalog_policy": catalog_policy(),
        "alias_count": len(registry.aliases()),
    }


__all__ = [
    "STATUS_A",
    "STATUS_B",
    "STATUS_C",
    "STATUS_NOT_LISTED",
    "STATUS_UNKNOWN",
    "STATUS_AMBIGUOUS",
    "CCFEntry",
    "CCFCatalog",
    "CCFRegistry",
    "get_registry",
    "reload_registry",
    "normalize_venue",
    "extract_venue_candidates",
    "evaluate_paper",
    "is_ccf_a",
    "evaluate_strict_paper",
    "describe_registry",
    "catalog_policy",
]
