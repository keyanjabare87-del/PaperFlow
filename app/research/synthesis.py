"""证据综合：比较表、冲突判定、研究缺口与用户可读叙述。

严格边界
--------
本模块**不生成论文事实**。所有表格单元都指向 ``research_evidence`` 中真实存在的
evidence_id；推断和建议必须给出证据链与不确定性。没有证据时全部返回空。
"""

from __future__ import annotations

import re
from typing import Any

#: 与 app/assist/comparison.py 保持同一维度词表，便于复用前端标签
DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("research_problem", "研究问题"),
    ("methodology", "方法"),
    ("dataset", "数据集"),
    ("evaluation_metrics", "评价指标"),
    ("contributions", "创新点"),
    ("limitations", "局限"),
)

_DIMENSION_HINTS: dict[str, tuple[str, ...]] = {
    "research_problem": ("研究问题", "目标", "problem", "task"),
    "methodology": ("方法", "提出", "框架", "method", "approach", "model"),
    "dataset": ("数据集", "数据", "dataset", "benchmark"),
    "evaluation_metrics": ("指标", "评价", "metric", "accuracy", "bleu"),
    "contributions": ("贡献", "创新", "我们提出", "contribution"),
    "limitations": ("局限", "不足", "未解决", "limitation", "future work"),
}

_OPPOSITES: tuple[tuple[str, str], ...] = (
    ("有效", "无效"), ("提升", "下降"), ("优于", "劣于"), ("成功", "失败"),
    ("支持", "不支持"), ("增加", "减少"), ("improve", "degrade"),
)


def dimension_of(item: dict[str, Any]) -> str:
    """判定证据所属维度；无法判定返回空字符串，不硬套维度。"""
    raw = str(item.get("dimension") or "").strip()
    if raw in dict(DIMENSIONS):
        return raw
    text = (
        f"{item.get('title') or ''} {item.get('quote') or ''} {item.get('statement') or ''}"
    ).lower()
    for dimension, hints in _DIMENSION_HINTS.items():
        if any(hint in text for hint in hints):
            return dimension
    return ""


