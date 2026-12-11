import {
  DeleteOutlined,
  EditOutlined,
  FileSearchOutlined,
  ReloadOutlined,
  SyncOutlined,
  TagsOutlined,
} from '@ant-design/icons'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  App,
  Button,
  Checkbox,
  Collapse,
  Descriptions,
  Drawer,
  Dropdown,
  Empty,
  Modal,
  Space,
  Spin,
  Tabs,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import type { MenuProps } from 'antd'
import { useState } from 'react'

import { papersApi, type PaperAction } from '../api/papers'
import type { RankingData } from '../api/types'
import { errorText, formatNumber, formatTime, truncate } from '../lib/format'
import { quartileColor, rankingLabels } from '../lib/ranking'
import { QueryState } from './QueryState'
import { ReportPanel } from './ReportPanel'

const ACTION_LABEL: Record<PaperAction, string> = {
  reparse: '重新解析',
  reclassify: '重新分类',
  reindex: '重建索引',
}

/** 分区徽标：CCF / JCR / 中科院三套结论并列，各自附目录版本与匹配说明。 */
function RankingTags({ ranking }: { ranking: RankingData | null | undefined }) {
  if (!ranking?.available) return <span className="pf-muted">分区目录不可用</span>

  const ccf = ranking.ccf
  const jcr = ranking.sci?.jcr
  const cas = ranking.sci?.cas
  const labels = rankingLabels(ranking)
  const ccfText = labels?.ccf ?? '—'
  const jcrText = labels?.jcr ?? '—'
  const casText = labels?.cas ?? '—'

  const tip = (
    <div style={{ maxWidth: 360 }}>
      <div>
        CCF：{ccf?.matched_entry?.abbr || ccf?.venue_canonical || ccf?.venue_raw || '出处未知'}
        {ccf?.matched_entry ? ` · ${ccf.matched_entry.full_name} · ${ccf.matched_entry.type === 'journal' ? '期刊' : '会议'} · ${ccf.matched_entry.category} · ${ccf.matched_entry.publisher}` : ''}
        （CCF-{ccf?.rank || '未知'}，目录 {ccf?.catalog_version || '—'}，年份依据 {ccf?.year_basis || '—'}，匹配 {ccf?.match_mode || '—'}）
        <div>{ccf?.match_note || '—'}</div>
        {ccf?.catalog_source_sha256 ? <div>官方目录 SHA256：{ccf.catalog_source_sha256}</div> : null}
      </div>
      <div>JCR：{jcr?.match_note || '—'}（{jcr?.journal || '—'}）</div>
      <div>中科院：{cas?.match_note || '—'}（{cas?.major || '—'}）</div>
      <div>
        JCR / 中科院年份依据：{ranking.sci?.year_basis || '—'}
        （{ranking.sci?.year_note || '目录同年'}）
      </div>
      {ranking.venue_inferred ? (
        <div style={{ marginTop: 6 }}>出处由 PDF 首页文本推断，请在编辑元数据中核对。</div>
      ) : null}
      {!jcr?.quartile && !cas?.quartile ? (
        <div style={{ marginTop: 6 }}>可在「编辑元数据」中补录期刊名 / ISSN 后重新查看。</div>
      ) : null}
    </div>
  )

  return (
    <Tooltip title={tip}>
      <Space size={4} wrap>
        <Tag color={quartileColor(ccf?.rank)}>{ccfText}</Tag>
        {ccf?.matched_entry?.category ? (
          <Tooltip title={`${ccf.matched_entry.full_name} · ${ccf.matched_entry.type === 'journal' ? '期刊' : '会议'} · ${ccf.matched_entry.publisher}`}>
            <Tag style={{ maxWidth: 160, overflow: 'hidden', textOverflow: 'ellipsis' }}>
              {ccf.matched_entry.abbr} · {ccf.matched_entry.category}
            </Tag>
          </Tooltip>
        ) : null}
        <Tag color={quartileColor(jcr?.quartile)}>{jcrText}</Tag>
        <Tag color={quartileColor(cas?.quartile)}>
          {casText}
          {cas?.top ? ' · Top' : ''}
        </Tag>
      </Space>
    </Tooltip>
  )
}

