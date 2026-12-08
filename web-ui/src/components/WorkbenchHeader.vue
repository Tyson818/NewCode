<script setup lang="ts">
defineProps<{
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

defineEmits<{ toggleTools: []; togglePermission: []; toggleHistory: [] }>()
</script>

<template>
  <header class="status-bar">
    <div class="brand"><span class="brand-mark" aria-hidden="true">N</span><strong>NewCode</strong></div>
    <div class="status-items">
      <el-tag :type="connection === 'connected' ? 'success' : connection === 'connecting' ? 'warning' : 'info'" effect="plain">
        {{ { connected: '已连接', connecting: '连接中', disconnected: '未连接', auth_failed: '认证失败' }[connection] }}
      </el-tag>
      <span>模式：{{ mode }}</span>
      <span class="session-label" :title="sessionId || undefined">
        会话：<span>{{ sessionId || '未加载' }}</span>
      </span>
      <el-tag v-if="busy" type="warning" effect="plain">{{ cancelRequested ? '停止请求中' : '执行中' }}</el-tag>
    </div>
    <div class="header-actions">
      <el-button id="history-entry" plain aria-controls="session-sidebar" :aria-expanded="historyOpen" @click="$emit('toggleHistory')">
        {{ historyOpen ? '收起会话' : '历史会话' }}
      </el-button>
      <el-button v-if="hasPermission" id="permission-entry" class="permission-entry" type="warning" plain
        aria-controls="permission-panel" :aria-expanded="permissionOpen" @click="$emit('togglePermission')">
        {{ permissionOpen ? '收起权限确认' : '待权限确认' }}
      </el-button>
      <el-button id="tools-entry" plain aria-controls="tool-panel" :aria-expanded="toolsOpen" @click="$emit('toggleTools')">
        {{ toolsOpen ? '收起工具记录' : '工具记录' }}
      </el-button>
    </div>
  </header>
</template>
