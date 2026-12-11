/** 报告：版本化生成 / 查询 / 用户编辑 / 恢复 / 版本对比。 */
import { apiGet, apiPost, apiPut } from './client'
import type {
  ReportDiffData,
  ReportGeneratePayload,
  ReportListData,
  ReportOutcome,
  ReportVersion,
  TaskAcceptedData,
} from './types'

export const reportsApi = {
  generate(paperId: string, payload: ReportGeneratePayload): Promise<TaskAcceptedData> {
    return apiPost<TaskAcceptedData>(
      `/papers/${encodeURIComponent(paperId)}/reports`,
      payload,
      { timeout: 20_000 },
    )
  },

  list(paperId: string, reportType?: string, signal?: AbortSignal): Promise<ReportListData> {
    return apiGet<ReportListData>(
      `/papers/${encodeURIComponent(paperId)}/reports`,
      {
        signal,
        timeout: 20_000,
        params: reportType ? { report_type: reportType } : {},
      },
    )
  },

  get(reportId: string, signal?: AbortSignal): Promise<ReportVersion> {
    return apiGet<ReportVersion>(
      `/reports/${encodeURIComponent(reportId)}`,
      { signal, timeout: 20_000 },
    )
  },

  edit(reportId: string, content: ReportVersion['content']): Promise<ReportVersion> {
    return apiPut<ReportVersion>(
      `/reports/${encodeURIComponent(reportId)}`,
      { content },
      { timeout: 20_000 },
    )
  },

  restore(reportId: string): Promise<ReportVersion> {
    return apiPost<ReportVersion>(
      `/reports/${encodeURIComponent(reportId)}/restore`,
      undefined,
      { timeout: 20_000 },
    )
  },

  diff(reportId: string, otherReportId: string): Promise<ReportDiffData> {
    return apiGet<ReportDiffData>(
      `/reports/${encodeURIComponent(reportId)}/diff`,
      { timeout: 20_000, params: { other_report_id: otherReportId } },
    )
  },

  /** 任务结果：从 /tasks/{id} 的 result 字段还原为报告生成结果。 */
  parseTaskResult(result: unknown): ReportOutcome | null {
    if (!result || typeof result !== 'object') return null
    const candidate = result as Partial<ReportOutcome>
    if (!candidate.report_type || !candidate.status) return null
    return candidate as ReportOutcome
  },
}
