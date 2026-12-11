import {
  ClearOutlined,
  CloudUploadOutlined,
  SendOutlined,
  StopOutlined,
} from '@ant-design/icons'
import { useMutation, useQuery } from '@tanstack/react-query'
import {
  Alert,
  App,
  Button,
  Card,
  Col,
  Collapse,
  Empty,
  Input,
  Row,
  Select,
  Space,
  Spin,
  Switch,
  Tabs,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import { useEffect, useMemo, useRef, useState } from 'react'

import { agentApi } from '../api/agent'
import { modelsApi } from '../api/models'
import { papersApi } from '../api/papers'
import { qaApi } from '../api/qa'
import { tasksApi } from '../api/tasks'
import type { AgentStep, ModelConfigView, QaData, TaskSummary } from '../api/types'
import { Markdown } from '../components/Markdown'
import { PageHeader } from '../components/PageHeader'
import { QueryState } from '../components/QueryState'
import { errorText, formatTime, truncate } from '../lib/format'

const CHAT_STORAGE_KEY = 'paperflow_chat_session_v1'
const MAX_HISTORY = 30

interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  qa?: QaData
  error?: string
  stopped?: boolean
  ts: number
}

function loadMessages(): ChatMessage[] {
  try {
    const raw = localStorage.getItem(CHAT_STORAGE_KEY)
    if (!raw) return []
    const parsed = JSON.parse(raw) as ChatMessage[]
    return Array.isArray(parsed) ? parsed.slice(-MAX_HISTORY) : []
  } catch {
    return []
  }
}

function newId(): string {
  return `${Date.now()}-${Math.random().toString(16).slice(2, 8)}`
}

function isCloud(model?: ModelConfigView | null): boolean {
  return Boolean(model && model.provider !== 'ollama')
}

/** 引用块：论文名 + 页码 + 原文，全部来自后端校验后的 citations。 */
function Citations({ qa }: { qa: QaData }) {
  if (!qa.citations.length && !qa.evidence.length) {
    return (
      <Alert
        style={{ marginTop: 8 }}
        type="warning"
        showIcon
        message="没有可展示的引用"
        description={qa.reason || '本次回答未包含通过校验的原文引用。'}
      />
    )
  }
  return (
    <div style={{ marginTop: 10 }}>
      <Typography.Text strong style={{ fontSize: 13 }}>
        引用（{qa.citations.length}）
      </Typography.Text>
      <div style={{ marginTop: 6 }}>
        {qa.citations.map((citation, index) => (
          <div key={index} className="pf-citation">
            <div className="pf-citation-head">
              <span className="pf-citation-index">[{index + 1}]</span>
              <span>{citation.title || citation.paper_id}</span>
              {citation.page != null ? <Tag>p.{citation.page}</Tag> : null}
              <Tag color={citation.exact ? 'green' : 'orange'}>
                {citation.exact ? '原文精确匹配' : '归一化匹配'}
              </Tag>
            </div>
            <blockquote className="pf-quote">{citation.quote}</blockquote>
          </div>
        ))}
      </div>
      {qa.evidence.length ? (
        <Collapse
          size="small"
          style={{ marginTop: 8 }}
          items={[
            {
              key: 'evidence',
              label: `检索证据（${qa.evidence.length} 段）`,
              children: (
                <div>
                  {qa.evidence.map((item) => (
                    <div key={item.evidence_id} className="pf-evidence">
                      <div className="pf-muted" style={{ fontSize: 12 }}>
                        <span className="pf-mono">{item.evidence_id}</span> ·{' '}
                        {item.title || item.paper_id} · p.{item.page ?? '—'} · score{' '}
                        {item.score.toFixed(3)}
                      </div>
                      <div style={{ fontSize: 13, marginTop: 2 }}>{item.excerpt}</div>
                    </div>
                  ))}
                </div>
              ),
            },
          ]}
        />
      ) : null}
    </div>
  )
}

