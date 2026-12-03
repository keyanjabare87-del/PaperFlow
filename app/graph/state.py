from typing import TypedDict

class PaperState(TypedDict): #说明这个State是一个字典
    title: str
    abstract: str

    analysis: str
    quality_check: str
    research_field: str
    keywords: str
    final_report: str

    retry_count: int
    max_retries: int

    # 人工审核
    human_decision: str
    human_feedback: str
    approved: bool