interface PaperDetailDrawerProps {
  paperId: string | null
  open: boolean
  onClose: () => void
  onEdit: (paperId: string) => void
  onOpenTask: (taskId: string) => void
}

function IndexTag({ status }: { status?: string }) {
  const map: Record<string, { color: string; text: string }> = {
    indexed: { color: 'green', text: '已索引' },
    pending: { color: 'gold', text: '待索引' },
    processing: { color: 'blue', text: '索引中' },
    failed: { color: 'red', text: '索引失败' },
  }
  const meta = map[status ?? ''] ?? { color: 'default', text: status || '未知' }
  return <Tag color={meta.color}>{meta.text}</Tag>
}

function asText(value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'string') return value || '—'
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return JSON.stringify(value)
}

export function PaperDetailDrawer({
  paperId,
  open,
  onClose,
  onEdit,
  onOpenTask,
}: PaperDetailDrawerProps) {
  const { message } = App.useApp()
  const queryClient = useQueryClient()
  const [deleteFile, setDeleteFile] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)

  const detailQuery = useQuery({
    queryKey: ['paper', paperId],
    queryFn: ({ signal }) => papersApi.get(paperId as string, signal),
    enabled: Boolean(paperId) && open,
    staleTime: 10_000,
  })

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ['papers'] })
    void queryClient.invalidateQueries({ queryKey: ['paper-facets'] })
    void queryClient.invalidateQueries({ queryKey: ['dashboard'] })
    if (paperId) void queryClient.invalidateQueries({ queryKey: ['paper', paperId] })
  }

  const actionMutation = useMutation({
    mutationFn: (action: PaperAction) => papersApi.action(paperId as string, action),
    onSuccess: (data, action) => {
      message.success(`${ACTION_LABEL[action]}任务已提交：${data.task_id}`)
      onOpenTask(data.task_id)
    },
    onError: (error) => message.error(errorText(error)),
  })

  const deleteMutation = useMutation({
    mutationFn: () => papersApi.remove(paperId as string, deleteFile),
    onSuccess: (data) => {
      message.success(
        `已移除 ${data.paper_id}：删除向量 ${data.vectors_removed ?? 0} 条` +
          (deleteFile ? '，PDF 已删除' : '，PDF 已保留'),
      )
      invalidate()
      onClose()
    },
    onError: (error) => message.error(errorText(error)),
  })

  const openDelete = () => {
    setDeleteFile(false)
    setDeleteOpen(true)
  }

  const menuItems: MenuProps['items'] = [
    { key: 'reparse', icon: <FileSearchOutlined />, label: ACTION_LABEL.reparse },
    { key: 'reclassify', icon: <TagsOutlined />, label: ACTION_LABEL.reclassify },
    { key: 'reindex', icon: <SyncOutlined />, label: ACTION_LABEL.reindex },
    { type: 'divider' },
    { key: 'delete', icon: <DeleteOutlined />, label: '从文献库移除', danger: true },
  ]

  const detail = detailQuery.data

  const renderOverview = () => {
    if (!detail) return null
    const paper = detail.paper
    return (
      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <Descriptions size="small" column={1} bordered>
          <Descriptions.Item label="Paper ID">
            <span className="pf-mono">{paper.paper_id}</span>
          </Descriptions.Item>
          <Descriptions.Item label="作者">{asText(paper.authors)}</Descriptions.Item>
          <Descriptions.Item label="期刊 / 会议">{paper.publication || '—'}</Descriptions.Item>
          <Descriptions.Item label="DOI / arXiv">
            {[paper.doi && `DOI: ${paper.doi}`, paper.arxiv_id && `arXiv: ${paper.arxiv_id}`].filter(Boolean).join(' · ') || '—'}
          </Descriptions.Item>
          <Descriptions.Item label="ISSN / EISSN">
            {[paper.issn && `ISSN: ${paper.issn}`, paper.eissn && `EISSN: ${paper.eissn}`].filter(Boolean).join(' · ') || '—'}
          </Descriptions.Item>
          <Descriptions.Item label="年份 / 分类">
            {paper.year ?? '—'} · {paper.category || '未分类'}
          </Descriptions.Item>
          <Descriptions.Item label="分区等级">
            <RankingTags ranking={detail.ranking} />
          </Descriptions.Item>
          <Descriptions.Item label="页数">{paper.total_pages ?? '—'}</Descriptions.Item>
          <Descriptions.Item label="索引状态">
            <IndexTag status={paper.index_status} />
            <span className="pf-muted" style={{ marginLeft: 8 }}>
              {formatNumber(detail.vector_chunks)} 个向量分块
            </span>
          </Descriptions.Item>
          <Descriptions.Item label="文件">
            {detail.file?.exists ? (
              <>
                {detail.file.name}
                <span className="pf-muted">（{formatNumber(detail.file.size_bytes)} B）</span>
              </>
            ) : (
              <Tag color="red">PDF 不存在</Tag>
            )}
          </Descriptions.Item>
          <Descriptions.Item label="入库时间">{formatTime(paper.created_at)}</Descriptions.Item>
          <Descriptions.Item label="更新时间">{formatTime(paper.updated_at)}</Descriptions.Item>
          <Descriptions.Item label="元数据来源">
            <Space wrap>{Object.entries(paper.metadata_provenance ?? {}).map(([field, provenance]) => (
              <Tag key={field} color={provenance.locked ? 'blue' : 'default'}>
                {field}: {provenance.source}{provenance.locked ? '（人工确认）' : ''}
              </Tag>
            ))}</Space>
          </Descriptions.Item>
        </Descriptions>

        {detail.metadata_history?.length ? (
          <Collapse items={[{ key: 'metadata-history', label: '元数据修改记录', children: (
            <Space direction="vertical" style={{ width: '100%' }}>
              {detail.metadata_history.map((entry, index) => (
                <Typography.Text key={`${entry.changed_at}-${index}`}>
                  {entry.field}: {entry.old_value ?? '（空）'} → {entry.new_value ?? '（空）'}
                  {' · '}{entry.old_source ?? 'legacy_unknown'} → {entry.new_source}
                  {' · '}{formatTime(entry.changed_at)}
                </Typography.Text>
              ))}
            </Space>
          ) }]} />
        ) : null}
        {detail.metadata_conflicts?.length ? (
          <Alert type="warning" showIcon message="发现元数据来源冲突" description={
            <Space direction="vertical">
              {detail.metadata_conflicts.map((conflict, index) => (
                <Typography.Text key={`${conflict.field}-${index}`}>
                  {conflict.field}: {conflict.current_value ?? '（空）'}（{conflict.current_source}） / {conflict.candidate_value ?? '（空）'}（{conflict.candidate_source}）
                </Typography.Text>
              ))}
            </Space>
          } />
        ) : null}

        <div>
          <Typography.Text strong>摘要</Typography.Text>
          <p className="pf-muted" style={{ marginTop: 6, whiteSpace: 'pre-wrap' }}>
            {paper.abstract || '（无摘要）'}
          </p>
        </div>
        {paper.keywords ? (
          <div>
            <Typography.Text strong>关键词</Typography.Text>
            <div style={{ marginTop: 6 }}>
              {paper.keywords.split(/[,;，；]/).map((word) => (
                <Tag key={word}>{word.trim()}</Tag>
              ))}
            </div>
          </div>
        ) : null}
      </Space>
    )
  }

  const renderStructured = () => {
    if (!detail) return null
    const structured = detail.structured as Record<string, unknown> | null | undefined
    if (!structured) {
      return <Empty className="pf-empty" description="该论文尚未生成结构化分析" />
    }
    const entries = Object.entries(structured).filter(
      ([key]) =>
        ![
          'filled_fields',
          'paper_id',
          'title',
          'evidence_valid',
          'model',
          'prompt_version',
        ].includes(key),
    )
    return (
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        <Alert
          type="info"
          showIcon
          message="以下内容来自本地模型的原文抽取，引用页码由后端校验；未通过校验的句子不会出现在这里。"
        />
        <Collapse
          defaultActiveKey={entries.slice(0, 3).map(([key]) => key)}
          items={entries.map(([key, value]) => {
            const field = (value ?? {}) as {
              label?: string
              summary?: string
              items?: string[]
              pages?: number[]
              model_cited_pages?: number[]
              verified?: boolean | null
              evidence?: { quote: string; page: number | null; verified: boolean | null }[]
            }
            return {
              key,
              label: (
                <Space size={6}>
                  <span>{field.label || key}</span>
                  {field.verified === true ? (
                    <Tag color="green">证据已核验</Tag>
                  ) : field.verified === false ? (
                    <Tag color="red">证据未通过核验</Tag>
                  ) : (
                    <Tag>未核验</Tag>
                  )}
                </Space>
              ),
              children: (
                <div>
                  {field.summary ? <p style={{ marginTop: 0 }}>{field.summary}</p> : null}
                  {Array.isArray(field.items) && field.items.length ? (
                    <ul style={{ paddingLeft: 18 }}>
                      {field.items.map((item, index) => (
                        <li key={index}>{item}</li>
                      ))}
                    </ul>
                  ) : null}
                  {Array.isArray(field.pages) && field.pages.length ? (
                    <div>
                      <span className="pf-muted">页码（核验后）：</span>
                      {field.pages.map((page) => (
                        <Tag key={page}>p.{page}</Tag>
                      ))}
                      {Array.isArray(field.model_cited_pages) &&
                      field.model_cited_pages.length ? (
                        <span className="pf-muted">
                          {' '}
                          模型原始标注：{field.model_cited_pages.map((p) => `p.${p}`).join('、')}
                        </span>
                      ) : null}
                    </div>
                  ) : null}
                  {Array.isArray(field.evidence) && field.evidence.length ? (
                    <div style={{ marginTop: 8 }}>
                      <div className="pf-muted">原文证据：</div>
                      {field.evidence.map((ev, index) => (
                        <div
                          key={index}
                          style={{
                            borderLeft: '3px solid #d9d9d9',
                            paddingLeft: 8,
                            marginTop: 6,
                          }}
                        >
                          <div>
                            <Tag color={ev.verified === true ? 'green' : 'default'}>
                              {ev.verified === true ? '已比对原文' : '未比对'}
                            </Tag>
                            {ev.page != null ? <Tag>p.{ev.page}</Tag> : null}
                          </div>
                          <div style={{ fontStyle: 'italic' }}>{ev.quote}</div>
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              ),
            }
          })}
        />
      </Space>
    )
  }

  const renderClassification = () => {
    if (!detail) return null
    const classification = detail.classification as Record<string, unknown> | null | undefined
    const tags = detail.tags ?? {}
    return (
      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        {classification ? (
          <Descriptions size="small" column={1} bordered>
            <Descriptions.Item label="一级 / 二级">
              {asText(classification.l1)} · {asText(classification.l2)}
            </Descriptions.Item>
            <Descriptions.Item label="状态">{asText(classification.status)}</Descriptions.Item>
            <Descriptions.Item label="分类路径">
              <Space wrap>
                {(classification.path_names as string[] | undefined)?.map((name) => (
                  <Tag key={name} color="blue">
                    {name}
                  </Tag>
                )) ?? '—'}
              </Space>
            </Descriptions.Item>
          </Descriptions>
        ) : (
          <Empty className="pf-empty" description="尚未生成分类结果" />
        )}
        {Object.keys(tags).length ? (
          Object.entries(tags).map(([group, values]) => (
            <div key={group}>
              <Typography.Text strong>{group}</Typography.Text>
              <div style={{ marginTop: 6 }}>
                {values.map((value) => (
                  <Tag key={value}>{value}</Tag>
                ))}
              </div>
            </div>
          ))
        ) : (
          <Empty className="pf-empty" description="暂无标签" />
        )}
      </Space>
    )
  }

  const renderRaw = () => {
    if (!detail) return null
    const payload = {
      analysis: detail.analysis ?? null,
      download: detail.download ?? null,
      parsed: detail.parsed ?? null,
      structured: detail.structured ?? null,
    }
    return (
      <pre
        className="pf-mono"
        style={{
          maxHeight: '60vh',
          overflow: 'auto',
          background: '#fafbfc',
          border: '1px solid #eef0f4',
          borderRadius: 8,
          padding: 12,
          fontSize: 12,
        }}
      >
        {JSON.stringify(payload, null, 2)}
      </pre>
    )
  }

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={760}
      destroyOnClose
      title={
        detail ? (
          <div>
            <div style={{ fontSize: 15, fontWeight: 600 }}>{detail.paper?.title}</div>
            <div className="pf-muted" style={{ fontSize: 12, marginTop: 2 }}>
              <span className="pf-mono">{detail.paper?.paper_id}</span>
            </div>
          </div>
        ) : (
          '论文详情'
        )
      }
      extra={
        <Space>
          <Button
            size="small"
            icon={<EditOutlined />}
            disabled={!detail}
            onClick={() => paperId && onEdit(paperId)}
          >
            编辑
          </Button>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            disabled={!detail}
            loading={detailQuery.isFetching}
            onClick={() => void detailQuery.refetch()}
          >
            刷新
          </Button>
          <Dropdown
            menu={{
              items: menuItems,
              onClick: ({ key }) => {
                if (!detail) return
                if (key === 'delete') {
                  openDelete()
                } else {
                  actionMutation.mutate(key as PaperAction)
                }
              },
            }}
          >
            <Button size="small" loading={actionMutation.isPending} disabled={!detail}>
              维护
            </Button>
          </Dropdown>
        </Space>
      }
    >
      <QueryState
        loading={detailQuery.isLoading}
        error={detailQuery.error}
        onRetry={() => void detailQuery.refetch()}
        skeletonRows={6}
      >
        {detail ? (
          <Tabs
            items={[
              { key: 'overview', label: '概览', children: renderOverview() },
              {
                key: 'summary',
                label: '中文总结',
                children: paperId ? (
                  <ReportPanel paperId={paperId} reportType="chinese_summary" />
                ) : null,
              },
              {
                key: 'technical',
                label: '技术报告',
                children: paperId ? (
                  <ReportPanel paperId={paperId} reportType="technical_report" />
                ) : null,
              },
              {
                key: 'structured',
                label: '结构化分析',
                children: renderStructured(),
              },
              {
                key: 'classification',
                label: '分类与标签',
                children: renderClassification(),
              },
              { key: 'raw', label: '原始数据', children: renderRaw() },
            ]}
          />
        ) : (
          <Spin />
        )}
      </QueryState>
      {deleteMutation.isPending ? (
        <Alert
          style={{ marginTop: 12 }}
          type="info"
          showIcon
          message="正在删除：先清向量，再删数据库记录，请勿关闭页面。"
        />
      ) : null}

      <Modal
        title="从文献库移除此论文？"
        open={deleteOpen}
        onCancel={() => setDeleteOpen(false)}
        onOk={() => deleteMutation.mutate()}
        okText="确认移除"
        okButtonProps={{ danger: true }}
        confirmLoading={deleteMutation.isPending}
        destroyOnClose
      >
        <p style={{ marginTop: 0 }}>《{truncate(detail?.paper?.title, 90)}》</p>
        <p className="pf-muted" style={{ fontSize: 12 }}>
          会先删除该论文的向量分块，再删除数据库记录。此操作不可撤销。
        </p>
        <Checkbox checked={deleteFile} onChange={(event) => setDeleteFile(event.target.checked)}>
          同时删除本地 PDF 文件（不可恢复）
        </Checkbox>
      </Modal>
    </Drawer>
  )
}
