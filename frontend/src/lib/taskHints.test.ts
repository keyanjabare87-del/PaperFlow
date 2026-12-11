import { describe, expect, it } from 'vitest'

import { mergeTaskErrors, taskDurationHint, taskErrorItems } from './taskHints'

describe('taskDurationHint', () => {
  it('stays silent for finished tasks', () => {
    expect(taskDurationHint('analyze', 'completed')).toBeNull()
    expect(taskDurationHint('analyze', 'failed')).toBeNull()
    expect(taskDurationHint('analyze', null)).toBeNull()
  })

  it('tells the user the task is queued when pending', () => {
    const hint = taskDurationHint('analyze', 'pending')
    expect(hint?.expectation).toBe('排队中')
    expect(hint?.note).toContain('60–90 秒')
  })

  it('uses measured numbers for known kinds', () => {
    expect(taskDurationHint('analyze', 'running')?.expectation).toContain('60–90 秒')
    expect(taskDurationHint('pipeline', 'running')?.expectation).toContain('85 秒')
    expect(taskDurationHint('reindex', 'running')?.expectation).toContain('6 秒')
  })

  it('falls back without inventing numbers for unknown kinds', () => {
    const hint = taskDurationHint('unknown-kind', 'running')
    expect(hint?.expectation).toBe('耗时取决于任务规模')
    expect(hint?.expectation).not.toMatch(/\d/)
  })
})

describe('taskErrorItems', () => {
  it('normalizes code/message/details', () => {
    const items = taskErrorItems([
      { code: 'MODEL_TIMEOUT', message: '模型超时', stage: 'analyze', paper_id: 'P-1' },
    ])
    expect(items).toHaveLength(1)
    expect(items[0].code).toBe('MODEL_TIMEOUT')
    expect(items[0].message).toBe('模型超时')
    expect(items[0].details).toEqual({ stage: 'analyze', paper_id: 'P-1' })
  })

  it('keeps plain strings and empty input safe', () => {
    expect(taskErrorItems(['boom'])).toEqual([{ code: '', message: 'boom' }])
    expect(taskErrorItems(null)).toEqual([])
    expect(taskErrorItems([])).toEqual([])
  })
})

describe('mergeTaskErrors', () => {
  it('dedupes the same error coming from SSE and the detail API', () => {
    const stored = [{ code: 'X', message: '失败' }]
    const live = [{ code: 'X', message: '失败' }, { code: 'Y', message: '另一个' }]
    expect(mergeTaskErrors(stored, live)).toHaveLength(2)
  })
})
