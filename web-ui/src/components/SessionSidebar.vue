<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { RecycledSessionSummary, SavedSessionSummary } from '../protocol'
import { formatSessionTime } from './sessionTime'

const props = defineProps<{
  open: boolean
  connected: boolean
  busy: boolean
  sessionRestorePending: boolean
  permissionPending: boolean
  showBusyNotice: boolean
  loading: boolean
  refreshPrompt: boolean
  manualRefreshPending: boolean
  truncated: boolean
  error: string
  restoringSessionId: string | null
  switchingSessionId: string | null
  currentSessionId: string
  sessions: SavedSessionSummary[]
  trash: RecycledSessionSummary[]
  trashLoading: boolean
  trashTruncated: boolean
  trashTotalCount: number
  trashError: string
  mutationNotice: string
  mutationBusy: boolean
  newChatDisabled: boolean
  newChatPending: boolean
  renameResult: { sessionId: string; title: string } | null
  renameError: string
  renameBusy: boolean
}>()

const emit = defineEmits<{
  toggle: []
  newChat: []
  renameStart: []
  refresh: []
  select: [sessionId: string]
  reorder: [sessionId: string, beforeSessionId: string | null]
  trash: [sessionId: string]
  rename: [sessionId: string, title: string]
  openTrash: []
  restore: [sessionId: string]
  deleteOne: [sessionId: string]
  deleteMany: [sessionIds: string[]]
  emptyTrash: []
}>()

const view = ref<'sessions' | 'trash'>('sessions')
const openMenuId = ref<string | null>(null)
const renameTarget = ref<SavedSessionSummary | null>(null)
const renameDraft = ref('')
const renameValidation = ref('')
const renameDialogOpen = computed({
  get: () => renameTarget.value !== null,
  set: (value: boolean) => { if (!value) renameTarget.value = null },
})
const selectedTrashIds = ref<string[]>([])
const draggingId = ref<string | null>(null)
const suppressOpen = ref(false)
let longPressTimer: number | undefined
let pointerStart: { x: number; y: number; id: string } | null = null

const blockedReason = computed(() => props.permissionPending
  ? '等待权限确认时不能切换或删除会话。'
  : props.busy && props.showBusyNotice ? '当前请求或工具仍在执行，完成后才能切换或删除会话。' : '')
const sidebarStatus = computed(() => props.switchingSessionId
  ? '正在切换会话…'
  : props.sessionRestorePending ? '' : props.refreshPrompt ? '更新中…' : blockedReason.value)
const canMutate = computed(() => props.connected && !props.busy && !props.mutationBusy && !props.restoringSessionId && !blockedReason.value)

watch(() => props.trash, (rows) => {
  const available = new Set(rows.map(row => row.session_id))
  selectedTrashIds.value = selectedTrashIds.value.filter(id => available.has(id))
})
watch(() => props.renameResult, (result) => {
  if (result && renameTarget.value?.session_id === result.sessionId) renameTarget.value = null
})

function selectSession(id: string) {
  if (suppressOpen.value) { suppressOpen.value = false; return }
  emit('select', id)
}

function moveToTrash(item: SavedSessionSummary) {
  openMenuId.value = null
  if (!canMutate.value || item.session_id === props.currentSessionId) return
  if (window.confirm(`将“${item.title}”移入回收站？`)) emit('trash', item.session_id)
}

function beginRename(item: SavedSessionSummary) {
  openMenuId.value = null
  if (!canMutate.value) return
  emit('renameStart')
  renameTarget.value = item
  renameDraft.value = item.title
  renameValidation.value = ''
}

function submitRename() {
  const title = renameDraft.value.trim()
  if (!title || title.length > 64 || /[\u0000-\u001f\u007f]/.test(title)) {
    renameValidation.value = '请输入 1–64 个字符的单行标题。'
    return
  }
  emit('rename', renameTarget.value!.session_id, title)
}

