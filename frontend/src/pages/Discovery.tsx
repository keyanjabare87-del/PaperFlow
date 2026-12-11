import { DownloadOutlined, ExperimentOutlined, LinkOutlined, SearchOutlined } from '@ant-design/icons'
import { useMutation } from '@tanstack/react-query'
import {
  Alert,
  App,
  Button,
  Checkbox,
  Descriptions,
  Divider,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Radio,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { searchApi } from '../api/search'
import type {
  SearchData,
  SearchPayload,
  SearchResultItem,
  SourceName,
} from '../api/types'
import { PageHeader } from '../components/PageHeader'
import { errorText, joinAuthors, truncate } from '../lib/format'

const SOURCE_OPTIONS: Array<{ value: SourceName; label: string }> = [
  { value: 'arxiv', label: 'arXiv' },
  { value: 'openalex', label: 'OpenAlex' },
  { value: 'crossref', label: 'Crossref' },
  { value: 'semantic_scholar', label: 'Semantic Scholar' },
  { value: 'openreview', label: 'OpenReview' },
]

const SOURCE_LABEL: Record<string, string> = {
  arxiv: 'arXiv',
  openalex: 'OpenAlex',
  crossref: 'Crossref',
  semantic_scholar: 'Semantic Scholar',
}

type YearPreset = 'all' | '1' | '3' | '5' | 'custom'

const YEAR_PRESETS: { value: YearPreset; label: string }[] = [
  { value: 'all', label: '不限年份' },
  { value: '1', label: '近 1 年' },
  { value: '3', label: '近 3 年' },
  { value: '5', label: '近 5 年' },
  { value: 'custom', label: '自定义年份' },
]

interface SearchFormValues {
  query: string
  authors?: string
  year_preset?: YearPreset
  year_start?: number
  year_end?: number
  sources?: SourceName[]
  limit: number
  ccf_only: boolean
}

interface PipelineFormValues {
  mode: 'pipeline' | 'download'
  limit: number
  auto_download: boolean
  auto_analyze: boolean
  auto_classify: boolean
}

export function Discovery() {
  const { message, modal } = App.useApp()
  const navigate = useNavigate()
  const [form] = Form.useForm<SearchFormValues>()
  const [pipelineForm] = Form.useForm<PipelineFormValues>()

  const [data, setData] = useState<SearchData | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [pipelineOpen, setPipelineOpen] = useState(false)
  const [ccfOnly, setCcfOnly] = useState(false)

  const searchMutation = useMutation({
    mutationFn: (payload: SearchPayload) => searchApi.search(payload),
    onSuccess: (result) => {
      setData(result)
      setSelected([])
      if (!result.total) message.warning('没有检索到结果，可尝试更宽泛的关键词或放开年份')
      else message.success(`检索到 ${result.total} 篇候选（去重后）`)
    },
    onError: (error) => message.error(errorText(error)),
  })

  const downloadMutation = useMutation({
    mutationFn: (ids: string[]) => searchApi.download(ids, data?.search_id, ccfOnly),
    onSuccess: (task) => {
      message.success(`下载任务已提交：${task.task_id}`)
      navigate(`/tasks?task=${encodeURIComponent(task.task_id)}`)
    },
    onError: (error) => message.error(errorText(error)),
  })

  const pipelineMutation = useMutation({
    mutationFn: (values: PipelineFormValues) => {
      const payload = {
        query: form.getFieldValue('query') as string,
        year_start: form.getFieldValue('year_start') as number | undefined,
        year_end: form.getFieldValue('year_end') as number | undefined,
        limit: values.limit,
        auto_download: values.mode === 'pipeline' ? values.auto_download : true,
        auto_analyze: values.mode === 'pipeline' ? values.auto_analyze : false,
        auto_classify: values.mode === 'pipeline' ? values.auto_classify : false,
        sources: form.getFieldValue('sources') as SourceName[] | undefined,
      }
      return searchApi.pipeline(payload)
    },
    onSuccess: (task) => {
      setPipelineOpen(false)
      message.success(`流水线任务已提交：${task.task_id}`)
      navigate(`/tasks?task=${encodeURIComponent(task.task_id)}`)
    },
    onError: (error) => message.error(errorText(error)),
  })

  const submitSearch = async () => {
    const values = await form.validateFields()
    const authors = (values.authors ?? '')
      .split(/[,，;；]/)
      .map((item) => item.trim())
      .filter(Boolean)
    setCcfOnly(Boolean(values.ccf_only))
    searchMutation.mutate({
      query: values.query,
      authors: authors.length ? authors : undefined,
      year_start: values.year_start,
      year_end: values.year_end,
      sources: values.sources?.length ? values.sources : undefined,
      limit: values.limit,
      ccf_only: Boolean(values.ccf_only),
    })
  }

  const confirmDownload = () => {
    if (!selected.length) return
    modal.confirm({
      title: `下载 ${selected.length} 篇候选论文？`,
      content:
        '仅下载开放获取（Open Access）PDF；已入库或内容重复的候选会被自动跳过。下载在后台任务中进行。',
      okText: '开始下载',
      cancelText: '取消',
      onOk: () => downloadMutation.mutateAsync(selected),
    })
  }

  const columns: ColumnsType<SearchResultItem> = [
    {
      title: '标题',
      dataIndex: 'title',
      render: (value: string, row) => (
        <div>
          <Typography.Text strong style={{ fontSize: 13 }}>
            {truncate(value, 110)}
          </Typography.Text>
          <div style={{ fontSize: 12, marginTop: 2 }}>
            {row.publication ? (
              <Tooltip
                title={
                  row.venue_source === 'llm_extracted'
                    ? `LLM 从原文抽取（${row.venue_evidence_field || '元数据'}）。证据：“${row.venue_evidence || '—'}”`
                    : '来自检索数据源的结构化字段'
                }
              >
                <span>
                  {truncate(row.publication, 70)}
                  {row.venue_source === 'llm_extracted' ? (
                    <Tag color="purple" style={{ marginLeft: 6 }}>
                      LLM 抽取
                    </Tag>
                  ) : null}
                </span>
              </Tooltip>
            ) : (
              <span className="pf-muted">未提供期刊/会议信息</span>
            )}
            {row.ccf?.rank ? <Tag color="blue">CCF-{row.ccf.rank}</Tag> : null}
            {row.sci?.quartile ? <Tag color="red">JCR {row.sci.quartile}</Tag> : null}
            {row.sci?.cas_quartile ? (
              <Tag color="orange">中科院 {row.sci.cas_quartile}区</Tag>
            ) : null}
          </div>
          <Space size={4} style={{ marginTop: 6 }} wrap>
            {(row.sources?.length ? row.sources : [row.source]).map((source) => (
              <Tag key={source} color="blue">
                {SOURCE_LABEL[source] ?? source}
              </Tag>
            ))}
            {row.in_library ? <Tag color="green">已在库中</Tag> : null}
            {row.is_open_access ? (
              <Tag color="cyan">开放获取</Tag>
            ) : (
              <Tag color="orange">可能非 OA</Tag>
            )}
            {row.publication_type ? <Tag>{row.publication_type}</Tag> : null}
          </Space>
        </div>
      ),
    },
    {
      title: '作者',
      dataIndex: 'authors',
      width: 190,
      ellipsis: true,
      render: (value: string[]) => (
        <Tooltip title={joinAuthors(value)}>{truncate(joinAuthors(value), 46)}</Tooltip>
      ),
    },
    {
      title: '年份',
      dataIndex: 'year',
      width: 76,
      sorter: (a, b) => (a.year ?? 0) - (b.year ?? 0),
      render: (value?: number | null) => value ?? '—',
    },
    {
      title: '引用',
      dataIndex: 'citation_count',
      width: 80,
      sorter: (a, b) => (a.citation_count ?? 0) - (b.citation_count ?? 0),
      render: (value?: number | null) =>
        value == null ? <span className="pf-muted">未知</span> : value,
    },
    {
      title: '标识',
      key: 'identifier',
      width: 180,
      render: (_, row) => (
        <div style={{ fontSize: 12 }}>
          {row.doi ? <div className="pf-mono">DOI {row.doi}</div> : null}
          {row.arxiv_id ? <div className="pf-mono">arXiv {row.arxiv_id}</div> : null}
          {!row.doi && !row.arxiv_id ? <span className="pf-muted">无</span> : null}
        </div>
      ),
    },
    {
      title: 'CCF',
      key: 'ccf',
      width: 230,
      render: (_, row) => {
        const verdict = row.ccf
        if (!verdict) return <span className="pf-muted">—</span>
        const color =
          verdict.status === 'CCF-A'
            ? 'green'
            : verdict.status === 'CCF-B'
              ? 'blue'
              : verdict.status === 'CCF-C'
                ? 'cyan'
                : 'default'
        return (
          <Tooltip
            title={
              verdict.matched_entry
                ? `${verdict.matched_entry.abbr}｜${verdict.matched_entry.full_name}｜${verdict.matched_entry.type === 'journal' ? '期刊' : '会议'}｜分类：${verdict.matched_entry.category}｜发布方：${verdict.matched_entry.publisher}｜目录 ${verdict.catalog_version}｜匹配：${verdict.match_mode}｜${verdict.match_note ?? ''}｜SHA256 ${verdict.catalog_source_sha256 ?? '—'}`
                : `${verdict.match_note ?? '无法确认等级'}｜目录 ${verdict.catalog_version || '—'}｜候选出处：${(verdict.venue_candidates ?? []).join(' / ') || '无'}`
            }
          >
            <Space size={3} wrap>
              <Tag color={color}>{verdict.status}</Tag>
              {verdict.matched_entry ? <Tag>{verdict.matched_entry.abbr} · {verdict.matched_entry.category}</Tag> : null}
            </Space>
          </Tooltip>
        )
      },
    },
    {
      title: '相关度',
      dataIndex: 'rank_score',
      width: 90,
      sorter: (a, b) => a.rank_score - b.rank_score,
      render: (value: number) => value.toFixed(3),
    },
    {
      title: '操作',
      key: 'actions',
      width: 130,
      render: (_, row) => (
        <Space size={4}>
          {row.paper_url ? (
            <Button
              size="small"
              type="link"
              icon={<LinkOutlined />}
              href={row.paper_url}
              target="_blank"
              rel="noreferrer"
            >
              原文
            </Button>
          ) : null}
          <Button
            size="small"
            type="link"
            disabled={!row.pdf_url}
            onClick={() => {
              modal.confirm({
                title: '下载这篇论文？',
                content: (
                  <div>
                    <p style={{ marginTop: 0 }}>{truncate(row.title, 100)}</p>
                    <p className="pf-muted" style={{ fontSize: 12 }}>
                      PDF 地址：{row.pdf_url || '未提供'}
                    </p>
                  </div>
                ),
                okText: '下载',
                cancelText: '取消',
                onOk: () => downloadMutation.mutateAsync([row.paper_id]),
              })
            }}
          >
            下载
          </Button>
        </Space>
      ),
    },
  ]

  return (
    <div>
      <PageHeader
        title="论文发现"
        description="多源检索（arXiv / OpenAlex / Crossref / Semantic Scholar），去重后展示候选。下载与流水线均复用后端既有 Service。"
      />

      <Form
        form={form}
        layout="inline"
        className="pf-filter-bar"
        initialValues={{ limit: 8, sources: [], year_preset: 'all' }}
        onFinish={() => void submitSearch()}
      >
        <Form.Item
          name="query"
          rules={[{ required: true, message: '请输入检索主题' }]}
          style={{ flex: '1 1 320px' }}
        >
          <Input
            allowClear
            placeholder="检索主题，例如：vision language model alignment"
            prefix={<SearchOutlined />}
            onPressEnter={() => void submitSearch()}
          />
        </Form.Item>
        <Form.Item name="authors">
          <Input allowClear placeholder="作者（逗号分隔）" style={{ width: 180 }} />
        </Form.Item>
        <Form.Item name="year_preset" label="发表年份">
          <Select
            options={YEAR_PRESETS}
            style={{ width: 130 }}
            onChange={(preset: YearPreset) => {
              const now = new Date().getFullYear()
              const span = preset === 'all' || preset === 'custom' ? null : Number(preset)
              form.setFieldsValue({
                year_start: span ? now - span + 1 : undefined,
                year_end: span ? now : undefined,
              })
            }}
          />
        </Form.Item>
        <Form.Item name="year_start">
          <InputNumber placeholder="起始年" min={1900} max={2100} style={{ width: 100 }} />
        </Form.Item>
        <Form.Item name="year_end">
          <InputNumber placeholder="结束年" min={1900} max={2100} style={{ width: 100 }} />
        </Form.Item>
        <Form.Item name="limit">
          <InputNumber min={1} max={50} style={{ width: 90 }} addonBefore="数量" />
        </Form.Item>
        <Form.Item name="sources" style={{ minWidth: 260 }}>
          <Select
            mode="multiple"
            allowClear
            placeholder="数据源（默认全部）"
            options={SOURCE_OPTIONS}
            maxTagCount="responsive"
            style={{ minWidth: 240 }}
          />
        </Form.Item>
        <Form.Item name="ccf_only" valuePropName="checked">
          <Tooltip title="只保留经 CCF 官方目录确认的 A 类论文（未知等级一律排除）">
            <Checkbox>仅 CCF-A（严格模式）</Checkbox>
          </Tooltip>
        </Form.Item>
        <Form.Item>
          <Space>
            <Button
              type="primary"
              htmlType="submit"
              icon={<SearchOutlined />}
              loading={searchMutation.isPending}
            >
              检索
            </Button>
            <Button
              icon={<ExperimentOutlined />}
              onClick={() => {
                const query = (form.getFieldValue('query') as string | undefined)?.trim()
                if (!query) {
                  message.warning('请先填写检索主题，流水线需要用它来检索论文')
                  return
                }
                pipelineForm.setFieldsValue({
                  mode: 'pipeline',
                  limit: 3,
                  auto_download: true,
                  auto_analyze: true,
                  auto_classify: true,
                })
                setPipelineOpen(true)
              }}
            >
              一键流水线
            </Button>
          </Space>
        </Form.Item>
      </Form>

      {data ? (
        <>
          <div className="pf-filter-bar" style={{ marginTop: 12 }}>
            <Descriptions size="small" column={4} style={{ flex: 1 }}>
              <Descriptions.Item label="去重后">
                {data.total} / 原始 {data.stats.raw_count}
              </Descriptions.Item>
              <Descriptions.Item label="多源合并">
                {data.stats.merge_groups} 组
              </Descriptions.Item>
              <Descriptions.Item label="检索 ID">
                <span className="pf-mono" style={{ fontSize: 12 }}>
                  {data.search_id}
                </span>
              </Descriptions.Item>
              <Descriptions.Item label="耗时">
                {data.stats.elapsed_sources
                  .map((item) => `${SOURCE_LABEL[item.source] ?? item.source} ${item.seconds.toFixed(1)}s`)
                  .join(' · ') || '—'}
              </Descriptions.Item>
            </Descriptions>
            <Space>
              <Button
                type="primary"
                icon={<DownloadOutlined />}
                disabled={!selected.length}
                loading={downloadMutation.isPending}
                onClick={confirmDownload}
              >
                下载选中（{selected.length}）
              </Button>
            </Space>
          </div>

          {data.ccf?.enabled ? (
            <Alert
              style={{ marginTop: 12 }}
              type="success"
              showIcon
              message={
                <span style={{ fontSize: 12 }}>
                  CCF-A 严格模式：{data.ccf.passed} / {data.ccf.evaluated} 篇通过，
                  {data.ccf.excluded_total ?? 0} 篇被排除
                  {Object.keys(data.ccf.excluded ?? {}).length
                    ? `（${Object.entries(data.ccf.excluded ?? {})
                        .map(([k, v]) => `${k}: ${v}`)
                        .join('，')}）`
                    : ''}
                  ｜目录版本：{(data.ccf.catalog_versions ?? []).join('、') || '—'}
                </span>
              }
              description={
                <div>
                  <div>只接受结构化书目来源（Crossref / OpenAlex / Semantic Scholar）提供的出处、官方仓库目录 SHA256 有效、且会议缩写/全名精确匹配的条目。LLM 抽取、arXiv comment、模糊子串、未知、B/C、非收录或歧义均不放行。提交下载与每篇下载前都会用仓库内官方目录再次校验。</div>
                  {data.ccf.rejected?.length ? (
                    <ul style={{ marginBottom: 0, paddingLeft: 20 }}>
                      {data.ccf.rejected.slice(0, 5).map((item, index) => (
                        <li key={`${item.paper_id ?? item.title}-${index}`}>
                          {item.title || item.paper_id || '候选'}：{item.status} · {item.reason || '严格证据不足'}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              }
            />
          ) : null}

          {data.warnings.length ? (
            <Alert
              style={{ marginTop: 12 }}
              type="warning"
              showIcon
              message="部分数据源失败（其余源的结果仍然有效）"
              description={data.warnings
                .map((item) => `${SOURCE_LABEL[item.source] ?? item.source}: ${item.type}`)
                .join('；')}
            />
          ) : null}

          <Table
            style={{ marginTop: 12 }}
            rowKey="paper_id"
            size="middle"
            columns={columns}
            dataSource={data.results}
            scroll={{ x: 1180 }}
            rowSelection={{
              selectedRowKeys: selected,
              onChange: (keys) => setSelected(keys as string[]),
              getCheckboxProps: (row) => ({ disabled: !row.pdf_url }),
            }}
            pagination={{ pageSize: 10, showSizeChanger: true, showTotal: (t) => `共 ${t} 条` }}
            locale={{ emptyText: <Empty description="没有候选论文" /> }}
          />
        </>
      ) : (
        <div className="pf-section-gap">
          <Empty
            className="pf-empty"
            description="输入主题开始检索。检索会实时请求外部数据源，通常需要几秒到十几秒。"
          />
        </div>
      )}

      <Modal
        title="提交处理任务"
        open={pipelineOpen}
        onCancel={() => setPipelineOpen(false)}
        onOk={() => pipelineForm.submit()}
        okText="提交任务"
        confirmLoading={pipelineMutation.isPending}
        destroyOnClose
      >
        <Form
          form={pipelineForm}
          layout="vertical"
          onFinish={(values) => pipelineMutation.mutate(values)}
        >
          <Form.Item name="mode" label="处理方式">
            <Radio.Group>
              <Radio.Button value="pipeline">检索 + 下载 + 分析 + 分类 + 入库</Radio.Button>
              <Radio.Button value="download">只下载</Radio.Button>
            </Radio.Group>
          </Form.Item>
          <Form.Item
            noStyle
            shouldUpdate={(prev, next) => prev.mode !== next.mode}
          >
            {({ getFieldValue }) =>
              getFieldValue('mode') === 'pipeline' ? (
                <>
                  <Form.Item name="limit" label="处理篇数上限">
                    <InputNumber min={1} max={20} style={{ width: '100%' }} />
                  </Form.Item>
                  <Space size={24}>
                    <Form.Item name="auto_download" label="自动下载" valuePropName="checked">
                      <Switch />
                    </Form.Item>
                    <Form.Item name="auto_analyze" label="自动分析" valuePropName="checked">
                      <Switch />
                    </Form.Item>
                    <Form.Item name="auto_classify" label="自动分类" valuePropName="checked">
                      <Switch />
                    </Form.Item>
                  </Space>
                  <Alert
                    type="info"
                    showIcon
                    message="分析使用本地模型（默认 qwen3:4b），每篇约 1 分钟；任务可在任务中心查看进度并取消。"
                  />
                </>
              ) : (
                <>
                  <Form.Item name="limit" label="处理篇数上限">
                    <InputNumber min={1} max={20} style={{ width: '100%' }} />
                  </Form.Item>
                  <Alert
                    type="info"
                    showIcon
                    message="只下载不分析：任务完成后论文不会进入文献库，需要再手动入库。"
                  />
                </>
              )
            }
          </Form.Item>
          <Divider style={{ margin: '8px 0 0' }} />
          <Checkbox defaultChecked disabled style={{ marginTop: 12 }}>
            仅下载开放获取 PDF（后端强制）
          </Checkbox>
        </Form>
      </Modal>
    </div>
  )
}
