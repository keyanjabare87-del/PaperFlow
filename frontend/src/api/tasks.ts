/** 任务中心基础调用（列表/详情/取消/恢复；SSE 见 hooks/useTaskEvents）。 */
import { apiGet, apiPost } from './client'
import type { TaskAcceptedData, TaskListData, TaskStatus, TaskSummary } from './types'

export interface TaskListParams {
  status?: TaskStatus
  limit?: number
}

export const tasksApi = {
  list(params: TaskListParams = {}, signal?: AbortSignal): Promise<TaskListData> {
    return apiGet<TaskListData>('/tasks', {
      signal,
      timeout: 15_000,
      params: { ...params },
    })
  },

  get(taskId: string, signal?: AbortSignal): Promise<TaskSummary> {
    return apiGet<TaskSummary>(`/tasks/${encodeURIComponent(taskId)}`, {
      signal,
      timeout: 15_000,
    })
  },

  cancel(taskId: string): Promise<TaskSummary> {
    return apiPost<TaskSummary>(`/tasks/${encodeURIComponent(taskId)}/cancel`)
  },

  resume(taskId: string): Promise<TaskAcceptedData> {
    return apiPost<TaskAcceptedData>(`/tasks/${encodeURIComponent(taskId)}/resume`)
  },
}
