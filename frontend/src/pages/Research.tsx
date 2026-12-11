import {
  CheckCircleOutlined,
  CloseCircleOutlined,
  EditOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  RobotOutlined,
  SearchOutlined,
  SendOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Alert, App, Button, Card, Collapse, Empty, Input, InputNumber, Modal, Space, Spin, Steps, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useEffect, useRef, useState } from 'react'

import { researchApi } from '../api/research'
import type {
  ResearchEvidence,
  ResearchStep,
  ResearchSynthesis,
} from '../api/types'
import { errorText, formatTime } from '../lib/format'
import { Markdown } from '../components/Markdown'
import { PageHeader } from '../components/PageHeader'
import { QueryState } from '../components/QueryState'

const STATUS_META: Record<string, { color: string; label: string }> = {
  planning: { color: 'blue', label: '计划待确认' },
  approved: { color: 'cyan', label: '已批准' },
  running: { color: 'processing', label: '执行中' },
  awaiting_approval: { color: 'orange', label: '待确认副作用' },
  paused: { color: 'gold', label: '已暂停' },
  completed: { color: 'success', label: '已完成' },
  cancelled: { color: 'default', label: '已取消' },
  failed: { color: 'error', label: '失败' },
}

const LIVE_EVENTS = [
  'plan_ready', 'plan_approved', 'plan_adapted', 'step_started', 'step_finished',
  'awaiting_confirmation', 'needs_input', 'paused', 'resumed', 'command_applied',
  'narrative_generated', 'conflicts_analyzed', 'task_submitted', 'completed', 'cancelled', 'done',
]

interface LiveEvent {
  event: string
  data: Record<string, unknown>
  at: string
}

const UNCERTAINTY_COLOR: Record<string, string> = {
  low: 'green', medium: 'orange', high: 'red',
}

function EvidenceTags({ item }: { item: ResearchSynthesis['facts'][number] }) {
  return (
    <Space size={4} wrap style={{ marginTop: 4 }}>
      {item.paper_id ? <Tag className="pf-mono">{item.paper_id}</Tag> : null}
      {item.page ? <Tag>第 {item.page} 页</Tag> : null}
      {item.evidence_id ? <Tag color="blue">{item.evidence_id}</Tag> : null}
      {item.coverage ? <Tag>{item.coverage === 'full_text' ? '全文' : '仅元数据'}</Tag> : null}
      {item.uncertainty ? <Tag color={UNCERTAINTY_COLOR[item.uncertainty] ?? 'default'}>不确定性 {item.uncertainty}</Tag> : null}
    </Space>
  )
}

function ComparisonPanel({ data }: { data: ResearchSynthesis }) {
  const comparison = data.comparison
  if (!comparison?.rows?.length) {
    return <span className="pf-muted">当前证据未覆盖可比较维度，不生成比较表（不等于论文没有该内容）。</span>
  }
  const columns: ColumnsType<{ subject: string } & Record<string, unknown>> = [
    { title: '维度', dataIndex: 'dimension', width: 100, fixed: 'left' },
    ...comparison.subjects.map((subject) => ({
      title: subject.length > 18 ? `${subject.slice(0, 18)}…` : subject,
      dataIndex: subject,
      ellipsis: true,
      render: (value: unknown) => {
        const cell = value as { statement: string; page?: number | null; evidence_id?: string } | undefined
        if (!cell) return <span className="pf-muted">—</span>
        return (
          <div style={{ fontSize: 12 }}>
            <div>{cell.statement}</div>
            <Space size={2} wrap>
              {cell.page ? <Tag>第 {cell.page} 页</Tag> : null}
              {cell.evidence_id ? <Tag color="blue">{cell.evidence_id}</Tag> : null}
            </Space>
          </div>
        )
      },
    })),
  ]
  const rows = comparison.rows.map((row) => {
    const record: { subject: string } & Record<string, unknown> = { subject: row.label, dimension: row.label }
    row.cells.forEach((cell) => { record[cell.subject] = cell })
    return record
  })
  return (
    <div>
      <Table rowKey="dimension" size="small" columns={columns} dataSource={rows} pagination={false} scroll={{ x: 'max-content' }} />
      <div className="pf-muted" style={{ fontSize: 12, marginTop: 8 }}>{comparison.note}</div>
    </div>
  )
}

