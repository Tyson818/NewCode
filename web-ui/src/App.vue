<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import WorkbenchHeader from './components/WorkbenchHeader.vue'
import ChatTranscript from './components/ChatTranscript.vue'
import ComposerBox from './components/ComposerBox.vue'
import ToolPanel from './components/ToolPanel.vue'
import PermissionPanel from './components/PermissionPanel.vue'
import SessionSidebar from './components/SessionSidebar.vue'
import { DelayedRequestBusyNotice, DelayedSessionSwitchNotice, SessionListRefreshNotice } from './sessionSwitchNotice'
import { assistantStreamComplete, belongsToActiveRequest, canSelectSavedSession, completedTurnStatus, createAssistantStreamBuffer, createSessionRenameMessage, createSessionReorderMessage, createSessionTrashMessage, describeTurnStop, discardPendingAssistant, finishStoppedReply, limitChatHistory, markPendingToolsUnconfirmed, mergeSnapshotChat, newChatSnapshotMatches, normalizeSessionTitle, parseEnvelope, permissionConnectionClosed, permissionEventMatches, permissionFeedbackPhase, PermissionDecisionGate, projectToolRecords, recordAssistantChunk, restoreToolRecords, sessionRestoreSnapshotMatches, sessionRowsForLatestResponse, sessionsWithConfirmedNewChat, sha256Hex, snapshotReplyMatches, submitPermissionDecision, toolEventKey, toolFailureNotice, type AssistantStreamBuffer, type ChatEntry, type Choice, type Envelope, type PermissionBinding, type PermissionPhase, type PendingSessionRestore, type RecycledSessionSummary, type SavedSessionSummary, type ScopedToolRecord, type WebToolRecord } from './protocol'

type ChatItem = ChatEntry

const token = ref('')
const tokenDraft = ref('')
const input = ref('')
const connection = ref<'disconnected' | 'connecting' | 'connected' | 'auth_failed'>('disconnected')
const sessionId = ref('')
const historyOpen = ref(true)
const savedSessions = ref<SavedSessionSummary[]>([])
const newChatSessionId = ref<string | null>(null)
const pendingNewChat = ref<{ requestId: string; previousSessionId: string } | null>(null)
const renameResult = ref<{ sessionId: string; title: string } | null>(null)
const renameError = ref('')
const renameBusy = ref(false)
const visibleSessions = computed(() => {
  return sessionsWithConfirmedNewChat(savedSessions.value, newChatSessionId.value, new Date().toISOString())
})
const ignoredClearOutputRequestIds = new Set<string>()
const expiredNewChatRequestIds = new Set<string>()
const sessionListLoading = ref(false)
const sessionListManualRefreshPending = ref(false)
const sessionListRefreshPrompt = ref(false)
const sessionListNotice = new SessionListRefreshNotice((visible) => { sessionListRefreshPrompt.value = visible })
const sessionListTruncated = ref(false)
const sessionListError = ref('')
const latestSessionListRequestId = ref<string | null>(null)
const recycledSessions = ref<RecycledSessionSummary[]>([])
const trashListLoading = ref(false)
const trashListTruncated = ref(false)
const trashTotalCount = ref(0)
const trashListError = ref('')
const trashActionNotice = ref('')
const latestTrashListRequestId = ref<string | null>(null)
const pendingSessionMutation = ref<{ requestId: string; type: string; sessionId?: string } | null>(null)
const pendingSessionRestore = ref<PendingSessionRestore | null>(null)
// 仅供侧栏提示展示；不参与恢复确认、输入门控或会话切换决策。
const sidebarSwitchingSession = ref<PendingSessionRestore | null>(null)
const sessionSwitchRequestId = ref<string | null>(null)
const switchNotice = new DelayedSessionSwitchNotice((notice) => { sidebarSwitchingSession.value = notice })
const delayedBusyRequestId = ref<string | null>(null)
const delayedBusyNotice = new DelayedRequestBusyNotice((requestId) => { delayedBusyRequestId.value = requestId })
const acceptedRequestId = ref<string | null>(null)
const statusTextAtRequestStart = ref('')
const showRequestBusyPrompt = computed(() => !!activeRequestId.value && busy.value &&
  delayedBusyRequestId.value === activeRequestId.value && !pendingSessionRestore.value && !sessionSwitchRequestId.value && !pendingNewChat.value)
const requestBusyStatus = computed(() => acceptedRequestId.value === activeRequestId.value
  ? '运行中' : '请求已发送，等待服务端事件…')
const conversationStatus = computed(() => showRequestBusyPrompt.value &&
  statusText.value === statusTextAtRequestStart.value ? requestBusyStatus.value : statusText.value)
const ignoredRestoreRequestIds = new Set<string>()
const mode = ref('未知')
const busy = ref(false)
const cancelRequested = ref(false)
const activeRequestId = ref<string | null>(null)
const initialStatus = '请输入启动终端显示的访问令牌，然后连接。'
const statusText = ref(initialStatus)
const chat = ref<ChatItem[]>([])
const historyTruncated = ref(false)
const liveTools = ref<ScopedToolRecord[]>([])
const snapshotTools = ref<WebToolRecord[]>([])
const tools = computed(() => projectToolRecords(snapshotTools.value, liveTools.value, sessionId.value))
const pendingPermission = ref<PermissionBinding | null>(null)
const toolsOpen = ref(false)
const permissionOpen = ref(false)
const permissionPanel = ref<InstanceType<typeof PermissionPanel> | null>(null)
const permissionUsed = ref(false)
const permissionExpired = ref(false)
const permissionPhase = ref<PermissionPhase>('idle')
const permissionNotice = ref('')
const permissionAttempt = ref<{ binding: PermissionBinding; choice: Choice; phase: PermissionPhase } | null>(null)
const permissionAttempts = ref(new Map<string, { binding: PermissionBinding; choice: Choice; phase: PermissionPhase }>())
const turnHadToolError = ref(false)
const turnFinalSeen = ref(false)
const turnStopStatus = ref<string | null>(null)
const lastServerError = ref<string | null>(null)
const awaitingFinalRecovery = ref<{ requestId: string; messageId: string; contentBytes: number; contentSha256?: string } | null>(null)
const snapshotRecoveryRequestId = ref<string | null>(null)
const permissionGate = new PermissionDecisionGate()
const seenConfirmations = new Set<string>()
const assistantStreams = new Map<string, AssistantStreamBuffer>()
const lastSequence = ref(0)
let socket: WebSocket | null = null
let permissionTimer: number | undefined
let newChatSnapshotTimer: number | undefined
let requestCounter = 0

function clearSessionListPrompt() {
  sessionListNotice.reset()
}

function appendChat(item: ChatItem) {
  const bounded = limitChatHistory([...chat.value, item])
  chat.value = bounded.entries
  if (bounded.truncated) historyTruncated.value = true
}

function ignoreRestoreRequest(requestId: string) {
  if (!requestId) return
  ignoredRestoreRequestIds.add(requestId)
  while (ignoredRestoreRequestIds.size > 64) {
    const oldest = ignoredRestoreRequestIds.values().next().value
    if (typeof oldest !== 'string') break
    ignoredRestoreRequestIds.delete(oldest)
  }
}

