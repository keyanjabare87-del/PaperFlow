import { FolderOpenOutlined, ScanOutlined } from '@ant-design/icons'
import { useMutation } from '@tanstack/react-query'
import {
  Alert,
  App,
  Button,
  Card,
  Form,
  Input,
  Space,
  Statistic,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useState } from 'react'
import { useNavigate } from 'react-router-dom'

import { importsApi } from '../api/imports'
import type { ImportScanItem } from '../api/types'
import { PageHeader } from '../components/PageHeader'
import { QueryState } from '../components/QueryState'
import { errorText } from '../lib/format'

interface ScanFormValues {
  folder: string
  recursive: boolean
}

const STATUS_META: Record<string, { color: string; text: string }> = {
  ok: { color: 'green', text: '可导入' },
  duplicate: { color: 'gold', text: '文件夹内重复' },
  already_in_library: { color: 'default', text: '库中已有' },
  corrupted: { color: 'red', text: '文件损坏' },
  needs_ocr: { color: 'orange', text: '需要 OCR' },
  unreadable: { color: 'red', text: '无法读取' },
}

export function LocalImport() {
  const { message } = App.useApp()
  const navigate = useNavigate()
  const [form] = Form.useForm<ScanFormValues>()
  const [scan, setScan] = useState<Awaited<ReturnType<typeof importsApi.scan>> | null>(null)
  const [analyze, setAnalyze] = useState(true)

  const scanMutation = useMutation({
    mutationFn: (values: ScanFormValues) =>
      importsApi.scan({ folder: values.folder, recursive: values.recursive }),
    onSuccess: (result) => {
      setScan(result)
      const summary = result.summary
      message.success(
        `扫描完成：找到 ${summary.found} 个 PDF，可导入 ${summary.valid} 个` +
          `（库中已有 ${summary.already_in_library}，损坏 ${summary.corrupted}，需要 OCR ${summary.needs_ocr}）`,
      )
    },
    onError: (error) => message.error(errorText(error)),
  })

  const startMutation = useMutation({
    mutationFn: (files?: string[]) =>
      importsApi.start({
        folder: form.getFieldValue('folder'),
        files,
        recursive: form.getFieldValue('recursive') ?? true,
        analyze,
        classify: analyze,
        skip_existing: true,
      }),
    onSuccess: (task) => {
      message.success(`导入任务已提交：${task.task_id}`)
      navigate(`/tasks?task=${encodeURIComponent(task.task_id)}`)
    },
    onError: (error) => message.error(errorText(error)),
  })

  const columns: ColumnsType<ImportScanItem> = [
    {
      title: '文件',
      dataIndex: 'filename',
      ellipsis: true,
      render: (value: string, row) => (
        <div>
          <Tooltip title={row.path}>
            <Typography.Text>{value}</Typography.Text>
          </Tooltip>
          <div className="pf-muted" style={{ fontSize: 12 }}>
            {(row.size_bytes / 1024 / 1024).toFixed(2)} MB · hash {row.sha256.slice(0, 10)}
          </div>
        </div>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 120,
      render: (value: string, row) => (
        <Tooltip title={row.error}>
          <Tag color={STATUS_META[value]?.color}>{STATUS_META[value]?.text ?? value}</Tag>
        </Tooltip>
      ),
    },
    {
      title: '页数',
      dataIndex: 'pages',
      width: 76,
      render: (value?: number | null) => value ?? '—',
    },
    {
      title: '年份',
      dataIndex: 'year',
      width: 76,
      render: (value?: number | null) => value ?? '—',
    },
    {
      title: 'CCF',
      dataIndex: 'ccf_status',
      width: 110,
      render: (value?: string) =>
        value ? (
          <Tag color={value === 'CCF-A' ? 'green' : value === 'CCF-B' ? 'blue' : 'default'}>
            {value}
          </Tag>
        ) : (
          <span className="pf-muted">未知</span>
        ),
    },
    {
      title: 'DOI',
      dataIndex: 'doi',
      ellipsis: true,
      render: (value?: string | null) =>
        value ? (
          <span className="pf-mono" style={{ fontSize: 12 }}>
            {value}
          </span>
        ) : (
          <span className="pf-muted">—</span>
        ),
    },
  ]

  const summary = scan?.summary

  return (
    <div>
      <PageHeader
        title="本地文件夹导入"
        description="扫描本机文件夹里的 PDF：先预览（只读），确认后再批量解析、摘要、分类并建立向量索引。原始文件不会被移动、重命名或删除。"
      />

      <Card size="small" title="1) 选择目录" style={{ marginBottom: 16 }}>
        <Form
          form={form}
          layout="inline"
          initialValues={{ recursive: true }}
          onFinish={(values) => scanMutation.mutate(values)}
        >
          <Form.Item
            name="folder"
            rules={[{ required: true, message: '请填写文件夹绝对路径' }]}
            style={{ flex: '1 1 420px' }}
          >
            <Input placeholder="例如 D:\Research\Papers" prefix={<FolderOpenOutlined />} />
          </Form.Item>
          <Form.Item name="recursive" valuePropName="checked">
            <Switch checkedChildren="递归" unCheckedChildren="仅当前层" />
          </Form.Item>
          <Form.Item>
            <Button
              type="primary"
              htmlType="submit"
              icon={<ScanOutlined />}
              loading={scanMutation.isPending}
            >
              扫描预览
            </Button>
          </Form.Item>
        </Form>
        <Alert
          style={{ marginTop: 12 }}
          type="info"
          showIcon
          message="扫描是只读的：只计算文件 hash、打开 PDF 校验页数与文本层，不写入任何数据。"
        />
      </Card>

      {summary ? (
        <Card
          size="small"
          title="2) 导入预览"
          style={{ marginBottom: 16 }}
          extra={
            <Space>
              <Tooltip title="生成结构化摘要与自动分类都会调用本地模型，每篇约 1 分钟">
                <Space size={6}>
                  <span className="pf-muted">同时生成摘要与分类</span>
                  <Switch checked={analyze} onChange={setAnalyze} />
                </Space>
              </Tooltip>
              <Button
                type="primary"
                disabled={!summary.valid}
                loading={startMutation.isPending}
                onClick={() => startMutation.mutate(undefined)}
              >
                导入 {summary.valid} 篇
              </Button>
            </Space>
          }
        >
          <div className="pf-stat-grid" style={{ marginBottom: 12 }}>
            <Card size="small">
              <Statistic title="找到 PDF" value={summary.found} suffix="个" />
            </Card>
            <Card size="small">
              <Statistic title="可导入" value={summary.valid} suffix="个" />
            </Card>
            <Card size="small">
              <Statistic title="库中已有" value={summary.already_in_library} suffix="个" />
            </Card>
            <Card size="small">
              <Statistic title="损坏 / 需 OCR" value={summary.corrupted + summary.needs_ocr} suffix="个" />
            </Card>
          </div>
          {summary.truncated ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message="文件数量超过单次扫描上限，仅扫描了前一部分"
            />
          ) : null}
          <QueryState
            empty={!scan?.items.length}
            emptyText="该目录下没有 PDF"
          >
            <Table
              rowKey="path"
              size="small"
              columns={columns}
              dataSource={scan?.items ?? []}
              pagination={{ pageSize: 10, showSizeChanger: true }}
              scroll={{ x: 900 }}
            />
          </QueryState>
        </Card>
      ) : null}

      <Card size="small" title="说明">
        <Space direction="vertical" size={6} style={{ width: '100%' }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            · 导入会在文献库目录保存一份副本（data/papers/imported/），原文件保持原样；
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            · 文件 hash 相同的论文会被跳过（可增量重复导入）；
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            · 扫描版 PDF（无文本层）本项目没有 OCR 能力，会被标记为“需要 OCR”并跳过；
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            · 导入任务在后台执行，可在任务中心查看逐篇进度、失败原因与重试；
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            · 导入后的索引状态可在文献库页面查看。
          </Typography.Text>
        </Space>
      </Card>
    </div>
  )
}
