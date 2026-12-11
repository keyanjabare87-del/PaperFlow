/** 分区展示的公共工具（CCF / JCR / 中科院）。 */

import type { RankingData } from '../api/types'

/** 高等级用暖色、低等级用冷色（与项目整体的中文阅读习惯一致）。 */
export function quartileColor(value?: string | number | null): string {
  const key = String(value ?? '').replace(/^Q/, '').trim()
  const colors: Record<string, string> = {
    '1': 'red',
    '2': 'orange',
    '3': 'gold',
    '4': 'green',
    A: 'red',
    B: 'orange',
    C: 'blue',
  }
  return colors[key] ?? 'default'
}

export interface RankingLabels {
  ccf: string
  jcr: string
  cas: string
}

/** 列表用的紧凑标签；未识别时显示明确状态而不是空白。 */
export function rankingLabels(ranking?: RankingData | null): RankingLabels | null {
  if (!ranking?.available) return null
  return {
    ccf: ranking.ccf?.rank
      ? `CCF-${ranking.ccf.rank}`
      : ranking.ccf?.status ?? 'CCF 未知',
    jcr: ranking.sci?.jcr?.quartile
      ? `JCR ${ranking.sci.jcr.quartile}`
      : ranking.sci?.jcr?.status ?? 'JCR 未知',
    cas: ranking.sci?.cas?.quartile
      ? `中科院 ${ranking.sci.cas.quartile}区`
      : ranking.sci?.cas?.status ?? '中科院 未知',
  }
}
