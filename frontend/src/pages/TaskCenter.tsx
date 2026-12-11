import { ReloadOutlined } from '@ant-design/icons'
import { useQuery } from '@tanstack/react-query'
import { Button, Segmented, Space, Table, Tag, Tooltip, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'

import { tasksApi } from '../api/tasks'
import type { TaskStatus, TaskSummary } from '../api/types'
import { PageHeader } from '../components/PageHeader'
import { QueryState } from '../components/QueryState'
import { TaskDetailDrawer } from '../components/TaskDetailDrawer'
import { TaskStatusTag } from '../components/TaskStatusTag'
import { formatDuration, formatTime, truncate } from '../lib/format'

const KIND_LABEL: Record<string, string> = {
  pipeline: '全流程流水线',
  download: '批量下载',
  analyze: '论文分析',
  reparse: '重新解析',
  reclassify: '重新分类',
  reindex: '重建索引',
  compare: '多论文比较',
}

const STATUS_FILTERS: Array<{ value: TaskStatus | 'all'; label: string }> = [
  { value: 'all', label: '全部' },
  { value: 'running', label: '运行中' },
  { value: 'pending', label: '待执行' },
  { value: 'completed', label: '已完成' },
  { value: 'failed', label: '失败' },
  { value: 'cancelled', label: '已取消' },
]

const NON_TERMINAL: TaskStatus[] = ['pending', 'running']

export function TaskCenter() {
  const [params, setParams] = useSearchParams()
  const initialStatus = params.get('status')
  const [status, setStatus] = useState<TaskStatus | 'all'>(
    initialStatus === 'failed' || initialStatus === 'running' || initialStatus === 'pending'
      ? (initialStatus as TaskStatus)
      : initialStatus === 'completed' || initialStatus === 'cancelled'
        ? (initialStatus as TaskStatus)
        : 'all',
  )
  const limit = 100

  const openTaskId = params.get('task')

  const setOpenTaskId = (taskId: string | null) => {
    const next = new URLSearchParams(params)
    if (taskId) next.set('task', taskId)
    else next.delete('task')
    setParams(next, { replace: true })
  }

  const tasksQuery = useQuery({
    queryKey: ['tasks', 'center', status, limit],
    queryFn: ({ signal }) =>
      tasksApi.list({ status: status === 'all' ? undefined : status, limit }, signal),
    staleTime: 3_000,
    // 有未完成任务时才轮询；SSE 负责单个任务的细粒度更新
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? []
      return items.some((item) => NON_TERMINAL.includes(item.status)) ? 5_000 : false
    },
  })

  const items = tasksQuery.data?.items ?? []
  const counts = useMemo(() => {
    const result: Record<string, number> = { all: items.length }
    for (const item of items) result[item.status] = (result[item.status] ?? 0) + 1
    return result
  }, [items])

  const columns: ColumnsType<TaskSummary> = [
    {
      title: '任务',
      dataIndex: 'task_id',
      width: 210,
      render: (value: string) => (
        <Typography.Link className="pf-mono" onClick={() => setOpenTaskId(value)}>
          {value}
        </Typography.Link>
      ),
    },
    {
      title: '类型',
      dataIndex: 'kind',
      width: 130,
      render: (value: string) => KIND_LABEL[value] ?? value,
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 100,
      render: (value: TaskStatus) => <TaskStatusTag status={value} />,
    },
    {
      title: '阶段',
      dataIndex: 'stage',
      width: 130,
      render: (value?: string | null) => value || '—',
    },
    {
      title: '消息',
      dataIndex: 'message',
      ellipsis: true,
      render: (value?: string, row?: TaskSummary) => (
        <Tooltip title={value}>
          <span className={row?.status === 'failed' ? 'pf-danger' : undefined}>
            {truncate(value, 70) || '—'}
          </span>
        </Tooltip>
      ),
    },
    {
      title: '耗时',
      dataIndex: 'duration',
      width: 90,
      render: (value?: number | null) => formatDuration(value),
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      width: 170,
      render: (value?: string) => <span className="pf-muted">{formatTime(value)}</span>,
    },
    {
      title: '操作',
      key: 'actions',
      width: 90,
      fixed: 'right',
      render: (_, row) => (
        <Button size="small" type="link" onClick={() => setOpenTaskId(row.task_id)}>
          详情
        </Button>
      ),
    },
  ]

  return (
    <div>
      <PageHeader
        title="任务中心"
        description="异步任务的真实状态与阶段进度。进度来自后端 SSE 推送，浏览器断线不会影响后台任务。"
        extra={
          <Space>
            <Button
              icon={<ReloadOutlined />}
              loading={tasksQuery.isFetching}
              onClick={() => void tasksQuery.refetch()}
            >
              刷新
            </Button>
          </Space>
        }
      />

      <div className="pf-filter-bar">
        <Segmented
          value={status}
          onChange={(value) => setStatus(value as TaskStatus | 'all')}
          options={STATUS_FILTERS.map((item) => ({
            value: item.value,
            label: (
              <span>
                {item.label}
                {counts[item.value] != null ? (
                  <span className="pf-muted" style={{ marginLeft: 4 }}>
                    {counts[item.value]}
                  </span>
                ) : null}
              </span>
            ),
          }))}
        />
        <span className="pf-muted" style={{ marginLeft: 'auto' }}>
          最近 {limit} 条任务{status === 'all' ? '' : `（${items.length} 条匹配）`}
        </span>
        <Tag color="blue">5s 自动刷新（存在未完成任务时）</Tag>
      </div>

      <QueryState
        loading={tasksQuery.isLoading}
        error={tasksQuery.error}
        empty={Boolean(tasksQuery.data && tasksQuery.data.total === 0)}
        emptyText="还没有任务。可以在论文发现提交检索/下载，或在文献库执行维护动作。"
        onRetry={() => void tasksQuery.refetch()}
        skeletonRows={6}
      >
        <Table
          rowKey="task_id"
          size="middle"
          columns={columns}
          dataSource={items}
          scroll={{ x: 1080 }}
          pagination={{ pageSize: 20, showSizeChanger: true, showTotal: (t) => `共 ${t} 条` }}
        />
      </QueryState>

      <TaskDetailDrawer
        taskId={openTaskId}
        open={Boolean(openTaskId)}
        onClose={() => setOpenTaskId(null)}
      />
    </div>
  )
}
