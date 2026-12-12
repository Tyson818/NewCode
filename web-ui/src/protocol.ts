export type Choice = 'n' | 'o' | 's'

export interface Envelope {
  type: string
  seq: number
  request_id?: string
  session_id?: string
  payload: Record<string, unknown>
}

export interface SavedSessionSummary {
  session_id: string
  title: string
  updated_at: string
  message_count: number
}

/** 仅在服务端确认新 session ID 后置顶，并保持其他会话的相对顺序。 */
export function sessionsWithConfirmedNewChat(
  rows: SavedSessionSummary[], sessionId: string | null, updatedAt: string,
): SavedSessionSummary[] {
  if (!sessionId) return rows
  const existing = rows.find(row => row.session_id === sessionId)
  const created = existing
    ? { ...existing, title: '新聊天' }
    : { session_id: sessionId, title: '新聊天', updated_at: updatedAt, message_count: 0 }
  return [created, ...rows.filter(row => row.session_id !== sessionId)]
}

/** 只应用当前最新请求的列表快照，并保持服务端按 session ID 给出的顺序。 */
export function sessionRowsForLatestResponse(
  current: SavedSessionSummary[], event: Envelope, latestRequestId: string | null,
): SavedSessionSummary[] | null {
  if (event.type !== 'session.listed' || !latestRequestId || event.request_id !== latestRequestId) return null
  const rows = event.payload.sessions
  return Array.isArray(rows) ? rows as SavedSessionSummary[] : current
}

export interface RecycledSessionSummary {
  session_id: string
  title: string
  deleted_at: string
  message_count: number
}

/** 生成与服务端固定契约一致的会话重排请求；客户端不发送路径或排序数组。 */
export function createSessionReorderMessage(requestId: string, sessionId: string, beforeSessionId: string | null) {
  return { type: 'session.reorder', request_id: requestId, session_id: sessionId, before_session_id: beforeSessionId }
}

/** 普通删除只传归档 ID，服务端自行解析工作区内受管理的归档路径。 */
export function createSessionTrashMessage(requestId: string, sessionId: string) {
  return { type: 'session.trash', request_id: requestId, session_id: sessionId }
}

/** 重命名只传会话 ID 与用户标题，不传归档路径。 */
export function createSessionRenameMessage(requestId: string, sessionId: string, title: string) {
  return { type: 'session.rename', request_id: requestId, session_id: sessionId, title }
}

export function normalizeSessionTitle(value: string): string | null {
  const title = value.trim()
  return title.length > 0 && title.length <= 64 && !/[\u0000-\u001f\u007f]/.test(title) ? title : null
}

/** 新聊天只在同一 /clear 请求的权威空会话快照到达后确认。 */
export function newChatSnapshotMatches(pending: { requestId: string; previousSessionId: string }, event: Envelope): boolean {
  return event.type === 'session.snapshot' && event.request_id === pending.requestId &&
    typeof event.session_id === 'string' && event.session_id.length > 0 &&
    event.session_id !== pending.previousSessionId && event.payload.session_id === event.session_id &&
    event.payload.busy === false && Array.isArray(event.payload.messages) && event.payload.messages.length === 0
}

export interface PendingSessionRestore {
  requestId: string
  targetSessionId: string
}

/** 侧栏切换期间只接受与 /resume 请求及目标会话双重匹配的快照。 */
export function sessionRestoreSnapshotMatches(pending: PendingSessionRestore, event: Envelope): boolean {
  return event.type === 'session.snapshot' && event.request_id === pending.requestId &&
    event.session_id === pending.targetSessionId && event.payload.session_id === pending.targetSessionId
}

export function canSelectSavedSession(connected: boolean, busy: boolean, permissionPending: boolean,
  restoring: boolean): boolean {
  return connected && !busy && !permissionPending && !restoring
}

export function shouldShowStopButton(busy: boolean, sessionSwitching: boolean): boolean {
  return busy && !sessionSwitching
}

export function composerPrimaryLabel(busy: boolean, showBusyLabel: boolean, sessionSwitching: boolean, stopping: boolean): string {
  if (stopping) return '停止请求中'
  return busy && showBusyLabel && !sessionSwitching ? '运行中' : '发送'
}

