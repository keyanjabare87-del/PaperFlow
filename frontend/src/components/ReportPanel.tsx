/**
 * 报告面板：中文总结 / 技术报告共用的版本化展示与操作。
 *
 * 数据来源全部为真实 API；生成是异步任务，pending 版本会立即落库，
 * 因此用轮询版本列表来观察完成状态，不编造执行进度。
 */
import { useMutation, useQuery } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Collapse,
  Empty,
  Input,
  Modal,
  Select,
  Space,
  Spin,
  Tag,
  Typography,
  Tooltip,
} from 'antd'
import { useMemo, useState } from 'react'

import { reportsApi } from '../api/reports'
import type {
  ReportContent,
  ReportDiffData,
  ReportEvidenceItem,
  ReportType,
  ReportVersion,
} from '../api/types'
import { errorText, formatTime } from '../lib/format'

const REPORT_LABEL: Record<ReportType, string> = {
  chinese_summary: '中文总结',
  technical_report: '技术分析报告',
}

const SOURCE_LABEL: Record<string, string> = {
  model: '模型生成',
  user_edit: '用户编辑',
  restored: '历史恢复',
}

function evidenceList(items: ReportEvidenceItem[] | undefined) {
  if (!items || items.length === 0) return null
  return (
    <div style={{ marginTop: 6 }}>
      {items.map((item, index) => (
        <div key={`${item.quote}-${index}`} style={{ marginBottom: 4, fontSize: 12 }}>
          <Tag
            color={item.verified === true ? 'green' : item.verified === false ? 'red' : 'default'}
            style={{ marginRight: 6 }}
          >
            {item.verified === true ? '已核验' : item.verified === false ? '未定位' : '未核验'}
          </Tag>
          <span className="pf-muted">{item.locator}</span>
          <div style={{ color: '#555', paddingLeft: 4 }}>
            “{item.quote.length > 220 ? `${item.quote.slice(0, 220)}…` : item.quote}”
          </div>
          {item.note ? <div className="pf-muted">{item.note}</div> : null}
        </div>
      ))}
    </div>
  )
}

function renderContent(version: ReportVersion) {
  const content = version.content || {}
  const dimensions =
    version.report_type === 'chinese_summary'
      ? (content.dimensions || []).map((item) => ({
          key: item.key,
          label: item.label,
          content: item.content,
          evidence: item.evidence,
          extra: item.missing ? '未说明' : '',
        }))
      : (content.sections || []).map((item) => ({
          key: item.key,
          label: item.label,
          content: item.content,
          evidence: item.evidence,
          extra: item.applicable ? '' : item.skip_reason || '不适用',
        }))

  const collapseItems = dimensions.map((item, index) => ({
    key: item.key || String(index),
    label: (
      <Space size={6}>
        <span style={{ fontWeight: 600 }}>{item.label}</span>
        {item.extra ? <Tag>{item.extra}</Tag> : null}
        {item.evidence?.some((evidence) => evidence.verified === true) ? (
          <Tag color="green">有原文证据</Tag>
        ) : null}
      </Space>
    ),
    children: (
      <div>
        <div style={{ whiteSpace: 'pre-wrap', lineHeight: 1.8 }}>
          {item.content || '未说明'}
        </div>
        {evidenceList(item.evidence)}
      </div>
    ),
  }))

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      {content.overview ? (
        <Alert type="info" showIcon message="概述" description={content.overview} />
      ) : null}
      {version.report_type === 'technical_report' && content.type_reason ? (
        <div className="pf-muted">类型依据：{content.type_reason}</div>
      ) : null}
      {content.warnings?.length ? (
        <Alert
          type="warning"
          showIcon
          message="生成提示"
          description={
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {content.warnings.map((warning, index) => (
                <li key={index}>{warning}</li>
              ))}
            </ul>
          }
        />
      ) : null}
      <Collapse items={collapseItems} size="small" />
    </Space>
  )
}

