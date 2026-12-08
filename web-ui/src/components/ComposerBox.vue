<script setup lang="ts">
import { ref } from 'vue'
import { shouldSendComposer } from '../protocol'

const input = defineModel<string>({ required: true })
const props = defineProps<{ connected: boolean; busy: boolean; stopping: boolean; canStop: boolean; canSubmit: boolean }>()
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
      :disabled="!connected || busy" aria-label="消息" placeholder="描述任务，或输入 /help、/status、/compact 等命令" />
    <div class="composer-actions"><span>Enter 换行 · Ctrl+Enter 发送</span><div>
      <el-button v-if="busy" type="danger" plain :disabled="!canStop" @click="$emit('stop')">{{ stopping ? '等待停止确认' : '停止当前请求' }}</el-button>
      <el-button type="primary" :disabled="!canSubmit || composing" @click="!composing && $emit('submit')">{{ stopping ? '停止请求中' : busy ? '运行中' : '发送' }}</el-button>
    </div></div>
  </div>
</template>
