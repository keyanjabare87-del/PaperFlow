import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
import re
from langchain_core.tools import tool

# 命名冲突说明（阶段 8 修复）：
# 本文件下方有两个 @tool 也叫 list_papers / update_paper_metadata，会把这里导入的
# 同名函数覆盖掉，导致 list_knowledge_papers、update_paper_tags 调用时把「工具对象」
# 当函数用而抛 TypeError。改为显式别名，两套 API 各自独立。
from app.rag.registry import (
    list_papers as registry_list_papers,
    get_paper as registry_get_paper,
    update_paper_metadata as registry_update_paper_metadata,
)

# 注意：``app.rag.library_manager`` / ``app.rag.qa_chain`` 在导入时就会构造
# Chroma 客户端与嵌入模型。放在模块级会让「仅仅 import 本模块」也去打开生产向量库
# （阶段 0 审计记录过这个副作用），因此统一改成函数内导入。

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NOTES_DIR = PROJECT_ROOT / "data" / "notes"

@tool
def rag_paper_qa(question: str) -> str:
    """
    基于已经导入到PaperFlow向量数据库的论文原文回答问题。
    适用于论文方法、实验、公式、数据集、结论等问题。
    回答必须依据检索到的证据，提供论文名称、页码和原文引用。
    """

    # 阶段 8 修复：这里原先调用 app.rag.qa_chain（旧栈，读 paper_registry.sqlite
    # 与旧向量写入方式）。生产库早已迁到 paper_registry_v2.sqlite + 阶段 3 的分析
    # 结果，旧栈登记表是空的，导致"库里有论文、工具却说没找到依据"。
    # 统一走 app.assist.qa（新栈：v2 库 + 带 paper_id 的向量 + 逐条引用校验）。
    from app.assist.qa import QAService

    answer = QAService().ask(question, k=6)

    if not answer.answerable:
        reason = answer.reason or "检索证据不足。"
        # 拒答原因本身已以"论文中未找到依据"开头，避免重复一行
        if reason.startswith("论文中未找到依据"):
            return reason
        return "论文中未找到依据。\n" + reason

    output: list[str] = []

    for statement in answer.facts:
        output.append(f"结论：{statement.text}")
        for citation in statement.citations:
            output.append(f"引用：{citation.title}，第 {citation.page} 页")
            output.append(f"原文：{citation.quote}")
        output.append("")

    if answer.inferences:
        output.append("（以下为推断，不作为原文结论）")
        for statement in answer.inferences:
            output.append(f"推断：{statement.text}")
        output.append("")

    verified = all(
        citation.verified
        for statement in answer.facts
        for citation in statement.citations
    )
    output.append(f"引用校验：{'通过' if verified else '未完全通过'}")

    return "\n".join(output)

@tool
def list_saved_papers() -> str:
    """列出本地已经保存的论文笔记。"""
    NOTES_DIR.mkdir(parents=True, exist_ok=True)

    files = list(NOTES_DIR.glob("*.md"))

    if not files:
        return "本地暂时没有保存的论文笔记。"

    return "\n".join(
        f"- {file.stem}"
        for file in files
    )


@tool
def search_local_papers(query: str) -> str:
    """根据关键词搜索本地论文笔记的标题和内容。"""

    NOTES_DIR.mkdir(parents=True, exist_ok=True)

    query = query.strip().lower()

    if not query:
        return "搜索关键词不能为空。"

    results = []

    for file in NOTES_DIR.glob("*.md"):
        content = file.read_text(encoding="utf-8")

        searchable_text = (
            file.stem + "\n" + content
        ).lower()

        if query in searchable_text:
            results.append(
                f"论文标题：{file.stem}\n"
                f"内容：{content[:2000]}"
            )

    if not results:
        return f"没有找到包含关键词「{query}」的论文笔记。"

    return "\n\n---\n\n".join(results[:5])


@tool
def save_paper_note(title: str, content: str) -> str:
    """将论文分析或阅读笔记保存为本地Markdown文件。"""

    NOTES_DIR.mkdir(parents=True, exist_ok=True)

    safe_name = re.sub(
        r"[^\w\u4e00-\u9fff-]",
        "_",
        title.strip(),
    )

    safe_name = safe_name[:100]

    if not safe_name:
        return "保存失败：论文标题无效。"

    file_path = NOTES_DIR / f"{safe_name}.md"

    file_path.write_text(
        f"# {title}\n\n{content}",
        encoding="utf-8",
    )

    return f"保存成功：{file_path.name}"

@tool
def import_paper_pdf(pdf_path: str, category: str = "") -> str:
    """
    Import a PDF paper into the PaperFlow knowledge base.

    Args:
        pdf_path: Absolute path to the PDF file.
        category: Research category, such as NLP, multimodal learning,
                 machine learning, optimization.
    """

    from app.rag.library_manager import add_pdf

    result = add_pdf(
        pdf_path=pdf_path,
        category=category,
    )

    return str(result)


