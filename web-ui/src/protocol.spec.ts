import { describe, expect, it } from 'vitest'
import { canSelectSavedSession, completedTurnStatus, composerPrimaryLabel, createSessionRenameMessage, finishStoppedReply, newChatSnapshotMatches, normalizeSessionTitle, parseEnvelope, permissionFeedbackPhase, projectToolRecords, sessionRestoreSnapshotMatches, sessionRowsForLatestResponse, sessionsWithConfirmedNewChat, shouldSendComposer, shouldShowStopButton, toolEventKey, type ChatEntry, type Envelope } from './protocol'

describe('工作台交互', () => {
  it('新聊天只接受匹配且确实切换到空闲空会话的 /clear 快照', () => {
    const pending = { requestId: 'clear-1', previousSessionId: '20261208-120000-ab12' }
    const valid: Envelope = { type: 'session.snapshot', seq: 1, request_id: 'clear-1',
      session_id: '20261208-120001-cd34', payload: { session_id: '20261208-120001-cd34', busy: false, messages: [] } }
    expect(newChatSnapshotMatches(pending, valid)).toBe(true)
    expect(newChatSnapshotMatches(pending, { ...valid, request_id: 'other' })).toBe(false)
    expect(newChatSnapshotMatches(pending, { ...valid, session_id: pending.previousSessionId,
      payload: { ...valid.payload, session_id: pending.previousSessionId } })).toBe(false)
    expect(newChatSnapshotMatches(pending, { ...valid, payload: { ...valid.payload, messages: [{ role: 'user' }] } })).toBe(false)
    expect(newChatSnapshotMatches(pending, { ...valid, payload: { ...valid.payload, busy: true } })).toBe(false)
  })

  it('新聊天只有服务端确认后才插入顶部，且其他条目的相对顺序不变', () => {
    const alpha = { session_id: '20261208-120000-ab12', title: 'ALPHA', updated_at: '2026-12-08T12:00:00Z', message_count: 2 }
    const beta = { ...alpha, session_id: '20261208-120001-cd34', title: 'BETA' }
    expect(sessionsWithConfirmedNewChat([alpha, beta], null, 'now')).toEqual([alpha, beta])
    expect(sessionsWithConfirmedNewChat([alpha, beta], '20261208-120002-ef56', 'now').map(row => row.session_id))
      .toEqual(['20261208-120002-ef56', alpha.session_id, beta.session_id])
    expect(sessionsWithConfirmedNewChat([alpha, beta], '20261208-120001-cd34', 'now'))
      .toEqual([{ ...beta, title: '新聊天' }, alpha])
  })

  it('重命名请求字段固定，名称首尾清理且拒绝空名、超长和控制字符', () => {
    expect(createSessionRenameMessage('rename-1', '20261208-120000-ab12', '标题')).toEqual({
      type: 'session.rename', request_id: 'rename-1', session_id: '20261208-120000-ab12', title: '标题',
    })
    expect(normalizeSessionTitle('  新标题  ')).toBe('新标题')
    expect(normalizeSessionTitle('x'.repeat(64))).toBe('x'.repeat(64))
    expect(normalizeSessionTitle('  ')).toBeNull()
    expect(normalizeSessionTitle('x'.repeat(65))).toBeNull()
    expect(normalizeSessionTitle('a\nb')).toBeNull()
    expect(parseEnvelope(JSON.stringify({ type: 'session.renamed', seq: 1, request_id: 'rename-1',
      session_id: '20261208-120001-cd34', payload: { session_id: '20261208-120000-ab12', title: '新标题' } }))).not.toBeNull()
    expect(parseEnvelope(JSON.stringify({ type: 'session.renamed', seq: 1, request_id: 'rename-1',
      session_id: '20261208-120001-cd34', payload: { session_id: '20261208-120000-ab12', title: ' 新标题 ' } }))).toBeNull()
  })

  it('忽略过时会话列表响应，最新响应按 session ID 原序呈现', () => {
    const alpha = { session_id: '20261208-120000-ab12', title: '同名', updated_at: '2026-12-08T12:00:00Z', message_count: 1 }
    const beta = { ...alpha, session_id: '20261208-120001-cd34' }
    const current = [alpha, beta]
    const stale: Envelope = { type: 'session.listed', seq: 1, request_id: 'old',
      payload: { sessions: [beta, alpha], truncated: false } }
    const latest: Envelope = { type: 'session.listed', seq: 2, request_id: 'new',
      payload: { sessions: [alpha, beta], truncated: false } }
    expect(sessionRowsForLatestResponse(current, stale, 'new')).toBeNull()
    expect(sessionRowsForLatestResponse(current, latest, 'new')?.map(row => row.session_id))
      .toEqual([alpha.session_id, beta.session_id])
  })

  it('Enter 发送、Shift+Enter 换行，中文输入法组字期间不误发', () => {
    const key = { key: 'Enter', shiftKey: false, isComposing: false, keyCode: 13, repeat: false }
    expect(shouldSendComposer(key, false, true)).toBe(true)
    expect(shouldSendComposer({ ...key, shiftKey: true }, false, true)).toBe(false)
    for (const overrides of [{ isComposing: true }, { keyCode: 229 }, { repeat: true }]) {
      expect(shouldSendComposer({ ...key, ...overrides }, false, true)).toBe(false)
    }
    expect(shouldSendComposer(key, true, true)).toBe(false)
    expect(shouldSendComposer(key, false, false)).toBe(false)
  })

  it('独立工具失败仍保留记录，同时明确最终回复已完成', () => {
    expect(completedTurnStatus(false)).toBe('回复完成。')
    expect(completedTurnStatus(true)).toContain('回复完成，但本轮有工具失败')
    expect(completedTurnStatus(true)).toContain('核实工具记录')
  })

  it('仅历史会话恢复时隐藏停止按钮，普通运行任务仍显示', () => {
    expect(shouldShowStopButton(true, true)).toBe(false)
    expect(shouldShowStopButton(true, false)).toBe(true)
    expect(shouldShowStopButton(false, false)).toBe(false)
    expect(composerPrimaryLabel(true, false, false, false)).toBe('发送')
    expect(composerPrimaryLabel(true, true, false, false)).toBe('运行中')
    expect(composerPrimaryLabel(true, false, false, true)).toBe('停止请求中')
  })

  it('同调用 ID 的不同请求和会话不互相覆盖，快照简版不覆盖实时失败', () => {
    const event: Envelope = { type: 'tool.error', seq: 1, session_id: 's1', request_id: 'r1', payload: { tool_call_id: 'call' } }
    const key = toolEventKey(event, '')
    const other = toolEventKey({ ...event, request_id: 'r2' }, '')
    expect(key).not.toBe(other)
    expect(key).not.toBe(toolEventKey({ ...event, session_id: 's2' }, ''))
    const record = { id: 'call', name: 'write_file', status: '错误', detail: '具体错误，完整描述', key }
    const live = [record, { ...record, key: other, status: '结果未确认', detail: '已断连' }]
    const snapshot = [{ id: 'call', name: 'write_file', status: '失败', detail: '具体错误' }]
    expect(projectToolRecords(snapshot, live, 's1')).toEqual(live)
  })

  it('只有匹配的服务端接受可升级为已接受，重复和错绑不能改变结果', () => {
    const binding: PermissionBinding = {
      request_id: 'r1', session_id: 's1', confirmation_id: 'c1', tool_call_id: 't1',
      tool_name: 'write_file', risk: 'high', summary: '', expires_in_seconds: 1, expires_at: 1000,
    }
    const event: Envelope = { type: 'permission.accepted', seq: 2, request_id: 'r1', session_id: 's1', payload: { confirmation_id: 'c1', tool_call_id: 't1' } }
    expect(permissionFeedbackPhase('sending', binding, { ...event, type: 'permission.resolved' })).toBe('sending')
    expect(permissionFeedbackPhase('sending', binding, { ...event, session_id: 'wrong' })).toBe('sending')
    expect(permissionFeedbackPhase('sending', { ...binding, confirmation_id: 'c2' }, event)).toBe('sending')
    expect(permissionFeedbackPhase('failed', binding, event)).toBe('failed')
    expect(permissionFeedbackPhase('expired', binding, event)).toBe('expired')
    const accepted = permissionFeedbackPhase('sending', binding, event)
    expect(accepted).toBe('accepted')
    expect(permissionFeedbackPhase(accepted, binding, event)).toBe('accepted')
    expect(permissionFeedbackPhase(accepted, binding, { ...event, type: 'server.error', payload: { ...event.payload, code: 'confirmation_stale' } })).toBe('accepted')
  })
})
import { applyAssistantFinal, applyPermissionFeedback, assistantStreamComplete, belongsToActiveRequest, canClaimPermission, createAssistantStreamBuffer, createPermissionReply, createSessionReorderMessage, createSessionTrashMessage, describeTurnStop, discardPendingAssistant, isChatNearBottom, limitChatHistory, MAX_DISPLAY_MESSAGES, markPendingToolsUnconfirmed, mergeSnapshotChat, permissionConnectionClosed, permissionEventMatches, PermissionDecisionGate, recordAssistantChunk, restoreToolRecords, sha256Hex, snapshotReplyMatches, submitPermissionDecision, toolFailureNotice, type PermissionBinding } from './protocol'

