/** 展示层格式化与错误文案（不包含任何业务判断）。 */
import { ApiError } from '../api/client'

export function formatTime(value?: string | null): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

export function formatDuration(seconds?: number | null): string {
  if (seconds == null || Number.isNaN(seconds)) return '—'
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 2 : 1)}s`
  const total = Math.round(seconds)
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${m}m ${s}s`
}

export function formatNumber(value?: number | null): string {
  if (value == null) return '—'
  return value.toLocaleString('zh-CN')
}

/** 把错误转成可展示文本；ApiError 附带 request_id 便于对日志。 */
export function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    return error.requestId ? `${error.message}（request_id: ${error.requestId}）` : error.message
  }
  return error instanceof Error ? error.message : '未知错误'
}

/** 截断长文本（用于表格 tooltip / 摘要）。 */
export function truncate(text: string | undefined | null, limit = 160): string {
  const value = text ?? ''
  return value.length > limit ? `${value.slice(0, limit)}…` : value
}

/** 作者数组 → 展示字符串。 */
export function joinAuthors(authors?: string[] | string | null): string {
  if (!authors) return '—'
  if (Array.isArray(authors)) return authors.length ? authors.join(', ') : '—'
  return authors || '—'
}
