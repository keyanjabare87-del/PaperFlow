import { KeyOutlined, ReloadOutlined } from '@ant-design/icons'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  App,
  Button,
  Card,
  Col,
  Descriptions,
  Input,
  Row,
  Space,
  Tag,
  Typography,
} from 'antd'
import { useState } from 'react'

import { ACCESS_KEY_STORAGE, hasAccessKey, setAccessKey } from '../api/client'
import { healthApi } from '../api/health'
import { modelsApi } from '../api/models'
import { PageHeader } from '../components/PageHeader'
import { QueryState } from '../components/QueryState'
import { errorText, formatTime } from '../lib/format'

export function SystemSettings() {
  const { message } = App.useApp()
  const queryClient = useQueryClient()
  const [keyInput, setKeyInput] = useState('')
  const [keyPresent, setKeyPresent] = useState(() => hasAccessKey())

  const healthQuery = useQuery({
    queryKey: ['health'],
    queryFn: ({ signal }) => healthApi.getHealth(signal),
    staleTime: 15_000,
  })

  const embeddingQuery = useQuery({
    queryKey: ['models', 'embedding'],
    queryFn: ({ signal }) => modelsApi.embeddingStatus(signal),
    staleTime: 60_000,
  })

  const health = healthQuery.data

  return (
    <div>
      <PageHeader
        title="系统设置"
        description="运行参数与诊断入口。这里不提供数据库、向量库或模型的直接写操作——所有维护动作都通过受控 API 完成。"
        extra={
          <Button
            icon={<ReloadOutlined />}
            loading={healthQuery.isFetching}
            onClick={() => {
              void healthQuery.refetch()
              void embeddingQuery.refetch()
            }}
          >
            刷新
          </Button>
        }
      />

      <QueryState
        loading={healthQuery.isLoading}
        error={healthQuery.error}
        onRetry={() => void healthQuery.refetch()}
      >
        {health ? (
          <Row gutter={[16, 16]}>
            <Col xs={24} xl={14}>
              <Card size="small" title="运行环境">
                <Descriptions size="small" column={1} bordered>
                  <Descriptions.Item label="服务状态">
                    <Tag color={health.status === 'ok' ? 'green' : 'orange'}>{health.status}</Tag>
                  </Descriptions.Item>
                  <Descriptions.Item label="监听地址">
                    <span className="pf-mono">
                      {health.config.host}:{health.config.port}
                    </span>
                  </Descriptions.Item>
                  <Descriptions.Item label="鉴权">
                    {health.config.auth === 'api_key' ? (
                      <Tag color="blue">X-API-Key 已启用</Tag>
                    ) : (
                      <Tag>本机开放（未设置 Key）</Tag>
                    )}
                  </Descriptions.Item>
                  <Descriptions.Item label="Ollama">
                    <Tag color={health.ollama === 'up' ? 'green' : 'red'}>{health.ollama}</Tag>
                    {health.ollama_hint ? (
                      <span className="pf-muted" style={{ marginLeft: 8 }}>
                        {health.ollama_hint}
                      </span>
                    ) : null}
                  </Descriptions.Item>
                  <Descriptions.Item label="默认模型">
                    {health.models?.default.model
                      ? `${health.models.default.provider} / ${health.models.default.model}`
                      : '—'}
                  </Descriptions.Item>
                  <Descriptions.Item label="任务并发">
                    {health.config.task_workers} 线程 · 队列上限 {health.config.task_queue_max}
                  </Descriptions.Item>
                  <Descriptions.Item label="检索 / 问答超时">
                    {health.config.search_timeout ?? '—'}s / {health.config.qa_timeout ?? '—'}s
                  </Descriptions.Item>
                  <Descriptions.Item label="本地优先 / 自动切云">
                    {health.models?.local_first ? '是' : '未知'} /{' '}
                    {health.models?.cloud_auto_switch ? '是' : '否'}
                  </Descriptions.Item>
                </Descriptions>
              </Card>
            </Col>

            <Col xs={24} xl={10}>
              <Card size="small" title="访问密钥（仅当前标签页）">
                <Space direction="vertical" size={10} style={{ width: '100%' }}>
                  <Alert
                    type="info"
                    showIcon
                    message={
                      health.config.auth === 'api_key'
                        ? '后端已开启 X-API-Key 鉴权，需要在上方填写访问 Key。'
                        : '后端当前未开启鉴权；填写的值会随请求发送，但服务端不校验。'
                    }
                    description="访问 Key 只保存在 sessionStorage，关闭标签页即失效。模型供应商的 API Key 不在此处填写。"
                  />
                  <Input.Password
                    prefix={<KeyOutlined />}
                    placeholder={keyPresent ? '已保存访问 Key（重新输入可覆盖）' : '输入 X-API-Key'}
                    value={keyInput}
                    onChange={(event) => setKeyInput(event.target.value)}
                    autoComplete="off"
                  />
                  <Space>
                    <Button
                      type="primary"
                      onClick={() => {
                        setAccessKey(keyInput)
                        setKeyPresent(Boolean(keyInput.trim()))
                        setKeyInput('')
                        message.success(keyInput.trim() ? '访问 Key 已保存到当前标签页' : '访问 Key 已清除')
                        void queryClient.invalidateQueries()
                      }}
                    >
                      保存
                    </Button>
                    <Button
                      onClick={() => {
                        sessionStorage.removeItem(ACCESS_KEY_STORAGE)
                        setAccessKey(null)
                        setKeyPresent(false)
                        setKeyInput('')
                        message.success('访问 Key 已清除')
                        void queryClient.invalidateQueries()
                      }}
                    >
                      清除
                    </Button>
                  </Space>
                  <div className="pf-muted" style={{ fontSize: 12 }}>
                    {keyPresent ? '当前标签页已设置访问 Key。' : '当前标签页未设置访问 Key。'}
                  </div>
                </Space>
              </Card>

              <Card className="pf-section-gap" size="small" title="向量索引">
                <QueryState
                  loading={embeddingQuery.isLoading}
                  error={embeddingQuery.error}
                  onRetry={() => void embeddingQuery.refetch()}
                >
                  {embeddingQuery.data ? (
                    <Descriptions size="small" column={1} bordered>
                      <Descriptions.Item label="集合">
                        {embeddingQuery.data.collection}
                      </Descriptions.Item>
                      <Descriptions.Item label="向量数">
                        {embeddingQuery.data.vectors}
                      </Descriptions.Item>
                      <Descriptions.Item label="模型 / 维度">
                        {embeddingQuery.data.current_model} /{' '}
                        {embeddingQuery.data.current_dim ?? '—'}
                      </Descriptions.Item>
                      <Descriptions.Item label="一致性">
                        {embeddingQuery.data.needs_reindex ? (
                          <Tag color="orange">需要重建</Tag>
                        ) : (
                          <Tag color="green">一致</Tag>
                        )}
                      </Descriptions.Item>
                    </Descriptions>
                  ) : null}
                </QueryState>
              </Card>
            </Col>

            <Col span={24}>
              <Card size="small" title="诊断与维护">
                <Space direction="vertical" size={8} style={{ width: '100%' }}>
                  <Typography.Text>
                    索引一致性检查（只读，人工执行）：在项目根目录运行
                  </Typography.Text>
                  <pre className="pf-code-block">
                    {'python tools/check_index_consistency.py'}
                  </pre>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    该工具只报告 Registry 与 Chroma 的差异（缺向量 / 孤儿分块 / 重复分块），
                    不会自动删除任何数据。需要修复时在文献库对单篇执行“重建索引”。
                  </Typography.Text>
                  <div className="pf-muted" style={{ fontSize: 12 }}>
                    健康检查时间：{formatTime(healthQuery.dataUpdatedAt ? new Date(healthQuery.dataUpdatedAt).toISOString() : null)}
                  </div>
                </Space>
              </Card>
            </Col>
          </Row>
        ) : (
          <Alert type="error" showIcon message={errorText(healthQuery.error)} />
        )}
      </QueryState>
    </div>
  )
}
