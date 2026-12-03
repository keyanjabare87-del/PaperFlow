import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
import json


from app.rag.retriever import (
    search_papers,
    assign_evidence_ids,
    build_evidence_context,
)

from app.rag.qa_prompt import RAG_SYSTEM_PROMPT

from app.rag.citation_validator import (
    validate_citations,
)


from app.llm.legacy import build_legacy_chat_model

llm = build_legacy_chat_model(temperature=0, json_mode=True)

def generate_rag_answer(
        question: str,
        top_k: int = 5,
)->dict:
    #1. 检索相关论文原文
    results = search_papers(
        query=question,
        top_k=top_k,
    )

    # 2. 无证据时，不调用模型猜答案
    if not results:

        return {
            "answerable": False,
            "claims": [],
            "sources": [],
            "insufficient_reason": (
                "论文中未找到足够相关证据，"
                "无法基于当前文献回答。"
            ),
            "validation": {
                "valid": True,
                "invalid_claims": [],
            },
        }

    # 3. 分配证据 ID
    evidence_list = assign_evidence_ids(
        results
    )

    evidence_context = build_evidence_context(
        evidence_list
    )

        # 4. 生成结构化回答
    prompt = f"""
{RAG_SYSTEM_PROMPT}

用户问题：
{question}

检索到的证据：
{evidence_context}

请严格根据这些证据回答。
"""

    response = llm.invoke(prompt)

    try:
        result = json.loads(response.content)

    except json.JSONDecodeError:

        return {
            "answerable": False,
            "claims": [],
            "sources": [],
            "insufficient_reason": (
                "模型输出格式异常，无法完成引用校验。"
            ),
            "validation": {
                "valid": False,
                "invalid_claims": [
                    {"reason": "JSON解析失败"}
                ],
            },
        }

    validated = validate_citations(
        result=result,
        evidence_list=evidence_list,
    )

    # 5. 引用不合法时，尝试修复一次
    if validated["invalid_claims"]:

        repair_prompt = f"""
你刚才生成的回答未通过引用校验。

用户问题：
{question}

检索证据：
{evidence_context}

校验失败的内容：
{json.dumps(
    validated["invalid_claims"],
    ensure_ascii=False,
)}

原始输出：
{json.dumps(
    result,
    ensure_ascii=False,
)}

请重新回答。

要求：
1. 删除无法被证据支持的 Claim。
2. 只能引用提供的 Evidence ID。
3. Quote 必须是证据原文中的连续字符串。
4. 不要尝试解释或绕过校验器。
5. 证据不足时，返回 answerable=false。
6. 输出合法 JSON，遵守原有结构。
"""

        repaired_response = llm.invoke(
            repair_prompt
        )

        try:

            repaired_result = json.loads(
                repaired_response.content
            )

            repaired_validation = validate_citations(
                result=repaired_result,
                evidence_list=evidence_list,
            )

            # 只接受通过校验的修复结果
            if not repaired_validation["invalid_claims"]:

                validated = repaired_validation

            else:

                # 第二次仍然不通过，安全降级
                validated = {
                    "answerable": False,
                    "claims": [],
                    "invalid_claims": (
                        repaired_validation[
                            "invalid_claims"
                        ]
                    ),
                    "insufficient_reason": (
                        "生成内容经过一次修复仍未通过"
                        "引用校验，已拒绝输出未验证结论。"
                    ),
                }

        except json.JSONDecodeError:

            validated = {
                "answerable": False,
                "claims": [],
                "invalid_claims": [
                    {
                        "reason": "修复输出JSON解析失败"
                    }
                ],
                "insufficient_reason": (
                    "引用修复失败，已拒绝输出未验证结论。"
                ),
            }

    # 6. 建立可展示的来源信息
    sources = []

    for evidence in evidence_list:

        sources.append({
            "evidence_id": evidence["evidence_id"],
            "source": evidence["source"],
            "page": evidence["page"],
            "chunk_index": evidence["chunk_index"],
            "score": evidence["score"],
        })

    return {
        **validated,
        "sources": sources,
        "validation": {
            "valid": (
                not validated["invalid_claims"]
                and validated["answerable"]
            ),
            "invalid_claims": validated["invalid_claims"],
        },
    }

def render_answer(result: dict) -> str:

    print("\n" + "=" * 60)
    print("RAG ANSWER")
    print("=" * 60)

    if not result["answerable"]:

        print(
            "\n论文中未找到依据："
            + result.get(
                "insufficient_reason",
                "当前检索证据不足。",
            )
        )

        return ""

    for index, claim_item in enumerate(
        result["claims"],
        start=1,
    ):

        print(f"\n{index}. {claim_item['claim']}")

        for quote_item in claim_item["quotes"]:

            evidence_id = quote_item["evidence_id"]

            source = next(
                (
                    item
                    for item in result["sources"]
                    if item["evidence_id"] == evidence_id
                ),
                None,
            )

            if not source:
                continue

            print(
                f"\n   来源：{source['source']} "
                f"| 第 {source['page']} 页"
            )

            print(
                f"   原文引用："
                f"“{quote_item['quote']}”"
            )

    print("\n" + "-" * 60)

    if result["validation"]["valid"]:
        print("引用校验：通过")
    else:
        print("引用校验：未完全通过")

    return ""