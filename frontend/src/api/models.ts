/**
 * 模型管理：配置 CRUD / 连接测试 / 默认模型 / 任务级绑定 / 用量 / embedding 状态。
 *
 * 安全边界：本模块**从不**接收明文 Key 的返回值（后端只回掩码）。
 * 只在上送 `api_key` 时携带用户刚输入的一次性明文，且不落任何前端存储。
 */
import { apiDelete, apiGet, apiPost, apiPut } from './client'
import type {
  EffectiveModelsData,
  EmbeddingStatusData,
  ModelCapabilitiesData,
  ModelConfigView,
  ModelCreatePayload,
  ModelListData,
  ModelTestResult,
  ModelUpdatePayload,
  ModelUsageData,
} from './types'

export const modelsApi = {
  list(
    params: { kind?: 'chat' | 'embedding'; enabled_only?: boolean } = {},
    signal?: AbortSignal,
  ): Promise<ModelListData> {
    return apiGet<ModelListData>('/models', {
      signal,
      timeout: 15_000,
      params: { ...params },
    })
  },

  create(payload: ModelCreatePayload): Promise<ModelConfigView> {
    return apiPost<ModelConfigView>('/models', payload, { timeout: 20_000 })
  },

  update(configId: string, payload: ModelUpdatePayload): Promise<ModelConfigView> {
    return apiPut<ModelConfigView>(`/models/${encodeURIComponent(configId)}`, payload, {
      timeout: 20_000,
    })
  },

  remove(configId: string): Promise<{ deleted: boolean; config_id: string }> {
    return apiDelete<{ deleted: boolean; config_id: string }>(
      `/models/${encodeURIComponent(configId)}`,
      { timeout: 20_000 },
    )
  },

  test(configId: string): Promise<ModelTestResult> {
    // 测试可能触发一次 1-token 生成，云厂商冷启动 30s 内属正常
    return apiPost<ModelTestResult>(`/models/${encodeURIComponent(configId)}/test`, undefined, {
      timeout: 120_000,
    })
  },

  enable(configId: string): Promise<ModelConfigView> {
    return apiPost<ModelConfigView>(`/models/${encodeURIComponent(configId)}/enable`)
  },

  disable(configId: string): Promise<ModelConfigView> {
    return apiPost<ModelConfigView>(`/models/${encodeURIComponent(configId)}/disable`)
  },

  getDefault(signal?: AbortSignal): Promise<ModelConfigView> {
    return apiGet<ModelConfigView>('/models/default', { signal })
  },

  setDefault(configId: string): Promise<ModelConfigView> {
    return apiPut<ModelConfigView>('/models/default', { config_id: configId })
  },

  capabilities(signal?: AbortSignal): Promise<ModelCapabilitiesData> {
    return apiGet<ModelCapabilitiesData>('/models/capabilities', { signal })
  },

  effective(signal?: AbortSignal): Promise<EffectiveModelsData> {
    return apiGet<EffectiveModelsData>('/models/effective', { signal, timeout: 15_000 })
  },

  bindTask(
    taskType: string,
    configId: string | null,
  ): Promise<{ tasks: EffectiveModelsData['tasks']; bindings: Record<string, string | null> }> {
    return apiPut<{ tasks: EffectiveModelsData['tasks']; bindings: Record<string, string | null> }>(
      `/models/tasks/${encodeURIComponent(taskType)}`,
      { config_id: configId },
    )
  },

  usage(limit = 50, signal?: AbortSignal): Promise<ModelUsageData> {
    return apiGet<ModelUsageData>('/models/usage', { signal, params: { limit } })
  },

  embeddingStatus(signal?: AbortSignal): Promise<EmbeddingStatusData> {
    return apiGet<EmbeddingStatusData>('/models/embedding', { signal })
  },

  ensureEmbeddingMetadata(): Promise<{ status: EmbeddingStatusData }> {
    return apiPost<{ status: EmbeddingStatusData }>('/models/embedding/ensure-metadata')
  },
}
