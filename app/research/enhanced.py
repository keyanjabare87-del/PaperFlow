"""模型增强：长文综述与语义级（含跨语言）冲突判定。

安全契约
--------
1. 模型只做**组织与判断**，不提供新事实；所有段落必须引用已存在的 evidence_id；
2. 模型输出经严格 schema 校验：无效证据 ID、未出现在输入中的论文 ID/DOI/arXiv 编号
   一律丢弃；引用不完整或引用了不存在论文的段落整段丢弃；
3. 语义冲突判定必须回抄输入中的证据片段（去标点后逐字匹配），否则不采纳；
4. 任何模型失败/非法输出都回退到确定性实现，不阻塞用户；
5. 提示词中明确要求跨语言按语义比较，不按字面重叠判断。

本模块不直接读取任何论文库；输入全部由 ``ResearchService.synthesize`` 的证据账本提供。
"""

from __future__ import annotations

import re
from typing import Any

from app.assist.jsonutil import parse_json_object

# 本地 Qwen3:4B 实测 num_ctx≈8192；6000 字符证据 + 1800 输出预留才不触发静默截断
MAX_EVIDENCE_CHARS = 6000
MAX_SECTIONS = 6
MIN_SECTIONS = 2

SECTION_KEYS = ("background", "methods", "findings", "conflicts", "gaps")
SECTION_LABELS = {
    "background": "研究背景与问题",
    "methods": "方法与研究脉络",
    "findings": "关键发现",
    "conflicts": "证据冲突与局限",
    "gaps": "研究空白与后续方向",
}

_CONFLICT_RELATIONS = {"contradiction": "conflict", "incomparable": "incomparable"}
_PAPER_ID_RE = re.compile(r"P-[0-9a-f]{6,}", re.I)
_ARXIV_RE = re.compile(r"arXiv\s*:\s*\d{4}\.\d{4,5}", re.I)
_DOI_RE = re.compile(r"10\.\d{4,9}/\S+", re.I)
_CITATION_RE = re.compile(r"\[(EV-[0-9a-f]+)\]", re.I)


def _normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", (text or "").lower())


def _safe_error(exc: Exception) -> str:
    """只返回异常类型与前 120 字，不泄漏堆栈/密钥/绝对路径。"""
    return f"{type(exc).__name__}: {str(exc)[:120]}"


# --------------------------------------------------------------------------- #
# 长文综述
# --------------------------------------------------------------------------- #


def _evidence_digest(synthesis: dict[str, Any]) -> tuple[str, set[str], set[str]]:
    """把证据账本压成给模型看的紧凑文本；返回 (文本, 有效ID, 有效论文ID)。"""
    lines: list[str] = []
    evidence_ids: set[str] = set()
    paper_ids: set[str] = set()

    def add(evidence_id: str, label: str, text: str, *, marker: str = "") -> None:
        if len("".join(lines)) >= MAX_EVIDENCE_CHARS:
            return
        evidence_ids.add(evidence_id)
        lines.append(f"[{evidence_id}]{marker} {label}：{text[:300]}")

    for fact in synthesis.get("facts", [])[:14]:
        paper = fact.get("paper_id") or fact.get("title") or "来源未标注"
        if fact.get("paper_id"):
            paper_ids.add(fact["paper_id"])
        locator = f"，第 {fact['page']} 页" if fact.get("page") else ""
        add(
            str(fact.get("evidence_id") or ""), paper,
            f"{fact.get('statement', '')}（{fact.get('coverage', 'metadata')}{locator}）",
        )
    for item in synthesis.get("inferences", [])[:6]:
        ids = item.get("supporting_evidence") or []
        if not ids:
            continue
        add(str(ids[0]), "推断", item.get("statement", ""), marker="[推断]")
    for item in synthesis.get("suggestions", [])[:6]:
        ids = item.get("supporting_evidence") or []
        if not ids:
            continue
        add(str(ids[0]), "研究空白候选", item.get("statement", ""), marker="[建议]")
    for item in synthesis.get("conflicts", [])[:6]:
        ids = item.get("evidence_ids") or []
        if len(ids) < 2:
            continue
        add(str(ids[0]), "冲突证据", f"{item.get('reason', '')}；另一条见 {ids[1]}", marker="[冲突]")
        evidence_ids.add(str(ids[1]))

    # 补上未被上面覆盖的论文 ID（用于检测模型是否编造论文）
    for fact in synthesis.get("facts", []):
        if fact.get("paper_id"):
            paper_ids.add(fact["paper_id"])
    return "\n".join(lines), evidence_ids, paper_ids


