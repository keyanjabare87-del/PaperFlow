/** Agent 自然语言对话（本地模型 + 本地工具链）。 */
import { apiGet, apiPost } from './client'
import type { AgentChatData, AgentToolInfo } from './types'

export const agentApi = {
  chat(
    payload: { message: string; session_id?: string; model_config_id?: string },
    signal?: AbortSignal,
  ): Promise<AgentChatData> {
    // 本地 4B 模型一次对话可能 1–3 分钟（多轮工具调用），超时给足
    return apiPost<AgentChatData>('/agent/chat', payload, { signal, timeout: 600_000 })
  },

  tools(signal?: AbortSignal): Promise<{ tools: AgentToolInfo[]; total: number }> {
    return apiGet('/agent/tools', { signal, timeout: 15_000 })
  },
}
