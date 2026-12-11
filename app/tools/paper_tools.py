"""Agent 工具集：全部指向**当前**文献库（paper_registry_v2 + Chroma v2）。

为什么重写（阶段 8/9 遗留缺陷）
--------------------------------
旧版本混用了两套存储：
- ``app.rag.registry`` / ``app.rag.library_manager``：旧登记表 ``paper_registry.sqlite``
  与旧向量写入方式，**生产库早已迁到 v2**，旧栈里没有数据；
- 结果就是 Agent 明明在 v2 库里存着论文，工具却回答"知识库中没有找到论文"。

现在所有工具统一走 ``PaperManagementService`` / ``LibraryService`` / v2 登记表，
并补齐了检索、批量下载、本地导入、CCF 判定、任务查询等能力，
使 Agent 能真正完成"检索 → 下载 → 摘要 → 分类 → 入库 → 问答"的多步任务。
"""

import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from langchain_core.tools import tool

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NOTES_DIR = PROJECT_ROOT / "data" / "notes"

#: 工具**真实失败**的统一前缀。``AgentService`` 用它判定 ``tool_result`` 的 ok。
#:
#: 约定：业务上的"空结果 / 未找到 / 正常拒答"**不是**失败，不加此前缀——
#: 例如"文献库中没有符合条件的论文。""论文中未找到依据。"都是工具**成功执行**的结果。
#: 只有真正没完成任务的返回才加前缀（分类失败、参数非法、查询异常、提交任务失败）。
#:
#: 此前 ``AgentService`` 用 ``content.startswith("错误")`` 判定，而本模块**没有任何**
#: 返回以"错误"开头，导致 ok 恒为 True——失败与正常拒答都显示为成功。
TOOL_ERROR_PREFIX = "错误："

#: 进程内复用的 QA 服务。
#:
#: 每次调用都 ``QAService()`` 会：① 重建 ``PaperRegistry``（触发 DDL 写锁）；
#: ② 丢失中文问题翻译缓存（每次重新翻译，+0.5~3s）；
#: ③ 丢失 60s TTL 的证据缓存。
_QA_SERVICE = None


def _qa_service():
    global _QA_SERVICE
    if _QA_SERVICE is None:
        from app.assist.qa import QAService

        _QA_SERVICE = QAService()
    return _QA_SERVICE


def _task_duration_seconds(started_at, completed_at):
    """由生命周期时间戳算耗时（秒）。

    ``api_tasks`` 表**没有** ``duration`` 列——它是 ``routers/tasks.py`` 的
    ``_task_view`` 算出的视图字段，而工具拿到的是原始行。直接读 ``duration``
    会永远得到 None，Agent 只能显示"—s"（可能因此编造耗时）。
    """
    if not started_at or not completed_at:
        return None
    from datetime import datetime

    try:
        start = datetime.fromisoformat(str(started_at))
        end = datetime.fromisoformat(str(completed_at))
    except (TypeError, ValueError):
        return None
    return round((end - start).total_seconds(), 2)

# --------------------------------------------------------------------------- #
# 文献库：读取与维护
# --------------------------------------------------------------------------- #


@tool
def list_papers(
    keyword: str = "",
    category: str = "",
    year: int = 0,
    limit: int = 20,
    detail: bool = True,
) -> str:
    """查看本地文献库里的论文。可以按标题关键词、领域分类和年份筛选。

    返回每篇的论文 ID、标题、作者、年份、分类与索引状态。

    Args:
        limit: 最多返回多少篇（默认 20，上限 200）。库里论文多时**必须**限制——
            100 篇约 600 行 ≈ 18,000 字符 ≈ 5,300 token，单次工具结果就会占满
            8192 上下文的大部分，后续推理会被静默截断。
        detail: True 返回多行详情；False 返回单行摘要（省上下文）。
    """

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    papers = service.list_papers(
        keyword=keyword,
        category=category,
        year=year if year > 0 else None,
    )

    if not papers:
        return "文献库中没有符合条件的论文。"

    total = len(papers)
    capped = max(1, min(int(limit or 20), 200))
    papers = papers[:capped]

    if detail:
        body = "\n---\n".join(
            f"论文ID: {paper['paper_id']}\n"
            f"标题: {paper['title']}\n"
            f"作者: {paper.get('authors') or '—'}\n"
            f"年份: {paper.get('year') or '—'}\n"
            f"领域: {paper.get('category') or '—'}\n"
            f"索引状态: {paper.get('index_status') or '—'}\n"
            for paper in papers
        )
    else:
        body = "\n".join(
            f"{paper['paper_id']} | {paper.get('year') or '—'} | {paper['title'][:90]}"
            for paper in papers
        )

    if total > capped:
        body += (
            f"\n\n（共 {total} 篇，已显示前 {capped} 篇；"
            "用 keyword/category/year 缩小范围，或调大 limit）"
        )
    return body


