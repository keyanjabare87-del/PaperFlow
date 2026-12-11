"""研究 Agent 的受控执行器。

与现有 ToolNode 的区别
----------------------
现有 agent 循环让模型自由生成 tool_call。这里为「研究计划」提供一条**受控**路径：

- 工具必须在白名单内，参数经 StructuredTool.args schema 校验（Pydantic）；
- 结果统一成 ``ToolOutcome``：成功/失败、摘要、证据、来源、可追溯 ID、耗时；
- 副作用工具默认拒绝执行，除非传入显式确认；
- 失败可被归类为可重试（429/超时）或需改计划（参数错/无权限）；
- 不把模型自由文本当工具结果——只有工具真实返回才进入证据账本。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from app.research.planning import ALLOWED_TOOLS, HIGH_COST_TOOLS, SIDE_EFFECT_TOOLS

#: 单一结果信封，前端只依赖这套字段
TOOL_RESULT_KEYS = ("ok", "tool", "tool_call_id", "summary", "evidence", "error", "retryable", "elapsed_s", "trace_id")


@dataclass
class ToolOutcome:
    ok: bool
    tool: str
    tool_call_id: str
    summary: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    retryable: bool = False
    elapsed_s: float = 0.0
    trace_id: str = ""
    needs_confirmation: bool = False
    raw: Any = None
    #: 机器可读的结果指标（命中数、证据数等），供下一步决策使用
    metrics: dict[str, Any] = field(default_factory=dict)
    #: 工具显式提供的论文关系边；没有就是空，绝不从文本猜引用关系
    relations: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tool": self.tool,
            "tool_call_id": self.tool_call_id,
            "summary": self.summary[:1200],
            "evidence": self.evidence,
            "error": self.error,
            "retryable": self.retryable,
            "elapsed_s": round(self.elapsed_s, 2),
            "trace_id": self.trace_id,
            "needs_confirmation": self.needs_confirmation,
            "metrics": self.metrics,
            "relations": self.relations,
        }


class ToolValidationError(ValueError):
    """工具参数校验失败（不可重试，需改计划）。"""


def get_tool_registry() -> dict[str, Any]:
    from app.tools.paper_tools import TOOLS

    return {tool.name: tool for tool in TOOLS}


def validate_params(tool: Any, params: dict[str, Any]) -> dict[str, Any]:
    """用工具自带 Pydantic schema 校验参数，返回清洗后的 dict。"""
    if not isinstance(params, dict):
        raise ToolValidationError("参数必须是对象")
    try:
        args_schema = tool.args_schema
        if args_schema is None:
            return dict(params)
        validated = args_schema.model_validate(params)
        if hasattr(validated, "model_dump"):
            return validated.model_dump()
        return dict(validated)
    except Exception as exc:  # noqa: BLE001 - Pydantic 异常统一成用户可读
        raise ToolValidationError(f"参数校验失败：{exc}") from exc


def _summarize(tool_name: str, value: Any) -> str:
    """把工具返回压成短摘要；不泄露绝对路径/堆栈。"""
    if value is None:
        return "（工具返回空）"
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            text = str(value)
    # 简单脱敏：Windows/Unix 绝对路径
    import re

    text = re.sub(r"[A-Za-z]:\\[^\s\"',}\]]+", "<path>", text)
    text = re.sub(r"(?<!\w)/(?:home|Users|tmp)/[^\s\"',}\]]+", "<path>", text)
    return text[:900]


def _classify_error(error: str) -> bool:
    """是否值得重试：限流/超时/网络抖动可重试；参数/权限不可重试。"""
    lowered = error.lower()
    return any(token in lowered for token in ("429", "timeout", "timed out", "temporarily", "connection", "rate limit"))


class ResearchExecutor:
    def __init__(
        self,
        tool_registry: dict[str, Any] | None = None,
        *,
        confirm_side_effects: bool = False,
    ) -> None:
        self.tools = tool_registry if tool_registry is not None else get_tool_registry()
        self.confirm_side_effects = confirm_side_effects

    def execute(
        self,
        tool_name: str,
        params: dict[str, Any],
        *,
        confirmed: bool = False,
    ) -> ToolOutcome:
        call_id = f"TC-{uuid.uuid4().hex[:12]}"
        trace_id = f"TR-{uuid.uuid4().hex[:12]}"
        started = time.monotonic()

        if tool_name not in ALLOWED_TOOLS or tool_name not in self.tools:
            return ToolOutcome(
                False, tool_name, call_id,
                error=f"工具不在允许列表：{tool_name}", retryable=False, trace_id=trace_id,
            )
        if tool_name in SIDE_EFFECT_TOOLS and not (confirmed or self.confirm_side_effects):
            return ToolOutcome(
                False, tool_name, call_id,
                error="该工具有副作用，需用户确认后执行", retryable=False,
                needs_confirmation=True, trace_id=trace_id,
            )
        if tool_name in HIGH_COST_TOOLS and not (confirmed or self.confirm_side_effects):
            return ToolOutcome(
                False, tool_name, call_id,
                error="该步骤耗时较长（本地模型约 1 分钟），需用户确认后执行",
                retryable=False, needs_confirmation=True, trace_id=trace_id,
            )

        tool = self.tools[tool_name]
        try:
            clean = validate_params(tool, params)
        except ToolValidationError as exc:
            return ToolOutcome(
                False, tool_name, call_id, error=str(exc), retryable=False, trace_id=trace_id,
            )

        try:
            raw = tool.invoke(clean)
        except Exception as exc:  # noqa: BLE001 - 工具异常必须归一化
            message = _summarize(tool_name, f"{type(exc).__name__}: {exc}")
            return ToolOutcome(
                False, tool_name, call_id, error=message,
                retryable=_classify_error(message),
                elapsed_s=time.monotonic() - started, trace_id=trace_id,
            )

        evidence = _extract_evidence(tool_name, raw, clean)
        return ToolOutcome(
            True, tool_name, call_id,
            summary=_summarize(tool_name, raw),
            evidence=evidence,
            elapsed_s=time.monotonic() - started,
            trace_id=trace_id, raw=raw,
            metrics=_extract_metrics(tool_name, raw, evidence),
            relations=_extract_relations(tool_name, raw, clean, evidence),
        )


def _new_evidence_id() -> str:
    return f"EV-{uuid.uuid4().hex[:10]}"


def _extract_evidence(
    tool_name: str, value: Any, params: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """从工具输出中抽取可追溯证据；没有就返回空，绝不编造。

    支持三种现有工具输出形态：
    1. JSON（papers/results/items/evidence）——结构化元数据；
    2. ``rag_paper_qa`` 的「引用 / 原文 / 页码」行——全文证据；
    3. ``summarize_paper`` 的「- 字段: 摘要 / · 条目 / 页码」行——按维度切分；
    4. ``search_papers_online`` 的候选行——登记为 candidate，**不是论文事实**。
    """
    if not isinstance(value, str) or not value.strip():
        return []
    params = params or {}
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return _extract_text_evidence(tool_name, value, params)

    items: list[dict[str, Any]] = []
    rows: list[Any] = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("papers", "results", "items", "evidence"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                rows = candidate
                break

    for row in rows[:12]:
        if not isinstance(row, dict):
            continue
        paper_id = str(row.get("paper_id") or row.get("id") or "")
        title = str(row.get("title") or "")
        full_quote = str(row.get("quote") or row.get("content") or "")
        abstract = str(row.get("abstract") or "")
        quote = full_quote or abstract
        if not paper_id and not title:
            continue
        items.append(
            {
                "evidence_id": _new_evidence_id(),
                "paper_id": paper_id,
                "title": title[:200],
                "page": row.get("page") if isinstance(row.get("page"), int) else None,
                "quote": quote[:600],
                "source_tool": tool_name,
                "coverage": "full_text" if full_quote else "metadata",
                "dimension": str(row.get("dimension") or "")[:60],
                "candidate_id": str(row.get("candidate_id") or "")[:60],
                "verified": row.get("verified") if isinstance(row.get("verified"), bool) else None,
            }
        )
    return items


def _extract_text_evidence(
    tool_name: str, value: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    import re

    items: list[dict[str, Any]] = []
    paper_id = str(params.get("paper_id") or "")
    fully_verified = "引用校验：通过" in value

    # RAG 引文：引用：标题，第 N 页 / 原文：引文
    rag_lines = value.splitlines()
    for index, line in enumerate(rag_lines):
        citation = re.match(r"^引用：(.+?)，第\s*(\d+)\s*页\s*$", line.strip())
        if not citation:
            continue
        quote = ""
        for following in rag_lines[index + 1: index + 4]:
            if following.startswith("原文："):
                quote = following[len("原文："):].strip()
                break
        items.append(
            {
                "evidence_id": _new_evidence_id(),
                "paper_id": paper_id,
                "title": citation.group(1).strip()[:200],
                "page": int(citation.group(2)),
                "quote": quote[:600],
                "source_tool": tool_name,
                "coverage": "full_text",
                "dimension": "",
                "candidate_id": "",
                "verified": fully_verified if quote else None,
            }
        )

    # 结构化摘要：按维度切分（- key: summary / · item / 页码：[n]）
    if tool_name == "summarize_paper":
        current: dict[str, Any] | None = None

        def flush() -> None:
            if current and (current.get("quote") or current.get("summary_items")):
                text = current.get("quote", "")
                extra = "；".join(current.get("summary_items", [])[:4])
                if extra:
                    text = f"{text}（要点：{extra}）" if text else extra
                items.append(
                    {
                        "evidence_id": _new_evidence_id(),
                        "paper_id": paper_id,
                        "title": "",
                        "page": current.get("page"),
                        "quote": text[:600],
                        "source_tool": tool_name,
                        "coverage": "full_text",
                        "dimension": current.get("dimension", ""),
                        "candidate_id": "",
                        "verified": None,
                    }
                )

        for line in rag_lines:
            field = re.match(r"^-\s*(research_problem|methodology|dataset|evaluation_metrics|"
                             r"experimental_results|contributions|limitations|related_work)\s*[:：]\s*(.+)$", line)
            if field:
                flush()
                current = {
                    "dimension": field.group(1), "quote": field.group(2).strip(),
                    "summary_items": [], "page": None,
                }
                continue
            if current is None:
                continue
            item_match = re.match(r"^\s*·\s*(.+)$", line)
            if item_match:
                current["summary_items"].append(item_match.group(1).strip())
                continue
            page_match = re.match(r"^\s*页码：\[?([\d,\s]+)", line)
            if page_match and current.get("page") is None:
                try:
                    current["page"] = int(page_match.group(1).split(",")[0].strip())
                except ValueError:
                    pass
        flush()

    # 在线检索候选：只登记 candidate，不冒充论文证据
    if tool_name == "search_papers_online":
        for line in rag_lines:
            match = re.match(r"^-\s*(C-[0-9a-fA-F]+)\s+(.+)$", line.strip())
            if not match:
                continue
            items.append(
                {
                    "evidence_id": _new_evidence_id(),
                    "paper_id": "",
                    "title": match.group(2).strip()[:200],
                    "page": None,
                    "quote": "",
                    "source_tool": tool_name,
                    "coverage": "candidate",
                    "dimension": "",
                    "candidate_id": match.group(1),
                    "verified": None,
                }
            )

    # 兼容人类可读文本中的论文 ID（仅元数据）
    for match in re.finditer(r"(?:论文ID|paper_id)\s*[:：]\s*(P-[0-9a-f]+)", value, re.I):
        line_start = value.rfind("\n", 0, match.start()) + 1
        line_end = value.find("\n", match.end())
        title_line = value[line_start: line_end if line_end >= 0 else len(value)]
        title_match = re.search(r"标题\s*[:：]\s*(.+)", title_line)
        items.append(
            {
                "evidence_id": _new_evidence_id(),
                "paper_id": match.group(1),
                "title": (title_match.group(1).strip()[:200] if title_match else ""),
                "page": None,
                "quote": "",
                "source_tool": tool_name,
                "coverage": "metadata",
                "dimension": "",
                "candidate_id": "",
                "verified": None,
            }
        )
    return items[:12]


def _extract_metrics(
    tool_name: str, value: Any, evidence: list[dict[str, Any]]
) -> dict[str, Any]:
    """抽取机器可读指标，供服务层决定下一步；解析不出来就是空，不猜。"""
    import re

    metrics: dict[str, Any] = {
        "evidence_count": len(evidence),
        "candidate_count": sum(1 for item in evidence if item.get("coverage") == "candidate"),
    }
    if isinstance(value, str):
        match = re.search(r"检索到\s*(\d+)\s*篇候选", value)
        if match:
            metrics["hit_count"] = int(match.group(1))
        match = re.search(r"共\s*(\d+)\s*条", value)
        if match:
            metrics["result_count"] = int(match.group(1))
        if "未找到依据" in value:
            metrics["no_evidence"] = True
    if "hit_count" not in metrics:
        metrics["hit_count"] = metrics["candidate_count"] or metrics["evidence_count"]
    return metrics


def _extract_relations(
    tool_name: str,
    value: Any,
    params: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """只登记工具**显式提供**的关系；否则最多登记主题相关，绝不推断引用边。"""
    import json

    raw_relations: list[dict[str, Any]] = []
    if isinstance(value, str):
        try:
            payload = json.loads(value)
            if isinstance(payload, dict):
                rows = payload.get("relations") or payload.get("citations") or []
                if isinstance(rows, list):
                    raw_relations = [row for row in rows if isinstance(row, dict)]
        except (TypeError, ValueError):
            pass

    relations: list[dict[str, Any]] = []
    for row in raw_relations[:12]:
        relation = str(row.get("relation") or "").strip()
        if relation not in ("cites", "cited_by", "related_topic"):
            continue  # 未知关系类型一律丢弃，不猜
        relations.append(
            {
                "from_paper": str(row.get("from_paper") or ""),
                "to_paper": str(row.get("to_paper") or ""),
                "relation": relation,
                "source": f"{tool_name}:explicit",
                "evidence_id": str(row.get("evidence_id") or ""),
            }
        )

    # trace_paper 场景：目标 paper_id + 同主题候选 → related_topic（不是 cites）
    if tool_name == "search_papers_online" and params.get("paper_id"):
        for item in evidence:
            if item.get("coverage") != "candidate":
                continue
            relations.append(
                {
                    "from_paper": str(params["paper_id"]),
                    "to_paper": item.get("candidate_id", ""),
                    "relation": "related_topic",
                    "source": f"{tool_name}:topic_match",
                    "evidence_id": item["evidence_id"],
                }
            )
    return [item for item in relations if item["from_paper"] and item["to_paper"]][:12]


__all__ = ["ResearchExecutor", "ToolOutcome", "ToolValidationError", "validate_params", "TOOL_RESULT_KEYS"]