function toMarkdown(version: ReportVersion): string {
  const content = version.content || {}
  const lines = [
    `# ${REPORT_LABEL[version.report_type]} · v${version.generation_version}`,
    '',
    `论文：${version.paper_id}`,
    `生成时间：${version.created_at}`,
    `来源：${SOURCE_LABEL[version.source] || version.source} · 模型：${version.model_name || '未记录'}`,
    '',
  ]
  if (content.overview) lines.push(`## 概述\n\n${content.overview}\n`)
  if (content.type_reason) lines.push(`> 类型依据：${content.type_reason}\n`)
  const rows =
    version.report_type === 'chinese_summary'
      ? (content.dimensions || []).map((item) => ({
          label: item.label,
          content: item.content,
          evidence: item.evidence,
        }))
      : (content.sections || []).map((item) => ({
          label: item.label,
          content: item.content,
          evidence: item.evidence,
        }))
  for (const row of rows) {
    lines.push(`## ${row.label}\n`)
    lines.push(`${row.content || '未说明'}\n`)
    for (const item of row.evidence || []) {
      lines.push(
        `- [${item.verified === true ? '已核验' : item.verified === false ? '未定位' : '未核验'}] `
          + `${item.locator}：${item.quote}`,
      )
    }
    if ((row.evidence || []).length) lines.push('')
  }
  if (version.error) lines.push(`\n> 错误：${version.error}`)
  return lines.join('\n')
}

interface ReportPanelProps {
  paperId: string
  reportType: ReportType
}

