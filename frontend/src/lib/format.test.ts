import { describe, expect, it } from 'vitest'

import { errorText, formatDuration, formatNumber, joinAuthors, truncate } from './format'

describe('format', () => {
  it('formats durations across minute boundary', () => {
    expect(formatDuration(null)).toBe('—')
    expect(formatDuration(0)).toBe('0.00s')
    expect(formatDuration(6.149)).toBe('6.15s')
    expect(formatDuration(85)).toBe('1m 25s')
  })

  it('keeps unknown numbers explicit instead of printing 0', () => {
    expect(formatNumber(null)).toBe('—')
    expect(formatNumber(0)).toBe('0')
    expect(formatNumber(12345)).toBe('12,345')
  })

  it('truncates long text with ellipsis and leaves short text intact', () => {
    expect(truncate('abc', 10)).toBe('abc')
    expect(truncate('abcdefghij', 4)).toBe('abcd…')
    expect(truncate(undefined)).toBe('')
  })

  it('joins author arrays for display', () => {
    expect(joinAuthors(['A', 'B'])).toBe('A, B')
    expect(joinAuthors([])).toBe('—')
    expect(joinAuthors('A, B')).toBe('A, B')
  })

  it('uses the API message for plain errors', () => {
    expect(errorText(new Error('boom'))).toBe('boom')
    expect(errorText('weird')).toBe('未知错误')
  })
})
