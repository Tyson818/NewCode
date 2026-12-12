<script setup lang="ts">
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
    <el-input v-model="input" type="textarea" :rows="3" maxlength="16000" show-word-limit
      :disabled="!connected || (busy && !sessionSwitching)" :readonly="busy && sessionSwitching"
      aria-label="消息" placeholder="描述任务，或输入 /help、/status、/compact 等命令" />
    <div class="composer-actions"><span>Enter 发送 · Shift+Enter 换行</span><div class="composer-control-buttons">
      <span class="stop-button-slot"><el-button v-if="shouldShowStopButton(busy, sessionSwitching)" type="danger" plain :disabled="!canStop" @click="$emit('stop')">{{ stopping ? '等待停止确认' : '停止当前请求' }}</el-button></span>
      <el-button class="composer-send-button" type="primary" :disabled="!canSubmit || composing" @click="!composing && $emit('submit')">{{ composerPrimaryLabel(busy, showBusyLabel, sessionSwitching, stopping) }}</el-button>
    </div></div>
  </div>
</template>
