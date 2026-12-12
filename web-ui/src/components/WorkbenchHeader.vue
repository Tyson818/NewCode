<script setup lang="ts">
import { Fold, Expand, Tools, SwitchButton } from '@element-plus/icons-vue'

defineProps<{
  title: string
  connection: 'disconnected' | 'connecting' | 'connected' | 'auth_failed'
  mode: string
  sessionId: string
  busy: boolean
  cancelRequested: boolean
  toolsOpen: boolean
  hasPermission: boolean
  permissionOpen: boolean
  historyOpen: boolean
}>()

defineEmits<{ disconnect: []; toggleTools: []; togglePermission: []; toggleHistory: [] }>()
</script>

<template>
  <header class="status-bar">
    <div class="brand">
      <span class="brand-mark" aria-hidden="true">N</span><strong>NewCode</strong>
      <button id="history-entry" class="icon-button" aria-controls="session-sidebar" :aria-expanded="historyOpen"
        :title="historyOpen ? '收起会话' : '历史会话'" :aria-label="historyOpen ? '收起会话' : '历史会话'" @click="$emit('toggleHistory')">
        <el-icon><Fold v-if="historyOpen" /><Expand v-else /></el-icon>
      </button>
    </div>
    <div class="status-items">
      <strong class="session-label" :title="sessionId || undefined">{{ title }}</strong>
      <span class="mode-label" :title="'当前模式 ' + mode">{{ mode }}</span>
      <span v-if="busy" class="busy-label">{{ cancelRequested ? '停止请求中' : '执行中' }}</span>
    </div>
    <div class="header-actions">
      <el-button v-if="hasPermission" id="permission-entry" class="permission-entry" type="warning" plain
        aria-controls="permission-panel" :aria-expanded="permissionOpen" @click="$emit('togglePermission')">
        {{ permissionOpen ? '收起权限确认' : '待权限确认' }}
      </el-button>
      <button id="tools-entry" class="tool-toggle" aria-controls="tool-panel" :aria-expanded="toolsOpen" @click="$emit('toggleTools')">
        <el-icon><Tools /></el-icon>工具记录
      </button>
      <span class="connection" :class="connection">
        {{ { connected: '已连接', connecting: '连接中', disconnected: '未连接', auth_failed: '认证失败' }[connection] }}
      </span>
      <button v-if="connection === 'connected'" class="icon-button disconnect" title="断开连接" aria-label="断开" @click="$emit('disconnect')">
        <el-icon><SwitchButton /></el-icon>
      </button>
    </div>
  </header>
</template>
