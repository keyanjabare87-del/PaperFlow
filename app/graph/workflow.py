import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from langgraph.graph import StateGraph, START, END

from app.graph.state import PaperState
from app.graph.nodes import (
    analyze_paper_node,
    quality_check_node,
    prepare_retry_node,
    classify_paper_node,
    extract_keywords_node,
    quality_done_node,
    generate_report_node,
    route_after_quality_check,
    human_review_node,
    route_after_human_review,
    revise_after_human_node,
)

def build_paper_graph(checkpointer=None):
    builder = StateGraph(PaperState)

    # 注册节点
    builder.add_node("analyze", analyze_paper_node)
    builder.add_node("quality_check", quality_check_node)
    builder.add_node("prepare_retry", prepare_retry_node)

    builder.add_node("classify", classify_paper_node)
    builder.add_node("extract_keywords", extract_keywords_node)

    builder.add_node("quality_done", quality_done_node)
    builder.add_node("generate_report", generate_report_node)

    builder.add_node("human_review", human_review_node)
    builder.add_node("revise_after_human", revise_after_human_node)

    # 分析分支
    builder.add_edge(START, "analyze")
    builder.add_edge("analyze", "quality_check")

    builder.add_conditional_edges(
        "quality_check",
        route_after_quality_check,
        {
            "retry": "prepare_retry",
            "done": "quality_done",
        },
    )

    builder.add_edge("prepare_retry", "analyze")

    # 分类和关键词并行
    builder.add_edge(START, "classify")
    builder.add_edge(START, "extract_keywords")

    # 汇合
    builder.add_edge(
        ["quality_done", "classify", "extract_keywords"],
        "generate_report",
    )

    # 报告生成后进入人工审核
    builder.add_edge("generate_report", "human_review")

    builder.add_conditional_edges(
        "human_review",
        route_after_human_review,
        {
            "approved": END,
            "revise": "revise_after_human",
            "rejected": END,
        },
    )

    # 修改后重新生成报告，再次审核
    builder.add_edge("revise_after_human", "generate_report")

    # 5. 编译成可执行 Graph
    try:
        graph = builder.compile(checkpointer=checkpointer)
        print("✅ Graph compiled successfully. State schema is consistent.")
    except Exception as e:
        raise RuntimeError(f"❌ Graph compilation failed: {e}") from e
    
    return graph

    


    