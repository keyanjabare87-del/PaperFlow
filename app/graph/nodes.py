import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.llm.client import OllamaClient
from app.graph.state import PaperState
from langgraph.types import interrupt

client = OllamaClient()

prompt_path = (
    Path(__file__).resolve().parents[2]
    / "prompts"
    / "paper_analysis.txt"
)

PROMPT_TEMPLATE = prompt_path.read_text(encoding="utf-8")

def call_llm(prompt:str)->str:
    return client.generate(prompt)


def analyze_paper_node(state: PaperState)->dict:
    """
    分析论文的节点 
    """

    prompt = PROMPT_TEMPLATE.format(
        title=state["title"],
        abstract=state["abstract"]
    )

    # 如果之前审核不通过，把反馈加入下一次分析
    if state["quality_check"]:
        prompt += f"""

上一次分析未通过质量检查，请根据以下审核意见修正：

{state['quality_check']}

请重新分析，尤其注意避免之前指出的问题。
"""

    result = call_llm(prompt)

    return {
        "analysis": result
    }

def quality_check_node(state: PaperState) -> dict:
    """检查论文分析质量，并要求模型返回明确状态。"""

    prompt = f"""
你是一名严格的学术论文审核助手。

论文标题：
{state['title']}

原始摘要：
{state['abstract']}

分析结果：
{state['analysis']}

请检查：
1. 是否存在与原文不符的信息？
2. 是否存在明显的内容编造？
3. 是否遗漏重要信息？
4. 是否存在不合理的研究结论？

最后必须严格按照以下格式输出：

STATUS: PASS 或 STATUS: NEEDS_REVISION
REASON: 审核理由
SUGGESTION: 如果需要修改，给出具体修改建议。
"""

    result = call_llm(prompt)

    return {"quality_check": result}


def classify_paper_node(state: PaperState)->dict:
   """
   识别论文领域
   """

   prompt = f"""
请根据论文信息判断其研究领域。

论文标题：
{state['title']}

论文摘要：
{state['abstract']}

论文关键词：
{state['keywords']}

请给出：
1. 一级研究领域
2. 二级研究领域
3. 关键词（最多5个）

只输出分类结果，不要输出其他内容.
"""

   result = call_llm(prompt)

   return {"research_fild": result}

def generate_report_node(state: PaperState)->dict:
    report = f"""
# {state['title']}

## 一、论文核心分析

{state['analysis']}

## 二、质量检查

{state['quality_check']}

## 三、研究领域分类

{state['research_field']}

## 四、关键词

{state['keywords']}
"""

    return {"final_report": report}

def route_after_quality_check(state: PaperState) -> str:
    """根据审核结果决定下一步执行方向。"""

    result = state["quality_check"].upper()

    if "STATUS: PASS" in result:
        return "done"

    if state["retry_count"] < state["max_retries"]:
        return "retry"

    return "done"

def prepare_retry_node(state: PaperState) -> dict:
    """准备下一轮分析，重试次数加一。"""

    retry_count = state["retry_count"] + 1

    print(f"\n[Workflow] 开始第 {retry_count} 次重新分析")

    return {
        "retry_count": retry_count,
        "analysis": "",
    }

def extract_keywords_node(state: PaperState) -> dict:
    """提取论文关键词。"""

    prompt = f"""
请从以下论文中提取5个最重要的关键词。

标题：
{state['title']}

摘要：
{state['abstract']}

要求：
- 优先使用论文领域专业术语
- 中英文关键词均可
- 使用逗号分隔
- 不要输出解释
"""

    result = call_llm(prompt)

    return {"keywords": result}

def quality_done_node(state: PaperState)->dict:
    print("[Workflow] Quality check completed.")

    return {}

def human_review_node(state: PaperState)->dict:
    decision = interrupt({
        "message": "论文分析已经完成，请审核。",
        "title": state["title"],
        "analysis": state["analysis"],
        "quality_check": state["quality_check"],
        "research_field": state["research_field"],
        "keywords": state["keywords"],
        "options": ["approve", "revise", "reject"],
    })
    return {
        "human_decision": decision["decision"],
        "human_feedback": decision.get("feedback", ""),
        "approved": decision["decision"] == "approve",
    }

def route_after_human_review(state: PaperState)->str:
    """根据人工审核决定下一步。"""

    if state["human_decision"] == "approve":
        return "approved"

    if state["human_decision"] == "revise":
        return "revise"

    return "rejected"

def revise_after_human_node(state: PaperState) -> dict:
    """根据人工反馈重新生成分析。"""

    prompt = f"""
请根据人工审核意见修改论文分析。

论文标题：
{state['title']}

论文摘要：
{state['abstract']}

原始分析：
{state['analysis']}

人工反馈：
{state['human_feedback']}

请重新生成完整、准确的论文分析。
"""

    result = client.generate(prompt)

    return {
        "analysis": result,
        "human_decision": "",
        "human_feedback": "",
        "approved": False,
    }