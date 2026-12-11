/** 研究 API 解包契约回归测试。
 *
 * 根因回顾：client.request() 已经把后端 envelope 的 `data` 解包返回。
 * researchApi 若再标注 `<{ data: X }>`，页面写 `query.data.data` 就会在
 * 实际运行时拿到 undefined，触发 "Cannot read properties of undefined (reading 'length')"。
 * 本测试钉住"researchApi 返回业务数据本身，不再多包一层 data"的契约。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mockGet = vi.fn()
const mockPost = vi.fn()

vi.mock('./client', () => ({
  apiGet: (...args: unknown[]) => mockGet(...args),
  apiPost: (...args: unknown[]) => mockPost(...args),
}))

import { researchApi } from './research'

describe('researchApi 解包契约', () => {
  beforeEach(() => {
    mockGet.mockReset()
    mockPost.mockReset()
  })

  it('list 直接返回会话数组，不再多包一层 data', async () => {
    const sessions = [{ session_id: 'RS-1', goal: 'g', intent: 'explore', status: 'planning' }]
    mockGet.mockResolvedValue(sessions)

    const result = await researchApi.list()
    expect(result).toBe(sessions)
    expect(Array.isArray(result)).toBe(true)
    expect((result as unknown as Record<string, unknown>).data).toBeUndefined()
  })

  it('get 直接返回会话快照', async () => {
    const snapshot = { session_id: 'RS-1', steps: [], evidence: [] }
    mockGet.mockResolvedValue(snapshot)

    const result = await researchApi.get('RS-1')
    expect(result).toBe(snapshot)
    expect(result.session_id).toBe('RS-1')
  })

  it('create 直接返回快照，页面读 result.session_id', async () => {
    const snapshot = { session_id: 'RS-2', steps: [] }
    mockPost.mockResolvedValue(snapshot)

    const result = await researchApi.create('goal')
    expect(result.session_id).toBe('RS-2')
    expect((result as unknown as Record<string, unknown>).data).toBeUndefined()
  })

  it('synthesis 直接返回综合数据，页面读 result.facts', async () => {
    const synthesis = { facts: [], inferences: [], suggestions: [], semantic_conflicts: [] }
    mockGet.mockResolvedValue(synthesis)

    const result = await researchApi.synthesis('RS-1')
    expect(result.facts).toEqual([])
    expect(result.semantic_conflicts).toEqual([])
  })
})
