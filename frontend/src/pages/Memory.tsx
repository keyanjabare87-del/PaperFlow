import { DeleteOutlined, ReloadOutlined } from '@ant-design/icons'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Alert, App, Button, Empty, Popconfirm, Space, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'

import { memoryApi, type MemoryItem } from '../api/memory'

const QUERY_KEY = ['memory', 'list']

export function Memory() {
  const { message } = App.useApp()
  const queryClient = useQueryClient()

  const query = useQuery({
    queryKey: QUERY_KEY,
    queryFn: ({ signal }) => memoryApi.list(signal),
  })

  const remove = useMutation({
    mutationFn: (memoryId: number) => memoryApi.remove(memoryId),
    onSuccess: () => {
      message.success('已删除该条记忆')
      void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
    },
    onError: (error: unknown) => {
      message.error(error instanceof Error ? error.message : '删除失败')
    },
  })

  const columns: ColumnsType<MemoryItem> = [
    {
      title: 'ID',
      dataIndex: 'id',
      width: 72,
    },
    {
      title: '类别',
      dataIndex: 'category',
      width: 110,
      render: (value: string) => <Tag>{value || '—'}</Tag>,
    },
    {
      title: '内容',
      dataIndex: 'memory',
      render: (value: string) => <Typography.Text>{value}</Typography.Text>,
    },
    {
      title: '关键词',
      dataIndex: 'keywords',
      width: 200,
      render: (value: string) => value || '—',
    },
    {
      title: '来源',
      dataIndex: 'source',
      width: 130,
      render: (value: string) => value || '—',
    },
    {
      title: '更新时间',
      dataIndex: 'updated_at',
      width: 180,
      render: (value: string | null) => value || '—',
    },
    {
      title: '操作',
      key: 'actions',
      width: 100,
      render: (_: unknown, row: MemoryItem) => (
        <Popconfirm
          title="删除这条记忆？"
          description="删除后不可恢复，Agent 将不再记得该信息。"
          okText="删除"
          okButtonProps={{ danger: true }}
          cancelText="取消"
          onConfirm={() => remove.mutate(row.id)}
        >
          <Button
            size="small"
            danger
            icon={<DeleteOutlined />}
            loading={remove.isPending && remove.variables === row.id}
          >
            删除
          </Button>
        </Popconfirm>
      ),
    },
  ]

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message="长期记忆由 Agent 在对话中自动抽取，用于跨会话记住你的偏好与项目背景。"
        description="错误的记忆会持续影响对话——发现不准确的条目请直接删除。"
      />
      <Space>
        <Button
          icon={<ReloadOutlined />}
          onClick={() => void query.refetch()}
          loading={query.isFetching}
        >
          刷新
        </Button>
        <Typography.Text type="secondary">共 {query.data?.total ?? 0} 条</Typography.Text>
      </Space>
      <Table<MemoryItem>
        rowKey="id"
        columns={columns}
        dataSource={query.data?.items ?? []}
        loading={query.isLoading}
        pagination={{ pageSize: 20, showSizeChanger: false }}
        locale={{ emptyText: <Empty description="还没有长期记忆" /> }}
      />
    </Space>
  )
}
