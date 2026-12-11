/** 论文发现：多源检索 + 候选下载/流水线（代理到后端 Discovery/Download Service）。 */
import { apiPost } from './client'
import type {
  PipelinePayload,
  SearchData,
  SearchPayload,
  TaskAcceptedData,
} from './types'

export const searchApi = {
  /**
   * 多源检索。后端会串行请求各数据源，5–20s 属正常范围，
   * 因此超时给 90s（不是前端卡死，而是真的在等外部 API）。
   */
  search(payload: SearchPayload, signal?: AbortSignal): Promise<SearchData> {
    return apiPost<SearchData>('/search', payload, { signal, timeout: 90_000 })
  },

  /**
   * 提交下载任务（候选 ID 来自检索结果；多篇需 confirm=true）。
   * `ccfOnly=true` 时后端执行 Fail-Closed：只有判定为 CCF-A 的候选才会下载。
   */
  download(
    paperIds: string[],
    searchId: string | undefined,
    ccfOnly = false,
    signal?: AbortSignal,
  ): Promise<TaskAcceptedData> {
    return apiPost<TaskAcceptedData>(
      '/download',
      {
        paper_ids: paperIds,
        search_id: searchId,
        confirm: paperIds.length > 1,
        ccf_only: ccfOnly,
      },
      { signal, timeout: 20_000 },
    )
  },

  /** 提交自动化流水线（检索 → 下载 → 分析 → 分类 → 入库 → 建索引）。 */
  pipeline(payload: PipelinePayload, signal?: AbortSignal): Promise<TaskAcceptedData> {
    return apiPost<TaskAcceptedData>('/pipeline', payload, { signal, timeout: 20_000 })
  },
}