@tool
def get_paper_details(paper_id: str) -> str:
    """根据论文 ID 查询完整元数据（作者、年份、分类、页数、索引状态、向量分块数）。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    result = service.get_paper_details(paper_id)
    if not result.get("success"):
        return str(result.get("error") or "未找到该论文。")
    return str(result.get("paper"))


@tool
def update_paper_metadata(
    paper_id: str,
    title: str = "",
    authors: str = "",
    year: int = 0,
    category: str = "",
    keywords: str = "",
    abstract: str = "",
) -> str:
    """修改本地文献库中某篇论文的元数据（只改传入的字段）。"""

    from app.services.paper_management_service import PaperManagementService

    updates: dict[str, object] = {}
    if title:
        updates["title"] = title
    if authors:
        updates["authors"] = authors
    if year > 0:
        updates["year"] = year
    if category:
        updates["category"] = category
    if keywords:
        updates["keywords"] = keywords
    if abstract:
        updates["abstract"] = abstract

    if not updates:
        return "没有需要更新的字段。"

    service = PaperManagementService()
    result = service.update_paper_metadata(paper_id, updates)
    return str(result.get("message") or result.get("error") or "更新完成。")


@tool
def delete_paper(paper_id: str, confirm: bool = False) -> str:
    """从文献库删除一篇论文（会一并删除它的向量分块）。

    这是不可逆操作：必须显式传入 confirm=true 才会执行；
    未确认时只返回论文标题与影响范围，请先向用户确认。
    """

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    if not confirm:
        details = service.get_paper_details(paper_id)
        if not details.get("success"):
            return str(details.get("error") or "未找到该论文。")
        paper = details.get("paper") or {}
        return (
            f"删除「{paper.get('title')}」会同时移除它的向量分块，且不可撤销。"
            "如确认删除，请再次调用并传入 confirm=true。"
        )
    result = service.delete_paper(paper_id)
    return str(result.get("message") or result.get("error") or "删除完成。")


@tool
def reindex_paper(paper_id: str) -> str:
    """重建某篇论文的向量索引（切换 embedding 模型或索引损坏时使用）。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    result = service.reindex_paper(paper_id)
    return str(result.get("message") or result.get("error") or "重建索引完成。")


@tool
def update_paper_tags(paper_id: str, tags: str, category: str = "") -> str:
    """更新论文的分类与标签（tags 用逗号分隔）。"""

    from app.services.paper_management_service import PaperManagementService

    service = PaperManagementService()
    tag_list = [item.strip() for item in tags.split(",") if item.strip()]
    updates: dict[str, object] = {}
    if tag_list:
        updates["keywords"] = ", ".join(tag_list)
    if category:
        updates["category"] = category
    if not updates:
        return "没有需要更新的字段。"
    result = service.update_paper_metadata(paper_id, updates)
    return str(result.get("message") or result.get("error") or "更新完成。")


# --------------------------------------------------------------------------- #
# RAG 问答与总结
# --------------------------------------------------------------------------- #


@tool
def rag_paper_qa(question: str) -> str:
    """
    基于已经导入到 PaperFlow 向量库的论文原文回答问题。
    适用于论文方法、实验、公式、数据集、结论等问题。
    回答必须依据检索到的证据，提供论文名称、页码和原文引用。
    """

    answer = _qa_service().ask(question, k=6)

    if not answer.answerable:
        reason = answer.reason or "检索证据不足。"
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
        citation.verified for statement in answer.facts for citation in statement.citations
    )
    output.append(f"引用校验：{'通过' if verified else '未完全通过'}")
    return "\n".join(output)


