/**
 * 统一 HTTP 客户端。
 *
 * - Base URL：开发环境走 Vite 代理（`/api/v1`），生产环境同源反向代理；
 * - 鉴权：`X-API-Key` 从 sessionStorage 读取（仅在当前标签页存活，不写入构建产物）；
 * - 错误：统一转换为 ApiError（code/message/status/request_id/details）；
 * - 取消：所有只读方法接受 AbortSignal；
 * - 不记录请求体、不打印 Key、不把后端路径/数据库信息暴露到 UI。
 */
import axios, { AxiosError, type AxiosRequestConfig } from 'axios'

import type { ApiEnvelope, ApiErrorBody } from './types'

export const API_BASE_URL: string = import.meta.env.VITE_API_BASE_URL ?? '/api/v1'
export const ACCESS_KEY_STORAGE = 'paperflow_api_key'

export class ApiError extends Error {
  readonly code: string
  readonly status: number | null
  readonly details?: Record<string, unknown>
  readonly requestId: string | null

  constructor(
    message: string,
    options: {
      code?: string
      status?: number | null
      details?: Record<string, unknown>
      requestId?: string | null
    } = {},
  ) {
    super(message)
    this.name = 'ApiError'
    this.code = options.code ?? 'UNKNOWN_ERROR'
    this.status = options.status ?? null
    this.details = options.details
    this.requestId = options.requestId ?? null
  }
}

/** 最近一次请求的服务端 request_id（用于错误提示与日志排查）。 */
let lastRequestId: string | null = null

export function getLastRequestId(): string | null {
  return lastRequestId
}

const http = axios.create({
  baseURL: API_BASE_URL,
  timeout: 30_000,
  headers: { 'Content-Type': 'application/json' },
})

http.interceptors.request.use((config) => {
  const key = sessionStorage.getItem(ACCESS_KEY_STORAGE)
  if (key) {
    config.headers.set('X-API-Key', key)
  }
  return config
})

export function setAccessKey(key: string | null): void {
  const value = key?.trim() ?? ''
  if (value) sessionStorage.setItem(ACCESS_KEY_STORAGE, value)
  else sessionStorage.removeItem(ACCESS_KEY_STORAGE)
}

export function hasAccessKey(): boolean {
  return Boolean(sessionStorage.getItem(ACCESS_KEY_STORAGE))
}

function normalizeError(error: unknown): ApiError {
  if (error instanceof ApiError) return error

  if (axios.isAxiosError(error)) {
    const axiosError = error as AxiosError<ApiErrorBody>
    const requestId =
      (axiosError.response?.headers?.['x-request-id'] as string | undefined) ??
      lastRequestId

    if (axiosError.code === 'ERR_CANCELED') {
      return new ApiError('请求已取消', { code: 'CANCELLED', requestId })
    }

    const payload = axiosError.response?.data
    if (payload && payload.success === false) {
      return new ApiError(payload.message || '请求失败', {
        code: payload.error_code,
        status: axiosError.response?.status ?? null,
        details: payload.details,
        requestId,
      })
    }

    if (axiosError.response) {
      const status = axiosError.response.status
      const message =
        status === 401 || status === 403
          ? '访问被拒绝：请确认 PaperFlow 的 X-API-Key 是否正确'
          : `后端返回 HTTP ${status}`
      return new ApiError(message, { code: `HTTP_${status}`, status, requestId })
    }

    if (axiosError.code === 'ECONNABORTED') {
      return new ApiError('请求超时：后端可能正在加载模型或处理长任务', {
        code: 'TIMEOUT',
        requestId,
      })
    }

    return new ApiError('无法连接 PaperFlow API（请确认后端已在 127.0.0.1:8600 启动）', {
      code: 'NETWORK_ERROR',
      requestId,
    })
  }

  return new ApiError(error instanceof Error ? error.message : '未知错误')
}

async function request<T>(config: AxiosRequestConfig): Promise<T> {
  try {
    const response = await http.request<ApiEnvelope<T>>(config)
    lastRequestId = (response.headers['x-request-id'] as string | undefined) ?? null
    if (!response.data?.success) {
      // 后端可能用 HTTP 200 + success=false 表达业务失败。此时必须保留
      // error_code / message / details，否则用户只看到"后端返回了非成功响应"，
      // 完全无法诊断（真实原因可能是模型不存在、工具执行失败、recursion 超限）。
      const body = response.data as unknown as Partial<ApiErrorBody> | null
      if (body?.error_code || body?.message) {
        throw new ApiError(body.message || '请求失败', {
          code: body.error_code ?? 'INVALID_ENVELOPE',
          status: response.status,
          details: body.details,
          requestId: lastRequestId,
        })
      }
      throw new ApiError('后端返回了非成功响应', { code: 'INVALID_ENVELOPE' })
    }
    return response.data.data
  } catch (error) {
    throw normalizeError(error)
  }
}

export interface RequestOptions {
  signal?: AbortSignal
  timeout?: number
  params?: Record<string, unknown>
}

export function apiGet<T>(path: string, options: RequestOptions = {}): Promise<T> {
  return request<T>({
    method: 'GET',
    url: path,
    params: options.params,
    signal: options.signal,
    timeout: options.timeout,
  })
}

export function apiPost<T>(
  path: string,
  body?: unknown,
  options: RequestOptions = {},
): Promise<T> {
  return request<T>({
    method: 'POST',
    url: path,
    data: body,
    signal: options.signal,
    timeout: options.timeout,
  })
}

export function apiPut<T>(
  path: string,
  body?: unknown,
  options: RequestOptions = {},
): Promise<T> {
  return request<T>({
    method: 'PUT',
    url: path,
    data: body,
    signal: options.signal,
    timeout: options.timeout,
  })
}

export function apiDelete<T>(path: string, options: RequestOptions = {}): Promise<T> {
  return request<T>({
    method: 'DELETE',
    url: path,
    signal: options.signal,
    timeout: options.timeout,
  })
}
