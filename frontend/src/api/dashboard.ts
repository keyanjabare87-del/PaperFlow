/** Dashboard 聚合（真实数据，不走前端拼装统计）。 */
import { apiGet } from './client'
import type { DashboardData } from './types'

export const dashboardApi = {
  get(signal?: AbortSignal): Promise<DashboardData> {
    return apiGet<DashboardData>('/dashboard', { signal, timeout: 15_000 })
  },
}
