import logging
import os
import sys
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Sequence

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from langchain_core.messages import SystemMessage

from app.llm.client import CHARS_PER_TOKEN, CONTEXT_GUARD_RATIO, DEFAULT_CONTEXT_TOKENS

from app.tools.paper_tools import TOOLS

from app.memory.manager import (
    retrieve_memories,
    format_memories,
    extract_and_update_memories,
)

# 旧链路兼容：模型名统一来自本地路由配置（不使用云端配置）
from app.llm.legacy import build_legacy_chat_model

logger = logging.getLogger(__name__)

#: 单次生成上限：4B 模型在长任务指令下可能长时间停不下来（实测有一轮生成 19 分钟）。
#: 注意 qwen3 默认开启 think 模式，思考 token 也算在内，所以不能设得太小
#: （实测 1200 会让部分回答被思考耗尽而变空）。
AGENT_MAX_TOKENS = 3072

llm = build_legacy_chat_model(temperature=0, num_predict=AGENT_MAX_TOKENS)

# 让模型具备工具调用能力
llm_with_tools = llm.bind_tools(TOOLS)


class AgentModelUnsupportedError(RuntimeError):
    """显式指定的模型配置不能用于 Agent 链路。

    Agent 基于 ``ChatOllama``（只支持 Ollama 协议）。此前遇到云端模型会
    **静默回退**到本地 qwen3:4b——UI 显示云端模型、实际跑本地模型，
    隐私预期相反。现在改为明确报错。
    """


#: 请求级模型选择（HTTP 入口用）。None 表示使用默认模型。
#: **必须用 ContextVar**：全局变量在并发会话下会互相串模型
#: （请求 A 的 agent_node 可能读到请求 B 的 config_id）。
#: 注意 ContextVar 不跨线程传播——AgentService 用 copy_context() 把上下文
#: 复制到 worker 线程（见 agent_service.chat）。
REQUESTED_MODEL_CONFIG_ID: ContextVar[str | None] = ContextVar(
    "paperflow_requested_model_config_id", default=None
)


def set_requested_model(config_id: str | None = None) -> Token:
    """设置当前请求使用的模型配置 ID；返回 token 供 :func:`reset_requested_model` 还原。"""
    return REQUESTED_MODEL_CONFIG_ID.set(config_id)


def reset_requested_model(token: Token) -> None:
    """还原 :func:`set_requested_model` 之前的值。"""
    REQUESTED_MODEL_CONFIG_ID.reset(token)


def resolve_agent_model_config(config_id: str | None):
    """解析并校验 Agent 可用的模型配置。

    Args:
        config_id: 显式指定的配置 ID；None 表示用默认模型。

    Returns:
        ``ModelConfig``；``config_id`` 为 None 时返回 None（调用方用默认 ``llm``）。

    Raises:
        AgentModelUnsupportedError: 配置不是本地 Ollama。
        LLMError: 配置不存在 / 已禁用 / 用途不符（由 ModelRouter 抛出）。
    """
    if not config_id:
        return None

    from app.llm.model_router import get_model_router

    config = get_model_router().resolve_config("research", config_id=config_id)
    if config.provider != "ollama":
        raise AgentModelUnsupportedError(
            f"Agent 暂不支持 {config.provider} 模型（配置 {config_id}）。"
            "Agent 链路基于 ChatOllama，只支持本地 Ollama 模型；"
            "请改用本地模型，或在模型设置中停用该配置。"
        )
    return config


def _resolve_client():
    """按请求选择模型客户端；未指定时用本地默认模型。

    显式指定时**不允许静默回退**：用户选了什么就用什么，不可用就明确报错。
    """
    config_id = REQUESTED_MODEL_CONFIG_ID.get()
    if not config_id:
        return llm

    config = resolve_agent_model_config(config_id)
    if config is None:
        return llm
    logger.info("Agent 本轮使用模型配置 %s（%s）", config.id, config.model_name)
    return build_legacy_chat_model(
        temperature=0, model_name=config.model_name, num_predict=AGENT_MAX_TOKENS
    )

