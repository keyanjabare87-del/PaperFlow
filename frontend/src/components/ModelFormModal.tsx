import { InfoCircleOutlined } from '@ant-design/icons'
import { Alert, App, Form, Input, InputNumber, Modal, Segmented, Select, Switch, Tooltip } from 'antd'
import { useEffect, useMemo } from 'react'

import { modelsApi } from '../api/models'
import type {
  ModelConfigView,
  ModelCreatePayload,
  ModelUpdatePayload,
  ProviderInfo,
} from '../api/types'
import { errorText } from '../lib/format'

interface ModelFormValues {
  provider: string
  kind: 'chat' | 'embedding'
  display_name?: string
  model_name: string
  base_url?: string
  api_version?: string
  api_key?: string
  timeout_s: number
  temperature: number
  max_tokens: number
  make_default: boolean
}

interface ModelFormModalProps {
  open: boolean
  editing: ModelConfigView | null
  providers: ProviderInfo[]
  onClose: () => void
  onSaved: () => void
}

/**
 * 新增 / 编辑模型配置。
 *
 * Key 处理规则（与后端契约一致）：
 * - 新增：必须填写（本地 Ollama 除外）；
 * - 编辑：留空 = 保留旧凭证，不显示、不回填真实值；填新值 = 覆盖。
 */