function toggleMenu(id: string) {
  openMenuId.value = openMenuId.value === id ? null : id
}

function permanentlyDelete(item: RecycledSessionSummary) {
  if (!canMutate.value) return
  if (window.confirm(`永久删除“${item.title}”？此操作不可恢复。`)) emit('deleteOne', item.session_id)
}

function permanentlyDeleteSelected() {
  const ids = selectedTrashIds.value.slice()
  if (!canMutate.value || ids.length === 0) return
  if (window.confirm(`永久删除选中的 ${ids.length} 条会话？此操作不可恢复。`)) emit('deleteMany', ids)
}

function emptyTrash() {
  if (!canMutate.value || props.trashTotalCount === 0) return
  if (window.confirm(`清空回收站中的 ${props.trashTotalCount} 条会话？此操作不可恢复。`)) emit('emptyTrash')
}

function toggleSelected(id: string, checked: boolean) {
  selectedTrashIds.value = checked
    ? [...new Set([...selectedTrashIds.value, id])]
    : selectedTrashIds.value.filter(item => item !== id)
}

function onDragStart(event: DragEvent, id: string) {
  if (view.value !== 'sessions' || !canMutate.value) { event.preventDefault(); return }
  draggingId.value = id
  event.dataTransfer?.setData('text/plain', id)
  if (event.dataTransfer) event.dataTransfer.effectAllowed = 'move'
}

function onDragOver(event: DragEvent) {
  if (draggingId.value) event.preventDefault()
}

function onDrop(event: DragEvent, beforeId: string) {
  event.preventDefault()
  const id = draggingId.value || event.dataTransfer?.getData('text/plain') || ''
  finishReorder(id, beforeId)
}

function onDropAtEnd(event: DragEvent) {
  if (!draggingId.value) return
  event.preventDefault()
  finishReorder(draggingId.value, null)
}

function finishReorder(id: string, beforeId: string | null) {
  draggingId.value = null
  if (id && canMutate.value) {
    suppressNextClick()
    if (id !== beforeId) emit('reorder', id, beforeId)
  }
}

function suppressNextClick() {
  suppressOpen.value = true
  window.setTimeout(() => { suppressOpen.value = false }, 0)
}

function cancelLongPress() {
  if (longPressTimer !== undefined) window.clearTimeout(longPressTimer)
  longPressTimer = undefined
  pointerStart = null
}

function onPointerDown(event: PointerEvent, id: string) {
  if (event.pointerType === 'mouse' || view.value !== 'sessions' || !canMutate.value ||
      (event.target instanceof Element && event.target.closest('button, input, .el-button, .el-checkbox'))) return
  ;(event.currentTarget as HTMLElement).setPointerCapture?.(event.pointerId)
  cancelLongPress()
  pointerStart = { x: event.clientX, y: event.clientY, id }
  longPressTimer = window.setTimeout(() => {
    draggingId.value = id
    suppressOpen.value = true
    longPressTimer = undefined
  }, 450)
}

function onPointerMove(event: PointerEvent) {
  if (longPressTimer !== undefined && pointerStart) {
    if (Math.abs(event.clientX - pointerStart.x) + Math.abs(event.clientY - pointerStart.y) > 12) cancelLongPress()
  }
  if (!draggingId.value) return
  event.preventDefault()
  const target = document.elementFromPoint(event.clientX, event.clientY)?.closest<HTMLElement>('[data-session-id]')
  if (target?.dataset.sessionId && target.dataset.sessionId !== draggingId.value) {
    target.dataset.dropTarget = 'true'
  }
  document.querySelectorAll('[data-drop-target]').forEach(element => {
    if (element !== target) delete (element as HTMLElement).dataset.dropTarget
  })
}