def memory_retrieve_node(state):
    user_message = next(
        (
            message.content
            for message in reversed(state["messages"])
            if message.type == "human"
        ),
        "",
    )

    # 记忆检索失败（Ollama 不可用 / embedding 模型缺失 / 库被锁）**不应**让整轮
    # 对话失败：记忆只是增强上下文，缺了它 Agent 仍能正常调用工具。
    try:
        memories = retrieve_memories(
            query=user_message,
            top_k=5,
        )
        memory_context = format_memories(memories)
        logger.info("检索到 %d 条长期记忆", len(memories))
    except Exception as exc:  # noqa: BLE001 - 记忆是可选增强，失败降级为空
        logger.warning("长期记忆检索失败，本轮不注入记忆：%s: %s", type(exc).__name__, exc)
        memory_context = ""

    return {
        "memory_context": memory_context,
        "current_user_input": user_message,
    }


#: Agent 系统提示：定义角色、工具使用规则与安全边界。
#: 没有它，4B 模型会把"帮我整理本地论文"当成闲聊直接回答，不调用任何工具
#: （阶段 10 验收实测到的真实缺陷）。
AGENT_SYSTEM_PROMPT = """你是 PaperFlow 科研助理，运行在本机，通过工具操作本地文献库。

可用工具与使用场景：
- list_papers / get_paper_details：查看本地文献库（论文、分类、索引状态）。list_papers 默认最多返回 20 篇，库很大时用 keyword/category/year 缩小范围或设 detail=false。
- search_papers_online：在线检索论文（可用 ccf_only=true 只保留 CCF-A）。
- download_selected_papers：下载检索到的候选（只下载开放获取 PDF，异步任务）。
- scan_local_folder / import_local_folder_confirmed：扫描并导入本地文件夹里的 PDF。
- summarize_paper / classify_paper：生成结构化摘要、自动分类。
- rag_paper_qa：基于文献库原文的证据问答（必须引用论文与页码）。
- check_ccf_rank：查询某个期刊/会议的 CCF 等级（基于官方目录，不做主观判断）。
- check_sci_quartile：查询期刊的 JCR Q1~Q4 与中科院大类/小类分区（两套体系分开报；会议论文不适用）。
- list_ccf_catalog：查询目录里与关键词相关的条目与等级（问"某领域有哪些 A 类会议"时必须用它）。
- get_task_status：查询后台任务（下载/导入）进度。
- update_paper_metadata / update_paper_tags / reindex_paper：修改元数据、标签、重建索引。

行为规则：
1. 用户提到"我的论文/文献库/收藏/已下载"等本地内容时，必须调用工具查询后再回答，禁止凭印象作答。
2. 需要多步完成的任务（检索→下载→摘要→分类→入库）要逐步调用工具，不要只给计划。
3. 涉及下载/导入时先说明范围与数量，再执行；下载是异步任务，用 get_task_status 回报进度。
4. 涉及删除等不可逆操作时，先向用户确认。
5. 严格模式（CCF-A Only）下，未知等级的论文一律不下载，不要凭模型判断论文等级。
6. 工具失败或无结果时，如实说明失败原因与已完成的步骤，不要编造论文、引用或结果。
6.1 用户用"这些/上面/刚才/它们"等指代但当前上下文没有对应对象时，先用检索或列表工具确定对象，再继续执行；不要停下来只反问。
6.2 涉及 CCF 等级或目录内容时，必须先调用 list_ccf_catalog / check_ccf_rank，再照工具返回的条目作答；
    不要凭印象罗列会议等级（模型记忆里的目录是过时的，常错）。
6.4 用户问"SCI 几区/JCR 分区/中科院分区"时，必须用 check_sci_quartile 查询本地目录；
    不要凭模型记忆给分区。两套体系要分别说明；会议论文没有期刊分区，要如实说明。
6.3 回答要简洁：先给结论与关键数据，再给必要的分步说明；不要输出大段重复内容。
7. 最终回答用中文，给出具体论文标题、ID、年份、页码与数量。
"""


# --------------------------------------------------------------------------- #
# 会话历史预算（GAP-17）
# --------------------------------------------------------------------------- #
# 设计取舍
# --------
# 1. **只裁剪 prompt，不改 checkpoint**：历史仍完整落盘，便于追溯与前端展示；
#    模型看不到的旧消息会在系统提示里显式说明（不静默丢）。
# 2. **按字符估算**（CHARS_PER_TOKEN=3.4，与 BUG-16 的守卫同一套换算），
#    不引入 tokenizer 依赖——中英混排下估算误差可控，且预算本身留了余量。
# 3. **绝不拆散 tool_call / tool_result 配对**：孤立的 ToolMessage 会让 Ollama
#    直接返回 400，整轮对话失败。

