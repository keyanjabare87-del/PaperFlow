"""Markdown 渲染。

统一在这里做，是为了保证**同一个标签在报告、问答、比较里长得一样**。
如果每个子命令自己拼字符串，很快就会出现"事实/【事实】/[FACT]"三种写法，
读者需要重新理解图例。
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from .schemas import (
    LABEL_FACT,
    LABEL_INFERENCE,
    LABEL_MARKS,
    LABEL_SUGGESTION,
    ReadingResult,
    Statement,
)

#: 每份输出都用同一段图例
LEGEND = (
    "> 标记说明："
    f"{LABEL_MARKS[LABEL_FACT]}可在论文原文核对（附页码与引文）；"
    f"{LABEL_MARKS[LABEL_INFERENCE]}是模型基于事实的解读，不是论文原话；"
    f"{LABEL_MARKS[LABEL_SUGGESTION]}是待验证的推测，不能当作文献结论。"
)


def _citation_line(citation: Any) -> str:
    page = f"第 {citation.page} 页" if citation.page else "页码未知"
    title = citation.title or citation.paper_id
    suffix = ""
    if citation.verified and not citation.exact:
        suffix += "（归一化匹配）"
    if citation.note:
        suffix += f"（{citation.note}）"
    quote = " ".join((citation.quote or "").split())
    return f"—《{title}》{page}：“{quote}”{suffix}"


def render_statement(statement: Statement, indent: int = 0) -> list[str]:
    pad = "  " * indent
    mark = LABEL_MARKS.get(statement.label, f"[{statement.label}]")
    tag = f" {statement.fact_id}" if statement.fact_id else ""
    lines = [f"{pad}- {mark}{tag} {statement.text}"]

    if statement.refs:
        lines.append(f"{pad}  - 依据：{'、'.join(statement.refs)}")
    if statement.note:
        lines.append(f"{pad}  - 说明：{statement.note}")
    for citation in statement.citations:
        lines.append(f"{pad}  {_citation_line(citation)}")
    return lines


def render_statements(statements: Sequence[Statement], title: str = "") -> str:
    lines: list[str] = []
    if title:
        lines += [f"## {title}", ""]
    if not statements:
        lines.append("_（无内容）_")
        return "\n".join(lines)
    for statement in statements:
        lines.extend(render_statement(statement))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 问答
# --------------------------------------------------------------------------- #


def render_answer(answer: Any) -> str:
    lines = ["# 基于证据的问答", "", f"**问题**：{answer.question}", ""]
    if answer.paper_ids:
        lines.append(f"**检索范围**：{'、'.join(answer.paper_ids)}")
        lines.append("")

    if not answer.answerable:
        lines.append(f"**结论**：{answer.reason or '论文中未找到依据'}")
        if answer.inferences:
            lines += ["", "### 未被采信的推断（仅供排查，不作为回答）", ""]
            for statement in answer.inferences:
                lines.extend(render_statement(statement))
        if answer.rejected:
            lines += ["", f"### 被排除的内容（{len(answer.rejected)} 条）", ""]
            for item in answer.rejected:
                lines.append(f"- {item.get('reason', '')}：{str(item.get('text') or '')[:80]}")
        if answer.evidence:
            lines += ["", "### 检索到的证据", ""]
            for evidence in answer.evidence:
                lines.append(
                    f"- {evidence.evidence_id}《{evidence.title}》第 {evidence.page or '?'} 页"
                    f"（相似度 {evidence.score:.3f}）"
                )
        return "\n".join(lines)

    facts = [item for item in answer.statements if item.is_fact]
    inferences = [item for item in answer.statements if not item.is_fact]

    lines += ["## 回答（有原文依据）", ""]
    for statement in facts:
        lines.extend(render_statement(statement))

    if inferences:
        lines += ["", "## 推论（模型基于上述事实的解读）", ""]
        for statement in inferences:
            lines.extend(render_statement(statement))

    if answer.rejected:
        lines += ["", f"## 被排除的内容（{len(answer.rejected)} 条）", ""]
        for item in answer.rejected:
            lines.append(f"- {item.get('reason', '')}：{str(item.get('text') or '')[:80]}")

    lines += ["", "---", "", LEGEND]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 深度阅读
# --------------------------------------------------------------------------- #


def render_reading(result: ReadingResult) -> str:
    stats = result.stats or {}
    lines = [
        f"# 深度阅读：{result.title or result.paper_id}",
        "",
        f"- paper_id：`{result.paper_id}`",
        f"- 解读单元：{stats.get('sections', 0)}　"
        f"事实 {stats.get('facts', 0)} 条　推断 {stats.get('inferences', 0)} 条　"
        f"引用 {stats.get('citations', 0)} 处",
        f"- 耗时：{result.elapsed_seconds:.1f}s",
        "",
        LEGEND,
        "",
    ]

    for warning in result.warnings:
        lines.append(f"> ⚠️ {warning}")
    if result.warnings:
        lines.append("")

    for section in result.sections:
        lines += [f"## {section.heading}", ""]
        if section.pages:
            lines.append(f"_页码：{', '.join(str(page) for page in section.pages)}_")
            lines.append("")
        if section.error:
            lines.append(f"_（{section.error}）_")
            lines.append("")
            continue
        for statement in section.statements:
            lines.extend(render_statement(statement))
        lines.append("")

    if result.rejected:
        lines += ["## 未通过引用校验的内容", ""]
        for item in result.rejected:
            lines.append(f"- {item.get('reason', '')}：{str(item.get('text') or '')[:100]}")
        lines.append("")

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 多论文比较
# --------------------------------------------------------------------------- #


def render_comparison(comparison: Any) -> str:
    lines = ["# 多论文比较", ""]

    if comparison.missing:
        lines.append(f"> ⚠️ 以下论文缺少结构化分析，比较表中为空：{'、'.join(comparison.missing)}")
        lines.append("")

    header = "| 维度 | " + " | ".join(
        f"{paper_id}" for paper_id in comparison.paper_ids
    ) + " |"
    lines += [
        "## 对照表",
        "",
        header,
        "|" + "---|" * (len(comparison.paper_ids) + 1),
    ]

    for name, label in comparison.dimensions:
        row = [f"| **{label}** "]
        for paper_id in comparison.paper_ids:
            cell = comparison.cell(name, paper_id)
            if cell.state != "present":
                row.append("| （无） ")
            else:
                text = cell.text().replace("|", "/")
                state = cell.evidence_state
                if state == "none":
                    text += " 〔无引文〕"
                elif state == "unverified":
                    text += " 〔引文未通过核验〕"
                row.append(f"| {text} ")
        lines.append("".join(row) + "|")

    lines += ["", "## 证据对照", ""]
    for name, label in comparison.dimensions:
        lines.append(f"### {label}")
        lines.append("")
        any_present = False
        for paper_id in comparison.paper_ids:
            cell = comparison.cell(name, paper_id)
            if cell.state != "present":
                lines.append(f"- `{paper_id}`：（无）")
                continue
            any_present = True
            title = comparison.titles.get(paper_id) or paper_id
            lines.append(f"- `{paper_id}`《{title}》：{cell.text()}")
            for citation in cell.citations:
                lines.append(f"  {_citation_line(citation)}")
        if not any_present:
            lines.append("- _（该维度所有论文都没有内容）_")
        lines.append("")

    if comparison.differences:
        lines += ["## 差异归纳", "", LEGEND, ""]
        for statement in comparison.differences:
            lines.extend(render_statement(statement))
        lines.append("")

    if comparison.rejected:
        lines += ["## 未通过校验的差异条目", ""]
        for item in comparison.rejected:
            lines.append(f"- {item.get('reason', '')}：{str(item.get('text') or '')[:100]}")
        lines.append("")

    for warning in comparison.warnings:
        lines.append(f"> ⚠️ {warning}")

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 科研辅助
# --------------------------------------------------------------------------- #


def render_direction(data: dict[str, Any]) -> str:
    lines = [
        "# 研究方向梳理",
        "",
        f"- 库内论文：{data.get('total_papers', 0)} 篇"
        f"（已分类 {data.get('classified', 0)} 篇，待人工确认 {data.get('needs_review', 0)} 篇）",
        "",
        "> 以下统计来自本地文献库的分类与标签表，可随时复算，不是模型推测。",
        "",
    ]

    def block(title: str, rows: Iterable[dict[str, Any]], unit: str = "篇") -> None:
        rows = list(rows)
        if not rows:
            lines.extend([f"## {title}", "", "_（无数据）_", ""])
            return
        lines.extend([f"## {title}", ""])
        for row in rows:
            lines.append(f"- {row['value']}：{row['count']} {unit}")
        lines.append("")

    block("一级方向", data.get("l1") or [])
    block("二级方向", data.get("l2") or [])
    block("常用方法（标签）", data.get("methods") or [], "次")
    block("应用领域（标签）", data.get("applications") or [], "次")
    return "\n".join(lines)


def render_related(data: dict[str, Any]) -> str:
    topic = data.get("topic") or "全部方向"
    lines = [
        f"# 相关工作整理：{topic}",
        "",
        f"- 命中论文：{data.get('total', 0)} 篇",
        "",
        LEGEND,
        "",
    ]
    groups = data.get("groups") or {}
    if not groups:
        lines.append("_（没有匹配的论文）_")
        return "\n".join(lines)

    statements = data.get("statements") or []
    index = 0
    for group, entries in groups.items():
        lines += [f"## {group}", ""]
        for entry in entries:
            lines.append(f"- `{entry['paper_id']}`《{entry['title']}》（{entry.get('year') or '-'}）")
            if entry.get("problem"):
                lines.append(f"  - 研究问题：{entry['problem']}")
            if index < len(statements):
                for citation in statements[index].citations:
                    lines.append(f"  {_citation_line(citation)}")
                if statements[index].label != LABEL_FACT:
                    lines.append("  - （该条无原文证据，按推断处理）")
            index += 1
        lines.append("")
    return "\n".join(lines)


def render_gaps(statements: Sequence[Statement]) -> str:
    lines = [
        "# 研究空白（初步）",
        "",
        f"> 以下全部是{LABEL_MARKS[LABEL_SUGGESTION]}：模型基于比较表做的推测，"
        "**不是文献结论**，需要你自行验证。",
        "",
    ]
    if not statements:
        lines.append("_（没有生成任何空白判断）_")
        return "\n".join(lines)
    for statement in statements:
        lines.extend(render_statement(statement))
    return "\n".join(lines)


def render_reading_report(
    result: ReadingResult,
    *,
    comparison: Any = None,
    gaps: Sequence[Statement] = (),
) -> str:
    """论文阅读报告 = 深读结果（+ 可选比较与空白）。"""
    parts = [render_reading(result)]

    if comparison is not None and comparison.paper_ids:
        parts += ["", "---", "", render_comparison(comparison)]

    if gaps:
        parts += ["", "---", "", render_gaps(gaps)]

    parts += [
        "",
        "---",
        "",
        f"- 生成时间：{_now()}",
        "- 事实条目均可在对应论文中按页码核对；推断与建议不构成文献结论。",
    ]
    return "\n\n".join(parts)


def _now() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