@tool
def list_knowledge_papers(keyword: str = "", category: str = "") -> str:
    """
    List papers stored in the PaperFlow knowledge base.

    Args:
        keyword: Search title or author keywords.
        category: Filter papers by category.
    """

    papers = registry_list_papers(
        keyword=keyword,
        category=category,
    )

    if not papers:
        return "知识库中没有找到符合条件的论文。"

    output = []

    for paper in papers:
        output.append(
            f"""
Paper ID: {paper['paper_id']}
Title: {paper['title']}
Authors: {paper['authors']}
Year: {paper['year']}
Category: {paper['category']}
Tags: {paper['tags']}
Path: {paper['source_path']}
""".strip()
        )

    return "\n\n".join(output)


@tool
def delete_knowledge_paper(paper_id: str) -> str:
    """
    Delete a paper and its vector data from the knowledge base.

    Args:
        paper_id: Unique PaperFlow paper ID.
    """

    from app.rag.library_manager import remove_paper

    return str(remove_paper(paper_id))


@tool
def reindex_knowledge_paper(
    paper_id: str,
    new_pdf_path: str = "",
) -> str:
    """
    Reindex an existing paper after its PDF is changed.

    Args:
        paper_id: Paper ID in the knowledge base.
        new_pdf_path: Optional replacement PDF path.
    """

    from app.rag.library_manager import update_pdf

    result = update_pdf(
        paper_id=paper_id,
        new_pdf_path=new_pdf_path or None,
    )

    return str(result)


@tool
def update_paper_tags(
    paper_id: str,
    category: str = "",
    tags: str = "",
    keywords: str = "",
) -> str:
    """
    Update a paper's category, tags and keywords.

    Args:
        paper_id: Paper ID.
        category: New category.
        tags: Tags separated by commas.
        keywords: Keywords separated by commas.
    """

    success = registry_update_paper_metadata(
        paper_id=paper_id,
        category=category or None,
        tags=[x.strip() for x in tags.split(",") if x.strip()]
        if tags else None,
        keywords=[x.strip() for x in keywords.split(",") if x.strip()]
        if keywords else None,
    )

    if success:
        return "论文分类和标签更新成功。"

    return "论文不存在，更新失败。"
@tool
def list_papers(
    keyword: str = "",
    category: str = "",
    year: int = 0,
) -> str:
    """查看论文库。可以按照标题关键词、领域分类和年份筛选。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()

    papers = service.list_papers(
        keyword=keyword,
        category=category,
        year=year if year > 0 else None,
    )

    if not papers:
        return "论文库中没有符合条件的论文。"

    lines = []

    for paper in papers:
        lines.append(
            f"论文ID: {paper['paper_id']}\n"
            f"标题: {paper['title']}\n"
            f"作者: {paper['authors']}\n"
            f"年份: {paper['year']}\n"
            f"领域: {paper['category']}\n"
            f"索引状态: {paper['index_status']}\n"
        )

    return "\n---\n".join(lines)


@tool
def get_paper_details(paper_id: str) -> str:
    """根据论文 ID 查询完整元数据和 PDF 路径。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    result = service.get_paper_details(paper_id)

    if not result["success"]:
        return result["error"]

    return str(result["paper"])


@tool
def search_papers_by_metadata(
    keyword: str = "",
    category: str = "",
    year: int = 0,
) -> str:
    """按照论文标题、摘要、关键词、领域和年份搜索论文元数据。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()

    papers = service.list_papers(
        keyword=keyword,
        category=category,
        year=year if year > 0 else None,
    )

    if not papers:
        return "没有找到符合条件的论文。"

    return "\n".join(
        f"{p['paper_id']} | {p['title']} | "
        f"{p['year']} | {p['category']}"
        for p in papers
    )


@tool
def update_paper_metadata(
    paper_id: str,
    title: str = "",
    authors: str = "",
    year: int = 0,
    abstract: str = "",
    keywords: str = "",
    category: str = "",
) -> str:
    """修改论文元数据。只传入需要修改的字段。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()

    fields = {}

    for key, value in {
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "keywords": keywords,
        "category": category,
    }.items():
        if value:
            fields[key] = value

    if year > 0:
        fields["year"] = year

    if not fields:
        return "没有提供需要更新的字段。"

    result = service.update_paper_metadata(
        paper_id,
        **fields,
    )

    return str(result)


@tool
def delete_paper(
    paper_id: str,
    confirm: bool = False,
) -> str:
    """删除论文及其 Chroma 向量。删除不可直接撤销，必须先获得用户明确确认。"""

    if not confirm:
        return (
            f"待删除论文：{paper_id}。"
            "这是不可直接撤销的操作，请先向用户确认。"
            "用户明确确认后，再调用此工具并设置 confirm=True。"
        )

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    result = service.delete_paper(paper_id)

    return str(result)


@tool
def reindex_paper(paper_id: str) -> str:
    """根据论文原始 PDF 重新建立该论文的 Chroma 向量索引。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    result = service.reindex_paper(paper_id)

    return str(result)

TOOLS = [
    # 原来的工具保持不变
    list_saved_papers,
    search_local_papers,
    save_paper_note,
    rag_paper_qa,

    # 新增知识库管理工具
    import_paper_pdf,
    list_knowledge_papers,
    delete_knowledge_paper,
    reindex_knowledge_paper,
    update_paper_tags,
]

TOOLS.extend([
    list_papers,
    get_paper_details,
    search_papers_by_metadata,
    update_paper_metadata,
    delete_paper,
    reindex_paper,
])