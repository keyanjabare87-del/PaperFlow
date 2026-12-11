import { ArrowRightOutlined, ReloadOutlined } from '@ant-design/icons'
import { useMutation, useQuery } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Row,
  Skeleton,
  Space,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useNavigate } from 'react-router-dom'

import { dashboardApi } from '../api/dashboard'
import { healthApi } from '../api/health'
import type { DashboardTaskRow, PaperSummary } from '../api/types'
import { QueryState } from '../components/QueryState'
import { TaskStatusTag } from '../components/TaskStatusTag'
import { errorText, formatDuration, formatNumber, formatTime, truncate } from '../lib/format'

export function Dashboard() {
  const navigate = useNavigate()

  const dashboardQuery = useQuery({
    queryKey: ['dashboard'],
    queryFn: ({ signal }) => dashboardApi.get(signal),
    staleTime: 10_000,
    refetchInterval: 30_000,
  })

  const healthQuery = useQuery({
    queryKey: ['health'],
    queryFn: ({ signal }) => healthApi.getHealth(signal),
    staleTime: 20_000,
    refetchInterval: 30_000,
  })

  const preflight = useMutation({ mutationFn: () => healthApi.preflight() })

  const data = dashboardQuery.data
  const health = healthQuery.data
  const papers = data?.papers
  const usage = data?.models.usage
  const taskCounts = data?.tasks.counts ?? {}

  const paperColumns: ColumnsType<PaperSummary> = [
    {
      title: '标题',
      dataIndex: 'title',
      ellipsis: true,
      render: (value: string, row) => (
        <Tooltip title={value}>
          <Typography.Link onClick={() => navigate(`/library?paper=${row.paper_id}`)}>
            {truncate(value, 76) || row.paper_id}
          </Typography.Link>
        </Tooltip>
      ),
    },
    { title: '年份', dataIndex: 'year', width: 76, render: (v?: number | null) => v ?? '—' },
    {
      title: '分类',
      dataIndex: 'category',
      width: 150,
      ellipsis: true,
      render: (v?: string) => v || <span className="pf-muted">未分类</span>,
    },
    {
      title: '索引',
      dataIndex: 'index_status',
      width: 96,
      render: (value?: string) => (
        <Tag color={value === 'indexed' ? 'green' : value === 'failed' ? 'red' : 'gold'}>
          {value || 'pending'}
        </Tag>
      ),
    },
    {
      title: '入库时间',
      dataIndex: 'created_at',
      width: 168,
      render: (value?: string) => <span className="pf-muted">{formatTime(value)}</span>,
    },
  ]

  const taskColumns: ColumnsType<DashboardTaskRow> = [
    {
      title: '任务',
      dataIndex: 'task_id',
      width: 200,
      render: (value: string) => (
        <Typography.Link className="pf-mono" onClick={() => navigate(`/tasks?task=${value}`)}>
          {value}
        </Typography.Link>
      ),
    },
    { title: '类型', dataIndex: 'kind', width: 120 },
    {
      title: '状态',
      dataIndex: 'status',
      width: 96,
      render: (value: string) => <TaskStatusTag status={value} />,
    },
    {
      title: '阶段',
      dataIndex: 'current_stage',
      width: 120,
      render: (value?: string | null) => value || '—',
    },
    {
      title: '耗时',
      dataIndex: 'duration_s',
      width: 88,
      render: (value?: number | null) => formatDuration(value),
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      width: 168,
      render: (value?: string) => <span className="pf-muted">{formatTime(value)}</span>,
    },
  ]

  const failedTasks = (data?.tasks.recent ?? []).filter((task) => task.status === 'failed')

  return (
    <div>
      <div className="pf-page-head">
        <div>
          <h1 className="pf-page-title">研究概览</h1>
          <p className="pf-page-desc">
            数据来自本机 FastAPI 的实时聚合（/api/v1/dashboard）。模型、论文与任务状态均不经过第三方服务。
          </p>
        </div>
        <Space>
          <span className="pf-muted" style={{ fontSize: 12 }}>
            {data ? `生成于 ${formatTime(data.generated_at)}` : ''}
          </span>
          <Button
            icon={<ReloadOutlined />}
            loading={dashboardQuery.isFetching}
            onClick={() => {
              void dashboardQuery.refetch()
              void healthQuery.refetch()
            }}
          >
            刷新
          </Button>
        </Space>
      </div>

      {dashboardQuery.error ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          message="概览接口不可用"
          description={
            <span>
              {errorText(dashboardQuery.error)}
              <br />
              若后端仍是旧进程，重启 FastAPI 后 `/api/v1/dashboard` 才会生效。
            </span>
          }
        />
      ) : null}

      <div className="pf-stat-grid">
        <Card size="small">
          <Statistic
            title="论文总数"
            value={papers?.total ?? 0}
            loading={dashboardQuery.isLoading}
            suffix="篇"
          />
          <div className="pf-muted" style={{ marginTop: 6, fontSize: 12 }}>
            {papers
              ? `已索引 ${papers.indexed} · 待索引 ${papers.pending_index} · 失败 ${papers.failed_index}`
              : '来自 /api/v1/dashboard'}
          </div>
        </Card>
        <Card size="small">
          <Statistic
            title="索引覆盖率"
            value={
              papers && papers.total > 0
                ? Math.round((papers.indexed / papers.total) * 100)
                : 0
            }
            loading={dashboardQuery.isLoading}
            suffix="%"
          />
          <div className="pf-muted" style={{ marginTop: 6, fontSize: 12 }}>
            {papers?.failed_index ? `有 ${papers.failed_index} 篇索引失败，需重建` : '全部完成'}
          </div>
        </Card>
        <Card size="small">
          <Statistic
            title="运行中任务"
            value={data?.tasks.running ?? 0}
            loading={dashboardQuery.isLoading}
            suffix="个"
          />
          <div className="pf-muted" style={{ marginTop: 6, fontSize: 12 }}>
            待执行 {data?.tasks.pending ?? 0} · 已完成 {taskCounts.completed ?? 0} · 失败{' '}
            {taskCounts.failed ?? 0}
          </div>
        </Card>
        <Card size="small">
          <Statistic
            title="模型调用"
            value={usage?.model_call_count ?? 0}
            loading={dashboardQuery.isLoading}
            suffix="次"
          />
          <div className="pf-muted" style={{ marginTop: 6, fontSize: 12 }}>
            输入 {formatNumber(usage?.input_tokens)} tok · 输出{' '}
            {formatNumber(usage?.output_tokens)} tok
          </div>
        </Card>
      </div>

      <Row gutter={[16, 16]} className="pf-section-gap">
        <Col xs={24} xl={12}>
          <Card
            title="系统状态"
            size="small"
            extra={
              <Tag color={health?.status === 'ok' ? 'green' : 'orange'}>
                {health?.status ?? 'unknown'}
              </Tag>
            }
          >
            {healthQuery.isLoading ? (
              <Skeleton active paragraph={{ rows: 4 }} />
            ) : healthQuery.error ? (
              <Alert type="error" showIcon message={errorText(healthQuery.error)} />
            ) : (
              <Descriptions size="small" column={1} bordered>
                <Descriptions.Item label="Ollama">
                  <Tag color={health?.ollama === 'up' ? 'green' : 'red'}>
                    {health?.ollama ?? 'unknown'}
                  </Tag>
                </Descriptions.Item>
                <Descriptions.Item label="默认模型">
                  {data?.models.default.model
                    ? `${data.models.default.provider} / ${data.models.default.model}`
                    : health?.models?.default.model
                      ? `${health.models.default.provider} / ${health.models.default.model}`
                      : '未设置'}
                </Descriptions.Item>
                <Descriptions.Item label="本地优先 / 自动切云">
                  {(data?.models.local_first ?? health?.models?.local_first) ? '是' : '否'} /{' '}
                  {(data?.models.cloud_auto_switch ?? health?.models?.cloud_auto_switch)
                    ? '是'
                    : '否'}
                </Descriptions.Item>
                <Descriptions.Item label="鉴权模式">
                  {health?.config.auth === 'api_key' ? 'X-API-Key 已启用' : '本机开放（未设 Key）'}
                </Descriptions.Item>
                <Descriptions.Item label="任务并发">
                  {health?.config.task_workers ?? '—'} 线程 · 队列上限{' '}
                  {health?.config.task_queue_max ?? '—'}
                </Descriptions.Item>
              </Descriptions>
            )}
          </Card>
        </Col>

        <Col xs={24} xl={12}>
          <Card
            title="模型可用性"
            size="small"
            extra={
              preflight.data ? (
                <Tag color="green">可推理</Tag>
              ) : preflight.error ? (
                <Tag color="red">检测失败</Tag>
              ) : (
                <Tag>未检测</Tag>
              )
            }
          >
            <Space direction="vertical" size={10} style={{ width: '100%' }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                检测会触发一次真实的 1-token 本地推理，用于确认模型已加载；不调用云端。
              </Typography.Text>
              <Space>
                <Button
                  onClick={() => preflight.mutate()}
                  loading={preflight.isPending}
                  type="primary"
                  ghost
                >
                  检测模型（1 token）
                </Button>
                <Button onClick={() => navigate('/models')} type="link">
                  管理模型 <ArrowRightOutlined />
                </Button>
              </Space>
              {preflight.error ? (
                <Alert type="error" showIcon message={errorText(preflight.error)} />
              ) : null}
              {preflight.data ? (
                <Alert
                  type="success"
                  showIcon
                  message="模型已就绪"
                  description={`/llm/preflight → ${preflight.data.llm}`}
                />
              ) : null}
              {papers && Object.keys(papers.by_category).length ? (
                <div>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    分类分布
                  </Typography.Text>
                  <div style={{ marginTop: 4 }}>
                    {Object.entries(papers.by_category).map(([name, count]) => (
                      <Tag key={name}>
                        {name} {count}
                      </Tag>
                    ))}
                  </div>
                </div>
              ) : null}
            </Space>
          </Card>
        </Col>
      </Row>

      {failedTasks.length ? (
        <Card
          className="pf-section-gap"
          size="small"
          title={`最近失败任务（${failedTasks.length}）`}
          extra={
            <Button type="link" size="small" onClick={() => navigate('/tasks?status=failed')}>
              任务中心
            </Button>
          }
        >
          <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 8 }}
            message="失败任务保留错误原因；pipeline 任务可能支持从 checkpoint 恢复。"
          />
          <Table
            rowKey="task_id"
            size="small"
            pagination={false}
            dataSource={failedTasks}
            columns={[
              {
                title: '任务',
                dataIndex: 'task_id',
                width: 210,
                render: (value: string) => (
                  <Typography.Link
                    className="pf-mono"
                    onClick={() => navigate(`/tasks?task=${value}`)}
                  >
                    {value}
                  </Typography.Link>
                ),
              },
              { title: '类型', dataIndex: 'kind', width: 120 },
              {
                title: '原因',
                dataIndex: 'error_message',
                render: (value: string) => (
                  <span className="pf-danger">{truncate(value, 100) || '—'}</span>
                ),
              },
              {
                title: '时间',
                dataIndex: 'created_at',
                width: 168,
                render: (value: string) => <span className="pf-muted">{formatTime(value)}</span>,
              },
            ]}
          />
        </Card>
      ) : null}

      <Card
        className="pf-section-gap"
        title="最近任务"
        size="small"
        extra={
          <Button type="link" size="small" onClick={() => navigate('/tasks')}>
            全部任务 <ArrowRightOutlined />
          </Button>
        }
      >
        <QueryState
          loading={dashboardQuery.isLoading}
          error={dashboardQuery.error}
          empty={Boolean(data && data.tasks.recent.length === 0)}
          emptyText="暂无任务。提交检索/下载或流水线后，这里会显示真实状态。"
          onRetry={() => void dashboardQuery.refetch()}
        >
          <Table
            rowKey="task_id"
            size="small"
            columns={taskColumns}
            dataSource={data?.tasks.recent ?? []}
            pagination={false}
            scroll={{ x: 900 }}
          />
        </QueryState>
      </Card>

      <Card
        className="pf-section-gap"
        title="最近入库"
        size="small"
        extra={
          <Button type="link" size="small" onClick={() => navigate('/library')}>
            文献库 <ArrowRightOutlined />
          </Button>
        }
      >
        <QueryState
          loading={dashboardQuery.isLoading}
          error={dashboardQuery.error}
          empty={Boolean(data && data.recent_papers.length === 0)}
          emptyText="文献库为空。可以通过论文发现检索入库，或导入本地 PDF。"
          onRetry={() => void dashboardQuery.refetch()}
        >
          <Table
            rowKey="paper_id"
            size="small"
            columns={paperColumns}
            dataSource={data?.recent_papers ?? []}
            pagination={false}
            scroll={{ x: 820 }}
          />
        </QueryState>
      </Card>
    </div>
  )
}