const requestScopedEventTypes = new Set([
  'turn.accepted', 'turn.rejected', 'message.user', 'assistant.delta', 'assistant.final',
  'tool.started', 'tool.finished', 'tool.error', 'permission.required', 'permission.accepted', 'permission.resolved',
  'command.output', 'command.error', 'turn.stopped', 'session.state', 'session.listed',
  'session.trash_listed', 'session.reordered', 'session.renamed', 'session.trashed', 'session.trash.restored', 'session.trash.deleted',
])

export function isRequestScopedEvent(type: string): boolean {
  return requestScopedEventTypes.has(type)
}

export function belongsToActiveRequest(type: string, eventRequestId: string | undefined, activeRequestId: string | null): boolean {
  return !isRequestScopedEvent(type) || (typeof eventRequestId === 'string' && eventRequestId === activeRequestId)
}

export interface ChatEntry {
  id: string
  role: string
  content: string
  pending?: boolean
  keepOnSnapshot?: boolean
  sessionId?: string
  previewTruncated?: boolean
  messageId?: string
  requestId?: string
  streamId?: string
  contentSha256?: string
  incomplete?: boolean
  stoppedPartial?: boolean
}

export async function sha256Hex(value: string): Promise<string | null> {
  if (!globalThis.crypto?.subtle) return null
  const digest = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(value))
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
}

export async function snapshotReplyMatches(
  entry: ChatEntry,
  expectedBytes: number,
  expectedSha256?: string,
): Promise<boolean> {
  if (entry.previewTruncated || !Number.isSafeInteger(expectedBytes) || expectedBytes < 0) return false
  const bytes = new TextEncoder().encode(entry.content).byteLength
  if (bytes !== expectedBytes || !entry.contentSha256) return false
  const digest = await sha256Hex(entry.content)
  return digest !== null && entry.contentSha256 === digest && (!expectedSha256 || expectedSha256 === digest)
}

/** 只根据同一会话、同一请求的取消终态标记片段，另行核对已收到的字节。 */
export async function finishStoppedReply(entry: ChatEntry, event: Envelope): Promise<void> {
  if (entry.role !== 'assistant' || !entry.pending || event.type !== 'turn.stopped' ||
      !event.request_id || event.request_id !== entry.requestId ||
      !event.session_id || event.session_id !== entry.sessionId) return
  entry.pending = false
  entry.incomplete = true
  if (event.payload.code !== 'turn_cancelled' || event.payload.reason !== 'user_cancelled') return
  entry.stoppedPartial = true
  const digest = await sha256Hex(entry.content)
  entry.incomplete = !digest || digest !== event.payload.output_sha256 ||
    new TextEncoder().encode(entry.content).byteLength !== event.payload.output_bytes
}

export interface AssistantStreamBuffer {
  chunks: Map<number, string>
  nextIndex: number
  rendered: string
  malformed: boolean
}

export function createAssistantStreamBuffer(): AssistantStreamBuffer {
  return { chunks: new Map(), nextIndex: 0, rendered: '', malformed: false }
}

/** 按块序号幂等接收流；重复块不重复拼接，缺块不会被误判为完整。 */
export function recordAssistantChunk(
  state: AssistantStreamBuffer,
  index: number,
  text: string,
  replace = false,
): AssistantStreamBuffer {
  if (replace) {
    state.chunks.clear()
    state.nextIndex = 0
    state.rendered = ''
    state.malformed = false
  }
  if (!Number.isSafeInteger(index) || index < 0 || typeof text !== 'string') {
    state.malformed = true
    return state
  }
  const existing = state.chunks.get(index)
  if (existing !== undefined) {
    if (existing !== text) state.malformed = true
    return state
  }
  state.chunks.set(index, text)
  while (state.chunks.has(state.nextIndex)) {
    state.rendered += state.chunks.get(state.nextIndex) ?? ''
    state.nextIndex += 1
  }
  return state
}

export function assistantStreamComplete(state: AssistantStreamBuffer, expectedChunks: number, expectedBytes: number): boolean {
  return !state.malformed && Number.isSafeInteger(expectedChunks) && expectedChunks >= 0 &&
    Number.isSafeInteger(expectedBytes) && expectedBytes >= 0 &&
    state.chunks.size === expectedChunks && state.nextIndex === expectedChunks &&
    new TextEncoder().encode(state.rendered).byteLength === expectedBytes
}

export const MAX_DISPLAY_MESSAGES = 80