export function ModelFormModal({
  open,
  editing,
  providers,
  onClose,
  onSaved,
}: ModelFormModalProps) {
  const { message } = App.useApp()
  const [form] = Form.useForm<ModelFormValues>()
  const isEdit = Boolean(editing)

  const provider = Form.useWatch('provider', form)
  const kind = Form.useWatch('kind', form)
  const currentProvider = useMemo(
    () => providers.find((item) => item.provider === provider),
    [providers, provider],
  )

  useEffect(() => {
    if (!open) return
    if (editing) {
      form.setFieldsValue({
        provider: editing.provider,
        kind: editing.kind,
        display_name: editing.display_name,
        model_name: editing.model_name,
        base_url: editing.base_url,
        api_version: editing.api_version,
        api_key: '',
        timeout_s: editing.timeout_s,
        temperature: editing.temperature,
        max_tokens: editing.max_tokens,
        make_default: false,
      })
    } else {
      form.setFieldsValue({
        provider: 'ollama',
        kind: 'chat',
        display_name: '',
        model_name: '',
        base_url: '',
        api_version: '',
        api_key: '',
        timeout_s: 120,
        temperature: 0.2,
        max_tokens: 0,
        make_default: false,
      })
    }
  }, [open, editing, form])

  const submit = async () => {
    try {
      const values = await form.validateFields()
      if (editing) {
        const payload: ModelUpdatePayload = {
          display_name: values.display_name || undefined,
          model_name: values.model_name,
          base_url: values.base_url || undefined,
          api_version: values.api_version || undefined,
          timeout_s: values.timeout_s,
          temperature: values.temperature,
          max_tokens: values.max_tokens,
          make_default: values.make_default,
        }
        // 只有用户真的输入了新 Key 才上送：空串表示"保持原值"
        if (values.api_key) payload.api_key = values.api_key
        await modelsApi.update(editing.id, payload)
        message.success('模型配置已更新')
      } else {
        const payload: ModelCreatePayload = {
          provider: values.provider,
          kind: values.kind,
          model_name: values.model_name,
          display_name: values.display_name || undefined,
          base_url: values.base_url || undefined,
          api_version: values.api_version || undefined,
          timeout_s: values.timeout_s,
          temperature: values.temperature,
          max_tokens: values.max_tokens,
          make_default: values.make_default,
        }
        if (values.api_key) payload.api_key = values.api_key
        await modelsApi.create(payload)
        message.success('模型配置已创建')
      }
      onSaved()
      onClose()
    } catch (error) {
      if (error && typeof error === 'object' && 'errorFields' in error) return
      message.error(errorText(error))
    }
  }

  const requiresKey = currentProvider?.requires_key ?? true

  return (
    <Modal
      title={isEdit ? '编辑模型配置' : '新增模型配置'}
      open={open}
      onCancel={onClose}
      onOk={submit}
      okText={isEdit ? '保存修改' : '创建配置'}
      width={720}
      destroyOnClose
    >
      <Form form={form} layout="vertical" preserve={false}>
        <div className="pf-form-grid">
          <Form.Item name="provider" label="供应商" rules={[{ required: true }]}>
            <Select
              disabled={isEdit}
              options={providers.map((item) => ({
                value: item.provider,
                label: item.local ? `${item.label}（本地）` : item.label,
              }))}
              onChange={() => {
                // 新增时切换供应商，清空 Base URL 让后端用该供应商默认值
                if (!isEdit) form.setFieldValue('base_url', '')
              }}
            />
          </Form.Item>

          <Form.Item name="kind" label="用途">
            <Segmented
              disabled={isEdit}
              options={[
                { value: 'chat', label: '对话模型' },
                { value: 'embedding', label: '向量模型' },
              ]}
            />
          </Form.Item>

          <Form.Item
            name="model_name"
            label="模型 ID（厂商侧名称）"
            rules={[{ required: true, message: '请填写模型 ID' }]}
          >
            <Input placeholder={kind === 'embedding' ? 'nomic-embed-text' : 'qwen3:4b'} />
          </Form.Item>

          <Form.Item name="display_name" label="显示名称（可选）">
            <Input placeholder="例如：本地 Qwen3 4B" />
          </Form.Item>
        </div>

        {currentProvider?.capabilities ? (
          <Alert
            style={{ marginBottom: 16 }}
            type="info"
            showIcon
            icon={<InfoCircleOutlined />}
            message={
              <span style={{ fontSize: 12 }}>
                能力：流式 {currentProvider.capabilities.streaming ? '支持' : '不支持'} · 结构化输出{' '}
                {currentProvider.capabilities.structured_output} · Tool Calling{' '}
                {currentProvider.capabilities.tool_calling ? '支持' : '未声明'}
              </span>
            }
            description={
              currentProvider.capabilities.notes?.length ? (
                <span style={{ fontSize: 12 }}>{currentProvider.capabilities.notes.join('；')}</span>
              ) : null
            }
          />
        ) : null}

        <Form.Item
          name="base_url"
          label="Base URL"
          tooltip="留空则使用供应商默认地址；自定义供应商必须填写"
        >
          <Input placeholder={currentProvider?.default_base_url || 'https://example.com/v1'} />
        </Form.Item>

        <div className="pf-form-grid">
          <Form.Item name="api_version" label="API Version（可选）">
            <Input placeholder={currentProvider?.default_api_version || '默认'} />
          </Form.Item>
          <Form.Item
            name="api_key"
            label={
              <span>
                API Key{' '}
                {requiresKey ? <span style={{ color: '#cf1322' }}>*</span> : <span className="pf-muted">（本地模型可留空）</span>}
              </span>
            }
            rules={
              requiresKey && !isEdit
                ? [{ required: true, message: '该供应商需要 API Key' }]
                : undefined
            }
            extra={
              isEdit
                ? editing?.has_key
                  ? `已保存：${editing.key_hint || '已加密'}；留空保持不变，填写则覆盖`
                  : '当前未保存 Key；填写后加密保存'
                : '仅提交一次，后端加密存储；不会回传明文，也不写入前端存储'
            }
          >
            <Input.Password autoComplete="new-password" placeholder={isEdit ? '留空保持不变' : 'sk-...'} />
          </Form.Item>
        </div>

        <div className="pf-form-grid">
          <Form.Item name="timeout_s" label="超时（秒）">
            <InputNumber min={1} max={600} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item
            name="temperature"
            label={
              <span>
                Temperature{' '}
                <Tooltip title="论文结构化抽取建议 0–0.3；过高会降低引用一致性">
                  <InfoCircleOutlined />
                </Tooltip>
              </span>
            }
          >
            <InputNumber min={0} max={2} step={0.1} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item name="max_tokens" label="Max Tokens（0 = 供应商默认）">
            <InputNumber min={0} max={200000} step={256} style={{ width: '100%' }} />
          </Form.Item>
        </div>

        <Form.Item name="make_default" label="设为默认模型" valuePropName="checked">
          <Switch />
        </Form.Item>

        {currentProvider && !currentProvider.local ? (
          <Alert
            type="warning"
            showIcon
            message="云端模型提示"
            description="选择云端供应商意味着论文文本会发送到该服务商。系统不会自动切换云端；只有把该配置设为默认或绑定任务后才会被调用。"
          />
        ) : null}
      </Form>
    </Modal>
  )
}
