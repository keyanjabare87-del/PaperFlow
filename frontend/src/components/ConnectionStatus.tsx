import { Badge, Tooltip } from 'antd'
import { useQuery } from '@tanstack/react-query'

import { healthApi } from '../api/health'
import { ApiError } from '../api/client'

/**
 * 顶部连接状态：每 30s 轮询一次 /health。
 * - 不对健康检查做无限重试（最多 1 次）；
 * - 不展示后端绝对路径/数据库信息，只展示状态与 Ollama 可达性。
 */
export function ConnectionStatus() {
  const { data, error, isLoading, isFetching } = useQuery({
    queryKey: ['health'],
    queryFn: ({ signal }) => healthApi.getHealth(signal),
    staleTime: 20_000,
    refetchInterval: 30_000,
    retry: 1,
  })

  if (isLoading) {
    return (
      <span className="pf-connection">
        <span className="pf-connection-dot is-loading" />
        正在连接后端…
      </span>
    )
  }

  if (error || !data) {
    const message =
      error instanceof ApiError ? error.message : '无法连接 PaperFlow API'
    return (
      <Tooltip title={message}>
        <span className="pf-connection">
          <span className="pf-connection-dot is-bad" />
          后端未连接
        </span>
      </Tooltip>
    )
  }

  const ok = data.status === 'ok'
  return (
    <Tooltip
      title={`API ${data.status} · Ollama ${data.ollama}${
        isFetching ? ' · 刷新中' : ''
      }`}
    >
      <span className="pf-connection">
        <Badge status={ok ? 'success' : 'warning'} />
        {ok ? '后端已连接' : '服务降级'}
        <span className="pf-muted">· Ollama {data.ollama}</span>
      </span>
    </Tooltip>
  )
}