export function limitChatHistory(entries: ChatEntry[], maxMessages = MAX_DISPLAY_MESSAGES): { entries: ChatEntry[]; truncated: boolean } {
  if (!Number.isSafeInteger(maxMessages) || maxMessages < 1) throw new RangeError('max_messages_invalid')
  if (entries.length <= maxMessages) return { entries, truncated: false }
  return { entries: entries.slice(-maxMessages), truncated: true }
}

/** 判断聊天滚动容器是否仍处于底部附近，供流式输出决定是否跟随。 */
export function isChatNearBottom(scrollHeight: number, scrollTop: number, clientHeight: number, threshold = 72): boolean {
  return scrollHeight - scrollTop - clientHeight <= threshold
}

export function shouldSendComposer(event: Pick<KeyboardEvent, 'key' | 'shiftKey' | 'isComposing' | 'keyCode' | 'repeat'>,
  composing: boolean, canSubmit: boolean): boolean {
  return canSubmit && event.key === 'Enter' && !event.shiftKey && !event.repeat &&
    !composing && !event.isComposing && event.keyCode !== 229
}

/**
 * 快照可能因展示预算短于当前页面已收到的内容；当前 session 的页面记录优先保留。
 * 同一条被快照截短的消息不会覆盖页面上较完整的文本，工具记录仍由右侧独立投影。
 */
export function mergeSnapshotChat(messages: unknown, current: ChatEntry[], sessionId: string): ChatEntry[] {
  const snapshot: ChatEntry[] = Array.isArray(messages) ? messages.flatMap((item, index) => {
    const row = item && typeof item === 'object' ? item as Record<string, unknown> : {}
    const role = String(row.role ?? 'system')
    const content = String(row.content ?? '')
    // 服务端快照应已排除工具消息；这里再防御旧快照/错误投影，避免空助手气泡和 JSON 重复。
    if ((role !== 'user' && role !== 'assistant') || !content.trim()) return []
    const messageId = typeof row.message_id === 'string' ? row.message_id : undefined
    const requestId = typeof row.request_id === 'string' ? row.request_id : undefined
    return [{
      id: messageId ?? `snapshot-${index}`, role, content,
      previewTruncated: row.truncated === true, sessionId,
      messageId, requestId,
      contentSha256: typeof row.content_sha256 === 'string' && /^[0-9a-f]{64}$/.test(row.content_sha256)
        ? row.content_sha256 : undefined,
    }]
  }) : []
  // 某些本地提示（例如切换 session 时的“已恢复会话”）仅用于过渡，
  // 不属于已恢复 transcript，不能排到归档最新用户消息之后。
  const localHistory = current.filter(item => item.sessionId === sessionId && item.keepOnSnapshot !== false)
  const pairs = orderedMatches(localHistory, snapshot)
  const merged: ChatEntry[] = []
  let localIndex = 0
  let snapshotIndex = 0
  for (const [localMatch, snapshotMatch] of pairs) {
    merged.push(...snapshot.slice(snapshotIndex, snapshotMatch), ...localHistory.slice(localIndex, localMatch))
    merged.push(preferCompleteEntry(localHistory[localMatch], snapshot[snapshotMatch]))
    localIndex = localMatch + 1
    snapshotIndex = snapshotMatch + 1
  }
  merged.push(...snapshot.slice(snapshotIndex), ...localHistory.slice(localIndex))

  // 停止片段仅在页面上，普通提问的本地回显则会被快照替换。
  // 用当前会话的请求 ID 找到提问，避免把片段当成无锚点的历史。
  const questions = new Map<string, ChatEntry>()
  for (const entry of merged) {
    if (entry.role === 'user' && entry.requestId) questions.set(entry.requestId, entry)
  }
  const anchored = new Map<ChatEntry, ChatEntry[]>()
  const moved = new Set<ChatEntry>()
  for (const entry of merged) {
    if (!entry.stoppedPartial || !entry.requestId) continue
    const question = questions.get(entry.requestId)
    if (!question) continue
    const fragments = anchored.get(question) ?? []
    fragments.push(entry)
    anchored.set(question, fragments)
    moved.add(entry)
  }
  return moved.size ? merged.flatMap(entry => moved.has(entry) ? [] : [entry, ...(anchored.get(entry) ?? [])]) : merged
}

function sameVisibleMessage(left: ChatEntry, right: ChatEntry): boolean {
  if (left.role !== right.role || left.stoppedPartial) return false
  if (left.messageId && right.messageId) return left.messageId === right.messageId
  if (left.requestId && right.requestId) return left.requestId === right.requestId
  if (left.content === right.content) return true
  if (left.role !== 'assistant' && left.role !== 'user') return false
  if (right.previewTruncated && left.content.startsWith(right.content)) return true
  if (left.previewTruncated && right.content.startsWith(left.content)) return true
  return left.pending === true && (left.content.startsWith(right.content) || right.content.startsWith(left.content))
}

