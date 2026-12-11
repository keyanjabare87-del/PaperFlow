/** CCF 等级查询（目录版本、批量判定、单篇证据）。 */
import { apiGet, apiPost } from './client'
import type { CCFCatalogInfo, CCFCheckResult, CCFVerdict } from './types'

export const ccfApi = {
  catalog(signal?: AbortSignal): Promise<CCFCatalogInfo> {
    return apiGet<CCFCatalogInfo>('/ccf/catalog', { signal, timeout: 15_000 })
  },

  /** 批量判定 venue（用于 UI 预览，不触发任何下载）。 */
  check(
    items: Array<{ venue: string; year?: number; title?: string }>,
    signal?: AbortSignal,
  ): Promise<CCFCheckResult> {
    return apiPost<CCFCheckResult>('/ccf/check', { items }, { signal, timeout: 30_000 })
  },

  /** 单篇论文的判定 + 下载时留档的证据。 */
  paper(paperId: string, signal?: AbortSignal): Promise<{
    verdict: CCFVerdict
    evidence: Record<string, unknown> | null
  }> {
    return apiGet(`/ccf/paper/${encodeURIComponent(paperId)}`, { signal, timeout: 15_000 })
  },
}