const canSubmit = computed(() => connection.value === 'connected' && !busy.value && input.value.trim().length > 0)
const canStop = computed(() => connection.value === 'connected' && busy.value && !cancelRequested.value &&
  !!activeRequestId.value && !pendingSessionRestore.value && !sessionSwitchRequestId.value && !pendingNewChat.value)
const canConnect = computed(() => connection.value === 'disconnected' && tokenDraft.value.trim().length >= 16)

function connect() {
  if (!canConnect.value) return
  token.value = tokenDraft.value.trim()
  tokenDraft.value = ''
  connection.value = 'connecting'
  statusText.value = '正在连接本机服务…'
  const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  socket = new WebSocket(`${scheme}//${window.location.host}/ws`)
  const connectionSocket = socket
  lastSequence.value = 0
  let eventChain = Promise.resolve()
  socket.onopen = () => socket?.send(JSON.stringify({ type: 'auth', token: token.value }))
  socket.onmessage = (message) => {
    const event = parseEnvelope(String(message.data))
    if (!event) {
      if (activeRequestId.value) {
        snapshotRecoveryRequestId.value = activeRequestId.value
        statusText.value = '收到无效事件；最终内容将以带身份和摘要校验的会话快照恢复。'
      }
      return
    }
    if (event.seq <= lastSequence.value) return
    lastSequence.value = event.seq
    const receivedAt = Date.now()
    eventChain = eventChain.then(() => {
      if (socket === connectionSocket && (event.type === 'permission.accepted' || event.type === 'server.error' || isSessionResponse(event.type) ||
          belongsToActiveRequest(event.type, event.request_id, activeRequestId.value))) return handleEvent(event, receivedAt)
    }).catch(() => {
      if (socket !== connectionSocket) return
      statusText.value = '事件完整性校验失败；请重新连接并从服务端会话快照恢复。'
    })
  }
  socket.onerror = () => {
    statusText.value = '连接发生错误；请检查本机服务与认证信息。'
  }
  socket.onclose = () => {
    connection.value = 'disconnected'
    statusText.value = lastServerError.value === 'event_queue_full'
      ? '输出队列过载；本轮输出可能不完整。连接已关闭，重新连接可查看已保存的会话；页面不会重发请求。'
      : '连接已断开。未自动重发任务；如任务仍在运行，请重新连接查看服务状态。'
    if (awaitingFinalRecovery.value) statusText.value += ' 最终回复尚待会话快照核实。'
    if (busy.value) statusText.value += ' 当前执行结果可能尚未确定。'
    liveTools.value = markPendingToolsUnconfirmed(liveTools.value, '连接已断开')
    if (pendingPermission.value || permissionAttempt.value?.phase === 'sending') {
      const uncertain = permissionPhase.value === 'sending' || permissionAttempt.value?.phase === 'sending'
      permissionPhase.value = permissionConnectionClosed(permissionPhase.value)
      if (permissionPhase.value !== 'failed' && uncertain) permissionPhase.value = 'failed'
      permissionNotice.value = uncertain
        ? '连接在确认发送后中断；服务端是否接受未知。不会自动重发，请等待工具状态并核实结果。'
        : '连接已断开，确认未获服务端接受；不会自动批准或重发。'
      for (const attempt of permissionAttempts.value.values()) {
        if (attempt.phase === 'sending') attempt.phase = 'failed'
      }
      if (permissionAttempt.value?.phase === 'sending') permissionAttempt.value.phase = 'failed'
    }
    clearPermission()
    if (pendingSessionRestore.value) {
      ignoreRestoreRequest(pendingSessionRestore.value.requestId)
      pendingSessionRestore.value = null
      statusText.value = '连接中断，会话未切换；请重新连接后重试。'
    }
    switchNotice.reset()
    sessionSwitchRequestId.value = null
    delayedBusyNotice.reset()
    acceptedRequestId.value = null
    clearSessionListPrompt()
    sessionListLoading.value = false
    sessionListManualRefreshPending.value = false
    trashListLoading.value = false
    pendingSessionMutation.value = null
    if (pendingNewChat.value) {
      if (newChatSnapshotTimer !== undefined) window.clearTimeout(newChatSnapshotTimer)
      newChatSnapshotTimer = undefined
      pendingNewChat.value = null
      activeRequestId.value = null
      busy.value = false
    }
    permissionAttempts.value.clear()
    seenConfirmations.clear()
    permissionAttempt.value = null
    socket = null
  }
}

function disconnect() {
  if (socket && socket.readyState < WebSocket.CLOSING) socket.close()
}

function sendTurn() {
  const text = input.value.trim()
  if (!canSubmit.value || !text) return
  input.value = ''
  submitTurnText(text, true)
}

function startNewChat() {
  if (connection.value !== 'connected' || busy.value || pendingPermission.value || pendingSessionRestore.value ||
      pendingSessionMutation.value || pendingNewChat.value) {
    statusText.value = pendingPermission.value ? '等待权限确认时不能新建会话。'
      : busy.value ? '当前请求或工具仍在执行，完成后才能新建会话。' : '当前无法新建会话。'
    return
  }
  const requestId = `web-clear-${Date.now().toString(36)}-${(++requestCounter).toString(36)}`
  pendingNewChat.value = { requestId, previousSessionId: sessionId.value }
  permissionAttempts.value.clear()
  seenConfirmations.clear()
  permissionAttempt.value = null
  permissionPhase.value = 'idle'
  permissionNotice.value = ''
  activeRequestId.value = requestId
  acceptedRequestId.value = null
  statusTextAtRequestStart.value = statusText.value
  busy.value = true
  cancelRequested.value = false
  turnHadToolError.value = false
  turnFinalSeen.value = false
  turnStopStatus.value = null
  lastServerError.value = null
  delayedBusyNotice.reset()
  switchNotice.reset()
  if (!send({ type: 'turn.submit', request_id: requestId, text: '/clear' })) {
    pendingNewChat.value = null
    activeRequestId.value = null
    busy.value = false
    statusText.value = '新聊天请求未发送；当前会话保持不变。请检查连接后重试。'
  } else {
    ignoredClearOutputRequestIds.add(requestId)
  }
}

