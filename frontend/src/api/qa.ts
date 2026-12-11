/** RAG 问答与多论文比较（同步问答 + 异步比较任务）。 */
import { apiPost } from './client'
import type { ComparePayload, QaData, QaPayload, TaskAcceptedData } from './types'

export const qaApi = {
  /**
   * 证据约束问答。后端会做检索 + 生成 + 引用校验，本地 4B 模型通常
   * 5–40s；中文问题还有一次英译检索，超时给 300s（与后端 qa_timeout 一致）。
   */
  ask(payload: QaPayload, signal?: AbortSignal): Promise<QaData> {
    return apiPost<QaData>('/qa', payload, { signal, timeout: 300_000 })
  },

  /** 多论文比较（异步任务，结果在 task.result / result_summary）。 */
  compare(payload: ComparePayload, signal?: AbortSignal): Promise<TaskAcceptedData> {
    return apiPost<TaskAcceptedData>('/compare', payload, { signal, timeout: 20_000 })
  },
}
