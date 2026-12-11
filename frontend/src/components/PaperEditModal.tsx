import { App, AutoComplete, Form, Input, InputNumber, Modal } from 'antd'
import { useEffect } from 'react'

import { papersApi } from '../api/papers'
import type { PaperSummary, PaperUpdatePayload } from '../api/types'
import { errorText } from '../lib/format'

interface PaperEditModalProps {
  paper: PaperSummary | null
  categoryOptions: string[]
  open: boolean
  onClose: () => void
  onSaved: (paperId: string) => void
}

/**
 * 元数据编辑。只提交被修改的字段：
 * 未改动的字段不发请求，避免"打开弹窗再保存"把并发修改覆盖掉。
 */
export function PaperEditModal({
  paper,
  categoryOptions,
  open,
  onClose,
  onSaved,
}: PaperEditModalProps) {
  const { message } = App.useApp()
  const [form] = Form.useForm<PaperUpdatePayload>()

  useEffect(() => {
    if (!open || !paper) return
    form.setFieldsValue({
      title: paper.title,
      authors: paper.authors ?? '',
      year: paper.year ?? undefined,
      category: paper.category ?? '',
      keywords: paper.keywords ?? '',
      abstract: paper.abstract ?? '',
      publication: paper.publication ?? '',
      issn: paper.issn ?? '',
      eissn: paper.eissn ?? '',
      doi: paper.doi ?? '',
      arxiv_id: paper.arxiv_id ?? '',
    })
  }, [open, paper, form])

  const submit = async () => {
    if (!paper) return
    try {
      const values = await form.validateFields()
      const changed: PaperUpdatePayload = {}
      const initial = {
        title: paper.title,
        authors: paper.authors ?? '',
        year: paper.year ?? undefined,
        category: paper.category ?? '',
        keywords: paper.keywords ?? '',
        abstract: paper.abstract ?? '',
        publication: paper.publication ?? '',
        issn: paper.issn ?? '',
        eissn: paper.eissn ?? '',
        doi: paper.doi ?? '',
        arxiv_id: paper.arxiv_id ?? '',
      }
      for (const key of Object.keys(values) as Array<keyof PaperUpdatePayload>) {
        const next = values[key]
        const prev = initial[key as keyof typeof initial]
        if (key === 'year') {
          if ((next ?? null) !== (prev ?? null)) changed.year = (next as number | undefined) ?? null
          continue
        }
        if ((next ?? '') !== (prev ?? '')) {
          // 值类型收窄：这里只会是字符串字段
          ;(changed as Record<string, string>)[key] = String(next ?? '')
        }
      }
      if (!Object.keys(changed).length) {
        message.info('没有修改任何字段')
        return
      }
      const result = await papersApi.update(paper.paper_id, changed)
      message.success(result.message || '元数据已更新')
      onSaved(paper.paper_id)
      onClose()
    } catch (error) {
      if (error && typeof error === 'object' && 'errorFields' in error) return // 表单校验
      message.error(errorText(error))
    }
  }

  return (
    <Modal
      title="编辑论文元数据"
      open={open}
      onCancel={onClose}
      onOk={submit}
      okText="保存修改"
      width={720}
      destroyOnClose
    >
      <Form form={form} layout="vertical" preserve={false}>
        <Form.Item
          name="title"
          label="标题"
          rules={[{ required: true, message: '标题不能为空' }, { max: 500 }]}
        >
          <Input.TextArea autoSize={{ minRows: 1, maxRows: 3 }} />
        </Form.Item>
        <div className="pf-form-grid">
          <Form.Item name="authors" label="作者（逗号分隔）" rules={[{ max: 1000 }]}>
            <Input />
          </Form.Item>
          <Form.Item name="year" label="年份">
            <InputNumber min={1900} max={2100} style={{ width: '100%' }} placeholder="留空表示未知" />
          </Form.Item>
          <Form.Item name="category" label="领域分类">
            {/* 分类词表来自库内已有值，但允许自由输入：不同来源的分类体系不统一 */}
            <AutoComplete
              allowClear
              placeholder="选择或输入分类"
              options={categoryOptions.map((value) => ({ value }))}
              filterOption={(input, option) =>
                String(option?.value ?? '')
                  .toLowerCase()
                  .includes(input.toLowerCase())
              }
            />
          </Form.Item>
        </div>
        <Form.Item name="keywords" label="关键词" rules={[{ max: 1000 }]}>
          <Input placeholder="逗号或分号分隔" />
        </Form.Item>
        <Form.Item
          name="publication"
          label="期刊 / 会议出处"
          tooltip="CCF 与 SCI 分区判定依据；本地导入的 PDF 可在此补录期刊名"
        >
          <Input placeholder="如 IEEE Transactions on Pattern Analysis and Machine Intelligence" />
        </Form.Item>
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
          <Form.Item name="issn" label="ISSN" rules={[{ max: 40 }]}>
            <Input placeholder="如 0028-0836" />
          </Form.Item>
          <Form.Item name="eissn" label="EISSN" rules={[{ max: 40 }]}>
            <Input placeholder="如 1476-4687" />
          </Form.Item>
        </div>
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
          <Form.Item name="doi" label="DOI" rules={[{ max: 300 }]}><Input /></Form.Item>
          <Form.Item name="arxiv_id" label="arXiv ID" rules={[{ max: 100 }]}><Input /></Form.Item>
        </div>
        <Form.Item name="abstract" label="摘要" rules={[{ max: 20000 }]}>
          <Input.TextArea autoSize={{ minRows: 4, maxRows: 12 }} />
        </Form.Item>
      </Form>
      <p className="pf-muted" style={{ margin: 0, fontSize: 12 }}>
        标题变更会同步到分析、分类、下载三张关联表；文件路径、哈希与索引状态不在此处修改。
      </p>
    </Modal>
  )
}