function submitTurnText(text: string, showUser: boolean, restoreTarget?: string): boolean {
  permissionAttempts.value.clear()
  seenConfirmations.clear()
  permissionAttempt.value = null
  permissionPhase.value = 'idle'
  permissionNotice.value = ''
  const requestId = `web-${Date.now().toString(36)}-${(++requestCounter).toString(36)}`
  if (restoreTarget) {
    pendingSessionRestore.value = { requestId, targetSessionId: restoreTarget }
    sessionSwitchRequestId.value = requestId
    switchNotice.start({ requestId, targetSessionId: restoreTarget })
    delayedBusyNotice.reset()
  } else {
    delayedBusyNotice.start(requestId)
  }
  activeRequestId.value = requestId
  acceptedRequestId.value = null
  statusTextAtRequestStart.value = statusText.value
  busy.value = true
  cancelRequested.value = false
  turnHadToolError.value = false
  lastServerError.value = null
  turnFinalSeen.value = false
  turnStopStatus.value = null
  awaitingFinalRecovery.value = null
  snapshotRecoveryRequestId.value = null
  assistantStreams.clear()
  if (showUser) appendChat({
    id: `${requestId}-user`, role: 'user', content: text,
    // 普通用户回显也参与 request_id 快照对齐；快照会按请求身份去重。
    // 否则早先的本地 slash 错误卡会被后续快照里的普通问答排到前面。
    keepOnSnapshot: true, sessionId: sessionId.value, requestId,
  })
  if (!send({ type: 'turn.submit', request_id: requestId, text })) {
    busy.value = false
    activeRequestId.value = null
    pendingSessionRestore.value = null
    if (restoreTarget) {
      switchNotice.finish(requestId)
      sessionSwitchRequestId.value = null
    }
    if (restoreTarget) ignoreRestoreRequest(requestId)
    delayedBusyNotice.finish(requestId)
    acceptedRequestId.value = null
    statusText.value = '请求未能发送；请确认连接状态后手动重试。'
    return false
  } else {
    return true
  }
}

function refreshSessionList(manual = false, suppressPrompt = false) {
  if (connection.value !== 'connected') return
  clearSessionListPrompt()
  const requestId = `web-list-${Date.now().toString(36)}-${(++requestCounter).toString(36)}`
  latestSessionListRequestId.value = requestId
  sessionListLoading.value = true
  sessionListManualRefreshPending.value = manual
  sessionListNotice.start(requestId, { manual, suppress: suppressPrompt })
  if (!send({ type: 'session.list', request_id: requestId })) {
    sessionListNotice.finish(requestId)
    sessionListLoading.value = false
    sessionListManualRefreshPending.value = false
    sessionListError.value = '列表请求未发送；请检查连接后重试。'
  }
}

function refreshTrashList() {
  if (connection.value !== 'connected') return
  const requestId = `web-trash-list-${Date.now().toString(36)}-${(++requestCounter).toString(36)}`
  latestTrashListRequestId.value = requestId
  trashListLoading.value = true
  if (!send({ type: 'session.trash.list', request_id: requestId })) {
    trashListLoading.value = false
    trashListError.value = '回收站请求未发送；请检查连接后重试。'
  }
}

function beginSessionMutation(type: string, fields: Record<string, unknown>) {
  if (connection.value !== 'connected' || busy.value || pendingPermission.value || pendingSessionRestore.value || pendingSessionMutation.value) {
    statusText.value = pendingPermission.value
      ? '等待权限确认时不能更改会话。'
      : busy.value ? '当前请求或工具仍在执行，完成后才能更改会话。' : '当前无法更改会话。'
    return
  }
  const requestId = `web-session-${Date.now().toString(36)}-${(++requestCounter).toString(36)}`
  trashActionNotice.value = ''
  sessionListError.value = ''
  trashListError.value = ''
  pendingSessionMutation.value = { requestId, type,
    sessionId: typeof fields.session_id === 'string' ? fields.session_id : undefined }
  const message = type === 'session.rename'
    ? createSessionRenameMessage(requestId, String(fields.session_id ?? ''), String(fields.title ?? ''))
    : type === 'session.reorder'
    ? createSessionReorderMessage(requestId, String(fields.session_id ?? ''),
      typeof fields.before_session_id === 'string' ? fields.before_session_id : null)
    : type === 'session.trash'
      ? createSessionTrashMessage(requestId, String(fields.session_id ?? ''))
      : { type, request_id: requestId, ...fields }
  if (!send(message)) {
    pendingSessionMutation.value = null
    if (type === 'session.rename') {
      renameBusy.value = false
      renameError.value = '重命名请求未发送；当前标题未改变。'
    }
    statusText.value = '会话操作未发送；请检查连接后重试。'
  }
}

function reorderSession(sessionId: string, beforeSessionId: string | null) {
  if (sessionId === beforeSessionId) return
  beginSessionMutation('session.reorder', { session_id: sessionId, before_session_id: beforeSessionId })
}

function renameSession(sessionId: string, rawTitle: string) {
  const title = normalizeSessionTitle(rawTitle)
  if (!title) {
    renameError.value = '标题不能为空，且最多 64 个字符。'
    return
  }
  renameError.value = ''
  renameBusy.value = true
  beginSessionMutation('session.rename', { session_id: sessionId, title })
  if (!pendingSessionMutation.value) renameBusy.value = false
}

function trashSession(sessionId: string) {
  beginSessionMutation('session.trash', { session_id: sessionId })
}

function restoreRecycledSession(sessionId: string) {
  beginSessionMutation('session.trash.restore', { session_id: sessionId })
}

function deleteRecycledSession(sessionId: string) {
  beginSessionMutation('session.trash.delete', { session_id: sessionId })
}

function deleteRecycledSessions(sessionIds: string[]) {
  beginSessionMutation('session.trash.delete_many', { session_ids: sessionIds })
}

function emptyRecycleBin() {
  beginSessionMutation('session.trash.empty', {})
}

function isSessionResponse(type: string) {
  return ['session.listed', 'session.trash_listed', 'session.reordered', 'session.renamed', 'session.trashed',
    'session.trash.restored', 'session.trash.deleted'].includes(type)
}

function selectSavedSession(targetSessionId: string) {
  if (!canSelectSavedSession(connection.value === 'connected', busy.value,
    !!pendingPermission.value, !!pendingSessionRestore.value)) {
    statusText.value = pendingPermission.value
      ? '等待权限确认时不能切换会话。'
      : busy.value ? '当前请求或工具仍在执行，完成后才能切换会话。' : '当前无法切换会话。'
    return
  }
  if (targetSessionId === sessionId.value) return
  submitTurnText(`/resume ${targetSessionId}`, false, targetSessionId)
}

function stopTurn() {
  if (!canStop.value) return
  if (send({ type: 'turn.cancel', request_id: activeRequestId.value })) {
    cancelRequested.value = true
    statusText.value = '已发送停止请求，等待服务端确认。'
  } else {
    statusText.value = '停止请求未发送，请检查连接。'
  }
}

function respond(choice: Choice) {
  const binding = pendingPermission.value
  if (permissionUsed.value || !binding || permissionPhase.value !== 'waiting') return
  permissionUsed.value = true
  const phase = submitPermissionDecision(permissionGate, binding, choice, Date.now(), send)
  permissionPhase.value = phase
  permissionAttempt.value = { binding, choice, phase }
  permissionAttempts.value.set(binding.confirmation_id, permissionAttempt.value)
  while (permissionAttempts.value.size > 16) {
    const oldest = permissionAttempts.value.keys().next().value
    if (typeof oldest !== 'string') break
    permissionAttempts.value.delete(oldest)
  }
  clearPermission()
  if (phase === 'sending') {
    statusText.value = '决定正在发送；等待服务端确认接受。'
    permissionNotice.value = '决定已发送，尚未确认服务端接受。'
  } else {
    permissionPhase.value = phase === 'expired' ? 'expired' : 'failed'
    permissionNotice.value = phase === 'expired'
      ? '确认已过期；未发送决定。请等待工具状态，不会自动重试。'
      : '确认未能发送，连接不可用或发送失败；服务端未确认接受。请检查连接，不会自动重发批准。'
    statusText.value = permissionNotice.value
  }
}

