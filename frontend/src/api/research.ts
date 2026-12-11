/** 研究 Agent API。 */

import { apiGet, apiPost } from './client'
import type {
  ResearchCommandResult,
  ResearchConflictAnalysis,
  ResearchGenerationResult,
  ResearchMemorySnapshot,
  ResearchSession,
  ResearchSnapshot,
  ResearchSubQuestion,
  ResearchSynthesis,
} from './types'

const BASE = '/research'

export const researchApi = {
  create(goal: string, signal?: AbortSignal) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions`,
      { goal },
      { signal },
    )
  },
  list(signal?: AbortSignal) {
    return apiGet<ResearchSession[]>(`${BASE}/sessions`, { signal })
  },
  get(sessionId: string, signal?: AbortSignal) {
    return apiGet<ResearchSnapshot>(`${BASE}/sessions/${encodeURIComponent(sessionId)}`, { signal })
  },
  approve(sessionId: string, approvedStepIds?: string[], modifications?: unknown[]) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/approve`,
      { approved_step_ids: approvedStepIds, modifications: modifications ?? [] },
    )
  },
  run(sessionId: string, confirmedSideEffects = false) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/run`,
      { confirmed_side_effects: confirmedSideEffects, max_steps: 8 },
    )
  },
  cancel(sessionId: string) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/cancel`,
      {},
    )
  },
  retry(sessionId: string, stepId: string, params?: Record<string, unknown>) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/steps/${encodeURIComponent(stepId)}/retry`,
      { params: params ?? {} },
    )
  },
  skip(sessionId: string, stepId: string, reason: string) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/steps/${encodeURIComponent(stepId)}/skip`,
      { reason },
    )
  },
  explain(sessionId: string, signal?: AbortSignal) {
    return apiGet<{ data: Record<string, unknown> }>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/explain`,
      { signal },
    )
  },
  runAsync(sessionId: string, confirmedSideEffects = false) {
    return apiPost<{ task_id: string; duplicate: boolean }>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/run_async`,
      { confirmed_side_effects: confirmedSideEffects, max_steps: 8 },
    )
  },
  pause(sessionId: string) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/pause`, {},
    )
  },
  resume(sessionId: string, checkpointId?: string) {
    return apiPost<ResearchSnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/resume`,
      { checkpoint_id: checkpointId ?? null },
    )
  },
  strategy(sessionId: string, signal?: AbortSignal) {
    return apiGet<{ content: { subquestions: ResearchSubQuestion[]; scope_notes: string[] } }>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/strategy`, { signal },
    )
  },
  memory(sessionId: string, signal?: AbortSignal) {
    return apiGet<ResearchMemorySnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/memory`, { signal },
    )
  },
  savePreference(sessionId: string, key: string, value: unknown) {
    return apiPost<ResearchMemorySnapshot>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/preferences`, { key, value },
    )
  },
  relations(sessionId: string, signal?: AbortSignal) {
    return apiGet<{ relations: {
      relation: string; source: string; from_paper: string; to_paper: string
    }[]; note: string }>(`${BASE}/sessions/${encodeURIComponent(sessionId)}/relations`, { signal })
  },
  command(sessionId: string, text: string, confirmed = false) {
    return apiPost<ResearchCommandResult>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/command`, { text, confirmed },
    )
  },
  generateNarrative(sessionId: string, options: { force?: boolean; useModel?: boolean } = {}) {
    return apiPost<ResearchGenerationResult>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/narrative`,
      { force: options.force ?? false, use_model: options.useModel ?? true },
    )
  },
  analyzeConflicts(sessionId: string, options: { force?: boolean; useModel?: boolean } = {}) {
    return apiPost<ResearchConflictAnalysis>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/conflicts/analyze`,
      { force: options.force ?? false, use_model: options.useModel ?? true },
    )
  },
  synthesis(sessionId: string, signal?: AbortSignal) {
    return apiGet<ResearchSynthesis>(
      `${BASE}/sessions/${encodeURIComponent(sessionId)}/synthesis`,
      { signal },
    )
  },
  eventsUrl(sessionId: string, since = 0) {
    const key = typeof window !== 'undefined' ? sessionStorage.getItem('paperflow_api_key') : null
    const query = new URLSearchParams({ since: String(since) })
    if (key) query.set('api_key', key)
    return `/api/v1${BASE}/sessions/${encodeURIComponent(sessionId)}/events?${query.toString()}`
  },
}
