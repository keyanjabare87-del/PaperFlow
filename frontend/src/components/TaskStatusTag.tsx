import { Tag } from 'antd'

import type { TaskStatus } from '../api/types'

export const TASK_STATUS_META: Record<TaskStatus, { color: string; label: string }> = {
  pending: { color: 'gold', label: '待执行' },
  running: { color: 'blue', label: '运行中' },
  completed: { color: 'green', label: '已完成' },
  failed: { color: 'red', label: '失败' },
  cancelled: { color: 'default', label: '已取消' },
}

export function taskStatusLabel(status?: string | null): string {
  return TASK_STATUS_META[status as TaskStatus]?.label ?? status ?? '—'
}

export function TaskStatusTag({ status }: { status?: string | null }) {
  const meta = TASK_STATUS_META[status as TaskStatus]
  return <Tag color={meta?.color}>{meta?.label ?? status ?? '—'}</Tag>
}