function send(value: Record<string, unknown>): boolean {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false
  try {
    socket.send(JSON.stringify(value))
    return true
  } catch {
    return false
  }
}

async function handleEvent(event: Envelope, receivedAt: number) {
  const payload = event.payload
  switch (event.type) {
    case 'connection.ready':
      connection.value = 'connected'
      busy.value = payload.busy === true
      activeRequestId.value = typeof payload.active_request_id === 'string' ? payload.active_request_id : null
      if (!busy.value) cancelRequested.value = false
      statusText.value = lastServerError.value === 'event_queue_full'
        ? '上次请求输出队列过载；会话快照是当前可恢复记录，未自动重发请求。'
        : busy.value ? '服务端有在途请求；本页面不会恢复或重发该请求。' : '已连接到本机 NewCode。'
      refreshSessionList()
      break
    case 'session.listed':
      {
        const rows = sessionRowsForLatestResponse(savedSessions.value, event, latestSessionListRequestId.value)
        if (rows === null) break
        const nextRows = rows as SavedSessionSummary[]
        if (newChatSessionId.value && nextRows.some(row => row.session_id === newChatSessionId.value && row.message_count > 0)) {
          newChatSessionId.value = null
        }
        savedSessions.value = nextRows
        sessionListTruncated.value = payload.truncated === true
        sessionListLoading.value = false
        sessionListNotice.finish(event.request_id ?? '')
        sessionListManualRefreshPending.value = false
        sessionListError.value = ''
      }
      break
    case 'session.trash_listed':
      if (event.request_id !== latestTrashListRequestId.value) break
      recycledSessions.value = payload.sessions as RecycledSessionSummary[]
      trashListTruncated.value = payload.truncated === true
      trashTotalCount.value = Number(payload.total_count)
      trashListLoading.value = false
      trashListError.value = ''
      break
    case 'session.reordered':
    case 'session.trashed':
    case 'session.trash.restored':
      if (!pendingSessionMutation.value || event.request_id !== pendingSessionMutation.value.requestId) break
      pendingSessionMutation.value = null
      statusText.value = event.type === 'session.reordered' ? '历史顺序已保存。'
        : event.type === 'session.trashed' ? '会话已移入回收站。' : '会话已恢复到历史列表。'
      trashActionNotice.value = statusText.value
      refreshSessionList()
      refreshTrashList()
      break
    case 'session.renamed':
      if (!pendingSessionMutation.value || pendingSessionMutation.value.type !== 'session.rename' ||
          event.request_id !== pendingSessionMutation.value.requestId ||
          payload.session_id !== pendingSessionMutation.value.sessionId) break
      pendingSessionMutation.value = null
      renameBusy.value = false
      renameError.value = ''
      savedSessions.value = savedSessions.value.map(row => row.session_id === payload.session_id
        ? { ...row, title: String(payload.title) } : row)
      trashActionNotice.value = '会话标题已保存。'
      renameResult.value = { sessionId: String(payload.session_id), title: String(payload.title) }
      break
    case 'session.trash.deleted':
      if (!pendingSessionMutation.value || event.request_id !== pendingSessionMutation.value.requestId) break
      pendingSessionMutation.value = null
      if (Number(payload.failed_count) > 0) {
        const failed = payload.failed as Array<{ session_id: string; code: string }>
        const titles = new Map(recycledSessions.value.map(item => [item.session_id, item.title]))
        const details = failed.map(item => `${titles.get(item.session_id) ?? item.session_id}（${item.code}）`).join('、')
        statusText.value = `永久删除完成：成功 ${Number(payload.deleted_count)} 条，失败 ${Number(payload.failed_count)} 条；失败项仍保留在回收站。`
        trashActionNotice.value = `${statusText.value}${details ? ` 失败项：${details}` : ''}`
      } else {
        statusText.value = `已从本地归档永久删除 ${Number(payload.deleted_count)} 条会话。`
        trashActionNotice.value = statusText.value
      }
      refreshSessionList()
      refreshTrashList()
      break
    case 'session.snapshot':
      {
        const nextSessionId = String(payload.session_id ?? '')
        if (event.request_id && ignoredRestoreRequestIds.has(event.request_id)) break
        if (event.request_id && expiredNewChatRequestIds.has(event.request_id)) break
        const creating = pendingNewChat.value
        if (creating && !newChatSnapshotMatches(creating, event)) {
          if (event.request_id === creating.requestId) {
            pendingNewChat.value = null
            activeRequestId.value = null
            busy.value = false
            statusText.value = '新聊天未能确认；当前会话保持不变。'
          }
          break
        }
        const restore = pendingSessionRestore.value
        if (restore && !sessionRestoreSnapshotMatches(restore, event)) {
          if (event.request_id === restore.requestId) {
            ignoreRestoreRequest(restore.requestId)
            pendingSessionRestore.value = null
            switchNotice.finish(restore.requestId)
            if (sessionSwitchRequestId.value === restore.requestId) sessionSwitchRequestId.value = null
            statusText.value = '恢复响应的会话身份不匹配；当前会话保持不变。'
          }
          break
        }
        if (restore) {
          pendingSessionRestore.value = null
          switchNotice.finish(restore.requestId)
        }
        if (sessionId.value && nextSessionId !== sessionId.value) {
          liveTools.value = []
          snapshotTools.value = []
          permissionAttempts.value.clear()
          seenConfirmations.clear()
          permissionAttempt.value = null
          permissionPhase.value = 'idle'
          permissionNotice.value = ''
          historyTruncated.value = false
          awaitingFinalRecovery.value = null
          snapshotRecoveryRequestId.value = null
          assistantStreams.clear()
          clearPermission()
        }
        sessionId.value = nextSessionId
        mode.value = String(payload.mode ?? '未知').toUpperCase()
        busy.value = payload.busy === true
        const bounded = limitChatHistory(mergeSnapshotChat(payload.messages, chat.value, nextSessionId))
        chat.value = bounded.entries
        historyTruncated.value = historyTruncated.value || payload.history_truncated === true || bounded.truncated
        snapshotTools.value = restoreToolRecords(payload.tool_records)
        if (creating) {
          if (newChatSnapshotTimer !== undefined) window.clearTimeout(newChatSnapshotTimer)
          newChatSnapshotTimer = undefined
          pendingNewChat.value = null
          newChatSessionId.value = nextSessionId
          savedSessions.value = sessionsWithConfirmedNewChat(savedSessions.value, nextSessionId, new Date().toISOString())
          activeRequestId.value = null
          busy.value = false
          delayedBusyNotice.finish(creating.requestId)
          statusText.value = '已开始新聊天。'
          void nextTick(() => document.querySelector<HTMLTextAreaElement>('.composer textarea')?.focus())
          refreshSessionList(false, true)
        }
        let invalidSnapshotMessage = false
        for (const entry of bounded.entries) {
          if (entry.role !== 'assistant' || entry.stoppedPartial) continue
          const matches = await snapshotReplyMatches(entry, new TextEncoder().encode(entry.content).byteLength)
          entry.incomplete = !matches
          if (!matches) invalidSnapshotMessage = true
        }
        if (invalidSnapshotMessage) statusText.value = '会话快照中的回复摘要无法验证；相关消息已明确标记为未验证。'
        const recoveringRequest = snapshotRecoveryRequestId.value
        if (recoveringRequest) {
          const restoredRequest = bounded.entries.find((entry) => entry.role === 'assistant' &&
            !entry.stoppedPartial && entry.requestId === recoveringRequest)
          statusText.value = restoredRequest && restoredRequest.incomplete !== true
            ? '事件流不完整；已从服务端快照恢复并校验最终回复。'
            : '事件流不完整，且快照没有可验证的对应最终回复。'
          snapshotRecoveryRequestId.value = null
        }
        const recovery = awaitingFinalRecovery.value
        if (recovery) {
          const recovered = bounded.entries.find((entry) => entry.role === 'assistant' && !entry.stoppedPartial &&
            (entry.messageId ? entry.messageId === recovery.messageId : entry.requestId === recovery.requestId))
          if (!recovered) {
            statusText.value = '服务端已结束请求，但会话快照未包含对应最终回复；输出完整性无法确认。'
            const partial = chat.value.find((entry) => entry.role === 'assistant' && entry.requestId === recovery.requestId)
            if (partial) {
              partial.pending = false
              partial.incomplete = true
            }
          } else {
            const matches = await snapshotReplyMatches(recovered, recovery.contentBytes, recovery.contentSha256)
            if (!matches) {
              statusText.value = '会话快照中的最终回复不完整或摘要不匹配；内容已保留并标记为未验证。'
              recovered.pending = false
              recovered.incomplete = true
            } else {
              recovered.pending = false
              recovered.incomplete = false
              statusText.value = turnHadToolError.value
                ? '回复已从会话恢复；本轮另有工具失败，请核实工具记录。'
                : '最终回复已从会话快照恢复。'
              awaitingFinalRecovery.value = null
            }
          }
        }
      }
      break
    case 'session.state':
      if (typeof payload.mode === 'string') mode.value = payload.mode.toUpperCase()
      if (typeof payload.busy === 'boolean') busy.value = payload.busy
      const completedSessionRestore = payload.busy === false && sessionSwitchRequestId.value === event.request_id
      if (payload.busy === false && sessionSwitchRequestId.value === event.request_id) {
        sessionSwitchRequestId.value = null
      }
      if (payload.cancel_requested === true) {
        cancelRequested.value = true
        statusText.value = '服务端已收到停止请求，正在等待当前模型或工具返回。'
      }
      if (payload.busy === false) {
        const endReason = String(payload.end_reason ?? '')
        const requestId = event.request_id ?? ''
        if (endReason === 'completed' || endReason === 'completed_with_tool_errors') {
          const messageId = typeof payload.message_id === 'string' ? payload.message_id : ''
          const outputBytes = Number(payload.output_bytes)
          const outputSha256 = typeof payload.output_sha256 === 'string' ? payload.output_sha256 : undefined
          if (awaitingFinalRecovery.value && awaitingFinalRecovery.value.requestId === requestId) {
            statusText.value = '流式完成事件未通过完整性校验，正在通过会话快照恢复。'
          } else if (!turnFinalSeen.value && messageId && requestId) {
            if (Number.isSafeInteger(outputBytes) && outputBytes >= 0) {
              awaitingFinalRecovery.value = {
                requestId, messageId, contentBytes: outputBytes, contentSha256: outputSha256,
              }
              statusText.value = 'Agent 已完成回复事件，正在通过会话快照核对并恢复内容…'
            } else {
              statusText.value = '最终回复缺少有效长度元数据；无法确认完整性。'
            }
          } else {
            statusText.value = completedTurnStatus(turnHadToolError.value || endReason === 'completed_with_tool_errors')
          }
        } else if (endReason === 'command_completed') {
          statusText.value = '命令已完成。'
        } else if (endReason === 'command_error') {
          statusText.value = '命令执行失败；请查看上方安全错误信息。'
        } else if (endReason) {
          statusText.value = turnStopStatus.value ?? describeTurnStop(endReason === 'user_cancelled' ? 'turn_cancelled' : endReason)
        } else if (turnStopStatus.value) {
          statusText.value = turnStopStatus.value
        } else {
          statusText.value = '请求已结束，但没有收到可验证的完成原因。'
        }
        activeRequestId.value = null
        cancelRequested.value = false
        delayedBusyNotice.finish(event.request_id ?? '')
        acceptedRequestId.value = null
        const creatingNewChat = pendingNewChat.value?.requestId === event.request_id
        if (creatingNewChat) {
          const clearRequestId = pendingNewChat.value?.requestId
          if (newChatSnapshotTimer !== undefined) window.clearTimeout(newChatSnapshotTimer)
          newChatSnapshotTimer = window.setTimeout(() => {
            if (!clearRequestId || pendingNewChat.value?.requestId !== clearRequestId) return
            pendingNewChat.value = null
            expiredNewChatRequestIds.add(clearRequestId)
            if (expiredNewChatRequestIds.size > 64) expiredNewChatRequestIds.delete(expiredNewChatRequestIds.values().next().value ?? '')
            statusText.value = '新聊天结果未获会话快照确认；保留当前对话，请检查服务状态后重试。'
          }, 1_500)
        }
        if (!creatingNewChat) refreshSessionList(false, completedSessionRestore)
      }
      break
    case 'turn.accepted':
      if (event.request_id === activeRequestId.value && !pendingSessionRestore.value) {
        acceptedRequestId.value = event.request_id ?? null
      }
      break
    case 'message.user':
      // 由 submit 显示本地消息，服务端回显不再重复插入。
      break
    case 'assistant.delta': {
      const delta = String(payload.text ?? '')
      if (!delta) break
      const streamId = typeof payload.stream_id === 'string' ? payload.stream_id : ''
      const chunkIndex = Number(payload.chunk_index)
      if (!streamId || !Number.isSafeInteger(chunkIndex) || chunkIndex < 0) {
        statusText.value = '流式回复缺少有效分块身份；等待会话快照恢复。'
        break
      }
      let stream = assistantStreams.get(streamId)
      if (!stream) {
        stream = createAssistantStreamBuffer()
        assistantStreams.set(streamId, stream)
      }
      recordAssistantChunk(stream, chunkIndex, delta, payload.replace === true)
      let current = chat.value.find((entry) => entry.streamId === streamId && entry.requestId === event.request_id)
      if (!current) {
        current = {
          id: `stream-${streamId}`, role: 'assistant', content: '', pending: true,
          sessionId: event.session_id ?? sessionId.value, requestId: event.request_id, streamId,
        }
        appendChat(current)
      }
      current.content = stream.rendered
      current.pending = true
      break
    }
    case 'assistant.final': {
      const content = String(payload.content ?? '')
      const requestId = event.request_id ?? ''
      const streamId = typeof payload.stream_id === 'string' ? payload.stream_id : ''
      const messageId = typeof payload.message_id === 'string' ? payload.message_id : ''
      const expectedBytes = Number(payload.content_bytes)
      const expectedChunks = Number(payload.chunk_count)
      const expectedSha256 = typeof payload.content_sha256 === 'string' ? payload.content_sha256 : undefined
      turnFinalSeen.value = true
      turnStopStatus.value = null
      delayedBusyNotice.finish(requestId)
      let current = chat.value.find((entry) => entry.role === 'assistant' && entry.sessionId === (event.session_id ?? sessionId.value) &&
        ((messageId && entry.messageId === messageId) || (requestId && entry.requestId === requestId && (!streamId || entry.streamId === streamId))))
      if (!current) {
        const pending = lastPendingAssistant()
        if (pending?.requestId === requestId && pending.sessionId === (event.session_id ?? sessionId.value)) current = pending
      }
      const stream = streamId ? assistantStreams.get(streamId) : undefined
      let answer = content
      let complete = false
      if (content) {
        const digest = await sha256Hex(content)
        complete = Number.isSafeInteger(expectedBytes) && new TextEncoder().encode(content).byteLength === expectedBytes &&
          digest !== null && digest === expectedSha256
        if (!complete) statusText.value = '最终回复长度校验失败；内容已保留并等待会话快照核对。'
      } else if (stream && assistantStreamComplete(stream, expectedChunks, expectedBytes)) {
        const digest = await sha256Hex(stream.rendered)
        answer = stream.rendered
        complete = digest !== null && digest === expectedSha256
      }
      if (current) {
        if (answer) current.content = answer
        current.pending = !complete
        current.incomplete = !complete
        current.messageId = messageId || current.messageId
        current.requestId = requestId || current.requestId
        current.id = current.messageId || current.id
        current.streamId = streamId || current.streamId
        current.contentSha256 = expectedSha256 || current.contentSha256
      } else if (answer.trim() && complete) {
        current = {
          id: messageId || `final-${requestId || event.seq}`, messageId: messageId || undefined,
          requestId: requestId || undefined, streamId: streamId || undefined,
          role: 'assistant', content: answer, sessionId: event.session_id ?? sessionId.value,
          contentSha256: expectedSha256,
        }
        appendChat(current)
      }
      if (!complete && messageId && requestId && Number.isSafeInteger(expectedBytes)) {
        awaitingFinalRecovery.value = { requestId, messageId, contentBytes: expectedBytes, contentSha256: expectedSha256 }
        statusText.value = '流式回复分块不完整，正在通过会话快照恢复。'
      } else if (!complete) {
        statusText.value = '最终回复缺少有效身份或完整性信息；无法确认内容完整，请重新连接读取会话快照。'
      } else {
        statusText.value = completedTurnStatus(turnHadToolError.value)
      }
      break
    }
    case 'tool.started':
      // AgentLoop 可能先流式输出同一轮的文字，再报告 tool call；它尚不是执行结果。
      chat.value = discardPendingAssistant(chat.value)
      if (!findTool(event)) updateTool(event, '执行中', '')
      break
    case 'tool.finished': {
      if (findTool(event)?.status !== '错误') updateTool(event, payload.ok === true ? '完成' : '失败', String(payload.summary ?? ''))
      break
    }
    case 'tool.error': {
      turnHadToolError.value = true
      const item = updateTool(event, '错误', `${String(payload.code)}：${String(payload.message)}`)
      const failedName = String(payload.tool_name ?? item?.name ?? '工具')
      appendChat({
        id: `tool-error-${event.seq}`, role: 'error',
        content: toolFailureNotice(failedName, String(payload.code)),
        keepOnSnapshot: true, sessionId: event.session_id ?? sessionId.value,
      })
      statusText.value = '工具未成功；最终回复不能替代工具结果。'
      break
    }
    case 'permission.required': {
      const confirmationId = String(payload.confirmation_id)
      if (seenConfirmations.has(confirmationId) || seenConfirmations.size >= 4096) break
      seenConfirmations.add(confirmationId)
      clearPermission()
      permissionAttempt.value = null
      const seconds = Math.max(0, Math.min(120, Number(payload.expires_in_seconds) || 0))
      pendingPermission.value = {
        request_id: event.request_id ?? '', confirmation_id: confirmationId,
        tool_call_id: String(payload.tool_call_id), tool_name: String(payload.tool_name),
        risk: String(payload.risk), summary: String(payload.summary), expires_in_seconds: seconds,
        session_id: event.session_id, expires_at: receivedAt + seconds * 1000,
      }
      const record = findTool(event)
      if (record) record.operation = pendingPermission.value.summary
      const remaining = Math.max(0, pendingPermission.value.expires_at - Date.now())
      permissionGate.stage(pendingPermission.value)
      permissionUsed.value = false
      permissionExpired.value = false
      permissionPhase.value = remaining === 0 ? 'expired' : 'waiting'
      permissionNotice.value = remaining === 0 ? '服务端确认已过期；没有可提交的决定。' : '等待选择；有效期由服务端决定。'
      permissionTimer = window.setTimeout(() => {
        clearPermission()
        permissionExpired.value = true
        permissionPhase.value = 'expired'
        permissionNotice.value = '权限确认已过期，未自动批准。'
        statusText.value = '权限确认已过期，未自动批准。'
      }, remaining)
      statusText.value = remaining === 0 ? '权限确认已过期。' : '等待本次工具调用的权限决定。'
      break
    }
    case 'permission.accepted':
      {
        const attempt = permissionAttempts.value.get(String(payload.confirmation_id))
        if (attempt && permissionFeedbackPhase(attempt.phase, attempt.binding, event) === 'accepted' && attempt.phase !== 'accepted') {
          attempt.phase = 'accepted'
          if (permissionAttempt.value === attempt) {
            permissionPhase.value = 'accepted'
            permissionNotice.value = attempt.choice === 'n'
              ? '服务端已接受拒绝决定，等待工具安全结果。'
              : '服务端已接受授权决定，等待工具结果。'
            statusText.value = permissionNotice.value
          }
        }
      }
      break
    case 'permission.resolved':
      {
        const attempt = permissionAttempts.value.get(String(payload.confirmation_id))
        if (attempt && permissionEventMatches(attempt.binding, event, payload)) {
          if (attempt.phase === 'accepted' && permissionAttempt.value === attempt) {
            permissionNotice.value = '服务端已接受决定。实际执行结果见工具记录。'
            statusText.value = permissionNotice.value
          } else if (attempt.phase === 'sending' && permissionAttempt.value === attempt) {
            // resolved 可能来自超时/取消；只有 permission.accepted 才能证明决定被 broker 接受。
            permissionPhase.value = 'failed'
            permissionNotice.value = '收到确认处理结果，但未收到服务端接受确认；执行结果请以工具记录核实，不会重发决定。'
            statusText.value = permissionNotice.value
          }
        }
        if (permissionEventMatches(pendingPermission.value, event, payload)) {
          clearPermission()
          permissionPhase.value = 'failed'
          permissionNotice.value = '确认已由服务端结束但未获接受；没有自动批准。'
        }
      }
      break
    case 'command.output':
      {
        if (event.request_id && ignoredClearOutputRequestIds.has(event.request_id)) break
        const commandSessionId = event.session_id ?? sessionId.value
        const isResumeNotice = Boolean(
          sessionId.value && commandSessionId && commandSessionId !== sessionId.value &&
          String(payload.text).startsWith('已恢复会话：'),
        )
      appendChat({
        id: `command-${event.seq}`, role: 'system', content: String(payload.text),
        // 恢复提示不是归档消息；不能把它排到恢复历史的最新对话之后。
        keepOnSnapshot: !isResumeNotice, sessionId: commandSessionId,
      })
      }
      break
    case 'command.error':
    case 'turn.rejected':
    case 'server.error':
      if (event.type === 'server.error' && event.request_id === latestSessionListRequestId.value) {
        sessionListNotice.finish(event.request_id ?? '')
        sessionListLoading.value = false
        sessionListManualRefreshPending.value = false
        sessionListError.value = `会话列表读取失败：${String(payload.code)}`
        break
      }
      if (event.type === 'server.error' && event.request_id === latestTrashListRequestId.value) {
        trashListLoading.value = false
        trashListError.value = `回收站读取失败：${String(payload.code)}`
        break
      }
      if (event.type === 'server.error' && pendingSessionMutation.value &&
          event.request_id === pendingSessionMutation.value.requestId) {
        const operationType = pendingSessionMutation.value.type
        pendingSessionMutation.value = null
        if (operationType === 'session.rename') {
          renameBusy.value = false
          renameError.value = `重命名失败：${String(payload.code)}。`
        }
        const message = `会话操作失败：${String(payload.code)}。未确认成功的操作不会从列表中隐藏。`
        if (operationType.includes('trash')) trashListError.value = message
        else sessionListError.value = message
        statusText.value = message
        trashActionNotice.value = message
        // 协议/参数拒绝发生在操作执行前，无需刷新即可保留错误；其他失败可能发生在
        // 文件或索引操作中，重新读取服务端事实，但刷新期间不清除上面的错误提示。
        if (payload.code !== 'web_message_invalid' && payload.code !== 'request_id_invalid') {
          refreshSessionList()
          refreshTrashList()
        }
        break
      }
      if (payload.code === 'turn_cancel_requested') {
        if (event.request_id === activeRequestId.value) {
          cancelRequested.value = false
          statusText.value = '服务端没有可停止的匹配请求，请查看本轮实际结果。'
        }
        break
      }
      let permissionFeedback = false
      const failedNewChat = pendingNewChat.value?.requestId === event.request_id
      if (event.type === 'server.error') {
        const attempt = permissionAttempts.value.get(String(payload.confirmation_id))
        if (attempt && permissionEventMatches(attempt.binding, event, payload)) {
          permissionFeedback = true
          if (permissionFeedbackPhase(attempt.phase, attempt.binding, event) === 'failed' && attempt.phase === 'sending') {
            attempt.phase = 'failed'
            if (permissionAttempt.value === attempt) {
              permissionPhase.value = 'failed'
              permissionNotice.value = '服务端未接受此确认（已过期、错绑或已处理）；不会自动重发。'
              statusText.value = permissionNotice.value
            }
          }
        } else if (permissionEventMatches(pendingPermission.value, event, payload)) {
          clearPermission()
          permissionFeedback = true
          permissionPhase.value = 'failed'
          permissionNotice.value = '服务端拒绝了当前确认（已过期或身份不匹配）；未批准任何操作。'
          statusText.value = permissionNotice.value
        }
      }
      appendChat({
        id: `error-${event.seq}`, role: 'error',
        content: `${String(payload.code)}${payload.message ? `：${String(payload.message)}` : ''}`,
        keepOnSnapshot: event.type === 'command.error', sessionId: event.session_id ?? sessionId.value,
        requestId: event.request_id,
      })
      const failedRestore = pendingSessionRestore.value
      if (failedRestore && failedRestore.requestId === event.request_id) {
        ignoreRestoreRequest(failedRestore.requestId)
        pendingSessionRestore.value = null
        switchNotice.finish(failedRestore.requestId)
        if (sessionSwitchRequestId.value === failedRestore.requestId) sessionSwitchRequestId.value = null
        statusText.value = `恢复失败，会话未切换：${String(payload.code)}`
      }
      if (pendingNewChat.value?.requestId === event.request_id) {
        if (newChatSnapshotTimer !== undefined) window.clearTimeout(newChatSnapshotTimer)
        newChatSnapshotTimer = undefined
        pendingNewChat.value = null
        activeRequestId.value = null
        busy.value = false
        delayedBusyNotice.finish(event.request_id ?? '')
        statusText.value = `新聊天失败，当前会话保持不变：${String(payload.code)}`
      }
      if (event.type === 'turn.rejected') {
        delayedBusyNotice.finish(event.request_id ?? '')
        acceptedRequestId.value = null
        busy.value = false
        activeRequestId.value = null
        if (pendingNewChat.value?.requestId === event.request_id) {
          if (newChatSnapshotTimer !== undefined) window.clearTimeout(newChatSnapshotTimer)
          newChatSnapshotTimer = undefined
          pendingNewChat.value = null
          statusText.value = `新聊天失败，当前会话保持不变：${String(payload.code)}`
        }
        const rejectedRestore = pendingSessionRestore.value
        if (rejectedRestore && rejectedRestore.requestId === event.request_id) {
          ignoreRestoreRequest(rejectedRestore.requestId)
          pendingSessionRestore.value = null
          switchNotice.finish(rejectedRestore.requestId)
          if (sessionSwitchRequestId.value === rejectedRestore.requestId) sessionSwitchRequestId.value = null
        }
      }
      if (String(payload.code) === 'event_queue_full') lastServerError.value = 'event_queue_full'
      if (!permissionFeedback && !failedNewChat) {
        statusText.value = String(payload.code) === 'event_queue_full'
          ? '输出队列过载；本轮输出可能不完整。可重新连接查看已保存的会话，页面不会重发请求。'
          : '服务端拒绝或报告了安全错误。'
      }
      break
    case 'turn.stopped':
      delayedBusyNotice.finish(event.request_id ?? '')
      acceptedRequestId.value = null
      if (pendingPermission.value?.request_id === event.request_id) {
        clearPermission()
        permissionPhase.value = 'failed'
        permissionNotice.value = '本轮已停止，待确认决定已失效。'
      }
      turnStopStatus.value = describeTurnStop(String(payload.code), payload.iteration, payload.max_iterations)
      const stopped = lastPendingAssistant()
      if (stopped) await finishStoppedReply(stopped, event)
      liveTools.value = markPendingToolsUnconfirmed(liveTools.value, String(payload.code))
      statusText.value = `${describeTurnStop(String(payload.code), payload.iteration, payload.max_iterations)} (${String(payload.code)})`
      break
  }
}

