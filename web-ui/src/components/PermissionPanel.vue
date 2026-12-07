<script setup lang="ts">
import { ref } from 'vue'
import type { Choice, PermissionBinding, PermissionPhase } from '../protocol'
defineProps<{ binding: PermissionBinding; open: boolean; canRespond: boolean; phase: PermissionPhase; notice: string }>()
defineEmits<{ toggle: []; respond: [choice: Choice] }>()
const panel = ref<HTMLElement | null>(null)
defineExpose({ focus: () => panel.value?.focus(), contains: (node: Element | null) => panel.value?.contains(node) === true })
</script>

<template>
  <section id="permission-panel" ref="panel" tabindex="-1" class="panel permission-panel"
    :class="{ 'permission-open': open }" aria-labelledby="permission-title" @keydown.esc.stop="$emit('toggle')">
    <div class="panel-heading"><h2 id="permission-title">需要权限确认</h2><el-button class="mobile-panel-close" text @click="$emit('toggle')">收起</el-button></div>
    <div class="permission-body" tabindex="0" aria-label="权限操作和授权范围">
      <div class="permission-meta"><strong>{{ binding.tool_name }}</strong><el-tag type="warning">{{ binding.risk }}</el-tag></div>
      <p class="plain-text permission-summary">{{ binding.summary }}</p>
      <p class="muted">{{ phase === 'waiting' ? '待选择' : '已过期' }} · 确认编号：{{ binding.confirmation_id }} · 收到时最多剩余 {{ binding.expires_in_seconds }} 秒</p>
      <p class="muted">{{ notice }}</p>
    </div>
    <div class="permission-actions">
      <el-button :disabled="!canRespond" @click="$emit('respond', 'n')">拒绝</el-button>
      <el-button type="primary" plain :disabled="!canRespond" @click="$emit('respond', 'o')">仅本次允许</el-button>
      <el-button type="primary" :disabled="!canRespond" @click="$emit('respond', 's')">本会话允许</el-button>
    </div>
  </section>
</template>
