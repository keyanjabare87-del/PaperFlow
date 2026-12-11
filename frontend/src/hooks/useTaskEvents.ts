/**
 * 任务 SSE 订阅（预留，供后续任务中心使用）。
 *
 * 设计要点：
 * - 使用 fetch + ReadableStream：浏览器原生 EventSource 不能设置 `X-API-Key` 头；
 * - 组件卸载 / taskId 变化时 abort，避免重复连接与内存泄漏；
 * - 断线最多重连 3 次（指数退避）；收到 `done` 或终态后不再重连；
 * - **只读**：前端断开不会取消后端任务，也不伪造进度。
 */
import { useEffect, useRef, useState } from 'react'

import { ACCESS_KEY_STORAGE, API_BASE_URL } from '../api/client'
import type {
  TaskSseDoneEvent,
  TaskSseProgressEvent,
  TaskSseProgressResetEvent,
  TaskSseStatusEvent,
} from '../api/types'

export interface TaskEventState {
  status: TaskSseStatusEvent | null
  lines: string[]
  done: TaskSseDoneEvent | null
  connected: boolean
  error: string | null
}

const INITIAL_STATE: TaskEventState = {
  status: null,
  lines: [],
  done: null,
  connected: false,
  error: null,
}

const MAX_RECONNECT = 3
const MAX_LINES = 200

export interface ParsedFrame {
  event: string
  data: string
}

/** 解析一帧 SSE 文本（导出以便单元测试，行为即线上行为）。 */
export function parseFrame(raw: string): ParsedFrame | null {
  let event = 'message'
  const dataLines: string[] = []
  for (const line of raw.split('\n')) {
    if (!line || line.startsWith(':')) continue
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
  }
  if (!dataLines.length) return null
  return { event, data: dataLines.join('\n') }
}

export function unseenProgress(lines: string[], seq: number | undefined, previousSeq: number) {
  if (seq == null) return { lines, seq: previousSeq }
  if (seq <= previousSeq) return { lines: [], seq: previousSeq }
  return { lines: lines.slice(Math.max(0, lines.length - (seq - previousSeq))), seq }
}

export function useTaskEvents(
  taskId: string | null,
  options: { enabled?: boolean } = {},
): TaskEventState {
  const { enabled = true } = options
  const [state, setState] = useState<TaskEventState>(INITIAL_STATE)
  const progressSeq = useRef(0)

  useEffect(() => {
    if (!taskId || !enabled) {
      setState(INITIAL_STATE)
      return
    }

    let disposed = false
    let controller: AbortController | null = null
    let reconnectTimer: number | null = null
    let attempts = 0
    let finished = false
    progressSeq.current = 0
    setState(INITIAL_STATE)

    const connect = async () => {
      if (disposed || finished) return
      controller = new AbortController()
      const key = sessionStorage.getItem(ACCESS_KEY_STORAGE)
      const headers: Record<string, string> = { Accept: 'text/event-stream' }
      if (key) headers['X-API-Key'] = key

      try {
        const response = await fetch(
          `${API_BASE_URL}/tasks/${encodeURIComponent(taskId)}/events`,
          { headers, signal: controller.signal, cache: 'no-store' },
        )
        if (!response.ok || !response.body) {
          throw new Error(`SSE HTTP ${response.status}`)
        }
        if (disposed) return
        setState((prev) => ({ ...prev, connected: true, error: null }))

        const reader = response.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''

        while (!disposed) {
          const { value, done } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true })
          let boundary = buffer.indexOf('\n\n')
          while (boundary >= 0) {
            const frame = parseFrame(buffer.slice(0, boundary))
            buffer = buffer.slice(boundary + 2)
            if (!frame) {
              boundary = buffer.indexOf('\n\n')
              continue
            }
            // 非 JSON 帧（如后端返回错误页）不能让整个订阅崩掉：
            // 抛异常会被外层 catch 误判为网络问题，触发 3 次重连后放弃。
            let parsed: unknown
            try {
              parsed = JSON.parse(frame.data)
            } catch {
              console.warn('[SSE] 跳过非 JSON 帧：', frame.event)
              boundary = buffer.indexOf('\n\n')
              continue
            }
            if (frame.event === 'status') {
              setState((prev) => ({ ...prev, status: parsed as TaskSseStatusEvent }))
            } else if (frame.event === 'progress') {
              const payload = parsed as TaskSseProgressEvent
              const update = unseenProgress(payload.lines, payload.seq, progressSeq.current)
              if (update.lines.length) {
                progressSeq.current = update.seq
                setState((prev) => ({
                  ...prev,
                  lines: [...prev.lines, ...update.lines].slice(-MAX_LINES),
                }))
              }
            } else if (frame.event === 'progress_reset') {
              // 服务端进度窗口已滚动、丢弃了本客户端没见过的行：替换而非追加，
              // 否则会重复或错位（游标基于 progress_seq 而非 len(progress)）。
              const payload = parsed as TaskSseProgressResetEvent
              if (payload.seq != null) progressSeq.current = payload.seq
              setState((prev) => ({ ...prev, lines: payload.lines.slice(-MAX_LINES) }))
            } else if (frame.event === 'done') {
              finished = true
              setState((prev) => ({
                ...prev,
                done: parsed as TaskSseDoneEvent,
                connected: false,
              }))
            }
            boundary = buffer.indexOf('\n\n')
          }
        }
        if (!disposed && !finished) throw new Error('SSE stream closed before terminal event')
      } catch (error) {
        if (disposed || finished) return
        const aborted = error instanceof DOMException && error.name === 'AbortError'
        if (aborted) return
        attempts += 1
        if (attempts > MAX_RECONNECT) {
          setState((prev) => ({
            ...prev,
            connected: false,
            error: 'SSE 连接已断开（重连次数用尽）',
          }))
          return
        }
        setState((prev) => ({
          ...prev,
          connected: false,
          error: `SSE 连接中断，第 ${attempts} 次重连…`,
        }))
        reconnectTimer = window.setTimeout(connect, 1000 * 2 ** (attempts - 1))
      }
    }

    void connect()

    return () => {
      disposed = true
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      controller?.abort()
    }
  }, [taskId, enabled])

  return state
}