function onPointerUp(event: PointerEvent) {
  cancelLongPress()
  if (!draggingId.value) return
  const element = document.elementFromPoint(event.clientX, event.clientY)
  const target = element?.closest<HTMLElement>('[data-session-id]')
  const list = element?.closest('.session-list')
  const beforeId = target?.dataset.sessionId && target.dataset.sessionId !== draggingId.value
    ? target.dataset.sessionId : target ? undefined : list ? null : undefined
  document.querySelectorAll('[data-drop-target]').forEach(element => delete (element as HTMLElement).dataset.dropTarget)
  if (beforeId !== undefined) finishReorder(draggingId.value, beforeId)
  else { draggingId.value = null; suppressNextClick() }
}

function onDragEnd() {
  draggingId.value = null
  suppressNextClick()
}
</script>

<template>
  <aside v-if="open" id="session-sidebar" class="session-sidebar panel" aria-label="历史会话">
    <div class="session-sidebar-heading">
      <div><h2>{{ view === 'sessions' ? '历史会话' : '回收站' }}</h2><p>{{ view === 'sessions' ? '仅显示当前工作区可恢复的会话' : '删除的会话仍保存在当前工作区' }}</p></div>
      <div class="session-sidebar-actions">
        <span v-if="view === 'sessions'" class="session-refreshing muted" role="status"></span>
        <el-button v-if="view === 'sessions'" link :disabled="!connected || manualRefreshPending" aria-label="刷新会话列表" @click="$emit('refresh')">刷新</el-button>
        <el-button v-else link :disabled="!connected || trashLoading" aria-label="刷新回收站" @click="$emit('openTrash')">刷新</el-button>
        <el-button class="session-sidebar-close mobile-panel-close" link aria-label="收起历史会话" @click="$emit('toggle')">收起</el-button>
      </div>
    </div>
    <div class="session-sidebar-feedback" aria-live="polite">
      <p v-if="sidebarStatus" class="session-switch-blocked" role="status">{{ sidebarStatus }}</p>
      <p v-if="mutationNotice" class="session-mutation-notice" role="status">{{ mutationNotice }}</p>
      <p v-if="view === 'sessions' && error" class="session-list-error" role="alert">{{ error }}</p>
      <p v-else-if="view === 'trash' && trashError" class="session-list-error" role="alert">{{ trashError }}</p>
    </div>
    <el-button v-if="view === 'sessions'" class="new-chat-button" type="primary" :disabled="newChatDisabled || newChatPending"
      @click="$emit('newChat')">＋ 新聊天</el-button>
    <div class="session-sidebar-tabs">
      <el-button v-if="view === 'sessions'" link :disabled="!connected || mutationBusy" @click="view = 'trash'; emit('openTrash')">回收站</el-button>
      <el-button v-else link @click="view = 'sessions'">返回历史会话</el-button>
    </div>

    <template v-if="view === 'sessions'">
      <p v-if="loading && sessions.length === 0" class="muted" role="status">正在读取归档列表…</p>
      <p v-if="!loading && !error && sessions.length === 0" class="muted">暂无可恢复会话</p>
      <ul v-if="sessions.length > 0" class="session-list" @dragover="onDragOver" @drop.self="onDropAtEnd">
        <li v-for="item in sessions" :key="item.session_id" :data-session-id="item.session_id"
          :class="{ 'session-dragging': draggingId === item.session_id, 'session-switch-pending': sessionRestorePending }"
          :draggable="canMutate" @dragstart="onDragStart($event, item.session_id)" @dragend="onDragEnd"
          @dragover="onDragOver" @drop="onDrop($event, item.session_id)"
          @pointerdown="onPointerDown($event, item.session_id)" @pointermove="onPointerMove" @pointerup="onPointerUp" @pointercancel="cancelLongPress">
          <button class="session-list-item" type="button" :aria-current="currentSessionId === item.session_id ? 'true' : undefined"
            :disabled="!connected || busy || permissionPending || !!restoringSessionId || mutationBusy"
            :title="item.session_id" @click="selectSession(item.session_id)">
            <span class="session-list-title">{{ item.title }}</span>
            <span class="session-list-meta"><time :datetime="item.updated_at">{{ formatSessionTime(item.updated_at) }}</time><span>{{ item.message_count }} 条消息</span></span>
            <span class="session-restoring" aria-hidden="true">&nbsp;</span>
          </button>
          <div class="session-row-menu-anchor" @click.stop @pointerdown.stop @dragstart.stop.prevent>
            <button class="session-more-button" type="button" aria-haspopup="menu"
              :aria-expanded="openMenuId === item.session_id" :aria-label="`会话 ${item.title} 的更多操作`"
              :disabled="!canMutate" @click.stop="toggleMenu(item.session_id)"
              @keydown.esc.stop="openMenuId = null">⋯</button>
            <div v-if="openMenuId === item.session_id" class="session-row-menu" role="menu"
              @click.stop @keydown.esc.stop="openMenuId = null">
              <button type="button" role="menuitem" @click.stop="beginRename(item)">重命名</button>
              <button type="button" role="menuitem" :disabled="item.session_id === currentSessionId"
                @click.stop="moveToTrash(item)">删除</button>
            </div>
          </div>
        </li>
      </ul>
      <p v-if="truncated" class="session-list-truncated" role="status">列表达到安全上限，较早会话未显示；可使用 /sessions 查看。拖动仅调整已显示条目，其他顺序会保留。</p>
    </template>

    <template v-else>
      <div class="trash-actions">
        <el-button size="small" :disabled="!canMutate || selectedTrashIds.length === 0" @click="permanentlyDeleteSelected">永久删除所选（{{ selectedTrashIds.length }}）</el-button>
        <el-button size="small" type="danger" plain :disabled="!canMutate || trashTotalCount === 0" @click="emptyTrash">清空回收站（{{ trashTotalCount }}）</el-button>
      </div>
      <p v-if="trashLoading" class="muted" role="status">正在读取回收站…</p>
      <p v-if="!trashLoading && !trashError && trash.length === 0" class="muted">回收站为空</p>
      <ul v-else-if="!trashLoading && !trashError" class="session-list trash-list">
        <li v-for="item in trash" :key="item.session_id" :data-session-id="item.session_id">
          <el-checkbox :model-value="selectedTrashIds.includes(item.session_id)" :disabled="!canMutate"
            :aria-label="`选择 ${item.title}`" @change="toggleSelected(item.session_id, Boolean($event))" />
          <div class="trash-session-copy">
            <span class="session-list-title" :title="item.session_id">{{ item.title }}</span>
            <span class="session-list-meta"><time :datetime="item.deleted_at">删除于 {{ formatSessionTime(item.deleted_at) }}</time><span>{{ item.message_count }} 条消息</span></span>
          </div>
          <div class="trash-item-actions">
            <el-button link :disabled="!canMutate" @click="$emit('restore', item.session_id)">恢复</el-button>
            <el-button link type="danger" :disabled="!canMutate" @click="permanentlyDelete(item)">永久删除</el-button>
          </div>
        </li>
      </ul>
      <p v-if="trashTruncated" class="session-list-truncated" role="status">回收站达到安全显示上限，仍有未显示条目；清空操作仍会处理所有受管理条目。</p>
    </template>
    <el-dialog v-model="renameDialogOpen" title="重命名会话" width="min(420px, calc(100vw - 32px))"
      append-to-body @closed="renameValidation = ''">
      <el-input v-model="renameDraft" maxlength="64" show-word-limit autocomplete="off"
        :disabled="renameBusy" @keyup.enter="submitRename" />
      <p v-if="renameValidation || renameError" class="session-rename-error" role="alert">{{ renameValidation || renameError }}</p>
      <template #footer>
        <el-button :disabled="renameBusy" @click="renameTarget = null">取消</el-button>
        <el-button type="primary" :loading="renameBusy" :disabled="renameBusy" @click="submitRename">保存</el-button>
      </template>
    </el-dialog>
  </aside>
</template>
