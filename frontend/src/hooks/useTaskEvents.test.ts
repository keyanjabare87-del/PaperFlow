import { describe, expect, it } from 'vitest'

import { parseFrame, unseenProgress } from './useTaskEvents'

describe('parseFrame', () => {
  it('parses event + data', () => {
    expect(parseFrame('event: status\ndata: {"status":"running"}')).toEqual({
      event: 'status',
      data: '{"status":"running"}',
    })
  })

  it('defaults to message event and joins multiple data lines', () => {
    expect(parseFrame('data: line1\ndata: line2')).toEqual({
      event: 'message',
      data: 'line1\nline2',
    })
  })

  it('ignores comment/heartbeat frames', () => {
    expect(parseFrame(': keep-alive')).toBeNull()
    expect(parseFrame('event: ping')).toBeNull()
  })

  it('does not choke on unknown fields', () => {
    expect(parseFrame('id: 7\nevent: done\ndata: {}')).toEqual({ event: 'done', data: '{}' })
  })
})

describe('unseenProgress', () => {
  it('drops replayed lines after SSE reconnect', () => {
    expect(unseenProgress(['a', 'b', 'c', 'd'], 4, 2)).toEqual({ lines: ['c', 'd'], seq: 4 })
    expect(unseenProgress(['a', 'b', 'c', 'd'], 4, 4)).toEqual({ lines: [], seq: 4 })
  })
})