function orderedMatches(local: ChatEntry[], snapshot: ChatEntry[]): Array<[number, number]> {
  const rows = local.length + 1
  const columns = snapshot.length + 1
  const lengths = Array.from({ length: rows }, () => new Uint8Array(columns))
  for (let localIndex = local.length - 1; localIndex >= 0; localIndex -= 1) {
    for (let snapshotIndex = snapshot.length - 1; snapshotIndex >= 0; snapshotIndex -= 1) {
      lengths[localIndex][snapshotIndex] = sameVisibleMessage(local[localIndex], snapshot[snapshotIndex])
        ? lengths[localIndex + 1][snapshotIndex + 1] + 1
        : Math.max(lengths[localIndex + 1][snapshotIndex], lengths[localIndex][snapshotIndex + 1])
    }
  }
  const pairs: Array<[number, number]> = []
  let localIndex = 0
  let snapshotIndex = 0
  while (localIndex < local.length && snapshotIndex < snapshot.length) {
    if (sameVisibleMessage(local[localIndex], snapshot[snapshotIndex])) {
      pairs.push([localIndex++, snapshotIndex++])
    } else if (lengths[localIndex + 1][snapshotIndex] >= lengths[localIndex][snapshotIndex + 1]) {
      localIndex += 1
    } else {
      snapshotIndex += 1
    }
  }
  return pairs
}

function preferCompleteEntry(current: ChatEntry, snapshot: ChatEntry): ChatEntry {
  const preferred = (current.previewTruncated || current.pending || current.incomplete) && !snapshot.previewTruncated &&
    snapshot.content.length >= current.content.length
    ? { ...snapshot, pending: false }
    : current
  return {
    ...preferred,
    messageId: preferred.messageId ?? snapshot.messageId,
    requestId: preferred.requestId ?? snapshot.requestId,
    contentSha256: preferred.contentSha256 ?? snapshot.contentSha256,
  }
}

export function applyAssistantFinal(streamed: string, finalContent: string): string {
  // 空 final 是长回答的结束标记；不能抹掉此前完整分块到达的文本。
  return finalContent.length > 0 ? finalContent : streamed
}

export function discardPendingAssistant(entries: ChatEntry[]): ChatEntry[] {
  // 含工具调用的模型消息只是未验证前缀，执行结果返回前不把它留作结论。
  return entries.filter(item => !(item.role === 'assistant' && item.pending))
}

export function toolFailureNotice(toolName: string, code: string): string {
  return `${toolName} 执行失败（${code}）。请查看工具记录并核实实际状态；该结果不能证明副作用已完成。`
}

/** 成功完成的回复仍可同时保留本轮独立工具失败的提示。 */
export function completedTurnStatus(hadToolFailure: boolean): string {
  return hadToolFailure
    ? '回复完成，但本轮有工具失败；请核实工具记录与实际状态。'
    : '回复完成。'
}

export function describeTurnStop(code: string, iteration?: unknown, maxIterations?: unknown): string {
  const progress = Number.isSafeInteger(iteration) && Number.isSafeInteger(maxIterations) &&
    Number(iteration) >= 0 && Number(maxIterations) >= 1 && Number(iteration) <= Number(maxIterations)
    ? `（迭代 ${Number(iteration)}/${Number(maxIterations)}）`
    : ''
  const labels: Record<string, string> = {
    turn_cancelled: '请求已取消；已产生的部分输出不代表任务完成。',
    provider_error: '模型服务请求失败；本轮未正常完成。',
    internal_error: '本轮因内部执行错误停止；结果需要核实后再重试。',
    provider_output_truncated: '模型输出达到长度上限；当前回复不完整。',
    provider_content_filtered: '模型服务因内容策略停止了本轮。',
    provider_finish_reason_unsupported: '模型服务返回了无法安全处理的结束原因。',
    empty_response: '模型服务结束了请求，但没有返回可显示的回复。',
    max_iterations: `达到 Agent 最大轮次限制${progress}；本轮未完成，也未额外调用模型生成总结。工具面板只列出已知结果，未返回结果的调用状态未知。`,
    tool_error_limit: '工具失败次数达到上限；本轮已停止。',
    unknown_tool_limit: '未知工具请求达到上限；本轮已停止。',
    disallowed_tool_call: '当前模式或策略不允许该工具调用。',
    event_queue_full: '输出队列过载；本轮输出可能不完整。',
    worker_ended_without_terminal_event: '执行结束但缺少终态事件；结果需要核实。',
  }
  return labels[code] ?? `请求已停止（${code || '原因未知'}）。`
}

