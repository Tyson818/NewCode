import { describe, expect, it } from 'vitest'
import { formatSessionTime } from './sessionTime'

describe('formatSessionTime', () => {
  it('renders the timestamp in local time with the compact sidebar format', () => {
    const value = '2026-12-07T18:30:00+08:00'
    const local = new Date(value)
    const pad = (part: number) => String(part).padStart(2, '0')
    const expected = `${pad(local.getMonth() + 1)}-${pad(local.getDate())} ${pad(local.getHours())}:${pad(local.getMinutes())}`

    expect(formatSessionTime(value)).toBe(expected)
    expect(formatSessionTime(value)).toMatch(/^\d{2}-\d{2} \d{2}:\d{2}$/)
  })

  it('labels invalid legacy timestamps safely', () => {
    expect(formatSessionTime('not-a-time')).toBe('时间未知')
  })
})
