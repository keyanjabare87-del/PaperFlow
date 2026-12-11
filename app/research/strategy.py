"""研究问题拆解与检索策略。

职责
----
把宽泛目标拆成可独立检索的子问题，为每个子问题生成：
核心概念、同义词、排除条件、检索式、拟用数据源及理由。

原则与现有 ``planning.py`` 一致：
- **规则优先**：确定性拆解始终可用；模型仅用于补充，输出必须过严格 schema，
  失败回退规则结果。
- **不编造**：策略里不出现论文标题、作者、引用或实验结论；只描述"查什么、去哪查"。
- **策略与计划分离**：策略解释为什么这样拆，计划是真正要执行的步骤。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

#: 数据源及其可解释的用途，供策略标注理由；与 discovery 层现有源一致
SOURCE_RATIONALE: dict[str, str] = {
    "openalex": "元数据覆盖广，适合建立候选全集",
    "arxiv": "预印本更新快，适合追踪最新方法",
    "crossref": "出版商元数据权威，适合核对正式发表信息",
    "semantic_scholar": "提供引用计数等关联信号；匿名访问可能受限",
    "local_library": "只查用户已有文献，不引入外部数据",
}

_ALLOWED_SOURCES = frozenset(SOURCE_RATIONALE)

_STOPWORDS = (
    "帮我", "请", "一下", "给我", "我想", "需要", "论文", "文献", "关于", "的", "了",
    "和", "与", "及", "或者", "以及", "有哪些", "有什么", "怎么样", "如何", "进行",
)


@dataclass
class SubQuestion:
    id: str
    question: str
    concepts: list[str] = field(default_factory=list)
    synonyms: list[str] = field(default_factory=list)
    exclusions: list[str] = field(default_factory=list)
    query: str = ""
    source: str = "openalex"
    rationale: str = ""
    year_from: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ResearchStrategy:
    goal: str
    intent: str
    subquestions: list[SubQuestion] = field(default_factory=list)
    scope_notes: list[str] = field(default_factory=list)
    source: str = "rules"
    strategy_id: str = field(default_factory=lambda: f"RT-{uuid.uuid4().hex[:12]}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "goal": self.goal,
            "intent": self.intent,
            "source": self.source,
            "scope_notes": list(self.scope_notes),
            "subquestions": [item.to_dict() for item in self.subquestions],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ResearchStrategy | None:
        """校验持久化/模型输出；非法返回 None。"""
        if not isinstance(raw, dict):
            return None
        items = raw.get("subquestions")
        if not isinstance(items, list) or not (1 <= len(items) <= 5):
            return None
        subquestions: list[SubQuestion] = []
        for index, item in enumerate(items, 1):
            if not isinstance(item, dict):
                return None
            question = " ".join(str(item.get("question") or "").split())
            query = " ".join(str(item.get("query") or "").split())
            source = str(item.get("source") or "openalex").strip().lower()
            if not question or not query or source not in _ALLOWED_SOURCES:
                return None
            if _looks_like_paper_reference(query):
                return None
            subquestions.append(
                SubQuestion(
                    id=str(item.get("id") or f"SQ-{index}"),
                    question=question[:300],
                    concepts=_string_list(item.get("concepts")),
                    synonyms=_string_list(item.get("synonyms")),
                    exclusions=_string_list(item.get("exclusions")),
                    query=query[:400],
                    source=source,
                    rationale=" ".join(str(item.get("rationale") or "").split())[:300],
                    year_from=int(item.get("year_from") or 0)
                    if str(item.get("year_from") or "0").isdigit() else 0,
                )
            )
        return cls(
            goal=str(raw.get("goal") or "")[:2000],
            intent=str(raw.get("intent") or "explore"),
            subquestions=subquestions,
            scope_notes=_string_list(raw.get("scope_notes")),
            source=str(raw.get("source") or "rules"),
            strategy_id=str(raw.get("strategy_id") or f"RT-{uuid.uuid4().hex[:12]}"),
        )


def _string_list(value: Any, limit: int = 8) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        " ".join(str(item).split())[:120]
        for item in value
        if isinstance(item, (str, int, float)) and str(item).strip()
    ][:limit]


def _looks_like_paper_reference(text: str) -> bool:
    """策略中禁止出现具体论文引用（防止模型把臆造论文写进检索式）。"""
    return bool(
        re.search(r"P-[0-9a-f]{6,}", text, re.I)
        or re.search(r"arXiv\s*:\s*\d{4}\.\d{4,5}", text, re.I)
        or re.search(r"10\.\d{4,9}/\S+", text)
    )


def _extract_concepts(goal: str) -> list[str]:
    """轻量概念抽取：按标点/连接词切分，过滤停用词，不依赖模型。"""
    # 先剥离时间表达，避免「进三年的多模态对齐」整体成为检索词
    goal = _strip_time_phrase(goal)
    parts = re.split(
        r"[，,。；;：:、\n\s]+|比较一下|对比一下|研究一下|查找|检索|搜索|综述|概览|追踪|与|和|及|或者",
        goal,
    )
    concepts: list[str] = []
    for part in parts:
        token = part.strip(" 的了和与及在里对为")
        if len(token) < 2 or token.lower() in _STOPWORDS:
            continue
        if token not in concepts:
            concepts.append(token[:60])
    return concepts[:6]


#: 中文时间表达 → 年数（含常见错别字「进三年」，用户真实输入里出现过）
_YEAR_WORDS: dict[str, int] = {"三": 3, "五": 5, "十": 10, "一": 1, "两": 2}
_YEAR_RE = re.compile(r"(?:近|最近|过去|进)\s*(\d+|[三五十一两])\s*年")


def _year_hint(goal: str) -> int:
    """从目标里提取起始年份；同时供 _extract_concepts 剥离时间短语。"""
    match = _YEAR_RE.search(goal)
    if match:
        token = match.group(1)
        years = int(token) if token.isdigit() else _YEAR_WORDS.get(token, 0)
        if years:
            return max(1, datetime.now().year - years)
    return 0


def _strip_time_phrase(goal: str) -> str:
    """把「近三年」「进三年的」等时间表达从检索词里剥离。

    实测：用户写「查找进三年的多模态对齐综述」时，若不剥离，
    检索式会变成「进三年的多模态对齐」，召回完全无关的论文。
    """
    return _YEAR_RE.sub(" ", goal)


def build_strategy(
    goal: str, intent: str, *, client: Any = None
) -> tuple[ResearchStrategy, str]:
    """生成研究策略；返回 (strategy, source)。source ∈ {'rules','model'}。"""
    fallback = _rules_strategy(goal, intent)
    if client is None:
        return fallback, "rules"

    prompt = (
        "你是文献研究助手，只输出 JSON。把用户目标拆成 1-5 个可独立检索的子问题。\n"
        "每个子问题字段：question（要回答什么）、concepts（核心概念数组）、"
        "synonyms（同义词数组）、exclusions（排除条件数组）、query（可执行的检索式）、"
        "source（openalex/arxiv/crossref/semantic_scholar/local_library）、"
        "rationale（为什么用这个源）、year_from（整数，0 表示不限）。\n"
        "规则：不得写论文标题、作者、DOI、arXiv 编号或引用；不得编造事实；"
        "source 只能取上面列出的值；目标不清晰时宁可只给一个子问题。\n"
        f"用户目标：{goal}\n意图：{intent}\n"
        '输出：{"subquestions":[...]}\n'
    )
    try:
        from app.assist.jsonutil import parse_json_object

        raw = client.generate(prompt, format="json", think=False, num_predict=900, temperature=0.0)
        payload = parse_json_object(raw)
        if isinstance(payload, dict):
            payload.setdefault("goal", goal)
            payload.setdefault("intent", intent)
            payload["source"] = "model"
            parsed = ResearchStrategy.from_dict(payload)
            if parsed:
                return parsed, "model"
    except Exception:  # noqa: BLE001 - 模型失败必须回退
        pass
    return fallback, "rules"


def _rules_strategy(goal: str, intent: str) -> ResearchStrategy:
    concepts = _extract_concepts(goal)
    core = concepts[0] if concepts else goal.strip()[:80]
    second = concepts[1] if len(concepts) > 1 else ""
    year_from = _year_hint(goal)
    subquestions: list[SubQuestion] = []
    notes: list[str] = []

    if intent == "library_qa":
        subquestions.append(
            SubQuestion(
                id="SQ-1",
                question=f"在用户已有文献库中查找与「{core}」相关的论文",
                concepts=concepts,
                exclusions=["不检索外部数据源", "不修改或删除文献库数据"],
                query=goal.strip()[:400],
                source="local_library",
                rationale=SOURCE_RATIONALE["local_library"],
            )
        )
        notes.append("仅使用用户指定范围；库中没有即如实说明，不用外部结果冒充库内事实。")
    elif intent == "trace_paper":
        subquestions.extend(
            [
                SubQuestion(
                    id="SQ-1",
                    question=f"定位「{core}」对应的论文并寻找同主题相关工作",
                    concepts=concepts,
                    synonyms=concepts[1:3],
                    exclusions=["不猜测引用边"],
                    query=f"{core} related work",
                    source="openalex",
                    rationale=SOURCE_RATIONALE["openalex"],
                    year_from=year_from,
                ),
                SubQuestion(
                    id="SQ-2",
                    question="补充近期同主题论文，用于判断研究脉络",
                    concepts=concepts,
                    query=f"{core} recent advances",
                    source="arxiv",
                    rationale=SOURCE_RATIONALE["arxiv"],
                    year_from=year_from,
                ),
            ]
        )
        notes.append(
            "当前数据源未返回显式引用/被引边；只能登记『主题相关』，引用关系标记为能力边界。"
        )
    elif intent == "compare":
        subquestions.extend(
            [
                SubQuestion(
                    id="SQ-1",
                    question=f"收集「{core}」与「{second or '主流方法'}」的代表性论文",
                    concepts=concepts,
                    query=f"{core} {second}".strip(),
                    source="openalex",
                    rationale=SOURCE_RATIONALE["openalex"],
                    year_from=year_from,
                ),
                SubQuestion(
                    id="SQ-2",
                    question="补充方法/数据集/指标维度的近期证据",
                    concepts=concepts,
                    query=f"{core} dataset evaluation benchmark",
                    source="arxiv",
                    rationale=SOURCE_RATIONALE["arxiv"],
                    year_from=year_from,
                ),
            ]
        )
    elif intent in ("research_question", "organize"):
        subquestions.extend(
            [
                SubQuestion(
                    id="SQ-1",
                    question=f"收集「{core}」现有方法及其报告局限",
                    concepts=concepts,
                    exclusions=["不把模型推断写成论文原文结论"],
                    query=f"{core} limitations challenges",
                    source="openalex",
                    rationale=SOURCE_RATIONALE["openalex"],
                    year_from=year_from,
                ),
                SubQuestion(
                    id="SQ-2",
                    question="查找未解决问题与可能的交叉方向",
                    concepts=concepts,
                    synonyms=concepts[1:3],
                    query=f"{core} open problems future work",
                    source="arxiv",
                    rationale=SOURCE_RATIONALE["arxiv"],
                    year_from=year_from,
                ),
            ]
        )
    else:  # explore / find_papers
        subquestions.append(
            SubQuestion(
                id="SQ-1",
                question=f"围绕「{core}」建立代表性论文候选集",
                concepts=concepts,
                synonyms=concepts[1:3],
                exclusions=_exclusion_hints(goal),
                query=core,
                source="openalex",
                rationale=SOURCE_RATIONALE["openalex"],
                year_from=year_from,
            )
        )
        subquestions.append(
            SubQuestion(
                id="SQ-2",
                question="补充预印本与最新进展，降低单一来源偏差",
                concepts=concepts,
                query=f"{core} recent survey",
                source="arxiv",
                rationale=SOURCE_RATIONALE["arxiv"],
                year_from=year_from,
            )
        )

    notes.append("子问题互相独立；每个检索式只描述检索目标，不包含论文事实。")
    return ResearchStrategy(goal=goal, intent=intent, subquestions=subquestions, scope_notes=notes)


def _exclusion_hints(goal: str) -> list[str]:
    hints: list[str] = []
    if "综述" in goal or "survey" in goal.lower():
        hints.append("如非明确要求，排除纯综述条目以避免重复计数")
    if _year_hint(goal):
        hints.append(f"排除 {_year_hint(goal)} 年以前的论文")
    return hints[:3]


def strategy_steps(strategy: ResearchStrategy) -> list[dict[str, Any]]:
    """把策略转成计划步骤；每步保留子问题 ID 便于追溯与调整。"""
    steps: list[dict[str, Any]] = []
    for sub in strategy.subquestions[:5]:
        params: dict[str, Any] = {
            "query": sub.query,
            "limit": 8,
            "year_from": sub.year_from,
            "subquestion_id": sub.id,
        }
        if sub.source == "local_library":
            steps.append(
                {
                    "step_id": f"R-{uuid.uuid4().hex[:12]}",
                    "objective": sub.question,
                    "rationale": f"{sub.rationale}；检索式：{sub.query}",
                    "tool": "list_papers",
                    "params": {"limit": 20, "subquestion_id": sub.id},
                    "needs_confirm": False,
                    "status": "pending",
                }
            )
            steps.append(
                {
                    "step_id": f"R-{uuid.uuid4().hex[:12]}",
                    "objective": "基于库内原文回答该子问题",
                    "rationale": "只用本地向量库证据；无证据时明确说明未知",
                    "tool": "rag_paper_qa",
                    "params": {"question": sub.query, "subquestion_id": sub.id},
                    "needs_confirm": False,
                    "status": "pending",
                }
            )
            continue
        steps.append(
            {
                "step_id": f"R-{uuid.uuid4().hex[:12]}",
                "objective": sub.question,
                "rationale": f"数据源 {sub.source}：{sub.rationale}；检索式：{sub.query}",
                "tool": "search_papers_online",
                "params": params,
                "needs_confirm": False,
                "status": "pending",
            }
        )
    return steps[:8]


def broaden_query(step: dict[str, Any], outcome_metrics: dict[str, Any]) -> dict[str, Any]:
    """空结果时的改词策略：去掉年份限制、放宽排除、追加同义词。

    返回新的 params；改变**有界**，不无限扩写。调用方限制每步最多调整一次。
    """
    params = dict(step.get("params") or {})
    query = str(params.get("query") or "")
    parts = [part.strip() for part in re.split(r"\s+", query) if part.strip()]
    if len(parts) > 2:
        parts = parts[:2]
    # 去掉引号内的限定语（通常是过窄的排除条件或短语）
    parts = [part for part in parts if not (part.startswith('"') and part.endswith('"'))]
    new_query = " ".join(parts) or query
    params["query"] = new_query
    params["year_from"] = 0
    params["limit"] = min(30, int(params.get("limit") or 8) + 6)
    params["broadened"] = True
    return params


__all__ = [
    "ResearchStrategy", "SubQuestion", "SOURCE_RATIONALE", "build_strategy",
    "strategy_steps", "broaden_query",
]