function SynthesisPanel({ data }: { data: ResearchSynthesis }) {
  const renderItems = (items: ResearchSynthesis['facts'], empty: string) => (
    (items ?? []).length ? (
      <div style={{ fontSize: 12 }}>
        {items.map((item, index) => (
          <div key={index} style={{ padding: '6px 0', borderBottom: '1px solid var(--ant-color-border-split)' }}>
            <div>{item.statement}</div>
            <EvidenceTags item={item} />
          </div>
        ))}
      </div>
    ) : <span className="pf-muted">{empty}</span>
  )

  const renderSuggestions = () => (data.suggestions ?? []).length ? (
    <div style={{ fontSize: 12 }}>
      {(data.suggestions ?? []).map((item, index) => (
        <div key={index} style={{ padding: '8px 0', borderBottom: '1px solid var(--ant-color-border-split)' }}>
          <div>{item.statement}</div>
          <EvidenceTags item={item} />
          {item.reasoning_chain?.length ? (
            <ol style={{ margin: '6px 0 0 16px', padding: 0 }}>
              {item.reasoning_chain.map((line, i) => <li key={i}>{line}</li>)}
            </ol>
          ) : null}
          <div style={{ marginTop: 4 }}>
            {item.supporting_papers?.length ? <Tag color="green">支持：{item.supporting_papers.join('、')}</Tag> : null}
            {item.counter_papers?.length ? <Tag color="red">可能反驳：{item.counter_papers.join('、')}</Tag> : null}
          </div>
        </div>
      ))}
    </div>
  ) : <span className="pf-muted">无建议</span>

  return (
    <div>
      {data.needs_input ? (
        <Alert type="info" showIcon message="需要补充信息" description={data.needs_input.question} style={{ marginBottom: 12 }} />
      ) : null}
      {data.no_evidence_reason ? <Alert type="warning" showIcon message={data.no_evidence_reason} style={{ marginBottom: 12 }} /> : null}
      <Space wrap style={{ marginBottom: 4 }}>
        <Typography.Text strong>用户可读结论</Typography.Text>
        <Tag color={data.narrative_source === 'model' ? 'green' : 'default'}>
          {data.narrative_source === 'model' ? '模型组织（证据已校验）' : '确定性模板（未调用模型）'}
        </Tag>
      </Space>
      <Markdown>{data.narrative}</Markdown>
      <Typography.Text strong>事实（来自工具证据）</Typography.Text>
      {renderItems(data.facts ?? [], '无证据：不给出事实性结论')}
      <div style={{ marginTop: 12 }}><Typography.Text strong>推断（分析性输出）</Typography.Text></div>
      {renderItems(data.inferences ?? [], '无推断')}
      <div style={{ marginTop: 12 }}><Typography.Text strong>研究空白 / 建议（需验证）</Typography.Text></div>
      {renderSuggestions()}
      <div style={{ marginTop: 12 }}><Typography.Text strong>比较表</Typography.Text></div>
      <ComparisonPanel data={data} />
      {(data.conflicts ?? []).length ? (
        <Alert type="warning" showIcon style={{ marginTop: 12 }}
          message={`${(data.conflicts ?? []).length} 处规则标记的冲突或不可比`}
          description={(data.conflicts ?? []).map((c) =>
            `${c.kind || 'conflict'} · ${c.dimension || '跨维度'} · ${c.reason}（${c.evidence_ids.join(', ')}）`,
          ).join('；')} />
      ) : null}
      <div style={{ marginTop: 12 }}><Typography.Text strong>语义冲突（模型判定，含跨语言）</Typography.Text></div>
      {(data.semantic_conflicts ?? []).length ? (
        <div style={{ fontSize: 12 }}>
          {(data.semantic_conflicts ?? []).map((item) => (
            <div key={item.conflict_id} style={{ padding: '6px 0', borderBottom: '1px solid var(--ant-color-border-split)' }}>
              <Space size={4} wrap>
                <Tag color={item.relation === 'conflict' ? 'red' : 'orange'}>{item.relation}</Tag>
                <Tag className="pf-mono">{item.evidence_a}</Tag>
                <Tag className="pf-mono">{item.evidence_b}</Tag>
                <Tag>{item.source}</Tag>
              </Space>
              <div style={{ marginTop: 4 }}>{item.reason}</div>
            </div>
          ))}
        </div>
      ) : <span className="pf-muted">尚未执行语义分析，或模型未给出通过引文校验的冲突项。</span>}
      <div className="pf-muted" style={{ marginTop: 12, fontSize: 12 }}>
        {data.relation_note} {data.disclaimer}
      </div>
    </div>
  )
}

