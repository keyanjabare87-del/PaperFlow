import { CloseCircleOutlined, ReloadOutlined, RollbackOutlined } from '@ant-design/icons'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  App,
  Button,
  Descriptions,
  Drawer,
  Empty,
  Space,
  Tabs,
  Tag,
  Typography,
} from 'antd'
import { useEffect, useRef } from 'react'

import { tasksApi } from '../api/tasks'
import type { TaskStatus } from '../api/types'
import { useTaskEvents } from '../hooks/useTaskEvents'
import { errorText, formatDuration, formatTime } from '../lib/format'
import { mergeTaskErrors, taskDurationHint } from '../lib/taskHints'
import { QueryState } from './QueryState'
import { TaskStatusTag } from './TaskStatusTag'

interface TaskDetailDrawerProps {
  taskId: string | null
  open: boolean
  onClose: () => void
  onOpenPaper?: (paperId: string) => void
}

const TERMINAL: TaskStatus[] = ['completed', 'failed', 'cancelled']

function JsonBlock({ value }: { value: unknown }) {
  if (value == null) return <Empty className="pf-empty" description="无" />
  const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
  return (
    <pre
      className="pf-mono"
      style={{
        maxHeight: 320,
        overflow: 'auto',
        background: '#fafbfc',
        border: '1px solid #eef0f4',
        borderRadius: 8,
        padding: 12,
        fontSize: 12,
        margin: 0,
      }}
    >
      {text}
    </pre>
  )
}

