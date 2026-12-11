"""引用校验：把模型输出切成「可用的事实」与「被拒绝的编造」。

复用关系：
- 结构校验（ID 是否存在、quote 与 ID 是否匹配、quote 是否为证据子串）直接调用
  ``app.rag.citation_validator.validate_citations``——这是阶段 0 审计里唯一
  "机器可验证"的反幻觉机制，不重写。
- 文本归一化复用 ``app.analysis.analysis_service.normalize_for_match``
  （阶段 3 为 PDF 连字/跨页断词/页眉页脚做过实测调优）。

为什么要在调用校验器**之前**做归一化：
    RAG 校验器要求 quote 是证据的**精确子串**。PDF 抽出的文本里，同一句话可能是
    ``position-\\nwise``、``N = 6``、``ﬁrst``。模型抄写时几乎不会保留这些排版痕迹，
    精确匹配会把**真证据**判成假的（阶段 3 实测：4/9 误杀）。
    因此两边都先归一化，再交给校验器判定"是否包含"。

代价（与阶段 3 一致，必须写清楚）：
    归一化后无法区分"标点级抄写错误"与"PDF 排版差异"。所以校验通过只代表
    "这段文字确实出现在该证据中"，不代表逐字符无误。报告里对非精确匹配的引用
    标注 ``exact=False``，读者可自行核对。
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Sequence

from app.analysis.analysis_service import normalize_for_match, strip_page_furniture
from app.rag.citation_validator import validate_citations

from .schemas import (
    LABEL_FACT,
    LABEL_INFERENCE,
    LABEL_SUGGESTION,
    LABEL_LABELS,
    Citation,
    Evidence,
    Statement,
)

#: 引文最短长度（归一化后字符数）。太短的片段在任何论文里都能匹配，校验没有意义。
MIN_QUOTE_CHARS = 15

#: 合法标签集合
LABELS = (LABEL_FACT, LABEL_INFERENCE, LABEL_SUGGESTION)


class CitationError(RuntimeError):
    """引用校验过程本身出错（不是"内容不合格"）。"""


def build_evidence_map(evidence: Sequence[Evidence]) -> dict[str, Evidence]:
    return {item.evidence_id: item for item in evidence}


def _normalized(text: str) -> str:
    """归一化：先剥页眉页脚与图注，再折叠标点空白。"""
    return normalize_for_match(strip_page_furniture(text or ""))


#: 结论中的数值（含小数与百分号）。用于拦截"引文里没有这个数"的编造。
_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*%?")

#: 结论里的**定位性数字**（章节号 / 页码 / 图表编号 / 公式编号）。
#: 它们不是事实数值，不应参与数值校验——否则"第 3 节提出了…"会因为引文里
#: 没有 "3" 而整条事实被拒（实测的误杀来源）。
#: 同一套规则也作用于引文侧，因此不会引入新的不对称。
_STRUCTURAL_NUMBER_RE = re.compile(
    r"第\s*\d+(?:\.\d+)*\s*[节页章节部分条]"
    r"|\bpp?\.?\s*\d+(?:\s*[-–—]\s*\d+)?\b"
    r"|\b(?:section|sec\.?|figure|fig\.?|table|tab\.?|equation|eq\.?|algorithm|listing)\s*\d+(?:\.\d+)*\b",
    re.IGNORECASE,
)


#: 引文里**嵌在标识符中的数字**（如 ``ResNet-50``、``GPT-4``、``ImageNet-1k``）。
#: 这类数字是模型/数据集名称的一部分，不能当作对"50 层""4 个头"这类独立数值结论的支持——
#: 否则 claim "使用 50 层" 会被 quote "ResNet-50" 误放行（BUG-17 的误放行来源）。
#:
#: **两侧对称剔除**：claim 写 "ResNet-50 达到 76.2%" 时，claim 侧的 50 也会被剔除，
#: 不会因为 quote 侧剔除而产生新的误杀。
_EMBEDDED_NUMBER_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+(?:\.\d+)?\b")


def _numbers(text: str, *, skip_embedded: bool = True) -> set[float]:
    source = text or ""
    if skip_embedded:
        source = _EMBEDDED_NUMBER_RE.sub(" ", source)
    values: set[float] = set()
    for match in _NUMBER.finditer(source):
        try:
            values.add(float(match.group(1)))
        except ValueError:  # pragma: no cover - 正则已保证可解析
            continue
    return values


def _unsupported_numbers(claim: str, citations: Sequence[Citation]) -> list[str]:
    """返回结论里出现、但所有引文都没有的数值。

    这是语言无关的硬校验：中文结论里的 "8 个注意力头" 与英文引文里的 "h = 8"
    可以直接比对数字。数值编造（把 28.4 写成 38.4）是 RAG 最危险的错误，
    而"引文存在"本身拦不住它。

    两侧都先剔除两类不该参与比对的数字，保持对称（避免单侧剔除制造新的误杀）：

    - **定位性数字**（``_STRUCTURAL_NUMBER_RE``）：章节号/页码/图表编号。
      否则"第 3 节提出了…"会因为引文里没有 "3" 而整条被拒。
    - **标识符内数字**（``_EMBEDDED_NUMBER_RE``）：``ResNet-50`` 里的 50。
      否则"使用 50 层"会被 "ResNet-50" 误放行。

    为什么不用"数字前后 10 字符必须有公共词"：那会破坏本模块的跨语言设计——
    中文 "8 个注意力头" 与英文 "h = 8" 没有任何公共词，却正是要放行的合法组合。
    """
    claimed = _numbers(_STRUCTURAL_NUMBER_RE.sub(" ", claim or ""))
    if not claimed:
        return []
    quoted: set[float] = set()
    for citation in citations:
        quoted |= _numbers(_STRUCTURAL_NUMBER_RE.sub(" ", citation.quote or ""))
    missing = sorted(value for value in claimed if value not in quoted)
    return [f"{value:g}" for value in missing]


def _normalized_evidence(evidence: Sequence[Evidence]) -> list[dict[str, Any]]:
    return [
        {
            "evidence_id": item.evidence_id,
            "content": _normalized(item.content),
            # 校验器不读这几个键，带上便于调试时对照
            "paper_id": item.paper_id,
            "page": item.page,
        }
        for item in evidence
    ]


def _as_label(value: Any) -> str:
    label = str(value or "").strip().lower()
    return label if label in LABELS else LABEL_INFERENCE


def _pick_quotes(claim: dict[str, Any]) -> list[dict[str, str]]:
    quotes = claim.get("quotes") or []
    if not isinstance(quotes, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in quotes:
        if isinstance(item, dict):
            cleaned.append(
                {
                    "evidence_id": str(item.get("evidence_id") or "").strip(),
                    "quote": str(item.get("quote") or "").strip(),
                }
            )
        elif isinstance(item, str):
            # 模型偶尔把 quotes 写成纯字符串数组
            cleaned.append({"evidence_id": "", "quote": item.strip()})
    return [item for item in cleaned if item["quote"]]


def _citation_from(
    evidence: Evidence,
    quote: str,
    *,
    exact: bool,
    note: str = "",
) -> Citation:
    return Citation(
        evidence_id=evidence.evidence_id,
        paper_id=evidence.paper_id,
        title=evidence.title,
        page=evidence.page,
        quote=quote,
        verified=True,
        exact=exact,
        note=note,
    )


def _relocate(
    quote: str,
    evidence_ids: Sequence[str],
    evidence_map: dict[str, Evidence],
) -> Citation | None:
    """在候选证据里重新定位引文。

    只在模型给的 evidence_id 之外找，且优先同论文——跨论文"找到"同一句话
    通常是套话（如 "we evaluate on three datasets"），不能当作证据。
    """
    normalized_quote = _normalized(quote)
    if len(normalized_quote) < MIN_QUOTE_CHARS:
        return None

    cited = [evidence_map[item] for item in evidence_ids if item in evidence_map]
    preferred_papers = {item.paper_id for item in cited}

    candidates = [item for item in evidence_map.values()]
    candidates.sort(key=lambda item: 0 if item.paper_id in preferred_papers else 1)

    for candidate in candidates:
        if candidate.evidence_id in evidence_ids:
            continue
        # 跨论文匹配一律不采信：docstring 已明确"跨论文'找到'同一句话通常是套话，
        # 不能当作证据"，但实现此前仍返回 verified=True 的 Citation，调用处最终
        # 标成 fact——用户会把论文 B 的内容误认为论文 A 的结论（BUG-23）。
        if cited and candidate.paper_id not in preferred_papers:
            continue
        if _normalized(candidate.content).find(normalized_quote) >= 0:
            note = f"引文实际来自 {candidate.evidence_id}"
            return _citation_from(
                candidate, quote, exact=(quote in candidate.content), note=note
            )
    return None


def validate_claims(
    claims: Iterable[dict[str, Any]],
    evidence: Sequence[Evidence],
    *,
    min_quote_chars: int = MIN_QUOTE_CHARS,
    allow_relocate: bool = True,
    default_paper_id: str = "",
) -> tuple[list[Statement], list[dict[str, Any]]]:
    """把模型输出的 claims 转成带标签的 Statement，并拒绝不合格的事实。

    Args:
        claims: 模型输出的 ``[{label, text, evidence_ids, quotes, refs}]``。
        evidence: 本次提供给模型的全部证据。
        min_quote_chars: 引文最短长度（归一化后）。
        allow_relocate: 引文不在所引证据中时，是否允许在其他证据里重新定位。
        default_paper_id: 证据里没有该论文时的兜底（一般不触发）。

    Returns:
        ``(statements, rejected)``。``rejected`` 保留原因，便于排查模型乱写，
        也用于在报告末尾如实展示"有几条被拦下"。
    """
    evidence_map = build_evidence_map(evidence)
    normalized_evidence = _normalized_evidence(evidence)

    statements: list[Statement] = []
    rejected: list[dict[str, Any]] = []

    for index, claim in enumerate(claims, start=1):
        if not isinstance(claim, dict):
            rejected.append({"index": index, "reason": "claim 不是对象", "raw": str(claim)[:120]})
            continue

        text = str(claim.get("text") or claim.get("claim") or "").strip()
        label = _as_label(claim.get("label"))
        if not text:
            rejected.append({"index": index, "reason": "内容为空", "label": label})
            continue

        raw_ids = claim.get("evidence_ids") or []
        if isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        evidence_ids = [str(item).strip() for item in raw_ids if str(item).strip()]
        quotes = _pick_quotes(claim)

        # ---- 非事实陈述：不允许带 quote，也不参与证据校验 ---- //
        if label != LABEL_FACT:
            note = ""
            if quotes:
                note = "推断/建议不应携带原文引用，已移除（引用只用于事实）"
            refs = claim.get("refs") or []
            if isinstance(refs, str):
                refs = [refs]
            statements.append(
                Statement(
                    label=label,
                    text=text,
                    citations=[],
                    note=note,
                    refs=[str(item).strip() for item in refs if str(item).strip()],
                )
            )
            continue

        # ---- 事实陈述：必须有可核验引用 ---- //
        if not evidence_ids:
            rejected.append(
                {
                    "index": index,
                    "label": LABEL_LABELS[LABEL_FACT],
                    "text": text[:120],
                    "reason": "事实陈述缺少 evidence_ids",
                }
            )
            continue
        if not quotes:
            rejected.append(
                {
                    "index": index,
                    "label": LABEL_LABELS[LABEL_FACT],
                    "text": text[:120],
                    "reason": "事实陈述缺少原文 quote",
                }
            )
            continue

        unknown = [item for item in evidence_ids if item not in evidence_map]
        if unknown:
            rejected.append(
                {
                    "index": index,
                    "text": text[:120],
                    "reason": f"引用了不存在的证据 ID：{', '.join(unknown)}",
                }
            )
            continue

        too_short = [item["quote"] for item in quotes if len(_normalized(item["quote"])) < min_quote_chars]
        if too_short and len(too_short) == len(quotes):
            rejected.append(
                {
                    "index": index,
                    "text": text[:120],
                    "reason": f"引文过短（<{min_quote_chars} 字符），无法核验",
                    "quotes": too_short,
                }
            )
            continue

        # 交给 RAG 校验器判定（喂归一化后的文本）
        prepared = {
            "claims": [
                {
                    "claim": text,
                    "evidence_ids": evidence_ids,
                    "quotes": [
                        {
                            "evidence_id": item["evidence_id"] or evidence_ids[0],
                            "quote": _normalized(item["quote"]),
                        }
                        for item in quotes
                    ],
                }
            ]
        }
        try:
            checked = validate_citations(prepared, normalized_evidence)
        except Exception as exc:  # 校验器自身异常不应吞掉整篇输出
            raise CitationError(f"引用校验器异常：{type(exc).__name__}: {exc}") from exc

        citations: list[Citation] = []
        notes: list[str] = []

        if checked.get("claims"):
            for item in quotes:
                evidence_id = item["evidence_id"] or evidence_ids[0]
                source = evidence_map.get(evidence_id)
                if source is None:
                    continue
                exact = item["quote"] in source.content
                citations.append(_citation_from(source, item["quote"], exact=exact))
        elif allow_relocate:
            for item in quotes:
                relocated = _relocate(item["quote"], evidence_ids, evidence_map)
                if relocated is not None:
                    citations.append(relocated)
                    notes.append(relocated.note)

        if not citations:
            rejected.append(
                {
                    "index": index,
                    "text": text[:120],
                    "reason": "引文在证据中找不到（可能被改写、翻译或跨块拼接）",
                    "quotes": [item["quote"][:80] for item in quotes],
                }
            )
            continue

        # 数值必须能在引文里找到：引文存在 ≠ 引文支持结论，
        # 尤其是把 28.4 写成 38.4 这类"引文真、数字假"的情况。
        missing_numbers = _unsupported_numbers(text, citations)
        if missing_numbers:
            # **降级为推断，而不是整条拒答**。
            # 数值校验是启发式的：章节号、标识符内数字、跨语言表述都可能造成误杀，
            # 整条拒答会让合法事实消失在"证据不足"里（用户看到"未找到依据"，
            # 实际证据充分）。降级后结论仍可见，但**不是事实**——
            # ``answerable`` 只看 facts，所以不会让编造数值变成可信结论。
            statements.append(
                Statement(
                    label=LABEL_INFERENCE,
                    text=text,
                    citations=citations,
                    note=(
                        "结论中的数值在引文里找不到（"
                        + "、".join(missing_numbers)
                        + "），已降级为推断"
                    ),
                )
            )
            continue

        statements.append(
            Statement(
                label=LABEL_FACT,
                text=text,
                citations=citations,
                note="；".join(dict.fromkeys(note for note in notes if note)),
            )
        )

    return statements, rejected


def citations_from_analysis_field(
    field: Any,
    *,
    paper_id: str,
    title: str,
    fallback_pages: Sequence[int] | None = None,
) -> list[Citation]:
    """把阶段 3 的 ``AnalysisField.evidence`` 转成本阶段的 Citation。

    阶段 3 已经做过逐条原文比对（``field.verified``），这里的引用可以直接当作
    事实引用使用——这正是「深度阅读」优先复用分析结果、而不是重新问模型一遍的原因。
    """
    if field is None:
        return []

    pages = list(getattr(field, "pages", []) or [])
    default_page = pages[0] if pages else (list(fallback_pages)[0] if fallback_pages else None)
    verified = getattr(field, "verified", None)

    citations: list[Citation] = []
    for evidence in getattr(field, "evidence", []) or []:
        quote = (getattr(evidence, "quote", "") or "").strip()
        if not quote:
            continue
        page = getattr(evidence, "page", None) or default_page
        citations.append(
            Citation(
                evidence_id="",
                paper_id=paper_id,
                title=title,
                page=page,
                quote=quote,
                verified=bool(verified) if verified is not None else True,
                exact=True,
                note="" if verified is not False else "阶段 3 未通过原文比对",
            )
        )
    return citations


def field_label(field: Any) -> tuple[str, str]:
    """判断一个分析字段能否作为"事实"，返回 ``(label, note)``。

    规则只有一条：**阶段 3 明确通过原文比对（verified is True）才能算事实**。
    - ``False``：引文在 PDF 里没定位到（可能是模型改写）；
    - ``None``：压根没有证据可核验（扫描版、字段缺失）。

    这条规则在深度阅读、比较、相关工作三处都要用，集中在一处，
    避免某处忘记检查而把未核验内容标成事实。
    """
    verified = getattr(field, "verified", None)
    has_evidence = bool(getattr(field, "evidence", None))
    if verified is True and has_evidence:
        return LABEL_FACT, ""
    if verified is False:
        return LABEL_INFERENCE, "阶段 3 原文比对未通过（引文未在 PDF 中定位），按推断处理"
    return LABEL_INFERENCE, "阶段 3 未提供可核验证据，按推断处理"


def check_refs(refs: Sequence[str], available: Iterable[str]) -> list[str]:
    """校验"事实编号"引用是否存在（推断/建议用它指向事实）。"""
    pool = set(available)
    return [item for item in refs if item in pool]
