<script setup lang="ts">
import { Top } from '@element-plus/icons-vue'
import { ref } from 'vue'
import { composerPrimaryLabel, shouldSendComposer, shouldShowStopButton } from '../protocol'

const input = defineModel<string>({ required: true })
const props = defineProps<{ connected: boolean; busy: boolean; showBusyLabel: boolean; stopping: boolean; canStop: boolean; canSubmit: boolean; sessionSwitching: boolean }>()
const emit = defineEmits<{ submit: []; stop: [] }>()
const composing = ref(false)

function onKeydown(event: KeyboardEvent) {
  if (!shouldSendComposer(event, composing.value, props.canSubmit)) return
  event.preventDefault()
  emit('submit')
}
</script>

<template>
  <div class="composer" @keydown="onKeydown" @compositionstart="composing = true" @compositionend="composing = false">
    <el-input v-model="input" type="textarea" :autosize="{ minRows: 2, maxRows: 6 }" maxlength="16000" resize="none"
      :disabled="!connected || (busy && !sessionSwitching)" :readonly="busy && sessionSwitching"
      aria-label="消息" placeholder="描述任务，或输入 /help 查看命令" />
    <div class="composer-actions">
      <span class="key-hint">Enter 发送 <span>·</span> Shift+Enter 换行</span>
      <span v-if="input.length" class="word-count">{{ input.length }} / 16000</span>
      <button v-if="shouldShowStopButton(busy, sessionSwitching)" class="composer-button stop-button" type="button"
        :disabled="!canStop" :aria-label="stopping ? '等待停止确认' : '停止当前请求'"
        :title="stopping ? '等待停止确认' : '停止当前请求'" @click="$emit('stop')">
        <span class="stop-square"></span>
      </button>
      <button v-else class="composer-button composer-send-button" type="button" :disabled="!canSubmit || composing"
        :aria-label="composerPrimaryLabel(busy, showBusyLabel, sessionSwitching, stopping)" title="发送"
        @click="!composing && $emit('submit')"><el-icon><Top /></el-icon></button>
    </div>
  </div>
</template>