function findTool(event: Envelope) {
  return liveTools.value.find(item => item.key === toolEventKey(event, sessionId.value))
}

function updateTool(event: Envelope, status: string, detail: string) {
  const item = findTool(event)
  if (item) {
    item.status = status
    item.detail = detail
    return item
  }
  const record = { key: toolEventKey(event, sessionId.value), id: String(event.payload.tool_call_id ?? ''),
    name: String(event.payload.tool_name ?? '工具'), status, detail }
  liveTools.value = [...liveTools.value.slice(-79), record]
  return record
}

function lastPendingAssistant() {
  for (let index = chat.value.length - 1; index >= 0; index -= 1) {
    const item = chat.value[index]
    if (item.role === 'assistant' && item.pending) return item
  }
  return undefined
}

function clearPermission() {
  const restoreFocus = permissionPanel.value?.contains(document.activeElement)
  if (permissionTimer !== undefined) window.clearTimeout(permissionTimer)
  permissionTimer = undefined
  pendingPermission.value = null
  permissionOpen.value = false
  permissionGate.clear()
  if (restoreFocus) void nextTick(() => {
    (document.getElementById('permission-entry') ?? document.getElementById('tools-entry'))?.focus()
  })
}

async function openOrClosePermission() {
  if (!window.matchMedia('(max-width: 959px)').matches) {
    permissionPanel.value?.focus()
    return
  }
  permissionOpen.value = !permissionOpen.value
  await nextTick()
  if (permissionOpen.value) permissionPanel.value?.focus()
  else document.getElementById('permission-entry')?.focus()
}