export function Research() {
  const { message, modal } = App.useApp()
  const queryClient = useQueryClient()
  const [goal, setGoal] = useState('')
  const [activeId, setActiveId] = useState<string | null>(null)
  const [events, setEvents] = useState<LiveEvent[]>([])
  const [commandText, setCommandText] = useState('')
  const [prefKey, setPrefKey] = useState('')
  const [prefValue, setPrefValue] = useState('')
  const [editingStep, setEditingStep] = useState<ResearchStep | null>(null)
  const [editObjective, setEditObjective] = useState('')
  const [editQuery, setEditQuery] = useState('')
  const [editLimit, setEditLimit] = useState(8)
  const sourceRef = useRef<EventSource | null>(null)

  const sessionsQuery = useQuery({
    queryKey: ['research', 'sessions'],
    queryFn: ({ signal }) => researchApi.list(signal),
  })
  const detailQuery = useQuery({
    queryKey: ['research', 'session', activeId],
    queryFn: ({ signal }) => researchApi.get(activeId!, signal),
    enabled: Boolean(activeId),
  })
  const synthesisQuery = useQuery({
    queryKey: ['research', 'synthesis', activeId],
    queryFn: ({ signal }) => researchApi.synthesis(activeId!, signal),
    enabled: Boolean(activeId),
  })
  const strategyQuery = useQuery({
    queryKey: ['research', 'strategy', activeId],
    queryFn: ({ signal }) => researchApi.strategy(activeId!, signal),
    enabled: Boolean(activeId),
  })
  const memoryQuery = useQuery({
    queryKey: ['research', 'memory', activeId],
    queryFn: ({ signal }) => researchApi.memory(activeId!, signal),
    enabled: Boolean(activeId),
  })
  const relationsQuery = useQuery({
    queryKey: ['research', 'relations', activeId],
    queryFn: ({ signal }) => researchApi.relations(activeId!, signal),
    enabled: Boolean(activeId),
  })

  const refresh = () => { void queryClient.invalidateQueries({ queryKey: ['research'] }) }

  // 首次加载（或刷新页面后）自动选中最新会话，避免用户面对空面板
  useEffect(() => {
    if (activeId) return
    const sessions = sessionsQuery.data
    if (sessions?.length) setActiveId(sessions[0].session_id)
  }, [activeId, sessionsQuery.data])

  const createMutation = useMutation({
    mutationFn: (text: string) => researchApi.create(text),
    onSuccess: (result) => {
      setActiveId(result.session_id)
      setEvents([])
      setGoal('')
      message.success('计划已生成，请确认后执行')
      refresh()
    },
    onError: (error) => message.error(errorText(error)),
  })
  const approveMutation = useMutation({
    mutationFn: ({ id, modifications }: { id: string; modifications?: unknown[] }) =>
      researchApi.approve(id, undefined, modifications),
    onSuccess: () => { message.success('计划已更新并批准'); refresh() },
    onError: (error) => message.error(errorText(error)),
  })
  const runMutation = useMutation({
    mutationFn: ({ id, confirmed }: { id: string; confirmed: boolean }) => researchApi.run(id, confirmed),
    onSuccess: (result) => {
      refresh()
      if (result.status === 'awaiting_approval') message.warning('有步骤需要确认副作用后才能继续')
    },
    onError: (error) => message.error(errorText(error)),
  })
  const runAsyncMutation = useMutation({
    mutationFn: ({ id, confirmed }: { id: string; confirmed: boolean }) => researchApi.runAsync(id, confirmed),
    onSuccess: (result) => {
      message.info(result.duplicate ? '已有正在执行的任务' : `长任务已提交：${result.task_id}`)
      refresh()
    },
    onError: (error) => message.error(errorText(error)),
  })
  const cancelMutation = useMutation({
    mutationFn: (id: string) => researchApi.cancel(id),
    onSuccess: () => { message.info('已取消'); refresh() },
    onError: (error) => message.error(errorText(error)),
  })
  const pauseMutation = useMutation({
    mutationFn: (id: string) => researchApi.pause(id),
    onSuccess: () => { message.info('将在当前步骤结束后暂停'); refresh() },
    onError: (error) => message.error(errorText(error)),
  })
  const resumeMutation = useMutation({
    mutationFn: (id: string) => researchApi.resume(id),
    onSuccess: () => { message.success('已从安全检查点恢复'); refresh() },
    onError: (error) => message.error(errorText(error)),
  })
  const preferenceMutation = useMutation({
    mutationFn: ({ id, key, value }: { id: string; key: string; value: string }) =>
      researchApi.savePreference(id, key, value),
    onSuccess: () => { setPrefKey(''); setPrefValue(''); message.success('偏好已保存'); refresh() },
    onError: (error) => message.error(errorText(error)),
  })

  const [narrativeNote, setNarrativeNote] = useState('')
  const [conflictNote, setConflictNote] = useState('')

  const narrativeMutation = useMutation({
    mutationFn: ({ id, force }: { id: string; force: boolean }) =>
      researchApi.generateNarrative(id, { force }),
    onSuccess: (result) => {
      const data = result
      setNarrativeNote(
        data.reused
          ? `复用已保存结果（${data.source === 'model' ? '模型' : '模板'}）`
          : data.source === 'model'
            ? '长文综述已生成；所有引用均已校验'
            : `模型不可用，已回退模板：${data.fallback_reason || '未知原因'}`,
      )
      refresh()
    },
    onError: (error) => message.error(errorText(error)),
  })
  const conflictMutation = useMutation({
    mutationFn: ({ id, force }: { id: string; force: boolean }) =>
      researchApi.analyzeConflicts(id, { force }),
    onSuccess: (result) => {
      const data = result
      setConflictNote(
        data.reused
          ? `复用已保存结果（${(data.items ?? []).length} 项）`
          : (data.items ?? []).length
            ? `已确认 ${(data.items ?? []).length} 项语义冲突，拒绝 ${(data.rejected ?? []).length} 项未通过校验的输出`
            : data.fallback_reason || '未发现通过校验的语义冲突',
      )
      refresh()
    },
    onError: (error) => message.error(errorText(error)),
  })

  const askGenerate = (kind: 'narrative' | 'conflicts') => {
    if (!snapshot) return
    modal.confirm({
      title: kind === 'narrative' ? '生成长文综述？' : '执行语义冲突分析？',
      content: '将调用配置的 research 模型（本地或已配置云端），可能需要约 10-60 秒。模型输出只用于组织证据，不会新增论文事实；失败会自动回退。',
      okText: '调用模型',
      cancelText: '暂不',
      onOk: () => {
        if (kind === 'narrative') narrativeMutation.mutate({ id: snapshot.session_id, force: false })
        else conflictMutation.mutate({ id: snapshot.session_id, force: false })
      },
    })
  }

  const runCommand = async (text: string, confirmed = false) => {
    if (!activeId || !text.trim()) return
    try {
      const result = await researchApi.command(activeId, text.trim(), confirmed)
      if (!result.applied && result.command.needs_confirm) {
        modal.confirm({
          title: '确认执行该指令？',
          content: result.command.preview,
          okText: '确认',
          cancelText: '取消',
          onOk: () => { void runCommand(text, true) },
        })
        return
      }
      if (!result.applied) {
        message.info(result.command.preview)
        return
      }
      setCommandText('')
      message.success('指令已执行')
      refresh()
    } catch (error) {
      message.error(errorText(error))
    }
  }

  // SSE：断线后按 since=events.length 重连，不丢事件
  useEffect(() => {
    sourceRef.current?.close()
    if (!activeId) return
    const since = events.length
    const source = new EventSource(researchApi.eventsUrl(activeId, since))
    sourceRef.current = source
    const push = (name: string) => (e: MessageEvent) => {
      try {
        setEvents((prev) => [
          ...prev,
          { event: name, data: JSON.parse(e.data) as Record<string, unknown>, at: new Date().toISOString() },
        ])
      } catch { /* 忽略非法事件，不影响渲染 */ }
      if (name !== 'done' && name !== 'task_submitted') {
        void queryClient.invalidateQueries({ queryKey: ['research'] })
      }
    }
    LIVE_EVENTS.forEach((name) => source.addEventListener(name, push(name) as EventListener))
    return () => source.close()
  }, [activeId, events.length, queryClient])

  const snapshot = detailQuery.data
  const statusMeta = STATUS_META[snapshot?.status ?? ''] ?? { color: 'default', label: snapshot?.status ?? '—' }
  const runningStep = snapshot?.steps.find((step) => step.status === 'running')
  const doneCount = snapshot?.steps.filter((step) => step.status === 'completed').length ?? 0

  const submit = () => {
    const text = goal.trim()
    if (!text) { message.warning('请输入研究目标'); return }
    createMutation.mutate(text)
  }

  const startRun = (id: string, useAsync: boolean) => {
    const hasSideEffects = snapshot?.steps.some(
      (s) => s.needs_confirmation && s.status === 'pending',
    )
    const execute = (confirmed: boolean) => {
      if (useAsync) runAsyncMutation.mutate({ id, confirmed })
      else runMutation.mutate({ id, confirmed })
    }
    if (!hasSideEffects) { execute(false); return }
    modal.confirm({
      title: '该计划包含副作用步骤',
      content: '将执行下载/导入/修改等操作。这些操作无法自动回滚，是否确认？',
      okText: '确认执行',
      cancelText: '暂不执行',
      onOk: () => execute(true),
    })
  }

  const openEdit = (step: ResearchStep) => {
    setEditingStep(step)
    setEditObjective(step.objective)
    setEditQuery(String(step.params.query ?? step.params.question ?? ''))
    setEditLimit(Number(step.params.limit ?? 8))
  }

  const saveEdit = () => {
    if (!editingStep || !snapshot) return
    const key = editingStep.params.query !== undefined ? 'query'
      : editingStep.params.question !== undefined ? 'question' : 'query'
    approveMutation.mutate({
      id: snapshot.session_id,
      modifications: [{
        step_id: editingStep.step_id,
        objective: editObjective,
        params: { ...editingStep.params, [key]: editQuery, limit: editLimit },
      }],
    })
    setEditingStep(null)
  }

  const evidenceColumns: ColumnsType<ResearchEvidence> = [
    { title: '证据 ID', dataIndex: 'evidence_id', width: 140, render: (v: string) => <span className="pf-mono">{v}</span> },
    { title: '论文 / 候选', dataIndex: 'title', ellipsis: true, render: (v: string, row) => (
      <span>{v || row.paper_id || row.candidate_id || '—'}</span>
    ) },
    { title: '页码', dataIndex: 'page', width: 70, render: (v: number | null) => v ?? '—' },
    { title: '覆盖', dataIndex: 'coverage', width: 110, render: (v: string) => (
      <Tag color={v === 'full_text' ? 'green' : v === 'candidate' ? 'blue' : 'orange'}>
        {v === 'full_text' ? '全文' : v === 'candidate' ? '候选' : '仅元数据'}
      </Tag>
    ) },
    { title: '来源工具', dataIndex: 'source_tool', width: 150, ellipsis: true },
  ]

  const renderStep = (step: ResearchStep, index: number) => (
    <Steps.Step
      key={step.step_id}
      title={step.objective}
      subTitle={step.tool}
      description={
        <div style={{ fontSize: 12 }}>
          <div className="pf-muted">{step.rationale}</div>
          {step.result_summary ? <div style={{ marginTop: 4 }}>{step.result_summary.slice(0, 140)}</div> : null}
          {step.adjust_reason ? <div style={{ marginTop: 4, color: 'var(--ant-color-warning)' }}>{step.adjust_reason.slice(0, 160)}</div> : null}
          {step.error ? <div style={{ color: 'var(--ant-color-error)' }}>{step.error.slice(0, 140)}</div> : null}
          <Space size={4} style={{ marginTop: 4 }} wrap>
            <Tag>{step.status}</Tag>
            {step.retryable ? <Tag color="orange">可重试</Tag> : null}
            {step.needs_confirmation ? <Tag color="red">需确认</Tag> : null}
            {step.result_metrics && Object.keys(step.result_metrics).length ? (
              <Tag>{JSON.stringify(step.result_metrics).slice(0, 90)}</Tag>
            ) : null}
            {step.status === 'pending' ? (
              <Button size="small" icon={<EditOutlined />} onClick={() => openEdit(step)}>改参数</Button>
            ) : null}
            {step.status === 'failed' || step.status === 'blocked' ? (
              <>
                <Button size="small" icon={<ReloadOutlined />}
                  onClick={() => { researchApi.retry(snapshot!.session_id, step.step_id).then(refresh).catch((e) => message.error(errorText(e))) }}>
                  重试
                </Button>
                <Button size="small"
                  onClick={() => { researchApi.skip(snapshot!.session_id, step.step_id, '用户跳过').then(refresh).catch((e) => message.error(errorText(e))) }}>
                  跳过
                </Button>
              </>
            ) : null}
          </Space>
        </div>
      }
      status={step.status === 'blocked' || step.status === 'failed' ? 'error'
        : step.status === 'skipped' ? 'wait'
        : step.status === 'completed' ? 'finish'
        : step.status === 'running' ? 'process' : 'wait'}
      icon={index === 0 && step.status === 'running' ? <RobotOutlined /> : undefined}
    />
  )

  return (
    <div>
      <PageHeader title="研究 Agent 工作区" description="目标 → 拆解 → 计划 → 受控执行与调整 → 证据综合" />
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message="执行前展示计划；空命中会生成有上限的改词步骤。事实/推断/建议严格分离，副作用需二次确认。"
      />

      <Card size="small" style={{ marginBottom: 16 }}>
        <Space.Compact style={{ width: '100%' }}>
          <Input
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            onPressEnter={submit}
            placeholder="例如：查找近三年多模态学习综述，并比较主流方法的实验设置"
            prefix={<SearchOutlined />}
          />
          <Button type="primary" icon={<PlayCircleOutlined />} loading={createMutation.isPending} onClick={submit}>
            生成计划
          </Button>
        </Space.Compact>
      </Card>

      <div style={{ display: 'grid', gridTemplateColumns: '260px 1fr', gap: 16 }}>
        <Card size="small" title="会话列表" extra={<Button size="small" icon={<ReloadOutlined />} onClick={refresh} />}>
          <QueryState
            loading={sessionsQuery.isLoading}
            error={sessionsQuery.error}
            empty={Boolean(sessionsQuery.data && sessionsQuery.data.length === 0)}
            emptyText="暂无会话"
          >
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {(sessionsQuery.data ?? []).map((item) => (
                <div
                  key={item.session_id}
                  onClick={() => { setActiveId(item.session_id); setEvents([]) }}
                  role="button"
                  tabIndex={0}
                  style={{
                    padding: 8, borderRadius: 8, cursor: 'pointer',
                    border: item.session_id === activeId ? '1px solid var(--ant-color-primary)' : '1px solid var(--ant-color-border)',
                  }}
                >
                  <div style={{ fontSize: 12 }}>{item.goal.slice(0, 44)}</div>
                  <div style={{ marginTop: 4 }}>
                    <Tag color={STATUS_META[item.status]?.color}>{STATUS_META[item.status]?.label ?? item.status}</Tag>
                    <span className="pf-muted" style={{ fontSize: 11 }}>{formatTime(item.updated_at)}</span>
                  </div>
                </div>
              ))}
            </div>
          </QueryState>
        </Card>

        <Card size="small" title={snapshot ? `计划 · ${snapshot.plan?.summary ?? '—'}` : '执行详情'}
          extra={snapshot ? (
            <Space wrap>
              <Tag color={statusMeta.color}>{statusMeta.label}</Tag>
              {snapshot.status === 'planning' ? (
                <Button size="small" type="primary" icon={<CheckCircleOutlined />}
                  onClick={() => approveMutation.mutate({ id: snapshot.session_id })}>批准计划</Button>
              ) : null}
              {snapshot.status === 'approved' ? (
                <>
                  <Button size="small" type="primary" icon={<PlayCircleOutlined />}
                    loading={runMutation.isPending}
                    onClick={() => startRun(snapshot.session_id, false)}>执行</Button>
                  <Button size="small" icon={<ThunderboltOutlined />}
                    loading={runAsyncMutation.isPending}
                    onClick={() => startRun(snapshot.session_id, true)}>后台执行</Button>
                </>
              ) : null}
              {snapshot.status === 'awaiting_approval' ? (
                <Button size="small" type="primary" danger
                  loading={runMutation.isPending}
                  onClick={() => runMutation.mutate({ id: snapshot.session_id, confirmed: true })}>
                  确认副作用并继续
                </Button>
              ) : null}
              {snapshot.status === 'running' ? (
                <Button size="small" icon={<PauseCircleOutlined />}
                  loading={pauseMutation.isPending}
                  onClick={() => pauseMutation.mutate(snapshot.session_id)}>暂停</Button>
              ) : null}
              {['paused', 'cancelled'].includes(snapshot.status) ? (
                <Button size="small" type="primary" icon={<PlayCircleOutlined />}
                  loading={resumeMutation.isPending}
                  onClick={() => resumeMutation.mutate(snapshot.session_id)}>继续</Button>
              ) : null}
              {['running', 'approved', 'awaiting_approval', 'paused'].includes(snapshot.status) ? (
                <Button size="small" icon={<CloseCircleOutlined />}
                  onClick={() => {
                    modal.confirm({
                      title: '取消当前会话？',
                      content: '已完成的步骤不会回滚；可在取消后从安全检查点恢复。',
                      okText: '取消任务', okButtonProps: { danger: true },
                      onOk: () => cancelMutation.mutate(snapshot.session_id),
                    })
                  }}>取消</Button>
              ) : null}
            </Space>
          ) : null}>

          {!activeId ? <Empty description="请先在上方输入研究目标" /> : (
            <QueryState loading={detailQuery.isLoading} error={detailQuery.error} empty={false} emptyText="会话不存在">
              {snapshot ? (
                <div>
                  <Space wrap style={{ marginBottom: 8 }}>
                    <Tag>进度 {doneCount}/{snapshot.steps?.length ?? 0}</Tag>
                    <Tag color={runningStep ? 'processing' : 'default'}>
                      当前步骤：{runningStep ? runningStep.objective.slice(0, 50) : '—'}
                    </Tag>
                    <Tag>当前工具：{runningStep?.tool ?? '—'}</Tag>
                  </Space>

                  <Collapse
                    items={[{
                      key: 'strategy',
                      label: `问题拆解与检索策略（${(strategyQuery.data?.content?.subquestions ?? []).length} 个子问题）`,
                      children: (strategyQuery.data?.content?.subquestions ?? []).length ? (
                        <div style={{ fontSize: 12 }}>
                          {(strategyQuery.data?.content?.subquestions ?? []).map((sub) => (
                            <div key={sub.id} style={{ padding: '8px 0', borderBottom: '1px solid var(--ant-color-border-split)' }}>
                              <div><strong>{sub.question}</strong></div>
                              <div style={{ marginTop: 4 }}>检索式：<span className="pf-mono">{sub.query}</span></div>
                              <div className="pf-muted" style={{ marginTop: 4 }}>
                                数据源：{sub.source} · {sub.rationale}
                              </div>
                              {(sub.synonyms ?? []).length ? <div style={{ marginTop: 4 }}>同义词：{sub.synonyms.join('、')}</div> : null}
                              {(sub.exclusions ?? []).length ? <div style={{ marginTop: 4 }}>排除条件：{sub.exclusions.join('、')}</div> : null}
                            </div>
                          ))}
                          <div className="pf-muted" style={{ marginTop: 8 }}>
                            {(strategyQuery.data?.content?.scope_notes ?? []).join(' ')}
                          </div>
                        </div>
                      ) : <Spin size="small" />,
                    }]}
                    style={{ marginBottom: 12 }}
                  />

                  {snapshot.status === 'planning' ? (
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message="计划已生成，尚未执行"
                      description="请核对上方步骤后点击右上角「批准计划」，再点「执行」。在研究 Agent 中，生成计划不会自动运行工具。"
                    />
                  ) : null}
                  <Typography.Text strong>执行计划（{snapshot.steps?.length ?? 0} 步）</Typography.Text>
                  <div style={{ margin: '12px 0 20px' }}>
                    <Steps direction="vertical" size="small" current={snapshot.steps.findIndex((s) => s.status === 'running')}>
                      {snapshot.steps.map(renderStep)}
                    </Steps>
                  </div>

                  <Card size="small" title="自然语言指令" style={{ marginBottom: 12 }}>
                    <Space.Compact style={{ width: '100%' }}>
                      <Input value={commandText} onChange={(e) => setCommandText(e.target.value)}
                        onPressEnter={() => { void runCommand(commandText) }}
                        placeholder="例如：跳过第 2 步 / 重试第 1 步 / 把第 1 步的查询词改成 multimodal / 取消 / 解释" />
                      <Button icon={<SendOutlined />} onClick={() => { void runCommand(commandText) }}>发送</Button>
                    </Space.Compact>
                  </Card>

                  <Collapse
                    items={[
                      {
                        key: 'synthesis',
                        label: '研究综合（叙述 / 事实 / 推断 / 建议 / 比较表）',
                        children: synthesisQuery.data ? (
                          <div>
                            <Space wrap style={{ marginBottom: 12 }}>
                              <Button size="small" type="primary"
                                loading={narrativeMutation.isPending}
                                onClick={() => askGenerate('narrative')}>
                                生成长文综述
                              </Button>
                              <Button size="small"
                                loading={conflictMutation.isPending}
                                onClick={() => askGenerate('conflicts')}>
                                语义冲突分析
                              </Button>
                              <Button size="small" icon={<ReloadOutlined />}
                                onClick={() => {
                                  if (!snapshot) return
                                  void researchApi.generateNarrative(snapshot.session_id, { force: true })
                                    .then((r) => { setNarrativeNote(`强制重生成：${r.source}`); refresh() })
                                    .catch((e) => message.error(errorText(e)))
                                }}>
                                强制重生成
                              </Button>
                            </Space>
                            {narrativeNote ? <Alert type="info" showIcon message={narrativeNote} style={{ marginBottom: 8 }} /> : null}
                            {conflictNote ? <Alert type="info" showIcon message={conflictNote} style={{ marginBottom: 8 }} /> : null}
                            <SynthesisPanel data={synthesisQuery.data} />
                          </div>
                        ) : <Spin size="small" />,
                      },
                      {
                        key: 'evidence',
                        label: `论文证据（${snapshot.evidence?.length ?? 0}）`,
                        children: (snapshot.evidence?.length ?? 0) ? (
                          <Table
                            rowKey="evidence_id" size="small" columns={evidenceColumns}
                            dataSource={snapshot.evidence} pagination={false}
                            expandable={{
                              expandedRowRender: (row) => (
                                <div style={{ fontSize: 12 }}>
                                  <div><strong>原文 / 摘要：</strong>{row.quote || '（无可定位原文；仅元数据）'}</div>
                                  {row.dimension ? <div style={{ marginTop: 4 }}><strong>维度：</strong>{row.dimension}</div> : null}
                                  {row.verified !== undefined && row.verified !== null ? (
                                    <div style={{ marginTop: 4 }}><strong>引用校验：</strong>{row.verified ? '通过' : '未通过'}</div>
                                  ) : null}
                                </div>
                              ),
                            }}
                          />
                        ) : <Empty description="尚无证据：工具未产出可定位的原文或元数据" />,
                      },
                      {
                        key: 'relations',
                        label: `论文关系（${snapshot.relations?.length ?? 0}）`,
                        children: (
                          <div style={{ fontSize: 12 }}>
                            <Alert type="info" showIcon style={{ marginBottom: 8 }}
                              message={relationsQuery.data?.note ?? '当前数据源未提供显式引用边；主题相关不等于引用关系。'} />
                            {(snapshot.relations?.length ?? 0) ? (
                              <Table rowKey="relation_id" size="small" pagination={false}
                                dataSource={snapshot.relations}
                                columns={[
                                  { title: '起点', dataIndex: 'from_paper' },
                                  { title: '关系', dataIndex: 'relation' },
                                  { title: '终点', dataIndex: 'to_paper' },
                                  { title: '来源', dataIndex: 'source' },
                                  { title: '获取时间', dataIndex: 'obtained_at', render: (v: string) => formatTime(v) },
                                ]} />
                            ) : <span className="pf-muted">尚未登记任何关系边；不会虚构引用关系。</span>}
                          </div>
                        ),
                      },
                      {
                        key: 'trace',
                        label: `实时轨迹（${events.length}）`,
                        children: events.length ? (
                          <div style={{ maxHeight: 260, overflow: 'auto', fontSize: 12 }}>
                            {events.map((item, i) => (
                              <div key={i} style={{ padding: '3px 0', borderBottom: '1px solid var(--ant-color-border-split)' }}>
                                <Tag>{item.event}</Tag>
                                <span>{String(item.data.summary ?? item.data.reason ?? item.data.status ?? item.data.step_id ?? '').slice(0, 160)}</span>
                              </div>
                            ))}
                          </div>
                        ) : <Empty description="等待执行事件" />,
                      },
                      {
                        key: 'memory',
                        label: '会话记忆（任务态 / 偏好 / 证据事实）',
                        children: (
                          <div style={{ fontSize: 12 }}>
                            <div><strong>短期任务态：</strong>{(memoryQuery.data?.task_state ?? []).length} 条（执行过程写入）</div>
                            <div style={{ marginTop: 4 }}><strong>用户显式偏好：</strong>
                              {(memoryQuery.data?.preferences ?? []).map((p) => (
                                <Tag key={p.memory_id}>{p.memory_key}: {String(p.content)}</Tag>
                              ))}
                            </div>
                            <div style={{ marginTop: 4 }}><strong>证据事实：</strong>{(memoryQuery.data?.evidence_facts ?? []).length} 条（仅来自工具返回）</div>
                            <Space.Compact style={{ marginTop: 8, width: '100%' }}>
                              <Input value={prefKey} onChange={(e) => setPrefKey(e.target.value)} placeholder="偏好键，例如：只关注 2025 年后" />
                              <Input value={prefValue} onChange={(e) => setPrefValue(e.target.value)} placeholder="偏好内容" />
                              <Button loading={preferenceMutation.isPending}
                                onClick={() => {
                                  if (!prefKey.trim()) { message.warning('请输入偏好键'); return }
                                  preferenceMutation.mutate({ id: snapshot.session_id, key: prefKey, value: prefValue })
                                }}>保存偏好</Button>
                            </Space.Compact>
                          </div>
                        ),
                      },
                      {
                        key: 'decisions',
                        label: `用户决策与计划调整（${snapshot.decisions?.length ?? 0}）`,
                        children: (snapshot.decisions?.length ?? 0) ? (
                          <div style={{ fontSize: 12 }}>
                            {snapshot.decisions.map((d) => (
                              <div key={d.decision_id} style={{ padding: '3px 0', borderBottom: '1px solid var(--ant-color-border-split)' }}>
                                {d.kind} · {formatTime(d.created_at)}
                                {d.kind === 'plan_adapted' ? ` · ${String(d.detail.reason ?? '').slice(0, 120)}` : ''}
                              </div>
                            ))}
                          </div>
                        ) : <Empty description="暂无决策记录" />,
                      },
                    ]}
                  />

                  <Alert type="warning" showIcon style={{ marginTop: 16 }}
                    message="事实 / 推断 / 建议分离的约定"
                    description="计划与步骤记录执行事实；证据表只存工具真实返回的可定位片段；研究空白属于推断，会附证据链与不确定性，不会写成论文原文结论。"
                  />
                </div>
              ) : null}
            </QueryState>
          )}
        </Card>
      </div>

      <Modal title="修改步骤参数" open={Boolean(editingStep)} onCancel={() => setEditingStep(null)} onOk={saveEdit}
        okText="保存并批准" cancelText="取消" confirmLoading={approveMutation.isPending}>
        <div style={{ display: 'grid', gap: 12 }}>
          <div>
            <div style={{ marginBottom: 4 }}>步骤目标</div>
            <Input value={editObjective} onChange={(e) => setEditObjective(e.target.value)} maxLength={300} />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>查询词 / 问题</div>
            <Input value={editQuery} onChange={(e) => setEditQuery(e.target.value)} maxLength={400} />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>返回条数</div>
            <InputNumber min={1} max={50} value={editLimit} onChange={(v) => setEditLimit(v ?? 8)} />
          </div>
          <div className="pf-muted" style={{ fontSize: 12 }}>保存后计划会重新进入批准状态；副作用步骤仍需单独确认。</div>
        </div>
      </Modal>
    </div>
  )
}
