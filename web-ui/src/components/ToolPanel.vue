<script setup lang="ts">
import type { ScopedToolRecord } from '../protocol'
defineProps<{ tools: ScopedToolRecord[] }>()
defineEmits<{ close: [] }>()
</script>

<template>
  <section id="tool-panel" class="panel tool-panel" aria-label="工具记录">
    <div class="panel-heading"><h2>工具记录</h2><el-button class="mobile-panel-close" text @click="$emit('close')">收起</el-button></div>
    <div v-if="tools.length === 0" class="muted">暂无工具调用</div>
    <article v-for="tool in tools" :key="tool.key" class="tool-record">
      <div><strong>{{ tool.name }}</strong><el-tag size="small" effect="plain" :type="['失败', '错误'].includes(tool.status) ? 'danger' : tool.status === '完成' ? 'success' : 'warning'">{{ tool.status }}</el-tag></div>
      <p v-if="tool.detail || tool.operation" class="tool-summary">{{ (tool.detail || tool.operation || '').slice(0, 140) }}</p>
      <details v-if="tool.detail || tool.operation">
        <summary>查看安全摘要</summary>
        <p v-if="tool.operation" class="plain-text">{{ tool.operation }}</p>
        <p v-if="tool.detail" class="plain-text">{{ tool.detail }}</p>
      </details>
    </article>
  </section>
</template>