@tool
def summarize_paper(paper_id: str, force: bool = False) -> str:
    """生成/刷新某篇论文的结构化摘要（研究问题、方法、数据集、结果、贡献、局限等）。

    使用本地模型，需要约 1 分钟。已有分析结果时默认直接复用（``force=true`` 才重跑）。
    返回结构化摘要要点与证据核验统计。
    """

    import json

    from app.library.library_service import LibraryService

    service = LibraryService()
    record = service.analysis_store.get(paper_id)
    has_analysis = bool(record and record.get("analysis_json"))

    if not has_analysis or force:
        outcome = service.analysis_service.analyze(paper_id)
        if not getattr(outcome, "ok", False):
            return (
                f"结构化分析失败：{getattr(outcome, 'error_message', '') or '未知原因'}"
            )
        record = service.analysis_store.get(paper_id) or {}

    structured: dict = {}
    if record.get("analysis_json"):
        try:
            structured = json.loads(record["analysis_json"]) or {}
        except (TypeError, ValueError):
            structured = {}
    if not structured:
        return "该论文没有结构化分析结果（可能是旧版本格式或分析失败），请先执行重新解析。"

    lines = ["结构化摘要："]
    for key, value in structured.items():
        if key in ("paper_id", "title", "filled_fields"):
            continue
        if isinstance(value, dict):
            summary = value.get("summary") or ""
            items = value.get("items") or []
            pages = value.get("pages") or []
            lines.append(f"- {key}: {summary}")
            for item in items[:4]:
                lines.append(f"    · {item}")
            if pages:
                lines.append(f"    页码：{pages[:8]}")
        elif isinstance(value, list) and value:
            lines.append(f"- {key}: {'；'.join(str(item) for item in value[:4])}")
        elif value:
            lines.append(f"- {key}: {value}")
    lines.append(
        f"（证据核验：通过 {record.get('evidence_passed')}/{record.get('evidence_total')}，"
        f"填充字段 {record.get('filled_fields')}）"
    )
    return "\n".join(lines)


@tool
def classify_paper(paper_id: str) -> str:
    """对某篇论文做自动分类（研究领域 + 标签）。"""

    from app.library.library_service import LibraryService

    service = LibraryService()
    outcome = service.classification_service.classify(paper_id, force=True)
    if not getattr(outcome, "ok", False):
        return f"{TOOL_ERROR_PREFIX}分类失败：{getattr(outcome, 'error', '未知原因')}"
    record = outcome.to_dict()
    return (
        f"分类完成：{record.get('l1') or '—'} / {record.get('l2') or '—'}，"
        f"标签：{', '.join((record.get('additional_tags') or [])[:8])}"
    )


# --------------------------------------------------------------------------- #
# 在线检索 / 批量下载 / 本地导入 / CCF 判定
# --------------------------------------------------------------------------- #


@tool
def search_papers_online(
    query: str,
    year_from: int = 0,
    year_to: int = 0,
    limit: int = 8,
    ccf_only: bool = False,
) -> str:
    """在线检索论文（arXiv / OpenAlex / Crossref / Semantic Scholar）。

    参数：
    - query: 检索主题（自然语言）
    - year_from / year_to: 年份区间（0 表示不限）
    - limit: 返回条数（1–50）
    - ccf_only: 只保留经 CCF 目录确认的 A 类论文（严格模式，未知等级一律排除）

    返回候选列表（含候选 ID，可直接交给 download_selected_papers 下载）。
    """

    api = _api_service()
    data = api.search(
        query,
        year_start=year_from or None,
        year_end=year_to or None,
        limit=max(1, min(int(limit or 8), 50)),
        ccf_only=bool(ccf_only),
    )
    lines = [f"检索到 {data['total']} 篇候选（search_id={data['search_id']}）："]
    for item in data.get("results", [])[:20]:
        verdict = item.get("ccf") or {}
        ccf_text = f"[{verdict.get('status')}]" if verdict.get("status") else "[等级未知]"
        lines.append(
            f"- {item['paper_id']} {ccf_text} {item.get('year') or '—'} "
            f"{item.get('title', '')[:80]}"
        )
    stats = data.get("ccf") or {}
    if stats.get("enabled"):
        lines.append(
            f"CCF 过滤：{stats.get('passed')} 篇通过，{stats.get('excluded_total')} 篇被排除 "
            f"{stats.get('excluded')}"
        )
        lines.append(
            "（等级来自 CCF 官方目录条目匹配；NOT_LISTED 表示该来源没有提供期刊/会议信息，"
            "常见于 arXiv 预印本；如需更多 A 类候选可放开 sources 或关闭严格模式）"
        )
        if not data.get("total"):
            lines.append(
                "注意：本次没有候选通过 CCF-A 校验，请如实告知用户原因，"
                "不要臆测目录内容或论文等级。"
            )
    return "\n".join(lines)


