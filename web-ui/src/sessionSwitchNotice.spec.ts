import { afterEach, describe, expect, it, vi } from 'vitest'
import { DelayedRequestBusyNotice, DelayedSessionSwitchNotice, SessionListRefreshNotice, type SessionSwitchNotice } from './sessionSwitchNotice'

describe('历史会话延迟提示', () => {
  afterEach(() => vi.useRealTimers())

  it('250ms 内完成时不显示切换提示', () => {
    vi.useFakeTimers()
    const visible: Array<SessionSwitchNotice | null> = []
    const notice = new DelayedSessionSwitchNotice(value => visible.push(value))
    notice.start({ requestId: 'fast-1', targetSessionId: 'alpha' })
    vi.advanceTimersByTime(249)
    expect(visible.at(-1)).toBeNull()
    notice.finish('fast-1')
    vi.advanceTimersByTime(1)
    expect(visible.at(-1)).toBeNull()
  })

  it('超过250ms只显示当前切换，旧请求完成不能清除新提示', () => {
    vi.useFakeTimers()
    const visible: Array<SessionSwitchNotice | null> = []
    const notice = new DelayedSessionSwitchNotice(value => visible.push(value))
    notice.start({ requestId: 'old-1', targetSessionId: 'alpha' })
    notice.start({ requestId: 'slow-2', targetSessionId: 'beta' })
    notice.finish('old-1')
    vi.advanceTimersByTime(250)
    expect(visible.at(-1)).toEqual({ requestId: 'slow-2', targetSessionId: 'beta' })
    notice.finish('slow-2')
    expect(visible.at(-1)).toBeNull()
  })

  it('失败在延迟前结束时立即取消提示', () => {
    vi.useFakeTimers()
    const visible: Array<SessionSwitchNotice | null> = []
    const notice = new DelayedSessionSwitchNotice(value => visible.push(value))
    notice.start({ requestId: 'failed-1', targetSessionId: 'beta' })
    notice.finish('failed-1')
    vi.advanceTimersByTime(300)
    expect(visible.at(-1)).toBeNull()
  })
})

describe('历史列表刷新提示', () => {
  afterEach(() => vi.useRealTimers())

  it('自动刷新在250ms内完成不显示提示，切换后的刷新保持静默', () => {
    vi.useFakeTimers()
    const visible: boolean[] = []
    const notice = new SessionListRefreshNotice(value => visible.push(value))
    notice.start('auto-fast', { manual: false, suppress: false })
    vi.advanceTimersByTime(249)
    notice.finish('auto-fast')
    notice.start('after-switch', { manual: false, suppress: true })
    vi.advanceTimersByTime(500)
    expect(visible.every(value => value === false)).toBe(true)
  })

  it('手动刷新立即提示，较慢的自动刷新延迟提示', () => {
    vi.useFakeTimers()
    const visible: boolean[] = []
    const notice = new SessionListRefreshNotice(value => visible.push(value))
    notice.start('manual', { manual: true, suppress: false })
    expect(visible.at(-1)).toBe(true)
    notice.finish('manual')
    notice.start('auto-slow', { manual: false, suppress: false })
    vi.advanceTimersByTime(249)
    expect(visible.at(-1)).toBe(false)
    vi.advanceTimersByTime(1)
    expect(visible.at(-1)).toBe(true)
    notice.finish('auto-slow')
    expect(visible.at(-1)).toBe(false)
  })

  it('旧请求完成不能清除较新列表请求的提示', () => {
    vi.useFakeTimers()
    const visible: boolean[] = []
    const notice = new SessionListRefreshNotice(value => visible.push(value))
    notice.start('old', { manual: false, suppress: false })
    notice.start('new', { manual: true, suppress: false })
    notice.finish('old')
    expect(visible.at(-1)).toBe(true)
    notice.finish('new')
    expect(visible.at(-1)).toBe(false)
  })
})

describe('普通请求忙碌提示', () => {
  afterEach(() => vi.useRealTimers())

  it('250ms 内快速完成不会显示等待或运行提示', () => {
    vi.useFakeTimers()
    const visible: Array<string | null> = []
    const notice = new DelayedRequestBusyNotice(value => visible.push(value))
    notice.start('fast')
    vi.advanceTimersByTime(249)
    notice.finish('fast')
    vi.advanceTimersByTime(1)
    expect(visible.every(value => value === null)).toBe(true)
  })

  it('慢请求超过250ms才显示，并仅由匹配请求结束清除', () => {
    vi.useFakeTimers()
    const visible: Array<string | null> = []
    const notice = new DelayedRequestBusyNotice(value => visible.push(value))
    notice.start('slow')
    vi.advanceTimersByTime(250)
    expect(visible.at(-1)).toBe('slow')
    notice.finish('old')
    expect(visible.at(-1)).toBe('slow')
    notice.finish('slow')
    expect(visible.at(-1)).toBeNull()
  })
})
