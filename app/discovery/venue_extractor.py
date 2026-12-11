"""用 LLM 从候选论文的**已有文本**里抽取期刊/会议名。

设计约束（很重要）
------------------
1. **只抽取，不推断**：prompt 明确禁止根据内容猜期刊；找不到就返回空。
2. **必须有原文证据**：LLM 必须给出 evidence 片段，程序用归一化子串校验，
   证据不在输入文本里就丢弃该条。
3. **venue 必须出现在证据里**：防止 LLM 写一个与证据无关的期刊名。
4. **目录验证**：抽取结果交给 CCF/SCI 判定引擎，能匹配上目录才标注为已确认。
5. **不改已有数据**：源已经给了 publication 的候选不调用 LLM，不覆盖。
6. **失败不影响检索**：LLM 报错/超时/返回非法 JSON 时静默跳过。

这不解决"论文本身没有期刊信息"的情况——那种情况下正确结果是 UNKNOWN，
不是让模型编一个出来。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Iterable

MAX_CANDIDATES = 10
ENABLE_ENV = "PAPERFLOW_LLM_VENUE_EXTRACT"

#: 单个候选喂给模型的文本上限（摘要很长，截断即可，期刊名通常在开头或 venue_hint）
ABSTRACT_LIMIT = 400


@dataclass(frozen=True)
class VenueGuess:
    paper_id: str
    venue: str
    evidence: str
    evidence_field: str


def enabled() -> bool:
    """默认开启；置 0 可关闭（避免每次检索都等模型）。"""
    return (os.environ.get(ENABLE_ENV) or "1").strip().lower() not in ("0", "false", "no")


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def evidence_text(paper: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """构造带字段标记的输入文本，返回 (拼接文本, 字段 -> 原文)。"""
    fields: dict[str, str] = {}
    for key in ("venue_hint", "publication", "title", "abstract", "paper_url", "doi"):
        value = _clean(paper.get(key))
        if not value:
            continue
        if key == "abstract" and len(value) > ABSTRACT_LIMIT:
            value = value[:ABSTRACT_LIMIT]
        fields[key] = value
    lines = [f"[{key}] {value}" for key, value in fields.items()]
    return "\n".join(lines), fields


def _normalize(text: str) -> str:
    """宽松归一化，用于证据校验（忽略大小写/标点/空白/年份）。"""
    from app.discovery.ccf import normalize_venue

    return normalize_venue(text)


def _validate(guess: dict[str, Any], text: str, fields: dict[str, str], paper_id: str) -> VenueGuess | None:
    """证据校验：evidence 必须真实存在，且 venue 必须出现在 evidence 里。"""
    venue = _clean(guess.get("venue"))
    evidence = _clean(guess.get("evidence"))
    # 模型偶尔会把我们加的字段标记 "[venue_hint]" 一起当证据返回，
    # 剥掉后再校验/展示，避免 UI 上出现无意义的前缀。
    if evidence.startswith("[") and "]" in evidence:
        evidence = _clean(evidence.split("]", 1)[1])
    returned_id = _clean(guess.get("id"))
    if returned_id != paper_id:
        return None
    if not venue or not evidence or len(venue) > 200 or len(evidence) < 4:
        return None
    if "\n" in venue or "\n" in evidence:
        return None

    norm_text = _normalize(text)
    norm_evidence = _normalize(evidence)
    norm_venue = _normalize(venue)
    if not norm_evidence or not norm_venue:
        return None
    if norm_evidence not in norm_text:
        return None
    # venue 必须能在证据里找到，否则就是模型凭空写的期刊名
    if norm_venue not in norm_evidence:
        return None
    # 不能把论文标题当期刊
    if _normalize(paper_title(fields)) == norm_venue:
        return None

    source_field = ""
    for key, value in fields.items():
        if _normalize(evidence) in _normalize(value):
            source_field = key
            break
    return VenueGuess(paper_id, venue, evidence, source_field)


def paper_title(fields: dict[str, str]) -> str:
    return fields.get("title", "")


def _prompt(items: list[tuple[str, str]]) -> str:
    payload = [{"id": paper_id, "text": text} for paper_id, text in items]
    return (
        "你是文献元数据抽取器。下面每条是论文已有的原始文本字段。\n"
        "只抽取文本里**明确写出**的期刊名或会议名；禁止根据研究内容推断、补全或猜测。\n"
        "如果没有明确写出，venue 必须是空字符串。\n"
        "evidence 必须是原文中逐字出现的片段（至少 4 个字符），并记录该片段来自哪个字段标签。\n"
        '输出严格 JSON：{"items":[{"id":"...","venue":"...","evidence":"...","field":"..."}]}\n'
        "不要输出解释文字。\n\n"
        + json.dumps(payload, ensure_ascii=False)[:12000]
    )


_CACHE: dict[str, tuple[VenueGuess | None, ...]] = {}


def extract_venues(papers: Iterable[dict[str, Any]]) -> dict[str, VenueGuess]:
    """批量抽取。返回 ``{paper_id: VenueGuess}``，只含校验通过的条目。"""
    if not enabled():
        return {}

    targets: list[tuple[str, str, dict[str, str]]] = []
    for paper in papers:
        paper_id = _clean(paper.get("paper_id"))
        if not paper_id or _clean(paper.get("publication")):
            continue  # 已有正式发表信息，不覆盖
        text, fields = evidence_text(paper)
        if not (fields.get("venue_hint") or fields.get("abstract") or fields.get("title")):
            continue
        targets.append((paper_id, text, fields))
        if len(targets) >= MAX_CANDIDATES:
            break
    if not targets:
        return {}

    keys = [hashlib.sha256(f"{pid}::{text}".encode("utf-8")).hexdigest()[:20] for pid, text, _ in targets]
    uncached = [idx for idx, key in enumerate(keys) if key not in _CACHE]
    if uncached:
        from app.assist.jsonutil import parse_json_object
        from app.llm.model_router import get_model_router

        try:
            client = get_model_router().client_for("qa", timeout=20.0)
            raw = client.generate(
                _prompt([(targets[i][0], targets[i][1]) for i in uncached]),
                format="json",
                think=False,
                num_predict=1024,
                temperature=0.0,
            )
            payload = parse_json_object(raw) or {}
            rows = payload.get("items") or []
        except Exception:  # noqa: BLE001 - 附加能力，失败静默
            rows = []
        by_id = {_clean(row.get("id")): row for row in rows if isinstance(row, dict)}

        for idx in uncached:
            paper_id, text, fields = targets[idx]
            row = by_id.get(paper_id) or {}
            guess = _validate(row, text, fields, paper_id)
            _CACHE[keys[idx]] = (guess,)

        if len(_CACHE) > 256:
            _CACHE.clear()

    result: dict[str, VenueGuess] = {}
    for key, (guess,) in zip(keys, (_CACHE[k] for k in keys)):
        if guess is not None:
            result[guess.paper_id] = guess
    return result


__all__ = ["VenueGuess", "extract_venues", "enabled", "evidence_text"]
