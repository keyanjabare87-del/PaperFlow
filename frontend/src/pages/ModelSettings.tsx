import {
  ApiOutlined,
  CheckCircleOutlined,
  DeleteOutlined,
  EditOutlined,
  PlusOutlined,
  ReloadOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  App,
  Button,
  Card,
  Descriptions,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useState } from 'react'

import { modelsApi } from '../api/models'
import type { ModelConfigView, ModelUsageRow } from '../api/types'
import { ModelFormModal } from '../components/ModelFormModal'
import { PageHeader } from '../components/PageHeader'
import { QueryState } from '../components/QueryState'
import { errorText, formatNumber, formatTime } from '../lib/format'

const STATUS_TAG: Record<string, { color: string; text: string }> = {
  ok: { color: 'green', text: '可用' },
  unreachable: { color: 'red', text: '不可达' },
  unknown: { color: 'default', text: '未测试' },
}

export function ModelSettings() {
  const { message, modal } = App.useApp()
  const queryClient = useQueryClient()
  const [formOpen, setFormOpen] = useState(false)
  const [editing, setEditing] = useState<ModelConfigView | null>(null)

  const modelsQuery = useQuery({
    queryKey: ['models'],
    queryFn: ({ signal }) => modelsApi.list({}, signal),
    staleTime: 15_000,
  })

  const effectiveQuery = useQuery({
    queryKey: ['models', 'effective'],
    queryFn: ({ signal }) => modelsApi.effective(signal),
    staleTime: 15_000,
  })

  const embeddingQuery = useQuery({
    queryKey: ['models', 'embedding'],
    queryFn: ({ signal }) => modelsApi.embeddingStatus(signal),
    staleTime: 60_000,
  })

  const usageQuery = useQuery({
    queryKey: ['models', 'usage'],
    queryFn: ({ signal }) => modelsApi.usage(20, signal),
    staleTime: 20_000,
  })

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['models'] })
    void queryClient.invalidateQueries({ queryKey: ['health'] })
    void queryClient.invalidateQueries({ queryKey: ['dashboard'] })
  }

  const testMutation = useMutation({
    mutationFn: (id: string) => modelsApi.test(id),
    onSuccess: (result) => {
      if (result.ok) {
        message.success(
          `连接成功：${result.provider} / ${result.model}` +
            (result.latency_ms == null ? '' : `（${result.latency_ms}ms）`),
        )
      } else {
        message.warning(`连接失败：${result.note || result.status}`)
      }
      invalidate()
    },
    onError: (error) => message.error(errorText(error)),
  })

  const toggleMutation = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      enabled ? modelsApi.enable(id) : modelsApi.disable(id),
    onSuccess: (_, vars) => {
      message.success(vars.enabled ? '已启用' : '已禁用')
      invalidate()
    },
    onError: (error) => message.error(errorText(error)),
  })

  const defaultMutation = useMutation({
    mutationFn: (id: string) => modelsApi.setDefault(id),
    onSuccess: (model) => {
      message.success(`默认模型已切换为 ${model.display_name}`)
      invalidate()
    },
    onError: (error) => message.error(errorText(error)),
  })

  const deleteMutation = useMutation({
    mutationFn: (id: string) => modelsApi.remove(id),
    onSuccess: () => {
      message.success('配置已删除（密文一并清除）')
      invalidate()
    },
    onError: (error) => message.error(errorText(error)),
  })

  const bindMutation = useMutation({
    mutationFn: ({ taskType, configId }: { taskType: string; configId: string | null }) =>
      modelsApi.bindTask(taskType, configId),
    onSuccess: () => {
      message.success('任务级模型绑定已更新')
      invalidate()
    },
    onError: (error) => message.error(errorText(error)),
  })

  const embeddingMutation = useMutation({
    mutationFn: () => modelsApi.ensureEmbeddingMetadata(),
    onSuccess: () => {
      message.success('集合元数据已补齐')
      void queryClient.invalidateQueries({ queryKey: ['models', 'embedding'] })
    },
    onError: (error) => message.error(errorText(error)),
  })

  const models = modelsQuery.data?.items ?? []
  const providers = modelsQuery.data?.providers ?? []
  const chatModels = models.filter((item) => item.kind === 'chat' && item.enabled)

  const confirmDelete = (model: ModelConfigView) => {
    modal.confirm({
      title: `删除模型配置「${model.display_name}」？`,
      content:
        '会删除该配置及加密保存的 API Key。正在运行的任务不受影响（已加载的客户端继续用旧配置），但新请求将不再使用它。默认模型与最后一个对话模型不可删除。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: () => deleteMutation.mutateAsync(model.id),
    })
  }

  const columns: ColumnsType<ModelConfigView> = [
    {
      title: '模型',
      dataIndex: 'display_name',
      render: (value: string, row) => (
        <div>
          <Typography.Text strong>{value}</Typography.Text>
          <div className="pf-muted pf-mono" style={{ fontSize: 11 }}>
            {row.model_name}
          </div>
        </div>
      ),
    },
    {
      title: '供应商',
      dataIndex: 'provider',
      width: 130,
      render: (value: string) => {
        const info = providers.find((item) => item.provider === value)
        return (
          <span>
            {info?.label ?? value}
            {info?.local ? (
              <Tag color="green" style={{ marginLeft: 6 }}>
                本地
              </Tag>
            ) : null}
          </span>
        )
      },
    },
    {
      title: '用途',
      dataIndex: 'kind',
      width: 90,
      render: (value: string) => (value === 'chat' ? '对话' : '向量'),
    },
    {
      title: '状态',
      key: 'status',
      width: 150,
      render: (_, row) => (
        <Space size={4} wrap>
          {row.is_default ? <Tag color="blue">默认</Tag> : null}
          {row.enabled ? <Tag color="green">启用</Tag> : <Tag>停用</Tag>}
        </Space>
      ),
    },
    {
      title: '凭证',
      key: 'key',
      width: 130,
      render: (_, row) =>
        row.has_key ? (
          <span className="pf-mono" style={{ fontSize: 12 }}>
            {row.key_hint || '已加密'}
          </span>
        ) : (
          <span className="pf-muted">无需 / 未设置</span>
        ),
    },
    {
      title: '连接',
      key: 'health',
      width: 130,
      render: (_, row) => {
        const meta = STATUS_TAG[row.last_status] ?? STATUS_TAG.unknown
        return (
          <Tooltip title={row.last_checked ? `最近检测：${formatTime(row.last_checked)}` : '尚未测试'}>
            <Tag color={meta.color}>{meta.text}</Tag>
          </Tooltip>
        )
      },
    },
    {
      title: '最近调用',
      key: 'last_call',
      width: 150,
      render: (_, row) => {
        const usage = usageQuery.data?.totals.by_config?.[row.id]
        return usage ? (
          <span style={{ fontSize: 12 }}>
            {usage.calls} 次 · {formatNumber(usage.input_tokens + usage.output_tokens)} tok
          </span>
        ) : (
          <span className="pf-muted">—</span>
        )
      },
    },
    {
      title: '操作',
      key: 'actions',
      width: 260,
      fixed: 'right',
      render: (_, row) => (
        <Space size={2} wrap>
          <Button
            size="small"
            type="link"
            icon={<ThunderboltOutlined />}
            loading={testMutation.isPending && testMutation.variables === row.id}
            onClick={() => testMutation.mutate(row.id)}
          >
            测试
          </Button>
          <Button size="small" type="link" icon={<EditOutlined />} onClick={() => {
            setEditing(row)
            setFormOpen(true)
          }}>
            编辑
          </Button>
          <Button
            size="small"
            type="link"
            disabled={row.is_default}
            onClick={() => toggleMutation.mutate({ id: row.id, enabled: !row.enabled })}
          >
            {row.enabled ? '停用' : '启用'}
          </Button>
          <Button
            size="small"
            type="link"
            disabled={row.is_default || !row.enabled || row.kind !== 'chat'}
            onClick={() => defaultMutation.mutate(row.id)}
          >
            设默认
          </Button>
          <Button
            size="small"
            type="link"
            danger
            icon={<DeleteOutlined />}
            disabled={row.is_default}
            onClick={() => confirmDelete(row)}
          />
        </Space>
      ),
    },
  ]

  const usageColumns: ColumnsType<ModelUsageRow> = [
    {
      title: '时间',
      dataIndex: 'ts',
      width: 170,
      render: (value: string) => <span className="pf-muted">{formatTime(value)}</span>,
    },
    { title: '任务', dataIndex: 'task_type', width: 100 },
    {
      title: '模型',
      key: 'model',
      render: (_, row) => `${row.provider} / ${row.model}`,
    },
    {
      title: 'Token（入/出）',
      key: 'tokens',
      width: 130,
      render: (_, row) =>
        row.input_tokens == null && row.output_tokens == null
          ? '—'
          : `${row.input_tokens ?? '—'} / ${row.output_tokens ?? '—'}`,
    },
    {
      title: '耗时',
      dataIndex: 'duration_s',
      width: 90,
      render: (value: number | null) => (value == null ? '—' : `${value.toFixed(1)}s`),
    },
    {
      title: '缓存 / 错误',
      key: 'flags',
      width: 110,
      render: (_, row) => (
        <Space size={4}>
          {row.cache_hit ? <Tag color="cyan">缓存</Tag> : null}
          {row.error ? <Tag color="red">错误</Tag> : null}
          {!row.cache_hit && !row.error ? <span className="pf-muted">—</span> : null}
        </Space>
      ),
    },
  ]

  const embedding = embeddingQuery.data

  return (
    <div>
      <PageHeader
        title="模型设置"
        description="本地优先的多模型配置。默认使用 qwen3:4b；云端模型只有在你显式设为默认或绑定任务后才会被调用，不存在自动降级。"
        extra={
          <Space>
            <Button
              icon={<ReloadOutlined />}
              loading={modelsQuery.isFetching}
              onClick={() => {
                void modelsQuery.refetch()
                void effectiveQuery.refetch()
                void embeddingQuery.refetch()
                void usageQuery.refetch()
              }}
            >
              刷新
            </Button>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => {
                setEditing(null)
                setFormOpen(true)
              }}
            >
              新增模型
            </Button>
          </Space>
        }
      />

      <Alert
        style={{ marginBottom: 16 }}
        type="info"
        showIcon
        icon={<ApiOutlined />}
        message="API Key 安全"
        description={
          <span style={{ fontSize: 12 }}>
            凭证由后端加密保存（Windows 走 DPAPI），接口只返回掩码，前端不存储、不写入构建产物、不记录到日志。
            {modelsQuery.data ? `当前加密后端：${modelsQuery.data.stats.crypto_backend}` : null}
          </span>
        }
      />

      <Card title="模型配置" size="small" extra={<span className="pf-muted">{models.length} 个配置</span>}>
        <QueryState
          loading={modelsQuery.isLoading}
          error={modelsQuery.error}
          empty={models.length === 0}
          emptyText="还没有模型配置"
          onRetry={() => void modelsQuery.refetch()}
        >
          <Table
            rowKey="id"
            size="small"
            columns={columns}
            dataSource={models}
            pagination={false}
            scroll={{ x: 1240 }}
          />
        </QueryState>
      </Card>

      <Card
        className="pf-section-gap"
        size="small"
        title="任务级模型绑定"
        extra={<span className="pf-muted">优先级：请求指定 &gt; 任务绑定 &gt; 全局默认</span>}
      >
        <QueryState
          loading={effectiveQuery.isLoading}
          error={effectiveQuery.error}
          onRetry={() => void effectiveQuery.refetch()}
        >
          <Table
            rowKey="task_type"
            size="small"
            pagination={false}
            dataSource={Object.values(effectiveQuery.data?.tasks ?? {})}
            columns={[
              { title: '任务', dataIndex: 'label', width: 180 },
              {
                title: '绑定模型',
                key: 'binding',
                render: (_, row) => (
                  <Space>
                    <select
                      className="pf-native-select"
                      value={row.config_id ?? ''}
                      onChange={(event) =>
                        bindMutation.mutate({
                          taskType: row.task_type,
                          configId: event.target.value || null,
                        })
                      }
                    >
                      <option value="">跟随全局默认</option>
                      {chatModels.map((model) => (
                        <option key={model.id} value={model.id}>
                          {model.display_name}（{model.model_name}）
                        </option>
                      ))}
                    </select>
                    <Tag color={row.source === 'binding' ? 'blue' : 'default'}>
                      {row.source === 'binding' ? '已绑定' : '默认'}
                    </Tag>
                  </Space>
                ),
              },
              {
                title: '实际生效',
                key: 'resolved',
                render: (_, row) =>
                  row.resolved ? (
                    <span>
                      {row.resolved.provider} / {row.resolved.model_name}
                    </span>
                  ) : (
                    <Tag color="red">无可用模型</Tag>
                  ),
              },
            ]}
          />
        </QueryState>
      </Card>

      <Card className="pf-section-gap" size="small" title="向量嵌入（与对话模型解耦）">
        <QueryState
          loading={embeddingQuery.isLoading}
          error={embeddingQuery.error}
          onRetry={() => void embeddingQuery.refetch()}
        >
          {embedding ? (
            <Space direction="vertical" size={10} style={{ width: '100%' }}>
              <Descriptions size="small" column={2} bordered>
                <Descriptions.Item label="集合">{embedding.collection}</Descriptions.Item>
                <Descriptions.Item label="向量数">
                  {formatNumber(embedding.vectors)}
                </Descriptions.Item>
                <Descriptions.Item label="当前模型">
                  {embedding.current_model}（{embedding.current_dim ?? '—'} 维）
                </Descriptions.Item>
                <Descriptions.Item label="集合记录">
                  {embedding.recorded_model || '未记录'}（{embedding.recorded_dim ?? '—'} 维）
                </Descriptions.Item>
                <Descriptions.Item label="一致性" span={2}>
                  {embedding.needs_reindex ? (
                    <Tag color="orange">需要重建索引</Tag>
                  ) : (
                    <Tag color="green" icon={<CheckCircleOutlined />}>
                      一致
                    </Tag>
                  )}
                  <span className="pf-muted" style={{ marginLeft: 8 }}>
                    {(embedding.reasons ?? []).join('；')}
                  </span>
                </Descriptions.Item>
              </Descriptions>
              <Space>
                <Button
                  size="small"
                  onClick={() => embeddingMutation.mutate()}
                  loading={embeddingMutation.isPending}
                >
                  补齐集合元数据
                </Button>
                <span className="pf-muted" style={{ fontSize: 12 }}>
                  只写模型名/维度，不重建、不清空向量。切换 embedding 模型后需逐篇重建索引。
                </span>
              </Space>
            </Space>
          ) : null}
        </QueryState>
      </Card>

      <Card
        className="pf-section-gap"
        size="small"
        title="最近模型调用"
        extra={<span className="pf-muted">缺失 usage 的调用显示为 —（不估算）</span>}
      >
        <QueryState
          loading={usageQuery.isLoading}
          error={usageQuery.error}
          empty={Boolean(usageQuery.data && usageQuery.data.recent.length === 0)}
          emptyText="本次进程尚无模型调用记录（用量账本为进程内统计）"
          onRetry={() => void usageQuery.refetch()}
        >
          <Table
            rowKey={(row) => `${row.ts}-${row.task_id}-${row.model}`}
            size="small"
            columns={usageColumns}
            dataSource={usageQuery.data?.recent ?? []}
            pagination={false}
            scroll={{ x: 780 }}
          />
        </QueryState>
      </Card>

      <ModelFormModal
        open={formOpen}
        editing={editing}
        providers={providers}
        onClose={() => setFormOpen(false)}
        onSaved={invalidate}
      />
    </div>
  )
}
