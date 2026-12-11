import { Alert, Button, Empty, Skeleton } from 'antd'
import type { ReactNode } from 'react'

import { errorText } from '../lib/format'

interface QueryStateProps {
  loading?: boolean
  error?: unknown
  empty?: boolean
  emptyText?: ReactNode
  onRetry?: () => void
  skeletonRows?: number
  children: ReactNode
}

/**
 * 统一的加载 / 错误 / 空状态包装。
 *
 * 三个状态必须显式区分：加载中骨架屏、请求失败（带重试）、真实空数据。
 * 不允许把"请求失败"渲染成"暂无数据"——那会让用户以为库里真的没有论文。
 */
export function QueryState({
  loading,
  error,
  empty,
  emptyText = '暂无数据',
  onRetry,
  skeletonRows = 4,
  children,
}: QueryStateProps) {
  if (loading) return <Skeleton active paragraph={{ rows: skeletonRows }} />
  if (error) {
    return (
      <Alert
        type="error"
        showIcon
        message="加载失败"
        description={errorText(error)}
        action={
          onRetry ? (
            <Button size="small" onClick={onRetry}>
              重试
            </Button>
          ) : null
        }
      />
    )
  }
  if (empty) return <Empty className="pf-empty" description={emptyText} />
  return <>{children}</>
}