describe('WebSocket 协议投影', () => {
  it('验证侧栏排序与回收站事件的固定字段和请求身份', () => {
    const row = { session_id: '20261208-120000-ab12', title: '短标题', deleted_at: '2026-12-08T12:00:00+00:00', message_count: 2 }
    expect(parseEnvelope(JSON.stringify({ type: 'session.trash_listed', seq: 1, request_id: 'trash-1',
      session_id: '20261208-120001-cd34', payload: { sessions: [row], truncated: false, total_count: 1 } }))).not.toBeNull()
    expect(parseEnvelope(JSON.stringify({ type: 'session.trashed', seq: 2, request_id: 'move-1',
      session_id: '20261208-120001-cd34', payload: { session_id: row.session_id, path: 'C:/private' } }))).toBeNull()
    expect(parseEnvelope(JSON.stringify({ type: 'session.trash_listed', seq: 3, request_id: 'trash-2',
      session_id: '20261208-120001-cd34', payload: { sessions: [], truncated: false, total_count: -1 } }))).toBeNull()
  })

  it('拖动和普通删除只生成后端允许的字段，不包含路径或额外元数据', () => {
    expect(createSessionReorderMessage('web-session-abc-1', '20261208-120000-ab12', null)).toEqual({
      type: 'session.reorder', request_id: 'web-session-abc-1',
      session_id: '20261208-120000-ab12', before_session_id: null,
    })
    expect(createSessionTrashMessage('web-session-abc-2', '20261208-120000-ab12')).toEqual({
      type: 'session.trash', request_id: 'web-session-abc-2', session_id: '20261208-120000-ab12',
    })
  })

  it('同一会话停止长文后继续提问，连续快照保留原请求下的片段与两轮状态', async () => {
    const q1 = '请写长文'
    const q2 = '请简短回复'
    const sharedText = '已收到的半篇回复。'.repeat(100)
    const bytes = new TextEncoder().encode(sharedText).byteLength
    const digest = await sha256Hex(sharedText)
    // 普通提问由 App 本地回显，收到快照时由归档版本替换。
    const question = (id: string, content: string): ChatEntry => ({
      id, role: 'user', content, sessionId: 's', requestId: id, keepOnSnapshot: false,
    })
    const partial: ChatEntry = {
      id: 'stream-r1', role: 'assistant', content: sharedText, sessionId: 's', requestId: 'r1', pending: true,
    }
    const event: Envelope = {
      type: 'turn.stopped', seq: 2, session_id: 's', request_id: 'r1',
      payload: { code: 'turn_cancelled', reason: 'user_cancelled', output_sha256: digest, output_bytes: bytes },
    }
    await finishStoppedReply(partial, { ...event, request_id: 'r2' })
    expect(partial.pending).toBe(true)
    await finishStoppedReply(partial, event)
    expect(partial).toMatchObject({ pending: false, stoppedPartial: true, incomplete: false })
    const afterStop = [question('r1', q1), partial]
    expect(afterStop.map(entry => entry.id)).toEqual(['r1', 'stream-r1'])

    const user1 = { role: 'user', content: q1, message_id: 'u1', request_id: 'r1' }
    const cancelledSnapshot = mergeSnapshotChat([user1], afterStop, 's')
    expect(cancelledSnapshot.map(entry => entry.id)).toEqual(['u1', 'stream-r1'])
    const short = '短回复'
    const shortDigest = await sha256Hex(short)
    const nextSnapshot = [user1, { role: 'user', content: q2, message_id: 'u2', request_id: 'r2' },
      { role: 'assistant', content: short, message_id: 'a2', request_id: 'r2', content_sha256: shortDigest }]
    const final: ChatEntry = { id: 'a2', messageId: 'a2', role: 'assistant', content: short,
      requestId: 'r2', sessionId: 's', contentSha256: shortDigest ?? undefined, incomplete: false }
    const merged = mergeSnapshotChat(nextSnapshot, [...cancelledSnapshot, question('r2', q2), final], 's')
    const repeated = mergeSnapshotChat(nextSnapshot, merged, 's')
    expect(repeated.map(entry => entry.content)).toEqual([q1, sharedText, q2, short])
    expect(repeated[1]).toMatchObject({ requestId: 'r1', stoppedPartial: true, incomplete: false })
    expect(repeated[3]).toMatchObject({ requestId: 'r2', messageId: 'a2' })
    expect(repeated[3].stoppedPartial).toBeUndefined()
    expect(await snapshotReplyMatches(repeated[3], new TextEncoder().encode(short).byteLength)).toBe(true)

    // 快照先于第二条本地提问到达，同文的最终回复也不能吞掉上一轮片段。
    const sameTextSnapshot = [...nextSnapshot.slice(0, 2),
      { ...nextSnapshot[2], content: sharedText, content_sha256: digest }]
    const arrivalDuringSnapshot = mergeSnapshotChat(sameTextSnapshot, cancelledSnapshot, 's')
    expect(arrivalDuringSnapshot.map(entry => entry.id)).toEqual(['u1', 'stream-r1', 'u2', 'a2'])
    expect(arrivalDuringSnapshot[3].stoppedPartial).toBeUndefined()

    const corrupted = { ...partial, pending: true, stoppedPartial: undefined, content: '缺块' }
    await finishStoppedReply(corrupted, event)
    expect(corrupted).toMatchObject({ stoppedPartial: true, incomplete: true })
    const failed = { ...partial, pending: true, stoppedPartial: undefined }
    await finishStoppedReply(failed, { ...event, payload: { code: 'provider_error', reason: 'provider_error' } })
    expect(failed.incomplete).toBe(true)
    expect(failed.stoppedPartial).toBeUndefined()
  })
  it('接受有界流身份、最终消息完整性与真实终态字段', () => {
    expect(parseEnvelope(JSON.stringify({
      type: 'assistant.delta', seq: 3, request_id: 'r1', payload: {
        text: '分块', stream_id: 'r1:3', chunk_index: 0,
      },
    }))).not.toBeNull()
    expect(parseEnvelope(JSON.stringify({
      type: 'assistant.final', seq: 4, request_id: 'r1', payload: {
        content: '', message_id: 'msg_1', stream_id: 'r1:3', content_bytes: 6, chunk_count: 1,
        content_sha256: 'a'.repeat(64), finish_reason: 'stop',
      },
    }))).not.toBeNull()
    expect(parseEnvelope(JSON.stringify({
      type: 'session.state', seq: 5, request_id: 'r1', payload: {
        busy: false, end_reason: 'completed', message_id: 'msg_1', output_bytes: 6,
        output_sha256: 'a'.repeat(64), finish_reason: 'stop',
      },
    }))).not.toBeNull()
    expect(parseEnvelope(JSON.stringify({
      type: 'assistant.delta', seq: 6, payload: { text: 'x', stream_id: 'r1:1', chunk_index: -1 },
    }))).toBeNull()
    expect(parseEnvelope(JSON.stringify({
      type: 'session.snapshot', seq: 7, payload: {
        session_id: 's1', mode: 'do', busy: false, tool_records: [], history_truncated: false,
        messages: [{ role: 'assistant', content: 'x', truncated: false, message_id: 'm1' }],
      },
    }))).toBeNull()
    expect(belongsToActiveRequest('assistant.delta', 'r1', 'r1')).toBe(true)
    expect(belongsToActiveRequest('assistant.delta', 'r0', 'r1')).toBe(false)
    expect(belongsToActiveRequest('assistant.delta', undefined, 'r1')).toBe(false)
    expect(belongsToActiveRequest('session.snapshot', undefined, 'r1')).toBe(true)
  })

  it('重复分块幂等，缺块与冲突重复不会通过完整性校验', () => {
    const stream = createAssistantStreamBuffer()
    recordAssistantChunk(stream, 1, '世界')
    recordAssistantChunk(stream, 1, '世界')
    expect(stream.rendered).toBe('')
    expect(assistantStreamComplete(stream, 2, 9)).toBe(false)
    recordAssistantChunk(stream, 0, '你好')
    expect(stream.rendered).toBe('你好世界')
    expect(assistantStreamComplete(stream, 2, new TextEncoder().encode('你好世界').byteLength)).toBe(true)
    recordAssistantChunk(stream, 1, '重复内容不一致')
    expect(assistantStreamComplete(stream, 2, 12)).toBe(false)
  })

  it('替换分块从新序列开始，取消与过载不显示为工具失败', () => {
    const stream = createAssistantStreamBuffer()
    recordAssistantChunk(stream, 0, '旧内容')
    recordAssistantChunk(stream, 0, '新内容', true)
    expect(stream.rendered).toBe('新内容')
    expect(describeTurnStop('turn_cancelled')).toContain('已取消')
    expect(describeTurnStop('event_queue_full')).toContain('过载')
    expect(describeTurnStop('provider_error')).toContain('模型服务请求失败')
    expect(describeTurnStop('turn_cancelled')).not.toContain('工具失败')
  })

  it('最大轮次停止展示实际进度且不声称完成或额外总结', () => {
    const event = parseEnvelope(JSON.stringify({
      type: 'turn.stopped', seq: 1, request_id: 'r1',
      payload: { code: 'max_iterations', reason: 'max_iterations', iteration: 24, max_iterations: 24 },
    }))
    const message = describeTurnStop('max_iterations', event?.payload.iteration, event?.payload.max_iterations)
    expect(event).not.toBeNull()
    expect(message).toContain('24/24')
    expect(message).toContain('本轮未完成')
    expect(message).toContain('未额外调用模型生成总结')
    expect(parseEnvelope(JSON.stringify({
      type: 'turn.stopped', seq: 2, request_id: 'r1',
      payload: { code: 'max_iterations', reason: 'max_iterations', iteration: 65, max_iterations: 24 },
    }))).toBeNull()
  })

  it('校验服务端 envelope，并拒绝未知字段和 malformed payload', () => {
    expect(parseEnvelope(JSON.stringify({ type: 'assistant.delta', seq: 1, payload: { text: '<script>x</script>' } }))?.type)
      .toBe('assistant.delta')
    expect(parseEnvelope(JSON.stringify({ type: 'assistant.delta', seq: 1, payload: { text: 'x', raw: 'secret' } })))
      .toBeNull()
    expect(parseEnvelope(JSON.stringify({
      type: 'permission.required', seq: 2, payload: {
        confirmation_id: 'c', tool_call_id: 't', tool_name: 'write_file', risk: 'high', summary: '确认', expires_in_seconds: 30,
      },
    }))).toBeNull()
    expect(parseEnvelope('{bad json')).toBeNull()
  })

  it('确认仅使用服务端绑定字段，过期/已消费 binding 不可再次领取', () => {
    const binding: PermissionBinding = {
      request_id: 'req-7', confirmation_id: 'confirm-2', tool_call_id: 'call-9',
      tool_name: 'write_file', risk: 'high', summary: '写入文件', expires_in_seconds: 1,
      session_id: 'session-1', expires_at: 2_000,
    }
    expect(JSON.parse(createPermissionReply(binding, 'o'))).toEqual({
      type: 'permission.respond', request_id: 'req-7', confirmation_id: 'confirm-2',
      tool_call_id: 'call-9', choice: 'o',
    })
    expect(canClaimPermission(binding, 'confirm-2', 1_999)).toBe(true)
    expect(canClaimPermission(binding, 'confirm-2', 2_000)).toBe(false)
    expect(canClaimPermission(null, 'confirm-2', 1)).toBe(false)
    const gate = new PermissionDecisionGate()
    gate.stage(binding)
    expect(gate.claim('confirm-2', 's', 1_999)).not.toBeNull()
    expect(gate.claim('confirm-2', 's', 1_999)).toBeNull()
    gate.stage(binding)
    expect(gate.claim('confirm-2', 'o', 2_000)).toBeNull()
  })

  it('send=false 标记失败且绝不自动重发，发送后断连状态保持未知而非接受', () => {
    const binding: PermissionBinding = {
      request_id: 'req-send', confirmation_id: 'confirm-send', tool_call_id: 'call-send',
      tool_name: 'write_file', risk: 'high', summary: '写文件', expires_in_seconds: 30,
      session_id: 'session-send', expires_at: 50_000,
    }
    const gate = new PermissionDecisionGate()
    gate.stage(binding)
    let attempts = 0
    const failedSend = () => { attempts += 1; return false }
    expect(submitPermissionDecision(gate, binding, 'o', 1_000, failedSend)).toBe('failed')
    expect(submitPermissionDecision(gate, binding, 'o', 1_001, failedSend)).toBe('expired')
    expect(attempts).toBe(1)

    const secondGate = new PermissionDecisionGate()
    secondGate.stage(binding)
    expect(submitPermissionDecision(secondGate, binding, 'o', 1_000, () => true)).toBe('sending')
    // 本地 send 返回 true 仅表示交给 WebSocket，不是服务端接受。
    expect(attempts).toBe(1)
  })

  it('延迟或重复接受反馈必须匹配 request/session/confirmation/tool 全部绑定', () => {
    const binding: PermissionBinding = {
      request_id: 'req-bound', confirmation_id: 'confirm-bound', tool_call_id: 'call-bound',
      tool_name: 'write_file', risk: 'high', summary: '写文件', expires_in_seconds: 30,
      session_id: 'session-bound', expires_at: 50_000,
    }
    const payload = { confirmation_id: binding.confirmation_id, tool_call_id: binding.tool_call_id }
    const correct = { type: 'permission.accepted', seq: 4, request_id: 'req-bound', session_id: 'session-bound', payload }
    expect(permissionEventMatches(binding, correct, payload)).toBe(true)
    expect(applyPermissionFeedback('sending', true)).toBe('accepted')
    expect(applyPermissionFeedback(applyPermissionFeedback('sending', true), true)).toBe('accepted')
    expect(applyPermissionFeedback('accepted', false)).toBe('accepted')
    expect(applyPermissionFeedback('sending', false)).toBe('failed')
    expect(applyPermissionFeedback('failed', true)).toBe('accepted') // 后到的 broker 接受证据优先于本地暂态错误
    expect(permissionEventMatches(binding, { ...correct, request_id: 'old-request' }, payload)).toBe(false)
    expect(permissionEventMatches(binding, { ...correct, session_id: 'old-session' }, payload)).toBe(false)
    expect(permissionEventMatches(binding, correct, { ...payload, tool_call_id: 'other-call' })).toBe(false)
    expect(permissionEventMatches(binding, correct, { ...payload, confirmation_id: 'old-confirmation' })).toBe(false)
  })

  it('断连使待发送或已发送未确认状态失效，不改变已接受状态', () => {
    expect(permissionConnectionClosed('waiting')).toBe('failed')
    expect(permissionConnectionClosed('sending')).toBe('failed')
    expect(permissionConnectionClosed('accepted')).toBe('accepted')
  })

  it('两个连续确认使用独立绑定；前一确认反馈不能替代后一确认', () => {
    const makeBinding = (suffix: string): PermissionBinding => ({
      request_id: `req-${suffix}`, confirmation_id: `confirm-${suffix}`, tool_call_id: `call-${suffix}`,
      tool_name: 'write_file', risk: 'high', summary: '写文件', expires_in_seconds: 30,
      session_id: 'session-sequential', expires_at: 50_000,
    })
    const gate = new PermissionDecisionGate()
    const sent: Record<string, unknown>[] = []
    const send = (payload: Record<string, unknown>) => { sent.push(payload); return true }
    const first = makeBinding('1')
    gate.stage(first)
    expect(submitPermissionDecision(gate, first, 'o', 1_000, send)).toBe('sending')
    const second = makeBinding('2')
    gate.stage(second)
    expect(submitPermissionDecision(gate, second, 'n', 1_001, send)).toBe('sending')
    expect(sent.map(item => [item.confirmation_id, item.tool_call_id, item.choice])).toEqual([
      ['confirm-1', 'call-1', 'o'], ['confirm-2', 'call-2', 'n'],
    ])
  })

  it('客户端已过期时不调用 send', () => {
    const binding: PermissionBinding = {
      request_id: 'req-expired', confirmation_id: 'confirm-expired', tool_call_id: 'call-expired',
      tool_name: 'write_file', risk: 'high', summary: '写文件', expires_in_seconds: 0,
      session_id: 'session-expired', expires_at: 1_000,
    }
    const gate = new PermissionDecisionGate()
    gate.stage(binding)
    let sent = false
    expect(submitPermissionDecision(gate, binding, 'o', 1_000, () => { sent = true; return true })).toBe('expired')
    expect(sent).toBe(false)
  })

  it('未知 slash 错误后续聊时按 request ID 保持原顺序，重复快照不重排或重复', () => {
    const unknownRequest: ChatEntry = {
      id: 'unknown-request-user', role: 'user', content: '/sye6602-unknown',
      sessionId: 's1', requestId: 'unknown-request', keepOnSnapshot: true,
    }
    const errorCard: ChatEntry = {
      id: 'unknown-error', role: 'error', content: 'command_unknown',
      sessionId: 's1', requestId: 'unknown-request', keepOnSnapshot: true,
    }
    const readRequest: ChatEntry = {
      id: 'read-request-user', role: 'user', content: '读取项目说明并概述',
      sessionId: 's1', requestId: 'read-request', keepOnSnapshot: true,
    }
    const reply: ChatEntry = {
      id: 'read-reply', role: 'assistant', content: '读取请求已完成。',
      sessionId: 's1', requestId: 'read-request', messageId: 'read-reply-message',
    }
    const snapshot = [
      { role: 'user', content: readRequest.content, request_id: 'read-request', message_id: 'read-request-message' },
      { role: 'assistant', content: reply.content, request_id: 'read-request', message_id: reply.messageId },
    ]
    const live = [unknownRequest, errorCard, readRequest, reply]
    const afterTurnSnapshot = mergeSnapshotChat(snapshot, live, 's1')
    const afterRefreshSnapshot = mergeSnapshotChat(snapshot, afterTurnSnapshot, 's1')

    expect(afterTurnSnapshot.map(item => [item.role, item.content])).toEqual([
      ['user', '/sye6602-unknown'], ['error', 'command_unknown'],
      ['user', '读取项目说明并概述'], ['assistant', '读取请求已完成。'],
    ])
    expect(afterRefreshSnapshot.map(item => item.id)).toEqual(afterTurnSnapshot.map(item => item.id))
    expect(afterRefreshSnapshot).toHaveLength(4)
    expect(afterRefreshSnapshot.filter(item => item.requestId === 'read-request')).toHaveLength(2)
  })

  it('会话快照刷新后保留当前会话的临时 slash 输入和命令输出', () => {
    const current = [
      { id: 'slash', role: 'user', content: '/status', keepOnSnapshot: true, sessionId: 's1' },
      { id: 'status-output', role: 'system', content: '模式：do', keepOnSnapshot: true, sessionId: 's1' },
      { id: 'old-output', role: 'system', content: '旧会话输出', keepOnSnapshot: true, sessionId: 's0' },
    ]
    const merged = mergeSnapshotChat([{ role: 'user', content: '之前的问题' }], current, 's1')
    expect(merged.map(item => item.content)).toEqual(['之前的问题', '/status', '模式：do'])
  })

  it('快照恢复不显示空 assistant/tool 消息，也不把工具调用名当聊天内容', () => {
    const merged = mergeSnapshotChat([
      { role: 'user', content: '读取文件' },
      { role: 'assistant', content: '', tool_names: ['read_file'] },
      { role: 'tool', content: '{"ok":true,"data":{"content":"文件内容"}}' },
      { role: 'assistant', content: '文件内容如下。' },
    ], [], 's1')
    expect(merged.map(item => [item.role, item.content])).toEqual([
      ['user', '读取文件'],
      ['assistant', '文件内容如下。'],
    ])
  })

  it('空的长回复结束标记保留已流式接收文本，工具失败提示不伪装执行结果', () => {
    expect(applyAssistantFinal('已收到完整分块', '')).toBe('已收到完整分块')
    expect(applyAssistantFinal('部分内容', '完整最终回答')).toBe('完整最终回答')
    expect(toolFailureNotice('write_file', 'permission_denied')).toContain('不能证明副作用已完成')
  })

  it('快照恢复工具状态到工具栏投影，不把工具 JSON 放进聊天记录', () => {
    const records = restoreToolRecords([{ tool_call_id: 'c1', tool_name: 'write_file', status: '失败', detail: 'permission_denied：拒绝' }])
    expect(records).toEqual([{ id: 'c1', name: 'write_file', status: '失败', detail: 'permission_denied：拒绝' }])
    expect(restoreToolRecords([{ tool_call_id: 1 }])).toEqual([])
  })

  it('保留失败命令和之后成功重试的独立工具证据', () => {
    const records = restoreToolRecords([
      { tool_call_id: 'failed-1', tool_name: 'run_command', status: '失败', detail: 'command_failed：退出码非零' },
      { tool_call_id: 'retry-2', tool_name: 'run_command', status: '完成', detail: 'exit_code=0' },
    ])
    expect(records).toHaveLength(2)
    expect(records.map(record => record.status)).toEqual(['失败', '完成'])
    expect(records[0].id).not.toBe(records[1].id)
  })

  it('保留失败命令和之后成功重试的独立工具证据', () => {
    const records = restoreToolRecords([
      { tool_call_id: 'failed-1', tool_name: 'run_command', status: '失败', detail: 'command_failed：退出码非零' },
      { tool_call_id: 'retry-2', tool_name: 'run_command', status: '完成', detail: 'exit_code=0' },
    ])
    expect(records).toHaveLength(2)
    expect(records.map(record => record.status)).toEqual(['失败', '完成'])
    expect(records[0].id).not.toBe(records[1].id)
  })

  it('服务端快照契约带有明确的历史截断标记', () => {
    expect(parseEnvelope(JSON.stringify({
      type: 'session.snapshot', seq: 1, payload: {
        session_id: 's1', mode: 'do', busy: false, messages: [], tool_records: [], history_truncated: true,
      },
    }))?.payload.history_truncated).toBe(true)
    expect(parseEnvelope(JSON.stringify({
      type: 'session.snapshot', seq: 1, payload: {
        session_id: 's1', mode: 'do', busy: false, messages: [], tool_records: [],
      },
    }))).toBeNull()
    expect(parseEnvelope(JSON.stringify({
      type: 'session.snapshot', seq: 1, payload: {
        session_id: 's1', mode: 'do', busy: false, messages: [], tool_records: [], history_truncated: 'yes',
      },
    }))).toBeNull()
  })

  it('较短或截短的快照不覆盖本页完整收到的用户问题与回复', () => {
    const current = [
      { id: 'question', role: 'user', content: '请完整阅读这份很长的项目说明', sessionId: 's1' },
      { id: 'answer', role: 'assistant', content: '完整流式回复的最后一段也在这里。', sessionId: 's1' },
    ]
    const merged = mergeSnapshotChat([
      { role: 'user', content: '请完整阅读这份很长的', truncated: true },
      { role: 'assistant', content: '完整流式回复的最后', truncated: true },
    ], current, 's1')
    expect(merged.map(item => item.content)).toEqual(current.map(item => item.content))
    expect(merged.some(item => item.id === 'question')).toBe(true)
  })

  it('最终回复经流式内容与服务端快照恢复后仍是同一条且只显示一次', () => {
    const answer = '最终内容。'.repeat(1_000)
    const current = [{
      id: 'stream-r1:3', role: 'assistant', content: answer, pending: true,
      messageId: 'msg_final', requestId: 'r1', streamId: 'r1:3', sessionId: 's1',
    }]
    const merged = mergeSnapshotChat([{
      role: 'assistant', content: answer, message_id: 'msg_final', request_id: 'r1', truncated: false,
      content_sha256: 'b'.repeat(64),
    }], current, 's1')
    expect(merged).toHaveLength(1)
    expect(merged[0].content).toBe(answer)
    expect(merged[0].pending).toBe(false)
    expect(merged[0].contentSha256).toBe('b'.repeat(64))
  })

  it('恢复无 request/message ID 的旧归档时仍将长 assistant 正文合并进页面状态', async () => {
    const answer = '脱敏归档回复。'.repeat(702).slice(0, 4_912)
    const sessionId = '20261021-184259-ot57'
    const legacyRows = [
      { role: 'user', content: '请读取项目资料并总结。', message_id: 'legacy_739c3c667d64_0_user', truncated: false },
      { role: 'assistant', content: answer, message_id: 'legacy_739c3c667d64_7_assistant', truncated: false },
      { role: 'user', content: '后续的用户请求。', message_id: 'legacy_739c3c667d64_8_user', truncated: false },
    ]
    const snapshot = await Promise.all(legacyRows.map(async (row) => ({
      ...row, content_sha256: await sha256Hex(row.content),
      // 旧 JSONL 没有 request_id；后端投影只生成稳定 message_id。
    })))
    const pageBeforeSnapshot = [
      { id: 'resume-command', role: 'system', content: `已恢复会话：${sessionId}`, sessionId, keepOnSnapshot: false },
    ]

    const pageState = mergeSnapshotChat(snapshot, pageBeforeSnapshot, sessionId)
      .filter((item) => item.role !== 'assistant' || item.content.trim().length > 0)
    const restoredAnswers = pageState.filter((item) => item.role === 'assistant' && item.content === answer)

    expect(restoredAnswers).toHaveLength(1)
    expect(restoredAnswers[0].content).toHaveLength(4_912)
    expect(restoredAnswers[0].messageId).toBe('legacy_739c3c667d64_7_assistant')
    expect(restoredAnswers[0].requestId).toBeUndefined()
    expect(pageState.at(-1)?.content).toBe('后续的用户请求。')
    expect(pageState.some((item) => item.content === `已恢复会话：${sessionId}`)).toBe(false)
  })

  it('刷新恢复要求消息身份对应、字节数和正文摘要都匹配', async () => {
    const content = '约 5000 字的已保存回复'.repeat(300)
    const digest = await sha256Hex(content)
    expect(digest).not.toBeNull()
    const entry = {
      id: 'msg-final', role: 'assistant', content, messageId: 'msg-final', requestId: 'r-final',
      sessionId: 's1', contentSha256: digest ?? undefined,
    }
    expect(await snapshotReplyMatches(entry, new TextEncoder().encode(content).byteLength, digest ?? undefined)).toBe(true)
    expect(await snapshotReplyMatches({ ...entry, contentSha256: '0'.repeat(64) }, new TextEncoder().encode(content).byteLength, digest ?? undefined)).toBe(false)
    expect(await snapshotReplyMatches({ ...entry, previewTruncated: true }, new TextEncoder().encode(content).byteLength, digest ?? undefined)).toBe(false)
  })

  it('服务端只返回较新的快照窗口时仍按原顺序保留本页已接收历史', () => {
    const current = Array.from({ length: MAX_DISPLAY_MESSAGES }, (_, index) => ({
      id: `local-${index}`, role: index % 2 ? 'assistant' : 'user', content: `消息-${index}`, sessionId: 's1',
    }))
    const shortSnapshot = current.slice(-20).map(item => ({ role: item.role, content: item.content }))
    const merged = mergeSnapshotChat(shortSnapshot, current, 's1')
    expect(merged.map(item => item.content)).toEqual(current.map(item => item.content))
  })

  it('新 session 丢弃旧会话页面内容，展示预算达到上限时保留最近消息并报告截断', () => {
    const oldSession = [{ id: 'old', role: 'user', content: '旧会话问题', sessionId: 's0' }]
    expect(mergeSnapshotChat([{ role: 'user', content: '新会话问题' }], oldSession, 's1').map(item => item.content))
      .toEqual(['新会话问题'])
    const rows = Array.from({ length: MAX_DISPLAY_MESSAGES + 15 }, (_, index) => ({
      id: `m-${index}`, role: index % 2 ? 'assistant' : 'user', content: `消息-${index}`, sessionId: 's1',
    }))
    const limited = limitChatHistory(rows)
    expect(limited.truncated).toBe(true)
    expect(limited.entries).toHaveLength(MAX_DISPLAY_MESSAGES)
    expect(limited.entries[0].content).toBe('消息-15')
    expect(limited.entries.at(-1)?.content).toBe(`消息-${MAX_DISPLAY_MESSAGES + 14}`)
  })

  it('取消后不把仍执行中的工具显示为成功', () => {
    expect(markPendingToolsUnconfirmed([
      { id: 'c1', name: 'write_file', status: '执行中', detail: '' },
      { id: 'c2', name: 'read_file', status: '完成', detail: 'ok' },
    ], 'turn_cancelled').map(item => item.status)).toEqual(['结果未确认', '完成'])
  })

  it('工具开始后移除尚未核验的模型前缀', () => {
    const entries = [
      { id: 'u', role: 'user', content: '写文件' },
      { id: 'a', role: 'assistant', content: '已写入 spec.md', pending: true },
    ]
    expect(discardPendingAssistant(entries).map(item => item.content)).toEqual(['写文件'])
  })

  it('长对话仅在读者停留底部附近时跟随流式增量', () => {
    expect(isChatNearBottom(5_000, 4_950, 100)).toBe(true)
    expect(isChatNearBottom(5_000, 4_700, 100)).toBe(false)
    expect(isChatNearBottom(5_000, 4_928, 100)).toBe(true)
  })

  it('多条历史工具记录仍按既有上限恢复，供独立记录区滚动查看', () => {
    const records = Array.from({ length: 12 }, (_, index) => ({
      tool_call_id: `call-${index}`, tool_name: 'read_file', status: '完成', detail: `记录 ${index}`,
    }))
    expect(restoreToolRecords(records)).toHaveLength(8)
    expect(restoreToolRecords(records)[0].id).toBe('call-4')
    expect(restoreToolRecords(records).at(-1)?.id).toBe('call-11')
  })

  it('会话列表事件要求绑定请求并严格校验安全元数据', () => {
    const valid = JSON.stringify({ type: 'session.listed', seq: 1, request_id: 'list-1', session_id: 'current',
      payload: { sessions: [{ session_id: '20261208-123456-ab12', title: '已归档会话',
        updated_at: '2026-12-08T12:34:56+00:00', message_count: 2 }], truncated: false } })
    expect(parseEnvelope(valid)?.type).toBe('session.listed')
    expect(parseEnvelope(valid.replace('"request_id":"list-1",', ''))).toBeNull()
    expect(parseEnvelope(valid.replace('20261208-123456-ab12', '../escape'))).toBeNull()
  })

  it('恢复只接受与本次请求、目标 session 双重匹配的快照并在忙碌时禁止切换', () => {
    const pending = { requestId: 'resume-1', targetSessionId: '20261208-123456-ab12' }
    const target: Envelope = { type: 'session.snapshot', seq: 4, request_id: 'resume-1',
      session_id: pending.targetSessionId, payload: { session_id: pending.targetSessionId } }
    expect(sessionRestoreSnapshotMatches(pending, target)).toBe(true)
    expect(sessionRestoreSnapshotMatches(pending, { ...target, request_id: 'stale' })).toBe(false)
    expect(sessionRestoreSnapshotMatches(pending, { ...target, session_id: 'other' })).toBe(false)
    expect(sessionRestoreSnapshotMatches(pending, { ...target, payload: { session_id: 'other' } })).toBe(false)
    expect(canSelectSavedSession(true, false, false, false)).toBe(true)
    expect(canSelectSavedSession(true, true, false, false)).toBe(false)
    expect(canSelectSavedSession(true, false, true, false)).toBe(false)
    expect(canSelectSavedSession(true, false, false, true)).toBe(false)
  })
})