export function TaskDetailDrawer({ taskId, open, onClose }: TaskDetailDrawerProps) {
  const { message, modal } = App.useApp()
  const queryClient = useQueryClient()
  const logRef = useRef<HTMLDivElement | null>(null)

  const taskQuery = useQuery({
    queryKey: ['task', taskId],
    queryFn: ({ signal }) => tasksApi.get(taskId as string, signal),
    enabled: Boolean(taskId) && open,
    staleTime: 2_000,
    // SSE 断线时的兜底：只在非终态时轮询
    refetchInterval: (query) => {
      const status = query.state.data?.status
      return status && !TERMINAL.includes(status) ? 5_000 : false
    },
  })

  const task = taskQuery.data
  const live = useTaskEvents(taskId, { enabled: open && Boolean(taskId) })
  const liveStatus = live.status
  const effectiveStatus = live.done?.status ?? liveStatus?.status ?? task?.status

  // SSE 收到终态后刷新一次详情，拿到 result_summary / duration 等落库字段
  useEffect(() => {
    if (!live.done) return
    void queryClient.invalidateQueries({ queryKey: ['task', taskId] })
    void queryClient.invalidateQueries({ queryKey: ['tasks'] })
    void queryClient.invalidateQueries({ queryKey: ['dashboard'] })
  }, [live.done, queryClient, taskId])

  useEffect(() => {
    // 新日志到达时滚动到底部（只在用户没有手动上滚时更自然，这里简单处理）
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight
  }, [live.lines.length])

  const cancelMutation = useMutation({
    mutationFn: () => tasksApi.cancel(taskId as string),
    onSuccess: () => {
      message.success('已发出取消请求')
      void queryClient.invalidateQueries({ queryKey: ['task', taskId] })
      void queryClient.invalidateQueries({ queryKey: ['tasks'] })
    },
    onError: (error) => message.error(errorText(error)),
  })

  const resumeMutation = useMutation({
    mutationFn: () => tasksApi.resume(taskId as string),
    onSuccess: (data) => {
      message.success(`已创建恢复任务：${data.task_id}`)
      void queryClient.invalidateQueries({ queryKey: ['tasks'] })
    },
    onError: (error) => message.error(errorText(error)),
  })

  const confirmCancel = () => {
    modal.confirm({
      title: '取消这个任务？',
      content:
        'pipeline 任务会在当前节点（含一次模型调用）结束后停止；已完成阶段保留在 checkpoint，可继续恢复。下载任务会在当前论文完成后停止。',
      okText: '取消任务',
      okButtonProps: { danger: true },
      cancelText: '返回',
      onOk: () => cancelMutation.mutateAsync(),
    })
  }

  const progressLines = live.lines.length ? live.lines : task?.progress ?? []
  const canCancel = effectiveStatus === 'pending' || effectiveStatus === 'running'
  const canResume = (effectiveStatus === 'failed' || effectiveStatus === 'cancelled') && Boolean(task?.resumable)
  // GAP-27：SSE 终态与详情接口各带一份 errors，合并去重后统一渲染
  const errorItems = mergeTaskErrors(task?.errors, live.done?.errors)
  // GAP-28：只在未结束时提示预期耗时（已完成的任务有真实 duration）
  const durationHint = taskDurationHint(task?.kind, effectiveStatus)

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={760}
      destroyOnClose
      title={
        <div>
          <div style={{ fontSize: 15, fontWeight: 600 }}>
            任务 <span className="pf-mono">{taskId}</span>
          </div>
          <div className="pf-muted" style={{ fontSize: 12, marginTop: 2 }}>
            {task?.kind ?? '—'} · 创建于 {formatTime(task?.created_at)}
          </div>
        </div>
      }
      extra={
        <Space>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            onClick={() => void taskQuery.refetch()}
            loading={taskQuery.isFetching}
          >
            刷新
          </Button>
          <Button
            size="small"
            danger
            icon={<CloseCircleOutlined />}
            disabled={!canCancel}
            loading={cancelMutation.isPending}
            onClick={confirmCancel}
          >
            取消
          </Button>
          <Button
            size="small"
            icon={<RollbackOutlined />}
            disabled={!canResume}
            loading={resumeMutation.isPending}
            onClick={() => resumeMutation.mutate()}
            title={canResume ? '从 checkpoint 继续' : '仅失败且可恢复的 pipeline 任务支持'}
          >
            恢复
          </Button>
        </Space>
      }
    >
      <QueryState
        loading={taskQuery.isLoading}
        error={taskQuery.error}
        onRetry={() => void taskQuery.refetch()}
        skeletonRows={5}
      >
        {task ? (
          <Space direction="vertical" size={14} style={{ width: '100%' }}>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label="状态" span={2}>
                <Space size={8}>
                  <TaskStatusTag status={effectiveStatus} />
                  {live.connected ? <Tag color="processing">SSE 已连接</Tag> : null}
                  {live.error ? <Tag color="orange">{live.error}</Tag> : null}
                </Space>
              </Descriptions.Item>
              <Descriptions.Item label="当前阶段" span={2}>
                {liveStatus?.current_stage || task.stage || '—'}
                {liveStatus?.stage_label_en ? (
                  <span className="pf-muted">（{liveStatus.stage_label_en}）</span>
                ) : null}
              </Descriptions.Item>
              <Descriptions.Item label="开始">{formatTime(task.started_at)}</Descriptions.Item>
              <Descriptions.Item label="结束">{formatTime(task.completed_at)}</Descriptions.Item>
              <Descriptions.Item label="最近心跳">{formatTime(task.heartbeat_at ?? task.last_updated_at)}</Descriptions.Item>
              <Descriptions.Item label="耗时">
                {formatDuration(task.duration)}
              </Descriptions.Item>
              <Descriptions.Item label="可恢复">
                {task.resumable ? '是' : '否'}
              </Descriptions.Item>
              <Descriptions.Item label="进度行">
                {progressLines.length}
              </Descriptions.Item>
              <Descriptions.Item label="恢复自">
                {task.resume_of ?? '—'}
              </Descriptions.Item>
            </Descriptions>

            {liveStatus?.message || task.message ? (
              <Alert
                type={effectiveStatus === 'failed' ? 'error' : 'info'}
                showIcon
                message={liveStatus?.message || task.message}
              />
            ) : null}

            {durationHint ? (
              <Alert
                type="info"
                showIcon
                message={`耗时预期：${durationHint.expectation}`}
                description={durationHint.note}
              />
            ) : null}

            {task.error_message ? (
              <Alert type="error" showIcon message={`失败阶段：${task.failure_stage || task.stage || '未知'}`} description={
                <Space direction="vertical"><span>{task.error_message}</span>
                  {task.recommended_action ? <span>建议：{task.recommended_action}</span> : null}
                  <span>可安全重试：{task.retryable ? '是' : '否'}</span>
                </Space>
              } />
            ) : null}

            {errorItems.length ? (
              <Alert
                type="error"
                showIcon
                message={`任务错误（${errorItems.length} 项）`}
                description={
                  <Space direction="vertical" size={8} style={{ width: '100%' }}>
                    {errorItems.map((item, index) => (
                      <div key={`${item.code}-${index}`}>
                        <Space size={6} align="start" wrap>
                          {item.code ? <Tag color="red">{item.code}</Tag> : null}
                          <span>{item.message}</span>
                        </Space>
                        {item.details ? (
                          <div
                            className="pf-muted pf-mono"
                            style={{ fontSize: 12, marginTop: 2 }}
                          >
                            {JSON.stringify(item.details)}
                          </div>
                        ) : null}
                      </div>
                    ))}
                  </Space>
                }
              />
            ) : null}

            {(effectiveStatus === 'failed' || effectiveStatus === 'cancelled') && task.resumable ? (
              <Alert
                type="warning"
                showIcon
                message="该任务可以从断点恢复"
                description="已完成阶段的进度保存在 checkpoint 中。恢复会创建一个新任务，从上次中断的节点继续，不会重复已完成的阶段。"
                action={
                  <Button
                    size="small"
                    icon={<RollbackOutlined />}
                    loading={resumeMutation.isPending}
                    onClick={() => resumeMutation.mutate()}
                  >
                    从断点恢复
                  </Button>
                }
              />
            ) : null}

            <Tabs
              items={[
                {
                  key: 'progress',
                  label: '实时进度',
                  children: progressLines.length ? (
                    <div
                      ref={logRef}
                      className="pf-mono"
                      style={{
                        maxHeight: 340,
                        overflow: 'auto',
                        background: '#0f172a',
                        color: '#e2e8f0',
                        borderRadius: 8,
                        padding: 12,
                        fontSize: 12,
                        lineHeight: 1.7,
                        whiteSpace: 'pre-wrap',
                      }}
                    >
                      {progressLines.map((line, index) => (
                        <div key={index}>{line}</div>
                      ))}
                    </div>
                  ) : (
                    <Empty
                      className="pf-empty"
                      description={
                        effectiveStatus === 'pending'
                          ? '任务排队中，尚未产生进度'
                          : '暂无进度记录'
                      }
                    />
                  ),
                },
                {
                  key: 'params',
                  label: '输入参数',
                  children: <JsonBlock value={task.params} />,
                },
                {
                  key: 'result',
                  label: '结果摘要',
                  children: (
                    <Space direction="vertical" size={8} style={{ width: '100%' }}>
                      <Typography.Text strong>result_summary</Typography.Text>
                      <JsonBlock value={task.result_summary ?? null} />
                      <Typography.Text strong>result</Typography.Text>
                      <JsonBlock value={task.result ?? null} />
                    </Space>
                  ),
                },
              ]}
            />
          </Space>
        ) : null}
      </QueryState>
    </Drawer>
  )
}