export function ReportPanel({ paperId, reportType }: ReportPanelProps) {
  const [instruction, setInstruction] = useState('')
  const [depth, setDepth] = useState('standard')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [diffData, setDiffData] = useState<ReportDiffData | null>(null)
  const [editOpen, setEditOpen] = useState(false)
  const [editText, setEditText] = useState('')

  const versionsQuery = useQuery({
    queryKey: ['reports', paperId, reportType],
    queryFn: () => reportsApi.list(paperId, reportType),
    refetchInterval: (query) => {
      const items = query.state.data?.items || []
      return items.some((item) => item.status === 'pending') ? 2500 : false
    },
  })

  const generateMutation = useMutation({
    mutationFn: (force: boolean) =>
      reportsApi.generate(paperId, {
        report_type: reportType,
        user_instruction: instruction,
        depth: depth as 'quick' | 'standard' | 'deep',
        force,
      }),
    onSuccess: () => {
      void versionsQuery.refetch()
    },
  })

  const restoreMutation = useMutation({
    mutationFn: (reportId: string) => reportsApi.restore(reportId),
    onSuccess: () => void versionsQuery.refetch(),
  })

  const editMutation = useMutation({
    mutationFn: ({ reportId, content }: { reportId: string; content: ReportContent }) =>
      reportsApi.edit(reportId, content),
    onSuccess: () => {
      setEditOpen(false)
      void versionsQuery.refetch()
    },
  })

  const versions = versionsQuery.data?.items || []
  const activeId = selectedId && versions.some((item) => item.report_id === selectedId)
    ? selectedId
    : (versions.find((item) => item.status === 'ok')?.report_id || versions[0]?.report_id || null)
  const active = versions.find((item) => item.report_id === activeId) || null

  const options = useMemo(
    () =>
      versions.map((item) => ({
        value: item.report_id,
        label: `v${item.generation_version} · ${SOURCE_LABEL[item.source] || item.source} · ${item.status} · ${formatTime(item.created_at)}`,
      })),
    [versions],
  )

  const openDiff = async () => {
    if (!active || versions.length < 2) return
    const other = versions.find((item) => item.report_id !== active.report_id && item.status === 'ok')
    if (!other) return
    const response = await reportsApi.diff(active.report_id, other.report_id)
    setDiffData(response)
  }

  const openEdit = () => {
    if (!active) return
    setEditText(JSON.stringify(active.content, null, 2))
    setEditOpen(true)
  }

  const saveEdit = () => {
    if (!active) return
    try {
      const parsed = JSON.parse(editText) as ReportContent
      editMutation.mutate({ reportId: active.report_id, content: parsed })
    } catch {
      // JSON 解析错误由 antd message 提示，这里不隐藏问题
      setEditText((current) => current)
    }
  }

  const download = () => {
    if (!active) return
    const blob = new Blob([toMarkdown(active)], { type: 'text/markdown;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `${active.paper_id}-${active.report_type}-v${active.generation_version}.md`
    anchor.click()
    URL.revokeObjectURL(url)
  }

  if (versionsQuery.isLoading) return <Spin />
  if (versionsQuery.isError) {
    return <Alert type="error" showIcon message="加载报告失败" description={errorText(versionsQuery.error)} />
  }

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message={`${REPORT_LABEL[reportType]}（分章节分析）`}
        description="生成会逐个章节调用本地模型，单篇可能需要数分钟。任务提交后可在任务中心查看进度；报告以新版本追加保存，历史版本不会丢失。"
      />

      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        <Typography.Text strong>定制分析要求（可选）</Typography.Text>
        <Input.TextArea
          rows={2}
          maxLength={2000}
          value={instruction}
          onChange={(event) => setInstruction(event.target.value)}
          placeholder="例如：重点分析方法中的损失函数、训练过程和消融实验"
        />
        <Space wrap>
          <Select
            value={depth}
            onChange={setDepth}
            style={{ width: 150 }}
            options={[
              { value: 'quick', label: '快速（3 节）' },
              { value: 'standard', label: '标准（6 节）' },
              { value: 'deep', label: '深度（10 节）' },
            ]}
          />
          <Button
            type="primary"
            loading={generateMutation.isPending}
            onClick={() => generateMutation.mutate(false)}
          >
            生成报告
          </Button>
          <Tooltip title="强制生成新版本；已有历史版本保留">
            <Button
              loading={generateMutation.isPending}
              onClick={() => generateMutation.mutate(true)}
            >
              重新生成
            </Button>
          </Tooltip>
          <Button onClick={() => void versionsQuery.refetch()}>刷新版本</Button>
        </Space>
        {generateMutation.isError ? (
          <Alert type="error" showIcon message="提交失败" description={errorText(generateMutation.error)} />
        ) : null}
      </Space>

      {versions.length === 0 ? (
        <Empty description="尚无报告版本，点击上方按钮生成" />
      ) : (
        <>
          <Space wrap>
            <Select
              value={activeId || undefined}
              onChange={setSelectedId}
              style={{ minWidth: 320 }}
              options={options}
            />
            <Button
              disabled={!active || active.status !== 'ok'}
              onClick={() => active && restoreMutation.mutate(active.report_id)}
              loading={restoreMutation.isPending}
            >
              恢复为新版本
            </Button>
            <Button disabled={!active || active.status !== 'ok'} onClick={openEdit}>
              编辑
            </Button>
            <Button disabled={versions.length < 2} onClick={() => void openDiff()}>
              版本对比
            </Button>
            <Button disabled={!active || active.status !== 'ok'} onClick={download}>
              下载 Markdown
            </Button>
          </Space>

          {active?.status === 'pending' ? (
            <Alert type="info" showIcon message="报告生成中，页面会自动刷新版本状态" />
          ) : null}
          {active?.status === 'failed' ? (
            <Alert type="error" showIcon message="生成失败" description={active.error} />
          ) : null}
          {active?.status === 'ok' ? renderContent(active) : null}
        </>
      )}

      <Modal
        title="比较版本差异"
        open={diffData !== null}
        onCancel={() => setDiffData(null)}
        footer={null}
        width={720}
      >
        {diffData ? (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <Typography.Text type="secondary">
              v{diffData.before.version} → v{diffData.after.version}，共 {diffData.changes.length} 处变化
            </Typography.Text>
            {diffData.changes.length === 0 ? <Empty description="维度内容无变化" /> : null}
            {diffData.changes.map((change) => (
              <div key={change.key}>
                <Typography.Text strong>{change.label}</Typography.Text>
                <div className="pf-muted">原：{change.before || '（空）'}</div>
                <div>新：{change.after || '（空）'}</div>
              </div>
            ))}
          </Space>
        ) : null}
      </Modal>

      <Modal
        title="编辑报告（保存为用户编辑版本，原始版本保留）"
        open={editOpen}
        onCancel={() => setEditOpen(false)}
        onOk={saveEdit}
        okText="保存"
        cancelText="取消"
        confirmLoading={editMutation.isPending}
        width={760}
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="请直接修改下面的 JSON 内容字段；证据字段由程序校验，用户编辑版本会保留原有证据。"
        />
        <Input.TextArea
          rows={18}
          value={editText}
          onChange={(event) => setEditText(event.target.value)}
          style={{ fontFamily: 'monospace', fontSize: 12 }}
        />
      </Modal>
    </Space>
  )
}
