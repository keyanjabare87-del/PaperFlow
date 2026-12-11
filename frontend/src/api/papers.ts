/** 文献库：列表 / 详情 / 元数据编辑 / 删除 / 重解析 / 重分类 / 重建索引。 */
import { apiDelete, apiGet, apiPost, apiPut } from './client'
import type {
  PaperDetailData,
  PaperFacetsData,
  PaperListData,
  PaperMutationResult,
  PaperSummary,
  PaperUpdatePayload,
  TaskAcceptedData,
} from './types'

export interface PaperListParams {
  keyword?: string
  category?: string
  year?: number
  author?: string
  index_status?: string
  page?: number
  page_size?: number
}

/** 单篇论文的维护动作（全部是异步任务，返回 task_id）。 */
export type PaperAction = 'reparse' | 'reclassify' | 'reindex'

export const papersApi = {
  list(params: PaperListParams = {}, signal?: AbortSignal): Promise<PaperListData> {
    return apiGet<PaperListData>('/papers', {
      signal,
      timeout: 15_000,
      params: { ...params },
    })
  },

  facets(signal?: AbortSignal): Promise<PaperFacetsData> {
    return apiGet<PaperFacetsData>('/papers/facets', { signal, timeout: 15_000 })
  },

  get(paperId: string, signal?: AbortSignal): Promise<PaperDetailData> {
    return apiGet<PaperDetailData>(`/papers/${encodeURIComponent(paperId)}`, {
      signal,
      timeout: 20_000,
    })
  },

  update(paperId: string, payload: PaperUpdatePayload): Promise<PaperMutationResult> {
    return apiPut<PaperMutationResult>(`/papers/${encodeURIComponent(paperId)}`, payload, {
      timeout: 20_000,
    })
  },

  /**
   * 删除论文。`deleteFile` 默认 false：只移除库记录与向量，PDF 保留。
   * 调用方必须先做二次确认。
   */
  remove(paperId: string, deleteFile = false): Promise<PaperMutationResult> {
    return apiDelete<PaperMutationResult>(`/papers/${encodeURIComponent(paperId)}`, {
      params: { delete_file: deleteFile },
      timeout: 60_000,
    })
  },

  /** 重新解析 / 重新分类 / 重建索引，返回异步任务。 */
  action(paperId: string, action: PaperAction): Promise<TaskAcceptedData> {
    return apiPost<TaskAcceptedData>(`/papers/${encodeURIComponent(paperId)}/${action}`, undefined, {
      timeout: 20_000,
    })
  },
}

/** 供 Dashboard 等页面在只有单页样本时做"样本内"统计，避免伪造全库数字。 */
export function countIndexed(items: PaperSummary[]): number {
  return items.filter((item) => item.index_status === 'indexed').length
}