def build_comparison(evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """按维度 × 论文/候选生成比较表；每格绑定 evidence_id。"""
    table: dict[str, dict[str, dict[str, Any]]] = {}
    subjects: list[str] = []
    for item in evidence:
        if item.get("coverage") == "candidate" or not str(item.get("quote") or "").strip():
            continue
        dimension = dimension_of(item)
        if not dimension:
            continue
        subject = str(item.get("paper_id") or item.get("title") or item.get("candidate_id") or "")
        if subject and subject not in subjects:
            subjects.append(subject)
        cell = {
            "subject": subject,
            "statement": str(item["quote"])[:400],
            "page": item.get("page"),
            "evidence_id": item["evidence_id"],
            "coverage": item.get("coverage", "metadata"),
            "verified": item.get("verified"),
        }
        table.setdefault(dimension, {})[subject] = cell
    rows = []
    for dimension, label in DIMENSIONS:
        if dimension not in table:
            continue
        rows.append(
            {
                "dimension": dimension,
                "label": label,
                "cells": [table[dimension][subject] for subject in subjects if subject in table[dimension]],
            }
        )
    return {
        "subjects": subjects[:12],
        "rows": rows,
        "note": "表格单元只来自工具返回的证据；空缺表示当前证据未覆盖，不等于论文不存在该内容。",
    }


def _normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", (text or "").lower())


def detect_conflicts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保守冲突判定：只标记明确可说明的不一致/不可比，不做语义臆断。

    分类：
    - ``conflict``：同维度跨主体出现明确相反措辞；
    - ``incomparable``：覆盖类型不同（全文 vs 摘要/元数据）；
    - ``duplicate_source``：同一论文来自多个工具（需人工核对，不断言冲突）。
    """
    conflicts: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        dimension = dimension_of(fact)
        if dimension:
            grouped.setdefault(dimension, []).append(fact)

    for dimension, items in grouped.items():
        for i, left in enumerate(items[:12]):
            for right in items[i + 1: 12]:
                left_subject = left.get("paper_id") or left.get("title") or ""
                right_subject = right.get("paper_id") or right.get("title") or ""
                if left_subject == right_subject:
                    continue
                left_text = str(left.get("statement") or "")
                right_text = str(right.get("statement") or "")
                if _normalize(left_text) == _normalize(right_text):
                    continue
                kind = ""
                reason = ""
                for positive, negative in _OPPOSITES:
                    if (positive in left_text and negative in right_text) or (
                        negative in left_text and positive in right_text
                    ):
                        kind = "conflict"
                        reason = f"「{dimension}」出现相反措辞（{positive}/{negative}），需回原文核对"
                        break
                if not kind and left.get("coverage") != right.get("coverage"):
                    kind = "incomparable"
                    reason = f"「{dimension}」两条证据覆盖类型不同，不能直接比较"
                if kind:
                    conflicts.append(
                        {
                            "kind": kind,
                            "dimension": dimension,
                            "reason": reason,
                            "evidence_ids": [left["evidence_id"], right["evidence_id"]],
                            "papers": [
                                left.get("paper_id") or left.get("title", ""),
                                right.get("paper_id") or right.get("title", ""),
                            ],
                        }
                    )

    by_paper: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        if fact.get("paper_id"):
            by_paper.setdefault(fact["paper_id"], []).append(fact)
    for paper_id, items in by_paper.items():
        if len({item.get("source_tool") for item in items}) > 1:
            conflicts.append(
                {
                    "kind": "duplicate_source",
                    "dimension": "",
                    "reason": "同一论文存在来自不同工具的多条记录，需人工核对一致性",
                    "evidence_ids": [item["evidence_id"] for item in items],
                    "papers": [paper_id],
                }
            )
    return conflicts[:20]


def build_gaps(
    facts: list[dict[str, Any]], conflicts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """从局限性证据推导候选研究空白；每条都带证据链和不确定性。"""
    gaps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for fact in facts:
        text = str(fact.get("statement") or "")
        dimension = dimension_of(fact)
        if dimension != "limitations" and not any(
            hint in text.lower() for hint in ("limitation", "future work", "局限", "不足", "未解决")
        ):
            continue
        key = _normalize(text)[:80]
        if not key or key in seen:
            continue
        seen.add(key)
        full_text = fact.get("coverage") == "full_text"
        counter = [
            paper
            for conflict in conflicts
            if conflict["kind"] == "conflict" and fact["evidence_id"] in conflict["evidence_ids"]
            for paper in conflict.get("papers", [])
        ]
        gaps.append(
            {
                "statement": f"证据提示的待解决问题：{text[:300]}",
                "reasoning_chain": [
                    f"证据 {fact['evidence_id']}（{fact.get('coverage', 'metadata')}）：{text[:200]}",
                    "推理：论文明确报告的局限可作为候选研究问题，但不等同于世界范围内确无相关研究",
                ],
                "uncertainty": "medium" if full_text else "high",
                "supporting_evidence": [fact["evidence_id"]],
                "supporting_papers": [fact.get("paper_id") or fact.get("title", "")],
                "counter_papers": sorted({item for item in counter if item})[:5],
            }
        )
        if len(gaps) >= 5:
            break
    return gaps


def render_narrative(
    *,
    goal: str,
    facts: list[dict[str, Any]],
    inferences: list[dict[str, Any]],
    suggestions: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    comparison: dict[str, Any],
    no_evidence_reason: str,
) -> str:
    """把结构化结果渲染成带标签的中文叙述，不引入任何新事实。"""
    if not facts:
        return (
            f"研究目标：{goal}\n\n"
            f"未找到可用证据：{no_evidence_reason or '工具没有返回可定位的论文信息'}。"
            "因此不给出论文层面的事实、推断或建议。"
        )
    lines = [f"研究目标：{goal}", "", "【事实】以下内容仅来自工具返回的证据："]
    for fact in facts[:12]:
        locator = f"（{fact.get('paper_id') or fact.get('title') or '来源未知'}"
        if fact.get("page"):
            locator += f"，第 {fact['page']} 页"
        locator += f"，{fact['evidence_id']}）"
        lines.append(f"- {fact['statement'][:300]} {locator}")
    lines.extend(["", "【推断】以下为分析性输出，不是论文原文结论："])
    lines.extend(f"- {item['statement']}（不确定性：{item.get('uncertainty', 'unknown')}）" for item in inferences[:6])
    lines.extend(["", "【建议/研究空白】需进一步检索验证："])
    lines.extend(f"- {item['statement']}（不确定性：{item.get('uncertainty', 'unknown')}）" for item in suggestions[:6])
    if comparison["rows"]:
        lines.extend(["", f"【比较表】已生成 {len(comparison['rows'])} 个维度的结构化对照，请展开查看。"])
    if conflicts:
        lines.extend(["", f"【不确定性】检测到 {len(conflicts)} 处冲突或不可比，需回原文核对。"])
    return "\n".join(lines)


__all__ = ["DIMENSIONS", "dimension_of", "build_comparison", "detect_conflicts", "build_gaps", "render_narrative"]