@tool
def download_selected_papers(candidate_ids: str) -> str:
    """批量下载之前检索到的候选论文（只下载开放获取 PDF）。

    candidate_ids 用逗号分隔（形如 C-xxxx）。下载在后台任务中进行，
    返回任务 ID，可用 get_task_status 查询进度。
    """

    ids = [item.strip() for item in (candidate_ids or "").split(",") if item.strip()]
    if not ids:
        return f"{TOOL_ERROR_PREFIX}没有提供候选 ID。"
    api = _api_service()
    task = api.submit_download(ids[:20], None)
    return (
        f"已提交下载任务 {task['task_id']}（共 {len(ids[:20])} 篇）。"
        "用 get_task_status 查询进度。"
    )


@tool
def scan_local_folder(folder: str) -> str:
    """扫描本地文件夹里的 PDF，给出导入预览（只读，不写入任何数据）。

    返回找到/有效/重复/损坏/需要 OCR 的数量。
    """

    from app.library.folder_import import library_hashes, scan_folder
    from app.library.library_service import LibraryService

    registry = LibraryService().registry
    result = scan_folder(folder, known_hashes=library_hashes(registry))
    if not result.get("success"):
        return str(result.get("error") or "扫描失败。")
    summary = result["summary"]
    lines = [
        f"目录：{summary['root']}",
        f"找到 {summary['found']} 个 PDF：有效 {summary['valid']}，"
        f"库中已有 {summary['already_in_library']}，文件夹内重复 {summary['duplicate_in_folder']}，"
        f"损坏 {summary['corrupted']}，需要 OCR {summary['needs_ocr']}",
    ]
    for item in result.get("items", [])[:20]:
        if item["status"] == "ok":
            lines.append(
                f"- {item['filename'][:70]}（{item.get('pages') or '?'} 页，"
                f"{item.get('year') or '年份未知'}，{item.get('ccf_status') or '等级未知'}）"
            )
    lines.append("如需真正导入，请让用户确认后调用 import_local_folder_confirmed。")
    return "\n".join(lines)


@tool
def import_local_folder_confirmed(folder: str, analyze: bool = True) -> str:
    """把本地文件夹里的 PDF 导入文献库（解析 → 入库 → 摘要 → 分类 → 建索引）。

    只读取原始文件并复制副本入库，**不会移动或删除用户目录里的文件**。
    需要用户确认后再调用。

    导入是**异步任务**：立即返回任务 ID，用 ``get_task_status`` 查询进度。
    （此前在 HTTP 线程内同步执行：单篇 54~89s，10 篇约 10~15 分钟阻塞请求，
    且不受 TaskManager 管控——无进度、无法取消、页面刷新即丢失。）
    """

    api = _api_service()
    try:
        task = api.submit_import(folder, analyze=analyze, classify=analyze)
    except Exception as exc:  # noqa: BLE001
        return f"{TOOL_ERROR_PREFIX}提交导入任务失败：{type(exc).__name__}: {exc}"
    return (
        f"已提交导入任务 {task['task_id']}（文件夹：{folder}）。"
        "导入在后台执行，用 get_task_status 查询进度。"
    )