export interface WebToolRecord {
  id: string
  name: string
  status: string
  detail: string
}

export interface ScopedToolRecord extends WebToolRecord {
  key: string
  operation?: string
}

export function toolEventKey(event: Envelope, sessionId: string): string {
  return JSON.stringify([event.session_id ?? sessionId, 'live', event.request_id,
    event.payload.tool_call_id ?? event.seq])
}

/** 快照没有 request ID，仅对可匹配的安全投影做一对一展示去重。 */
export function projectToolRecords(snapshot: WebToolRecord[], live: ScopedToolRecord[], sessionId: string): ScopedToolRecord[] {
  const consumed = new Set<string>()
  const history = snapshot.flatMap((row, index) => {
    const match = [...live].reverse().find(candidate => !consumed.has(candidate.key) &&
      candidate.id === row.id && candidate.name === row.name &&
      (candidate.status === row.status || (candidate.status === '错误' && row.status === '失败')) &&
      candidate.detail.startsWith(row.detail))
    if (match) {
      consumed.add(match.key)
      return []
    }
    return [{ ...row, key: JSON.stringify([sessionId, 'snapshot', index, row.id]) }]
  })
  return [...history, ...live]
}

export function permissionFeedbackPhase(current: PermissionPhase, binding: PermissionBinding,
  event: Envelope): PermissionPhase {
  if (!permissionEventMatches(binding, event, event.payload)) return current
  if (event.type === 'permission.accepted' && current === 'sending') return 'accepted'
  if (event.type === 'server.error' && event.payload.code === 'confirmation_stale' && current === 'sending') return 'failed'
  return current
}

export function restoreToolRecords(value: unknown): WebToolRecord[] {
  if (!Array.isArray(value)) return []
  return value.slice(-8).flatMap((row) => {
    if (!row || typeof row !== 'object') return []
    const item = row as Record<string, unknown>
    if (typeof item.tool_call_id !== 'string' || typeof item.tool_name !== 'string' ||
        typeof item.status !== 'string' || typeof item.detail !== 'string') return []
    return [{ id: item.tool_call_id, name: item.tool_name, status: item.status, detail: item.detail }]
  })
}

export function markPendingToolsUnconfirmed<T extends WebToolRecord>(records: T[], reason: string): T[] {
  return records.map((record) => record.status === '执行中'
    ? { ...record, status: '结果未确认', detail: `${reason}；底层操作可能已完成，请核实实际状态。` }
    : record)
}

export interface PermissionBinding {
  request_id: string
  confirmation_id: string
  tool_call_id: string
  tool_name: string
  risk: string
  summary: string
  expires_in_seconds: number
  session_id?: string
  expires_at: number
}

export type PermissionPhase = 'idle' | 'waiting' | 'sending' | 'accepted' | 'failed' | 'expired'

export function applyPermissionFeedback(current: PermissionPhase, accepted: boolean): PermissionPhase {
  if (accepted) return 'accepted'
  return current === 'sending' ? 'failed' : current
}

export function permissionConnectionClosed(current: PermissionPhase): PermissionPhase {
  return current === 'waiting' || current === 'sending' ? 'failed' : current
}

/** 发确认只尝试一次；发送失败不会伪装成已提交，也不会自动重发。 */
export function submitPermissionDecision(
  gate: PermissionDecisionGate,
  binding: PermissionBinding | null,
  choice: Choice,
  now: number,
  send: (payload: Record<string, unknown>) => boolean,
): PermissionPhase {
  const reply = binding ? gate.claim(binding.confirmation_id, choice, now) : null
  if (!reply) return 'expired'
  try {
    return send(JSON.parse(reply) as Record<string, unknown>) ? 'sending' : 'failed'
  } catch {
    return 'failed'
  }
}

/** 仅接受与服务端当前会话、请求及工具调用完全对应的确认反馈。 */
export function permissionEventMatches(
  binding: PermissionBinding | null,
  envelope: Envelope,
  payload: Record<string, unknown>,
): binding is PermissionBinding {
  return binding !== null && envelope.request_id === binding.request_id &&
    envelope.session_id === binding.session_id &&
    payload.confirmation_id === binding.confirmation_id &&
    payload.tool_call_id === binding.tool_call_id
}

