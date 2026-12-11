/** 长期记忆管理（查看 / 删除）。 */
import { apiDelete, apiGet } from './client'

export interface MemoryItem {
  id: number
  category: string
  memory: string
  keywords: string
  source: string
  created_at: string | null
  updated_at: string | null
}

export interface MemoryListData {
  items: MemoryItem[]
  total: number
}

export const memoryApi = {
  /** 列出全部长期记忆（按更新时间倒序）。 */
  list(signal?: AbortSignal): Promise<MemoryListData> {
    return apiGet<MemoryListData>('/memory', { signal })
  },

  /** 删除一条记忆（不可恢复）。 */
  remove(memoryId: number): Promise<{ id: number }> {
    return apiDelete<{ id: number }>(`/memory/${memoryId}`)
  },
}