@tool
def check_ccf_rank(venue: str, year: int = 0) -> str:
    """查询某个期刊/会议的 CCF 等级（基于官方目录版本匹配，不做主观判断）。

    参数：venue 为期刊或会议名/缩写；year 为发表年份（决定用哪一版目录）。
    返回等级、目录版本、命中条目与匹配说明。
    """

    from app.discovery.ccf import evaluate_paper

    verdict = evaluate_paper({"title": "", "year": year or None, "publication": venue})
    entry = verdict.get("matched_entry") or {}
    return (
        f"CCF 状态：{verdict.get('status')}"
        f"（等级 {verdict.get('rank') or '—'}，目录 {verdict.get('catalog_version') or '—'}）\n"
        f"命中条目：{entry.get('abbr') or '—'} / {entry.get('full_name') or '—'}\n"
        f"匹配方式：{verdict.get('match_mode') or '—'}；说明：{verdict.get('match_note') or '—'}"
    )


@tool
def check_sci_quartile(venue: str = "", issn: str = "", year: int = 0) -> str:
    """查询期刊的 SCI 分区：JCR Q1~Q4 与中科院大类/小类 1~4 区（基于本地目录）。

    两套体系口径不同，分别返回；会议论文不适用期刊分区，会明确返回 NOT_LISTED。
    issn 命中优先于期刊名。year 可传发表年份，晚于目录年份时不会套用旧目录。
    """

    from app.discovery.sci import evaluate_paper

    verdict = evaluate_paper(
        {"title": "", "year": year or None, "publication": venue, "issn": issn}
    )
    jcr = verdict.get("jcr") or {}
    cas = verdict.get("cas") or {}
    categories = [
        f"{item['name']}={item['quartile']}"
        for item in (
            ((jcr.get("evidence") or {}).get("entry") or {}).get("jcr_categories") or []
        )
    ]
    return (
        f"目录：{verdict.get('catalog_version') or '—'}（年份依据：{verdict.get('year_basis') or '—'}）\n"
        f"JCR：{jcr.get('status') or '—'}"
        f"（最优 {jcr.get('quartile') or '—'}；期刊 {jcr.get('journal') or '—'}；"
        f"类别 {', '.join(categories) or '—'}）\n"
        f"中科院：{cas.get('status') or '—'}"
        f"（大类 {cas.get('major') or '—'}；Top：{'是' if cas.get('top') else '否'}；"
        f"期刊 {cas.get('journal') or '—'}）\n"
        f"匹配：JCR {jcr.get('match_mode') or '—'} / 中科院 {cas.get('match_mode') or '—'}；"
        f"说明：{jcr.get('match_note') or '—'}；{cas.get('match_note') or '—'}"
    )


#: 中文领域词 → CCF 目录里的英文关键词（目录原文是英文）
CCF_KEYWORD_SYNONYMS = {
    "计算机视觉": ["computer vision", "pattern recognition", "image"],
    "视觉": ["computer vision", "image", "visual"],
    "图像": ["image", "graphics"],
    "机器学习": ["machine learning"],
    "深度学习": ["neural", "learning"],
    "自然语言": ["natural language", "computational linguistics"],
    "语言": ["language", "linguistics", "speech"],
    "多模态": ["multimedia", "multimodal", "vision"],
    "语音": ["speech", "audio"],
    "强化学习": ["reinforcement learning"],
    "图神经网络": ["graph neural"],
    "数据挖掘": ["data mining"],
    "信息检索": ["information retrieval"],
    "数据库": ["database", "data engineering"],
    "软件工程": ["software engineering"],
    "计算机网络": ["networking", "network"],
    "信息安全": ["security", "cryptograph"],
    "图形学": ["graphics", "computer graphics"],
    "人机交互": ["human-computer", "ubiquitous", "collaborative"],
    "体系结构": ["architecture", "parallel", "storage"],
    "人工智能": ["artificial intelligence", "人工智能"],
    "理论": ["theory", "computational complexity"],
}