const fields: Record<string, { required: string[]; optional?: string[] }> = {
  'connection.ready': { required: ['protocol_version', 'busy'], optional: ['active_request_id'] },
  'session.snapshot': { required: ['session_id', 'mode', 'busy', 'messages', 'tool_records', 'history_truncated'] },
  'session.listed': { required: ['sessions', 'truncated'] },
  'session.trash_listed': { required: ['sessions', 'truncated', 'total_count'] },
  'session.reordered': { required: ['session_id'] },
  'session.renamed': { required: ['session_id', 'title'] },
  'session.trashed': { required: ['session_id'] },
  'session.trash.restored': { required: ['session_id'] },
  'session.trash.deleted': { required: ['total_count', 'deleted_count', 'failed_count', 'deleted_session_ids', 'failed', 'truncated'] },
  'session.state': { required: ['busy'], optional: [
    'mode', 'cancel_requested', 'active_request_id', 'end_reason', 'message_id', 'output_bytes', 'output_sha256', 'finish_reason',
  ] },
  'turn.accepted': { required: [] },
  'turn.rejected': { required: ['code'] },
  'message.user': { required: ['text'] },
  'assistant.delta': { required: ['text'], optional: ['replace', 'stream_id', 'chunk_index'] },
  'tool.started': { required: ['tool_call_id', 'tool_name'], optional: ['iteration'] },
  'tool.finished': { required: ['tool_call_id', 'tool_name', 'ok', 'summary'], optional: ['iteration'] },
  'tool.error': { required: ['tool_call_id', 'code', 'message'], optional: ['tool_name', 'iteration', 'rule_id'] },
  'permission.required': { required: ['confirmation_id', 'tool_call_id', 'tool_name', 'risk', 'summary', 'expires_in_seconds'] },
  'permission.accepted': { required: ['confirmation_id', 'tool_call_id'] },
  'permission.resolved': { required: ['confirmation_id', 'tool_call_id', 'allowed', 'scope'] },
  'command.output': { required: ['text'] },
  'command.error': { required: ['code', 'message'] },
  'assistant.final': { required: ['content'], optional: ['message_id', 'stream_id', 'content_bytes', 'chunk_count', 'content_sha256', 'finish_reason'] },
  'turn.stopped': { required: ['code', 'reason'], optional: ['iteration', 'max_iterations', 'finish_reason', 'output_bytes', 'output_sha256'] },
  'server.error': { required: ['code'] },
  'connection.pong': { required: [] },
}

