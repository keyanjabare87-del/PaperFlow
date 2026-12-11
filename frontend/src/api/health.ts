/** 系统状态 / 健康检查 / 用量。 */
import { apiGet } from './client'
import type { HealthData, PreflightData, UsageSummaryData } from './types'

export const healthApi = {
  getHealth(signal?: AbortSignal): Promise<HealthData> {
    return apiGet<HealthData>('/health', { signal, timeout: 10_000 })
  },

  /**
   * 触发一次真实的 1-token 推理（会消耗极少量本地算力）。
   * 不在页面加载时自动调用，由用户点击“检测模型”触发。
   */
  preflight(signal?: AbortSignal): Promise<PreflightData> {
    return apiGet<PreflightData>('/llm/preflight', { signal, timeout: 120_000 })
  },

  getUsageSummary(signal?: AbortSignal): Promise<UsageSummaryData> {
    return apiGet<UsageSummaryData>('/usage/summary', { signal, timeout: 15_000 })
  },
}
