import { ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Select, Space, Table, Tag, Tooltip, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'

import { papersApi } from '../api/papers'
import type { PaperSummary } from '../api/types'
import { PageHeader } from '../components/PageHeader'
import { PaperDetailDrawer } from '../components/PaperDetailDrawer'
import { PaperEditModal } from '../components/PaperEditModal'
import { QueryState } from '../components/QueryState'
import { formatTime, truncate } from '../lib/format'
import { quartileColor, rankingLabels } from '../lib/ranking'

const INDEX_OPTIONS = [
  { value: 'indexed', label: '已索引' },
  { value: 'pending', label: '待索引' },
  { value: 'processing', label: '索引中' },
  { value: 'failed', label: '索引失败' },
]

interface Filters {
  keyword: string
  category?: string
  year?: number
  indexStatus?: string
  author: string
}

const EMPTY_FILTERS: Filters = { keyword: '', author: '' }

function IndexTag({ status }: { status?: string }) {
  const map: Record<string, { color: string; text: string }> = {
    indexed: { color: 'green', text: '已索引' },
    pending: { color: 'gold', text: '待索引' },
    processing: { color: 'blue', text: '索引中' },
    failed: { color: 'red', text: '失败' },
  }
  const meta = map[status ?? ''] ?? { color: 'default', text: status || '未知' }
  return <Tag color={meta.color}>{meta.text}</Tag>
}

export function Library() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()

  const [filters, setFilters] = useState<Filters>(EMPTY_FILTERS)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [params, setParams] = useSearchParams()
  const [detailId, setDetailId] = useState<string | null>(params.get('paper'))
  const [editing, setEditing] = useState<PaperSummary | null>(null)

  const facetsQuery = useQuery({
    queryKey: ['paper-facets'],
    queryFn: ({ signal }) => papersApi.facets(signal),
    staleTime: 60_000,
  })

  const papersQuery = useQuery({
    queryKey: ['papers', 'library', filters, page, pageSize],
    queryFn: ({ signal }) =>
      papersApi.list(
        {
          keyword: filters.keyword || undefined,
          category: filters.category,
          year: filters.year,
          author: filters.author || undefined,
          index_status: filters.indexStatus,
          page,
          page_size: pageSize,
        },
        signal,
      ),
    placeholderData: keepPreviousData,
    staleTime: 15_000,
  })

  const categoryOptions = useMemo(
    () =>
      (facetsQuery.data?.categories ?? []).map((item) => ({
        value: String(item.value),
        label: `${item.value}（${item.count}）`,
      })),
    [facetsQuery.data],
  )

  const yearOptions = useMemo(
    () =>
      (facetsQuery.data?.years ?? []).map((item) => ({
        value: Number(item.value),
        label: `${item.value}（${item.count}）`,
      })),
    [facetsQuery.data],
  )

  const updateFilter = <K extends keyof Filters>(key: K, value: Filters[K]) => {
    setFilters((prev) => ({ ...prev, [key]: value }))
    setPage(1)
  }

  const columns: ColumnsType<PaperSummary> = [
    {
      title: '标题',
      dataIndex: 'title',
      ellipsis: true,
      render: (value: string, row) => (
        <div>
          <Tooltip title={value}>
            <Typography.Link onClick={() => setDetailId(row.paper_id)}>
              {truncate(value, 88) || row.paper_id}
            </Typography.Link>
          </Tooltip>
          <div className="pf-muted pf-mono" style={{ fontSize: 11 }}>
            {row.paper_id}
          </div>
        </div>
      ),
    },
    {
      title: '作者',
      dataIndex: 'authors',
      width: 200,
      ellipsis: true,
      render: (value?: string) => (
        <Tooltip title={value}>{truncate(value, 60) || '—'}</Tooltip>
      ),
    },
    {
      title: '年份',
      dataIndex: 'year',
      width: 78,
      render: (value?: number | null) => value ?? '—',
    },
    {
      title: '分类',
      dataIndex: 'category',
      width: 150,
      ellipsis: true,
      render: (value?: string) => value || <span className="pf-muted">未分类</span>,
    },
    {
      title: '分区',
      key: 'ranking',
      width: 220,
      render: (_, row) => {
        const labels = rankingLabels(row.ranking)
        if (!labels) return <span className="pf-muted">—</span>
        return (
          <Tooltip
            title={`CCF 按现行目录 ${row.ranking?.ccf?.catalog_version ?? '—'} 判定；JCR / 中科院年份依据 ${row.ranking?.sci?.year_basis ?? '—'}`}
          >
            <Space size={2} wrap>
              <Tag color={quartileColor(row.ranking?.ccf?.rank)}>{labels.ccf}</Tag>
              <Tag color={quartileColor(row.ranking?.sci?.jcr?.quartile)}>{labels.jcr}</Tag>
              <Tag color={quartileColor(row.ranking?.sci?.cas?.quartile)}>{labels.cas}</Tag>
            </Space>
          </Tooltip>
        )
      },
    },
    {
      title: '索引',
      dataIndex: 'index_status',
      width: 96,
      render: (value?: string) => <IndexTag status={value} />,
    },
    {
      title: '页数',
      dataIndex: 'total_pages',
      width: 76,
      render: (value?: number) => value || '—',
    },
    {
      title: '入库时间',
      dataIndex: 'created_at',
      width: 170,
      render: (value?: string) => <span className="pf-muted">{formatTime(value)}</span>,
    },
    {
      title: '操作',
      key: 'actions',
      width: 140,
      fixed: 'right',
      render: (_, row) => (
        <Space size={4}>
          <Button size="small" type="link" onClick={() => setDetailId(row.paper_id)}>
            详情
          </Button>
          <Button size="small" type="link" onClick={() => setEditing(row)}>
            编辑
          </Button>
        </Space>
      ),
    },
  ]

  const hasFilters =
    Boolean(filters.keyword) ||
    Boolean(filters.author) ||
    Boolean(filters.category) ||
    Boolean(filters.year) ||
    Boolean(filters.indexStatus)

  return (
    <div>
      <PageHeader
        title="我的文献库"
        description="本地论文的元数据、分析与索引状态。所有维护动作都调用后端真实接口，不直接读写 SQLite / Chroma。"
        extra={
          <Space>
            <Button
              icon={<ReloadOutlined />}
              loading={papersQuery.isFetching}
              onClick={() => {
                void papersQuery.refetch()
                void facetsQuery.refetch()
              }}
            >
              刷新
            </Button>
            <Button type="primary" onClick={() => navigate('/discovery')}>
              去发现论文
            </Button>
          </Space>
        }
      />

      <div className="pf-filter-bar">
        <Input
          allowClear
          prefix={<SearchOutlined />}
          placeholder="标题 / 摘要 / 关键词"
          style={{ width: 260 }}
          value={filters.keyword}
          onChange={(event) => updateFilter('keyword', event.target.value)}
        />
        <Input
          allowClear
          placeholder="作者"
          style={{ width: 160 }}
          value={filters.author}
          onChange={(event) => updateFilter('author', event.target.value)}
        />
        <Select
          allowClear
          placeholder="分类"
          style={{ width: 200 }}
          options={categoryOptions}
          loading={facetsQuery.isLoading}
          value={filters.category}
          onChange={(value) => updateFilter('category', value)}
        />
        <Select
          allowClear
          placeholder="年份"
          style={{ width: 140 }}
          options={yearOptions}
          loading={facetsQuery.isLoading}
          value={filters.year}
          onChange={(value) => updateFilter('year', value)}
        />
        <Select
          allowClear
          placeholder="索引状态"
          style={{ width: 140 }}
          options={INDEX_OPTIONS}
          value={filters.indexStatus}
          onChange={(value) => updateFilter('indexStatus', value)}
        />
        {hasFilters ? (
          <Button
            type="link"
            onClick={() => {
              setFilters(EMPTY_FILTERS)
              setPage(1)
            }}
          >
            清空筛选
          </Button>
        ) : null}
        <span className="pf-muted" style={{ marginLeft: 'auto' }}>
          {papersQuery.data ? `共 ${papersQuery.data.total} 篇` : ''}
        </span>
      </div>

      <QueryState
        loading={papersQuery.isLoading}
        error={papersQuery.error}
        empty={Boolean(papersQuery.data && papersQuery.data.total === 0)}
        emptyText={
          hasFilters
            ? '当前筛选条件下没有论文，试试放宽条件'
            : '文献库为空。可以从“论文发现”检索并下载，或用流水线入库。'
        }
        onRetry={() => void papersQuery.refetch()}
        skeletonRows={6}
      >
        <Table
          rowKey="paper_id"
          size="middle"
          columns={columns}
          dataSource={papersQuery.data?.items ?? []}
          scroll={{ x: 1180 }}
          pagination={{
            current: page,
            pageSize,
            total: papersQuery.data?.total ?? 0,
            showSizeChanger: true,
            pageSizeOptions: [10, 20, 50, 100],
            showTotal: (total) => `共 ${total} 篇`,
            onChange: (nextPage, nextSize) => {
              setPage(nextPage)
              if (nextSize !== pageSize) setPageSize(nextSize)
            },
          }}
        />
      </QueryState>

      <PaperDetailDrawer
        paperId={detailId}
        open={Boolean(detailId)}
        onClose={() => {
          setDetailId(null)
          if (params.get('paper')) {
            const next = new URLSearchParams(params)
            next.delete('paper')
            setParams(next, { replace: true })
          }
        }}
        onEdit={(paperId) => {
          const row = papersQuery.data?.items.find((item) => item.paper_id === paperId)
          if (row) setEditing(row)
        }}
        onOpenTask={(taskId) => navigate(`/tasks?task=${encodeURIComponent(taskId)}`)}
      />

      <PaperEditModal
        paper={editing}
        categoryOptions={(facetsQuery.data?.categories ?? []).map((item) => String(item.value))}
        open={Boolean(editing)}
        onClose={() => setEditing(null)}
        onSaved={() => {
          void queryClient.invalidateQueries({ queryKey: ['papers'] })
          void queryClient.invalidateQueries({ queryKey: ['paper-facets'] })
          void queryClient.invalidateQueries({ queryKey: ['dashboard'] })
        }}
      />
    </div>
  )
}