onBeforeUnmount(() => {
  if (permissionTimer !== undefined) window.clearTimeout(permissionTimer)
  if (newChatSnapshotTimer !== undefined) window.clearTimeout(newChatSnapshotTimer)
  clearSessionListPrompt()
  switchNotice.reset()
  delayedBusyNotice.reset()
  socket?.close()
})
</script>

<template>
  <main class="page-shell" :class="{ 'history-visible': historyOpen, 'initial-connect': !sessionId && connection !== 'connected' }">
    <WorkbenchHeader :connection="connection" :mode="mode" :session-id="sessionId"
      :title="visibleSessions.find(item => item.session_id === sessionId)?.title || '新聊天'"
      :busy="showRequestBusyPrompt" @disconnect="disconnect"
      :cancel-requested="cancelRequested" :tools-open="toolsOpen" :has-permission="!!pendingPermission"
      :permission-open="permissionOpen" :history-open="historyOpen" @toggle-history="historyOpen = !historyOpen"
      @toggle-tools="toolsOpen = !toolsOpen"
      @toggle-permission="openOrClosePermission" />

    <section v-if="connection !== 'connected'" class="connect-card">
      <div><span class="brand-mark" aria-hidden="true">N</span><h2>连接本机 NewCode</h2>
        <p>从启动终端复制访问令牌。令牌仅保存在当前页面，刷新后需重新输入。</p></div>
      <div class="connect-row">
        <el-input v-model="tokenDraft" type="password" show-password autocomplete="off" placeholder="粘贴启动终端显示的令牌" @keyup.enter="connect" />
        <el-button type="primary" :disabled="!canConnect" @click="connect">连接</el-button>
      </div>
      <p v-if="!sessionId && conversationStatus !== initialStatus" role="status">{{ conversationStatus }}</p>
    </section>

    <div class="workspace-grid" :class="{ 'has-tools': toolsOpen, 'has-permission': !!pendingPermission, 'has-history': historyOpen }">
      <SessionSidebar :open="historyOpen" :connected="connection === 'connected'" :busy="busy"
        :session-restore-pending="!!pendingSessionRestore || !!sessionSwitchRequestId"
        :permission-pending="!!pendingPermission" :show-busy-notice="showRequestBusyPrompt" :loading="sessionListLoading"
        :refresh-prompt="sessionListRefreshPrompt" :manual-refresh-pending="sessionListManualRefreshPending"
        :truncated="sessionListTruncated"
        :error="sessionListError" :restoring-session-id="sidebarSwitchingSession?.targetSessionId ?? null"
        :switching-session-id="sidebarSwitchingSession?.targetSessionId ?? null"
        :current-session-id="sessionId" :sessions="visibleSessions" :trash="recycledSessions"
        :trash-loading="trashListLoading" :trash-truncated="trashListTruncated" :trash-total-count="trashTotalCount" :trash-error="trashListError"
        :mutation-notice="trashActionNotice" :mutation-busy="!!pendingSessionMutation"
        :new-chat-disabled="connection !== 'connected' || busy || !!pendingPermission || !!pendingSessionRestore || !!pendingSessionMutation"
        :new-chat-pending="!!pendingNewChat" :rename-result="renameResult" :rename-error="renameError" :rename-busy="renameBusy"
        @toggle="historyOpen = false" @new-chat="startNewChat" @rename-start="renameError = ''" @rename="renameSession"
        @refresh="refreshSessionList(true)" @select="selectSavedSession" @reorder="reorderSession"
        @trash="trashSession" @open-trash="refreshTrashList" @restore="restoreRecycledSession"
        @delete-one="deleteRecycledSession" @delete-many="deleteRecycledSessions" @empty-trash="emptyRecycleBin" />
      <section class="conversation panel">
        <ChatTranscript :chat="chat" :history-truncated="historyTruncated" :session-id="sessionId" />
        <ComposerBox v-model="input" :connected="connection === 'connected'" :busy="busy" :show-busy-label="showRequestBusyPrompt"
          :stopping="cancelRequested" :can-stop="canStop" :can-submit="canSubmit"
          :session-switching="!!pendingSessionRestore || !!sessionSwitchRequestId || !!pendingNewChat" @submit="sendTurn" @stop="stopTurn" />
        <div class="turn-status" role="status">{{ conversationStatus }}</div>
      </section>

      <aside v-if="toolsOpen || pendingPermission" class="side-column" aria-label="工具与权限">
        <PermissionPanel v-if="pendingPermission" ref="permissionPanel" :binding="pendingPermission"
          :open="permissionOpen" :can-respond="connection === 'connected' && !permissionUsed && permissionPhase === 'waiting'"
          :phase="permissionPhase" :notice="permissionNotice" @toggle="openOrClosePermission" @respond="respond" />
        <ToolPanel v-show="toolsOpen" :tools="tools" @close="toolsOpen = false" />
      </aside>
    </div>
    <footer v-if="!pendingPermission && permissionPhase !== 'idle'" class="permission-feedback" role="status">
      {{ permissionNotice || (permissionExpired ? '权限确认已过期或失效；不会自动批准。' : '确认状态已结束。') }}
    </footer>
  </main>
</template>
