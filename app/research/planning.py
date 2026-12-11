"""研究意图识别与计划生成。

原则
----
1. **规则优先**：意图先用可解释规则判定，模型只作补充；规则拿不准时标记 ``uncertain``。
2. **计划必须可校验**：模型输出经严格 schema 校验；非法工具、空目标、副作用未授权
   一律拒绝并回退到确定性模板。
3. **不编造**：计划只描述"要做什么"，不含论文、引用或实验结论。
4. **副作用隔离**：下载/导入/删除/改元数据等步骤默认标 ``needs_confirm=True``。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

INTENTS = (
    "explore",        # 探索主题
    "find_papers",    # 查找论文
    "trace_paper",    # 追踪某篇论文 / 引用关系
    "compare",        # 比较研究方法
    "organize",       # 整理文献
    "research_question",  # 提出研究问题
    "library_qa",     # 对已有文献库提问
)

#: 允许出现在计划里的工具白名单（必须是现有 TOOLS 中注册过的名字）
ALLOWED_TOOLS = frozenset(
    {
        "list_papers",
        "get_paper_details",
        "search_papers_online",
        "rag_paper_qa",
        "summarize_paper",
        "classify_paper",
        "check_ccf_rank",
        "check_sci_quartile",
        "list_ccf_catalog",
        "get_task_status",
        # 副作用工具：允许出现在计划里，但必须 needs_confirm=True
        "download_selected_papers",
        "scan_local_folder",
        "import_local_folder_confirmed",
        "update_paper_metadata",
        "update_paper_tags",
        "delete_paper",
        "reindex_paper",
    }
)

#: 高耗时但不改变数据的工具：仍需用户确认，避免长任务在后台意外启动
HIGH_COST_TOOLS = frozenset({"summarize_paper"})

SIDE_EFFECT_TOOLS = frozenset(
    {
        "download_selected_papers",
        "scan_local_folder",
        "import_local_folder_confirmed",
        "update_paper_metadata",
        "update_paper_tags",
        "delete_paper",
        "reindex_paper",
    }
)


@dataclass
class IntentResult:
    intent: str
    confidence: float
    reason: str
    keywords: list[str] = field(default_factory=list)
    uncertain: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "confidence": round(self.confidence, 2),
            "reason": self.reason,
            "keywords": self.keywords,
            "uncertain": self.uncertain,
        }


_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("library_qa", ("我库里", "文献库", "已入库", "我的论文", "库中的", "已有文献")),
    ("trace_paper", ("引用了", "被引用", "参考文献", "追踪", "这篇论文的后续", "引用关系")),
    # 注意："对比学习"是机器学习术语，不能仅凭"对比"二字判为比较意图
    ("compare", ("比较一下", "对比一下", "有什么区别", "差异", "versus", " vs ", "哪个好", "做个对比")),
    ("research_question", ("研究空白", "研究问题", "下一步方向", "未来工作", "缺口", "未解决")),
    ("organize", ("整理", "归类", "打标签", "分类", "汇总成表", "生成表格")),
    ("find_papers", ("查找", "找几篇", "搜一下", "检索", "搜索", "查一下", "查查", "找找", "给我找", "find", "search")),
    ("explore", ("了解", "综述", "概览", "调研", "什么进展", "现状", "survey")),
)


def detect_intent(text: str) -> IntentResult:
    """规则化意图识别；多类命中时取权重最高者并标记不确定。"""
    normalized = (text or "").strip().lower()
    if not normalized:
        return IntentResult("explore", 0.0, "空输入，默认探索", [], uncertain=True)

    hits: list[tuple[int, str, str]] = []
    for intent, keywords in _RULES:
        matched = [word for word in keywords if word in normalized]
        if matched:
            hits.append((len(matched), intent, matched[0]))

    if not hits:
        return IntentResult(
            "explore", 0.35, "无明确意图词，按主题探索处理", [], uncertain=True
        )
    # 规则按特异性排序（library_qa 优先于 find_papers 等），同分时取靠前者
    hits.sort(key=lambda item: -item[0])
    score, intent, keyword = hits[0]
    uncertain = len(hits) > 1 and hits[1][0] >= score and hits[1][1] != intent
    return IntentResult(
        intent,
        min(0.95, 0.55 + score * 0.15),
        f"命中意图关键词「{keyword}」" + ("；存在并列命中" if uncertain else ""),
        [keyword],
        uncertain,
    )


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _step(objective: str, rationale: str, tool: str, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "step_id": _new_id("R"),
        "objective": objective,
        "rationale": rationale,
        "tool": tool,
        "params": params,
        "needs_confirm": tool in SIDE_EFFECT_TOOLS or tool in HIGH_COST_TOOLS,
        "status": "pending",
    }


def template_plan(goal: str, intent: IntentResult) -> list[dict[str, Any]]:
    """确定性的回退计划：不依赖模型，步骤少且可读。"""
    topic = goal.strip()[:160]
    if intent.intent == "library_qa":
        return [
            _step("定位相关论文", "先从已有文献库召回，避免外部检索", "list_papers", {"limit": 20}),
            _step("基于原文回答", "用 RAG 证据问答，答案必须绑定原文", "rag_paper_qa", {"question": topic}),
        ]
    if intent.intent == "trace_paper":
        return [
            _step("确认目标论文", "先定位论文，避免追踪错对象", "list_papers", {"limit": 20}),
            _step("查找引用关系", "通过在线源补充引用线索", "search_papers_online", {"query": topic, "limit": 8}),
        ]
    if intent.intent == "compare":
        return [
            _step("检索候选论文", "为比较收集足够样本", "search_papers_online", {"query": topic, "limit": 8}),
            _step("逐篇抽取结构化信息", "比较需要方法/数据集等字段", "summarize_paper", {"paper_id": ""}),
        ]
    if intent.intent in ("research_question", "organize"):
        return [
            _step("检索相关论文", "先建立证据基础", "search_papers_online", {"query": topic, "limit": 8}),
            _step("核验目录等级", "CCF/SCI 属目录事实，与模型推断分离", "check_ccf_rank", {"venue": ""}),
        ]
    # explore / find_papers 默认
    return [
        _step("拆解检索主题", "把宽泛目标转成可检索短语", "search_papers_online", {"query": topic, "limit": 8}),
        _step("核验目录等级", "给出可追溯的 CCF 等级", "check_ccf_rank", {"venue": ""}),
    ]


def validate_plan(raw: Any, goal: str) -> list[dict[str, Any]] | None:
    """校验模型生成的计划；任何字段非法即返回 None（调用方回退模板）。"""
    if not isinstance(raw, dict):
        return None
    steps = raw.get("steps")
    if not isinstance(steps, list) or not (1 <= len(steps) <= 8):
        return None

    result: list[dict[str, Any]] = []
    for item in steps:
        if not isinstance(item, dict):
            return None
        objective = " ".join(str(item.get("objective") or "").split())
        tool = str(item.get("tool") or "").strip()
        if not objective or tool not in ALLOWED_TOOLS:
            return None
        params = item.get("params")
        if not isinstance(params, dict):
            return None
        # 参数只保留 JSON 安全的标量，避免模型塞入任意结构
        clean_params = {
            str(k): v for k, v in params.items()
            if isinstance(v, (str, int, float, bool)) or v is None
        }
        result.append(
            {
                "step_id": _new_id("R"),
                "objective": objective[:300],
                "rationale": " ".join(str(item.get("rationale") or "").split())[:300],
                "tool": tool,
                "params": clean_params,
                "needs_confirm": tool in SIDE_EFFECT_TOOLS or tool in HIGH_COST_TOOLS,
                "status": "pending",
            }
        )
    return result


def generate_plan(
    goal: str,
    intent: IntentResult,
    *,
    client: Any = None,
    max_steps: int = 6,
) -> tuple[list[dict[str, Any]], str]:
    """生成计划。返回 (steps, source)；source ∈ {'model', 'template'}。"""
    if client is not None:
        prompt = (
            "你是文献研究助手，只输出 JSON，不要解释。\n"
            "把用户目标拆成最多 6 个可执行步骤。每步字段："
            "objective（具体目标）、rationale（为什么做）、tool（工具名）、params（参数对象）。\n"
            f"可用工具：{', '.join(sorted(ALLOWED_TOOLS))}\n"
            "规则：不要写论文标题/作者/引用/实验结论；不要编造事实；"
            "下载/导入/删除/改元数据等副作用操作必须放在用户确认之后；"
            "不确定时宁可少写步骤。\n"
            '输出格式：{"steps":[{"objective":"...","rationale":"...","tool":"...","params":{}}]}\n\n'
            f"用户目标：{goal}"
        )
        try:
            from app.assist.jsonutil import parse_json_object

            raw = client.generate(prompt, format="json", think=False, num_predict=900, temperature=0.0)
            steps = validate_plan(parse_json_object(raw), goal)
            if steps:
                return steps[:max_steps], "model"
        except Exception:  # noqa: BLE001 - 模型失败必须回退，不能卡住
            pass
    return template_plan(goal, intent), "template"


__all__ = [
    "INTENTS", "ALLOWED_TOOLS", "SIDE_EFFECT_TOOLS", "HIGH_COST_TOOLS", "IntentResult",
    "detect_intent", "template_plan", "validate_plan", "generate_plan",
]
