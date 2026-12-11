/** 本地文件夹导入：预览扫描 + 异步批量导入。 */
import { apiPost } from './client'
import type { ImportScanData, TaskAcceptedData } from './types'

export const importsApi = {
  /** 只读扫描，生成导入预览（不写任何数据）。 */
  scan(
    payload: { folder: string; recursive?: boolean; limit?: number },
    signal?: AbortSignal,
  ): Promise<ImportScanData> {
    return apiPost<ImportScanData>('/import/scan', payload, { signal, timeout: 180_000 })
  },

  /** 提交导入任务（异步）。 */
  start(
    payload: {
      folder: string
      files?: string[]
      recursive?: boolean
      analyze?: boolean
      classify?: boolean
      category?: string
      skip_existing?: boolean
    },
    signal?: AbortSignal,
  ): Promise<TaskAcceptedData> {
    return apiPost<TaskAcceptedData>('/import/start', payload, { signal, timeout: 30_000 })
  },
}
