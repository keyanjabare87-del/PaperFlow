"""用户意图解析：自然语言 → 结构化检索参数。

为什么需要这一层，而不是直接把用户原话丢给检索接口：

1. 用户说的是中文、提到的是年份区间和"优先关注"，而四个数据源只接受
   英文查询词与结构化过滤参数；
2. 「优先关注对齐和融合」是**偏好**，不是过滤条件——当成 filter 会把
   大量相关论文筛掉，当成 topic 又会稀释主题词。

解析策略：Qwen 负责语义（翻译、识别偏好、判断质量要求），Python 负责
校验与兜底（年份合法、数据源合法、条数钳制）。模型不可用时降级为规则解析，
并在 ``intent_notes`` 里如实写明降级了哪一部分——**不静默降级**。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from string import Template
from typing import Any

from ..discovery.schemas import (
    ALL_PAPER_TYPES,
    ALL_SOURCES,
    PAPER_TYPE_UNKNOWN,
    SearchQuery,
)

PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "workflow_intent.txt"

#: 单次检索条数的硬上限（与 WorkflowOptions 保持一致）
MAX_LIMIT = 100

#: 年份合理区间。超出说明模型或正则抓错了（如把 "2014" 当成年份区间端点）。
MIN_YEAR = 1950

#: 中文数字 → 整数（「近三年」这类表达）
_CN_NUMERALS = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

#: 年份区间：2023-2026 / 2023–2026 / 2023—2026 / 2023 至 2026 / 2023 to 2026
_YEAR_RANGE_RE = re.compile(
    r"((?:19|20)\d{2})\s*(?:[-–—~～]|至|到|to)\s*((?:19|20)\d{2})",
    re.IGNORECASE,
)

#: 近 N 年：近三年 / 最近 5 年 / 过去三年
_RECENT_RE = re.compile(r"(?:最近|近|过去)\s*([一二两三四五六七八九十]|\d{1,2})\s*年")

#: 单一年份起算：2023 年以来 / 2023 年至今 / since 2023
_SINCE_RE = re.compile(
    r"((?:19|20)\d{2})\s*(?:年)?\s*(?:以来|至今|之后|以后|起)|since\s+((?:19|20)\d{2})",
    re.IGNORECASE,
)

#: 单一年份：2024 / 2024 年（既不是区间也不是"以来"）
_SINGLE_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)\s*年?")

#: 偏好从句：「优先关注 X 和 Y」「重点关注 X、Y」
_FOCUS_RE = re.compile(
    r"(?:优先关注|优先考虑|重点关注|尤其关注|特别关注|侧重|主要关注|focus(?:ing)?\s+on)\s*[：:]?\s*([^，。；;,.!?]+)",
    re.IGNORECASE,
)

#: 开头的礼貌语与动作动词
_LEAD_RE = re.compile(
    r"^(?:请|麻烦|帮我|帮忙|我想|我要|想|需要|麻烦你|劳驾|给我)+"
    r"|^(?:搜索|检索|查找|搜集|收集|找|搜|查|download|search|find|collect|retrieve)+"
    r"|^(?:一下|一些|几篇|一批)"
)

#: 字段化的尾部修饰（领域/质量/文献类型）
#: 英文部分必须带 ``\b``：否则 "neural network" 末尾的 "work" 会被当作
#: 文献类型词删掉，变成 "neural net"——这类错误在检索时不会被报错，
#: 只会悄悄降低召回。
_TAIL_RE = re.compile(
    r"(?:领域|方向|方面|主题)?(?:的)?"
    r"(?:高质量|高水平|顶级|经典|重要|最新|相关|优秀)?"
    r"(?:的)?"
    r"(?:学术)?"
    r"(?:论文|文献|文章|研究|工作|\b(?:papers?|articles?|literature|works?|surveys?))"
    r"\s*$",
    re.IGNORECASE,
)

#: 只保留有意义的主题字符
_PUNCT_EDGE_RE = re.compile(r"^[\s\-–—·•,;:，。；：、（）()\[\]{}\"'“”‘’]+|[\s\-–—·•,;:，。；：、（）()\[\]{}\"'“”‘’]+$")

#: 判断是否中文
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


@dataclass
class Intent:
    """意图解析结果。

    ``topic`` 与 ``topic_original`` 分开保存：前者用于检索（英文），
    后者用于展示与人工核对——否则用户会看到"自己的问题被悄悄改写了"。
    """

    topic: str
    topic_original: str = ""
    year_from: int | None = None
    year_to: int | None = None
    authors: list[str] = field(default_factory=list)
    venue: str | None = None
    paper_type: str | None = None
    limit: int = 20
    sources: list[str] | None = None
    open_access_only: bool = False
    min_citation_count: int | None = None
    sort_by: str = "relevance"
    focus_terms: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: 解析方式：llm（含 llm+fallback）/ rules
    parsed_by: str = "rules"

    def to_search_query(self, limit: int | None = None) -> SearchQuery:
        """转成检索模块的查询对象（构造时自带校验）。"""
        return SearchQuery(
            topic=self.topic,
            year_from=self.year_from,
            year_to=self.year_to,
            authors=list(self.authors),
            venue=self.venue,
            paper_type=self.paper_type if self.paper_type != PAPER_TYPE_UNKNOWN else None,
            limit=int(limit or self.limit),
            sources=list(self.sources) if self.sources else None,
            open_access_only=bool(self.open_access_only),
            min_citation_count=self.min_citation_count,
            sort_by=self.sort_by,
        )

    def describe(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "topic_original": self.topic_original,
            "year_from": self.year_from,
            "year_to": self.year_to,
            "authors": list(self.authors),
            "venue": self.venue,
            "paper_type": self.paper_type,
            "limit": self.limit,
            "sources": list(self.sources) if self.sources else None,
            "open_access_only": self.open_access_only,
            "min_citation_count": self.min_citation_count,
            "sort_by": self.sort_by,
            "focus_terms": list(self.focus_terms),
            "parsed_by": self.parsed_by,
            "notes": list(self.notes),
        }


# --------------------------------------------------------------------------- #
# 规则解析（无模型时的兜底，也是模型结果的校验基线）
# --------------------------------------------------------------------------- #


def _cn_to_int(text: str) -> int | None:
    text = (text or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if text == "十":
        return 10
    if text.startswith("十"):
        rest = _CN_NUMERALS.get(text[1:])
        return 10 + rest if rest else None
    if text.endswith("十"):
        head = _CN_NUMERALS.get(text[:-1])
        return head * 10 if head else None
    return _CN_NUMERALS.get(text)


def _strip_noise(text: str) -> str:
    """去掉礼貌语、动作动词、年份、偏好从句与字段化尾部。"""
    cleaned = text.strip()
    for _ in range(4):  # 反复剥离，处理 "请帮我搜索…的论文" 这类叠加修饰
        before = cleaned
        cleaned = _YEAR_RANGE_RE.sub(" ", cleaned)
        cleaned = _RECENT_RE.sub(" ", cleaned)
        cleaned = _SINCE_RE.sub(" ", cleaned)
        cleaned = _SINGLE_YEAR_RE.sub(" ", cleaned)
        cleaned = _FOCUS_RE.sub(" ", cleaned)
        cleaned = _LEAD_RE.sub("", cleaned.strip())
        cleaned = _TAIL_RE.sub("", cleaned.strip())
        cleaned = _PUNCT_EDGE_RE.sub("", cleaned.strip())
        # 年份剥离后常留下孤立的「年」或量词
        cleaned = re.sub(r"^[年\s、,，]+|[年\s、,，]+$", "", cleaned)
        if cleaned == before:
            break
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_focus(text: str) -> list[str]:
    """提取「优先关注 X 和 Y」中的偏好词（保持原文语言）。"""
    terms: list[str] = []
    for match in _FOCUS_RE.finditer(text):
        chunk = match.group(1)
        for part in re.split(r"[和与及、,，/]|and", chunk):
            term = part.strip(" 的了等")
            if 2 <= len(term) <= 30 and term not in terms:
                terms.append(term)
    return terms[:5]


def _extract_years(text: str, current_year: int) -> tuple[int | None, int | None, list[str]]:
    notes: list[str] = []

    match = _YEAR_RANGE_RE.search(text)
    if match:
        return int(match.group(1)), int(match.group(2)), notes

    recent = _RECENT_RE.search(text)
    if recent:
        span = _cn_to_int(recent.group(1))
        if span and 1 <= span <= 50:
            notes.append(f"「近 {span} 年」按当前年份 {current_year} 换算为年份区间")
            return current_year - span + 1, current_year, notes

    since = _SINCE_RE.search(text)
    if since:
        year = int(since.group(1) or since.group(2))
        notes.append(f"「{year} 年以来」按起始年份处理，结束年份不限")
        return year, None, notes

    # 只提到一个年份：按「该年」处理。用户说「2024 年的论文」时，
    # 把 2024 当成年份区间端点才符合意图；此前会退化成"不限年份"，
    # 等于把检索条件悄悄丢了。
    single = _SINGLE_YEAR_RE.search(text)
    if single:
        year = int(single.group(1))
        if MIN_YEAR <= year <= current_year + 2:
            notes.append(f"仅提到 {year} 年，按该年份检索（{year}–{year}）")
            return year, year, notes

    return None, None, notes


def rule_intent(query: str, current_year: int | None = None) -> Intent:
    """纯规则解析。用于模型不可用时的兜底，也用于校验模型输出。"""
    year = int(current_year or datetime.now().year)
    year_from, year_to, notes = _extract_years(query, year)

    topic = _strip_noise(query)
    if not topic:
        notes.append("未能从输入中提取出检索主题，已回退为原始输入")
        topic = query.strip()

    focus = _extract_focus(query)
    if focus and _CJK_RE.search(" ".join(focus)):
        notes.append(
            "本地模型不可用，偏好词未能翻译为英文；"
            f"「{'、'.join(focus)}」可能匹配不到英文论文，偏好前置效果受限"
        )

    if _CJK_RE.search(topic):
        notes.append("主题为中文且未翻译，英文数据源（arXiv/OpenAlex/Crossref）召回率可能偏低")

    return Intent(
        topic=topic,
        topic_original=query.strip(),
        year_from=year_from,
        year_to=year_to,
        focus_terms=focus,
        notes=notes,
        parsed_by="rules",
    )


# --------------------------------------------------------------------------- #
# 模型解析
# --------------------------------------------------------------------------- #


def _render_prompt(query: str, current_year: int) -> str:
    template = Template(PROMPT_PATH.read_text(encoding="utf-8"))
    return template.safe_substitute(
        query=query,
        current_year=current_year,
        max_limit=MAX_LIMIT,
        sources=", ".join(ALL_SOURCES),
    )


def _as_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_str_list(value: Any, limit: int = 10) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw: list[Any] = re.split(r"[，,;；、]", value)
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        return []
    out: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out[:limit]


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y", "是"}
    return bool(value)


def merge_intent(data: dict[str, Any], fallback: Intent, current_year: int) -> Intent:
    """把模型输出并入规则结果，并做**逐字段校验**。

    原则：模型只提供它比规则更擅长的部分（翻译、偏好、质量判断），
    凡是模型没给或给了非法值的字段，一律保留规则结果——而不是把用户的
    检索条件清空。
    """
    notes: list[str] = list(fallback.notes)

    topic = _as_str(data.get("topic")) or fallback.topic
    topic_original = _as_str(data.get("topic_zh")) or fallback.topic_original

    # 年份：**规则优先**。
    # 规则解析（_extract_years）是确定性的；Qwen3:4B 在 temperature=0 下仍会给出
    # 不同年份（实测同一 query 两次得到 2024 vs 2023，即"近三年"被解释成 3 年或 4 年），
    # 而两个结果都能通过下面的合法性校验，导致**检索范围不可复现**。
    # 因此规则能解析出年份时忽略模型值，并把差异记进 notes 供排查。
    model_year_from = _as_int(data.get("year_from"))
    model_year_to = _as_int(data.get("year_to"))
    if fallback.year_from is not None or fallback.year_to is not None:
        year_from, year_to = fallback.year_from, fallback.year_to
        if (model_year_from, model_year_to) != (year_from, year_to):
            notes.append(
                f"年份区间以规则解析为准（{year_from}~{year_to}），"
                f"忽略模型给出的 {model_year_from}~{model_year_to}"
            )
    else:
        year_from, year_to = model_year_from, model_year_to

    if year_from is not None and year_to is not None and year_from > year_to:
        notes.append(f"模型给出的年份倒置（{year_from}>{year_to}），已自动对调")
        year_from, year_to = year_to, year_from

    for label, value in (("起始", year_from), ("结束", year_to)):
        if value is not None and not (MIN_YEAR <= value <= current_year + 2):
            notes.append(f"{label}年份 {value} 超出合理范围，已忽略")
            if label == "起始":
                year_from = None
            else:
                year_to = None

    authors = _as_str_list(data.get("authors"), limit=5) or fallback.authors

    venue = _as_str(data.get("venue"))
    if venue and len(venue) > 60:
        notes.append("会议/期刊名过长（>60 字符），已忽略")
        venue = None
    venue = venue or fallback.venue

    paper_type = _as_str(data.get("paper_type"))
    if paper_type:
        paper_type = paper_type.strip().lower().replace("_", "-")
        if paper_type not in ALL_PAPER_TYPES:
            notes.append(f"论文类型 {paper_type!r} 不在受控词表内，已忽略")
            paper_type = None
    paper_type = paper_type or fallback.paper_type

    limit = _as_int(data.get("limit"))
    if limit is None:
        limit = fallback.limit
    limit = max(1, min(limit, MAX_LIMIT))

    sources = _as_str_list(data.get("sources"))
    if sources:
        invalid = [item for item in sources if item not in ALL_SOURCES]
        sources = [item for item in sources if item in ALL_SOURCES]
        if invalid:
            notes.append(f"忽略未知数据源：{', '.join(invalid)}")
    sources = sources or fallback.sources

    sort_by = (_as_str(data.get("sort_by")) or fallback.sort_by).lower()
    if sort_by not in SearchQuery.SORT_MODES:
        notes.append(f"排序方式 {sort_by!r} 不支持，已回退为 relevance")
        sort_by = "relevance"

    focus_terms = _as_str_list(data.get("focus_terms"), limit=5) or fallback.focus_terms
    # 走到这里说明模型可用；若模型仍返回中文偏好词，说明它没按要求翻译
    if focus_terms and _CJK_RE.search(" ".join(focus_terms)):
        notes.append("偏好词含中文，可能匹配不到英文论文（模型未翻译）")
    # 规则阶段的"未翻译"提示此时已不适用
    notes = [note for note in notes if "本地模型不可用" not in note and "主题为中文且未翻译" not in note]

    model_note = _as_str(data.get("notes"))
    if model_note:
        notes.append(f"模型理解：{model_note}")

    return Intent(
        topic=topic,
        topic_original=topic_original,
        year_from=year_from,
        year_to=year_to,
        authors=authors,
        venue=venue,
        paper_type=paper_type,
        limit=limit,
        sources=sources,
        open_access_only=_as_bool(data.get("open_access_only")),
        min_citation_count=_as_int(data.get("min_citation_count")),
        sort_by=sort_by,
        focus_terms=focus_terms,
        notes=notes,
        parsed_by="llm",
    )


def parse_intent(
    query: str,
    *,
    client: Any | None = None,
    current_year: int | None = None,
    max_candidates: int = 20,
) -> Intent:
    """解析用户输入。

    Args:
        query: 用户原话。
        client: ``OllamaClient`` 实例；None 表示不调用模型（纯规则）。
        current_year: 用于换算「近三年」，测试时固定。
        max_candidates: 候选上限，用于钳制 ``limit``。

    Returns:
        已校验的 :class:`Intent`。**任何失败都不抛异常**，而是降级为规则结果
        并在 ``notes`` 里写明原因——检索不该因为模型服务抖动而无法进行。
    """
    text = (query or "").strip()
    if not text:
        raise ValueError("检索需求不能为空")

    year = int(current_year or datetime.now().year)
    fallback = rule_intent(text, current_year=year)

    if client is None:
        fallback.limit = max(1, min(max_candidates, MAX_LIMIT))
        return fallback

    # ---- 规则短路（Phase 4，O-02）----
    # 实测：意图解析的 LLM 调用固定耗时 5.4–6.8s，而规则解析是纯 Python。
    # 规则的 note 只有两类：信息性（单年份换算/近 N 年换算）与阻断性
    # （中文主题未翻译——英文源召回受影响）。英文主题的 note 要么为空、
    # 要么是信息性的，规则结果与 LLM 等价（LLM 也只是把主题翻译后填 focus 词），
    # 因此对英文主题直接走规则，省掉一次 5s 级调用。
    if fallback.topic and not _CJK_RE.search(fallback.topic):
        fallback.parsed_by = "rules"
        fallback.limit = max(1, min(max_candidates, MAX_LIMIT))
        if not fallback.focus_terms:
            # 对齐 LLM 行为：取主题里最长的几个词作偏好词（搜索前置排序用）
            tokens = [t for t in re.split(r"[^A-Za-z0-9]+", fallback.topic_original.lower()) if len(t) >= 4]
            fallback.focus_terms = sorted(set(tokens), key=len, reverse=True)[:3]
        # 清掉规则剥离年份后残留的尾点（LLM 路径本来就会清理）
        fallback.topic = re.sub(r"[\s.,;:]+$", "", fallback.topic).strip()
        return fallback

    try:
        raw = client.generate(
            _render_prompt(text, year),
            format="json",
            think=False,
            num_predict=320,
            temperature=0.0,
        )
        # 复用分析模块已有的清洗/提取逻辑，避免再写一套 JSON 容错
        from ..analysis.paper_analyzer import extract_json_object, strip_model_noise

        payload = json.loads(extract_json_object(strip_model_noise(raw)) or "{}")
        if not isinstance(payload, dict):
            raise ValueError("模型返回的不是 JSON 对象")
    except Exception as exc:  # 模型离线、超时、返回非 JSON 都走降级
        fallback.notes.append(
            f"意图解析降级为规则模式：{type(exc).__name__}: {str(exc)[:120]}"
        )
        fallback.limit = max(1, min(max_candidates, MAX_LIMIT))
        return fallback

    intent = merge_intent(payload, fallback, year)
    intent.limit = max(1, min(intent.limit, max_candidates, MAX_LIMIT))
    return intent
