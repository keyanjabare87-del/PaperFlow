"""科研辅助：方向梳理、相关工作、方法差异、研究空白、阅读报告。

四个能力对"证据"的要求不同，因此分成两类实现：

- **可聚合的事实**（方向分布、方法使用频次、相关工作清单）：直接来自本地库的
  分类与结构化分析，不经过模型。这类内容是可以复算的，模型参与只会引入误差。
- **需要判断的内容**（研究空白）：只能由模型生成，因此强制标为 ``suggestion``，
  要求写清 ``why`` 与 ``risk``，并禁止使用"首次""尚无人研究"这类断言——
  本地库里没有的论文，不等于世界上不存在。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any, Sequence

from .citation import citations_from_analysis_field, check_refs, field_label
from .comparison import Comparison, available_refs, comparison_table_text
from .jsonutil import parse_json_object
from .schemas import LABEL_FACT, LABEL_INFERENCE, LABEL_SUGGESTION, Statement

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GAP_PROMPT_PATH = PROJECT_ROOT / "prompts" / "assist_gaps.txt"

NUM_PREDICT = 900


@dataclass
class DirectionEntry:
    """方向分布中的一行。"""

    value: str
    count: int
    papers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "count": self.count, "papers": list(self.papers)}


class ResearchAssistant:
    """科研辅助（只读）。"""

    def __init__(
        self,
        library: Any = None,
        client: Any = None,
        *,
        db_path: str | Path | None = None,
        parsed_dir: str | Path | None = None,
    ) -> None:
        if library is None:
            from app.library.library_service import LibraryService

            library = LibraryService(db_path=db_path, parsed_dir=parsed_dir)
        self.library = library
        self.registry = library.registry
        # 惰性：构造 AnalysisStore 会 CREATE TABLE，而 --map 这类纯统计命令
        # 不该因为一次查询就在库里加表。
        self._analysis_store = None
        self._client = client

    @property
    def analysis_store(self) -> Any:
        if self._analysis_store is None:
            self._analysis_store = self.library.analysis_store
        return self._analysis_store

    @property
    def client(self) -> Any:
        if self._client is None:
            from app.llm.model_router import get_model_router

            self._client = get_model_router().client_for("research")
        return self._client

    # ---------------------------- 方向梳理 ---------------------------- #

    def direction_map(self, top: int = 10) -> dict[str, Any]:
        """统计文献库的方向分布（**纯事实，可复算**）。

        数据来自分类表与标签表，不调用模型：模型对"你库里有什么"没有额外信息，
        让它参与只会让数字变得不可核对。
        """
        tables = self.library.tables()
        db_path = Path(getattr(self.registry, "db_path", None) or "")
        result: dict[str, Any] = {
            "total_papers": 0,
            "classified": 0,
            "needs_review": 0,
            "l1": [],
            "l2": [],
            "methods": [],
            "applications": [],
        }
        if not db_path.exists():
            return result

        with sqlite3.connect(db_path) as connection:
            connection.row_factory = sqlite3.Row
            if "papers" in tables:
                result["total_papers"] = int(
                    connection.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
                )
            if "paper_classification" not in tables:
                return result

            result["classified"] = int(
                connection.execute("SELECT COUNT(*) FROM paper_classification").fetchone()[0]
            )
            result["needs_review"] = int(
                connection.execute(
                    "SELECT COUNT(*) FROM paper_classification WHERE needs_review = 1"
                ).fetchone()[0]
            )
            result["l1"] = _group_with_papers(connection, "l1", top)
            result["l2"] = _group_with_papers(connection, "l2", top)

            if "paper_tags" in tables:
                result["methods"] = _group_tags(connection, "method", top)
                result["applications"] = _group_tags(connection, "application", top)

        return result

    # ---------------------------- 相关工作 ---------------------------- #

    def related_work(self, topic: str = "", limit: int = 12) -> dict[str, Any]:
        """按方向整理相关工作。

        每篇论文给出"研究问题 + 证据"，事实优先；阶段 3 没给证据的降级为推断。
        """
        from app.library.query import LibraryQuery

        query = LibraryQuery(category=topic, limit=limit) if topic else LibraryQuery(limit=limit)
        found = self.library.search(query)
        # 没有分析表就说明这个库还没做过阶段 3，此时不该为了读它而建表
        has_analysis = "paper_analysis" in self.library.tables()

        groups: dict[str, list[dict[str, Any]]] = {}
        statements: list[Statement] = []

        for item in found["items"]:
            paper_id = item["paper_id"]
            title = item.get("title") or ""
            path = item.get("class_path") or []
            group = " / ".join(str(part) for part in path) or (item.get("category") or "未分类")

            analysis = None
            if has_analysis:
                try:
                    analysis = self.analysis_store.load_analysis(paper_id)
                except Exception:
                    analysis = None

            entry: dict[str, Any] = {
                "paper_id": paper_id,
                "title": title,
                "year": item.get("year"),
                "group": group,
                "problem": "",
            }

            field_value = getattr(analysis, "research_problem", None) if analysis else None
            if field_value is not None and (field_value.summary or field_value.items):
                summary = str(field_value.summary or "").strip()
                items = [str(value).strip() for value in (field_value.items or []) if str(value).strip()]
                text = summary or "、".join(items[:4])
                label_for_field, note = field_label(field_value)
                citations = (
                    citations_from_analysis_field(field_value, paper_id=paper_id, title=title)
                    if label_for_field == LABEL_FACT
                    else []
                )
                entry["problem"] = text
                statements.append(
                    Statement(
                        label=label_for_field,
                        text=f"《{title}》：{text}",
                        citations=citations,
                        note=note,
                    )
                )
            else:
                statements.append(
                    Statement(
                        label=LABEL_INFERENCE,
                        text=f"《{title}》：库中没有该论文的研究问题描述（可用 --reparse 补充）",
                        note="缺少结构化分析",
                    )
                )
                entry["problem"] = "（未解析）"

            groups.setdefault(group, []).append(entry)

        return {
            "topic": topic,
            "total": found["total"],
            "groups": groups,
            "statements": statements,
        }

    # ---------------------------- 研究空白 ---------------------------- #

    def gaps(self, comparison: Comparison, *, use_llm: bool = True) -> list[Statement]:
        """从比较表的局限维度推"可能的研究空白"（**一律标为建议**）。"""
        if not use_llm:
            return []
        if not comparison.paper_ids:
            return []

        questions = _questions_from(comparison)
        template = Template(GAP_PROMPT_PATH.read_text(encoding="utf-8"))
        prompt = template.safe_substitute(
            table=comparison_table_text(comparison),
            questions=questions,
        )

        try:
            raw = self.client.generate(
                prompt, format="json", think=False, num_predict=NUM_PREDICT, temperature=0.3
            )
        except Exception as exc:
            comparison.warnings.append(f"研究空白生成失败：{type(exc).__name__}: {exc}")
            return []

        payload = parse_json_object(raw)
        if payload is None:
            comparison.warnings.append("研究空白生成返回的不是合法 JSON")
            return []

        available = available_refs(comparison)
        statements: list[Statement] = []
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            raw_refs = item.get("refs") or []
            if isinstance(raw_refs, str):
                raw_refs = [raw_refs]
            refs = [str(ref).strip() for ref in raw_refs if str(ref).strip()]
            valid = check_refs(refs, available)

            why = str(item.get("why") or "").strip()
            risk = str(item.get("risk") or "").strip()
            note_parts = []
            if why:
                note_parts.append(why)
            if risk:
                note_parts.append(f"风险：{risk}")
            if refs and not valid:
                note_parts.append("（模型给出的参照不在比较表中，已丢弃）")

            statements.append(
                Statement(
                    label=LABEL_SUGGESTION,
                    text=text,
                    refs=valid,
                    note="；".join(note_parts),
                )
            )

        return statements


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #


def _group_with_papers(connection: sqlite3.Connection, column: str, top: int) -> list[dict[str, Any]]:
    rows = connection.execute(
        f"""
        SELECT COALESCE({column}, '未标注') AS value, COUNT(*) AS n,
               GROUP_CONCAT(paper_id) AS ids
        FROM paper_classification
        GROUP BY {column}
        ORDER BY n DESC
        LIMIT ?
        """,
        (top,),
    ).fetchall()
    return [
        {
            "value": row["value"],
            "count": int(row["n"]),
            "papers": str(row["ids"] or "").split(",") if row["ids"] else [],
        }
        for row in rows
    ]


def _group_tags(connection: sqlite3.Connection, tag_type: str, top: int) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT tag, COUNT(*) AS n FROM paper_tags
        WHERE tag_type = ?
        GROUP BY lower(tag)
        ORDER BY n DESC
        LIMIT ?
        """,
        (tag_type, top),
    ).fetchall()
    return [{"value": row["tag"], "count": int(row["n"]), "papers": []} for row in rows]


def _questions_from(comparison: Comparison) -> str:
    """把"哪些维度上多篇论文写法不同"变成给模型的提示。"""
    lines = ["比较表中各维度的情况："]
    for name, label in comparison.dimensions:
        present = comparison.present_count(name)
        lines.append(f"- {label}：{present}/{len(comparison.paper_ids)} 篇有内容")
    limitations = comparison.present_count("limitations")
    if limitations == 0:
        lines.append("- 注意：没有任何论文分析了局限，请不要假装知道它们的局限")
    return "\n".join(lines)