@tool
def list_ccf_catalog(keyword: str = "", limit: int = 30) -> str:
    """查询 CCF 官方目录里与关键词相关的**条目与等级**（目录事实，不是你的记忆）。

    参数：keyword 可为空（列出版本概览）、领域名（如"人工智能"）、会议/期刊关键词
    （如"计算机视觉"、"CVPR"）。返回目录版本、适用年份、条目数与匹配条目及其等级。

    重要：回答用户关于"某领域有哪些 CCF-A 会议/期刊"时**必须**调用本工具，
    不要凭印象罗列——目录内容经常变化，臆测会给出错误等级。
    """

    from app.discovery.ccf import get_registry

    registry = get_registry()
    current = registry.current
    lines: list[str] = []
    for catalog in registry.catalogs:
        span = f"{catalog.applicable_from}–{catalog.applicable_to or '至今'}"
        lines.append(
            f"目录版本 {catalog.version}（适用 {span}，条目 {len(catalog.entries)}，"
            f"来源 {catalog.source_page}）"
        )

    key = (keyword or "").strip().lower()
    if not key:
        return "\n".join(lines)

    # 中文领域词 → 目录里的英文关键词（目录本身是英文的）
    terms = {key}
    for cn, en in CCF_KEYWORD_SYNONYMS.items():
        if cn in key:
            terms.update(en)

    hits: list[str] = []
    if current is not None:
        for entry in current.entries:
            haystack = " ".join(
                [entry.abbr, entry.full_name, entry.category, *entry.aliases]
            ).lower()
            if any(term in haystack for term in terms):
                hits.append(
                    f"- [{entry.rank}] {entry.abbr}（{entry.type}，{entry.category}）：{entry.full_name}"
                )
    if not hits:
        lines.append(f"在现行目录（{current.version if current else '—'}）中未找到与“{keyword}”相关的条目。")
        return "\n".join(lines)
    lines.append(f"与“{keyword}”相关的条目（现行目录 {current.version}）：")
    lines.extend(hits[:limit])
    if len(hits) > limit:
        lines.append(f"（共 {len(hits)} 条，仅显示前 {limit} 条）")
    return "\n".join(lines)


@tool
def get_task_status(task_id: str) -> str:
    """查询后台任务（下载 / 导入 / 分析等）的状态与进度。"""

    api = _api_service()
    try:
        task = api.get_task(task_id)
    except Exception as exc:  # noqa: BLE001
        return f"{TOOL_ERROR_PREFIX}查询任务失败：{type(exc).__name__}: {exc}"
    progress = task.get("progress") or []
    tail = progress[-5:]
    seconds = _task_duration_seconds(task.get("started_at"), task.get("completed_at"))
    duration = f"{seconds}s" if seconds is not None else "—"
    return (
        f"任务 {task['task_id']}（{task.get('kind')}）状态：{task.get('status')}"
        f"\n阶段：{task.get('stage') or '—'}；耗时：{duration}"
        "\n最近进度：\n" + "\n".join(f"  {line}" for line in tail)
    )


# --------------------------------------------------------------------------- #
# 工具注册
# --------------------------------------------------------------------------- #

#: 无 FastAPI 上下文（CLI / 单元测试）时的兜底单例。
#:
#: 正常情况下 Agent 工具**必须**复用 ``app.api.dependencies`` 的进程级单例：
#: 自建第二个 ``PaperFlowApi`` 会执行 ``initialize() -> recover_interrupted()``，
#: 把另一个实例正在运行的任务 UPDATE 成 failed（前端显示失败、后台仍在跑），
#: 且两套 TaskManager 的 ``_cancel_events`` 不共享，Agent 创建的任务无法取消。
_API_SERVICE = None


def _api_service():
    global _API_SERVICE

    from app.api.dependencies import get_state

    try:
        return get_state()
    except RuntimeError:
        # lifespan 未执行（CLI / 单元测试）：此时进程内没有别的实例，
        # 自建并 recover_interrupted 才是正确行为。
        pass

    if _API_SERVICE is None:
        from app.api.config import ApiSettings
        from app.api.services.api_service import PaperFlowApi

        service = PaperFlowApi(ApiSettings.from_env())
        service.initialize()
        _API_SERVICE = service
    return _API_SERVICE


TOOLS = [
    # 文献库
    list_papers,
    get_paper_details,
    update_paper_metadata,
    update_paper_tags,
    delete_paper,
    reindex_paper,
    # 问答与总结
    rag_paper_qa,
    summarize_paper,
    classify_paper,
    # 检索 / 下载 / 导入 / CCF
    search_papers_online,
    download_selected_papers,
    scan_local_folder,
    import_local_folder_confirmed,
    check_ccf_rank,
    check_sci_quartile,
    list_ccf_catalog,
    get_task_status,
]


__all__ = ["TOOLS", "NOTES_DIR", "TOOL_ERROR_PREFIX"]