export function Assistant() {
  const { message, modal } = App.useApp()

  const [messages, setMessages] = useState<ChatMessage[]>(() => loadMessages())
  const [input, setInput] = useState('')
  const [scopePaperId, setScopePaperId] = useState<string | undefined>()
  const [modelId, setModelId] = useState<string | undefined>()
  const [busy, setBusy] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)

  /* ------------------------------ Agent 对话 ------------------------------ */
  const [agentMessages, setAgentMessages] = useState<
    Array<{ id: string; role: 'user' | 'agent'; content: string; steps?: AgentStep[] }>
  >([])
  const [agentInput, setAgentInput] = useState('')
  const [agentSession, setAgentSession] = useState<string | undefined>()
  const [agentBusy, setAgentBusy] = useState(false)
  const agentAbortRef = useRef<AbortController | null>(null)

  /* ------------------------------ 比较任务 ------------------------------ */
  const [compareIds, setCompareIds] = useState<string[]>([])
  const [compareUseLlm, setCompareUseLlm] = useState(true)
  const [compareTaskId, setCompareTaskId] = useState<string | null>(null)

  const modelsQuery = useQuery({
    queryKey: ['models'],
    queryFn: ({ signal }) => modelsApi.list({ kind: 'chat', enabled_only: true }, signal),
    staleTime: 30_000,
  })

  const agentToolsQuery = useQuery({
    queryKey: ['agent', 'tools'],
    queryFn: ({ signal }) => agentApi.tools(signal),
    staleTime: 300_000,
  })

  const papersQuery = useQuery({
    queryKey: ['papers', 'assistant'],
    queryFn: ({ signal }) => papersApi.list({ page: 1, page_size: 100 }, signal),
    staleTime: 30_000,
  })

  const chatModels = modelsQuery.data?.items ?? []
  const effectiveModel = useMemo(() => {
    if (modelId) return chatModels.find((item) => item.id === modelId) ?? null
    return chatModels.find((item) => item.is_default) ?? chatModels[0] ?? null
  }, [chatModels, modelId])

  useEffect(() => {
    localStorage.setItem(CHAT_STORAGE_KEY, JSON.stringify(messages.slice(-MAX_HISTORY)))
  }, [messages])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [messages.length, busy])

  const paperOptions = useMemo(
    () =>
      (papersQuery.data?.items ?? []).map((paper) => ({
        value: paper.paper_id,
        label: `${paper.year ?? '—'} · ${truncate(paper.title, 60)}`,
      })),
    [papersQuery.data],
  )

  const ask = async () => {
    const question = input.trim()
    if (!question || busy) return
    const userMessage: ChatMessage = {
      id: newId(),
      role: 'user',
      content: question,
      ts: Date.now(),
    }
    setMessages((prev) => [...prev, userMessage])
    setInput('')
    setBusy(true)

    const controller = new AbortController()
    abortRef.current = controller
    try {
      const data = await qaApi.ask(
        {
          question,
          paper_id: scopePaperId,
          top_k: 6,
          model_config_id: modelId,
        },
        controller.signal,
      )
      setMessages((prev) => [
        ...prev,
        {
          id: newId(),
          role: 'assistant',
          content: data.answer,
          qa: data,
          ts: Date.now(),
        },
      ])
    } catch (error) {
      const aborted = error instanceof Error && error.message.includes('取消')
      setMessages((prev) => [
        ...prev,
        {
          id: newId(),
          role: 'assistant',
          content: aborted ? '已停止等待回答。' : '',
          error: aborted
            ? undefined
            : errorText(error),
          stopped: aborted,
          ts: Date.now(),
        },
      ])
    } finally {
      setBusy(false)
      abortRef.current = null
    }
  }

  const stop = () => {
    abortRef.current?.abort()
  }

  const clearSession = () => {
    modal.confirm({
      title: '清空本机会话？',
      content: '只删除浏览器 localStorage 中的聊天记录，不影响论文库、向量或任务。',
      okText: '清空',
      okButtonProps: { danger: true },
      onOk: () => {
        setMessages([])
        localStorage.removeItem(CHAT_STORAGE_KEY)
      },
    })
  }

  const compareMutation = useMutation({
    mutationFn: () =>
      qaApi.compare({
        paper_ids: compareIds,
        use_llm: compareUseLlm,
        model_config_id: modelId,
      }),
    onSuccess: (task) => {
      message.success(`比较任务已提交：${task.task_id}`)
      setCompareTaskId(task.task_id)
    },
    onError: (error) => message.error(errorText(error)),
  })

  // 独立的轮询查询：终态后自动停止，组件卸载即取消，不阻塞提交按钮
  const compareQuery = useQuery({
    queryKey: ['task', compareTaskId],
    queryFn: ({ signal }) => tasksApi.get(compareTaskId as string, signal),
    enabled: Boolean(compareTaskId),
    refetchInterval: (query) => {
      const status = query.state.data?.status
      return status && !['completed', 'failed', 'cancelled'].includes(status) ? 3_000 : false
    },
    staleTime: 1_000,
  })
  const compareTask: TaskSummary | null = compareQuery.data ?? null

  const compareMarkdown =
    compareTask?.result && typeof compareTask.result.markdown === 'string'
      ? compareTask.result.markdown
      : ''

  const sendAgentMessage = async () => {
    const question = agentInput.trim()
    if (!question || agentBusy) return
    setAgentMessages((prev) => [...prev, { id: newId(), role: 'user', content: question }])
    setAgentInput('')
    setAgentBusy(true)
    const controller = new AbortController()
    agentAbortRef.current = controller
    try {
      const result = await agentApi.chat(
        { message: question, session_id: agentSession, model_config_id: modelId },
        controller.signal,
      )
      setAgentSession(result.session_id)
      setAgentMessages((prev) => [
        ...prev,
        {
          id: newId(),
          role: 'agent',
          content: result.message || '（无文字回答）',
          steps: result.steps ?? [],
        },
      ])
    } catch (error) {
      const aborted = error instanceof Error && error.message.includes('取消')
      setAgentMessages((prev) => [
        ...prev,
        {
          id: newId(),
          role: 'agent',
          content: aborted ? '已停止等待。' : `执行失败：${errorText(error)}`,
        },
      ])
    } finally {
      setAgentBusy(false)
      agentAbortRef.current = null
    }
  }

  const renderAgent = () => (
    <Row gutter={16}>
      <Col xs={24} xl={17}>
        <Card size="small" styles={{ body: { padding: 0 } }}>
          <div className="pf-chat">
            <div className="pf-chat-messages">
              {agentMessages.length === 0 ? (
                <div style={{ padding: 24 }}>
                  <Empty
                    description={
                      <span>
                        用自然语言描述你的科研任务，例如
                        <br />
                        「帮我搜索近三年多模态对齐领域的 CCF-A 论文」「把本地文件夹里的论文导入知识库」。
                        <br />
                        Agent 会自行选择工具、分步执行并如实汇报结果。
                      </span>
                    }
                  />
                </div>
              ) : (
                agentMessages.map((item) => (
                  <div
                    key={item.id}
                    className={`pf-chat-row ${item.role === 'user' ? 'is-user' : 'is-assistant'}`}
                  >
                    <div className="pf-chat-bubble">
                      <div className="pf-chat-meta">
                        <span>{item.role === 'user' ? '我' : 'Agent'}</span>
                        {item.steps?.length ? (
                          <span className="pf-muted">
                            {item.steps.filter((s) => s.type === 'tool_call').length} 次工具调用
                          </span>
                        ) : null}
                      </div>
                      <Markdown>{item.content}</Markdown>
                      {item.steps?.length ? (
                        <Collapse
                          size="small"
                          style={{ marginTop: 10 }}
                          items={[
                            {
                              key: 'steps',
                              label: `执行步骤（${item.steps.length}）`,
                              children: (
                                <div>
                                  {item.steps.map((step, index) => (
                                    <div key={index} className="pf-evidence">
                                      <div style={{ fontSize: 12 }}>
                                        <b>{step.type === 'tool_call' ? '调用' : '返回'}</b>{' '}
                                        <span className="pf-mono">{step.tool}</span>
                                        {step.args && Object.keys(step.args).length ? (
                                          <span className="pf-muted">
                                            {' '}
                                            {JSON.stringify(step.args).slice(0, 160)}
                                          </span>
                                        ) : null}
                                      </div>
                                      {step.content ? (
                                        <div
                                          className="pf-muted"
                                          style={{ fontSize: 12, marginTop: 2, whiteSpace: 'pre-wrap' }}
                                        >
                                          {step.content.slice(0, 400)}
                                        </div>
                                      ) : null}
                                    </div>
                                  ))}
                                </div>
                              ),
                            },
                          ]}
                        />
                      ) : null}
                    </div>
                  </div>
                ))
              )}
              {agentBusy ? (
                <div className="pf-chat-row is-assistant">
                  <div className="pf-chat-bubble">
                    <Space>
                      <Spin size="small" />
                      <span className="pf-muted">Agent 正在规划并调用本地工具…</span>
                    </Space>
                  </div>
                </div>
              ) : null}
            </div>
            <div className="pf-chat-input">
              <Input.TextArea
                autoSize={{ minRows: 2, maxRows: 6 }}
                value={agentInput}
                placeholder="描述你的任务（Enter 发送，Shift+Enter 换行）"
                onChange={(event) => setAgentInput(event.target.value)}
                onPressEnter={(event) => {
                  if (event.shiftKey) return
                  event.preventDefault()
                  void sendAgentMessage()
                }}
                disabled={agentBusy}
              />
              <Space direction="vertical" size={6}>
                <Button
                  type="primary"
                  icon={<SendOutlined />}
                  onClick={() => void sendAgentMessage()}
                  loading={agentBusy}
                  disabled={!agentInput.trim()}
                >
                  发送
                </Button>
                <Button
                  icon={<StopOutlined />}
                  onClick={() => agentAbortRef.current?.abort()}
                  disabled={!agentBusy}
                >
                  停止
                </Button>
              </Space>
            </div>
          </div>
        </Card>
      </Col>
      <Col xs={24} xl={7}>
        <Card size="small" title="Agent 能力与边界">
          <Space direction="vertical" size={10} style={{ width: '100%' }}>
            <Alert
              type="info"
              showIcon
              message="本地模型 + 本地工具"
              description="工具全部在本机执行，论文内容不会离开这台机器；只有你选择云端模型时才会外发。"
            />
            <div className="pf-muted" style={{ fontSize: 12 }}>
              可用工具：{agentToolsQuery.data?.total ?? '—'} 个
            </div>
            <Collapse
              size="small"
              items={(agentToolsQuery.data?.tools ?? []).map((tool) => ({
                key: tool.name,
                label: <span className="pf-mono">{tool.name}</span>,
                children: (
                  <span style={{ fontSize: 12 }}>{(tool.description || '').split('\n')[0]}</span>
                ),
              }))}
            />
            <Button
              icon={<ClearOutlined />}
              onClick={() => {
                setAgentMessages([])
                setAgentSession(undefined)
              }}
              danger
              ghost
            >
              清空对话
            </Button>
          </Space>
        </Card>
      </Col>
    </Row>
  )

  const renderChat = () => (
    <Row gutter={16}>
      <Col xs={24} xl={17}>
        <Card size="small" styles={{ body: { padding: 0 } }}>
          <div className="pf-chat">
            <div className="pf-chat-messages">
              {messages.length === 0 ? (
                <div style={{ padding: 24 }}>
                  <Empty
                    description={
                      <span>
                        向本地文献库提问。回答只使用检索到的原文，并附页码与引用；
                        <br />
                        证据不足时后端会明确拒答，不会编造。
                      </span>
                    }
                  />
                </div>
              ) : (
                messages.map((item) => (
                  <div
                    key={item.id}
                    className={`pf-chat-row ${item.role === 'user' ? 'is-user' : 'is-assistant'}`}
                  >
                    <div className="pf-chat-bubble">
                      <div className="pf-chat-meta">
                        <span>{item.role === 'user' ? '我' : 'PaperFlow'}</span>
                        <span className="pf-muted">{formatTime(new Date(item.ts).toISOString())}</span>
                      </div>
                      {item.error ? (
                        <Alert type="error" showIcon message={item.error} />
                      ) : item.role === 'assistant' && item.qa && !item.qa.answerable ? (
                        <>
                          <Alert
                            type="warning"
                            showIcon
                            message="证据不足，未生成结论"
                            description={item.qa.reason}
                          />
                          <Citations qa={item.qa} />
                        </>
                      ) : (
                        <Markdown>{item.content}</Markdown>
                      )}
                      {item.qa?.answerable ? <Citations qa={item.qa} /> : null}
                      {item.qa ? (
                        <div className="pf-chat-foot pf-muted">
                          本地模型耗时 {item.qa.elapsed_seconds.toFixed(1)}s · 推理句{' '}
                          {item.qa.inference_count} · 被拒引用 {item.qa.rejected_count}
                        </div>
                      ) : null}
                    </div>
                  </div>
                ))
              )}
              {busy ? (
                <div className="pf-chat-row is-assistant">
                  <div className="pf-chat-bubble">
                    <Space>
                      <Spin size="small" />
                      <span className="pf-muted">检索证据并生成本地回答…</span>
                    </Space>
                  </div>
                </div>
              ) : null}
              <div ref={bottomRef} />
            </div>

            <div className="pf-chat-input">
              <Input.TextArea
                autoSize={{ minRows: 2, maxRows: 6 }}
                value={input}
                placeholder="例如：这几篇论文在多模态对齐上的主要差异是什么？（Enter 发送，Shift+Enter 换行）"
                onChange={(event) => setInput(event.target.value)}
                onPressEnter={(event) => {
                  if (event.shiftKey) return
                  event.preventDefault()
                  void ask()
                }}
                disabled={busy}
              />
              <Space direction="vertical" size={6}>
                <Button
                  type="primary"
                  icon={<SendOutlined />}
                  onClick={() => void ask()}
                  loading={busy}
                  disabled={!input.trim()}
                >
                  发送
                </Button>
                <Button icon={<StopOutlined />} onClick={stop} disabled={!busy}>
                  停止
                </Button>
              </Space>
            </div>
          </div>
        </Card>
      </Col>

      <Col xs={24} xl={7}>
        <Card size="small" title="回答范围">
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <div>
              <div className="pf-muted" style={{ fontSize: 12, marginBottom: 4 }}>
                限定论文（可选）
              </div>
              <Select
                allowClear
                showSearch
                style={{ width: '100%' }}
                placeholder="全部文献库"
                loading={papersQuery.isLoading}
                options={paperOptions}
                value={scopePaperId}
                onChange={setScopePaperId}
                optionFilterProp="label"
              />
            </div>
            <div>
              <div className="pf-muted" style={{ fontSize: 12, marginBottom: 4 }}>
                本次使用的模型
              </div>
              <Select
                style={{ width: '100%' }}
                loading={modelsQuery.isLoading}
                value={effectiveModel?.id}
                onChange={setModelId}
                options={chatModels.map((model) => ({
                  value: model.id,
                  label: `${model.display_name}（${model.provider}）`,
                }))}
              />
              {isCloud(effectiveModel) ? (
                <Alert
                  style={{ marginTop: 8 }}
                  type="warning"
                  showIcon
                  icon={<CloudUploadOutlined />}
                  message="云端模型"
                  description="检索到的论文原文片段会发送到该供应商。仅在本次请求生效，不改变全局默认。"
                />
              ) : (
                <div className="pf-muted" style={{ fontSize: 12, marginTop: 6 }}>
                  本地推理，数据不出本机。
                </div>
              )}
            </div>
            <Button icon={<ClearOutlined />} onClick={clearSession} danger ghost>
              清空会话
            </Button>
            <div className="pf-muted" style={{ fontSize: 12 }}>
              会话历史保存在当前浏览器的 localStorage（仅本机、最多 {MAX_HISTORY} 条），
              不写入后端数据库，也不跨设备同步。
            </div>
          </Space>
        </Card>
      </Col>
    </Row>
  )

  const renderCompare = () => (
    <Row gutter={16}>
      <Col xs={24} xl={9}>
        <Card size="small" title="多论文比较">
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <div>
              <div className="pf-muted" style={{ fontSize: 12, marginBottom: 4 }}>
                选择 2–10 篇论文
              </div>
              <Select
                mode="multiple"
                showSearch
                optionFilterProp="label"
                style={{ width: '100%' }}
                placeholder="从文献库选择"
                loading={papersQuery.isLoading}
                maxTagCount="responsive"
                value={compareIds}
                onChange={(values) => setCompareIds(values.slice(0, 10))}
                options={paperOptions}
              />
            </div>
            <Space>
              <Switch checked={compareUseLlm} onChange={setCompareUseLlm} />
              <span>使用本地模型归纳差异</span>
              <Tooltip title="关闭后仅做结构化字段对照，秒级返回">
                <span className="pf-muted">?</span>
              </Tooltip>
            </Space>
            <Button
              type="primary"
              disabled={compareIds.length < 2}
              loading={compareMutation.isPending}
              onClick={() => {
                setCompareTaskId(null)
                compareMutation.mutate()
              }}
            >
              开始比较（{compareIds.length} 篇）
            </Button>
            {compareTask ? (
              <Alert
                type={
                  compareTask.status === 'failed'
                    ? 'error'
                    : compareTask.status === 'completed'
                      ? 'success'
                      : 'info'
                }
                showIcon
                message={`任务 ${compareTask.task_id} · ${compareTask.status}`}
                description={
                  compareTask.error_message ||
                  (compareTask.status !== 'completed'
                    ? '比较在后台进行，可离开页面；任务中心可查看进度。'
                    : '')
                }
              />
            ) : null}
            <div className="pf-muted" style={{ fontSize: 12 }}>
              比较结果为后端生成的结构化对照 + Markdown 报告，可在任务中心复查原始数据。
            </div>
          </Space>
        </Card>
      </Col>
      <Col xs={24} xl={15}>
        <Card
          size="small"
          title="比较报告"
          extra={
            compareTask?.task_id ? (
              <Tag className="pf-mono">{compareTask.task_id}</Tag>
            ) : null
          }
        >
          {compareTask?.status === 'failed' ? (
            <Alert type="error" showIcon message="比较失败" description={compareTask.error_message} />
          ) : compareMarkdown ? (
            <Markdown>{compareMarkdown}</Markdown>
          ) : compareMutation.isPending ? (
            <Space>
              <Spin size="small" />
              <span className="pf-muted">正在比较（本地模型归纳可能耗时 1 分钟）…</span>
            </Space>
          ) : (
            <Empty className="pf-empty" description="选择论文后开始比较" />
          )}
        </Card>
      </Col>
    </Row>
  )

  return (
    <div>
      <PageHeader
        title="AI 助手"
        description="基于本地文献库的证据约束问答与多论文比较。回答只引用检索到的原文；没有证据时明确拒答，不生成无依据结论。"
        extra={
          effectiveModel ? (
            <Tag color={isCloud(effectiveModel) ? 'orange' : 'green'}>
              {isCloud(effectiveModel) ? '云端' : '本地'} · {effectiveModel.model_name}
            </Tag>
          ) : null
        }
      />

      <QueryState
        loading={modelsQuery.isLoading}
        error={modelsQuery.error}
        onRetry={() => void modelsQuery.refetch()}
      >
        <Tabs
          items={[
            { key: 'agent', label: 'Agent 对话（自然语言）', children: renderAgent() },
            { key: 'chat', label: '文献库问答', children: renderChat() },
            { key: 'compare', label: '多论文比较', children: renderCompare() },
          ]}
        />
      </QueryState>
    </div>
  )
}