export function parseEnvelope(raw: string): Envelope | null {
  try {
    const value: unknown = JSON.parse(raw)
    if (!value || typeof value !== 'object' || Array.isArray(value)) return null
    const candidate = value as Record<string, unknown>
    if (typeof candidate.type !== 'string' || !Number.isSafeInteger(candidate.seq) ||
        typeof candidate.payload !== 'object' || candidate.payload === null || Array.isArray(candidate.payload)) return null
    const schema = fields[candidate.type]
    if (!schema) return null
    const payload = candidate.payload as Record<string, unknown>
    const keys = Object.keys(payload)
    if (schema.required.some((key) => !(key in payload)) ||
        keys.some((key) => !schema.required.includes(key) && !schema.optional?.includes(key))) return null
    if (candidate.request_id !== undefined && typeof candidate.request_id !== 'string') return null
    if (candidate.session_id !== undefined && typeof candidate.session_id !== 'string') return null
    if (['permission.required', 'permission.accepted', 'permission.resolved', 'session.listed', 'session.trash_listed',
         'session.reordered', 'session.renamed', 'session.trashed', 'session.trash.restored', 'session.trash.deleted'].includes(candidate.type) &&
        (typeof candidate.request_id !== 'string' || typeof candidate.session_id !== 'string')) return null
    if (candidate.type === 'server.error' &&
        ((payload.confirmation_id !== undefined && (typeof payload.confirmation_id !== 'string' || payload.confirmation_id.length > 128)) ||
         (payload.tool_call_id !== undefined && (typeof payload.tool_call_id !== 'string' || payload.tool_call_id.length > 128)))) return null
    if (candidate.type === 'permission.required' || candidate.type === 'permission.accepted' || candidate.type === 'permission.resolved') {
      if (typeof payload.confirmation_id !== 'string' || !/^[A-Za-z0-9_.:-]{1,128}$/.test(payload.confirmation_id) ||
          typeof payload.tool_call_id !== 'string' || !/^[A-Za-z0-9_.:-]{1,128}$/.test(payload.tool_call_id)) return null
    }
    if (candidate.type === 'session.listed' || candidate.type === 'session.trash_listed') {
      if (!Array.isArray(payload.sessions) || payload.sessions.length > 256 || typeof payload.truncated !== 'boolean' ||
          (candidate.type === 'session.trash_listed' && (!Number.isSafeInteger(payload.total_count) || Number(payload.total_count) < payload.sessions.length))) return null
      for (const row of payload.sessions) {
        if (!row || typeof row !== 'object' || Array.isArray(row)) return null
        const item = row as Record<string, unknown>
        const expectedKeys = candidate.type === 'session.listed'
          ? 'message_count,session_id,title,updated_at' : 'deleted_at,message_count,session_id,title'
        const timestampKey = candidate.type === 'session.listed' ? 'updated_at' : 'deleted_at'
        if (Object.keys(item).sort().join(',') !== expectedKeys ||
            typeof item.session_id !== 'string' || !/^\d{8}-\d{6}-[a-z0-9]{4}$/.test(item.session_id) ||
            typeof item.title !== 'string' || item.title.length > 120 ||
            typeof item[timestampKey] !== 'string' || String(item[timestampKey]).length > 64 ||
            !Number.isSafeInteger(item.message_count) || Number(item.message_count) < 0) return null
      }
    }
    if (['session.reordered', 'session.trashed', 'session.trash.restored'].includes(candidate.type) &&
        (typeof payload.session_id !== 'string' || !/^\d{8}-\d{6}-[a-z0-9]{4}$/.test(payload.session_id))) return null
    if (candidate.type === 'session.renamed' &&
        (typeof payload.session_id !== 'string' || !/^\d{8}-\d{6}-[a-z0-9]{4}$/.test(payload.session_id) ||
         typeof payload.title !== 'string' || payload.title.length < 1 || payload.title.length > 64 || payload.title.trim() !== payload.title)) return null
    if (candidate.type === 'session.trash.deleted') {
      if (![payload.total_count, payload.deleted_count, payload.failed_count].every(value => Number.isSafeInteger(value) && Number(value) >= 0) ||
          Number(payload.deleted_count) + Number(payload.failed_count) !== Number(payload.total_count) ||
          !Array.isArray(payload.deleted_session_ids) || payload.deleted_session_ids.length > 256 ||
          !Array.isArray(payload.failed) || payload.failed.length > 256 || typeof payload.truncated !== 'boolean') return null
      if (payload.deleted_session_ids.some(id => typeof id !== 'string' || !/^\d{8}-\d{6}-[a-z0-9]{4}$/.test(id))) return null
      if (payload.failed.some(row => !row || typeof row !== 'object' || Array.isArray(row) ||
          Object.keys(row as Record<string, unknown>).sort().join(',') !== 'code,session_id' ||
          typeof (row as Record<string, unknown>).session_id !== 'string' ||
          !/^\d{8}-\d{6}-[a-z0-9]{4}$/.test(String((row as Record<string, unknown>).session_id)) ||
          typeof (row as Record<string, unknown>).code !== 'string' || String((row as Record<string, unknown>).code).length > 64)) return null
    }
    if (candidate.type === 'permission.required' &&
        (!Number.isSafeInteger(payload.expires_in_seconds) || Number(payload.expires_in_seconds) < 0 ||
         Number(payload.expires_in_seconds) > 120)) return null
    if (candidate.type === 'session.snapshot') {
      if (typeof payload.history_truncated !== 'boolean' || !Array.isArray(payload.messages)) return null
      for (const row of payload.messages) {
        if (!row || typeof row !== 'object' || Array.isArray(row)) return null
        const message = row as Record<string, unknown>
        if ((message.role !== 'user' && message.role !== 'assistant') || typeof message.content !== 'string' ||
            typeof message.truncated !== 'boolean' || typeof message.message_id !== 'string' ||
            message.message_id.length < 1 || message.message_id.length > 128 ||
            typeof message.content_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(message.content_sha256) ||
            (message.request_id !== undefined && (typeof message.request_id !== 'string' || message.request_id.length > 128))) return null
      }
    }
    if (candidate.type === 'session.state') {
      if (payload.end_reason !== undefined && (typeof payload.end_reason !== 'string' || payload.end_reason.length > 64)) return null
      if (payload.message_id !== undefined && (typeof payload.message_id !== 'string' || payload.message_id.length > 128)) return null
      if (payload.finish_reason !== undefined && (typeof payload.finish_reason !== 'string' || payload.finish_reason.length > 64)) return null
      if (payload.output_bytes !== undefined && (!Number.isSafeInteger(payload.output_bytes) || Number(payload.output_bytes) < 0)) return null
      if (payload.output_sha256 !== undefined && (typeof payload.output_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(payload.output_sha256))) return null
    }
    if (candidate.type === 'assistant.delta') {
      if (typeof payload.text !== 'string' || payload.text.length > 1_200) return null
      if (payload.stream_id !== undefined && (typeof payload.stream_id !== 'string' || payload.stream_id.length > 256)) return null
      if (payload.chunk_index !== undefined && (!Number.isSafeInteger(payload.chunk_index) || Number(payload.chunk_index) < 0)) return null
      if (payload.replace !== undefined && typeof payload.replace !== 'boolean') return null
    }
    if (candidate.type === 'assistant.final') {
      if (typeof payload.content !== 'string' || payload.content.length > 1_200) return null
      if (payload.message_id !== undefined && (typeof payload.message_id !== 'string' || payload.message_id.length > 128)) return null
      if (payload.stream_id !== undefined && (typeof payload.stream_id !== 'string' || payload.stream_id.length > 256)) return null
      for (const key of ['content_bytes', 'chunk_count'] as const) {
        if (payload[key] !== undefined && (!Number.isSafeInteger(payload[key]) || Number(payload[key]) < 0)) return null
      }
      if (payload.finish_reason !== undefined && (typeof payload.finish_reason !== 'string' || payload.finish_reason.length > 64)) return null
      if (payload.content_sha256 !== undefined && (typeof payload.content_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(payload.content_sha256))) return null
    }
    if (candidate.type === 'turn.stopped') {
      if (payload.iteration !== undefined && (!Number.isSafeInteger(payload.iteration) || Number(payload.iteration) < 0 || Number(payload.iteration) > 64)) return null
      if (payload.max_iterations !== undefined && (!Number.isSafeInteger(payload.max_iterations) || Number(payload.max_iterations) < 1 || Number(payload.max_iterations) > 64)) return null
      if (payload.finish_reason !== undefined && (typeof payload.finish_reason !== 'string' || payload.finish_reason.length > 64)) return null
      if (payload.output_bytes !== undefined && (!Number.isSafeInteger(payload.output_bytes) || Number(payload.output_bytes) < 0)) return null
      if (payload.output_sha256 !== undefined && (typeof payload.output_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(payload.output_sha256))) return null
    }
    if (candidate.type === 'tool.started' || candidate.type === 'tool.finished' || candidate.type === 'tool.error') {
      if (payload.iteration !== undefined && (!Number.isSafeInteger(payload.iteration) || Number(payload.iteration) < 1 || Number(payload.iteration) > 64)) return null
      if (payload.rule_id !== undefined && (typeof payload.rule_id !== 'string' || !/^[A-Za-z0-9_.:-]{1,128}$/.test(payload.rule_id))) return null
    }
    return candidate as unknown as Envelope
  } catch {
    return null
  }
}

export function createPermissionReply(binding: PermissionBinding, choice: Choice): string {
  return JSON.stringify({
    type: 'permission.respond',
    request_id: binding.request_id,
    confirmation_id: binding.confirmation_id,
    tool_call_id: binding.tool_call_id,
    choice,
  })
}

export function canClaimPermission(binding: PermissionBinding | null, confirmationId: string, now = Date.now()): binding is PermissionBinding {
  return binding !== null && binding.confirmation_id === confirmationId && now < binding.expires_at
}

export class PermissionDecisionGate {
  private binding: PermissionBinding | null = null
  private used = false

  stage(binding: PermissionBinding) {
    this.binding = binding
    this.used = false
  }

  claim(confirmationId: string, choice: Choice, now = Date.now()): string | null {
    if (this.used || !canClaimPermission(this.binding, confirmationId, now)) return null
    this.used = true
    const message = createPermissionReply(this.binding, choice)
    this.binding = null
    return message
  }

  clear() {
    this.binding = null
  }
}
