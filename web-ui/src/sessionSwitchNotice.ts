export interface SessionSwitchNotice {
  requestId: string
  targetSessionId: string
}

/** 延迟展示恢复提示；request ID 和 generation 阻止旧计时器影响后续切换。 */
export class DelayedSessionSwitchNotice {
  private timer: ReturnType<typeof setTimeout> | null = null
  private requestId: string | null = null
  private generation = 0

  constructor(
    private readonly publish: (notice: SessionSwitchNotice | null) => void,
    private readonly delayMs = 250,
  ) {}

  start(notice: SessionSwitchNotice): void {
    this.cancel()
    const generation = ++this.generation
    this.requestId = notice.requestId
    this.timer = setTimeout(() => {
      if (this.generation !== generation || this.requestId !== notice.requestId) return
      this.timer = null
      this.publish(notice)
    }, this.delayMs)
  }

  finish(requestId: string): void {
    if (this.requestId !== requestId) return
    this.cancel()
  }

  reset(): void {
    this.cancel()
  }

  private cancel(): void {
    this.generation += 1
    if (this.timer !== null) clearTimeout(this.timer)
    this.timer = null
    this.requestId = null
    this.publish(null)
  }
}

/** 自动列表刷新延迟提示；手动刷新立即提示，切换后的刷新可保持静默。 */
export class SessionListRefreshNotice {
  private timer: ReturnType<typeof setTimeout> | null = null
  private requestId: string | null = null
  private generation = 0

  constructor(private readonly publish: (visible: boolean) => void, private readonly delayMs = 250) {}

  start(requestId: string, options: { manual: boolean; suppress: boolean }): void {
    this.cancel()
    const generation = ++this.generation
    this.requestId = requestId
    if (options.manual) {
      this.publish(true)
      return
    }
    if (options.suppress) return
    this.timer = setTimeout(() => {
      if (this.generation !== generation || this.requestId !== requestId) return
      this.timer = null
      this.publish(true)
    }, this.delayMs)
  }

  finish(requestId: string): void {
    if (this.requestId !== requestId) return
    this.cancel()
  }

  reset(): void {
    this.cancel()
  }

  private cancel(): void {
    this.generation += 1
    if (this.timer !== null) clearTimeout(this.timer)
    this.timer = null
    this.requestId = null
    this.publish(false)
  }
}

/** 防重复和执行 gate 立即启用；只有持续中的真实请求才延迟显示忙碌状态。 */
export class DelayedRequestBusyNotice {
  private timer: ReturnType<typeof setTimeout> | null = null
  private requestId: string | null = null
  private generation = 0

  constructor(private readonly publish: (requestId: string | null) => void, private readonly delayMs = 250) {}

  start(requestId: string): void {
    this.cancel()
    const generation = ++this.generation
    this.requestId = requestId
    this.timer = setTimeout(() => {
      if (this.generation !== generation || this.requestId !== requestId) return
      this.timer = null
      this.publish(requestId)
    }, this.delayMs)
  }

  finish(requestId: string): void {
    if (this.requestId !== requestId) return
    this.cancel()
  }

  reset(): void {
    this.cancel()
  }

  private cancel(): void {
    this.generation += 1
    if (this.timer !== null) clearTimeout(this.timer)
    this.timer = null
    this.requestId = null
    this.publish(null)
  }
}