#: 单条消息允许的最大字符数；超出后"掐头去尾"折叠。
AGENT_MESSAGE_CHARS = int(os.environ.get("PAPERFLOW_AGENT_MESSAGE_CHARS", "6000") or 6000)

#: 折叠标记（插在消息正文中间）。
_TRUNCATION_MARK = "\n\n…（此处省略 {n} 字符）…\n\n"

#: 折叠时保留的头部比例（其余留给尾部）。
_TRUNCATION_HEAD_RATIO = 0.6


class AgentContextOverflowError(RuntimeError):
    """裁剪后仍然超上下文预算——宁可明确报错，也不静默截断。"""


def _context_tokens() -> int:
    """当前模型的上下文窗口（token）；与 ``OllamaClient`` 读同一组环境变量。"""
    raw = os.environ.get("PAPERFLOW_OLLAMA_NUM_CTX", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return DEFAULT_CONTEXT_TOKENS


def history_budget_chars() -> int:
    """可送给模型的历史字符预算（已扣除输出预留与系统提示）。

    环境变量 ``PAPERFLOW_AGENT_HISTORY_CHARS`` 可显式覆盖（便于小显存部署）。
    """
    raw = os.environ.get("PAPERFLOW_AGENT_HISTORY_CHARS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    # 输入预算 = 上下文窗口 - 输出预留（num_predict 也算在窗口内）
    input_tokens = max(512, _context_tokens() - AGENT_MAX_TOKENS)
    total_chars = int(input_tokens * CHARS_PER_TOKEN * CONTEXT_GUARD_RATIO)
    return max(1000, total_chars - len(AGENT_SYSTEM_PROMPT) - 512)


def _message_text(message: Any) -> str:
    """取出消息正文（兼容多模态内容块）。"""
    content = getattr(message, "content", "")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(content or "")


def _message_cost(message: Any) -> int:
    """估算一条消息的字符成本（正文 + 工具调用名与参数）。"""
    cost = len(_message_text(message))
    for call in getattr(message, "tool_calls", None) or []:
        cost += len(str(call.get("name") or "")) + len(str(call.get("args") or ""))
    return cost


def _shrink_message(message: Any, limit: int) -> Any:
    """把超长消息折叠成"头 + 省略标记 + 尾"，返回**新**消息对象。

    不就地修改：checkpoint 里的历史必须保持原样（可追溯），折叠只作用于
    本次 prompt。
    """
    text = _message_text(message)
    if len(text) <= limit:
        return message
    head = max(1, int(limit * _TRUNCATION_HEAD_RATIO))
    tail = max(0, limit - head - 64)
    removed = len(text) - head - tail
    new_text = text[:head] + _TRUNCATION_MARK.format(n=removed)
    if tail:
        new_text += text[-tail:]
    try:
        return message.model_copy(update={"content": new_text})
    except Exception:  # noqa: BLE001 - 非 pydantic 消息对象退化为原文
        return message


def trim_history(
    messages: Sequence[Any], budget_chars: int
) -> tuple[list[Any], int, int]:
    """按预算裁剪会话历史（保留最近的消息）。

    Args:
        messages: 完整历史（按时间正序）。
        budget_chars: 历史正文的字符预算。

    Returns:
        ``(kept, dropped, shrunk)``：裁剪后的消息、丢弃条数、折叠条数。

    规则：
    - 先折叠单条超长消息（``AGENT_MESSAGE_CHARS``）；
    - 再从最旧端丢弃，直到总成本落入预算；**最后一条永远保留**
      （否则本轮问题都发不出去）；
    - 丢弃后若首条是 ``ToolMessage``，继续丢弃——它的 ``tool_calls``
      已不在上下文里，孤立工具结果会被 Ollama 拒绝；
    - **本轮问题（最后一条 human 消息）永远保留**，即使它已被预算挤出。
    """
    if not messages:
        return [], 0, 0

    shrunk = 0
    prepared: list[Any] = []
    for message in messages:
        if _message_cost(message) > AGENT_MESSAGE_CHARS:
            message = _shrink_message(message, AGENT_MESSAGE_CHARS)
            shrunk += 1
        prepared.append(message)

    kept: list[Any] = []
    used = 0
    for message in reversed(prepared):
        cost = _message_cost(message)
        if kept and used + cost > budget_chars:
            break
        kept.append(message)
        used += cost
    kept.reverse()

    start = 0
    while start < len(kept) and getattr(kept[start], "type", "") == "tool":
        start += 1
    kept = kept[start:]

    # 本轮问题必须送达：预算再紧，也不能让模型在"看不到问题"的情况下作答。
    # （典型场景：本轮工具结果很长，按预算只留下 ToolMessage，又被上面的
    #   孤立检查丢掉 → kept 为空。）
    last_human = next(
        (item for item in reversed(prepared) if getattr(item, "type", "") == "human"),
        None,
    )
    if last_human is not None and last_human not in kept:
        kept.insert(0, last_human)

    return kept, len(prepared) - len(kept), shrunk


def _guard_prompt_size(system: str, history: Sequence[Any]) -> None:
    """裁剪后仍超预算则明确报错（不把残缺 prompt 发给模型）。"""
    total = len(system) + sum(_message_cost(item) for item in history)
    # 与 history_budget_chars 同一口径：输入预算 = 窗口 - 输出预留
    input_tokens = max(512, _context_tokens() - AGENT_MAX_TOKENS)
    limit = input_tokens * CHARS_PER_TOKEN * CONTEXT_GUARD_RATIO
    if total > limit:
        raise AgentContextOverflowError(
            f"本轮输入约 {total / CHARS_PER_TOKEN:.0f} token，超过输入预算 "
            f"{limit / CHARS_PER_TOKEN:.0f} token（窗口 {_context_tokens()}，"
            f"输出预留 {AGENT_MAX_TOKENS}）。"
            "请缩短问题、清空会话，或调大 PAPERFLOW_OLLAMA_NUM_CTX。"
        )


def agent_node(state):
    client = _resolve_client()
    # 必须把工具 schema 一起发给模型，否则模型只会"口头说调用了工具"，
    # 实际不会触发任何工具调用（阶段 10 验收实测到的缺陷）。
    if client is llm:
        model_with_tools = llm_with_tools
    elif hasattr(client, "bind_tools"):
        model_with_tools = client.bind_tools(TOOLS)
    else:
        model_with_tools = llm_with_tools

    system = AGENT_SYSTEM_PROMPT
    memory_context = (state.get("memory_context") or "").strip()
    if memory_context:
        system = f"{system}\n\n【长期记忆】\n{memory_context}"

    # GAP-17：checkpoint 会永久累积 messages，而这里每轮把全部历史发给模型。
    # Qwen3:4B 的服务端上下文约 8192 token，超出后 Ollama **静默截断输入**，
    # 模型基于残缺上下文作答（表现为"忘了前面说过什么"、重复调工具）。
    # ChatOllama 不经过 OllamaClient 的长度守卫（BUG-16 只覆盖 OllamaClient），
    # 所以在送入模型前必须自行裁剪。
    history, dropped, shrunk = trim_history(state["messages"], history_budget_chars())
    if dropped or shrunk:
        notes = []
        if dropped:
            notes.append(f"较早的 {dropped} 条消息已省略")
        if shrunk:
            notes.append(f"{shrunk} 条超长消息已折叠")
        system = (
            f"{system}\n\n【上下文说明】{'，'.join(notes)}（受模型上下文长度限制）。"
            "若需要其中的信息，请重新调用工具查询，不要凭印象编造。"
        )

    _guard_prompt_size(system, history)

    messages = [SystemMessage(content=system), *history]
    response = model_with_tools.invoke(messages)
    return {
        "messages": [response]
    }

def memory_save_node(state):
    """记忆沉淀节点。

    **必须是最后一步且绝不能抛异常**：本节点在工具全部执行完之后运行，
    一旦抛异常会沿 LangGraph 向上传播，让 ``graph.invoke`` 整体失败——
    用户看到"Agent 执行失败"，而工具其实已经执行完毕（可能已下载论文、
    已改元数据、已重建索引），这些副作用既不可见也不可回滚。

    因此这里把记忆写入降级为"尽力而为"：失败只记 warning，不影响对话结果。
    """
    user_message = state.get(
        "current_user_input",
        "",
    )

    if not user_message:
        return {}

    try:
        extract_and_update_memories(
            user_message=user_message,
        )
    except Exception as exc:  # noqa: BLE001 - 记忆写入失败不影响本轮结果
        logger.warning("长期记忆写入失败，本轮结果不受影响：%s: %s", type(exc).__name__, exc)

    return {}