def build_long_narrative(
    synthesis: dict[str, Any],
    client: Any,
    *,
    fallback_text: str,
    model_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成长文综述；任何校验失败都回退到 ``fallback_text``。"""
    digest, valid_ids, valid_papers = _evidence_digest(synthesis)
    if not valid_ids:
        return {
            "content": _template_content(fallback_text),
            "source": "template",
            "fallback_reason": "证据账本为空，不生成模型综述",
            "model_info": model_info or {},
        }

    prompt = (
        "你是文献综述助手。只输出 JSON，不要 Markdown 代码块。\n"
        "把下面的证据组织成一篇连贯的中文长文综述，分为 3-5 节，每节 2-5 句。\n"
        f"固定章节 key 与标题：{', '.join(f'{k}={v}' for k, v in SECTION_LABELS.items())}。\n"
        "规则：\n"
        "- 只能使用证据里出现的事实；不得写论文标题、作者、数字、DOI、arXiv 编号；\n"
        "- 每个段落必须内联标注至少 1 个证据 ID，格式 [EV-xxxxxxxxxx]；\n"
        "- 推断/建议要明确写成“推断/建议”，不得写成论文原文结论；\n"
        "- 证据冲突时说明冲突，不要强行统一；证据不足时明确写“证据不足”。\n"
        '输出格式：{"sections":[{"key":"findings","heading":"关键发现","text":"……[EV-xxx]","evidence_ids":["EV-xxx"]}]}\n\n'
        f"研究目标：{synthesis.get('goal', '')}\n\n证据：\n{digest}\n"
    )
    try:
        raw = client.generate(
            prompt, format="json", think=False, num_predict=1800, temperature=0.2
        )
        payload = parse_json_object(raw)
    except Exception as exc:  # noqa: BLE001 - 模型失败必须回退
        return {
            "content": _template_content(fallback_text),
            "source": "template",
            "fallback_reason": _safe_error(exc),
            "model_info": model_info or {},
        }

    sections: list[dict[str, Any]] = []
    dropped: list[str] = []
    items = payload.get("sections") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return {
            "content": _template_content(fallback_text),
            "source": "template",
            "fallback_reason": "模型输出缺少 sections 数组",
            "model_info": model_info or {},
        }

    for item in items[:MAX_SECTIONS]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        heading = " ".join(str(item.get("heading") or "").split())[:60]
        text = " ".join(str(item.get("text") or "").split())[:4000]
        if key not in SECTION_KEYS or not heading or not text:
            continue
        declared = item.get("evidence_ids") or []
        declared_ids = {str(value).strip() for value in declared if isinstance(value, (str, int))}
        cited = _CITATION_RE.findall(text)
        all_ids = declared_ids | set(cited)
        if not all_ids:
            dropped.append(f"{key}:无证据引用")
            continue
        # 模型编造论文/DOI/arXiv → 整段丢弃，不混进正文
        mentioned_papers = set(_PAPER_ID_RE.findall(text))
        if mentioned_papers - valid_papers or _ARXIV_RE.search(text) or _DOI_RE.search(text):
            dropped.append(f"{key}:引用了证据中不存在的论文标识")
            continue
        invalid = all_ids - valid_ids
        for bad_id in invalid:
            text = text.replace(f"[{bad_id}]", "")
        valid = sorted(all_ids & valid_ids)
        if not valid:
            dropped.append(f"{key}:证据 ID 全部无效")
            continue
        sections.append(
            {
                "key": key,
                "heading": heading or SECTION_LABELS[key],
                "text": text.strip(),
                "evidence_ids": valid,
            }
        )

    if len(sections) < MIN_SECTIONS:
        return {
            "content": _template_content(fallback_text),
            "source": "template",
            "fallback_reason": f"模型输出有效章节不足 {MIN_SECTIONS} 节：{'；'.join(dropped)[:160]}",
            "model_info": model_info or {},
        }

    content = {
        "sections": sections,
        "dropped_sections": dropped[:10],
        "disclaimer": (
            "本综述由模型组织已有证据生成；每段均标注证据 ID。"
            "推断与研究空白不是论文原文结论；标注为证据不足处请勿外推。"
        ),
    }
    return {
        "content": content,
        "source": "model",
        "fallback_reason": "",
        "model_info": model_info or {},
    }


def _template_content(fallback_text: str) -> dict[str, Any]:
    return {
        "sections": [{"key": "findings", "heading": "证据摘要", "text": fallback_text, "evidence_ids": []}],
        "dropped_sections": [],
        "disclaimer": "当前为确定性模板输出；未调用模型，不存在模型润色。",
    }


def render_long_narrative(content: dict[str, Any]) -> str:
    """把结构化章节渲染成用户可读长文；不引入任何新事实。"""
    sections = content.get("sections") or []
    if not sections:
        return "（无可用综述内容）"
    parts: list[str] = []
    for section in sections:
        parts.append(f"## {section.get('heading') or SECTION_LABELS.get(section.get('key'), '章节')}")
        parts.append(str(section.get("text") or "").strip())
        ids = section.get("evidence_ids") or []
        if ids:
            parts.append(f"证据：{', '.join(ids)}")
        parts.append("")
    disclaimer = content.get("disclaimer") or ""
    if disclaimer:
        parts.append(disclaimer)
    return "\n".join(parts).strip()


# --------------------------------------------------------------------------- #
# 语义冲突
# --------------------------------------------------------------------------- #


def _conflict_pairs(facts: list[dict[str, Any]], limit: int = 24) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], set[str]]:
    """同一维度内跨论文配对；维度未知的用前 6 条事实两两配对。"""
    by_dimension: dict[str, list[dict[str, Any]]] = {}
    from app.research.synthesis import dimension_of

    for fact in facts:
        dimension = dimension_of(fact) or "unknown"
        by_dimension.setdefault(dimension, []).append(fact)

    # 只按维度分桶会让「一条判成 methodology、另一条维度未知」的证据永远配不上对，
    # 语义冲突检测被维度切分饿死（实测：中英文同主题两条证据 pairs=0）。
    # 因此把维度未知的证据与所有已知维度交叉配对，未知之间也两两配对。
    known = [items for key, items in by_dimension.items() if key != "unknown"]
    unknown = by_dimension.get("unknown", [])

    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def _add(left: dict[str, Any], right: dict[str, Any]) -> bool:
        left_subject = left.get("paper_id") or left.get("title") or ""
        right_subject = right.get("paper_id") or right.get("title") or ""
        if left_subject == right_subject:
            return False
        pairs.append((left, right))
        return len(pairs) >= limit

    for items in known:
        for i, left in enumerate(items[:6]):
            for right in items[i + 1: 6]:
                if _add(left, right):
                    return pairs, {str(f.get("evidence_id") or "") for f in facts}

    # 未知维度 ↔ 已知维度（每条未知最多配 3 条已知，避免组合爆炸）
    for item in unknown[:6]:
        for items in known:
            for other in items[:3]:
                if _add(item, other):
                    return pairs, {str(f.get("evidence_id") or "") for f in facts}

    # 未知维度之间两两配对
    for i, left in enumerate(unknown[:6]):
        for right in unknown[i + 1: 6]:
            if _add(left, right):
                return pairs, {str(f.get("evidence_id") or "") for f in facts}

    return pairs, {str(f.get("evidence_id") or "") for f in facts}


def detect_semantic_conflicts(
    facts: list[dict[str, Any]],
    client: Any,
    *,
    model_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """模型判定跨语言语义冲突；逐字校验回抄的引文，失败返回空列表与原因。"""
    pairs, valid_ids = _conflict_pairs(facts)
    if not pairs:
        return {
            "items": [], "rejected": [],
            "fallback_reason": "没有可比较的跨论文证据对", "model_info": model_info or {},
        }

    lines = []
    for left, right in pairs:
        lines.append(
            f"- {left['evidence_id']}（{left.get('paper_id') or left.get('title') or '来源未知'}）"
            f"：{str(left.get('statement') or '')[:260]}\n"
            f"  {right['evidence_id']}（{right.get('paper_id') or right.get('title') or '来源未知'}）"
            f"：{str(right.get('statement') or '')[:260]}"
        )
    prompt = (
        "你是文献证据核对助手。只输出 JSON，不要 Markdown 代码块。\n"
        "逐对判断两条证据的语义关系。中文和英文按**含义**比较，不要按字面重合度判断。\n"
        "relation 只能是 contradiction（结论明确相反）、incomparable（维度/范围不同不能直接比）、"
        "consistent（含义一致）、unknown（无法确定）。\n"
        "a / b 字段只能写证据 ID（如 EV-1），不要附带论文名或原文。\n"
        "quote_a / quote_b 必须逐字回抄输入里对应的证据原文（可截断，但不得改写）。\n"
        "只输出有把握的判断；不确定用 unknown。不要引用输入之外的论文或数字。\n"
        '格式：{"items":[{"a":"EV-x","b":"EV-y","relation":"contradiction",'
        '"reason":"中文理由","quote_a":"原文","quote_b":"原文"}]}\n\n'
        + "\n".join(lines[:24])
    )
    try:
        raw = client.generate(
            prompt, format="json", think=False, num_predict=1200, temperature=0.0
        )
        payload = parse_json_object(raw)
    except Exception as exc:  # noqa: BLE001
        return {
            "items": [], "rejected": [],
            "fallback_reason": _safe_error(exc), "model_info": model_info or {},
        }

    raw_items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        return {
            "items": [], "rejected": [],
            "fallback_reason": "模型输出缺少 items 数组", "model_info": model_info or {},
        }

    by_id = {str(item.get("evidence_id") or ""): item for item in facts}
    results: list[dict[str, Any]] = []
    rejected: list[str] = []
    seen: set[tuple[str, str]] = set()

    def _as_evidence_id(value: Any) -> str:
        """模型常把 a/b 写成 'EV-2（P-B）：原文…'，只取其中的证据 ID。"""
        text = str(value or "").strip()
        match = re.search(r"EV-[0-9a-zA-Z]+", text)
        return match.group(0) if match else text

    for item in raw_items[:24]:
        if not isinstance(item, dict):
            continue
        a = _as_evidence_id(item.get("a"))
        b = _as_evidence_id(item.get("b"))
        relation = str(item.get("relation") or "").strip()
        if a not in valid_ids or b not in valid_ids or a == b or relation not in _CONFLICT_RELATIONS:
            continue
        key = tuple(sorted((a, b)))
        left, right = by_id.get(a), by_id.get(b)
        if not left or not right:
            continue
        left_subject = left.get("paper_id") or left.get("title") or ""
        right_subject = right.get("paper_id") or right.get("title") or ""
        if left_subject == right_subject:
            continue  # 同一论文不构成跨论文冲突
        quote_a = str(item.get("quote_a") or "")
        quote_b = str(item.get("quote_b") or "")
        # 模型常把引文写成 'EV-2（P-B）：原文'，剥掉前缀再逐字比对
        quote_a = re.sub(r"^\s*EV-[0-9a-zA-Z]+\s*(?:[（(][^）)]*[）)])?\s*[:：]\s*", "", quote_a)
        quote_b = re.sub(r"^\s*EV-[0-9a-zA-Z]+\s*(?:[（(][^）)]*[）)])?\s*[:：]\s*", "", quote_b)
        statement_a = str(left.get("statement") or "")
        statement_b = str(right.get("statement") or "")
        # 模型不保证 a/b 与输入顺序一致（实测会颠倒），因此按「引文属于哪条证据」
        # 判定，而不是假定 quote_a 一定对应 left。
        pair_statements = {a: statement_a, b: statement_b}
        ok_a = any(
            _normalize(quote_a) and _normalize(quote_a) in _normalize(text)
            for text in pair_statements.values()
        )
        ok_b = any(
            _normalize(quote_b) and _normalize(quote_b) in _normalize(text)
            for text in pair_statements.values()
        )
        # 两条引文必须分别落在不同证据上，否则等于同一条证据自比
        same_source = (
            _normalize(quote_a)
            and _normalize(quote_b)
            and _normalize(quote_a) == _normalize(quote_b)
        )
        if not (ok_a and ok_b) or same_source:
            rejected.append(f"{a}/{b}:引文与证据原文不匹配")
            continue
        reason = " ".join(str(item.get("reason") or "").split())[:400]
        if not reason:
            reason = "模型判定存在语义差异，未提供理由"
        # 理由中不允许出现论文 ID / arXiv / DOI，防止模型夹带未登记的引用
        if _PAPER_ID_RE.search(reason) or _ARXIV_RE.search(reason) or _DOI_RE.search(reason):
            rejected.append(f"{a}/{b}:理由含论文标识")
            continue
        if key in seen:
            rejected.append(f"{a}/{b}:重复证据对")
            continue
        results.append(
            {
                "evidence_a": a,
                "evidence_b": b,
                "relation": _CONFLICT_RELATIONS[relation],
                "reason": reason or "模型判定存在语义差异，未提供理由",
                "source": "model:semantic",
                "papers": [left_subject, right_subject],
            }
        )
        seen.add(key)

    return {
        "items": results,
        "rejected": rejected[:10],
        "fallback_reason": (
            "" if results
            else ("模型未返回任何判定项" if not raw_items else "模型输出没有通过引文校验的冲突项")
        ),
        "model_info": model_info or {},
    }


__all__ = [
    "build_long_narrative", "render_long_narrative", "detect_semantic_conflicts",
    "SECTION_KEYS", "SECTION_LABELS",
]
