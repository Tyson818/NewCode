<script setup lang="ts">
import { onBeforeUpdate, onUpdated, ref, watch } from 'vue'
import MarkdownMessage from './MarkdownMessage.vue'
import { isChatNearBottom, MAX_DISPLAY_MESSAGES, type ChatEntry } from '../protocol'

const props = defineProps<{ chat: ChatEntry[]; historyTruncated: boolean; sessionId: string }>()
const list = ref<HTMLElement | null>(null)
let following = true
let anchor: { id: string; top: number } | null = null

function onScroll() {
  const el = list.value
  if (el) following = isChatNearBottom(el.scrollHeight, el.scrollTop, el.clientHeight)
}

watch(() => props.sessionId, () => { following = true })
onBeforeUpdate(() => {
  const el = list.value
  if (!el || following) return
  const top = el.getBoundingClientRect().top
  const row = [...el.querySelectorAll<HTMLElement>('[data-chat-id]')].find(item => item.getBoundingClientRect().bottom > top)
  if (row?.dataset.chatId) anchor = { id: row.dataset.chatId, top: row.getBoundingClientRect().top }
})
onUpdated(() => {
  const el = list.value
  if (el && following) el.scrollTop = el.scrollHeight
  else if (el && anchor) {
    const row = [...el.querySelectorAll<HTMLElement>('[data-chat-id]')].find(item => item.dataset.chatId === anchor?.id)
    if (row) el.scrollTop += row.getBoundingClientRect().top - anchor.top
  }
  anchor = null
})
</script>

<template>
  <div ref="list" class="chat-list" aria-live="polite" @scroll="onScroll">
    <div v-if="historyTruncated" class="history-limit-notice" role="status">网页历史展示已达到上限：本页最多保留最近 {{ MAX_DISPLAY_MESSAGES }} 条对话记录。已完整接收的正文不会被较短快照覆盖。</div>
    <template v-for="item in chat" :key="item.id">
      <article v-if="item.role !== 'assistant' || item.content.trim()" :data-chat-id="item.id" class="chat-item" :class="`role-${item.role}`">
        <span class="role-label"><span class="role-name">{{ item.role === 'user' ? '你' : item.role === 'assistant' ? 'NewCode' : item.role === 'error' ? '错误' : '系统' }}</span>
          <small v-if="item.pending"> · 生成中</small><small v-if="item.stoppedPartial"> · 已停止 · 部分回复</small><small v-if="item.previewTruncated"> · 历史预览已截断</small><small v-else-if="item.incomplete"> · 完整性未确认</small>
        </span>
        <MarkdownMessage v-if="item.role === 'assistant' && !item.pending && !item.stoppedPartial && !item.incomplete && !item.previewTruncated" :content="item.content" />
        <p v-else class="plain-text">{{ item.content }}<span v-if="item.pending" class="cursor">▍</span></p>
      </article>
    </template>
    <div v-if="chat.length === 0" class="empty-state"><h2>想从哪里开始？</h2><p>描述一个编程任务，或输入 <code>/help</code> 查看可用命令。</p></div>
  </div>
</template>
