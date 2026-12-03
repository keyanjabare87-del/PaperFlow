"""多论文比较。

比较六件事：研究问题、方法、数据集、指标、创新点、局限。

可信度设计：

- **每个格子都来自阶段 3 的结构化分析**（那里有逐条证据核验），并带上页码与原文，
  而不是让模型现编一张表；
- 分析里没有的维度一律记 ``（无）`` 并标为 ``absent``——**不用模型补空**。
  "这篇论文没报告数据集"和"这篇论文没做实验"是两件事，只有前者能说；
- 模型只在最后一步做"差异归纳"，输出强制为 ``inference``，且必须用
  ``论文ID:维度`` 指向表格里真实存在的格子。引用不存在的格子会被丢掉。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any, Sequence

from .citation import citations_from_analysis_field
from .jsonutil import parse_json_object
from .schemas import LABEL_INFERENCE, LABEL_LABELS, Citation, Statement

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROMPT_PATH = PROJECT_ROOT / "prompts" / "assist_comparison.txt"

#: 参与比较的维度：(分析字段名, 中文名, 优先展示哪一侧)
#: 表格要能一屏读完，所以每格只出一份内容：
#: - 问题/方法/局限：中文 summary 更清楚，items 往往是同义复述；
#: - 数据集/指标：items 是论文里的具体名称，比 summary 精确；
#: - 创新点：items 是逐条贡献，比 summary 完整。
DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("research_problem", "研究问题", "summary"),
    ("methodology", "方法", "summary"),
    ("dataset", "数据集", "items"),
    ("evaluation_metrics", "评价指标", "items"),
    ("contributions", "创新点", "items"),
    ("limitations", "局限", "summary"),
)

#: 表格里单个格子最多列几条
MAX_ITEMS = 4

#: 空值占位（模型与人都能一眼看出"分析里没有"）
ABSENT = "（无）"

NUM_PREDICT = 900


@dataclass
class Cell:
    """比较表中的一个格子。"""

    paper_id: str
    dimension: str
    summary: str = ""
    items: list[str] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)
    #: present / absent
    state: str = "absent"
    #: 展示时优先用 summary 还是 items（由维度决定）
    prefer: str = "summary"

    @property
    def ref(self) -> str:
        return f"{self.paper_id}:{self.dimension}"

    @property
    def evidence_state(self) -> str:
        """单元格的证据状态：ok / unverified / none。

        读者需要一眼看出"这句有没有原文支撑"：比较表最容易让人误以为
        表格里的每句话都是论文原话。
        """
        if not self.citations:
            return "none"
        if any(citation.verified for citation in self.citations):
            return "ok"
        return "unverified"

    def text(self) -> str:
        return _merge_text(self.summary, self.items, self.prefer)

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_id": self.paper_id,
            "dimension": self.dimension,
            "summary": self.summary,
            "items": list(self.items),
            "citations": [item.to_dict() for item in self.citations],
            "state": self.state,
            "evidence_state": self.evidence_state,
            "ref": self.ref,
        }


@dataclass
class Comparison:
    """比较结果。"""

    paper_ids: list[str] = field(default_factory=list)
    titles: dict[str, str] = field(default_factory=dict)
    #: dimension -> paper_id -> Cell
    cells: dict[str, dict[str, Cell]] = field(default_factory=dict)
    differences: list[Statement] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    #: 缺少结构化分析的论文
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0

    def cell(self, dimension: str, paper_id: str) -> Cell:
        return self.cells.get(dimension, {}).get(paper_id) or Cell(paper_id, dimension)

    def present_count(self, dimension: str) -> int:
        return sum(
            1 for cell in self.cells.get(dimension, {}).values() if cell.state == "present"
        )

    @property
    def dimensions(self) -> list[tuple[str, str]]:
        return [(name, label) for name, label, _ in DIMENSIONS if name in self.cells]

    def to_dict(self) -> dict[str, Any]:
        return {
            "paper_ids": list(self.paper_ids),
            "titles": dict(self.titles),
            "dimensions": [
                {
                    "dimension": name,
                    "label": label,
                    "cells": [
                        self.cell(name, paper_id).to_dict() for paper_id in self.paper_ids
                    ],
                }
                for name, label, _ in DIMENSIONS
            ],
            "differences": [item.to_dict() for item in self.differences],
            "rejected": list(self.rejected),
            "missing": list(self.missing),
            "warnings": list(self.warnings),
            "elapsed_seconds": round(self.elapsed_seconds, 2),
        }


class Comparer:
    """多论文比较器。"""

    def __init__(
        self,
        analysis_store: Any = None,
        registry: Any = None,
        client: Any = None,
        *,
        db_path: str | Path | None = None,
        parsed_dir: str | Path | None = None,
    ) -> None:
        if registry is None:
            from data.database.paper_registry import DB_PATH, PaperRegistry

            registry = PaperRegistry(db_path or DB_PATH)
        self.registry = registry

        if analysis_store is None:
            from app.analysis.store import AnalysisStore

            analysis_store = AnalysisStore(
                db_path=getattr(registry, "db_path", db_path), parsed_dir=parsed_dir
            )
            analysis_store.initialize()
        self.analysis_store = analysis_store
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            from app.llm.model_router import get_model_router

            self._client = get_model_router().client_for("comparison")
        return self._client

    # ---------------------------- 采集 ---------------------------- #

    def collect(self, paper_ids: Sequence[str]) -> Comparison:
        """从结构化分析里拼出比较表（不调用模型）。"""
        started = time.monotonic()
        comparison = Comparison(paper_ids=[str(item) for item in paper_ids])

        for paper_id in comparison.paper_ids:
            paper = self.registry.get_paper(paper_id)
            if not paper:
                comparison.missing.append(paper_id)
                comparison.warnings.append(f"未找到论文：{paper_id}")
                continue
            title = str(paper.get("title") or "")
            comparison.titles[paper_id] = title

            analysis = None
            try:
                analysis = self.analysis_store.load_analysis(paper_id)
            except Exception as exc:
                comparison.warnings.append(f"{paper_id} 读取分析失败：{type(exc).__name__}: {exc}")

            if analysis is None:
                comparison.missing.append(paper_id)
                comparison.warnings.append(
                    f"{paper_id} 缺少结构化分析，比较表中记为空（可先 --reparse）"
                )

            for name, _label, prefer in DIMENSIONS:
                cell = Cell(paper_id=paper_id, dimension=name, prefer=prefer)
                field_value = getattr(analysis, name, None) if analysis is not None else None
                if field_value is not None:
                    cell.summary = str(getattr(field_value, "summary", "") or "").strip()
                    cell.items = [
                        str(item).strip()
                        for item in (getattr(field_value, "items", None) or [])
                        if str(item).strip()
                    ][:MAX_ITEMS]
                    cell.citations = citations_from_analysis_field(
                        field_value, paper_id=paper_id, title=title
                    )
                    if cell.summary or cell.items:
                        cell.state = "present"
                comparison.cells.setdefault(name, {})[paper_id] = cell

        comparison.elapsed_seconds = time.monotonic() - started
        return comparison

    # ---------------------------- 差异归纳 ---------------------------- #

    def analyze(self, comparison: Comparison, *, use_llm: bool = True) -> Comparison:
        """让模型归纳跨论文差异（强制标为推断）。"""
        if not use_llm or len(comparison.paper_ids) < 2:
            return comparison
        if not any(comparison.present_count(name) >= 2 for name, _, _ in DIMENSIONS):
            comparison.warnings.append("没有两个及以上论文在同一维度有内容，无法比较")
            return comparison

        table = comparison_table_text(comparison)
        template = Template(PROMPT_PATH.read_text(encoding="utf-8"))
        prompt = template.safe_substitute(table=table)

        try:
            raw = self.client.generate(
                prompt, format="json", think=False, num_predict=NUM_PREDICT, temperature=0.0
            )
        except Exception as exc:
            comparison.warnings.append(f"差异归纳失败：{type(exc).__name__}: {exc}")
            return comparison

        payload = parse_json_object(raw)
        if payload is None:
            comparison.warnings.append("差异归纳返回的不是合法 JSON")
            return comparison

        available = available_refs(comparison)
        for index, item in enumerate(payload.get("items") or [], start=1):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            raw_refs = item.get("refs") or []
            if isinstance(raw_refs, str):
                raw_refs = [raw_refs]
            refs = [str(ref).strip() for ref in raw_refs if str(ref).strip()]
            valid_refs = [ref for ref in refs if ref in available]
            invalid = [ref for ref in refs if ref not in available]

            if invalid:
                comparison.rejected.append(
                    {
                        "index": index,
                        "text": text[:120],
                        "reason": f"引用了表中不存在的参照：{', '.join(invalid)}",
                    }
                )
                if not valid_refs:
                    continue

            comparison.differences.append(
                Statement(
                    label=LABEL_INFERENCE,
                    text=text,
                    refs=valid_refs,
                    note="" if valid_refs else "未引用具体条目",
                )
            )

        return comparison


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


def _merge_text(summary: str, items: Sequence[str], prefer: str = "summary") -> str:
    """合并 summary 与 items，并去掉同义复述。

    实测：阶段 3 对同一字段常同时给 summary 与 items，两者说的是同一件事
    （"提出软模态绑定策略…" / "软模态绑定策略对齐跨数据集无配对样本"）。
    两张都展示会让表格看起来"信息很多"，实际读起来是重复。
    """
    joined = "、".join(items[:MAX_ITEMS]) if items else ""
    if prefer == "items" and joined:
        return joined
    if summary:
        return summary
    return joined


def _same_saying(left: str, right: str) -> bool:
    a = re.sub(r"[^\w\u4e00-\u9fff]", "", (left or "").lower())
    b = re.sub(r"[^\w\u4e00-\u9fff]", "", (right or "").lower())
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 8 and shorter in longer


def comparison_table_text(comparison: Comparison) -> str:
    """把比较表渲染成给模型看的紧凑文本（带 ``论文ID:维度`` 参照）。"""
    header = "| 维度 | " + " | ".join(
        f"{paper_id} {comparison.titles.get(paper_id, '')[:24]}"
        for paper_id in comparison.paper_ids
    ) + " |"
    lines = [header, "|" + "---|" * (len(comparison.paper_ids) + 1)]

    for name, label, _ in DIMENSIONS:
        row = [f"| {label} "]
        for paper_id in comparison.paper_ids:
            cell = comparison.cell(name, paper_id)
            value = cell.text() if cell.state == "present" else ABSENT
            row.append(f"| [{cell.ref}] {value} ")
        lines.append("".join(row) + "|")
    return "\n".join(lines)


def available_refs(comparison: Comparison, *, include_absent: bool = True) -> set[str]:
    """有效参照集合。

    ``include_absent=True``（默认）允许引用"该维度没有内容"的格子——
    「P-1 未报告局限」这类判断本身是有信息量的，而且它指向的确实是表里存在的格子。
    真正要拦的是**编造出来的**参照（不存在的论文或不存在的维度）。
    """
    refs: set[str] = set()
    for name, cells in comparison.cells.items():
        for paper_id, cell in cells.items():
            if include_absent or cell.state == "present":
                refs.add(f"{paper_id}:{name}")
    return refs


def dimension_label(name: str) -> str:
    for key, label, _prefer in DIMENSIONS:
        if key == name:
            return label
    return LABEL_LABELS.get(name, name)
